"""Read the track logs of Winplus Beacon, Bramor gEO and 70mai, and what Google exports as JSON.

Source: ../exiftool/lib/Image/ExifTool/Geotag.pm, sub LoadTrackLog.
"""

from __future__ import annotations

lazy import re
lazy from dataclasses import field

lazy from exifmodern.geotag.track import (
    SPEED_FACTORS,
    Fix,
    FixValue,
    LogState,
    as_number,
    utc_seconds,
    xml_time,
)
lazy from exifmodern.light_dataclasses import dataclass

_WINPLUS_RE = re.compile(
    r"TP,D,\s*([-+]?\d+\.\d*),\s*([-+]?\d+\.\d*),\s*(\d+)/(\d+)/(\d{4}),\s*(\d+):(\d+):(\d+)",
    re.ASCII,
)
_BRAMOR_RE = re.compile(r"\s*\d+\s+.*\sypr\s*$", re.ASCII)
_BRAMOR_COLUMNS = 12
# the first line has only the version of the format
_70MAI_START_RE = re.compile(r"\$V02\w*$", re.ASCII)
_70MAI_RE = re.compile(
    r"(\d{10}(?:\.\d*)?),A,(-?\d+\.\d+),(-?\d+\.\d+),(\d+),(\d+)", re.ASCII | re.IGNORECASE
)
_JSON_RE = re.compile(
    r'"(latitudeE7|longitudeE7|latE7|lngE7|timestamp|startTime|point|'
    r'durationMinutesOffsetFromStartTime|time)"\s*:\s*"?(.*?)"?,?\s*[\r\n]',
    re.ASCII,
)
_DEGREES_RE = re.compile(r"[-+]?\d+\.\d+", re.ASCII)
_E7 = 1e-7


def is_bramor(line: str) -> bool:
    return bool(_BRAMOR_RE.match(line)) and len(line.split()) == _BRAMOR_COLUMNS


def is_70mai(line: str) -> bool:
    return bool(_70MAI_START_RE.match(line))


@dataclass(eq=False, slots=True)
class WinplusReader:
    """Reads lines such as ``TP,D, 44.933666667, -93.186555556, 10/26/2011, 19:07:28, 0``."""

    state: LogState

    def read_line(self, line: str) -> None:
        match = _WINPLUS_RE.match(line)
        if match is not None:
            month, day, year, hour, minute, second = map(int, match.groups()[2:])
            moment = utc_seconds(year, month, day, hour, minute, second)
            self.state.add_dated(moment, {"lat": match[1], "lon": match[2]})


@dataclass(eq=False, slots=True)
class BramorReader:
    """Reads lines such as

    ``1 0015 18.723675 50.672752 149 169.31 22/04/2015 07:06:55 169.31 8.88 28.07 ypr``.
    """

    state: LogState

    def read_line(self, line: str) -> None:
        parts = line.split()
        if len(parts) != _BRAMOR_COLUMNS or parts[-1] != "ypr":
            return
        date, clock = parts[6].split("/"), parts[7].split(":")
        if len(date) != 3 or len(clock) != 3:
            return
        day, month, year = (int(as_number(part)) for part in date)
        hour, minute, second = map(as_number, clock)
        moment: float = utc_seconds(year, month, day, int(hour), int(minute))
        # what a damaged log may have after the point counts, too
        moment += hour % 1 * 3600 + minute % 1 * 60 + second
        names = ("lat", "lon", "alt", "track", "dir", "pitch", "roll")
        fix: Fix = dict(zip(names, (*parts[2:6], *parts[8:11]), strict=True))
        self.state.track.kinds.update(("alt", "track", "orient"))
        self.state.add_dated(moment, fix)


@dataclass(eq=False, slots=True)
class DashcamReader:
    """Reads the lines of a 70mai dashcam, such as ``1700000000,A,50.67,5.09,13874,1480,...``.

    After the time since 1970 and the position come the direction in 1/100 degrees, and the speed
    in cm/s.
    """

    state: LogState

    def read_line(self, line: str) -> None:
        match = _70MAI_RE.match(line)
        if match is None:
            return
        moment, latitude, longitude, direction, speed = match.groups()
        fix: Fix = {
            "lat": latitude,
            "lon": longitude,
            "track": int(direction) / 100,
            "speed": int(speed) * 0.036 / SPEED_FACTORS["km/h"],
        }
        self.state.add_dated(as_number(moment), fix)


@dataclass(eq=False, slots=True)
class GoogleReader:
    """Reads the locations in JSON of three kinds, by the names in its lines."""

    state: LogState
    _fix: Fix = field(default_factory=dict)
    _start: float | None = None

    def read_line(self, line: str) -> None:
        match = _JSON_RE.search(line)
        if match is None:
            return
        name, value = match.groups()
        match name:
            case "timestamp" | "time":
                self._finish_point(xml_time(value))
            case "startTime":
                self._start = xml_time(value)
            case "latitudeE7" | "latE7":
                self._fix["lat"] = as_number(value) * _E7
            case "longitudeE7" | "lngE7":
                self._fix["lon"] = as_number(value) * _E7
            case "point":
                degrees = _DEGREES_RE.findall(value)
                if len(degrees) == 2:
                    self._fix["lat"], self._fix["lon"] = degrees
            case _ if self._start is not None:
                self._finish_point(self._start + as_number(value) * 60)

    def _finish_point(self, moment: float | None) -> None:
        if moment and _is_true(self._fix.get("lat")) and _is_true(self._fix.get("lon")):
            self.state.add_dated(moment, self._fix)
            self._fix = {}


def _is_true(value: FixValue) -> bool:
    """Whether Perl takes a value for true. ExifTool leaves out positions with a 0."""
    return value not in {None, "", "0", 0}
