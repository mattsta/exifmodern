"""Read track logs that are tables with commas, whose first line has names of columns.

Source: ../exiftool/lib/Image/ExifTool/Geotag.pm, subs LoadTrackLog and SplitCSV.
"""

from __future__ import annotations

lazy import re
lazy import time
lazy from dataclasses import field

lazy from exifmodern.exiftool_compat.core import time_zone_string
lazy from exifmodern.exiftool_compat.gps import gps_to_degrees
lazy from exifmodern.geotag.track import (
    SPEED_FACTORS,
    Fix,
    GeotagError,
    GeotagOptions,
    LogState,
    as_number,
    local_seconds,
    shown_time,
    unix_time,
    utc_seconds,
)
lazy from exifmodern.light_dataclasses import dataclass

_WITH_TIME_RE = re.compile(r"\bTime\(seconds\)", re.IGNORECASE | re.ASCII)
_WITH_DATE_RE = re.compile(r"\b(?:GPS)?Date", re.IGNORECASE | re.ASCII)
_WITH_CLOCK_RE = re.compile(r"\b(?:GPS)?(?:Date)?Time", re.IGNORECASE | re.ASCII)
# DJI only has the time of a flight's start in the name of the log
_START_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})[^/]+(\d{2})-(\d{2})-(\d{2})[^/]*$", re.ASCII)
_UNIT_RE = re.compile(r"\((mph|km/h|m/s)\)")
_COLUMNS = tuple(
    (re.compile(pattern, re.IGNORECASE), name)
    for pattern, name in (
        (r"Time ?\(seconds\)$", "runtime"),
        (r"Date ?Time", "datetime"),
        (r"Date", "date"),
        (r"Time(?! ?\(text\))", "time"),
        (r"(?:Pos)?Lat", "lat"),
        (r"(?:Pos)?Lon", "lon"),
        (r"(?:Pos)?(?:Alt|Height)", "alt"),
        (r"Speed", "speed"),
        (r"(?:Angle)?(?:Heading|Track|Bearing)", "track"),
        (r"(?:Angle)?Pitch|Camera ?Elevation ?Angle", "pitch"),
        (r"(?:Angle)?Roll", "roll"),
        (r"Img ?Dir", "dir"),
    )
)
# a point between two that lack one of these does not get it from others further away
SEPARATE_NAMES = frozenset({"dir", "pitch", "roll", "track", "speed", "hdop", "pdop", "vdop"})
_CLOCK_RE = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2}(?:\.\d+)?)(?:([-+])(\d{1,2}):?(\d{2}))?", re.ASCII
)
_SHORT_RE = re.compile(r"(\d{2})(\d{2})(\d{2})$", re.ASCII)
_ANY_DATE_RE = re.compile(r"(\d{4}).*?(\d{2}).*?(\d{2})", re.ASCII)
_EUROPEAN_RE = re.compile(r"(\d{2})/(\d{2})/(\d{4})$", re.ASCII)
_DAY_FIRST_RE = re.compile(r"^(\d{2})\D(\d{2})\D(\d{4}) ", re.ASCII)


def is_table(line: str, delimiter: str) -> bool:
    has_times = _WITH_DATE_RE.search(line) and _WITH_CLOCK_RE.search(line)
    return bool(has_times or _WITH_TIME_RE.search(line)) and delimiter in line


def split_line(line: str, delimiter: str) -> list[str]:
    """Source: sub SplitCSV."""
    # Perl leaves out empty items at the end
    items = re.sub(f"(?:{re.escape(delimiter)})+$", "", line).split(delimiter) if line else []
    values = []
    while items:
        value = items.pop(0).lstrip(" ")
        if value.startswith('"'):
            value = value[1:]
            # it ends in an odd number of quotes
            while items and not _is_closed(value):
                value += delimiter + items.pop(0)
            value = re.sub(r'"\s*$', "", value).replace('""', '"')
        values.append(value)
    return values


def _is_closed(value: str) -> bool:
    match = re.search(r'("+)\s*$', value)
    return match is not None and len(match[1]) % 2 == 1


