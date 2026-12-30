"""Read FlashPix data: Microsoft's compound files, and the same streams in JPEG segments.

Source: ../exiftool/lib/Image/ExifTool/FlashPix.pm.
"""

from __future__ import annotations

lazy import re
lazy import struct
lazy from collections.abc import Iterator
lazy from dataclasses import field, replace

lazy from exifmodern.exiftool_compat.asf import get_guid
lazy from exifmodern.exiftool_compat.core import convert_unix_time
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    VmScalar,
)
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.binary_data import process_binary_data
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import (
    Directory,
    handle_tag,
    process_directory,
    sub_table,
)
lazy from exifmodern.table_engine.session import FieldValue, Session
lazy from exifmodern.table_engine.tables import (
    TagInfo,
    TagTable,
    new_tag_info,
    tag_name,
    tag_table,
)
lazy from exifmodern.table_engine.values import FORMAT_SIZES, FileData, get_integer, read_value
lazy from exifmodern.table_engine.verbose import VerboseOutput
lazy from exifmodern.table_engine.xmp import process_xmp

_PREFIX = "Image::ExifTool::FlashPix::"
_NUMBERS = {
    2: "int16s",
    3: "int32s",
    4: "float",
    5: "double",
    10: "int32s",
    11: "int16s",
    16: "int8s",
    17: "int8u",
    18: "int16u",
    19: "int32u",
    20: "int64s",
    21: "int64u",
}
_VARIANT, _FILE_TIME, _DATE, _WIDE_TEXT, _CLASS_ID = 12, 64, 7, 31, 72
# type: name, size of the fixed part
_TYPES = {
    _DATE: ("VT_DATE", 8),
    8: ("VT_BSTR", 4),
    _VARIANT: ("VT_VARIANT", 4),
    30: ("VT_LPSTR", 4),
    _WIDE_TEXT: ("VT_LPWSTR", 4),
    _FILE_TIME: ("VT_FILETIME", 8),
    65: ("VT_BLOB", 4),
    71: ("VT_CF", 4),
    _CLASS_ID: ("VT_CLSID", 16),
}
_TEXTS = frozenset({8, 30, _WIDE_TEXT})
_VECTOR = 0x1000
_FLAGS = {_VECTOR: "VT_VECTOR", 0x2000: "VT_ARRAY", 0x4000: "VT_BYREF", 0x8000: "VT_RESERVED"}
CODE_PAGES = {
    437: "DOSLatinUS",
    850: "DOSLatin1",
    866: "DOSCyrillic",
    874: "Thai",
    1250: "Latin2",
    1251: "Cyrillic",
    1252: "Latin",
    1253: "Greek",
    1254: "Turkish",
    1255: "Hebrew",
    1256: "Arabic",
    1257: "Baltic",
    1258: "Vietnam",
    10000: "MacRoman",
    10006: "MacGreek",
    10007: "MacCyrillic",
    10010: "MacRomanian",
    10029: "MacLatin2",
    10079: "MacIceland",
    10081: "MacTurkish",
    10082: "MacCroatian",
    65001: "UTF8",
}
_UTF16_PAGE = 1200
_DAY = 24 * 3600
_CENTURY = 100 * 365 * _DAY
_MAX_NESTING = 20
_MAX_ITEMS = 100_000


# --- property sets --------------------------------------------------------------------------


