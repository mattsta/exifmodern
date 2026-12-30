"""Read fonts: TrueType, OpenType, WOFF, and PostScript fonts with their metrics.

Source: ../exiftool/lib/Image/ExifTool/Font.pm.
"""

from __future__ import annotations

lazy import re
lazy import zlib
lazy from collections.abc import Iterator
lazy from contextlib import suppress

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.brotli_data import uncompressed
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import handle_tag
lazy from exifmodern.table_engine.document_files import line_separator
lazy from exifmodern.table_engine.file_types import TypeIsKnownError, set_file_type
lazy from exifmodern.table_engine.postscript import read_postscript
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import (
    PerlData,
    TagInfo,
    TagTable,
    package_variable,
    tag_table,
)
lazy from exifmodern.table_engine.values import FileData, Stream, get_integer

_PREFIX = "Image::ExifTool::Font::"
_OUTLINE_FONT = re.compile(rb"(\0\x01\0\0|OTTO|true|typ1)[\0\x01]")
_WANTED_TABLES = frozenset({"name", "C2PA"})
_PLATFORMS = {0: "Unicode", 1: "Macintosh", 2: "ISO", 3: "Windows", 4: "Custom"}
_MAX_INFLATED = 0x4000000
# the tables that WOFF2 has numbers for, in their order
_KNOWN_TABLES = tuple(
    [
        "cmap",
        "head",
        "hhea",
        "hmtx",
        "maxp",
        "name",
        "OS/2",
        "post",
        "cvt",
        "fpgm",
        "glyf",
        "loca",
        "prep",
        "CFF",
        "VORG",
        "EBDT",
        "EBLC",
        "gasp",
        "hdmx",
        "kern",
        "LTSH",
        "PCLT",
        "VDMX",
        "vhea",
        "vmtx",
        "BASE",
        "GDEF",
        "GPOS",
        "GSUB",
        "EBSC",
        "JSTF",
        "MATH",
        "CBDT",
        "CBLC",
        "COLR",
        "CPAL",
        "SVG",
        "sbix",
        "acnt",
        "avar",
        "bdat",
        "bloc",
        "bsln",
        "cvar",
        "fdsc",
        "feat",
        "fmtx",
        "fvar",
        "gvar",
        "hsty",
        "just",
        "lcar",
        "mort",
        "morx",
        "opbd",
        "prop",
        "trak",
        "Zapf",
        "Silf",
        "Glat",
        "Gloc",
        "Feat",
        "Sill",
    ]
)
# without a transformation, all other tables have none of these flags
_TRANSFORMED_TABLES = frozenset({"glyf", "loca"})
_TRANSFORMATION, _TABLE_NUMBER = 0xC0, 0x3F
_WEB_FONT_HEADERS = {b"wOFF": 44, b"wOF2": 48}


def read_font(session: Session, file: FileData, extension: str) -> bool:
    """Source: sub ProcessFont."""
    head = file[0:117]
    if _OUTLINE_FONT.match(head):
        return read_outline_font(session, file, extension, 0)
    if re.match(rb"ttcf\0[\x01\x02]\0\0", head):
        return _read_collection(session, file, extension)
    if re.match(rb"Start(Comp|Master)?FontMetrics\s+\d+", head):
        return _read_metrics(session, file, extension)
    if match := re.match(rb"(.{6})?%!(PS-(AdobeFont-|Bitstream )|FontType1-)", head, re.DOTALL):
        if match[1]:
            set_file_type(session, extension, "PFB")
        return read_postscript(session, file, extension, 6 if match[1] else 0)
    if head[:4] in {b"wOFF", b"wOF2"}:
        return _read_web_font(session, file, extension)
    if head[:2] in {b"\0\x01", b"\0\x02"} and get_integer(head, 2, 4, "II") == len(file) >= 117:
        return _read_printer_metrics(session, file, extension, head)
    return False


def _read_printer_metrics(session: Session, file: FileData, extension: str, head: bytes) -> bool:
    driver = get_integer(head, 101, 4, "II")
    if file[driver : driver + 11].lower() != b"postscript\0":
        return False
    set_file_type(session, extension, "PFM")
    session.byte_order = "II"
    table = tag_table(f"{_PREFIX}Main")
    handle_tag(session, table, "PFM", head.decode("latin-1"))
    names = get_integer(head, 105, 4, "II")
    if match := re.match(rb"([\x20-\xff]+)\0([\x20-\xff]+)\0", file[names : names + 256]):
        handle_tag(session, table, "fontname", match[1].decode("latin-1"))
        handle_tag(session, table, "postfont", match[2].decode("latin-1"))
    return True


