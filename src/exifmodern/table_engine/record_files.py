"""Read files that are lists of records: DICOM, Zeiss CZI, Palm databases, TNEF and Flash.

Each reader names its source, a sub in a module of ../exiftool/lib/Image/ExifTool.
"""

from __future__ import annotations

lazy import re
lazy import struct
lazy import uuid
lazy import zlib
lazy from dataclasses import replace
lazy from functools import lru_cache

lazy from exifmodern.exiftool_compat.core import convert_unix_time
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
    VmScalar,
    VmValue,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import (
    Directory,
    handle_tag,
    new_tag,
    process_directory,
)
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.flashpix import CODE_PAGES
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import (
    Lookup,
    TagInfo,
    TagTable,
    new_tag_info,
    package_hash,
    tag_name,
    tag_table,
)
lazy from exifmodern.table_engine.values import (
    FORMAT_SIZES,
    ByteOrder,
    FileData,
    Stream,
    get_integer,
    read_value,
)
lazy from exifmodern.table_engine.xmp import XmlReader, decode_packet

_PREFIX = "Image::ExifTool::"
_MAX_INFLATED = 0x10000000


# --- DICOM ------------------------------------------------------------------------------------

_LONG_KINDS = frozenset({"OB", "OW", "OF", "SQ", "UT", "UN"})
# elements that never tell their kind
_PLAIN_ELEMENTS = frozenset({"FFFE,E000", "FFFE,E00D", "FFFE,E0DD"})
_DICOM_FORMATS = {
    "FD": "double",
    "FL": "float",
    "OB": "int8u",
    "OF": "float",
    "OW": "int16u",
    "SL": "int32s",
    "SS": "int16s",
    "UL": "int32u",
    "US": "int16u",
}
# parts of an element's number that a table entry can leave open
_PATTERNS = (
    (r"^(..)..", r"\1xx"),
    (r"..$", "xx"),
    (r".(.)$", r"x\1"),
    (r"...(.)$", r"xxx\1"),
    (r"....$", "xxxx"),
)
_DICOM_DATES = {
    "DA": (r"^ *(\d{4})(\d{2})(\d{2})", r"\1:\2:\3"),
    "TM": (r"^ *(\d{2})(\d{2})(\d{2}[^ ]*)", r"\1:\2:\3"),
    "DT": (r"^ *(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2}[^ ]*)", r"\1:\2:\3 \4:\5:\6"),
}
_KIND = re.compile(r"[A-Z]{2}")
_SYNTAX = re.compile(r"1\.2\.840\.10008\.1\.2(\.\d+)?(\.\d+)?", re.ASCII)


def read_dicom(session: Session, file: FileData, extension: str) -> bool:
    """Source: DICOM.pm, sub ProcessDICOM."""
    head = file[0:12]
    if len(head) < 12 or len(file) < 132:
        return False
    if file[128:132] == b"DICM":
        session.byte_order = "II"
        set_file_type(session, extension, "DICOM")
        _DicomReader(session, file, 132, is_plain=False).read()
        return True
    for order in ("II", "MM"):
        is_plain = _is_plain_dicom(head, order)
        if is_plain is not None:
            session.byte_order = order
            set_file_type(session, extension, "ACR")
            _DicomReader(session, file, 0, is_plain=is_plain).read()
            return True
    return False


def _is_plain_dicom(head: bytes, order: ByteOrder) -> bool | None:
    """Whether elements do not tell their kind, or ``None`` if this is another format."""
    group, element = get_integer(head, 0, 2, order), get_integer(head, 2, 2, order)
    if not 2 <= group <= 8 or group & 1 or element > 0x20:
        return None
    kind = head[4:6].decode("latin-1")
    is_plain = _KIND.fullmatch(kind) is None
    if is_plain:
        size = get_integer(head, 4, 4, order)
    elif kind in _LONG_KINDS:
        if head[6:8] != b"\0\0":
            return None
        size = get_integer(head, 8, 4, order)
    else:
        if not element and kind != "UL":
            return None
        size = get_integer(head, 6, 2, order)
    return None if size > 64 or (not element and size != 4) else is_plain


# the element after the last one of a list
_END_OF_ITEMS = "FFFE,E00D"


