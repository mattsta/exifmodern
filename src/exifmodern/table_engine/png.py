"""Read PNG, MNG and JNG images.

Source: ../exiftool/lib/Image/ExifTool/PNG.pm.
"""

from __future__ import annotations

lazy import re
lazy import zlib
lazy from dataclasses import replace

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
)
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import (
    Directory,
    new_tag,
    process_directory,
    sub_table,
)
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, tag_name, tag_table
lazy from exifmodern.table_engine.tiff import process_tiff
lazy from exifmodern.table_engine.trailers import read_trailers
lazy from exifmodern.table_engine.values import FileData
lazy from exifmodern.table_engine.verbose import VerboseOutput

_PREFIX = "Image::ExifTool::"
PNG_KINDS = {
    b"\x89PNG\r\n\x1a\n": ("PNG", "IHDR", "IEND"),
    b"\x8aMNG\r\n\x1a\n": ("MNG", "MHDR", "MEND"),
    b"\x8bJNG\r\n\x1a\n": ("JNG", "JHDR", "IEND"),
}
DATA_CHUNKS = frozenset({"IDAT", "JDAT", "JDAA"})
TEXT_CHUNKS = frozenset({"tEXt", "zTXt", "iTXt", "eXIf"})
STANDARD_CASE = {"exif": "eXIf", "zxif": "zxIf"}
_EXIF_HEADER, _XMP_HEADER = b"Exif\0\0", b"http://ns.adobe.com/xap/1.0/\0"
_TIFF_HEADERS = (b"MM\0*", b"II*\0")
_MAX_INFLATED = 0x10000000
_INFLATE = 2
# image data of more bytes than this are not read to check them
_MAX_CHECKED_DATA = 10_000_000
# Perl's pack takes any character for a digit in hexadecimal
_PERL_DIGITS = bytes(
    b"0123456789abcdef"[(code + 9 if chr(code).isascii() and chr(code).isalpha() else code) & 15]
    for code in range(256)
)


def read_png(session: Session, file: FileData, extension: str) -> bool:
    """Source: sub ProcessPNG."""
    kind = PNG_KINDS.get(file[0:8])
    if kind is None:
        return False
    set_file_type(session, extension, kind[0])
    session.byte_order = "MM"
    _ChunkReader(session, file, *kind).read()
    session.set_group1("")
    return True


@dataclass(slots=True)
class _DataChunks:
    """Counts chunks of image data that follow each other, to tell about them in one line."""

    file_type: str
    name: str = ""
    count: int = 0
    size: int = 0

    def add(self, name: str, size: int) -> None:
        self.name = name
        self.count += 1
        self.size += size

    def show(self, verbose: VerboseOutput, *, with_hash: bool) -> None:
        if self.count:
            chunks = f"{self.count} chunk{'s' if self.count > 1 else ''}"
            verbose.say(f"{self.file_type} {self.name} ({chunks}, total {self.size} bytes)")
            if with_hash:
                verbose.note(f"(ImageDataHash: {self.size} bytes of {self.name} data)")
        self.name, self.count, self.size = "", 0, 0


