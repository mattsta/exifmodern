"""Read tables of fixed positions in a block of data.

Source: ../exiftool/lib/Image/ExifTool.pm, sub ProcessBinaryData.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Sequence

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.convert import (
    EvaluateInputs,
    EvaluateInputValue,
)
lazy from exifmodern.safe_expression.vm import perl_truthy
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import Directory, process_directory
lazy from exifmodern.table_engine.expressions import with_result
lazy from exifmodern.table_engine.session import Choice, Session
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, tag_table
lazy from exifmodern.table_engine.values import FORMAT_SIZES, RawValue, get_integer, read_value
lazy from exifmodern.table_engine.verbose import VerboseOutput

_BINARY_DATA = "Image::ExifTool::ProcessBinaryData"
_COUNTED_FORMAT_RE = re.compile(r"(.*)\[(.*)\]", re.DOTALL)
_CONSTANT_HOOK_RE = re.compile(r"\$varSize (\+?)= (-?\d+)", re.ASCII)
_MAX_CONDITION_BYTES = 128
# a table for drones has its groups under this name, so for Perl they are the tag at zero
_MISTAKEN_ID = "Groups"
_UNKNOWN_LIMIT = 65536


def process_binary_data(session: Session, directory: Directory, table: TagTable) -> bool:
    hidden = session.hide_unknown
    session.hide_unknown = session.unknown_level < 2
    try:
        _BinaryDataReader(session, directory, table).read()
    finally:
        session.hide_unknown = hidden
    return True


@dataclass(frozen=True, slots=True)
class MovedEntry:
    """How far the entries after one are from their places, because its length varies."""

    index: float
    shift: int
    format: str


def read_data_members(
    session: Session, directory: Directory, table: TagTable, names: Sequence[str]
) -> list[MovedEntry]:
    """Read the tags that others depend on, before writing. Return where entries move."""
    reader = _BinaryDataReader(session, directory, table, names)
    reader.read()
    return reader.moved


class _BinaryDataReader:
    def __init__(
        self,
        session: Session,
        directory: Directory,
        table: TagTable,
        only: Sequence[str] | None = None,
    ) -> None:
        self._only = only
        self.moved: list[MovedEntry] = []
        self._session = session
        self._directory = directory
        self._table = table
        self._data = directory.data
        self._start = directory.start
        self._size = max(0, min(directory.length, len(directory.data) - directory.start))
        self._default_format = table.text("FORMAT") or "int8u"
        self._increment = FORMAT_SIZES.get(self._default_format, 1)
        self._values: dict[str, EvaluateInputValue] = {}
        # how much longer than declared the variable-length values so far were
        self._shift = 0
        self._next_index = 0.0
        # the number of positions, if unknown ones are shown
        self._last = 0

    def read(self) -> None:
        if (verbose := self._session.verbose) is not None:
            # a damaged directory may start after its end
            size = min(self._directory.length, self._size)
            verbose.directory("BinaryData", size=size, order=self._session.byte_order)
        for tag_id in self._tag_ids():
            if not self._read_tag(tag_id):
                break

    def _tag_ids(self) -> list[str]:
        if self._only is not None:
            return [*self._only]
        known = self._table.tag_ids
        if self._session.unknown_level > 1:
            known = [*known, *self._table.added_ids]
        ids = {tag_id: _position_of(tag_id) for tag_id in known if _is_number(tag_id)}
        first = self._table.text("FIRST_ENTRY")
        if self._session.unknown_level > 1 and first:
            limit = self._last = min(self._size, _UNKNOWN_LIMIT) // self._increment
            # ExifTool leaves out whole positions before FIRST_ENTRY here, even known ones
            ids = {tag_id: index for tag_id, index in ids.items() if "." in tag_id}
            ids |= {str(index): float(index) for index in range(int(first), limit)}
        # negative positions count from the end, so they come last
        return sorted(ids, key=lambda tag_id: (ids[tag_id] < 0, ids[tag_id]))

    def _read_tag(self, tag_id: str) -> bool:
        """Read one tag. Return whether there is data left for the next."""
        index = _position_of(tag_id)
        entry = int(index) * self._increment + self._shift
        if entry < 0:
            entry += self._size
            if entry < 0:
                return True
        info = self._choose(tag_id, entry)
        if info is None:
            return True
        if info.unknown and (
            info.unknown > self._session.unknown_level or index < self._next_index
        ):
            return True
        more = self._size - entry
        if more <= 0:
            return False
        position = _Position(entry, more, self._default_format, 1)
        if not self._resolve_format(info, position):
            return not position.stops
        shift, hook = self._shift, info.text("Hook")
        if hook:
            self._run_hook(hook, position)
        if hook or position.is_variable:
            self.moved.append(MovedEntry(index, self._shift, position.format))
            if self._only is not None and info.has("LargeTag"):
                return True
        previous_index = self._next_index
        # a tag that looks ahead does not use up what it reads
        if self._session.unknown_level > 1 and not info.has("LookAhead"):
            used = int(index)
            if not position.is_variable:
                used += FORMAT_SIZES.get(position.format, 1) * position.count // self._increment
            self._next_index = max(self._next_index, used)
        value, rational = self._value(info, position)
        if value is None:
            return True
        if (verbose := self._session.verbose) is not None:
            self._show(verbose, tag_id, info, value, position)
            if shift != self._shift:
                sign, moved = "-" if self._shift < 0 else "+", abs(self._shift)
                text = f"[offsets adjusted by {sign}0x{moved:04x} after 0x{int(index):04x}"
                verbose.note(f"{text} {info.name}]", above=2)
        if info.sub_directory is not None:
            self._read_sub_directory(info, position, value)
            return True
        if (is_offset := info.text("IsOffset")) and is_offset != "3":
            if perl_truthy(self._session.evaluate(is_offset, {"$val": value})):
                value = to_integer(value) + self._directory.base + self._session.base
        self._values[tag_id] = value
        base = self._session.fields["BASE"]
        if info.has("SetBase"):
            self._session.fields["BASE"] = self._session.base + self._directory.base
        key = self._session.found(info, value, rational=rational)
        if key is None:
            # the tag did not want its data, so unknown tags may show it
            self._next_index = previous_index
        elif position.stored_size is not None:
            # ExifTool keeps only those that tell their size themselves
            self._session.keep_stored(
                key, self._data, self._start + position.entry, position.stored_size
            )
        self._session.fields["BASE"] = base
        return True

    def _show(
        self,
        verbose: VerboseOutput,
        tag_id: str,
        info: TagInfo,
        value: RawValue,
        position: _Position,
    ) -> None:
        if info.has("Hidden"):
            return
        size = position.more
        if info.sub_directory is None or info.text("Format"):
            size = min(position.count * FORMAT_SIZES.get(position.format, 1), size)
        mask = info.number("Mask")
        extra = f", mask 0x{mask:02x}" if mask else ""
        if _position_of(tag_id) != position.entry:
            extra += f", offset 0x{position.entry:04x}"
        verbose.tag(
            tag_id,
            info,
            value,
            table=self._table,
            data=self._data,
            start=self._start + position.entry,
            size=size,
            position=self._directory.base + self._directory.data_position,
            format_name=position.format,
            count=position.count,
            extra=extra,
        )

    def _choose(self, tag_id: str, entry: int) -> TagInfo | None:
        if self._last and not self._table.tags(tag_id):
            # the tag may have a position that counts from the end
            from_end = _position_of(tag_id) - self._last
            tag_id = f"{from_end:g}" if self._table.tags(f"{from_end:g}") else tag_id
        choice = self._session.choose(self._table, tag_id)
        if choice is Choice.NEEDS_VALUE:
            if entry >= self._size:
                return None
            start = self._start + entry
            end = start + min(self._size - entry, _MAX_CONDITION_BYTES)
            prefix = self._data[start:end].decode("latin-1")
            choice = self._session.choose(self._table, tag_id, prefix)
        return choice if isinstance(choice, TagInfo) else None

    def _resolve_format(self, info: TagInfo, position: _Position) -> bool:
        """Work out the format and count. Return ``False`` to skip the tag."""
        name = info.text("Format")
        if not name:
            return True
        if name == "string":
            position.format, position.count = name, position.more
        elif name == "pstring":
            position.format = "string"
            position.count = self._integer(position, 1)
            position.skip(1)
        elif name in FORMAT_SIZES:
            position.format = name
        elif counted := _COUNTED_FORMAT_RE.fullmatch(name):
            return self._resolve_count(counted[1], counted[2], position)
        elif name.startswith("var_"):
            return self._resolve_variable(name[4:], position)
        return True

    def _resolve_count(self, name: str, count: str, position: _Position) -> bool:
        number = (
            int(count) if count.isdigit() else self._session.number(count, self._inputs(position))
        )
        if number is None or number < 0:
            return False
        position.count = number
        if name.startswith("var_"):
            name = name[4:]
            self._shift += number * FORMAT_SIZES.get(name, 1) - self._increment
            position.is_variable = True
        position.format = name
        return True

    def _resolve_variable(self, name: str, position: _Position) -> bool:
        """Handle formats whose data says how long it is."""
        order = self._session.byte_order
        count: int | None = None
        start = self._start + position.entry
        if name == "ustring":
            count = 0
            for offset in range(start, start + position.more - 1, 2):
                if self._data[offset : offset + 2] == b"\0\0":
                    count = offset + 2 - start
                    break
            count = count or position.more
            self._shift -= 2
        elif name == "pstring":
            count = self._integer(position, 1)
            position.skip(1)
        elif name in {"pstr32", "ustr32"}:
            if position.more < 4:
                position.stops = True
                return False
            count = self._integer(position, 4) * (2 if name == "ustr32" else 1)
            position.skip(4)
            self._next_index += 4 / self._increment
        elif name == "int16u":
            if position.more < 2:
                position.stops = True
                return False
            count = self._integer(position, 2) + 2
            self._shift -= 2
            name = "undef"
        elif name == "ue7":
            number = read_ue7(self._data[: self._start + self._size], start)
            if number is None:
                position.stops = True
                return False
            self._shift += number[1] - 1
            position.format, position.is_variable = name, True
            position.count, position.text = number[1], str(number[0])
            position.stored_size = number[1]
            return True
        else:
            end = self._data.find(b"\0", start)
            if end >= 0:
                count = end + 1 - start
                self._shift -= 1
        if count is None or count > position.more:
            count = position.more
        self._shift += count
        start = self._start + position.entry
        text = self._data[start : start + count].decode("latin-1")
        if name in {"ustring", "ustr32"}:
            text = decode_text(text, "UTF16", order)
        position.format, position.count, position.is_variable = name, count, True
        position.stored_size = count
        position.text = text if name == "undef" else text.partition("\0")[0]
        return True

    def _integer(self, position: _Position, length: int) -> int:
        start = self._start + position.entry
        return get_integer(self._data, start, length, self._session.byte_order)

    def _run_hook(self, hook: str, position: _Position) -> None:
        """A hook may move the entries after this one, or change this one's format."""
        if (constant := _CONSTANT_HOOK_RE.fullmatch(hook)) is not None:
            # a layout for one block has these, and to compile them takes too long
            self._shift = int(constant[2]) + (self._shift if constant[1] else 0)
            return
        inputs = {**self._inputs(position), "$varSize": self._shift, "$format": position.format}
        if "$dataPt" in hook:
            inputs["$dataPt"] = ScalarReferenceValue(self._data.decode("latin-1"))
        shift = self._session.evaluate(with_result(hook, "$varSize"), inputs)
        self._shift = to_integer(shift)
        if "$format" in hook:
            changed = self._session.evaluate(with_result(hook, "$format"), inputs)
            position.format = changed if isinstance(changed, str) else position.format

    def _inputs(self, position: _Position) -> EvaluateInputs:
        return {
            "%val": self._values,
            "$size": self._size,
            "$varSize": self._shift,
            "$entry": position.entry,
            "$pos": self._start + position.entry,
            "$dirStart": self._start,
            "$count": position.count,
        }

    def _value(self, info: TagInfo, position: _Position) -> tuple[RawValue | None, str | None]:
        if position.text is not None and info.sub_directory is None:
            return position.text, None
        value, rational = read_value(
            self._data,
            self._start + position.entry,
            position.format,
            position.count,
            position.more,
            self._session.byte_order,
        )
        if value is not None and (mask := info.number("Mask")):
            value = (to_integer(value) & mask) >> info.number("BitShift")
        return value, rational

    def _read_sub_directory(self, info: TagInfo, position: _Position, value: RawValue) -> None:
        details = info.sub_directory or {}
        table = tag_table(details["TagTable"])
        length = position.more
        if info.text("Format") and position.format in FORMAT_SIZES:
            length = min(position.count * FORMAT_SIZES[position.format], length)
        elif table.text("PROCESS_PROC") == _BINARY_DATA:
            self._next_index = self._size / self._increment
        directory = self._directory
        base, start = directory.base, self._start + position.entry
        if expression := details.get("Base"):
            origin = start + directory.data_position
            base += self._session.number(expression, {"$start": origin, "$base": base}) or 0
        offset = details.get("Start") or "0"
        may_repeat = "$" not in offset
        if may_repeat:
            start += int(offset, 0)
        else:
            if not perl_truthy(value):
                return
            inputs = {"$val": value, "$dirStart": self._start}
            found = self._session.number(offset, inputs)
            if found is None or not self._start <= found <= len(self._data):
                return
            start, available = found, len(self._data) - found
            length = int(details.get("DirLen") or 0)
            # a header gives lengths to the first of several alternatives only
            if info is self._table.tags(info.tag_id)[0]:
                length = directory.sub_lengths.get(info.tag_id, length)
            if not length or length > available:
                length = available
        hidden = self._session.hide_unknown
        self._session.hide_unknown = False
        process_directory(
            self._session,
            Directory(
                data=self._data,
                start=start,
                length=length,
                data_position=directory.data_position,
                base=base,
                file=directory.file,
                may_repeat=may_repeat,
            ),
            table,
            details.get("ProcessProc", ""),
        )
        self._session.hide_unknown = hidden


