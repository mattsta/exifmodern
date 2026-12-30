"""Write the segment that Photoshop adds to images for the web. Source: APP12.pm."""

from __future__ import annotations

lazy import struct

lazy from exifmodern.table_engine.tables import TagTable
lazy from exifmodern.write_engine.rules import WriteRule
lazy from exifmodern.write_engine.writer import OldDirectory, Writer


def write_ducky(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Source: sub WriteDucky."""
    writer.session.byte_order = "MM"
    data, position = directory.old_data, 0
    new_tags = {int(rule.info.tag_id): rule for rule in writer.rules_for(table)}
    found: list[tuple[int, bytes | None]] = []
    while position + 4 <= len(data):
        tag, size = struct.unpack_from(">HH", data, position)
        position += 4
        if position + size > len(data):
            writer.warn("Invalid Ducky block length")
            return None
        value: bytes | None = data[position : position + size]
        position += size
        if rule := new_tags.get(tag):
            value = _changed(writer, rule, value)
        found.append((tag, value))
    known = {tag for tag, _ in found}
    # ExifTool begins with the last one
    for tag in sorted(new_tags.keys() - known, reverse=True):
        found.append((tag, _changed(writer, new_tags[tag], None)))
    blocks = [
        struct.pack(">HH", tag, len(value) & 0xFFFF) + value
        for tag, value in found
        if value is not None
    ]
    return b"".join([*blocks, b"\0\0"]) if blocks else b""


def _changed(writer: Writer, rule: WriteRule, old: bytes | None) -> bytes | None:
    """Return the value to write for a tag, or ``None`` for no tag."""
    entry, name = writer.values.find(rule), f"Ducky:{rule.info.name}"
    if old is not None:
        if not writer.is_overwriting(entry, old.decode("latin-1")):
            return old
        writer.say_value(f"- {name}", old)
    elif entry is None or not entry.creates:
        return None
    value = writer.new_data(entry)
    writer.changes += 1
    if value is not None:
        writer.say_value(f"+ {name}", value)
    return value
