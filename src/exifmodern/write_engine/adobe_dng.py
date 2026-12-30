"""Write what Adobe's DNG converter keeps of the original raw file.

Source: lib/Image/ExifTool/DNG.pm.
"""

from __future__ import annotations

lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.convert import EvaluateInputs
lazy from exifmodern.safe_expression.vm import perl_truthy
lazy from exifmodern.table_engine.canon_files import CRW_FORMATS
lazy from exifmodern.table_engine.directories import sub_table
lazy from exifmodern.table_engine.fixups import Fixup
lazy from exifmodern.table_engine.maker_notes import locate_ifd
lazy from exifmodern.table_engine.numbers import integer, write_value
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, tag_table
lazy from exifmodern.table_engine.values import FORMAT_SIZES, ByteOrder, get_integer, read_value
lazy from exifmodern.write_engine.directory_writers import find_writer
lazy from exifmodern.write_engine.rules import write_rule
lazy from exifmodern.write_engine.writer import OldDirectory, Writer

_ORDERS: dict[bytes, ByteOrder] = {b"II": "II", b"MM": "MM"}
_START = b"Adobe\0"
_MAKER_NOTES = "MakN"
WRITE_MAKER_NOTES = "Image::ExifTool::DNG::ProcessAdobeMakN"
_MINOLTA_WRITER = "Image::ExifTool::MinoltaRaw::WriteMRW"
_HEADER_SIZE, _LONG_HEADER_SIZE = 6, 18
_DESCRIPTION_TAG = 0x0805


