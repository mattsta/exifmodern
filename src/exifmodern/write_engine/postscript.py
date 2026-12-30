"""Write PostScript files: comments, and blocks of XMP, Photoshop data and ICC profiles.

Source: lib/Image/ExifTool/WritePostScript.pl.
"""

from __future__ import annotations

lazy import re
lazy from typing import BinaryIO

lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.document_files import line_separator
lazy from exifmodern.table_engine.postscript import PostScriptLines, decode_comment
lazy from exifmodern.table_engine.tables import tag_table
lazy from exifmodern.table_engine.values import FileData, Stream, get_integer
lazy from exifmodern.write_engine.files import copy_data
lazy from exifmodern.write_engine.groups import DirectoryMap
lazy from exifmodern.write_engine.rules import WriteRule
lazy from exifmodern.write_engine.tiff import write_embedded_tiff
lazy from exifmodern.write_engine.writer import OldDirectory, Writer
lazy from exifmodern.write_engine.xmp_text import TOOLKIT, compact_settings

_PREFIX = "Image::ExifTool::"
_TABLE = f"{_PREFIX}PostScript::Main"
_PS_MAP: DirectoryMap = {
    **dict.fromkeys(("XMP", "Photoshop", "ICC_Profile"), "PostScript"),
    "IPTC": "Photoshop",
    "EXIFInfo": "Photoshop",
    "EXIF": "EXIFInfo",
    "IFD0": "EXIFInfo",
    **dict.fromkeys(("IFD1", "ExifIFD", "GPS", "SubIFD", "GlobParamIFD", "PrintIM"), "IFD0"),
    "InteropIFD": "ExifIFD",
    "MakerNotes": "ExifIFD",
}
# directories in the order that they are added
_DIRECTORIES = ("Photoshop", "ICC_Profile", "XMP")
_BLOCKS = {"_xml_code": "XMP", "photoshop": "Photoshop", "iccprofile": "ICC_Profile"}

_FLAGS = re.ASCII | re.IGNORECASE
_BEGIN = re.compile(r"(%{1,2})(Begin)(?!Object:)(.*?)[:\r\n]", _FLAGS)
_COMMENT = re.compile(r"%%(?!Page:|PlateFile:|BeginObject:)(\w+): ?(.*)", re.ASCII | re.DOTALL)
_XMP_HINT = re.compile(r"%ADO_ContainsXMP:? ?(.+?)[\r\n]*$", re.DOTALL)
_FIRST_OBJECT = r"%Page:|%PlateFile:|%BeginObject:|.*BeginLayer"
_COMMENTS_END = re.compile(rf"(?!%\S)|%(?:%EndComments|{_FIRST_OBJECT})", re.ASCII)
_DRAWING = re.compile(rf"%(?:{_FIRST_OBJECT})|(?!(?:%.*|\s*)$)", re.DOTALL)
_FILE_END = re.compile(rb"%%EOF\b")
_FILE_END_AFTER_LINE = re.compile(rb"[\r\n]%%EOF\b")
_PACKET_START = re.compile(r"<\?xpacket begin=.{7,13}W5M0MpCehiHzreSzNTczkc9d")
_PACKET_END = re.compile(r"<\?xpacket end=.[wr].\?>", re.DOTALL)
_PACKET_SIZE = re.compile(r"%begin_xml_packet: (\d+)", re.ASCII)
_HEXADECIMAL = re.compile(r"[^0-9A-Fa-f]")

_DOS_MAGIC, _DOS_HEADER_SIZE = b"\xc5\xd0\xd3\xc6", 30
# places in that header, with the length after each: PostScript, a metafile, and a TIFF image
_DOS_SCRIPT, _DOS_METAFILE, _DOS_TIFF, _DOS_CHECKSUM = 4, 12, 20, 28
# a line may have 255 characters
_LONGEST_LINE = 254
_BYTES_IN_LINE = 32
_SEARCHED = 1 << 16