class _ChunkReader:
    def __init__(
        self, session: Session, file: FileData, file_type: str, first: str, last: str
    ) -> None:
        self._session = session
        self._file = file
        self._type = file_type
        self._first = first
        self._last = last
        self._tables = [tag_table(f"{_PREFIX}PNG::Main")]
        if file_type != "PNG":
            self._tables.append(tag_table(f"{_PREFIX}MNG::Main"))

    def read(self) -> None:
        session, file = self._session, self._file
        position, data_chunk = 8, ""
        verbose, shown = session.verbose, _DataChunks(self._type)
        has_header = has_end = False
        while True:
            head = file[position : position + 8]
            if has_end:
                if not head:
                    return
                session.warn(f"Trailer data after {self._type} {self._last} chunk", 1)
                if len(head) < 8:
                    break
                session.set_group1("Trailer")
            elif len(head) < 8:
                session.warn(f"Truncated {self._type} image")
                return
            size, chunk = int.from_bytes(head[:4]), head[4:].decode("latin-1")
            if size > 0x7FFFFFFF:
                if not has_end:
                    session.warn(f"Invalid {self._type} chunk size")
                break
            position += 8
            if verbose is not None and shown.name != chunk:
                shown.show(verbose, with_hash=session.wants_image_hash)
            if not has_header:
                has_header = chunk == self._first
                if self._first == "IHDR" and chunk == "CgBI":
                    session.warn("Non-standard PNG image (Apple iPhone format)")
                elif not has_header:
                    session.warn(f"{self._type} image did not start with {self._first}")
            if chunk == self._last:
                if position + 4 > len(file):
                    if not has_end:
                        session.warn(f"Truncated {self._type} {self._last} chunk")
                    break
                has_end = True
                position += 4
                if verbose is not None:
                    verbose.say(f"{self._type} {chunk} (end of image)")
                continue
            if chunk in DATA_CHUNKS and session.fast_level > 1:
                if verbose is not None:
                    level = session.fast_level
                    verbose.say(f"End processing at {chunk} chunk due to FastScan={level} setting")
                break
            if chunk in DATA_CHUNKS:
                data_chunk = chunk
                shown.add(chunk, size)
                if session.wants_image_hash:
                    session.hash_image(file[position : position + size])
                if session.validation is None or size > _MAX_CHECKED_DATA:
                    position += size + 4
                    if session.wants_image_hash and position > len(file):
                        session.warn("Truncated data")
                        break
                    continue
            elif data_chunk and chunk in TEXT_CHUNKS:
                session.warn(
                    f"Text/EXIF chunk(s) found after {session.text('FileType')} {data_chunk} "
                    "(may be ignored by some readers)",
                    1,
                )
            if position + size + 4 > len(file):
                if not has_end:
                    session.warn(f"Corrupted {self._type} image")
                break
            data = file[position : position + size]
            if session.validation is not None or verbose is not None:
                checksum = int.from_bytes(file[position + size : position + size + 4])
                if zlib.crc32(head[4:] + data) != checksum:
                    session.warn(f"Bad CRC for {chunk} chunk")
            if chunk not in DATA_CHUNKS:
                if verbose is not None:
                    verbose.say(f"{self._type} {chunk} ({size} bytes):")
                    verbose.dump(data, position=position)
                self._read_chunk(chunk, data)
            position += size + 4
        session.set_group1("")
        if has_end and re.search(rb"\0\0(QDIOBS|SEFT)$", file[len(file) - 8 : len(file)]):
            read_trailers(session)

    def _read_chunk(self, chunk: str, data: bytes) -> None:
        standard = STANDARD_CASE.get(chunk.lower())
        if standard is not None and not self._tables[0].tags(chunk):
            self._session.warn(f"{chunk} chunk should be {standard}", 1)
            chunk = standard
        for table in self._tables:
            if table.tags(chunk):
                _found(self._session, table, chunk, data)
                return


def _found(
    session: Session,
    table: TagTable,
    tag: str,
    data: bytes,
    *,
    compression: int = 0,
    charset: str = "",
    language: str = "",
) -> bool:
    """Store a tag, or read what it contains. Source: sub FoundPNG."""
    info = _entry(session, table, tag, language)
    was_inflated = False
    if compression == _INFLATE:
        inflater = zlib.decompressobj()
        try:
            content = inflater.decompress(data, _MAX_INFLATED)
        except zlib.error:
            content = b""
        if inflater.eof:
            data, compression, was_inflated = content, 0, True
        else:
            _tell_compressed(session, info, data)
            session.warn(f"Error inflating {tag}")
    elif compression:
        _tell_compressed(session, info, data)
        session.warn(f"Unknown compression method {compression - 2} for {tag}")
    is_binary = compression > 0
    if info is not None and info.sub_directory is not None and not compression:
        if (verbose := session.verbose) is not None and verbose.is_nested:
            if was_inflated and verbose.level > 2:
                verbose.directory(f"Decompressed {info.name}", 0, len(data))
                verbose.dump(data)
            verbose.leave()
        if _read_directory(session, info, table, data, was_inflated=was_inflated):
            return True
        is_binary = True
    if info is None:
        if table.tags(tag):
            return False
        if session.verbose is not None:
            session.verbose.say(f"  [adding {tag}]")
        name = re.sub(r"\s+(.)", lambda match: match[1].upper(), tag, flags=re.ASCII)
        info = new_tag(table, tag, tag_name(name))
        if tag.startswith("Raw profile type "):
            info.properties["Binary"] = "1"
    text = data.decode("latin-1")
    if charset and not compression and info.sub_directory is None:
        text = decode_text(text, charset, session.byte_order)
    if session.verbose is not None:
        plain = replace(info, sub_directory=None)
        shown = text.encode("latin-1", "replace")
        session.verbose.tag(tag, plain, table=table, data=shown)
    if is_binary and info.value_conv is None:
        session.found(info, ScalarReferenceValue(text))
    else:
        session.found(info, text)
    return True