class _DicomReader:
    def __init__(self, session: Session, file: FileData, start: int, *, is_plain: bool) -> None:
        self._session = session
        self._stream = Stream(file, start)
        self._is_plain = is_plain
        self._table = tag_table(f"{_PREFIX}DICOM::Main")
        self._identifiers = package_hash(f"{_PREFIX}DICOM::uid")
        # tags whose values were identifiers with a name
        self._named: set[str] = set()
        self._syntax = ""
        self._header_end = 0
        # how much of the file is before the content of a compressed one
        self._removed = 0

    def read(self) -> None:
        while True:
            head = self._stream.read(8)
            if len(head) < 8:
                return
            group = get_integer(head, 0, 2, self._session.byte_order)
            in_header = group == 2 and (
                not self._header_end or self._stream.position <= self._header_end
            )
            if self._syntax and not in_header:
                try:
                    head = self._use_syntax(head)
                except zlib.error:
                    self._session.warn("Error inflating compressed data stream")
                    return
            if not head or not self._read_element(head):
                self._session.warn("Error reading DICOM file (corrupted?)")
                return

    def _use_syntax(self, head: bytes) -> bytes:
        """Change how elements are read after the header.

        Return the start of the current element, or nothing if reading cannot go on.
        """
        match = _SYNTAX.match(self._syntax)
        if match is None:
            self._session.warn(f"Unrecognized transfer syntax {self._syntax}")
            return b""
        self._syntax = ""
        if match[1] is None:
            self._is_plain = True
        elif match[1] == ".2":
            self._session.byte_order = "MM"
        elif match[1] == ".1" and match[2] == ".99":
            data = self._stream.data
            start = self._stream.position - 8
            content = zlib.decompressobj(-zlib.MAX_WBITS).decompress(
                data[start : len(data)], _MAX_INFLATED
            )
            self._stream = Stream(content)
            # ExifTool counts on from the place in the file
            self._removed = start
            head = self._stream.read(8)
            return head if len(head) == 8 else b""
        return head

    def _read_element(self, head: bytes) -> bool:
        session, order = self._session, self._session.byte_order
        group, element = get_integer(head, 0, 2, order), get_integer(head, 2, 2, order)
        tag = f"{group:04X},{element:04X}"
        if self._is_plain or tag in _PLAIN_ELEMENTS:
            kind, size = "", get_integer(head, 4, 4, order)
        else:
            kind = head[4:6].decode("latin-1")
            if not _KIND.fullmatch(kind):
                return False
            size = get_integer(head, 6, 2, order)
            if kind in _LONG_KINDS:
                long_size = self._stream.read(4)
                if len(long_size) < 4:
                    return False
                # the items of a sequence follow like other elements
                size = 0 if kind == "SQ" else get_integer(long_size, 0, 4, order)
        verbose = session.verbose
        if size == 0xFFFFFFFF:
            size = 0
            if verbose is not None:
                verbose.note("+ [List of items]")
                verbose.enter()
        position = self._stream.position + self._removed
        data = self._stream.read(size)
        if len(data) < size:
            return False
        tag = self._known_tag(tag, group, element)
        entries = self._table.tags(tag)
        if entries and not kind:
            kind = entries[0].text("VR") or "  "
        if not element:
            kind = "UL"
        value = self._value(kind, data, entries[0].name if entries else "unknown")
        if group == 2:
            if not element:
                self._header_end = self._stream.position + to_integer(value)
            elif element == 0x10:
                self._syntax = perl_string(value)
        if not entries and verbose is None:
            return True
        choice = session.choose(self._table, tag) if entries else None
        info = choice if isinstance(choice, TagInfo) else None
        if info is not None and kind == "UI" and isinstance(value, str):
            if value in self._identifiers:
                self._named.add(tag)
            if tag in self._named:
                info = replace(info, print_conv=Lookup(self._identifiers, None, None))
        format_name = _DICOM_FORMATS.get(kind) or ("" if size > 1024 else "string")
        shown = data
        if kind not in _DICOM_FORMATS and not size & 1:
            shown = data.removesuffix(b" ")
        handle_tag(
            session,
            self._table,
            tag,
            value,
            info=info,
            data=shown,
            start=0,
            size=size,
            data_position=position,
            format_name=format_name,
            extra=f" ({kind})",
        )
        if verbose is not None and tag == _END_OF_ITEMS:
            verbose.leave()
        return True

    def _known_tag(self, tag: str, group: int, element: int) -> str:
        if self._table.tags(tag):
            return tag
        for pattern, replacement in _PATTERNS:
            other = re.sub(pattern, replacement, tag)
            if self._table.tags(other):
                return other
        if self._session.unknown_level:
            name = f"DICOM_{group:04X}_{element:04X}" if element else f"Group{group:04X}_Length"
            info = new_tag_info(self._table, tag, name, unknown=1)
            shown = f"DICOM {tag}" if element else f"Group {group:04X} Length"
            info.properties["Description"] = shown
            self._table.add(info)
        return tag

    def _value(self, kind: str, data: bytes, name: str) -> VmScalar:
        size, format_name = len(data), _DICOM_FORMATS.get(kind)
        if format_name is None and not size & 1:
            data = data.removesuffix(b" ")
        if size > 1024:
            is_shown = self._session.wants_data(name)
            shown = data.decode("latin-1") if is_shown else f"Binary data {size} bytes"
            return ScalarReferenceValue(shown)
        order = self._session.byte_order
        if format_name is not None:
            value, _rational = read_value(data, 0, format_name, None, size, order)
            return "" if value is None else value
        text = data.decode("latin-1")
        if kind in _DICOM_DATES:
            pattern, replacement = _DICOM_DATES[kind]
            return re.sub(pattern, replacement, text, flags=re.ASCII)
        if kind == "AT" and size == 4:
            return f"{get_integer(data, 0, 2, order):04X},{get_integer(data, 2, 2, order):04X}"
        if kind == "UI":
            return text.partition("\0")[0]
        if kind in {"AE", "CS", "DS", "IS", "LO", "PN", "SH"}:
            return text.strip(" ")
        return text.rstrip(" ") if kind in {"LT", "ST", "UT"} else text