@dataclass(slots=True)
class _PropertyReader:
    session: Session
    data: bytes
    position: int
    end: int
    code_page: int = 0

    def _integer(self, size: int = 4) -> int:
        return get_integer(self.data, self.position, size, self.session.byte_order)

    def read(self, kind: int, *, is_packed: bool = False, depth: int = 0) -> list[VmScalar]:
        """Read the value of a property at the position, and go to its end."""
        base, flags = kind & 0x0FFF, kind & 0xF000
        values: list[VmScalar] = []
        if base in _NUMBERS or base in _TYPES:
            count: int | None = 1
            if flags == _VECTOR:
                is_packed = True  # values in vectors are not always padded
                count = self._vector_length(values)
            elif flags:
                self.session.warn("Unknown FPX property")
                count = None
            if count is not None and base in _NUMBERS:
                values = self._numbers(_NUMBERS[base], count, values)
            elif count is not None:
                self._items(base, count, values, is_packed=is_packed, depth=depth)
        if kind == 0:
            values.append("")
        return values

    def _vector_length(self, values: list[VmScalar]) -> int | None:
        if self.position + 4 > self.end:
            self.session.warn("Incorrect FPX VT_VECTOR size")
            return None
        count = self._integer()
        self.position += 4
        if not count:
            values.append("")
        return count

    def _numbers(self, name: str, count: int, values: list[VmScalar]) -> list[VmScalar]:
        size = FORMAT_SIZES[name] * count
        if self.position + size > self.end:
            self.session.warn(f"Incorrect FPX {name} size")
            return values
        value, _rational = read_value(
            self.data, self.position, name, count, size, self.session.byte_order
        )
        self.position += count * size + 3 & 0xFFFFFFFC
        if isinstance(value, str):
            return [*value.split(" ")]
        return [] if value is None else [value]

    def _items(
        self, base: int, count: int, values: list[VmScalar], *, is_packed: bool, depth: int
    ) -> None:
        name, size = _TYPES[base]
        length: int | None = None
        for _item in range(min(count, _MAX_ITEMS)):
            if self.position + size > self.end:
                self.session.warn(f"Truncated FPX {name} value")
                return
            if is_packed and length and length & 3:
                pad = 4 - (length & 3)
                if (
                    self.position + pad + size <= self.end
                    and self.data[self.position : self.position + pad] == b"\0" * pad
                ):
                    self.position += pad
            length = None
            if base == _VARIANT:
                kind = self._integer()
                self.position += size
                if depth > _MAX_NESTING:
                    return
                inner = self.read(kind, is_packed=is_packed, depth=depth + 1)
                if not inner:
                    return
                is_text = kind & 0x0FFF not in _NUMBERS
                separator = str(self.session.option("ListSep") or ", ") if is_text else " "
                values.append(
                    inner[0] if len(inner) == 1 else separator.join(map(perl_string, inner))
                )
                continue
            value: VmScalar = None
            if base in _TEXTS:
                length = self._integer() * (2 if base == _WIDE_TEXT else 1)
                if self.position + length + 4 > self.end:
                    self.session.warn(f"Truncated {name} value")
                    return
                start = self.position + 4
                value = self._text(self.data[start : start + length], is_wide=base == _WIDE_TEXT)
                self.position += length if is_packed else length + 3 & 0xFFFFFFFC
            elif base == _FILE_TIME:
                value = self._file_time()
            elif base == _DATE:
                days = struct.unpack_from(
                    "<d" if self.session.byte_order == "II" else ">d", self.data, self.position
                )[0]
                value = convert_unix_time([(days - 25569) * _DAY if days else days])
            elif base == _CLASS_ID:
                value = get_guid(self.data[self.position : self.position + size].decode("latin-1"))
            else:
                block = self._integer()
                if self.position + block + 4 > self.end:
                    self.session.warn(f"Truncated {name} value")
                    return
                start = self.position + 4
                value = self.data[start : start + block].decode("latin-1")
                self.position += block + 3 & 0xFFFFFFFC
            self.position += size
            values.append(value)

    def _text(self, data: bytes, *, is_wide: bool) -> str:
        text, order = data.decode("latin-1"), self.session.byte_order
        if is_wide:
            text = decode_text(text, "UTF16", order)
        elif self.code_page == _UTF16_PAGE:
            text = decode_text(text, "UTF16", "II")
        elif charset := CODE_PAGES.get(self.code_page):
            try:
                text = decode_text(text, charset, order)
            except LookupError:
                self.session.warn(f"Unsupported character set ({charset})")
        return text.split("\0", 1)[0]

    def _file_time(self) -> VmScalar:
        """Convert a time in units of 100 ns since 1601, or a duration."""
        value = 1e-7 * self._integer(8)
        if value <= 365 * _DAY:
            return value
        epoch = 134774 * _DAY
        value -= epoch
        if not 0 <= value <= _CENTURY:
            # some programs write the words in the wrong order
            high, low = struct.unpack_from(">II", self.data, self.position)
            other = (high + low * 4294967296) * 1e-7 - epoch
            if 0 < other < _CENTURY:
                value = other
            elif value < 0 < value + epoch:
                value += epoch
        return convert_unix_time([value])


def read_variant(session: Session, data: bytes) -> VmScalar:
    """Return a value that has its type before it, from a file of another format."""
    order, session.byte_order = session.byte_order, "II"
    values = _PropertyReader(session, data, 0, len(data)).read(_VARIANT, is_packed=True)
    session.byte_order = order
    return values[0] if values else None


def process_properties(session: Session, directory: Directory, table: TagTable) -> bool:
    data, start = directory.data, directory.start
    end = min(len(data), start + (directory.length or len(data) - start))
    if end - start < 48:
        session.warn("Truncated FPX properties")
        return False
    mark = get_integer(data, start, 2, session.byte_order)
    if mark == 0xFEFF:
        session.byte_order = "MM" if session.byte_order == "II" else "II"
    elif mark != 0xFFFE:
        session.warn("Bad FPX property byte order mark")
        return False
    position = get_integer(data, start + 44, 4, session.byte_order)
    if position < 48:
        session.warn("Bad FPX property section offset")
        return False
    for _section in range(2):
        if position + 8 > end:
            break
        size, count = (get_integer(data, position + at, 4, session.byte_order) for at in (0, 4))
        if not size:
            break
        if session.verbose is not None:
            session.verbose.directory("Property Info", count, size)
        if position + 8 + 8 * count > end:
            session.warn("Truncated property list")
            break
        _read_section(session, table, data, position, count, end)
        if not directory.follows_links:
            break
        position += size
    return True


