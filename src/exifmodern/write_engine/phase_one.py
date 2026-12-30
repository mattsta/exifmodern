"""Write Phase One maker notes. Source: lib/Image/ExifTool/PhaseOne.pm, sub WritePhaseOne."""

from __future__ import annotations

lazy import re
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.directories import sub_table
lazy from exifmodern.table_engine.fixups import Fixup, PointerKind
lazy from exifmodern.table_engine.numbers import integer, write_value
lazy from exifmodern.table_engine.tables import TagInfo, TagTable
lazy from exifmodern.table_engine.values import FORMAT_SIZES, ByteOrder, get_integer, read_value
lazy from exifmodern.table_engine.vendor_readers import PHASE_ONE_FORMATS
lazy from exifmodern.write_engine.rules import WriteRule, write_rule
lazy from exifmodern.write_engine.writer import OldDirectory, Writer

_MAIN_HEADER = re.compile(rb"IIII.waR|MMMMRaw.", re.DOTALL)
_CALIBRATION_HEADER = re.compile(rb"IIII\x01\0\0\0|MMMM\0\0\0\x01")
_HEADER_SIZE, _COUNTS_SIZE = 12, 8
_MAIN_ENTRY_SIZE = 16
_ORDERS: dict[bytes, ByteOrder] = {b"II": "II", b"MM": "MM"}
_LARGEST_SIZE = 0x7FFFFFFF
# larger values are left out when the maker notes are copied
_LARGEST_COPIED = 8192


@dataclass(slots=True)
class _Output:
    """The header, the values and then the directory."""

    header: bytearray
    entries: bytearray
    values: bytearray = field(default_factory=bytearray)
    fixup: Fixup = field(default_factory=Fixup)


def write_phase_one(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    rules = {rule.info.tag_id: rule for rule in writer.rules_for(table)}
    if not (rules or writer.drops_tags or "PhaseOne" in writer.edited):
        return None
    data = directory.old_data
    entry_size = int(str(table.variables.get("ENTRY_SIZE") or 0))
    if len(data) < _HEADER_SIZE:
        return None
    if not entry_size:
        writer.warn(f"No ENTRY_SIZE for {table.name}")
        return None
    kind = table.text("TAG_PREFIX") or "PhaseOne"
    pattern = _MAIN_HEADER if entry_size == _MAIN_ENTRY_SIZE else _CALIBRATION_HEADER
    if not pattern.match(data):
        if entry_size != _MAIN_ENTRY_SIZE:
            writer.warn(f"Unrecognized {kind} directory version")
        return None
    order = writer.session.byte_order = _ORDERS[data[:2]]
    start = get_integer(data, 8, 4, order)
    if start + _COUNTS_SIZE > len(data):
        return None
    count = get_integer(data, start, 4, order)
    first = start + _COUNTS_SIZE
    if not 2 <= count <= 300 or first + entry_size * count > len(data):
        return None
    output = _Output(bytearray(data[:_HEADER_SIZE]), bytearray(data[start:first]))
    entries = _EntryWriter(writer, directory, table, data, rules, output)
    for index in range(count):
        if not entries.write(index, first + entry_size * index, entry_size, kind):
            return None
    output.fixup.shift = len(output.header)
    output.fixup.apply(output.entries)
    output.header[8:12] = integer(len(output.header) + len(output.values), 4, order)
    return bytes(output.header + output.values + output.entries)


@dataclass(slots=True)
class _EntryWriter:
    writer: Writer
    directory: OldDirectory
    table: TagTable
    data: bytes
    # the tags that have new values, by ID
    rules: dict[str, WriteRule]
    output: _Output

    def write(self, index: int, entry: int, entry_size: int, kind: str) -> bool:
        """Write one entry. Return ``False`` after an error."""
        writer, data, output = self.writer, self.data, self.output
        order = writer.byte_order
        tag_id = str(get_integer(data, entry, 4, order))
        size = get_integer(data, entry + entry_size - 8, 4, order)
        name = "undef"
        if entry_size == _MAIN_ENTRY_SIZE:
            name = PHASE_ONE_FORMATS.get(get_integer(data, entry + 4, 4, order), "")
            if not name:
                writer.warn(f"Possibly invalid {kind} IFD entry {index}", 1)
                self.rules.pop(tag_id, None)
        position = entry + entry_size - 4
        if size > 4:
            if size > _LARGEST_SIZE:
                writer.error(f"Invalid size for {kind} IFD entry {index}", 1)
                return False
            position = get_integer(data, position, 4, order)
            if position + size > len(data):
                writer.error(f"Invalid offset 0x{position:04x} for {kind} IFD entry {index}", 1)
                return False
        value = data[position : position + size]
        choice = writer.session.choose(self.table, tag_id)
        info = choice if isinstance(choice, TagInfo) else None
        if (rule := self.rules.get(tag_id)) is not None:
            info = rule.info
            value = self._changed(rule, value, name)
        elif info is not None and info.sub_directory is not None:
            inner = OldDirectory(value, 0, len(value), name=info.name)
            value = writer.write_directory(inner, sub_table(info, self.table)) or value
        elif writer.drops_tags and (
            (info is not None and write_rule(info).has("Drop")) or size > _LARGEST_COPIED
        ):
            left = get_integer(output.entries, 0, 4, order) - 1
            output.entries[:4] = integer(left, 4, order)
            return True
        self._add(data[entry : entry + entry_size - 8], value, info)
        return True

    def _changed(self, rule: WriteRule, value: bytes, name: str) -> bytes:
        writer, order = self.writer, self.writer.byte_order
        name = rule.info.text("Format") or name
        count = len(value) // FORMAT_SIZES[name]
        old, _ = read_value(value, 0, name, count, len(value), order)
        change = writer.values.find(rule)
        if not writer.is_overwriting(change, old):
            return value
        text = writer.values.value(change)
        # only these may get another length
        count = 0 if name in {"string", "undef"} else count
        new = write_value(text, name, count, order) if isinstance(text, str) else None
        if new is None or not isinstance(text, str):
            return value
        writer.say_value(f"- {self.directory.name}:{rule.info.name}", old)
        writer.say_value(f"+ {self.directory.name}:{rule.info.name}", text)
        writer.changes += 1
        return new

    def _add(self, head: bytes, value: bytes, info: TagInfo | None) -> None:
        output, order = self.output, self.writer.byte_order
        size = len(value)
        output.entries += head + integer(size, 4, order)
        padded = value + bytes(-size & 3 if size else 4)
        if size <= 4:
            output.entries += padded
        elif info is not None and write_rule(info).has("PutFirst"):
            output.entries += integer(len(output.header), 4, order)
            output.header += padded
        else:
            output.fixup.add(len(output.entries), PointerKind(order))
            output.entries += integer(len(output.values), 4, order)
            output.values += padded
