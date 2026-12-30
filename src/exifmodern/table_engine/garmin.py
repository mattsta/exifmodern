"""Read Garmin FIT files: activities, courses and settings of sports devices.

Source: ../exiftool/lib/Image/ExifTool/Garmin.pm, sub ProcessFIT.
"""

from __future__ import annotations

lazy import re
lazy from dataclasses import field

lazy from exifmodern.json_types import JsonObject
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import (
    to_integer,
    to_number,
)
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.directories import handle_tag
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable, new_tag_info, tag_name, tag_table
lazy from exifmodern.table_engine.values import (
    FORMAT_SIZES,
    ByteOrder,
    FileData,
    RawValue,
    Stream,
    read_value,
)

_PREFIX = "Image::ExifTool::Garmin::"
# number of a type: format, ExifTool's name (as it is spelled), and the value for no value
_TYPES = {
    0x00: ("int8u", "enum", "255"),
    0x01: ("int8s", "sint8", "127"),
    0x02: ("int8u", "uint8", "255"),
    0x83: ("int16s", "sing16", "32767"),
    0x84: ("int16u", "uint16", "65535"),
    0x85: ("int32s", "sint32", "2147483647"),
    0x86: ("int32u", "unit32", "4294967295"),
    0x07: ("string", "string", ""),
    0x88: ("float", "float32", "NaN"),
    0x89: ("double", "float64", "NaN"),
    0x0A: ("int8u", "uint8z", "0"),
    0x8B: ("int16u", "uint16z", "0"),
    0x8C: ("int32u", "uint32z", "0"),
    0x0D: ("undef", "byte", "255"),
    0x8E: ("int64s", "sint64", "9223372036854775807"),
    0x8F: ("int64u", "uint64", "18446744073709551615"),
    0x90: ("int64u", "uint64z", "0"),
}
_TIME_FIELD = 253
_FIELD_DESCRIPTION, _DEVELOPER_ID = 206, 207
_COMPRESSED, _DEFINITION, _HAS_DEVELOPER_FIELDS = 0x80, 0x40, 0x20


@dataclass(frozen=True, slots=True)
class _Field:
    number: int
    size: int
    # its type, or for a developer's field the number of the developer
    kind: int
    is_developer: bool = False


@dataclass(slots=True)
class _Message:
    """The definition of the messages that follow."""

    number: int
    name: str
    byte_order: ByteOrder
    table: TagTable
    size: int = 0
    # None if the messages are not wanted
    fields: list[_Field] | None = None
    # the field with the time, and its place; or the time itself, from a compressed header
    time_field: tuple[_Field, int] | None = None
    time: int | None = None


@dataclass(frozen=True, slots=True)
class _Place:
    """Where a field is in the data of a message, and these in the file."""

    data: bytes
    start: int
    size: int
    position: int


@dataclass(slots=True)
class _Developer:
    identifier: dict[int, RawValue] = field(default_factory=dict)
    fields: dict[int, dict[int, RawValue]] = field(default_factory=dict)


class _FitError(ValueError):
    """The file is damaged. The message is ExifTool's, and may be empty."""


def read_fit(session: Session, file: FileData) -> bool:
    head = file[0:12]
    if len(head) < 12 or head[8:12] != b".FIT":
        return False
    handle_tag(session, tag_table(f"{_PREFIX}FIT"), "vers", head[1])
    if not session.option("ExtractEmbedded"):
        session.warn("Use ExtractEmbedded option to extract all timed metadata", 3)
    end = head[0] + int.from_bytes(head[4:8], "little")
    reader = _FitReader(session, Stream(file, max(12, head[0])), end)
    try:
        reader.read()
    except _FitError as error:
        if message := str(error):
            session.warn(message)
    session.fields.pop("DOC_NUM", None)
    session.set_group1("")
    return True