def _read_section(
    session: Session, table: TagTable, data: bytes, position: int, count: int, end: int
) -> None:
    order = session.byte_order
    names: dict[int, TagInfo] = {}
    reader = _PropertyReader(session, data, 0, end)
    for index in range(count):
        entry = position + 8 + 8 * index
        tag, offset = (get_integer(data, entry + at, 4, order) for at in (0, 4))
        start = position + 4 + offset
        if start >= end:
            session.warn("Truncated property data")
            return
        kind = get_integer(data, position + offset, 4, order)
        if tag == 0:
            names = _read_dictionary(session, table, data, start, kind, end)
            continue
        reader.position = start
        values = reader.read(kind)
        if not values:
            session.warn("Error reading property value")
        value = values if len(values) > 1 else values[0] if values else None
        info = names.get(tag)
        tag_id = str(tag)
        if info is not None:
            tag_id = info.tag_id
        elif tag in {1, 0x80000000}:
            choice = session.choose(tag_table(f"{_PREFIX}SummaryInfo"), tag_id)
            info = choice if isinstance(choice, TagInfo) else None
            if tag == 1 and isinstance(value, int):
                value += 0x10000 if value < 0 else 0
                reader.code_page = value
        elif not table.tags(tag_id) and (masked := _masked_id(table, tag)) is not None:
            choice = session.choose(table, masked)
            info = choice if isinstance(choice, TagInfo) else None
        handle_tag(
            session,
            table,
            tag_id,
            value,
            data=data,
            start=start,
            size=max(0, min(reader.position, end) - start),
            info=info,
            format_name=_format_name(kind),
            index=index,
            extra=f", type={kind}",
        )


def _format_name(kind: int) -> str:
    """Return the name of the type of a property, for verbose output."""
    base, flags = kind & 0x0FFF, kind & 0xF000
    name = _NUMBERS.get(base) or (_TYPES[base][0] if base in _TYPES else f"Type {base}")
    return f"{name}|{_FLAGS.get(flags) or f'0x{flags:x}'}" if flags else name


def _masked_id(table: TagTable, tag: int) -> str | None:
    """Find a tag whose number has parts that vary."""
    for mask, tags in table.variables.items():
        if mask.isdigit() and isinstance(tags, dict) and tags.get(str(tag & int(mask))):
            return str(tag & int(mask))
    return None


def _read_dictionary(
    session: Session, table: TagTable, data: bytes, position: int, count: int, end: int
) -> dict[int, TagInfo]:
    """Read the names of the tags that a user defined."""
    order = "<II" if session.byte_order == "II" else ">II"
    names = {}
    for _index in range(count):
        if position + 8 > end:
            break
        tag, length = struct.unpack_from(order, data, position)
        position += 8 + length
        if position > end:
            break
        key = data[position - length : position].split(b"\0", 1)[0].decode("latin-1")
        if not key:
            continue
        if entries := table.tags(key):
            names[tag] = entries[0]
            continue
        name = re.sub(r"(^| )([a-z])", lambda match: match[2].upper(), key)
        if name := re.sub(r"[^-\w]", "", name, flags=re.ASCII):
            names[tag] = new_tag_info(table, key, tag_name(name))
            if session.verbose is not None:
                session.verbose.note(f"[adding {name}]")
    return names


def hyperlinks(session: Session, data: str) -> list[str] | None:
    """Return the addresses in a list of links. Source: sub ProcessHyperlinks."""
    content = data.encode("latin-1", "replace")
    if len(content) < 4:
        return None
    reader = _PropertyReader(session, content, 4, len(content))
    values: list[str] = []
    for _index in range(min(get_integer(content, 0, 4, session.byte_order), _MAX_ITEMS)):
        value = reader.read(_VARIANT)
        if not value:
            break
        values.append(perl_string(value[0]))
    links = []
    for index in range(0, len(values), 6):
        address, inner = [*values[index + 4 : index + 6], "", ""][:2]
        links.append(f"{address}#{inner}" if inner else address)
    return links


# --- streams in JPEG segments -----------------------------------------------------------------


@dataclass(slots=True)
class _Stream:
    name: str
    size: int
    info: TagInfo | None
    data: bytes | None = None