@dataclass(eq=False, slots=True)
class TableReader:
    state: LogState
    delimiter: str
    columns: list[str]
    speed_factor: float = 0
    start: float = 0
    # a line without a position or a time leaves its values to the next one
    _fix: Fix = field(default_factory=dict)

    @classmethod
    def from_headings(
        cls, state: LogState, line: str, options: GeotagOptions, file_name: str
    ) -> TableReader:
        headings = split_line(line.rstrip("\r\n"), options.csv_delimiter)
        reader = cls(state, options.csv_delimiter, [])
        is_columbus = headings[:1] == ["INDEX"]
        for given in headings:
            heading = re.sub(r"^GPS ?", "", given)
            name = next((name for pattern, name in _COLUMNS if pattern.match(heading)), "")
            if name == "runtime":
                reader.start = _start_of_flight(file_name)
                zone = time_zone_string(time.localtime(reader.start).tm_gmtoff / 60)
                start = f"{shown_time(reader.start)} (local timezone is {zone})"
                state.track.tell(2, f"  DJI start time:  {start}")
            elif name in {"lat", "lon"} and heading.lower().endswith("ref"):
                name += "ref"
            unit = ""
            if name == "speed":
                match = _UNIT_RE.search(heading)
                unit = match[1] if match else "km/h" if is_columbus else "knots"
                reader.speed_factor = SPEED_FACTORS.get(unit, reader.speed_factor)
            name = name or state.user_tags.get(heading.lower(), "")
            use = f"is {name}{unit and f' in {unit}'}" if name else "ignored"
            state.track.tell(2, f"CSV column '{given}' {use}")
            reader.columns.append(name)
        return reader

    def read_line(self, line: str) -> None:
        fix, kinds = self._fix, self.state.track.kinds
        date: float | None = None
        seconds: float | None = None
        negative = []
        values = split_line(line.rstrip("\r\n"), self.delimiter)
        for name, value in zip(self.columns, values, strict=False):
            if not value:
                continue
            if name == "datetime":
                if (found := _date_time(value)) is not None:
                    date, seconds = found, 0
            elif name == "date":
                date = date if (found := _date(value)) is None else found
            elif name == "time":
                seconds = seconds if (found := _seconds(value)) is None else found
            elif name == "runtime":
                date, seconds = self.start, as_number(value)
            elif name in {"lat", "lon"}:
                fix[name] = gps_to_degrees([value, 1])
            elif name in {"latref", "lonref"}:
                if value[0].upper() == ("S" if name == "latref" else "W"):
                    negative.append(name.removesuffix("ref"))
            elif name:
                is_scaled = name == "speed" and self.speed_factor
                fix[name] = as_number(value) / self.speed_factor if is_scaled else value
                if name in SEPARATE_NAMES:
                    kinds.add(name)
        for name in negative:
            if fix.get(name) is not None:
                fix[name] = -abs(as_number(fix[name]))
        if not date or seconds is None or fix.get("lat") is None or fix.get("lon") is None:
            return
        for name, kind in (("alt", "alt"), ("track", "track"), ("pitch", "orient")):
            if fix.get(name) is not None:
                kinds.add(kind)
        self.state.add_dated(date + seconds, fix)
        self._fix = {}


def _start_of_flight(file_name: str) -> float:
    match = _START_RE.search(file_name)
    if match is None:
        raise GeotagError("Error getting start time from file name for DJI CSV track file")
    year, month, day, hour, minute, second = map(int, match.groups())
    return local_seconds(year, month, day, hour, minute, second)


def _date_time(text: str) -> float | None:
    text = _DAY_FIRST_RE.sub(r"\3:\2:\1 ", text)
    return unix_time(text) if _is_date_time(text) else None


def _is_date_time(text: str) -> bool:
    """Whether ExifTool can write this date. Source: Writer.pl, sub InverseDateTime."""
    text = re.sub(r"([-+])(\d{1,2}):?(\d{2})\s*(DST)?$|Z$", "", text, flags=re.IGNORECASE)
    year = re.search(r"\d{4}", text, re.ASCII)
    if year is None:
        return False
    numbers = [int(part) for part in re.findall(r"\d{1,2}", text[year.end() :], re.ASCII)]
    if len(numbers) < 3:
        return False
    month, day, hour, minute = [*numbers, 0][:4]
    return 1 <= month <= 12 and 1 <= day <= 31 and hour <= 24 and minute <= 59


def _date(text: str) -> float | None:
    if match := _EUROPEAN_RE.match(text):
        return utc_seconds(int(match[3]), int(match[2]), int(match[1]))
    if match := _ANY_DATE_RE.search(text):
        return utc_seconds(int(match[1]), int(match[2]), int(match[3]))
    if match := _SHORT_RE.match(text):
        return utc_seconds(int(match[1]) + 2000, int(match[2]), int(match[3]))
    return None


def _seconds(text: str) -> float | None:
    if match := _CLOCK_RE.match(text):
        seconds = (int(match[1]) * 60 + int(match[2])) * 60 + float(match[3])
        if match[4]:
            offset = (int(match[5]) * 60 + int(match[6])) * 60
            seconds += offset if match[4] == "-" else -offset
        return seconds
    if match := _SHORT_RE.match(text):
        return (int(match[1]) * 60 + int(match[2])) * 60 + int(match[3])
    return None