class _Position:
    """Where a value is and what it looks like."""

    __slots__ = (
        "count",
        "entry",
        "format",
        "is_variable",
        "more",
        "stops",
        "stored_size",
        "text",
    )

    def __init__(self, entry: int, more: int, format_name: str, count: int) -> None:
        self.entry = entry
        self.more = more
        self.format = format_name
        self.count = count
        self.is_variable = False
        self.stops = False
        self.stored_size: int | None = None
        self.text: str | None = None

    def skip(self, length: int) -> None:
        self.entry += length
        self.more -= length


def _position_of(tag_id: str) -> float:
    return 0.0 if tag_id == _MISTAKEN_ID else float(tag_id)


def _is_number(tag_id: str) -> bool:
    if tag_id == _MISTAKEN_ID:
        return True
    try:
        float(tag_id)
    except ValueError:
        return False
    return True


def read_ue7(data: bytes, offset: int) -> tuple[int, int] | None:
    """Return a number in groups of 7 bits, and its size. Source: BPG.pm, sub Get_ue7."""
    value = 0
    for size, byte in enumerate(data[offset : offset + 5], 1):
        value = value << 7 | byte & 0x7F
        if not byte & 0x80:
            return None if size == 5 and byte & 0x70 else (value, size)
        if size == 1 and byte == 0x80:
            return None
    return None