def _tell_compressed(session: Session, info: TagInfo | None, data: bytes) -> None:
    if session.verbose is not None and info is not None and info.sub_directory is not None:
        session.verbose.directory(f"Unable to decompress {info.name}", 0, len(data))


def _entry(session: Session, table: TagTable, tag: str, language: str) -> TagInfo | None:
    code = _standard_language(language) if language else ""
    names = [f"{tag}-{code}"] if code else []
    for name in (*names, tag):
        for choice in (name, upper_first(name)):
            info = session.choose(table, choice) if table.tags(choice) else None
            if not isinstance(info, TagInfo):
                continue
            if name == tag and code:
                if info.sub_directory is not None:
                    return None
                return info.in_language(code)
            return info
    return None


def _standard_language(code: str) -> str:
    """Source: sub StandardLangCase."""
    code = code.replace("_", "-")
    match = re.match(r"([a-z]{2,3}|[xi])(-[a-z]{2})\b(.*)", code, re.ASCII | re.IGNORECASE)
    return match[1].lower() + match[2].upper() + match[3].lower() if match else code.lower()


def _read_directory(
    session: Session, info: TagInfo, table: TagTable, data: bytes, *, was_inflated: bool
) -> bool:
    if kind := info.text("NonStandard"):
        session.warn_if_validating(f"Non-standard {kind} in PNG {info.tag_id} chunk", 1)
    details = info.sub_directory or {}
    entries = sub_table(info, table)
    reader = (details.get("ProcessProc") or entries.text("PROCESS_PROC")).rpartition("::")[2]
    name = details.get("DirName") or info.name
    with session.own_positions(), session.directory(name):
        match reader:
            case "ProcessPNG_Compressed" if not was_inflated:
                return _read_compressed(session, info, entries, data)
            case "ProcessPNG_tEXt":
                if session.verbose is not None:
                    session.verbose.leave()
                tag, _separator, text = data.partition(b"\0")
                return bool(_separator) and _found(
                    session, entries, tag.decode("latin-1"), text, charset="Latin"
                )
            case "ProcessPNG_iTXt":
                return _read_international_text(session, entries, data)
            case "ProcessPNG_eXIf":
                return _read_exif(session, info, data)
            case "ProcessProfile":
                return _read_profile(session, info, entries, data)
    directory = Directory(
        data=data,
        length=len(data),
        name=name,
        tag_info=info,
        may_repeat=True,
    )
    is_own = reader == "ProcessPNG_Compressed"
    with session.own_positions():
        return process_directory(
            session, directory, entries, "" if is_own else details.get("ProcessProc", "")
        )


def _read_compressed(session: Session, info: TagInfo, table: TagTable, data: bytes) -> bool:
    """Source: sub ProcessPNG_Compressed."""
    head, _, content = data.partition(b"\0")
    if len(content) < 2:
        return False
    name = head.decode("latin-1")
    compression, content = 2 + content[0], content[1:]
    if info.name != "ICC_Profile":
        return _found(session, table, name, content, compression=compression, charset="Latin")
    main = tag_table(f"{_PREFIX}PNG::Main")
    if session.verbose is not None:
        session.verbose.directory("iCCP")
    if name:
        _found(session, main, "iCCP-name", head)
    return _found(session, main, "iCCP", content, compression=compression)