def _read_metrics(session: Session, file: FileData, extension: str) -> bool:
    """Source: sub ProcessAFM."""
    separator = line_separator(file[0:256]) or b"\n"
    stream = Stream(file)
    first = re.match(rb"Start(Comp|Master)?", stream.read_line(separator))
    kind = first[1] if first else None
    file_type = {b"Comp": "ACFM", b"Master": "AMFM"}.get(kind or b"", "AFM")
    set_file_type(session, extension, file_type, "application/x-font-afm")
    table = tag_table(f"{_PREFIX}AFM")
    comment: str | None = None
    while data := stream.read_line(separator):
        line = data.decode("latin-1")
        if comment is not None and not re.match(r"Comment\s", line, re.ASCII):
            session.add_extra_tag("Comment", comment)
            comment = None
        match = re.match(r"(\w+)\s+(.*?)[\r\n]", line, re.ASCII)
        if match is None:
            continue
        tag, value = match[1], match[2]
        if tag == "Comment" and (date := re.match(r"(Creation Date):\s+(.*)", value, re.ASCII)):
            tag, value = date[1], date[2]
        if value.startswith("(") and value.endswith(")"):
            value = value[1:-1]
        if tag == "Comment":
            comment = value if comment is None else f"{comment}\n{value}"
            continue
        key = handle_tag(session, table, tag, value)
        if key is None and tag.startswith("Start") and tag != "StartDirection":
            break
    return True


def _read_collection(session: Session, file: FileData, extension: str) -> bool:
    """Source: sub ProcessTTC."""
    count = get_integer(file[8:12], 0, 4, "MM")
    offsets = file[12 : 12 + count * 4]
    if count >= 0x100 or len(offsets) < count * 4:
        return False
    set_file_type(session, extension, "TTC")
    session.byte_order = "MM"
    handle_tag(session, tag_table(f"{_PREFIX}Main"), "numfonts", count)
    for index in range(count):
        if session.verbose is not None:
            session.verbose.say(f"Font {index + 1}:")
        session.set_group1(f"+{index + 1}")
        start = get_integer(offsets, index * 4, 4, "MM")
        if not read_outline_font(session, file, extension, start):
            break
    session.set_group1("")
    return True


