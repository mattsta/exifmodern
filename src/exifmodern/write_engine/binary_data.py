"""Write tags that have fixed places in a block of data. Source: Writer.pl, sub WriteBinaryData."""

from __future__ import annotations

lazy import re
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer
lazy from exifmodern.table_engine.binary_data import MovedEntry, read_data_members
lazy from exifmodern.table_engine.directories import sub_table
lazy from exifmodern.table_engine.fixups import Fixup, PointerKind
lazy from exifmodern.table_engine.numbers import write_value
lazy from exifmodern.table_engine.session import Choice
lazy from exifmodern.table_engine.tables import TagInfo, TagTable
lazy from exifmodern.table_engine.values import FORMAT_SIZES, RawValue, read_value
lazy from exifmodern.write_engine.rules import WriteRule, table_rule
lazy from exifmodern.write_engine.writer import OldDirectory, Writer

_COUNTED = re.compile(r"(.*)\[(.*)\]", re.DOTALL)
_MAX_CONDITION_BYTES = 128
# stands for the size or the place of data that is only known later
LATER = 0xFEEDFEED
_LARGEST_INT16 = 0xFFFF


@dataclass(slots=True, eq=False)
class HiddenData:
    """Data of Sony that is outside all directories."""

    position: int
    size: int
    base: int
    fixup: Fixup = field(default_factory=Fixup)


def write_binary_data(
    writer: Writer, directory: OldDirectory, table: TagTable, layout: TagTable | None = None
) -> bytes | None:
    """Write a block. ``layout`` is a copy of the table with the places of tags in this one."""
    if not directory.exists:
        return None
    return _BinaryDataWriter(writer, directory, table, layout or table).write()