@dataclass(slots=True)
class SegmentStreams:
    """The FlashPix streams that are spread over the segments of a JPEG file.

    Source: sub ProcessFPXR.
    """

    session: Session
    streams: list[_Stream] = field(default_factory=list)
    preview: bytes = b""

    def read(self, data: bytes, *, is_last: bool) -> None:
        self._read_segment(data)
        if is_last:
            for stream in self.streams:
                if stream.data:
                    self._store(stream, stream.data)
            self.streams = []
            if self.preview:
                self.session.add_extra_tag("PreviewImage", self.preview.decode("latin-1"))
                self.preview = b""

    def _read_segment(self, data: bytes) -> None:
        warn = self.session.warn
        if len(data) < 13:
            warn("FPXR segment too small")
            return
        version, kind = data[5], data[6]
        if kind == 1:
            if version:
                warn(f"Untested FPXR version {version}")
            if self.streams:
                warn("Multiple FPXR contents lists")
            self.streams = self._contents(data) or []
        elif kind == 2:
            self._add_data(data)
        elif kind != 3:
            warn(f"Unknown FPXR segment (type {kind})")

    def _contents(self, data: bytes) -> list[_Stream] | None:
        """Return all streams, or ``None`` if something is wrong with the list."""
        streams: list[_Stream] = []
        table = tag_table(f"{_PREFIX}Main")
        position, count = 9, int.from_bytes(data[7:9])
        verbose = self.session.verbose
        if verbose is not None:
            verbose.directory("Contents List", count)
        for entry in range(count):
            if position + 4 > len(data):
                self.session.warn("Truncated FPXR contents")
                return None
            size = int.from_bytes(data[position : position + 4])
            match = re.compile(rb"(/\0(?:..)*?)\0\0", re.DOTALL).match(data, position + 5)
            if match is None:
                self.session.warn("Invalid FPXR stream name")
                return None
            name = match[1].decode("utf-16-le", "replace").encode("cp1252", "replace")
            position = match.end()
            if verbose is not None:
                shown = "storage" if size == 0xFFFFFFFF else f"{size} bytes"
                verbose.say(f"  |  {entry}) Name: '{name.decode('latin-1')}' [{shown}]")
            if size == 0xFFFFFFFF:
                position += 16
                if position > len(data):
                    self.session.warn("Truncated FPXR storage class ID")
                    return None
            stream_name = name.decode("latin-1").rsplit("/", 1)[-1]
            info = _numbered_tag(self.session, table, stream_name)
            streams.append(_Stream(stream_name, size, info))
        return streams

    def _add_data(self, data: bytes) -> None:
        index, offset = struct.unpack_from(">HI", data, 7)
        if index < len(self.streams):
            stream = self.streams[index]
            if stream.data is None:
                stream.data = data[13:]
            else:
                overlap = len(stream.data) - offset
                if overlap < 0 or len(data) - overlap < 13:
                    self.session.warn(f"Bad FPXR stream {index} offset", 1)
                    overlap = 0
                stream.data += data[13 + overlap :]
            if len(stream.data) >= stream.size:
                if self.session.verbose is not None:
                    place = f"FPXR stream {index}, {len(stream.data)} bytes"
                    self.session.verbose.say(f"  + [{place}]")
                if len(stream.data) > stream.size:
                    self.session.warn("Extra data in FPXR segment (truncated)")
                self._store(stream, stream.data[: stream.size])
                stream.data = None
        elif (
            index == 512 and len(data) > 60 and (self.preview or data[60:64] == b"\xff\xd8\xff\xdb")
        ):
            self.preview += data[60:]
        elif index != 255:
            self.session.warn(f"Unlisted FPXR segment (index {index})")

    def _store(self, stream: _Stream, data: bytes) -> None:
        table = tag_table(f"{_PREFIX}Main")
        text = data.decode("latin-1")
        handle_tag(self.session, table, stream.name, text, data=data, info=stream.info)


def _numbered_tag(session: Session, table: TagTable, name: str) -> TagInfo | None:
    """Find the tag of a stream that has a number after its name."""
    if table.tags(name):
        return None
    for pattern in (r"(.*) \d{6}", r"(.*)_[0-9a-f]{16}", r"(.*)_[0-9]{4}"):
        match = re.fullmatch(pattern, name, re.DOTALL)
        if match and table.tags(match[1]):
            choice = session.choose(table, match[1])
            return choice if isinstance(choice, TagInfo) else None
    return None


# --- compound files ---------------------------------------------------------------------------

_SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_HEADER_SIZE = 512
_END_OF_CHAIN = 0xFFFFFFFE
_FREE = 0xFFFFFFFF
_STREAM, _ROOT = 2, 5
_EMBEDDED_IMAGE = re.compile(rb"(.{19,40})(\xff\xd8\xff\xe0|\x89PNG\r\n\x1a\n)", re.DOTALL)
_EMBEDDED_NAME = b"\0\x80\0\0\x01\0\0\0\x0e\0"
_ENTRY_TYPES = ("INVALID", "STORAGE", "STREAM", "LOCKBYTES", "PROPERTY", "ROOT")
_FILE_TYPES = frozenset(
    [
        "DOC",
        "DOCX",
        "DOCM",
        "DOT",
        "DOTX",
        "DOTM",
        "POT",
        "POTX",
        "POTM",
        "PPS",
        "PPSX",
        "PPSM",
        "PPT",
        "PPTX",
        "PPTM",
        "THMX",
        "XLA",
        "XLAM",
        "XLS",
        "XLSX",
        "XLSM",
        "XLSB",
        "XLT",
        "XLTX",
        "XLTM",
        "FLA",
        "VSD",
    ]
)
_PROGRAMS = (("Excel", "XLS"), ("PowerPoint", "PPT"), ("Word", "DOC"), ("^3ds Max", "MAX"))