def write_adobe_data(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Source: subs WriteAdobeStuff and ProcessAdobeData."""
    data = directory.data
    if not data.startswith(_START):
        return None
    writer.session.byte_order = "MM"
    position = directory.start + len(_START)
    end = directory.start + directory.length
    output = bytearray()
    while position + 8 <= end:
        tag_id = data[position : position + 4].decode("latin-1")
        size = get_integer(data, position + 4, 4, "MM")
        position += 8
        if position + size > end:
            break
        value = _part(writer, directory, table, tag_id, position, size)
        if value:
            output += tag_id.encode("latin-1") + len(value).to_bytes(4) + value
            output += bytes(len(value) & 1)
        position += size + (size & 1)
    if position != end:
        writer.warn(f"{position} {end} Adobe private data is corrupt")
    return _START + output if output else None


def _part(
    writer: Writer, directory: OldDirectory, table: TagTable, tag_id: str, start: int, size: int
) -> bytes:
    """Return the new data of a part. Unknown ones are lost, as in ExifTool."""
    old = directory.data[start : start + size]
    infos = table.tags(tag_id)
    if not infos:
        return b""
    name, inner_table, writer_name = "AdobeMakN", table, WRITE_MAKER_NOTES
    if tag_id != _MAKER_NOTES:
        details = infos[0].sub_directory
        if details is None:
            return old
        name, inner_table = infos[0].name, sub_table(infos[0], table)
        writer_name = details.get("ProcessProc", "")
    inner = OldDirectory(
        directory.data,
        start,
        size,
        data_position=directory.data_position,
        base=directory.base,
        name=name,
        has_address=True,
    )
    new = writer.write_directory(inner, inner_table, writer_name)
    return old if new is None else new


def write_adobe_maker_notes(
    writer: Writer, directory: OldDirectory, table: TagTable
) -> bytes | None:
    """Source: sub ProcessAdobeMakN."""
    data, start, length = directory.data, directory.start, directory.length
    order = _ORDERS.get(data[start : start + 2])
    if length < _HEADER_SIZE or order is None:
        return None
    original = get_integer(data, start + 2, 4, "MM")
    writer.session.byte_order = order
    # Camera Raw copies the maker notes of JPEG images from the wrong place
    is_long = length >= _LONG_HEADER_SIZE and data[start + 6 : start + 10] == b"\0\0\0\1"
    header = _LONG_HEADER_SIZE if is_long else _HEADER_SIZE
    begin = start + header
    beginning = data[begin : begin + min(length - header, 48)].decode("latin-1")
    info = writer.session.choose(table, _MAKER_NOTES, beginning)
    if not isinstance(info, TagInfo) or info.sub_directory is None:
        return None
    details = info.sub_directory
    inner = OldDirectory(
        data,
        begin,
        length - header,
        data_position=directory.data_position,
        base=directory.base,
        name="MakerNotes",
        name_in_table=info.name,
        parent=directory.name,
        tag_info=info,
        fix_base=int(details.get("FixBase") or 0),
        entry_based=details.get("EntryBased", "0") != "0",
        is_maker_note=info.has("MakerNotes"),
        has_address=True,
    )
    if not locate_ifd(writer.session, inner):
        writer.warn("Maker notes could not be parsed")
        return None
    maker_header = inner.start - begin
    if not details.get("Base"):
        shift = directory.data_position + begin - original
        inner.base += shift
        inner.data_position -= shift
    fixup = inner.fixup = Fixup()
    changes = writer.changes
    new = writer.write_directory(inner, tag_table(details["TagTable"]))
    if new is None or writer.changes == changes:
        writer.changes = changes
        return None
    if not new:
        return b""
    if inner.relative:
        fixup.shift += directory.data_position + begin + directory.base - inner.base
    else:
        fixup.shift += original
    if inner.was_block:
        # its header is there already
        maker_header = 0
    fixup.shift += maker_header
    changed = bytearray(new)
    fixup.apply(changed)
    return data[start : begin + maker_header] + changed


def write_adobe_mrw(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Write the parts of a Minolta raw file. Source: sub ProcessAdobeMRW."""
    old = directory.old_data
    write = find_writer(_MINOLTA_WRITER)
    if write is None:
        writer.error(f"{_MINOLTA_WRITER} is not there to write {directory.name}")
        return None
    # damaged data can be shorter than their header
    data = b"\0MRM" + ((len(old) - 4) & 0xFFFFFFFF).to_bytes(4) + old[4:]
    new = write(writer, OldDirectory(data, length=len(data)), table)
    return old[:4] + new[8:] if new else None


def write_adobe_crw(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Write the values of a Canon raw file, which are in one list. Source: ProcessAdobeCRW."""
    data = directory.old_data
    order = _ORDERS.get(data[:2])
    if len(data) < 4 or order is None:
        return None
    output = bytearray(data[:4])
    count = get_integer(data, 2, 2, "MM")
    changes = writer.changes
    position = 4
    index = 0
    while index < count and position + 6 <= len(data):
        tag = get_integer(data, position, 2, "MM")
        size = get_integer(data, position + 2, 4, "MM")
        position += 6
        if position + size > len(data):
            break
        value = data[position : position + size]
        writer.session.byte_order = order
        value = _crw_value(writer, directory, table, tag, value)
        output += integer(tag, 2, "MM") + integer(len(value), 4, "MM") + value
        if tag & 0x3FFF == _DESCRIPTION_TAG:
            # conditions of the tags after it ask for the directory
            writer.session.fields["DIR_NAME"] = "ImageDescription"
        position += size
        index += 1
    writer.session.byte_order = "MM"
    if index != count:
        writer.warn("Truncated CRW notes")
    elif position < len(data):
        writer.warn(f"{len(data) - position} extra bytes at end of CRW notes")
    if index != count or writer.changes == changes:
        writer.changes = changes
        return None
    return bytes(output)


def _crw_value(
    writer: Writer, directory: OldDirectory, table: TagTable, tag: int, value: bytes
) -> bytes:
    tag_id = str(tag & 0x3FFF)
    info = writer.session.choose(table, tag_id, value.decode("latin-1"))
    if not isinstance(info, TagInfo):
        return value
    if (details := info.sub_directory) is not None and "TagTable" in details:
        start = writer.session.number(details.get("Start") or "0", {}) or 0
        if validate := details.get("Validate"):
            inputs: EvaluateInputs = {
                "$dirData": ScalarReferenceValue(value.decode("latin-1")),
                "$subdirStart": start,
                "$size": len(value),
            }
            if not perl_truthy(writer.session.evaluate(validate, inputs)):
                writer.warn(f"Invalid {info.name} data")
                return value
        inner = OldDirectory(value, start, len(value) - start, parent=directory.name)
        new = writer.write_directory(inner, sub_table(info, table))
        return value[:start] + new if new else value
    rule = write_rule(info)
    if not writer.values.for_rule(rule):
        return value
    name = info.text("Format") or CRW_FORMATS.get(tag >> 8 & 0x38, "")
    count = info.number("Count")
    if not info.text("Count") and tag & 0x4000 and name not in {"", "string"}:
        count = 1
    name = name or "undef"
    count = count or len(value) // FORMAT_SIZES[name]
    order = writer.byte_order
    old, _ = read_value(value, 0, name, count, len(value), order)
    change = writer.values.find(rule)
    if not writer.is_overwriting(change, old):
        return value
    text = writer.values.value(change)
    data = write_value(text, name, count, order) if isinstance(text, str) else None
    if data is None or not isinstance(text, str):
        return value
    writer.say_value(f"- CanonRaw:{info.name}", value)
    writer.say_value(f"+ CanonRaw:{info.name}", text)
    writer.changes += 1
    return data