class _BinaryDataWriter:
    def __init__(
        self, writer: Writer, directory: OldDirectory, table: TagTable, layout: TagTable
    ) -> None:
        self._writer = writer
        self._directory = directory
        self._table = table
        self._layout = layout
        self._rules = table_rule(table)
        self._format = table.text("FORMAT") or "int8u"
        self._increment = FORMAT_SIZES.get(self._format, 1)
        self._data = bytearray(directory.old_data)
        self._moved = self._data_members()

    def _data_members(self) -> list[MovedEntry]:
        names = self._rules.properties.get("DATAMEMBER")
        if not isinstance(names, list):
            return []
        ids = [str(name) for name in names]
        return read_data_members(self._writer.session, self._directory, self._layout, ids)

    def write(self) -> bytes | None:
        if not self._data:
            return None
        rules = self._writer.rules_for(self._table)
        for rule in sorted(rules, key=lambda rule: float(rule.info.tag_id)):
            self._write_tag(rule)
        for tag_id in self._listed("IS_OFFSET"):
            if self._directory.fixup is not None:
                self._add_fixup(tag_id, self._directory.fixup)
        for tag_id in self._listed("IS_SUBDIR"):
            if not self._write_sub_directory(tag_id):
                break
        return bytes(self._data)

    def _listed(self, key: str) -> list[str]:
        value = self._rules.properties.get(key)
        return [str(item) for item in value] if isinstance(value, list) else []

    # --- places ------------------------------------------------------------------------

    def _entry(self, tag_id: str) -> int:
        """Return the place of a tag, after those before it whose length varies."""
        index = float(tag_id)
        shift = 0
        for moved in self._moved:
            if moved.index >= index:
                break
            shift = moved.shift
        return int(index) * self._increment + shift

    def _format_of(self, info: TagInfo, entry: int) -> tuple[str, int] | None:
        name = info.text("Format")
        if not name:
            return self._changed_format(info, self._format), 1
        if name == "string":
            return name, max(0, len(self._data) - entry)
        count = 1
        if counted := _COUNTED.fullmatch(name):
            name = counted[1]
            inputs = {"$size": len(self._data)}
            number = self._writer.session.number(counted[2], inputs)
            if number is None:
                return None
            count = number
        return self._changed_format(info, name), count

    def _changed_format(self, info: TagInfo, name: str) -> str:
        """Return the format that a hook chose, if one did."""
        index = float(info.tag_id)
        return next((moved.format for moved in self._moved if moved.index == index), name)

    def _read(self, entry: int, name: str, count: int) -> RawValue | None:
        size, order = len(self._data) - entry, self._writer.byte_order
        if entry < 0 or size <= 0:
            return None
        return read_value(bytes(self._data), entry, name, count, size, order)[0]

    # --- tags --------------------------------------------------------------------------

    def _write_tag(self, rule: WriteRule) -> None:
        writer, info = self._writer, rule.info
        if len(self._table.tags(info.tag_id)) > 1 or info.text("Condition"):
            if writer.session.choose(self._table, info.tag_id) is not info:
                return
        entry = self._entry(info.tag_id)
        has_own_layout = self._layout is not self._table
        placed = self._layout.tags(info.tag_id)[0] if has_own_layout else info
        found = self._format_of(placed, entry)
        if found is None:
            return
        name, count = found
        old = self._read(entry, name, count)
        change = writer.values.find(rule, writer.write_group)
        if old is None or writer.is_overwriting(change, old) <= 0:
            return
        value = writer.values.value(change)
        if not isinstance(value, str):
            # nothing can be deleted here
            return
        if member := info.text("DataMember"):
            writer.session.fields[member] = value
        if mask := info.number("Mask"):
            changed = to_integer(value) << info.number("BitShift") & mask
            value = str(changed | to_integer(old) & ~mask)
        if (data_tag := info.text("DataTag")) and not info.text("IsOffset"):
            value = self._size_of(data_tag, info, value)
        data = write_value(value, name, count, writer.byte_order)
        if data is None:
            writer.warn(f"Error packing {info.name} value")
            return
        self._data[entry : entry + len(data)] = data
        writer.say_value(f"- {self._directory.name}:{info.name}", old)
        writer.say_value(f"+ {self._directory.name}:{info.name}", value)
        writer.changes += 1

    def _size_of(self, data_tag: str, info: TagInfo, value: str) -> str:
        """Return the size of the data that a tag gives."""
        data = self._writer.value_by_name(data_tag)
        if not isinstance(data, str):
            return value
        number_format = info.text("Format") or self._table.text("FORMAT") or "int32u"
        if number_format.startswith("int16") and len(data) > _LARGEST_INT16:
            self._writer.error(f"{data_tag} is too large (64 KiB max. for this file)")
        return str(len(data))

    # --- offsets and directories -------------------------------------------------------

    def _add_fixup(self, tag_id: str, fixup: Fixup) -> None:
        info = self._writer.session.choose(self._table, tag_id)
        if not isinstance(info, TagInfo):
            return
        entry = self._entry(tag_id)
        if entry > len(self._data) - 4:
            return
        name = info.text("Format") or self._table.text("FORMAT") or "int32u"
        offset = self._read(entry, name, 1)
        if not offset:
            return
        marker = info.text("DataTag")
        size = 2 if name == "int16u" else 4
        fixup.add(entry, PointerKind(self._writer.byte_order, marker, size))
        pair = info.text("OffsetPair")
        if not marker or not pair:
            return
        length = self._read(int(pair) * self._increment + entry - self._place(tag_id), name, 1)
        if length is None:
            return
        position, length = to_integer(offset), to_integer(length)
        if marker == "HiddenData":
            self._writer.hidden_data = HiddenData(position, length, self._directory.base)
        elif marker == "PreviewImage" and self._writer.file_type == "JPEG":
            self._keep_preview(info, position, length, is_short=name != "int32u")

    def _place(self, tag_id: str) -> int:
        return int(float(tag_id)) * self._increment

    def _keep_preview(self, info: TagInfo, position: int, length: int, *, is_short: bool) -> None:
        """Hold a preview image until it is known whether it fits into the segment."""
        writer, directory = self._writer, self._directory
        preview = writer.preview or PreviewData()
        writer.preview = preview
        preview.is_short = preview.is_short or is_short
        preview.is_absolute = preview.is_absolute or info.text("IsOffset") == "3"
        new = writer.value_by_name("PreviewImage")
        if isinstance(new, str):
            preview.data = new.encode("latin-1")
        elif position >= 0 and position + length <= len(directory.data):
            preview.data = directory.data[position : position + length]
        else:
            preview.data = None

    def _write_sub_directory(self, tag_id: str) -> bool:
        """Write a directory inside this one. Return whether there may be more."""
        writer = self._writer
        entry = self._entry(tag_id)
        choice = writer.session.choose(self._table, tag_id)
        if choice is Choice.NONE:
            return True
        if entry >= len(self._data):
            return False
        if choice is Choice.NEEDS_VALUE:
            beginning = self._data[entry : entry + _MAX_CONDITION_BYTES].decode("latin-1")
            choice = writer.session.choose(self._table, tag_id, beginning)
        if not isinstance(choice, TagInfo) or choice.sub_directory is None:
            return True
        details = choice.sub_directory
        start, length = entry, len(self._data) - entry
        if "$" in (expression := details.get("Start") or ""):
            found = self._format_of(choice, entry)
            value = self._read(entry, *found) if found is not None else None
            if not value or value == "0":
                return True
            inputs = {"$val": value, "$dirStart": 0}
            number = writer.session.number(expression, inputs)
            if number is None or not 0 <= number <= len(self._data):
                return True
            available = len(self._data) - number
            start = number
            wanted = int(details.get("DirLen") or 0)
            # a header gives lengths to the first of several alternatives only
            if choice is self._table.tags(tag_id)[0]:
                wanted = self._directory.sub_lengths.get(tag_id, wanted)
            length = wanted if 0 < wanted <= available else available
        elif expression not in {"", "0"}:
            start = int(expression, 0)
            length = len(self._data) - start
        inner = OldDirectory(bytes(self._data), start, length, tag_info=choice)
        new = writer.write_directory(inner, sub_table(choice, self._table))
        if new:
            self._data[start : start + length] = new
        return True


@dataclass(slots=True, eq=False)
class PreviewData:
    """A preview image that is written when the size of all else is known.

    It is in the EXIF segment of a JPEG file if it fits, and after the image otherwise.
    """

    # None if it is outside the segment and still has to be read
    data: bytes | None = None
    fixup: Fixup = field(default_factory=Fixup)
    base_shift: int = 0
    has_base_shift: bool = True
    # pointers have only two bytes, so it must fit in the segment
    is_short: bool = False
    is_absolute: bool = False
    is_relative: bool = False
    is_trailer: bool = False
    was_contained: bool = False
    changes_base: bool = False
