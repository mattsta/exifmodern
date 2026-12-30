"""Read PostScript files, with the documents, profiles and XMP inside them.

Source: ../exiftool/lib/Image/ExifTool/PostScript.pm.
"""

from __future__ import annotations

lazy import re
lazy import zlib
lazy from collections import deque

lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    VmValue,
)
lazy from exifmodern.table_engine.directories import Directory, handle_tag, process_directory
lazy from exifmodern.table_engine.document_files import line_separator
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable, tag_table
lazy from exifmodern.table_engine.tiff import process_tiff
lazy from exifmodern.table_engine.values import FileData, Stream, get_integer

_PREFIX = "Image::ExifTool::"
_DOS_HEADER = b"\xc5\xd0\xd3\xc6"
_TIFF_HEADERS = (b"MM\0*", b"II*\0")
_FLAGS = re.ASCII | re.IGNORECASE
_BEGIN = re.compile(r"(%{1,2})(Begin)(_xml_packet|Photoshop|ICCProfile|Document|Binary)", _FLAGS)
_MODES = {"_xml_packet": "XMP", "photoshop": "Photoshop", "iccprofile": "ICC_Profile"}
_XMP_START = re.compile(r"<\?xpacket begin=.{7,13}W5M0MpCehiHzreSzNTczkc9d")
_XMP_END = re.compile(r"<\?xpacket end=.[wr].\?>(\n|\r|$)")
_COMMENT = re.compile(r"%%?(\w+): ?(.*)", re.ASCII | re.DOTALL)
_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f"}
_MAX_INFLATED = 0x10000000
_LINE = re.compile(rb"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")


class PostScriptLines:
    """The lines of a file up to ``end``. They may end in several ways, and keep these ends."""

    def __init__(
        self, file: FileData, start: int, separator: bytes, end: int | None = None
    ) -> None:
        self.file = file
        self.end = len(file) if end is None else end
        # where the next line is
        self.position = start
        # where the last one is
        self.line_start = start
        self.separator = b"\r" if separator == b"\r" else b"\n"
        self._stream = Stream(file, start)
        # each line with its size in the file
        self._pending: deque[tuple[bytes, int]] = deque()

    def _read(self) -> bytes:
        line = self._stream.read_line(self.separator)
        if (extra := self._stream.position - self.end) > 0:
            line = line[:-extra]
            self._stream.position = self.end
        return line

    def _fill(self) -> None:
        """Source: sub SplitLine."""
        self._pending.extend((line, len(line)) for line in _LINE.findall(self._read()))

    def _take(self) -> str:
        line, size = self._pending.popleft()
        self.line_start = self.position
        self.position += size
        return line.decode("latin-1")

    def next(self) -> str | None:
        if not self._pending:
            self._fill()
        return self._take() if self._pending else None

    def next_continuation(self) -> str | None:
        """Return the next line if it continues a comment."""
        if not self._pending:
            self._fill()
        if self._pending and self._pending[0][0].startswith(b"%%+"):
            return self._take()
        return None

    def skip(self, size: int) -> None:
        if not self._pending:
            self._stream.position += size
            self.position += size


class _LinesToRead(PostScriptLines):
    """Lines as ExifTool splits them to read tags: those with the other end lose it."""

    def next(self) -> str | None:
        if not self._pending and (line := self._read()):
            other = b"\n" if self.separator == b"\r" else b"\r"
            parts = line.split(other)
            if len(parts) == 2 and parts[1] == self.separator:
                parts = [line]
            sizes = [len(part) + 1 for part in parts]
            sizes[-1] -= 1
            self._pending.extend(zip(parts, sizes, strict=True))
        return super().next()


def read_postscript(session: Session, file: FileData, extension: str, start: int = 0) -> bool:
    """Source: sub ProcessPS."""
    head = file[start : start + 30]
    dos_header = head if head.startswith(_DOS_HEADER) else b""
    font_table: TagTable | None = None
    end: int | None = None
    if dos_header:
        if len(head) < 30:
            return False
        session.byte_order = "II"
        start += get_integer(head, 4, 4, "II")
        # a preview may follow
        end = min(start + get_integer(head, 8, 4, "II"), len(file))
        if file[start : start + 4] != b"%!PS":
            return _fail(session, extension, "invalid header")
    elif re.match(rb"%!(PS-(AdobeFont-|Bitstream )|FontType1-)", head):
        set_file_type(session, extension, "PFA")
        font_table = tag_table(f"{_PREFIX}Font::PSInfo")
    elif not head.startswith((b"%!PS", b"%!Adobe-PS", b"%!Fo")):
        return False
    separator = line_separator(file[start : start + 256])
    if not separator:
        return _fail(session, extension, "invalid PS data")
    stream = Stream(file, start)
    first = stream.read_line(separator)
    second = Stream(file, stream.position).read_line(separator)
    file_type = "PS"
    if b"EPSF" in first:
        file_type = "EPS"
    elif second.startswith(b"%%Creator: Adobe Illustrator"):
        file_type = "AI"
    set_file_type(session, extension, file_type)
    if dos_header:
        _read_preview(session, file, dos_header)
    lines = _LinesToRead(file, stream.position, separator, end)
    _PostScriptReader(session, lines, extension, font_table).read()
    return True


