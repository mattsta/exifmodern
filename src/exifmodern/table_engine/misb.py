"""Read the metadata of drones that transport streams have in packets, by the standards of MISB.

Source: ../exiftool/lib/Image/ExifTool/MISB.pm.
"""

from __future__ import annotations

lazy import math
lazy import re
lazy import struct

lazy from exifmodern.safe_expression.vm import ScalarReferenceValue
lazy from exifmodern.table_engine.directories import Directory, handle_tag
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, new_tag_info, tag_table
lazy from exifmodern.table_engine.values import RawValue, read_value

# the format of a number whose tag has none, by its size
_UNSIGNED = {1: "int8u", 2: "int16u", 4: "int32u", 8: "int64u"}
_SIGNED = {1: "int8s", 2: "int16s", 4: "int32s", 8: "int64s"}
_FLOATS = {2: "float16", 4: "float", 8: "double"}
# the integers that stand for the minimum and the maximum of a tag
_RANGES = {
    "int8u": (0, 0xFF),
    "int16u": (0, 0xFFFF),
    "int32u": (0, 0xFFFFFFFF),
    "int8s": (-127, 127),
    "int16s": (-32767, 32767),
    "int32s": (-2147483647, 2147483647),
}
# These tables describe their times with the same hash. ExifTool completes its groups when it shows
# the first of them, so that all times get the group of that one. Source: %timeInfo, sub GetGroup
_TABLES_WITH_TIME = frozenset(
    f"Image::ExifTool::MISB::{name}"
    for name in (
        "CompositeImaging",
        "Geopositioning",
        "RangeImage",
        "SAR",
        "UASDatalink",
        "VMTI",
    )
)
_KEY_SIZE = 16
# a tag's number has no more bytes once it needs these bits
_TOO_LARGE = 0xFE000000
# the first byte of a scaled number that stands for something else, from this one on
_FIRST_SPECIAL = 0xC8


def read_misb(session: Session, data: bytes, start: int) -> bool:
    """Read the records of a packet, and return whether there was a tag. Source: sub ParseMISB."""
    table, position = tag_table("Image::ExifTool::MISB::Main"), start
    verbose, is_read = session.verbose, False
    session.fields["FoundKLV"] = 0
    # the number is used up only if there was a tag, also one that is not shown
    number = session.document_count + 1
    session.fields["DOC_NUM"] = str(number)
    with session.indented():
        while position + _KEY_SIZE < len(data):
            key = data[position : position + _KEY_SIZE].hex()
            size = _read_length(data, position + _KEY_SIZE, len(data))
            if size is None:
                break
            length, position = size
            if not table.tags(key):
                if not session.shows_unknown:
                    position += length
                    continue
                _add_record(session, table, key, data[position + 4 : position + 5])
            available = min(length, len(data) - position)
            if verbose is not None and available < length:
                verbose.note(f"(truncated record, {length} bytes not available)")
            handle_tag(session, table, key, data=data, start=position, size=available)
            is_read |= table.tags(key)[0].sub_directory is None or bool(session.fields["FoundKLV"])
            position += available
    if is_read:
        session.set_document(number)
    session.fields.pop("DOC_NUM", None)
    return is_read


def _add_record(session: Session, table: TagTable, key: str, kind: bytes) -> None:
    """Add a record that the table does not have. Its ``kind`` tells whether it is a set."""
    info = new_tag_info(table, key, f"MISB_{key}")
    if kind in {b"\x02", b"\x03"}:
        info.sub_directory = {"TagTable": "Image::ExifTool::MISB::Unknown"}
    if session.verbose is not None:
        session.verbose.say(f"  [adding {info.name}]")
    table.add(info)


def _read_length(data: bytes, position: int, end: int) -> tuple[int, int] | None:
    """Return a length and where it ends. Long ones tell first how many bytes they have."""
    if position >= len(data):
        return 0, position + 1
    length = data[position]
    position += 1
    if length & 0x80:
        count = length & 0x7F
        if position + count > end:
            return None
        length = int.from_bytes(data[position : position + count])
        position += count
    return length, position


def _read_identifier(data: bytes, position: int, end: int) -> tuple[int, int] | None:
    """Return a number of 7 bits for each byte, and where it ends. Source: sub ReadBEROID."""
    if position >= len(data):
        return None
    byte = data[position]
    value = byte & 0x7F
    position += 1
    while byte & 0x80:
        if value & _TOO_LARGE or position >= end:
            return None
        byte = data[position]
        value = value << 7 | byte & 0x7F
        position += 1
    return value, position