def read_outline_font(session: Session, file: FileData, extension: str, start: int) -> bool:
    """Source: sub ProcessOTF."""
    head = file[start : start + 12]
    match = _OUTLINE_FONT.match(head)
    if len(head) < 12 or match is None:
        return False
    set_file_type(session, extension, "OTF" if match[1] == b"OTTO" else "TTF")
    session.byte_order = "MM"
    count = get_integer(head, 4, 2, "MM")
    entries = file[start + 12 : start + 12 + count * 16]
    if not 0 < count < 0x200 or len(entries) < count * 16:
        return False
    for position in range(0, len(entries), 16):
        tag = entries[position : position + 4].decode("latin-1")
        if tag not in _WANTED_TABLES and session.verbose is None:
            continue
        offset = get_integer(entries, position + 8, 4, "MM")
        size = get_integer(entries, position + 12, 4, "MM")
        data = file[offset : offset + size]
        if len(data) < size:
            session.warn(f"Error reading '{tag}' data")
        elif _read_table(session, tag, data, position // 16, offset):
            break
    return True


def _read_web_font(session: Session, file: FileData, extension: str) -> bool:
    """Source: sub ProcessWOFF."""
    head = file[0:48]
    if len(head) < 48:
        return False
    is_old, size_of_header = head.startswith(b"wOFF"), _WEB_FONT_HEADERS[head[:4]]
    kind, versions = "woff" if is_old else "woff2", size_of_header - 24
    # ExifTool also reads these fonts if only the type is wanted
    with suppress(TypeIsKnownError):
        set_file_type(session, extension, kind.upper(), f"font/{kind}")
    session.byte_order = "MM"
    main = tag_table(f"{_PREFIX}Main")
    major, minor = (get_integer(head, versions + at, 2, "MM") for at in (0, 2))
    handle_tag(session, main, "WOFFVersion", f"{major}.{minor}")
    count = get_integer(head, 12, 2, "MM")
    try:
        if is_old:
            _read_packed_tables(session, file, size_of_header, count)
        else:
            _read_tables_in_stream(session, file, head, count)
        start, size = (get_integer(head, versions + at, 4, "MM") for at in (4, 8))
        if size:
            data = file[start : start + size]
            if len(data) < size:
                raise _DamagedError("Error reading metadata")
            content = _inflated(session, data) if is_old else _unpacked(session, data)
            if content is not None:
                _read_metadata(session, main, content)
    except _DamagedError as error:
        session.warn(str(error))
    return True


def _read_metadata(session: Session, table: TagTable, content: bytes) -> None:
    """Read the XML of a web font, whose structures ExifTool does not know."""
    options = session.options
    session.options = {**options, "Struct": 0}
    try:
        handle_tag(session, table, "XML", content.decode("latin-1"))
    finally:
        session.options = options


class _DamagedError(Exception):
    """A web font is damaged, so no more is read."""


def _read_packed_tables(session: Session, file: FileData, position: int, count: int) -> None:
    """Read the tables of a WOFF font, which are compressed one by one."""
    entries = file[position : position + count * 20]
    if len(entries) < count * 20:
        raise _DamagedError("Error reading font table")
    for position in range(0, len(entries), 20):
        tag = entries[position : position + 4].decode("latin-1")
        if tag not in _WANTED_TABLES and session.verbose is None:
            continue
        start, stored, size = (get_integer(entries, position + at, 4, "MM") for at in (4, 8, 12))
        data = file[start : start + stored]
        if len(data) < stored:
            raise _DamagedError("Bad font table entry")
        content = data if stored == size else _inflated(session, data)
        place = start if stored == size else 0
        if content is not None and _read_table(session, tag, content, position // 20, place):
            break


@dataclass(frozen=True, slots=True)
class _TableInStream:
    tag: str
    size: int
    is_transformed: bool


class _NumberReader(Stream):
    """Reads the numbers of a WOFF2 font. There is none at the end, or if one is not valid."""

    __slots__ = ()

    def number(self) -> int | None:
        """Read a number with 7 bits in each byte. Source: sub ReadUIntBase128."""
        value = 0
        for index in range(5):
            byte = self.read(1)
            if not byte or (not index and byte == b"\x80") or value & 0xFE000000:
                return None
            value = value << 7 | byte[0] & 0x7F
            if byte[0] < 0x80:
                return value
        return None

    def short_number(self) -> int | None:
        """Source: sub Read255UInt16."""
        first = self.read(1)
        if first == b"\xfd":
            word = self.read(2)
            return int.from_bytes(word) if len(word) == 2 else None
        if first in {b"\xfe", b"\xff"}:
            more = self.read(1)
            return more[0] + (506 if first == b"\xfe" else 253) if more else None
        return first[0] if first else None


def _read_tables_in_stream(session: Session, file: FileData, head: bytes, count: int) -> None:
    """Read the tables of a WOFF2 font, which are compressed together."""
    stream = _NumberReader(file, _WEB_FONT_HEADERS[b"wOF2"])
    tables = list(_tables_in_stream(stream, count))
    if head[4:8] == b"ttcf":
        _skip_collection(stream)
    size = get_integer(head, 20, 4, "MM")
    data = stream.read(size)
    if len(data) < size:
        raise _DamagedError("Error reading font data")
    content = _unpacked(session, data)
    position = 0
    for index, table in enumerate(tables):
        if table.tag in _WANTED_TABLES or session.verbose is not None:
            part = content[position : position + table.size]
            if _read_table(session, table.tag, part, index, 0, table.is_transformed):
                break
        position += table.size


def _tables_in_stream(stream: _NumberReader, count: int) -> Iterator[_TableInStream]:
    for _index in range(count):
        if not (flags := stream.read(1)):
            raise _DamagedError("Error reading font table")
        number = flags[0] & _TABLE_NUMBER
        if number < len(_KNOWN_TABLES):
            tag = _KNOWN_TABLES[number]
        else:
            tag = stream.read(4).decode("latin-1")
            if len(tag) < 4:
                raise _DamagedError("Error reading font table")
        if (size := stream.number()) is None:
            raise _DamagedError("Error reading font table")
        is_transformed = (tag in _TRANSFORMED_TABLES) != bool(flags[0] & _TRANSFORMATION)
        if is_transformed:
            size = stream.number() or 0
        yield _TableInStream(tag, size, is_transformed)


def _skip_collection(stream: _NumberReader) -> None:
    """Skip which tables belong to which font, as far as ExifTool does it."""
    stream.position += 4
    fonts = stream.short_number()
    if fonts is None:
        raise _DamagedError("Error reading collection table")
    stream.position += 8
    for _font in range(fonts):
        if stream.short_number() is None:
            raise _DamagedError("Error reading collection directory")


def _inflated(session: Session, data: bytes) -> bytes | None:
    """Source: sub Uncompress."""
    inflater = zlib.decompressobj()
    try:
        content = inflater.decompress(data, _MAX_INFLATED)
    except zlib.error:
        content = b""
    if inflater.eof:
        return content
    session.warn("Error uncompressing metadata")
    return None


def _unpacked(session: Session, data: bytes) -> bytes:
    """Source: sub Unbrotli."""
    if (content := uncompressed(data)) is None:
        session.warn("Error decoding metadata")
        raise _DamagedError("Try updating to IO::Uncompress::Brotli 0.004 or later")
    return content


def _nested(value: PerlData, *keys: str) -> str | None:
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value if isinstance(value, str) else None


def _read_table(
    session: Session, tag: str, data: bytes, index: int, offset: int, is_transformed: bool = False
) -> bool:
    """Read a table, and return whether to stop. Source: sub ProcessTableEntry."""
    verbose = session.verbose
    if verbose is not None:
        shown_tag = re.sub(r"[\0-\x1f\x7f-\xff]", lambda match: f"\\x{ord(match[0]):02x}", tag)
        verbose.note(f"{index}) Tag '{shown_tag}' (offset 0x{offset:04x}, {len(data)} bytes)")
        verbose.dump(data, position=offset)
        if tag not in _WANTED_TABLES:
            return False
    if is_transformed or len(data) < 8:
        return False
    if tag != "name":
        handle_tag(session, tag_table(f"{_PREFIX}Main"), tag, data=data, size=len(data))
        return False
    count, texts = get_integer(data, 2, 2, "MM"), get_integer(data, 4, 2, "MM")
    end = 6 + count * 12
    if end > len(data):
        session.warn("Truncated name record")
        return True
    if not end <= texts <= len(data):
        session.warn("Invalid string offset")
        return True
    own_languages = _own_languages(data, end, texts)
    table = tag_table(f"{_PREFIX}Name")
    charsets = package_variable("Image::ExifTool::Font::ttCharset")
    languages = package_variable("Image::ExifTool::Font::ttLang")
    has_warned = False
    if verbose is not None:
        verbose.enter()
        verbose.directory("Name", count)
    for position in range(6, end, 12):
        platform, encoding, language, name, size, start = (
            get_integer(data, position + at, 2, "MM") for at in range(0, 12, 2)
        )
        start += texts
        if start + size > len(data):
            continue
        code, charset = "", None
        value = data[start : start + size].decode("latin-1")
        system = _PLATFORMS.get(platform)
        if system is None:
            session.warn(f"Unknown platform ({platform}) for name {name}")
        else:
            code = _nested(languages, system, str(language)) or own_languages.get(language, "")
            charset = _nested(charsets, system, str(encoding))
            if charset:
                value = _decoded(session, value, charset)
            elif charset is None and not has_warned:
                session.warn(f"Unknown {system} character set ({encoding})")
                has_warned = True
        info = session.choose(table, str(name))
        if isinstance(info, TagInfo) and code and code != "en":
            info = info.in_language(code)
        if isinstance(info, TagInfo) or verbose is not None:
            shown = f"0x{language:x}" if language > 0x400 else str(language)
            handle_tag(
                session,
                table,
                str(name),
                value,
                info=info if isinstance(info, TagInfo) else None,
                data=data,
                start=start,
                size=size,
                data_position=offset,
                index=(position - 6) // 12,
                extra=f", Plat={platform}/{system or 'Unknown'}, "
                f"Enc={encoding}/{charset or 'Unknown'}, Lang={shown}/{code or 'Unknown'}",
            )
    if verbose is not None:
        verbose.leave()
    # to show the other tables, ExifTool goes on
    return verbose is None


def _decoded(session: Session, text: str, charset: str) -> str:
    try:
        return decode_text(text, charset, "MM")
    except LookupError:
        session.warn(f"Unsupported character set ({charset})")
        return text


def _own_languages(data: bytes, position: int, texts: int) -> dict[int, str]:
    """Return the languages that the font names itself, by their number."""
    count = get_integer(data, position, 2, "MM")
    result: dict[int, str] = {}
    if get_integer(data, 0, 2, "MM") != 1 or position + 2 + count * 4 >= len(data):
        return result
    for index in range(count):
        entry = position + 2 + index * 4
        size, start = (get_integer(data, entry + at, 2, "MM") for at in (0, 2))
        start += texts
        if not size or size & 1 or size > 40 or start + size > len(data):
            break
        text = decode_text(data[start : start + size].decode("latin-1"), "UCS2", "MM")
        result[index + 0x8000] = re.sub(r"[^-\w]", "", text, flags=re.ASCII)
    return result