# --- Zeiss CZI --------------------------------------------------------------------------------


@lru_cache(maxsize=4096)
def _short_name(name: str) -> str:
    """Shorten the name of a tag. The names of all files are the same, and each takes 40 steps."""
    session = Session(file_type="", tiff_type="")
    code = "Image::ExifTool::ZISRAW::ShortenTagNames($val)"
    return perl_string(session.evaluate(code, {"$val": name}))


def read_czi(session: Session, file: FileData, extension: str) -> bool:
    """Source: ZISRAW.pm, sub ProcessCZI."""
    head = file[0:100]
    if len(head) < 100:
        return False
    set_file_type(session, extension)
    session.byte_order = "II"
    directory = Directory(data=head, length=len(head))
    process_directory(session, directory, tag_table(f"{_PREFIX}ZISRAW::Main"))
    position = get_integer(head, 92, 8, "II")
    if not position:
        return True
    head = file[position : position + 288]
    size = get_integer(head, 32, 4, "II")
    if len(head) < 288:
        session.warn("Error reading metadata header")
        return False
    if not head.startswith(b"ZISRAWMETADATA\0\0"):
        session.warn("Invalid metadata header")
        return False
    if size >= 200000000:
        session.warn("Metadata section too large. Ignoring")
        return False
    data = file[position + 288 : position + 288 + size]
    if not data:
        session.warn("Error reading XML metadata")
        return False
    session.add_extra_tag("XML", data.decode("latin-1"))

    unnamed = frozenset({"ImageDocument", "Metadata", "Information"})
    table = tag_table(f"{_PREFIX}XMP::XML")
    with session.directory("File"):
        text = decode_packet(session, data, table)
        XmlReader(session, table, unnamed=unnamed, shorten=_short_name).read(text)
    return True


# --- Palm -------------------------------------------------------------------------------------

_PALM_KINDS = frozenset(
    [
        ".pdfADBE",
        "TEXtREAd",
        "BVokBDIC",
        "DB99DBOS",
        "PNRdPPrs",
        "DataPPrs",
        "vIMGView",
        "PmDBPmDB",
        "InfoINDB",
        "ToGoToGo",
        "SDocSilX",
        "JbDbJBas",
        "JfDbJFil",
        "DATALSdb",
        "Mdb1Mdb1",
        "BOOKMOBI",
        "DataPlkr",
        "DataSprd",
        "SM01SMem",
        "TEXtTlDc",
        "InfoTlIf",
        "DataTlMl",
        "DataTlPt",
        "dataTDBP",
        "TdatTide",
        "ToRaTRPW",
        "zTXTGPlm",
        "BDOCWrdS",
    ]
)


def read_palm(session: Session, file: FileData, extension: str) -> bool:
    """Source: Palm.pm, sub ProcessPDB."""
    head = file[0:86]
    kind = head[60:68].decode("latin-1")
    if len(head) < 86 or kind not in _PALM_KINDS:
        return False
    is_book = kind == "BOOKMOBI"
    set_file_type(session, extension, "MOBI" if is_book else "PDB")
    session.byte_order = "MM"
    process_directory(
        session, Directory(data=head, length=len(head)), tag_table(f"{_PREFIX}Palm::Main")
    )
    if is_book and get_integer(head, 76, 2, "MM"):
        _read_book(session, file, get_integer(head, 78, 4, "MM"))
    return True


def _read_book(session: Session, file: FileData, start: int) -> None:
    head = file[start : start + 274]
    if len(head) < 274:
        session.warn("Truncated MOBI header")
        return
    if head[16:20] != b"MOBI":
        session.warn("Invalid MOBI header")
        return
    process_directory(
        session,
        Directory(data=head, length=len(head), may_repeat=True),
        tag_table(f"{_PREFIX}Palm::MOBI"),
    )
    charset = CODE_PAGES.get(int(session.text("CodePage") or 0), "UTF8")
    position, size = start + get_integer(head, 84, 4, "MM"), get_integer(head, 88, 4, "MM")
    name = file[position : position + size]
    if (tag := session.tags.get("BookName")) is not None:
        text = name.decode("latin-1") if len(name) == size else "<err>"
        tag.raw = decode_text(text, charset, "MM")
    if not get_integer(head, 128, 4, "MM") & 0x40:
        return
    position = start + get_integer(head, 20, 4, "MM") + 16
    head = file[position : position + 12]
    size = get_integer(head, 4, 4, "MM")
    if not head.startswith(b"EXTH") or size <= 12:
        session.warn("Invalid MOBI extended header")
        return
    data = file[position + 12 : position + size]
    if len(data) < size - 12:
        session.warn("Truncated MOBI extended header")
        return
    count = get_integer(head, 8, 4, "MM")
    _read_book_details(session, data, charset, count, position + 12)