def process_postscript(session: Session, directory: Directory, _table: TagTable) -> bool:
    data = directory.data[directory.start : directory.start + directory.length]
    if session.verbose is not None:
        session.verbose.directory("PostScript")
    return read_postscript(session, data, "")


def _fail(session: Session, extension: str, problem: str) -> bool:
    try:
        set_file_type(session, extension, "AI" if extension == "AI" else "PS")
    finally:
        # also if only the type is wanted
        session.warn(f"PostScript format error ({problem})")
    return True


def _read_preview(session: Session, file: FileData, header: bytes) -> None:
    start, size = get_integer(header, 20, 4, "II"), get_integer(header, 24, 4, "II")
    if not start:
        return
    data = file[start : start + size]
    preview: str | None = data.decode("latin-1")
    is_checked = session.verbose is not None or session.validation is not None
    if not is_checked and not session.wants_data("TIFFPreview"):
        preview = f"Binary data {size} bytes"
    elif len(data) < size:
        session.warn("Error reading TIFFPreview from file")
        preview = None
    elif not data.startswith(_TIFF_HEADERS):
        preview = None
    if preview is not None:
        handle_tag(session, tag_table(f"{_PREFIX}PostScript::Main"), "TIFFPreview", preview)
    else:
        session.warn("Bad TIFF preview image")
    directory = Directory(data=data, length=len(data), base=start)
    if not process_tiff(session, directory, tag_table(f"{_PREFIX}Exif::Main")):
        session.warn("Bad embedded TIFF")


class _PostScriptReader:
    def __init__(
        self, session: Session, lines: PostScriptLines, extension: str, font_table: TagTable | None
    ) -> None:
        self._session = session
        self._lines = lines
        self._extension = extension
        self._font_table = font_table
        # ExifTool starts it with this number, which was meant as a flag
        self._font_comment: str | None = "1" if font_table is not None else None
        self._table = tag_table(f"{_PREFIX}PostScript::Main")
        self._embedded = bool(session.option("ExtractEmbedded"))
        self._mode = ""
        self._begin = self._end = ""
        self._content: list[str] = []
        # number of the document inside this one, such as 1-2, and what ends it
        self._document = ""
        self._document_end = ""
        self._inner_count = 0

    def read(self) -> None:
        session = self._session
        while (line := self._lines.next()) is not None:
            if self._mode:
                self._continue_block(line)
            elif self._document_end and re.match(self._document_end, line, _FLAGS):
                inner = re.search(r"-?(\d+)$", self._document)
                self._inner_count = int(inner[1]) if inner else 0
                self._document = self._document[: inner.start()] if inner else ""
                session.fields["DOC_NUM"] = self._document
                if not self._document:
                    self._document_end = ""
            elif match := _BEGIN.match(line):
                self._begin_block(match, line)
            elif _XMP_START.match(line):
                self._mode, self._end, self._content = "XMP", "", [line]
                if _XMP_END.search(line):
                    self._read_block()
            elif (match := _COMMENT.match(line)) and self._table.tags(match[1]):
                tag = match[1]
                if re.match(r"%(%|AI\d+_)", line) or tag == "ImageData":
                    value, _ = decode_comment(match[2], self._lines)
                    handle_tag(session, self._table, tag, value)
            elif self._embedded and line.startswith("%AI12_CompressedData"):
                self._read_compressed(line)
                break
            elif self._font_table is not None:
                self._read_font_line(line, self._font_table)
        if mode := self._mode or ("Document" if self._document_end else ""):
            _fail(session, self._extension, f"unterminated {mode} data")
        session.fields.pop("DOC_NUM", None)

    def _begin_block(self, match: re.Match[str], line: str) -> None:
        kind = match[3].lower()
        if kind == "binary":
            if size := re.match(r"%{1,2}BeginBinary:\s*(\d+)", line, _FLAGS):
                self._lines.skip(int(size[1]))
            return
        self._begin = match[0]
        self._end = f"{match[1]}{'end' if match[2] == 'begin' else 'End'}{match[3]}"
        self._content = []
        if kind != "document":
            self._mode = _MODES[kind]
            return
        if self._document:
            self._inner_count += 1
            self._document += f"-{self._inner_count}"
        else:
            self._document = str(self._session.document_count + 1)
        self._inner_count = 0
        if not self._embedded:
            self._mode = "Document"
            return
        self._session.fields["DOC_NUM"] = self._document
        self._session.end_lists()
        self._session.forget_directories()
        self._document_end = self._end
        if name := re.match(rf"{self._begin}:\s+([^\n\r]+)", line, _FLAGS):
            in_brackets = re.fullmatch(r"\((.*)\)", name[1])
            text = in_brackets[1] if in_brackets else name[1]
            handle_tag(self._session, self._table, "EmbeddedFileName", text)

    def _continue_block(self, line: str) -> None:
        if not self._end:
            self._content.append(line)
            if _XMP_END.search(line):
                self._read_block()
        elif re.match(self._end, line, _FLAGS):
            if self._mode != "Document":
                self._read_block()
                return
            self._document = re.sub(r"-?\d+$", "", self._document)
            if not self._document:
                self._mode = ""
        elif self._mode == "XMP":
            self._content.append(line)
        elif self._mode == "Document":
            if line.startswith(self._begin):
                self._document += "-1"
        else:
            digits = re.sub(r"[^0-9A-Fa-f]", "", line)
            # each line is read by itself
            self._content.append(digits if len(digits) % 2 == 0 else f"{digits}0")

    def _read_block(self) -> None:
        text, mode, self._mode = "".join(self._content), self._mode, ""
        data = text.encode("latin-1") if mode == "XMP" else bytes.fromhex(text)
        directory = Directory(data=data, length=len(data), parent="PostScript", may_repeat=True)
        if not process_directory(self._session, directory, tag_table(f"{_PREFIX}{mode}::Main")):
            self._session.warn(f"Error processing {mode} information in PostScript file")

    def _read_font_line(self, line: str, table: TagTable) -> None:
        if self._font_comment is not None:
            if match := re.match(r"%\s+(.*?)[\r\n]", line, re.ASCII):
                self._font_comment += f"\n{match[1]}" if self._font_comment else match[1]
                return
            if not line.startswith("%"):
                if self._font_comment:
                    self._session.add_extra_tag("Comment", self._font_comment)
                self._font_comment = None
        if (match := re.match(r"\s*/(\w+)\s*(.*)", line, re.ASCII)) and table.tags(match[1]):
            value = match[2]
            if text := re.match(r"\((.*)\)", value):
                value = unescape_postscript(text[1])
            elif word := re.search(r"/?(\S+)", value, re.ASCII):
                value = word[1]
            handle_tag(self._session, table, match[1], value)
        elif line.startswith("currentdict end"):
            self._font_table = None

    def _read_compressed(self, line: str) -> None:
        """Read the document that Illustrator stores compressed."""
        file = self._lines.file
        start = self._lines.line_start - 64
        data = file[max(0, start) : len(file)]
        verbose = self._session.verbose
        if verbose is not None and verbose.level > 1:
            verbose.directory("AI12_CompressedData (first 4kB)")
            verbose.dump(
                re.sub(rb".*?%AI12_CompressedData", b"", data[:2048], count=1, flags=re.DOTALL)
            )
        data = data.partition(b"%AI12_CompressedData")[2]
        data = re.sub(rb"^.{0,256}EndData[\r\n]+", b"", data, count=1, flags=re.DOTALL)
        try:
            content = zlib.decompressobj().decompress(data, _MAX_INFLATED)
        except zlib.error:
            self._session.warn("Error inflating AI compressed data")
            return
        if not content.startswith(b"%!PS"):
            content = b"%!PS-Adobe-3.0" + self._lines.separator + content
        if verbose is not None:
            if verbose.level > 1:
                verbose.directory("Uncompressed AI12 Data")
                verbose.dump(content)
            verbose.directory("PostScript")
        read_postscript(self._session, content, self._extension)