def _read_scaled(data: bytes, minimum: float, maximum: float) -> RawValue:
    """Return a number whose integer counts from the minimum. Source: sub ReadIMAPB."""
    if not 1 <= len(data) <= 8:
        return "<err>"
    first = data[0]
    if first >= _FIRST_SPECIAL:
        if first in {0xC8, 0xE8}:
            return "+inf" if first == _FIRST_SPECIAL else "-inf"
        return {0xD0: "NaN", 0xF0: "undef"}.get(first & 0xF8, "<reserved>")
    difference = maximum - minimum
    scale = int(math.log(difference) / math.log(2))
    if 2.0**scale < difference:
        scale += 1
    step = 2.0 ** (scale - 8 * len(data) + 1)
    value = minimum + step * int.from_bytes(data)
    return 0 if minimum < 0 < maximum and abs(value) < 0.5 * step else value


def _scale(value: RawValue, format_name: str, info: TagInfo) -> RawValue:
    """Return a number between the minimum and the maximum of its tag."""
    if format_name not in _RANGES or value == "":
        return value
    lowest, highest = _RANGES[format_name]
    # of several numbers, Perl uses the first
    number = int(str(value).partition(" ")[0])
    if number < lowest:
        return "n/a"
    minimum, maximum = float(info.text("Min")), float(info.text("Max"))
    return minimum + (number - lowest) / (highest - lowest) * (maximum - minimum)


def _format_of(info: TagInfo | None, length: int) -> str:
    name = info.text("Format") if info is not None else ""
    if name == "float":
        return _FLOATS.get(length, "")
    is_signed = info is not None and info.has("Signed")
    return name or (_SIGNED if is_signed else _UNSIGNED).get(length, "")


def _read_item(
    session: Session, info: TagInfo | None, format_name: str, whole: bytes, start: int, end: int
) -> RawValue | ScalarReferenceValue | None:
    """Return the value of a tag. ``None`` is for a number that does not end."""
    data = whole[start:end]
    if not format_name:
        text = data.decode("latin-1")
        is_text = re.fullmatch(r"[\t\n\r\x20-\x7e]*\n?", text) is not None
        return text if is_text else ScalarReferenceValue(text)
    if format_name == "IMAPB" and info is not None:
        return _read_scaled(data, float(info.text("Min")), float(info.text("Max")))
    if format_name == "BER-OID":
        # one without a size takes the byte that follows
        number = _read_identifier(whole, start, end)
        return None if number is None else number[0]
    if format_name == "float16":
        half: float = struct.unpack("<e" if session.byte_order == "II" else ">e", data)[0]
        return half
    value, _rational = read_value(data, 0, format_name, None, len(data), session.byte_order)
    if value is not None and info is not None and "Min" in info.properties:
        return _scale(value, format_name, info)
    return value


def process_klv(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessKLV."""
    data, position = directory.data, directory.start
    end, is_read = position + directory.length, False
    if session.verbose is not None:
        session.verbose.directory(directory.name, size=directory.length)
    while position < end - 1:
        number = _read_identifier(data, position, end)
        size = None if number is None else _read_length(data, number[1], end)
        if number is None or size is None:
            break
        tag, (length, position) = str(number[0]), size
        if position + length > end:
            break
        entries = table.tags(tag)
        info = entries[0] if entries else None
        format_name = _format_of(info, length)
        value = _read_item(session, info, format_name, data, position, position + length)
        extra = ""
        if session.verbose is not None and info is not None and "Min" in info.properties:
            extra = f", Min={info.text('Min')}, Max={info.text('Max')}"
        if info is not None and "Groups" in info.properties and table.name in _TABLES_WITH_TIME:
            session.fields.setdefault("MISBTimeGroup", table.group(1))
            session.set_group1(session.text("MISBTimeGroup"))
        handle_tag(
            session,
            table,
            tag,
            value,
            data=data,
            start=position,
            size=length,
            format_name=format_name,
            extra=extra,
        )
        session.set_group1("")
        is_read = True
        position += length
    if is_read:
        session.fields["FoundKLV"] = 1
    return is_read