class _FitReader:
    def __init__(self, session: Session, stream: Stream, end: int) -> None:
        self._session = session
        self._stream = stream
        self._end = end
        self._main = tag_table(f"{_PREFIX}FIT")
        self._common = tag_table(f"{_PREFIX}Common")
        groups = tag_table(f"{_PREFIX}Dev").properties["GROUPS"]
        self._developer_table = TagTable(f"{_PREFIX}Dev", {"GROUPS": groups, "TAGS": {}})
        self._developer_names: set[str] = set()
        self._unknown_tables: dict[int, TagTable] = {}
        self._messages: dict[int, _Message] = {}
        self._developers: dict[int, _Developer] = {}
        self._done: set[int] = set()
        self._time = 0
        # how many fields of the current message were stored
        self._index = 0
        self._reads_all = bool(session.option("ExtractEmbedded"))

    def _take(self, size: int, problem: str) -> bytes:
        data = self._stream.read(size)
        if len(data) < size:
            raise _FitError(problem)
        return data

    def read(self) -> None:
        while self._stream.position < self._end and (head := self._stream.read(1)):
            flags, start = head[0], self._stream.position - 1
            if flags & _COMPRESSED:
                number = flags >> 5 & 0x03
                if (offset := flags & 0x1F) and number not in self._messages:
                    # as in ExifTool, this makes a definition of nothing
                    table = self._unknown_table(-1, "")
                    self._messages[number] = _Message(-1, "", self._session.byte_order, table)
                if offset:
                    time = (self._time & 0xFFFFFFE0) + offset
                    time += 0x20 if offset < self._time & 0x1F else 0
                    self._messages[number].time = time
            else:
                number = flags & 0x0F
                if flags & _DEFINITION:
                    self._read_definition(number, bool(flags & _HAS_DEVELOPER_FIELDS))
                    self._show_definition(start)
                    continue
            message = self._messages.get(number)
            if message is None:
                raise _FitError(f"Missing definition for local message {number}")
            remark = f"(local {number}) {'compressed header, ' if flags & _COMPRESSED else ''}"
            with self._session.indented():
                self._read_message(message, head, remark)

    def _show_definition(self, start: int) -> None:
        verbose = self._session.verbose
        if verbose is None or verbose.level < 3:
            return
        end = self._stream.position
        self._stream.position = start
        data = self._stream.read(end - start)
        developer_fields = max(0, len(data) - 7 - 3 * data[5]) // 3
        verbose.say(f"    ({data[5]} data + {developer_fields} developer fields)")
        verbose.dump(data, position=start)

    def _read_definition(self, local_number: int, has_developer_fields: bool) -> None:
        head = self._stream.read(5)
        if len(head) < 5:
            # the checksum at the end can look like another definition
            at_end = self._stream.position == self._end + 2
            raise _FitError("" if at_end else "Unexpected end of file")
        order: ByteOrder = "MM" if head[1] else "II"
        number = int.from_bytes(head[2:4], "big" if head[1] else "little")
        entries = self._main.tags(str(number))
        name, is_wanted = f"Unknown{number}", self._session.shows_unknown
        if entries:
            name, is_wanted = entries[0].name, is_wanted or not entries[0].unknown
        details = entries[0].sub_directory if entries else None
        table = tag_table(details["TagTable"]) if details else self._unknown_table(number, name)
        if self._session.verbose is not None:
            place = f"{name} definition message (local {local_number})"
            self._session.verbose.say(f"  + [{place}]", above=1)
        message = _Message(number, name, order, table, fields=[] if is_wanted else None)
        self._messages[local_number] = message
        data = self._take(head[4] * 3, "Truncated definition message")
        for index in range(0, len(data), 3):
            item = _Field(*data[index : index + 3])
            if item.kind not in _TYPES:
                self._session.warn(f"Unknown field type {item.kind}")
            else:
                if item.number == _TIME_FIELD or (
                    message.time_field is None and self._is_time(table, item.number)
                ):
                    message.time_field = item, message.size
                if message.fields is not None:
                    message.fields.append(item)
            message.size += item.size
        if has_developer_fields:
            count = self._take(1, "Missing developer definition")[0]
            data = self._take(count * 3, "Truncated developer definition")
            for index in range(0, len(data), 3):
                number_of_field, size, developer = data[index : index + 3]
                item = _Field(number_of_field, size, developer, is_developer=True)
                if message.fields is not None:
                    message.fields.append(item)
                message.size += item.size

    def _is_time(self, table: TagTable, number: int) -> bool:
        entries = table.tags(str(number))
        return bool(entries) and entries[0].has("IsTimeStamp")

    def _unknown_table(self, number: int, name: str) -> TagTable:
        if number not in self._unknown_tables:
            groups: JsonObject = {"0": "Garmin", "1": name, "2": "Unknown"}
            properties: JsonObject = {"GROUPS": groups, "TAGS": {}}
            self._unknown_tables[number] = TagTable(f"{_PREFIX}{name}", properties)
        return self._unknown_tables[number]

    def _read_message(self, message: _Message, head: bytes, remark: str) -> None:
        if not self._reads_all:
            if message.number in self._done:
                self._stream.position += message.size
                return
            self._done.add(message.number)
        start = self._stream.position
        data = self._take(message.size, "Truncated data message")
        if self._session.verbose is not None:
            # a message without a definition has no size
            size = message.size if message.name else ""
            self._session.verbose.directory(message.name, size=f"{remark}{size}")
            self._session.verbose.dump(head + data, position=start - 1)
        self._session.byte_order = message.byte_order
        self._start_document(message, data)
        if message.fields is None:
            return
        values: dict[int, RawValue] = {}
        position = self._index = 0
        for item in message.fields:
            place = _Place(data, position, item.size, start)
            position += item.size
            if item.is_developer:
                self._read_developer_field(item, place, message)
            elif (value := self._read_field(message, item, place)) is not None:
                values[item.number] = value
        if message.number == _DEVELOPER_ID and 3 in values:
            self._developer(values[3]).identifier = values
        elif message.number == _FIELD_DESCRIPTION and 0 in values and 1 in values:
            self._developer(values[0]).fields[to_integer(values[1])] = values

    def _developer(self, index: RawValue) -> _Developer:
        return self._developers.setdefault(to_integer(index), _Developer())

    def _start_document(self, message: _Message, data: bytes) -> None:
        """Give messages with a new time a document of their own."""
        place = message.time_field
        value: RawValue | None = message.time
        is_stored = value is None
        if value is None and place is not None and place[0].number == _TIME_FIELD:
            piece = data[place[1] : place[1] + place[0].size]
            value, _rational = read_value(
                piece, 0, _TYPES[place[0].kind][0], 1, len(piece), message.byte_order
            )
        if value is None or to_integer(value) == self._time:
            return
        self._time = to_integer(value)
        self._session.fields["DOC_NUM"] = self._session.next_document()
        if message.fields is None or not is_stored:
            self._session.set_group1(message.table.group(1))
            handle_tag(self._session, self._common, str(_TIME_FIELD), value)
            self._session.set_group1("")

    def _read_field(self, message: _Message, item: _Field, place: _Place) -> RawValue | None:
        table, tag = message.table, str(item.number)
        if not table.tags(tag):
            if self._common.tags(tag):
                table = self._common
                self._session.set_group1(message.table.group(1))
            else:
                table.add(new_tag_info(table, tag, f"{message.name}_{tag}", unknown=1))
        value = self._store(table, tag, item.kind, place, f"{message.name} field {tag}")
        self._session.set_group1("")
        return value

    def _store(
        self,
        table: TagTable,
        tag: str,
        kind: int,
        place: _Place,
        label: str,
        developer: int | None = None,
    ) -> RawValue | None:
        if kind not in _TYPES:
            self._session.warn(f"Unknown field type {kind}")
            return None
        format_name, kind_name, missing = _TYPES[kind]
        count, rest = divmod(place.size, FORMAT_SIZES[format_name])
        if rest:
            self._session.warn(f"Bad count for {format_name} {label}")
            return None
        order = self._session.byte_order
        value, _rational = read_value(
            place.data, place.start, format_name, count, place.size, order
        )
        text = "" if value is None else perl_string(value)
        # Perl takes a text with several numbers for the first one, and NaN is not itself
        is_missing = to_number(text) != to_number(text) if missing == "NaN" else text == missing
        if value is None or is_missing:
            return None
        is_binary = format_name == "undef"
        shown = ScalarReferenceValue(perl_string(value)) if is_binary else value
        remark = "" if developer is None else f", devIdx={developer}"
        handle_tag(
            self._session,
            table,
            tag,
            shown,
            data=place.data,
            start=place.start,
            size=place.size,
            data_position=place.position,
            index=self._index,
            format_name=f'{format_name} "{kind_name}"{remark}',
        )
        self._index += 1
        return value

    def _read_developer_field(self, item: _Field, place: _Place, message: _Message) -> None:
        developer = self._developers.get(item.kind)
        details = developer.fields.get(item.number) if developer is not None else None
        if (
            developer is None
            or details is None
            or not {2, 3} <= details.keys()
            or 1 not in developer.identifier
        ):
            if self._session.shows_unknown:
                self._session.warn("Incomplete developer field definition")
            return
        owner = perl_string(developer.identifier[1]).encode("latin-1", "replace").hex()
        tag = f"{owner}_{perl_string(details[1])}"
        if not self._developer_table.tags(tag):
            name = re.sub(
                r"(?:$|_)([a-z])", lambda match: match[1].upper(), perl_string(details[3])
            )
            name = tag_name(name)
            if name in self._developer_names:
                # another application has a field with this name
                name = f"{name}-{item.kind}"
            self._developer_names.add(name)
            info = new_tag_info(self._developer_table, tag, name)
            units = re.sub(r"[^-\w/+*]", "", perl_string(details.get(8, "")), flags=re.ASCII)
            if units:
                info.print_conv = f'"$val {units}"'
            self._developer_table.add(info)
        kind = to_integer(details[2])
        label = f"{message.name} field {tag}"
        self._store(self._developer_table, tag, kind, place, label, item.kind)