@dataclass(slots=True)
class _Node:
    """An entry in the directory of a compound file."""

    left: int | None = None
    right: int | None = None
    child: int | None = None
    # numbers of the documents it is in; None before it is known
    documents: tuple[int, ...] | None = None
    is_numbered: bool = False


def compound_file_type(extension: str) -> str:
    return extension if extension in _FILE_TYPES else "FPX"


def is_compound_file(file: FileData) -> bool:
    return len(file) >= _HEADER_SIZE and file[0 : len(_SIGNATURE)] == _SIGNATURE


def read_compound_file(session: Session, file: FileData) -> bool:
    if not is_compound_file(file):
        return False
    header = file[0:_HEADER_SIZE]
    order = session.byte_order = "MM" if header[0x1C:0x1E] == b"\xff\xfe" else "II"
    reader = _CompoundReader(session, file, header)
    with session.directory("FPX", in_path=False):
        session.byte_order = order
        reader.read()
    if session.text("FileType") == "FPX":
        program = session.text("CompObjUserType") or session.text("Software")
        for pattern, file_type in _PROGRAMS:
            if re.search(pattern, program):
                session.override_file_type(file_type)
                break
    session.byte_order = order
    _read_document_tables(session)
    if any(name.startswith("IeImg_rect") for name in session.fields):
        session.warn("Image positions exist without corresponding images")
    return True


def process_compound_file(session: Session, directory: Directory, _table: TagTable) -> bool:
    """Read a FlashPix file that is inside another one. Source: sub ProcessFPX."""
    return read_compound_file(session, directory.data)


def _sector_size(exponent: int) -> int:
    """Return a power of two. Perl has only 64 bits for it."""
    return 1 << exponent if exponent < 64 else 0