def _read_international_text(session: Session, table: TagTable, data: bytes) -> bool:
    """Source: sub ProcessPNG_iTXt."""
    tag, _separator, content = data.partition(b"\0")
    parts = content[2:].split(b"\0", 2)
    if len(content) < 4 or len(parts) < 3:
        return False
    if session.verbose is not None:
        session.verbose.leave()
    return _found(
        session,
        table,
        tag.decode("latin-1"),
        parts[2],
        compression=2 + content[1] if content[0] else 0,
        charset="UTF8",
        language=parts[0].decode("latin-1"),
    )


def _read_exif(session: Session, info: TagInfo, data: bytes) -> bool:
    """Source: sub ProcessPNG_eXIf."""
    if data.startswith(_EXIF_HEADER):
        session.warn('Improper "Exif00" header in EXIF chunk')
        data = data.removeprefix(_EXIF_HEADER)
    if data.startswith(b"\0"):
        main = tag_table(f"{_PREFIX}PNG::Main")
        return _found(session, main, info.tag_id, data[5:], compression=_INFLATE)
    if not data.startswith((b"II", b"MM")):
        session.warn(f"Invalid {info.tag_id} chunk")
        return False
    directory = Directory(data=data, length=len(data), name="EXIF", may_repeat=True)
    return process_tiff(session, directory, tag_table(f"{_PREFIX}Exif::Main"))


@dataclass(frozen=True, slots=True)
class RawProfile:
    """Binary data that ImageMagick stored as digits, with what it says about them."""

    kind: bytes
    size: bytes
    content: bytes

    @property
    def shown_kind(self) -> str:
        return re.sub(r"[\x00-\x1f\x7f-\xff]", ".", self.kind.decode("latin-1"))

    def size_problem(self, name: str) -> str:
        """Return a warning if the size is not as it says, even if only the text differs."""
        wanted, actual = self.size.decode(), len(self.content)
        if wanted == str(actual):
            return ""
        return f"{name} is wrong size (should be {wanted} bytes but is {actual})"


def parse_profile(data: bytes) -> RawProfile | None:
    match = re.match(rb"\n(.*?)\n\s*(\d+)\n(.*)", data, re.DOTALL)
    if match is None:
        return None
    digits = b"".join(re.split(rb"[ \t\n\r\f\v]+", match[3])).translate(_PERL_DIGITS)
    content = bytes.fromhex((digits + b"0" * (len(digits) & 1)).decode())
    return RawProfile(match[1], match[2], content)


def _read_profile(session: Session, info: TagInfo, table: TagTable, data: bytes) -> bool:
    """Read a profile that ImageMagick stored as digits. Source: sub ProcessProfile."""
    profile = parse_profile(data)
    if profile is None:
        return False
    content = profile.content
    if warning := profile.size_problem(info.name):
        session.warn(warning)
    if (verbose := session.verbose) is not None:
        if verbose.level > 2:
            verbose.directory(f"Decoded {info.name}", 0, len(content))
            verbose.dump(content)
        verbose.leave()
    session.forget_directories()
    directory = Directory(data=content, length=len(content), parent="PNG")
    if table.name != f"{_PREFIX}Exif::Main":
        if info.name == "IPTC_Profile" and content.startswith(b"\x1c"):
            table = tag_table(f"{_PREFIX}IPTC::Main")
        return process_directory(session, directory, table)
    if content.startswith(_XMP_HEADER):
        directory.start = len(_XMP_HEADER)
        directory.length -= directory.start
        return process_directory(session, directory, tag_table(f"{_PREFIX}XMP::Main"))
    if content.startswith(_EXIF_HEADER):
        directory.start = len(_EXIF_HEADER)
        directory.length -= directory.start
    elif not content.startswith(_TIFF_HEADERS):
        session.warn(f"Unknown raw profile '{profile.shown_kind}'")
        return False
    return process_tiff(session, directory, table)
