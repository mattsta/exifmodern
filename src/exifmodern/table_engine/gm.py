"""Read the performance data that cars of General Motors record in their videos.

Source: ../exiftool/lib/Image/ExifTool/GM.pm. A dictionary says what each channel measures, and
timed samples have the changes of all channels.
"""

from __future__ import annotations

lazy import math
lazy import struct
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.directories import Directory, handle_tag, new_tag
lazy from exifmodern.table_engine.quicktime import printable_tag
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable, make_description, tag_name, tag_table
lazy from exifmodern.table_engine.values import StructureItem
lazy from exifmodern.table_engine.verbose import VerboseOutput

_VALUES_TABLE = "Image::ExifTool::GM::marl"
_SECOND = 1e7
_VALUE_SIZES = {
    **{"strs": 64, "lang": 64, "strl": 256, "time": 32, "date": 32},
    **{"tmzn": 32, "tstm": 8, "focc": 4, "kvp\0": 320},
}
_UNITS = {"\xc2\xb0": "deg", "\xc2\xb0C": "C", "\xc2\xb0/sec": "deg/sec", "ltr": "L"}
# from the units of the values to those that the dictionary names
_SCALES = {
    **{"G": 1 / 9.80665, "kph": 3.6, "deg": 180 / math.pi, "deg/sec": 180 / math.pi, "%": 100},
    **{"kPa": 1 / 1000, "rpm": 10, "km": 1 / 1000, "L": 1000, "mm": 1000},
}
_OFFSETS = {"C": -273.15}
_PRINTED = {
    **{"rpm": "%.2f rpm", "%": "%.2f %%", "kPa": "%.2f kPa", "G": "%.3f G", "km": "%.3f km"},
    **{"kph": "%.2f km/h", "deg": "%.2f deg", "deg/sec": "%.2f deg/sec"},
}
_CHANNEL = struct.Struct(">3I64sIQ2I4d64s64s")
_CHANNEL_SIZE = 448
# the other bits of a number do not tell the channel
_CHANNEL_NUMBER = 0x0FFFFFFF
_FIELDS = (
    *("Type", "Num", "Units", "Flags", "Interval", "Min", "Max", "DispMin", "DispMax"),
    *("Multiplier", "Offset", "Name", "Description"),
)
_MINIMUM, _MAXIMUM = 5, 6
# other values for a program that draws these tables
_GEARS = {13: -1, 14: -100}
_FULL, _DIFFERENCE = 0xC0, 0x40


@dataclass(slots=True)
class _Channel:
    name: str
    multiplier: float
    offset: float
    # what the first difference counts from
    initial: int

    def scaled(self, value: float) -> float:
        return value * self.multiplier + self.offset


@dataclass(slots=True)
class Recording:
    """What is known of the channels from one sample to the next."""

    channels: dict[int, _Channel] = field(default_factory=dict)
    values: dict[int, int] = field(default_factory=dict)
    # that of the last sample, and the largest one so far, in 10 millionths of a second
    time: int = -1
    last_time: int = 0
    channel: int | None = None
    # with the option PrintCSV: the channels with a value in this row
    row: list[int] | None = None

    def add_row(self, session: Session, time: int) -> None:
        """Print the values of a moment. Source: sub PrintCSV."""
        if not self.row:
            return
        items = [""] * (max(self.channels) + 1)
        items[0] = perl_string(time / _SECOND)
        for number in self.row:
            channel = self.channels[number]
            value = channel.scaled(self.values[number])
            if channel.name == "Gear":
                value = _GEARS.get(int(value), value) if value.is_integer() else value
            items[number] = perl_string(value)
        session.printed_lines.append(",".join(items))
        self.row = []