class _CompoundReader:
    def __init__(self, session: Session, file: FileData, header: bytes) -> None:
        self._session = session
        self._file = file
        self._header = header
        self._order = session.byte_order
        self._sector = _sector_size(self._get(header, 0x1E, 2))
        self._mini_sector = _sector_size(self._get(header, 0x20, 2))
        self._start = max(self._sector, _HEADER_SIZE)
        self._fat = b""
        self._mini_fat = b""
        self._mini_stream: bytes | None = None
        self._nodes: dict[int, _Node] = {}
        # tags by the entry they are from
        self._entry_of: dict[int, int] = {}
        # the number that is the name of the next stream with something embedded
        self._next_embedded = 0

    def _get(self, data: bytes, offset: int, size: int = 4) -> int:
        return get_integer(data, offset, size, self._order)

    def _error(self, message: str) -> None:
        self._session.add_extra_tag("Error", message)

    def read(self) -> None:
        verbose = self._session.verbose
        if verbose is not None:
            self._show_header(verbose)
        if not self._read_allocation_table():
            return
        mini_fat = self._chain(self._get(self._header, 0x3C))
        directory = self._chain(self._get(self._header, 0x30))
        if mini_fat is None or directory is None:
            self._error("Error reading mini-FAT or directory stream")
            return
        self._mini_fat = mini_fat
        if verbose is not None:
            for name, data in (
                ("FAT", self._fat),
                ("Mini-FAT", mini_fat),
                ("Directory", directory),
            ):
                verbose.say(f"  {name} [{len(data)} bytes]:")
                verbose.dump(data)
            verbose.enter()
            verbose.directory("FPX", size=len(directory))
        for index in range(len(directory) // 128):
            if not self._read_entry(index, directory[index * 128 : index * 128 + 128]):
                break
        self._number_documents()

    def _show_header(self, verbose: VerboseOutput) -> None:
        number = [self._get(self._header, at) for at in range(0x2C, 0x4C, 4)]
        fat, directory, _unused, cutoff, mini_start, mini_count, dif_start, dif_count = number
        verbose.say(f"  Sector size={self._sector}\n  FAT: Count={fat}")
        verbose.say(f"  DIR: Start={directory}")
        place = f"Start={mini_start} Count={mini_count} Cutoff={cutoff}"
        verbose.say(f"  MiniFAT: Mini-sector size={self._mini_sector} {place}")
        verbose.say(f"  DIF FAT: Start={dif_start} Count={dif_count}")

    def _read_allocation_table(self) -> bool:
        warn, sector = self._session.warn, self._sector
        block, position, end = self._header, 0x4C, _HEADER_SIZE
        next_block = self._get(self._header, 0x44)
        expected, limit = self._get(self._header, 0x2C), self._get(self._header, 0x48)
        seen: set[int] = set()
        parts = []
        while True:
            for at in range(position, end - 3, 4):
                number = self._get(block, at)
                if number == _FREE:
                    continue
                offset = number * sector + self._start
                part = self._file[offset : offset + sector]
                if len(part) < sector:
                    self._error(f"Error reading FAT from sector {number}")
                    return False
                parts.append(part)
            if next_block >= _END_OF_CHAIN:
                break
            if len(seen) >= limit:
                warn("Unterminated DIF FAT")
                break
            if next_block in seen:
                warn("Cyclical reference in DIF FAT")
                break
            offset = next_block * sector + self._start
            block = self._file[offset : offset + sector]
            if len(block) < sector:
                self._error(f"Error reading DIF sector {next_block}")
                return False
            seen.add(next_block)
            position, end = 0, sector - 4
            next_block = self._get(block, end)
        if len(parts) != expected:
            warn(f"Bad number of FAT sectors (expected {expected} but found {len(parts)})")
        self._fat = b"".join(parts)
        return True

    def _chain(self, number: int, *, is_mini: bool = False) -> bytes | None:
        """Join the sectors of a stream. Small ones are in a stream of their own."""
        table = self._mini_fat if is_mini else self._fat
        source: FileData = (self._mini_stream or b"") if is_mini else self._file
        size, start = (self._mini_sector, 0) if is_mini else (self._sector, self._start)
        seen: set[int] = set()
        parts = []
        while number < _END_OF_CHAIN:
            offset = number * size + start
            part = source[offset : offset + size]
            if number in seen or len(part) < size or number * 4 > len(table) - 4:
                return None
            seen.add(number)
            parts.append(part)
            number = self._get(table, number * 4)
        return b"".join(parts)

    def _read_entry(self, index: int, entry: bytes) -> bool:
        session, kind = self._session, entry[0x42]
        if kind == 0:
            return True
        if kind > _ROOT:
            session.warn(f"Invalid directory entry type {kind}")
            return False
        length = min(self._get(entry, 0x40, 2), 32) * 2
        text = entry[:length].decode("utf-16-le", "replace").split("\0", 1)[0]
        name = text.encode("cp1252", "replace").decode("latin-1")
        reads_embedded = session.has_option("ExtractEmbedded")
        if name == "0" and not reads_embedded:
            session.warn("Use the ExtractEmbedded option to extract embedded information", 3)
        first, size = self._get(entry, 0x74), self._get(entry, 0x78)
        if not self._mini_stream:
            self._mini_stream = self._chain(first)
            if self._mini_stream is None:
                session.warn("Error loading Mini-FAT stream")
                return False
        left, right, child = (
            None if link == _FREE else link
            for link in (self._get(entry, at) for at in (0x44, 0x48, 0x4C))
        )
        self._nodes[index] = _Node(left, right, child)
        table = tag_table(f"{_PREFIX}Main")
        info = _numbered_tag(session, table, name)
        if info is None and table.tags(name):
            choice = session.choose(table, name)
            info = choice if isinstance(choice, TagInfo) else None
        is_embedded = info is None and reads_embedded and name == f"{self._next_embedded:x}"
        self._next_embedded += is_embedded
        verbose = session.verbose
        if verbose is None and not is_embedded and (info is None or kind not in {_STREAM, _ROOT}):
            return True
        data: bytes | None = self._mini_stream if kind == _ROOT else b""
        if kind == _STREAM and size:
            data = self._chain(first, is_mini=size < self._get(self._header, 0x38))
            if data is None:
                session.warn(f"Error reading {'unknown' if info is None else info.name} stream")
        if verbose is not None:
            _show_entry(
                verbose, index, entry[0x43], kind, name, info, self._nodes[index], data, size
            )
        if data and (is_embedded or info is not None):
            found = session.found_count
            if info is not None:
                self._store(name, info, table, data, size)
            elif size > len(data):
                session.warn("Truncated object")
            else:
                self._store_embedded(table, data[:size])
            for number in range(found + 1, session.found_count + 1):
                self._entry_of[number] = index
        return True

    def _store_embedded(self, table: TagTable, data: bytes) -> None:
        """Store an image, or the name of a file, from a document of PNG Plus."""
        if image := _EMBEDDED_IMAGE.match(data):
            tag, value = (
                "_eeJPG" if image[2].startswith(b"\xff") else "_eePNG",
                data[image.end(1) :],
            )
            handle_tag(self._session, table, tag, value.decode("latin-1"))
        elif data.startswith(_EMBEDDED_NAME) and 18 < 18 + data[17] <= len(data):
            name = decode_text(data[18 : 18 + data[17]].decode("latin-1"), "UTF16", "II")
            handle_tag(self._session, table, "_eeLink", name)

    def _store(self, name: str, info: TagInfo, table: TagTable, data: bytes, size: int) -> None:
        session = self._session
        if info.sub_directory is not None:
            directory = Directory(
                data=data,
                length=len(data),
                may_repeat=True,
                tag_info=info,
                # the section with user-defined properties
                follows_links=True if info.has("Multi") else None,
            )
            reader = info.sub_directory.get("ProcessProc", "")
            process_directory(session, directory, sub_table(info, table), reader)
        elif size > len(data):
            session.warn("Truncated object")
        elif match := re.fullmatch(r"IeImg_0*(\d+)", name):
            with session.new_document():
                session.found(info, data[:size].decode("latin-1"))
                for tag in ("rect", "class"):
                    key = f"IeImg_{tag}{match[1]}"
                    if value := session.fields.pop(key, None):
                        handle_tag(session, table, f"IeImg_{tag}", perl_string(_plain(value)))
        else:
            session.found(info, data[:size].decode("latin-1"))

    def _number_documents(self) -> None:
        """Give the tags of embedded documents the numbers of these."""
        tags = self._session.tags
        _number_nodes(self._nodes)
        preferred = []
        for key, tag in tags.items():
            node = self._nodes.get(self._entry_of.get(int(tag.order), -1))
            if node is not None and node.documents:
                tag.document = "-".join(map(str, node.documents))
                if " " not in key:
                    preferred.append(key)
        for key in preferred:
            number = 1
            while (other := f"{key} ({number})") in tags:
                if not tags[other].document:
                    self._session.swap(key, other)
                    break
                number += 1


def _show_entry(
    verbose: VerboseOutput,
    index: int,
    flags: int,
    kind: int,
    name: str,
    info: TagInfo | None,
    node: _Node,
    data: bytes | None,
    size: int,
) -> None:
    """Tell about an entry in the directory of a compound file."""
    extra = " (Ministream)" if kind == _ROOT else ""
    extra += f" Type={_ENTRY_TYPES[kind]} Flags={('Red', 'Black')[flags] if flags < 2 else flags}"
    for label, link in (("Left", node.left), ("Right", node.right), ("Child", node.child)):
        extra += "" if link is None else f" {label}={link}"
    if kind in {_STREAM, _ROOT}:
        extra += f" Size={size}"
    is_number = info is None and re.fullmatch(r"[0-9a-f]{1,3}", name) is not None
    content = data or b""
    verbose.tag(
        name,
        info,
        content.decode("latin-1"),
        data=content,
        index=index,
        extra=extra,
        name=f"Unknown_0x{name}" if is_number else "",
    )


def _plain(value: FieldValue) -> VmScalar:
    return value if isinstance(value, str) else None


def _number_nodes(nodes: dict[int, _Node]) -> None:
    """Number the documents inside others. Source: sub SetDocNum, without recursion."""
    # index, numbers, counters, whether it holds data on a document, and if its siblings are done
    pending: list[tuple[int, tuple[int, ...] | None, dict[int, int] | None, bool, bool]] = [
        (0, None, None, False, False)
    ]
    while pending:
        index, numbers, used, is_storage, is_child_next = pending.pop()
        node = nodes.get(index)
        if node is None:
            continue
        if not is_child_next:
            if node.is_numbered:
                continue
            node.is_numbered, node.documents = True, numbers
            pending.append((index, numbers, used, is_storage, True))
            pending += [
                (sibling, numbers, used, is_storage, False)
                for sibling in (node.right, node.left)
                if sibling
            ]
        elif node.child is not None:
            used = {} if used is None else used
            inner = list(numbers or ())
            if is_storage:
                inner.append(used.setdefault(len(inner), 0))
            elif inner:
                used[len(inner) - 1] = inner[-1] = used.get(len(inner) - 1, 0) + 1
            pending.append((node.child, tuple(inner), used, not is_storage, False))


# --- contents of streams ----------------------------------------------------------------------


def process_contents(session: Session, directory: Directory, table: TagTable) -> bool:
    data = directory.data
    is_flash = re.match(rb"..\0+\xff\xff\x01\0\x0d\0CDocumentPage", data, re.DOTALL) is not None
    vignette = re.match(rb"\0{4}.(.{1,255})\x60\xa1\x3f\x22\0{5}(.{8})", data, re.DOTALL)
    if vignette is not None and not is_flash:
        _read_vignette(session, table, data, vignette)
    begin = re.search(
        rb"<\0\?\0x\0p\0a\0c\0k\0e\0t\0 \0b\0e\0g\0i\0n\0=\0['\"](\0\xff\xfe|\xfe\xff)", data
    )
    if begin is not None:
        start = begin.end() - 36
        finish = re.compile(
            rb"<\0\?\0x\0p\0a\0c\0k\0e\0t\0 \0e\0n\0d\0=\0['\"]\0[wr]\0['\"]\0\?\0>\0?"
        ).search(data, begin.end())
        if finish is not None:
            inner = replace(directory, start=start, length=finish.end() - start)
            process_xmp(session, inner, table)
            shown = session.tags.get("Format")
            if shown is not None and shown.raw == "application/vnd.adobe.fla":
                is_flash = True
    if is_flash:
        session.override_file_type("FLA")
    return True


def _read_vignette(session: Session, table: TagTable, data: bytes, start: re.Match[bytes]) -> None:
    session.override_file_type("VNT", "image/x-vignette")
    width, height = struct.unpack("<II", start[2])
    session.add_extra_tag("ImageWidth", width)
    session.add_extra_tag("ImageHeight", height)
    handle_tag(session, table, "OriginalFileName", start[1].decode("latin-1"))
    header = re.compile(rb"\x01\0{4}(.{12})", re.DOTALL).match(data, start.end())
    if header is None:
        return
    position, size = header.end(), int.from_bytes(header[1][8:12], "little")
    if size and position + size < len(data):
        block = data[position : position + size].decode("latin-1")
        session.add_extra_tag("ICC_Profile", block)
        position += size
    pattern = re.compile(
        rb"\x0bTargetRole1(?:.\x80|\xff\xff.\0.\0Vn(\w+))\0\0\x01.{4}(.{24})", re.DOTALL
    )
    for match in pattern.finditer(data, position):
        number, *corners = struct.unpack("<I4x4I", match[2])
        if number == _FREE:
            continue
        if f"IeImg_rect{number}" in session.fields:
            session.warn("Duplicate image index")
        session.fields[f"IeImg_rect{number}"] = " ".join(map(str, corners))
        if match[1]:
            session.fields[f"IeImg_class{number}"] = match[1].decode("latin-1")


def process_word_document(session: Session, directory: Directory, table: TagTable) -> bool:
    data, order = directory.data, session.byte_order
    if len(data) <= 2 or get_integer(data, 0, 2, order) != 0xA5EC:
        session.warn("Invalid FIB signature", 1)
        return False
    process_binary_data(session, directory, table)
    position = 32
    for size in (2, 4):
        if position + 2 > len(data):
            return False
        position += 2 + get_integer(data, position, 2, order) * size
    if position + 2 > len(data):
        return False
    count = get_integer(data, position, 2, order)
    position += 2
    if position + count * 8 > len(data):
        return False
    offsets: list[VmScalar] = []
    for at in (0xF8, 0x120, 0x238):
        if at + 8 > count * 8:
            break
        offsets += [get_integer(data, position + at + half, 4, order) for half in (0, 4)]
    tables = tag_table(f"{_PREFIX}DocTable")
    handle_tag(session, tables, "ModifyDate", data=data, start=position + 0x2B8, size=8)
    handle_tag(session, tables, "TableOffsets", offsets)
    return True


def _copies(session: Session, name: str) -> Iterator[str]:
    key, number = name, 0
    while key in session.tags:
        yield key
        number += 1
        key = f"{name} ({number})"


def _read_document_tables(session: Session) -> None:
    """Read the parts of a Word document that only its header tells how to find."""
    table = tag_table(f"{_PREFIX}DocTable")
    for key in list(_copies(session, "TableOffsets")):
        offsets, document = session.tags[key].raw, session.tags[key].document

        def in_document(name: str, wanted: str = document) -> VmScalar:
            for copy in _copies(session, name):
                tag = session.tags[copy]
                if tag.document == wanted and isinstance(tag.raw, (str, int)):
                    return tag.raw
            return None

        flags = in_document("DocFlags")
        if flags is None or not isinstance(offsets, list):
            continue
        content = in_document("Table1" if int(perl_string(flags)) & 0x200 else "Table0")
        if content is None:
            continue
        data = perl_string(content).encode("latin-1", "replace")
        if document:
            session.fields["DOC_NUM"] = document
        numbers = [_plain_number(offset) for offset in offsets]
        parts = zip(
            ("DOP", "CommentByBlock", "LastSavedByBlock"), numbers[::2], numbers[1::2], strict=False
        )
        for tag, start, size in parts:
            if size and start + size <= len(data):
                handle_tag(session, table, tag, data=data, start=start, size=size)
        session.fields.pop("DOC_NUM", None)
    for name in ("TableOffsets", "Table0", "Table1"):
        for key in list(_copies(session, name)):
            del session.tags[key]


def _plain_number(value: VmScalar) -> int:
    return value if isinstance(value, int) else 0


def _counted_text(session: Session, data: bytes, position: int, end: int) -> tuple[str, int] | None:
    if position + 2 > end:
        return None
    size = 2 * get_integer(data, position, 2, session.byte_order)
    position += 2
    if position + size > end:
        return None
    text = data[position : position + size].decode("latin-1")
    return decode_text(text, "UTF16", session.byte_order), position + size


def process_comment_by(session: Session, directory: Directory, table: TagTable) -> bool:
    position, end = directory.start, directory.start + directory.length
    if session.verbose is not None:
        session.verbose.directory(directory.name)
    while position + 2 < end:
        author = _counted_text(session, directory.data, position, end)
        if author is None:
            break
        text, position = author
        handle_tag(session, table, "CommentBy", text)
    return True


def process_last_saved_by(session: Session, directory: Directory, table: TagTable) -> bool:
    data, position = directory.data, directory.start
    end = position + directory.length
    if position + 6 > end:
        return False
    if session.verbose is not None:
        session.verbose.directory(directory.name)
    count = get_integer(data, position + 2, 2, session.byte_order)
    position += 6
    while count >= 2:
        author = _counted_text(session, data, position, end)
        path = None if author is None else _counted_text(session, data, author[1], end)
        if author is None or path is None:
            break
        position = path[1]
        handle_tag(session, table, "LastSavedBy", f"{author[0]} ({path[0]})")
        count -= 2
    return True