def _read_book_details(
    session: Session, data: bytes, charset: str, count: int, data_position: int
) -> None:
    """Source: sub ProcessEXTH."""
    table = tag_table(f"{_PREFIX}Palm::EXTH")
    position = index = 0
    with session.directory("Palm"):
        if session.verbose is not None:
            session.verbose.directory("EXTH", count, len(data))
        while position + 8 <= len(data):
            tag, size = (
                get_integer(data, position, 4, "MM"),
                get_integer(data, position + 4, 4, "MM"),
            )
            if size < 8 or position + size > len(data):
                return
            key = handle_tag(
                session,
                table,
                str(tag),
                data=data,
                start=position + 8,
                size=size - 8,
                data_position=data_position,
                index=index,
            )
            index += 1
            if key is not None and isinstance(value := session.tags[key].raw, str):
                session.tags[key].raw = decode_text(value, charset, "MM")
            position += size


# --- TNEF -------------------------------------------------------------------------------------

_ATTACHMENT, _ATTACHMENT_END = 0x069002, 0x069005
_PROPERTY_FORMATS = {
    0x01: "null",
    0x02: "int16s",
    0x03: "int32s",
    0x04: "float",
    0x05: "double",
    0x06: "int64s",
    0x07: "double",
    0x0A: "int32s",
    0x0B: "int16s",
    0x0D: "undef",
    0x14: "int64s",
    0x1E: "string",
    0x1F: "Unicode",
    0x40: "int64u",
    0x48: "GUID",
    0x102: "undef",
}
_CURRENCY, _OLE_DATE, _BOOLEAN, _SYSTEM_TIME = 0x06, 0x07, 0x0B, 0x40


def read_tnef(session: Session, file: FileData) -> bool:
    """Source: TNEF.pm, sub ProcessTNEF."""
    session.byte_order = "II"
    table = tag_table(f"{_PREFIX}TNEF::Main")
    stream = Stream(file, 6)
    while len(head := stream.read(9)) == 9:
        tag, size = get_integer(head, 1, 4, "II"), get_integer(head, 5, 4, "II")
        if tag == _ATTACHMENT:
            session.fields["DOC_NUM"] = session.next_document()
        data = stream.read(size)
        if len(data) < size:
            break
        entries = table.tags(str(tag))
        format_name = entries[0].text("Format") if entries else ""
        value: str | None = None if format_name else data.decode("latin-1")
        if format_name == "date" and len(data) >= 12:
            year, month, day, hour, minute, second = struct.unpack_from("<6H", data)
            value = f"{year:04d}:{month:02d}:{day:02d} {hour:02d}:{minute:02d}:{second:02d}"
        handle_tag(
            session,
            table,
            str(tag),
            value,
            data=data,
            data_position=stream.position - size,
            format_name=format_name,
        )
        if tag == _ATTACHMENT_END:
            session.fields.pop("DOC_NUM", None)
        stream.position += 2
    session.fields.pop("DOC_NUM", None)
    return True


def windows_id(data: bytes) -> str:
    """Return a GUID as text. Source: ASF.pm, sub GetGUID."""
    if len(data) != 16:
        return data.decode("latin-1")
    return str(uuid.UUID(bytes_le=data)).upper()


class _PropertyError(ValueError):
    """The list of properties ends too early."""