_XMP_START_CODE = """\
/pdfmark where {{pop true}} {{false}} ifelse
/currentdistillerparams where {{pop currentdistillerparams
/CoreDistVersion get 5000 ge }} {{false}} ifelse
and not {{userdict /pdfmark /cleartomark load put}} if
[/NamespacePush pdfmark
[/_objdef {{exiftool_metadata_stream}} /type /stream /OBJ pdfmark
[{{exiftool_metadata_stream}} 2 dict begin /Type /Metadata def
  /Subtype /XML def currentdict end /PUT pdfmark
/MetadataString {size} string def % exact length of metadata
/TempString 100 string def
/ConsumeMetadata {{
currentfile TempString readline pop pop
currentfile MetadataString readstring pop pop
}} bind def
ConsumeMetadata
%begin_xml_packet: {size}
"""
_XMP_END_CODE = """
%end_xml_packet
[{exiftool_metadata_stream} MetadataString /PUT pdfmark
"""
_XMP_END_CODE_IN_EPS = """\
[/Document 1 dict begin
  /Metadata {exiftool_metadata_stream} def currentdict end /BDC pdfmark
[/NamespacePop pdfmark
"""
_XMP_END_CODE_IN_PS = """\
[{Catalog} {exiftool_metadata_stream} /Metadata pdfmark
[/NamespacePop pdfmark
"""
_EMPTY_XMP = f"""\
<?xpacket begin='\xef\xbb\xbf' id='W5M0MpCehiHzreSzNTczkc9d'?>
<x:xmpmeta xmlns:x='adobe:ns:meta/' x:xmptk='{TOOLKIT}'>
</x:xmpmeta>
"""


def write_postscript(writer: Writer, data: FileData, output: BinaryIO) -> bool:
    """Write a PS, EPS or AI file, or one with a DOS header, which may have a TIFF image."""
    start, end, dos_header = 0, len(data), b""
    head = data[0:_DOS_HEADER_SIZE]
    if not head.startswith((b"%!PS", b"%!Adobe-PS", _DOS_MAGIC)):
        return False
    origin = output.tell()
    if head.startswith(_DOS_MAGIC):
        if len(head) < _DOS_HEADER_SIZE:
            return False
        start = get_integer(head, _DOS_SCRIPT, 4, "II")
        if data[start : start + 4] != b"%!PS":
            writer.error("Invalid PS header")
            return True
        end = min(end, start + get_integer(head, _DOS_SCRIPT + 4, 4, "II"))
        new_header = _write_dos_header(writer, data, head)
        if new_header is None:
            return True
        output.write(new_header)
        dos_header = head
    script_start = output.tell()
    _write_script(writer, data, start, end, output)
    if dos_header and not writer.errors:
        size = output.tell() - script_start
        output.seek(origin + _DOS_SCRIPT + 4)
        output.write(size.to_bytes(4, "little"))
        output.seek(script_start + size)
    return True


def _write_dos_header(writer: Writer, data: FileData, old: bytes) -> bytes | None:
    """Return the DOS header with the TIFF image or the metafile that follows it."""
    header = bytearray(old)

    def put(position: int, value: int) -> None:
        header[position : position + 4] = value.to_bytes(4, "little")

    header[_DOS_CHECKSUM:] = b"\xff\xff"
    preview = b""
    tiff = get_integer(old, _DOS_TIFF, 4, "II")
    metafile = get_integer(old, _DOS_METAFILE, 4, "II")
    if tiff:
        written = write_embedded_tiff(writer, data, tiff, "PS")
        if written is None:
            size = get_integer(old, _DOS_TIFF + 4, 4, "II")
            written = data[tiff : tiff + size]
            if len(written) < size:
                writer.error("Error reading embedded TIFF")
                return None
            writer.warn("Bad embedded TIFF")
        preview = written
        put(_DOS_METAFILE, 0)
        put(_DOS_METAFILE + 4, 0)
        put(_DOS_TIFF, len(header))
        put(_DOS_TIFF + 4, len(preview))
    elif metafile:
        size = get_integer(old, _DOS_METAFILE + 4, 4, "II")
        preview = data[metafile : metafile + size]
        if len(preview) < size:
            writer.error("Error reading metafile section")
            return None
        put(_DOS_METAFILE, len(header))
    put(_DOS_SCRIPT, len(header) + len(preview))
    return bytes(header) + preview


