"""Write Canon maker notes. Source: lib/Image/ExifTool/Canon.pm and CanonCustom.pm."""

from __future__ import annotations

lazy import re

lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.canon_lens_corrections import lens_correction_layout
lazy from exifmodern.table_engine.fixups import PointerKind
lazy from exifmodern.table_engine.numbers import integer, write_value
lazy from exifmodern.table_engine.tables import TagTable
lazy from exifmodern.table_engine.values import RawValue, get_integer, read_value
lazy from exifmodern.write_engine.binary_data import write_binary_data
lazy from exifmodern.write_engine.exif import write_exif
lazy from exifmodern.write_engine.rules import WriteRule
lazy from exifmodern.write_engine.writer import OldDirectory, Writer

_TIFF_MAGIC = 0x2A
_GROUP_HEADER, _ENTRY_HEADER = 12, 8
# a tag whose count is one too small in the first firmware of the EOS-1D X Mark III, and the next
_SHORT_TAG, _SHORT_COUNT, _FOLLOWING_TAG = 0x70C, 0x66, 0x70F


def write_canon(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Add a footer as some models do, which tells where the maker notes were at first.

    Source: sub WriteCanon.
    """
    data = write_exif(writer, directory, table)
    if not data or directory.fixup is None:
        return data
    order = writer.byte_order
    data += order.encode() + integer(_TIFF_MAGIC, 2, order) + bytes(4)
    directory.fixup.add(len(data) - 4, PointerKind(order))
    return data


def write_lens_corrections(
    writer: Writer, directory: OldDirectory, table: TagTable
) -> bytes | None:
    """Write what is corrected for a lens. Source: sub WriteVignettingCorr."""
    layout = lens_correction_layout(writer.session, directory, table)
    return write_binary_data(writer, directory, table, layout)


def write_canon_custom(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Write custom functions that have a byte each. Source: sub WriteCanonCustom."""
    data = bytearray(directory.old_data)
    if not data:
        return None
    order, size = writer.byte_order, len(data)
    # the first number is the size
    stated = get_integer(data, 0, 2, order)
    is_d60 = re.search(r"\bD60\b", writer.session.text("Model")) is not None
    if stated != size and not (is_d60 and stated + 2 == size):
        writer.warn("Invalid CanonCustom data")
        return None
    rules = {int(rule.info.tag_id): rule for rule in writer.rules_for(table)}
    for position in range(2, size, 2):
        number = get_integer(data, position, 2, order)
        tag_id, old = number >> 8, number & 0xFF
        if (rule := rules.get(tag_id)) is None:
            continue
        change = writer.values.find(rule)
        if not writer.is_overwriting(change, old):
            continue
        new = writer.values.value(change)
        if not isinstance(new, str):
            # nothing can be deleted here
            continue
        data[position : position + 2] = integer((to_integer(new) & 0xFF) + (tag_id << 8), 2, order)
        writer.say_value(f"- {directory.name}:{rule.info.name}", old)
        writer.say_value(f"+ {directory.name}:{rule.info.name}", new)
        writer.changes += 1
    return bytes(data)


def write_canon_custom2(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Write custom functions in groups. Source: subs WriteCanonCustom2, ProcessCanonCustom2."""
    data = bytearray(directory.old_data)
    order, size = writer.byte_order, len(data)
    if size < 2:
        return None
    if get_integer(data, 0, 2, order) != size or size < 8:
        writer.warn("Invalid CanonCustom2 data")
        return None
    writer.say(0, "  Rewriting CanonCustom2")
    position = 8
    while position + _GROUP_HEADER <= size:
        number, length, count = (
            get_integer(data, position + part, 4, order) for part in range(0, 12, 4)
        )
        if length < 8:
            break
        position += _GROUP_HEADER
        end = position + length - 8
        if end > size:
            writer.warn(f"Corrupted CanonCustom2 group {number}")
            return None
        missing = count - _write_custom_group(writer, table, data, position, end)
        if missing:
            text = f"Missing {missing} entries in CanonCustom2 group {number} directory"
            writer.warn(text, 1)
        position = end
    if position != size:
        writer.warn("Possibly corrupted CanonCustom2 data")
        return None
    return bytes(data)


def _write_custom_group(
    writer: Writer, table: TagTable, data: bytearray, position: int, end: int
) -> int:
    """Write the entries of one group. Return how many there are."""
    order = writer.byte_order
    rules = {id(rule.info): rule for rule in writer.rules_for(table)}
    new_ids = {rule.info.tag_id for rule in rules.values()}
    found = 0
    while position + _ENTRY_HEADER < end:
        tag_id = str(get_integer(data, position, 4, order))
        count = get_integer(data, position + 4, 4, order)
        following = position + _ENTRY_HEADER + count * 4
        if following > end:
            break
        is_short = tag_id == str(_SHORT_TAG) and count == _SHORT_COUNT
        if is_short and following + _ENTRY_HEADER < end:
            if get_integer(data, following + 4, 4, order) == _FOLLOWING_TAG:
                writer.warn("Fixed incorrect CanonCustom tag 0x70c size", 1)
                count += 1
        position += _ENTRY_HEADER
        if tag_id in new_ids:
            old, _ = read_value(bytes(data), position, "int32s", count, count * 4, order)
            info = writer.session.choose(table, tag_id, perl_string(old), "", count)
            if (rule := rules.get(id(info))) is not None:
                _write_custom_tag(writer, rule, data, position, old, count)
        found += 1
        position += 4 * count
    return found


def _write_custom_tag(
    writer: Writer,
    rule: WriteRule,
    data: bytearray,
    position: int,
    old: RawValue | None,
    count: int,
) -> None:
    change = writer.values.find(rule)
    if not writer.is_overwriting(change, old):
        return
    new = writer.values.value(change)
    if not isinstance(new, str):
        return
    value = write_value(new, "int32s", count, writer.byte_order)
    if value is not None:
        data[position : position + len(value)] = value
    writer.say_value(f"- CanonCustom:{rule.info.name}", old)
    writer.say_value(f"+ CanonCustom:{rule.info.name}", new)
    writer.changes += 1