def process_values(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub Process_mrlv."""
    data = directory.data[directory.start : directory.start + directory.length]
    if session.verbose is not None:
        session.verbose.directory("mrlv", size=len(data))
    place, position = directory.data_position + directory.start, 0
    while position + 8 <= len(data):
        tag, kind = (data[at : at + 4].decode("latin-1") for at in (position, position + 4))
        size = _VALUE_SIZES.get(kind)
        if size is None:
            session.warn(f"Unknown format ({printable_tag(kind)}) for tag {printable_tag(tag)}")
            break
        if position + 8 + size > len(data):
            session.warn("Truncated mrlv data")
            break
        start = position + 8
        handle_tag(session, table, tag, data=data, start=start, size=size, data_position=place)
        position += 8 + size
    return True


def process_dictionary(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub Process_mrld."""
    data = directory.data[directory.start : directory.start + directory.length]
    if session.verbose is not None:
        session.verbose.directory("mrld", size=len(data))
    prints_table = session.has_option("PrintCSV")
    recording = session.gm = Recording(row=[] if prints_table else None)
    headings: dict[int, str] = {}
    for start in range(0, len(data) - _CHANNEL_SIZE + 1, _CHANNEL_SIZE):
        number, *numbers = _CHANNEL.unpack_from(data, start)
        number &= _CHANNEL_NUMBER
        values = [_field_value(value) for value in numbers]
        for at in (_MINIMUM, _MAXIMUM):
            # this is not the bit of the sign, but it is the one that ExifTool looks at
            values[at] = numbers[at] - (1 << 32 if numbers[at] & 0x8000000 else 0)
        _add_channel_tags(session, table, f"Channel{number:02d}", values)
        channel = _new_channel(session, values)
        recording.channels[number] = channel
        units, name = _text(values[2]), _text(values[11])
        headings[number] = f"{name} ({units})" if units else name
    if 0 in recording.channels:
        session.warn("Internal error: PDR channel 0 is used")
        session.gm = None
    elif prints_table:
        headings[0] = "Time (s)"
        row = [headings.get(number, "") for number in range(max(headings) + 1)]
        session.printed_lines.append(",".join(row))
    session.at_end.append(_finish_table)
    return True


def _finish_table(session: Session) -> None:
    if session.gm is not None:
        session.gm.add_row(session, session.gm.last_time)


def _field_value(value: bytes | float) -> str | float:
    return value.partition(b"\0")[0].decode("latin-1") if isinstance(value, bytes) else value


def _text(value: str | float) -> str:
    return value if isinstance(value, str) else ""


def _number(value: str | float) -> float:
    return 0 if isinstance(value, str) else value


def _add_channel_tags(
    session: Session, table: TagTable, tag: str, values: list[str | float]
) -> None:
    for name in _FIELDS:
        if not table.tags(f"{tag}{name}"):
            info = new_tag(table, f"{tag}{name}", f"{tag}{name}")
            if name == "Interval":
                info.value_conv, info.print_conv = "$val / 1e7", '"$val s"'
    if session.has_option("Struct"):
        info = table.tags(tag)[0] if table.tags(tag) else new_tag(table, tag, tag)
        content: dict[str, StructureItem] = dict(zip(_FIELDS, values, strict=True))
        session.found_structure(info, content)
        if not session.keeps_flat_tags:
            return
    for name, value in zip(_FIELDS, values, strict=True):
        handle_tag(session, table, f"{tag}{name}", value)


def _new_channel(session: Session, values: list[str | float]) -> _Channel:
    """Return what the samples need, and add the tag for the values of the channel."""
    name = tag_name(_text(values[11]))
    shown = _text(values[2])
    units = _UNITS.get(shown, shown)
    table = tag_table(_VALUES_TABLE)
    info = table.tags(name)[0] if table.tags(name) else None
    # those with another name in the table have a description there
    is_described = info is not None and info.name != name
    if info is None:
        if session.verbose is not None:
            session.verbose.note(f"[adding {name}]")
        # ExifTool gives this tag no name of its own
        info = new_tag(table, name, f"{table.text('TAG_PREFIX')}_{name}")
        info.properties["Description"] = f"{make_description(table.text('TAG_PREFIX'))} {name}"
    if not is_described:
        info.properties.setdefault("Description", _text(values[12]))
    if info.print_conv is None:
        pattern = _PRINTED.get(units)
        quoted = units.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")
        info.print_conv = f'sprintf("{pattern}", $val)' if pattern else f'"$val {quoted}"'
    minimum, maximum, multiplier, offset = (_number(values[at]) for at in (5, 6, 9, 10))
    scale = _SCALES.get(units, 1)
    return _Channel(
        name,
        multiplier * scale,
        offset * scale + _OFFSETS.get(units, 0),
        int((minimum + maximum) / 2),
    )


def process_samples(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub Process_marl."""
    data = directory.data[directory.start : directory.start + directory.length]
    recording, verbose = session.gm, session.verbose
    if verbose is not None:
        verbose.directory("marl", size=len(data))
    if recording is None:
        session.warn("Missing marl dictionary")
        return False
    position = 0
    while position + 8 <= len(data):
        first, second = struct.unpack_from(">2I", data, position)
        start = position
        position += 8
        change = step = None
        kind = first >> 24 & _FULL
        if kind == _FULL:
            if first >> 24 == 0xFF:
                break
            recording.channel = first & _CHANNEL_NUMBER
            if recording.channel not in recording.channels:
                continue
            recording.values[recording.channel] = second - (second >> 31 << 32)
            if position + 8 > len(data):
                break
            recording.time = int.from_bytes(data[position : position + 8])
            position += 8
        elif kind != _DIFFERENCE or recording.channel is None:
            continue
        else:
            recording.time += second
            step = (first >> 24 & 0x3F) - (0x40 if first >> 24 & 0x20 else 0)
            recording.channel += step
            channel = recording.channels.get(recording.channel)
            if channel is None:
                continue
            change = (first & 0xFFFFFF) - (0x1000000 if first & 0x800000 else 0)
            known = recording.values.get(recording.channel, channel.initial)
            recording.values[recording.channel] = known + change
        _store_value(session, recording, recording.channel, table)
        if verbose is not None and recording.row is None:
            shown = _Sample(directory.address + start, first, second, step, change)
            shown.show(verbose, recording, recording.channel)
    recording.last_time = recording.time
    session.fields.pop("DOC_NUM", None)
    return True


@dataclass(frozen=True, slots=True)
class _Sample:
    """The two numbers of a sample, for verbose output, and what they add to those before."""

    position: int
    first: int
    second: int
    channel_step: int | None
    change: int | None

    def show(self, verbose: VerboseOutput, recording: Recording, number: int) -> None:
        channel, value = recording.channels[number], recording.values[number]
        numbers = (channel.multiplier, channel.offset, channel.scaled(value))
        multiplier, offset, scaled = map(perl_string, numbers)
        step = "" if self.channel_step is None else f"{self.channel_step:+d}"
        change = "" if self.change is None else f"{self.change:+d}"
        place = f"{self.position:04x}".rjust(8)
        verbose.say(
            f"| {place}: {self.first:08x} {self.second:08x} chan{step}={number:02d} "
            f"{channel.name}{change} = {value} * {multiplier} + {offset} = {scaled}",
            above=1,
        )
        if self.channel_step is None:
            high, low = divmod(recording.time, 1 << 32)
            place = f"{self.position + 8:04x}".rjust(8)
            verbose.say(
                f"| {place}: {high:08x} {low:08x}         "
                f"TimeStamp = {recording.time / _SECOND:.6f} sec",
                above=1,
            )


def _store_value(session: Session, recording: Recording, number: int, table: TagTable) -> None:
    if recording.time > recording.last_time:
        if recording.row is not None:
            recording.add_row(session, recording.last_time)
        else:
            session.fields["DOC_NUM"] = session.next_document()
            wants_date = session.is_requested("GPSDateTime")
            if not wants_date or session.is_requested("TimeStamp"):
                handle_tag(session, table, "TimeStamp", recording.time)
            if wants_date:
                handle_tag(session, table, "GPSDateTime", recording.time)
        recording.last_time = recording.time
    if recording.row is not None:
        recording.row.append(number)
        return
    channel = recording.channels[number]
    handle_tag(session, table, channel.name, channel.scaled(recording.values[number]))