def _write_script(writer: Writer, data: FileData, start: int, end: int, output: BinaryIO) -> None:
    size = 10 if data[start : start + 4] == b"%!Ad" else 4
    separator = line_separator(data[start + size : start + size + 256])
    if not separator:
        writer.error("Invalid PostScript data")
        return
    stream = Stream(data, start + size)
    first = data[start : start + size] + stream.read_line(separator)
    version = re.match(rb"%!PS-Adobe-3\.(\d+)\b", first)
    if version is None or int(version[1]) >= 2:
        problem = "Document does not conform to DSC spec. Metadata may be unreadable by other apps"
        if writer.error(problem, 2):
            return
    output.write(first)
    lines = PostScriptLines(data, stream.position, separator, end)
    _PostScriptWriter(writer, lines, separator, output, is_eps=b"EPSF" in first).write()


class _PostScriptWriter:
    def __init__(
        self,
        writer: Writer,
        lines: PostScriptLines,
        separator: bytes,
        output: BinaryIO,
        *,
        is_eps: bool,
    ) -> None:
        self._writer = writer
        self._lines = lines
        self._newline = separator.decode("latin-1")
        self._output = output
        self._is_eps = is_eps
        # by the names of the comments
        self._new_tags = {rule.info.tag_id: rule for rule in writer.rules_for(tag_table(_TABLE))}
        writer.choose_directories(_PS_MAP, "PostScript")
        # whether the file has XMP after this, if that changes, and if the comment that says so
        # is still to be written
        self._xmp_hint: bool | None = True if "XMP" in writer.added else None
        if "XMP" in writer.values.deleted_groups:
            self._xmp_hint = False
        self._adds_hint = bool(self._xmp_hint)
        self._done: set[str] = set()
        # what ends the block that is read, as a pattern, and the directory in it if it is edited
        self._block_end = ""
        self._directory = ""
        self._content: list[str] = []
        self._begin_is_written = False
        # written before the end of the file
        self._trailer = ""

    def write(self) -> None:
        while (line := self._lines.next()) is not None:
            if self._block_end:
                self._continue_block(line)
            elif begin := _BEGIN.match(line):
                self._begin_block(begin, line)
            elif comment := _COMMENT.match(line):
                self._write_comment(comment, line)
            elif self._xmp_hint is not None and (hint := _XMP_HINT.match(line)):
                self._write_hint(hint, line)
            else:
                if self._has_new_tags and _COMMENTS_END.match(line):
                    self._add_new_tags()
                if _DRAWING.match(line):
                    self._write_rest(line)
                    break
                self._write(line)
        self._warn_of_the_rest()
        if self._block_end:
            self._writer.error(f"File missing {self._block_end}")

    def _write(self, text: str) -> None:
        self._output.write(text.encode("latin-1"))

    def _warn_of_the_rest(self) -> None:
        writer = self._writer
        missing = ["PostScript"] if self._new_tags else []
        missing += [
            name
            for name in _DIRECTORIES
            if writer.edited.get(name)
            and name not in self._done
            and name not in writer.values.deleted_groups
        ]
        if missing:
            writer.warn(f"Couldn't write {'/'.join(missing)} information")

    # --- blocks ------------------------------------------------------------------------

    def _begin_block(self, begin: re.Match[str], line: str) -> None:
        # the comments are over
        self._add_new_tags()
        percents, word, kind = begin.groups()
        self._writer.say(1, f"{word}{kind}")
        self._block_end = f"{percents}{'end' if word == 'begin' else 'End'}{kind}"
        name = _BLOCKS.get(kind.lower(), "")
        self._directory = name if self._writer.edited.get(name) else ""
        self._content = []
        self._begin_is_written = not self._directory
        if self._begin_is_written:
            self._write(line)

    def _continue_block(self, line: str) -> None:
        if re.match(rf"{self._block_end}\s*$", line, _FLAGS):
            self._block_end = ""
            if not self._directory:
                self._write(line)
                return
            self._write_block()
            # the start of XMP in other blocks was written before it was seen
            if self._begin_is_written:
                self._write(line)
        elif not self._directory:
            if self._writer.edited.get("XMP") and _PACKET_START.match(line):
                self._directory, self._content = "XMP", [line]
            else:
                self._write(line)
        else:
            self._content.append(line)

    def _write_block(self) -> None:
        name = self._directory
        if name in self._done:
            self._writer.error(f"Multiple {name} directories", 1)
        self._done.add(name)
        if name == "XMP":
            self._rewrite_xmp("".join(self._content))
            return
        digits = [_HEXADECIMAL.sub("", line) for line in self._content]
        old = b"".join(bytes.fromhex(line + "0" * (len(line) % 2)) for line in digits)
        new = self._write_directory(name, old)
        self._write_hexadecimal(name, old if new is None else new)

    def _write_directory(
        self, name: str, data: bytes, *, exists: bool = True, in_place: int = 0
    ) -> bytes | None:
        directory = OldDirectory(
            data, 0, len(data), name=name, parent="PostScript", exists=exists, in_place=in_place
        )
        return self._writer.write_directory(directory, tag_table(f"{_PREFIX}{name}::Main"))

    def _write_hexadecimal(self, name: str, data: bytes) -> None:
        if not data:
            return
        start, end = "%%BeginICCProfile: (Photoshop Profile) -1 Hex", "%%EndICCProfile"
        if name == "Photoshop":
            start, end = f"%BeginPhotoshop: {len(data)}", "%EndPhotoshop"
        rows = (data[at : at + _BYTES_IN_LINE] for at in range(0, len(data), _BYTES_IN_LINE))
        lines = [start, *(f"% {row.hex().upper()}" for row in rows), end, ""]
        self._write(self._newline.join(lines))

    # --- XMP ---------------------------------------------------------------------------

    def _rewrite_xmp(self, text: str) -> None:
        """Write XMP, and the code around it, where its length is."""
        # the last one counts
        *_, start = [None, *_PACKET_START.finditer(text)]
        end = _PACKET_END.search(text, start.end()) if start is not None else None
        if not text:
            self._add_xmp()
            return
        if start is None or end is None:
            self._writer.warn(f"No XMP packet {'start' if start is None else 'end'}")
            self._write_xmp_code(text)
            return
        before, after = text[: start.start()], text[end.end() :]
        size = _PACKET_SIZE.search(before)
        # it is there twice if this program knows the code
        pattern = re.compile(rf"\b{size[1]}\b", re.ASCII) if size is not None else None
        is_flexible = pattern is not None and len(pattern.findall(before)) == 2
        old = text[start.start() : end.end()].encode("latin-1")
        new = self._write_directory("XMP", old, in_place=0 if is_flexible else 1)
        if new is None:
            self._write_xmp_code(text)
            return
        # it would be hard to remove it with its code
        packet = new.decode("latin-1") or self._empty_xmp()
        if pattern is not None and is_flexible:
            before = pattern.sub(str(len(packet)), before)
        self._write_xmp_code(before + packet + after)

    def _add_xmp(self) -> None:
        new = self._write_directory("XMP", b"", exists=False)
        if not new:
            return
        after = _XMP_END_CODE
        if self._is_eps:
            after += _XMP_END_CODE_IN_EPS
            self._trailer = f"[/EMC pdfmark{self._newline}"
        else:
            after += _XMP_END_CODE_IN_PS
        before = _XMP_START_CODE.format(size=len(new)).replace("\n", self._newline)
        packet = new.decode("latin-1")
        self._write_xmp_code(before + packet + after.replace("\n", self._newline))

    def _write_xmp_code(self, text: str) -> None:
        if not self._begin_is_written:
            text = f"%begin_xml_code{self._newline}{text}%end_xml_code{self._newline}"
        self._write(text)

    def _empty_xmp(self) -> str:
        is_padded = "NoPadding" not in compact_settings(self._writer.session)
        padding = (" " * 100 + "\n") * 24 if is_padded else ""
        return f"{_EMPTY_XMP}{padding}<?xpacket end='w'?>"

    # --- comments ----------------------------------------------------------------------

    @property
    def _has_new_tags(self) -> bool:
        return bool(self._new_tags) or self._adds_hint

    def _write_comment(self, comment: re.Match[str], line: str) -> None:
        writer, (tag, text) = self._writer, comment.groups()
        if tag == "Creator" and text.startswith("Adobe Illustrator"):
            if writer.edited.get("XMP"):
                # the program would not understand its own file any more
                writer.warn("Can't write XMP to PostScript-format Illustrator files")
                self._done.add("XMP")
            if self._new_tags.pop(tag, None) is not None:
                writer.warn("Can't change Postscript:Creator of Illustrator files")
        rule = self._new_tags.pop(tag, None)
        if rule is None:
            self._write(line)
            return
        value, more = decode_comment(text, self._lines)
        if isinstance(value, list):
            separator = str(writer.session.option("ListSep") or ", ")
            value = separator.join(map(perl_string, value))
        old = perl_string(value)
        entry = writer.values.find(rule)
        if not writer.is_overwriting(entry, old):
            self._write(line + more)
            return
        writer.say_value(f"- PostScript:{rule.info.name}", old)
        new = writer.values.value(entry)
        writer.changes += 1
        if isinstance(new, str):
            writer.say_value(f"+ PostScript:{rule.info.name}", new)
            self._write(self._encoded_comment(tag, new))

    def _write_hint(self, hint: re.Match[str], line: str) -> None:
        """Change the comment that says whether there is XMP."""
        if not self._xmp_hint:
            line = f"%ADO_ContainsXMP: NoMain{self._newline}"
        elif hint[1] == "NoMain":
            line = f"%ADO_ContainsXMP: MainFirst{self._newline}"
        self._write(line)
        self._adds_hint, self._xmp_hint = False, None

    def _add_new_tags(self) -> None:
        """Write the comments that are not there. Source: sub WriteNewTags."""
        self._xmp_hint = None
        for tag, rule in sorted(self._new_tags.items()):
            self._add_new_tag(tag, rule)
        self._new_tags = {}
        if self._adds_hint:
            self._write(f"%ADO_ContainsXMP: MainFirst{self._newline}")
            self._adds_hint = False

    def _add_new_tag(self, tag: str, rule: WriteRule) -> None:
        writer = self._writer
        entry = writer.values.find(rule)
        value = writer.values.value(entry)
        if entry is not None and entry.creates and isinstance(value, str):
            writer.say_value(f"+ PostScript:{rule.info.name}", value)
            self._write(self._encoded_comment(tag, value))
            writer.changes += 1

    def _encoded_comment(self, tag: str, value: str) -> str:
        """Return a comment, on more than one line if it is long. Source: sub EncodeTag."""
        if not re.match(r"\d+$", value, re.ASCII):
            value = re.sub(r"([()\\])", r"\\\1", value)
            for character, name in (("\n", "n"), ("\r", "r"), ("\t", "t")):
                value = value.replace(character, f"\\{name}")
            value = re.sub("[\0-\x1f\x7f\xff]", lambda found: f"\\{ord(found[0]):03o}", value)
            value = f"({value})"
        line = f"%%{tag}: {value}"
        end = _LONGEST_LINE
        while len(line) > end:
            line = f"{line[:end]}{self._newline}%%+{line[end:]}"
            end += _LONGEST_LINE + len(self._newline)
        return line + self._newline

    # --- the rest ----------------------------------------------------------------------

    def _write_rest(self, line: str) -> None:
        """Add the blocks that are not there yet, and copy the rest of the file."""
        writer = self._writer
        for name in _DIRECTORIES:
            if not writer.edited.get(name) or name in self._done:
                continue
            if line.startswith("%%PlateFile:"):
                # there may be offsets in it
                writer.warn("Can only edit PostScript information DCS Plate files")
                break
            if name not in writer.added and name != "XMP":
                continue
            self._begin_is_written = False
            if name == "XMP":
                self._add_xmp()
            else:
                new = self._write_directory(name, b"", exists=False)
                self._write_hexadecimal(name, new or b"")
            self._done.add(name)
        self._write(line)
        position, end = self._lines.position, self._lines.end
        file = self._lines.file
        if self._trailer:
            middle = _find_file_end(file, position, end)
            copy_data(file, position, middle - position, self._output)
            self._write(self._trailer)
            position = middle
        copy_data(file, position, end - position, self._output)


def _find_file_end(file: FileData, start: int, end: int) -> int:
    """Return where the last comment of a file is, or its end."""
    overlap = len(b"\n%%EOF?")
    if _FILE_END.match(file[start : min(end, start + overlap)]):
        return start
    position = start
    while block := file[position : min(end, position + _SEARCHED + overlap)]:
        if (found := _FILE_END_AFTER_LINE.search(block)) and (
            found.end() < len(block) or position + len(block) == end
        ):
            return position + found.start() + 1
        position += _SEARCHED
    return end