def decode_comment(text: str, lines: PostScriptLines) -> tuple[VmValue, str]:
    """Return the value of a comment, and the lines that continue it. Source: DecodeComment."""
    text, more = _without_line_end(text), ""
    while (line := lines.next_continuation()) is not None:
        more += line
        text += _without_line_end(line)[3:]
    if not (text.startswith("(") and text.endswith(")")):
        return text, more
    items = [unescape_postscript(item) for item in _bracketed(text[1:-1])]
    return ([*items] if len(items) > 1 else items[0]), more


def _without_line_end(line: str) -> str:
    return re.sub(r"\r*\n*$", "", line, count=1)


def _bracketed(text: str) -> list[str]:
    """Split ``a) (b`` into its strings, which may have brackets inside."""
    items, start, depth, position = [], 0, 1, 0
    while match := re.compile(r"\\.|([()])", re.DOTALL).search(text, position):
        position = match.end()
        if match[1] == "(":
            depth += 1
        elif match[1] == ")":
            depth -= 1
            if not depth:
                items.append(text[start : match.start()])
                start = position
                if following := re.compile(r"\s*\(", re.ASCII).search(text, position):
                    # ExifTool removes the first bracket that follows, wherever it is
                    text = text[: following.start()] + text[following.end() :]
                    depth = 1
    return [*items, text[start:]]


def unescape_postscript(text: str) -> str:
    """Source: sub UnescapePostScript."""

    def character(match: re.Match[str]) -> str:
        code = match[1]
        if code[0] in "01234567":
            return chr(int(code, 8) & 0xFF)
        return "" if code[0] in "\r\n" else _ESCAPES.get(code, code)

    return re.sub(r"\\([0-7]{1,3}|\r\n|.)", character, text, flags=re.DOTALL)