def process_mail_properties(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: TNEF.pm, sub ProcessProps."""
    data = directory.data[directory.start :]
    if len(data) <= 4:
        return False
    stream, count = Stream(data, 4), get_integer(data, 0, 4, "II")
    if session.verbose is not None:
        session.verbose.directory("TNEF Properties", count)
    try:
        for index in range(count):
            _read_property(session, table, stream, index, directory.address)
    except _PropertyError:
        session.warn("Error parsing message properties")
    return True


def _take(stream: Stream, size: int) -> bytes:
    data = stream.read(size)
    if len(data) < size:
        raise _PropertyError
    return data


def _read_property(
    session: Session, table: TagTable, stream: Stream, index: int, data_position: int
) -> None:
    """Read one property. ``data_position`` is where the list of them starts in the file."""
    kind, number = struct.unpack("<HH", _take(stream, 4))
    tag = str(number)
    if number & 0x8000:
        owner = windows_id(_take(stream, 16)).removesuffix("-0000-0000-C000-000000000046")
        name_kind, number = struct.unpack("<II", _take(stream, 8))
        tag = f"{owner}_{number:08x}"
        if name_kind == 1 and number >= 2:
            text = _take(stream, number)[:-2].decode("latin-1")
            stream.position += -number % 4
            name = decode_text(text, "UTF16", "II")
            tag = f"{owner}_{name}"
            if not table.tags(tag):
                new_tag(table, tag, tag_name(name))
        elif name_kind:
            raise _PropertyError
    has_several = bool(kind & 0x1000)
    count = get_integer(_take(stream, 4), 0, 4, "II") if has_several else 1
    kind &= 0x0FFF if has_several else 0xFFFF
    format_name = _PROPERTY_FORMATS.get(kind)
    if format_name is None:
        raise _PropertyError
    shown_format = f"{format_name}, type 0x{kind:02x}"

    def store(value: VmValue, start: int, size: int | None) -> None:
        handle_tag(
            session,
            table,
            tag,
            value,
            data=stream.data[0 : len(stream.data)],
            start=start,
            size=size,
            data_position=data_position,
            format_name=shown_format,
            index=index,
        )

    if format_name in FORMAT_SIZES and format_name not in {"string", "undef"}:
        if count:
            start = stream.position
            value, size = _property_numbers(kind, format_name, count, stream)
            store(value, start, size)
        return
    if count > max(len(stream.data) - stream.position, 1):
        # more values than bytes: ExifTool takes these for real, and does not come to an end
        raise _PropertyError
    for _item in range(count):
        if format_name == "null":
            store("", stream.position, 0)
            continue
        if format_name == "GUID":
            data = stream.read(16)
        else:
            stream.position += 0 if has_several else 4
            head = stream.read(4)
            size = get_integer(head, 0, 4, "II") if len(head) == 4 else 0
            start = stream.position
            data = stream.read(size)
            if len(head) < 4 or len(data) < size:
                # the next property follows right after what was read
                stream.position = start
                return
        start = stream.position - len(data)
        stream.position += -len(data) % 4
        store(_property_text(session, format_name, data), start, len(data))


def _property_text(session: Session, format_name: str, data: bytes) -> VmValue:
    text = data.decode("latin-1")
    match format_name:
        case "GUID":
            return windows_id(data)
        case "Unicode":
            return decode_text(text, "UTF16", "II").rstrip("\0")
        case "string":
            text = text.rstrip("\0")
            charset = session.text("Charset")
            return decode_text(text, charset, "II") if charset else text
    return ScalarReferenceValue(text) if text else text


def _property_numbers(
    kind: int, format_name: str, count: int, stream: Stream
) -> tuple[VmValue, int]:
    """Return the numbers of a property, and how many bytes they have."""
    size = FORMAT_SIZES[format_name] * count
    data = stream.read(size)
    stream.position += -size % 4
    value, _rational = read_value(data, 0, format_name, count, len(data), "II")
    if kind not in {_CURRENCY, _OLE_DATE, _BOOLEAN, _SYSTEM_TIME}:
        return "" if value is None else value, size
    items: list[VmScalar] = []
    for text in perl_string(value).split():
        number = float(text)
        if kind == _CURRENCY:
            items.append(number / 10000)
        elif kind == _BOOLEAN:
            items.append("True" if number else "False")
        elif kind == _OLE_DATE:
            items.append(_time((number - 25569) * 24 * 3600 if number else 0))
        else:
            items.append(_time(int(text) / 1e7 - 11644473600, is_local=True))
    return items[0] if len(items) == 1 else items, size


def _time(seconds: float, *, is_local: bool = False, digits: int = 0) -> str:
    return perl_string(convert_unix_time([seconds, int(is_local), digits]))


# --- Flash ------------------------------------------------------------------------------------


def read_flash_video(session: Session, file: FileData) -> bool:
    """Source: Flash.pm, sub ProcessFLV."""
    head = file[0:9]
    if len(head) < 9 or not head.startswith(b"FLV\x01"):
        return False
    session.byte_order = "MM"
    # tells which of audio and video are still to be found
    wanted, found = head[4] & 0x05, 0
    stream = Stream(file, max(9, get_integer(head, 5, 4, "MM")))
    table = tag_table(f"{_PREFIX}Flash::FLV")
    while len(head := stream.read(15)) == 15:
        kind, size = head[4], int.from_bytes(head[5:8])
        entries, data = table.tags(str(kind)), None
        if session.verbose is not None:
            info = session.choose(table, str(kind))
            name = info.name if isinstance(info, TagInfo) else f"type {kind}"
            session.verbose.say(f"FLV {name} packet, len {size}", above=1)
        end = stream.position + size
        if entries and entries[0].sub_directory is not None:
            mask = int(entries[0].text("BitMask") or 0)
            if not mask:
                data = stream.read(size)
                if len(data) < size:
                    session.warn("Truncated Meta packet")
                    break
            elif not found & mask:
                found |= mask
                wanted &= ~mask
                data = stream.read(1) if size else b""
                if not data:
                    session.warn(f"Bad {entries[0].name} packet")
                    break
        if data is not None:
            place = stream.position - len(data)
            handle_tag(session, table, str(kind), data=data, data_position=place)
        if not wanted:
            break
        stream.position = end
    return True


_FLASH_TYPES = {
    0x00: "double",
    0x01: "boolean",
    0x02: "string",
    0x03: "object",
    0x04: "movieClip",
    0x05: "null",
    0x06: "undefined",
    0x07: "reference",
    0x08: "mixedArray",
    0x09: "objectEnd",
    0x0A: "array",
    0x0B: "date",
    0x0C: "longString",
    0x0D: "unsupported",
    0x0E: "recordSet",
    0x0F: "XML",
    0x10: "typedObject",
    0x11: "AMF3data",
}
_STRUCTURES = {0x03: "object", 0x08: "mixedArray", 0x10: "typedObject"}
_MIXED_ARRAY, _TYPED_OBJECT, _OBJECT_END = 0x08, 0x10, 0x09
_NOT_SUPPORTED = {0x04: "movieClip", 0x0E: "recordSet", 0x11: "AMF3data"}
_MAX_DEPTH = 100


def process_flash_metadata(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: Flash.pm, sub ProcessMeta."""
    data, verbose = directory.data[: directory.start + directory.length], session.verbose
    if verbose is not None:
        verbose.directory("Meta")
    reader = _FlashDataReader(session, Stream(data, directory.start), directory.data_position)
    is_first = True
    while reader.stream.position < len(data):
        reader.has_value = not is_first
        kind, value = reader.read(table, None)
        # without its time zone, ExifTool stops at a date
        if value is None or (kind == 0x0B and not isinstance(value, str)):
            break
        if is_first and kind == 0x02:
            is_wanted = value in {"onMetaData", "onXMPData"}
            if verbose is not None:
                action = "processing" if is_wanted else "ignoring"
                verbose.say(f"  | ({action} {perl_string(_plain(value))} information)")
            if not is_wanted:
                break
        elif verbose is not None and kind not in _STRUCTURES:
            name = _FLASH_TYPES.get(kind, f"type 0x{kind:x}")
            shown = "" if isinstance(value, list) else perl_string(value)
            verbose.say(f"  | (ignored lone {name} value '{shown}')", above=1)
        if kind in _STRUCTURES and not reader.is_complete:
            break
        is_first = False
    return True


class _FlashDataReader:
    """Reads values. One that cannot be read is ``None``, and what is around it goes on there."""

    def __init__(self, session: Session, stream: Stream, data_position: int) -> None:
        self._session = session
        self.stream = stream
        self._data_position = data_position
        # whether there was a value before: then ExifTool does not tell that one is cut off
        self.has_value = False
        # whether the last structure had an end
        self.is_complete = True

    def _take(self, size: int) -> bytes | None:
        position = self.stream.position
        data = self.stream.read(size)
        if len(data) < size:
            self.stream.position = position
            return None
        return data

    def _take_text(self, width: int) -> str | None:
        position = self.stream.position
        head = self._take(width)
        data = None if head is None else self._take(int.from_bytes(head))
        if data is None:
            self.stream.position = position
        return None if data is None else data.decode("latin-1")

    def read(self, table: TagTable, name: str | None, depth: int = 0) -> tuple[int, VmValue]:
        """Return the type of a value and the value, which is empty for structures."""
        head = self._take(1)
        if head is None or depth > _MAX_DEPTH:
            return 0, None
        kind = head[0]
        if kind in _STRUCTURES:
            self.is_complete = self._read_structure(kind, table, name, depth)
            return kind, ""
        if kind in {0x05, 0x06, _OBJECT_END, 0x0D}:
            return kind, ""
        if kind == 0x0A:
            value: VmValue = self._array(table, name, depth)
        elif kind in {0x00, 0x01, 0x02, 0x07, 0x0B, 0x0C, 0x0F}:
            value = self._scalar(kind)
        else:
            name_of_kind = _NOT_SUPPORTED.get(kind, f"type 0x{kind:x}")
            self._session.warn(f"AMF {name_of_kind} record not yet supported")
            return kind, None
        if value is None and (depth or not self.has_value):
            self._session.warn(f"Truncated AMF record 0x{kind:x}")
        return kind, value

    def _scalar(self, kind: int) -> VmValue:
        match kind:
            case 0x02 | 0x0C | 0x0F:
                return self._take_text(2 if kind == 0x02 else 4)
            case 0x01:
                data = self._take(1)
                return None if data is None else {0: "No", 1: "Yes"}.get(data[0], data[0])
            case 0x07:
                data = self._take(2)
                return None if data is None else int.from_bytes(data)
        data = self._take(8)
        if data is None:
            return None
        number: float = struct.unpack(">d", data)[0]
        if not kind:
            return number
        zone = self._take(2)
        if zone is None:
            return number / 1000
        time, offset = _time(number / 1000, digits=6), int.from_bytes(zone, signed=True)
        hours, minutes = divmod(abs(offset), 60)
        return f"{time}{'-' if offset < 0 else '+'}{hours:02d}:{minutes:02d}"

    def _array(self, table: TagTable, name: str | None, depth: int) -> list[VmScalar] | None:
        position = self.stream.position
        head = self._take(4)
        items: list[VmScalar] = []
        for index in range(0 if head is None else int.from_bytes(head)):
            item_name = None if name is None else f"{name}{index}"
            kind, item = self.read(table, item_name, depth + 1)
            if item is None:
                self.stream.position = position
                return None
            if kind not in _STRUCTURES and not isinstance(item, list):
                items.append(perl_string(item) if isinstance(item, bool) else _plain(item))
        return None if head is None else items

    def _read_structure(self, kind: int, table: TagTable, outer: str | None, depth: int) -> bool:
        """Read the tags of a structure, and return whether it has an end."""
        verbose = self._session.verbose
        if verbose is not None:
            verbose.say(f"  + [{_STRUCTURES[kind]}]", above=1)
        if kind == _MIXED_ARRAY and self._take(4) is None:
            return False
        has_name = kind == _TYPED_OBJECT
        while True:
            tag = self._take_text(2)
            if tag is None:
                if self.stream.position + 2 <= len(self.stream.data):
                    self._session.warn(f"Truncated {_STRUCTURES[kind]} record")
                return False
            if has_name:
                has_name = False
                if verbose is not None:
                    verbose.say(f"  | (object name '{tag}')", above=1)
                continue
            entries, infos = table, table.tags(tag)
            if infos and infos[0].sub_directory is not None:
                name = infos[0].sub_directory.get("TagTable", "")
                if name.startswith(f"{_PREFIX}Flash::"):
                    tag, entries = infos[0].name, tag_table(name)
            if outer is not None:
                tag = outer + upper_first(tag)
            start = self.stream.position + 1
            value_kind, value = self.read(entries, tag, depth + 1)
            if value is None or value_kind == _OBJECT_END:
                return value is not None
            if value_kind in _STRUCTURES or value == []:
                continue
            if not entries.tags(tag) and re.fullmatch(r"\w+", tag, re.ASCII):
                new_tag(entries, tag, tag_name(tag))
                if verbose is not None:
                    verbose.say(f"  | (adding {tag})", above=1)
            handle_tag(
                self._session,
                entries,
                tag,
                value,
                data=self.stream.data[0 : len(self.stream.data)],
                start=start,
                size=self.stream.position - start,
                data_position=self._data_position,
                format_name=_FLASH_TYPES.get(value_kind, f"0x{value_kind:x}"),
            )


def _plain(value: VmValue) -> VmScalar:
    return value if isinstance(value, (str, int, float)) else perl_string(value)


@dataclass(slots=True)
class _FlashData:
    """What was read of a Flash file so far, without its compression."""

    file: Stream
    is_compressed: bool
    content: bytes = b""
    problem: str = ""
    _inflater: zlib._Decompress | None = None

    def read(self, size: int) -> bool:
        """Read at least some of ``size`` more bytes. Source: sub ReadCompressed."""
        data = self.file.read(size)
        if not data:
            self.problem = "Error reading file"
            return False
        self.content += self._inflated(data, size) if self.is_compressed else data
        return bool(self.content)

    def _inflated(self, data: bytes, size: int) -> bytes:
        if self._inflater is None:
            self._inflater = zlib.decompressobj()
        result = b""
        try:
            while data:
                result += self._inflater.decompress(data)
                data = b"" if len(result) >= size or self._inflater.eof else self.file.read(64)
        except zlib.error:
            result = b""
        if not result:
            self.problem = "Error inflating compressed Flash data"
        return result


def read_flash(session: Session, file: FileData) -> bool:
    """Source: Flash.pm, sub ProcessSWF."""
    head = file[0:8]
    if len(head) < 8 or head[1:3] != b"WS" or head[:1] not in {b"F", b"C"} or not head[3]:
        return False
    session.byte_order = "II"
    table = tag_table(f"{_PREFIX}Flash::Main")
    is_compressed = head.startswith(b"C")
    handle_tag(session, table, "FlashVersion", head[3])
    handle_tag(session, table, "Compressed", int(is_compressed))
    source = _FlashData(Stream(file, 8), is_compressed)
    if not source.read(64):
        session.warn(source.problem)
        return True
    data = source.content
    width = data[0] >> 3
    size = (5 + width * 4 + 7) // 8
    if len(data) < size + 4:
        session.warn("Truncated Flash file")
        return True
    bits = int.from_bytes(data[:size]) >> (size * 8 - 5 - width * 4)
    left, right, top, bottom = (bits >> width * at & (1 << width) - 1 for at in (3, 2, 1, 0))
    rate, frames = struct.unpack_from("<HH", data, size)
    handle_tag(session, table, "ImageWidth", (right - left) / 20)
    handle_tag(session, table, "ImageHeight", (bottom - top) / 20)
    handle_tag(session, table, "FrameRate", rate / 256)
    handle_tag(session, table, "FrameCount", frames)
    if rate:
        handle_tag(session, table, "Duration", frames * 256 / rate)
    source.content = data[size + 4 :]
    _read_flash_tags(session, table, source)
    return True


_FLASH_ATTRIBUTES, _FLASH_METADATA = 69, 77
_MAX_FLASH_TAG = 1000000


def _read_flash_tags(session: Session, table: TagTable, source: _FlashData) -> None:
    has_metadata = False
    verbose = session.verbose
    while len(source.content) >= 2:
        code = int.from_bytes(source.content[:2], "little")
        tag, size, position = code >> 6, code & 0x3F, 2
        if verbose is not None:
            verbose.say(f"SWF tag {tag} ({size} bytes):", above=1)
        if tag not in {_FLASH_ATTRIBUTES, _FLASH_METADATA} and not has_metadata:
            return
        if not _has_flash_bytes(session, source, position, size):
            return
        if size == 0x3F:
            size = int.from_bytes(source.content[2:6], "little")
            position = 6
            if size > _MAX_FLASH_TAG or not _has_flash_bytes(session, source, position, size):
                return
            if verbose is not None:
                verbose.say(f"  [extended size {size} bytes]", above=1)
        data = source.content[position : position + size]
        if tag == _FLASH_ATTRIBUTES:
            if not data:
                return
            handle_tag(session, table, str(tag), data[0])
            has_metadata = bool(data[0] & 0x10)
            if not has_metadata:
                return
        elif tag == _FLASH_METADATA:
            handle_tag(session, table, str(tag), data.decode("latin-1"))
            return
        # as in ExifTool, the next tag is looked for where the data of this one begin
        source.content = source.content[position:]


def _has_flash_bytes(session: Session, source: _FlashData, position: int, size: int) -> bool:
    if position + size > len(source.content) and not source.read(size + 2):
        session.warn(source.problem)
        return False
    return position + size <= len(source.content)


# --- Leica LIF ----------------------------------------------------------------------------------

_LIF_START = re.compile(rb"\x70\0{3}.{4}\x2a.{4}<\0", re.DOTALL)
_LIF_UNNAMED = frozenset(
    {"LMSDataContainerHeader", "Element", "Children", "Data", "Image", "Attachment"}
)
_MAX_LIF_XML = 100000000
# parts of names, with what stands for the first one of each
_LIF_NAMES = (
    ("DescriptionDimensionsDimensionDescription", "Dimensions"),
    ("DescriptionChannelsChannelDescription", "Channel"),
    ("ShutterListShutter", "Shutter"),
    ("SettingDefinition", "Setting"),
    ("AdditionalZPositionListAdditionalZPosition", "AdditionalZPosition"),
    ("LMSDataContainerHeader", ""),
    ("FilterWheelWheel", "FilterWheel"),
    ("FilterWheelFilter", "FilterWheel"),
    ("DetectorListDetector", "Detector"),
    ("OnlineDyeSeparationOnlineDyeSeparation", "OnlineDyeSeparation"),
    ("AotfListAotf", "Aotf"),
    ("SettingAotfLaserLineSetting", "SettingAotfLaser"),
    ("DataROISetROISet", "DataROISet"),
    ("AdditionalZPosition", "AddZPos"),
    ("FRAPplusBlock_FRAPBlock_FRAP_PrePost_Info", "FRAP_"),
    ("FRAPplusBlock_FRAPBlock_FRAP_(Master)?", "FRAP_"),
    ("LDM_Block_SequentialLDM_Block_Sequential_", "LDM_"),
    ("ATLConfocalSetting", "ATLConfocal"),
    ("LaserArrayLaser", "Laser"),
    ("LDM_Master", "LDM_"),
    ("(List)?ATLConfocal", "ATL_"),
    ("Separation", "Sep"),
    ("BleachPointsElement", "BleachPoint"),
    ("BeamPositionBeamPosition", "BeamPosition"),
    ("DataROISetPossible(ROI)?", "DataROISet"),
    ("RoiElementChildrenElementDataROISingle(Roi)?", "Roi"),
    ("InfoLaserLineSettingArrayLaserLineSetting", "LastLineSetting"),
    ("FilterWheelWheelNameFilterName", "FilterWheelFilterName"),
    ("LUT_ListLut", "Lut"),
    ("ROI_ListRoiRoidata", "ROI_"),
    ("LaserLineSettingArrayLaserLineSetting", "LaserLineSetting"),
)


def read_lif(session: Session, file: FileData, extension: str) -> bool:
    """Source: LIF.pm, sub ProcessLIF."""
    head = file[0:15]
    if not _LIF_START.match(head):
        return False
    set_file_type(session, extension)
    session.byte_order = "II"
    size, length = get_integer(head, 4, 4, "II"), get_integer(head, 9, 4, "II") * 2
    problem = ""
    if size < length:
        problem = "Corrupted LIF XML block"
    elif size > _MAX_LIF_XML:
        problem = "LIF XML block too large"
    elif len(data := file[13 : 13 + length]) < length:
        problem = "Truncated LIF XML block"
    if problem:
        session.add_extra_tag("Error", problem)
        return True
    text = data.decode("utf-16-le", "replace").encode("utf-8").decode("latin-1")
    table = tag_table(f"{_PREFIX}LIF::Main")
    with session.directory("XML"):
        if session.verbose is not None:
            session.verbose.directory("XML", size=len(text))
        XmlReader(session, table, unnamed=_LIF_UNNAMED, shorten=_short_lif_name).read(text)
    return True


def _short_lif_name(name: str) -> str:
    """Source: LIF.pm, sub ShortenTagNames."""
    for pattern, replacement in _LIF_NAMES:
        name = re.sub(pattern, replacement, name, count=0 if not replacement else 1)
    return name
