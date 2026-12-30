"""Read the tags that Windows stores in the "Xtra" atom of a movie.

Source: ../exiftool/lib/Image/ExifTool/Microsoft.pm, subs ReadXtraValue and ProcessXtra.
"""

from __future__ import annotations

lazy import re
lazy import struct
lazy from collections.abc import Iterator
lazy from enum import IntEnum

lazy from exifmodern.exiftool_compat.core import convert_unix_time
lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    VmScalar,
)
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import Directory
lazy from exifmodern.table_engine.flashpix import read_variant
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, new_tag_info

# seconds from the year 1601 to 1970
SECONDS_TO_1970 = 11644473600
_SMALLEST_VALUE = 10


class XtraKind(IntEnum):
    """What a value is. The numbers are those that Windows has for the types of its variables."""

    TEXT = 8
    NUMBER = 19
    DATE = 21
    # any other type, which comes first in the data
    VARIANT = 65
    GUID = 72


def read_xtra_values(session: Session, data: bytes) -> list[VmScalar] | None:
    """Return the values of a tag, or ``None`` if there is not enough data for one."""
    if len(data) < _SMALLEST_VALUE:
        return None
    return [_value(session, kind, part) for kind, part in _parts(data)]


def _parts(data: bytes) -> Iterator[tuple[int, bytes]]:
    """Yield the type of each value of a tag, and its data."""
    position, count, index = 4, int.from_bytes(data[:4]), 0
    while True:
        length = int.from_bytes(data[position : position + 4])
        if length < 6 or position + length > len(data):
            break
        kind = int.from_bytes(data[position + 4 : position + 6])
        yield kind, data[position + 6 : position + length]
        position, index = position + length, index + 1
        if index >= count or position + 6 > len(data):
            break


def _last_format(data: bytes) -> str:
    """Return what verbose output calls the format of the last value."""
    name = ""
    for kind, part in _parts(data):
        match kind:
            case XtraKind.TEXT:
                name = "Unicode"
            case XtraKind.NUMBER if len(part) == 8:
                name = "int64u"
            case XtraKind.DATE if len(part) == 8:
                name = "date"
            case XtraKind.GUID if len(part) == 16:
                name = "GUID"
            case XtraKind.VARIANT if len(part) > 4:
                name = "variant"
            case _:
                name = f"Unknown({kind})"
    return name


def _value(session: Session, kind: int, data: bytes) -> VmScalar:
    """Return a value. Unlike all else in these files, it has the byte order of Windows."""
    text = data.decode("latin-1")
    match kind:
        case XtraKind.TEXT:
            return decode_text(text, "UTF16", "II")
        case XtraKind.NUMBER if len(data) == 8:
            return int.from_bytes(data, "little")
        case XtraKind.DATE if len(data) == 8:
            number = int.from_bytes(data, "little")
            return convert_unix_time([number * 1e-7 - SECONDS_TO_1970 if number else 0, 1])
        case XtraKind.GUID if len(data) == 16:
            first, second, third = struct.unpack_from("<IHH", data)
            digits = struct.pack(">IHH", first, second, third).hex() + data[8:].hex()
            return re.sub("(.{8})(.{4})(.{4})(.{4})", r"\1-\2-\3-\4-", digits.upper(), count=1)
        case XtraKind.VARIANT if len(data) > 4:
            return read_variant(session, data)
        case _:
            return text


def process_xtra(session: Session, directory: Directory, table: TagTable) -> bool:
    data, position, verbose = directory.data, 0, session.verbose
    if verbose is not None:
        verbose.directory("Xtra", 0, len(data))
    while position + 4 <= len(data):
        size = int.from_bytes(data[position : position + 4])
        length = int.from_bytes(data[position + 4 : position + 8])
        if size < 8 or position + size > len(data) or length + 18 > size:
            break
        start = position + 8 + length
        if length:
            values = read_xtra_values(session, data[start : position + size])
            if values is None:
                break
            tag = data[position + 8 : start].decode("latin-1")
            info = _entry(session, table, tag)
            if verbose is not None:
                verbose.tag(
                    tag,
                    info,
                    values[0] if len(values) == 1 else [*values],
                    table=table,
                    data=data,
                    start=start,
                    size=position + size - start,
                    position=directory.base,
                    format_name=_last_format(data[start : position + size]),
                    extra=f" count={len(values)}",
                )
            if info is not None:
                session.found(info, values[0] if len(values) == 1 else [*values])
        position += size
    return True


def _entry(session: Session, table: TagTable, tag: str) -> TagInfo | None:
    choice = session.choose(table, tag)
    if isinstance(choice, TagInfo):
        return choice
    name = tag.removeprefix("WM/")
    if not re.fullmatch(r"[-\w]+", name, re.ASCII):
        return None
    info = new_tag_info(table, tag, upper_first(name))
    table.add(info)
    if session.verbose is not None:
        session.verbose.note(f"[adding Microsoft:{tag}]")
    return info
