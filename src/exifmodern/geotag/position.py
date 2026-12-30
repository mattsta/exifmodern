"""Find the position at some time in a track, and the values of the GPS tags for it.

Source: ../exiftool/lib/Image/ExifTool/Geotag.pm, sub SetGeoValues.
"""

from __future__ import annotations

lazy import re
lazy import time
lazy from collections.abc import Callable, Iterator
lazy from dataclasses import field
lazy from math import sqrt
lazy from typing import Literal

lazy from exifmodern.geotag.geosync import Geosync
lazy from exifmodern.geotag.loading import shown_fixes
lazy from exifmodern.geotag.table_log import SEPARATE_NAMES
lazy from exifmodern.geotag.track import (
    SECONDS_PER_DAY,
    Fix,
    FixValue,
    GeotagOptions,
    Track,
    as_number,
    local_seconds,
    shown_time,
    utc_seconds,
)
lazy from exifmodern.geotag.xml_log import has_same_period
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.expressions import ExpressionError, evaluate
lazy from exifmodern.table_engine.session import Session

type Direction = Literal[-1, 1]
# how a fix was found: between two points, or as the first, the last or the nearest one
type Origin = Literal["between", "first", "last", "nearest", "only_time"]
# a tag, its value, and whether to change it only if a file has it
type Step = tuple[str, FixValue, bool]

_DATE_TIME_RE = re.compile(
    r"(\d{4}):(\d+):(\d+)\s+(\d+):(\d+):(\d+)(\.\d*)?(Z|([-+])(\d+):(\d+))?", re.ASCII
)
_TIME_RE = re.compile(r"(\d{2}):(\d+):(\d+)(\.\d*)?(Z|([-+])(\d+):(\d+))?", re.ASCII)
_DATE_RE = re.compile(r"\S+\s+", re.ASCII)
_FRACTION_RE = re.compile(r"\.\d+$")
_WRONG_TIME = "Invalid date/time (use YYYY:mm:dd HH:MM:SS[.ss][+/-HH:MM|Z])"
# what to interpolate, by its kind
_NAMES = {
    "pos": ("lat", "lon"),
    "track": ("track", "speed"),
    "alt": ("alt",),
    "orient": ("dir", "pitch", "roll"),
    "atemp": ("atemp",),
    "err": ("err",),
    "dop": ("hdop", "vdop", "pdop"),
}
# angles, and where they begin again
_ANGLES = {"lon": 180, "track": 360, "dir": 360, "pitch": 180, "roll": 180}
# the units of GPSSpeedRef in EXIF, and their factors for knots
_SPEED_UNITS = {
    **dict.fromkeys(("K", "k", "km/h"), ("K", 1.852)),
    **dict.fromkeys(("M", "m", "mph"), ("M", 1.150779448)),
}


@dataclass(frozen=True, slots=True)
class Moment:
    """A time in UTC, in seconds since 1970, or since midnight if it has no date."""

    seconds: float
    has_date: bool


@dataclass(slots=True)
class Position:
    """What a track says about a time."""

    moment: Moment
    fix: Fix
    origin: Origin
    # the point that is next to the time, and where others with more information may be
    index: int | None = None
    direction: Direction | None = None


@dataclass(frozen=True, slots=True)
class GeotagValues:
    """The values of GPS tags as they are stored, or ``None`` for those to delete."""

    tags: dict[str, FixValue] = field(default_factory=dict)
    # tags to change only if a file has them
    only_existing: dict[str, FixValue] = field(default_factory=dict)


def parse_time(text: str) -> Moment | None:
    """Return the time of an image. Without a time zone, it is that of the computer.

    Raises GeotagError if there is no such time.
    """
    if match := _DATE_TIME_RE.match(text):
        year, month, day, hour, minute, second = map(int, match.group(1, 2, 3, 4, 5, 6))
        rest, has_date = match.groups()[6:], True
    elif match := _TIME_RE.match(text):
        # the second day, because a time zone may take a day away
        year, month, day = 1970, 1, 2
        hour, minute, second = map(int, match.group(1, 2, 3))
        rest, has_date = match.groups()[3:], False
    else:
        return None
    fraction, zone, sign, zone_hours, zone_minutes = rest
    if zone:
        seconds: float = utc_seconds(year, month, day, hour, minute, second)
        if sign:
            offset = (int(zone_hours) * 60 + int(zone_minutes)) * 60
            seconds += offset if sign == "-" else -offset
    else:
        seconds = local_seconds(year, month, day, hour, minute, second)
    if fraction and fraction != ".":
        seconds += float(fraction)
    if not has_date:
        seconds -= int(seconds / SECONDS_PER_DAY) * SECONDS_PER_DAY
    return Moment(seconds, has_date)


class PositionFinder:
    """Finds positions in a track. ``error`` tells why there was none."""

    def __init__(
        self, track: Track, options: GeotagOptions | None = None, sync: Geosync | None = None
    ) -> None:
        self._track = track
        self._options = options or GeotagOptions()
        self._sync = sync
        names, _warnings = self._options.user_tag_names()
        self._user_names = names.values()
        self.error = ""
        self.warnings: list[str] = []
        # takes what ExifTool tells with -v3
        self.tell: Callable[[str], None] = lambda _text: None
        self.warn: Callable[[str], None] = self.warnings.append

    def find(self, date_time: str) -> Position | None:
        """Return the position at a time, or ``None`` and set ``error``."""
        track, self.error = self._track, ""
        if not track.has_dates:
            date_time = _DATE_RE.sub("", date_time, count=1)
        while True:
            moment = parse_time(date_time)
            if moment is None:
                self.error = _WRONG_TIME
                return None
            position = self.position_at(moment)
            if position is not None:
                return position
            # some points have no date: try the time alone
            without_date = _DATE_RE.sub("", date_time, count=1)
            if not track.lacks_dates or not moment.has_date or without_date == date_time:
                return None
            date_time = without_date

    def position_at(self, moment: Moment) -> Position | None:
        """Return the position at a time of the camera's clock, or ``None`` and set ``error``."""
        if self._sync is not None:
            offset = self._sync.offset_at(moment.seconds)
            moment = Moment(moment.seconds + offset, moment.has_date)
        position = self._position_in_track(moment)
        if position is not None:
            self.error = ""
        return position

    def _position_in_track(self, moment: Moment) -> Position | None:
        track, options, seconds = self._track, self._options, moment.seconds
        times, points = track.times(), track.points
        if not times:
            if track.is_only_for_time:
                return Position(moment, {}, "only_time")
            self.error = self.error or "GPS track is empty"
            return None
        farthest = options.max_extrapolation_seconds
        nearest: int | None = None
        if seconds < times[0]:
            if seconds >= times[0] - farthest:
                self._tell_fixes("Taking pos from fix", times[0])
                return Position(moment, points[times[0]], "first", 0, 1)
            self.tell(f"  Track start:     {shown_time(times[0])}")
            problem = "Time is too far before track"
        elif seconds > times[-1]:
            if seconds <= times[-1] + farthest:
                self._tell_fixes("Taking pos from fix", times[-1])
                return Position(moment, points[times[-1]], "last", len(times) - 1, -1)
            self.tell(f"  Track end:       {shown_time(times[-1])}")
            problem = "Time is too far beyond track"
        else:
            start, end = self._points_around(seconds)
            nearest = start if seconds - times[start] < times[end] - seconds else end
            first, second = points[times[start]], points[times[end]]
            # before the first point of a log, it is not between two points
            is_outside = second.get("first") and options.max_interpolation_seconds
            limit = farthest if is_outside else options.max_interpolation_seconds
            if times[end] - times[start] <= limit or has_same_period(second, first):
                fix = self._interpolate(seconds, start, end, limit)
                for name in self._user_names:
                    fix[name] = points[times[nearest]].get(name)
                return Position(moment, fix, "between", nearest)
            if abs(seconds - times[nearest]) <= farthest:
                self._tell_fixes("Taking pos from fix", times[nearest])
                return Position(moment, points[times[nearest]], "nearest", nearest)
            distance = int(abs(seconds - times[nearest]))
            nearest_fix = shown_time(times[nearest])
            self.tell(f"  Nearest fix:     {nearest_fix} ({distance} sec away)")
            problem = "Time is too far from nearest GPS fix"
        self.error = self.error or problem
        if not track.is_only_for_time:
            return None
        return Position(moment, {}, "only_time", nearest)

    def _points_around(self, seconds: float) -> tuple[int, int]:
        times = self._track.times()
        start, end = 0, len(times) - 1
        while end > start + 1:
            middle = (start + end) // 2
            if seconds < times[middle]:
                end = middle
            else:
                start = middle
        return start, end

    def _interpolate(self, seconds: float, start: int, end: int, limit: float) -> Fix:
        """Return what is known between two points."""
        times, points = self._track.times(), self._track.points
        self._tell_part("Interpolating between fixes", seconds, times[start], times[end])
        fix: Fix = {}
        for kind, names in _NAMES.items():
            if kind != "pos" and kind not in self._track.kinds:
                continue
            # other points for the names of this kind, if one of the two has no value
            others: tuple[int, int] | None = None
            is_told = False
            for name in names:
                pair = start, end
                if not self._have(name, pair):
                    if others is None:
                        if name in SEPARATE_NAMES:
                            continue
                        others = self._points_with(name, pair, limit)
                        if others is None:
                            break
                    pair = others
                    if not is_told:
                        is_told = True
                        what = f"Interpolating {kind} between fixes"
                        self._tell_part(what, seconds, *(times[index] for index in pair))
                    if not self._have(name, pair):
                        continue
                first, second = times[pair[0]], times[pair[1]]
                part = 0 if first == second else (seconds - first) / (second - first)
                values = as_number(points[first][name]), as_number(points[second][name])
                fix[name] = _between(name, *values, part)
        return fix

    def _tell_fixes(self, what: str, *moments: float) -> None:
        self.tell(f"  {what}:\n{shown_fixes(self._track, *moments)}")

    def _tell_part(self, what: str, seconds: float, first: float, second: float) -> None:
        part = 0 if first == second else (seconds - first) / (second - first)
        self._tell_fixes(f"{what} (f={perl_string(part)})", first, second)

    def _have(self, name: str, pair: tuple[int, int]) -> bool:
        times, points = self._track.times(), self._track.points
        return all(points[times[index]].get(name) is not None for index in pair)

    def _points_with(
        self, name: str, pair: tuple[int, int], limit: float
    ) -> tuple[int, int] | None:
        """Return two points that have a value, or the next ones before and after them."""
        start, end = pair
        before = start if self._have(name, (start, start)) else self._scan(name, start, -1, limit)
        after = end if self._have(name, (end, end)) else self._scan(name, end, 1, limit)
        return None if before is None or after is None else (before, after)

    def _scan(self, name: str, index: int, direction: Direction, limit: float) -> int | None:
        """Return the next point with a value. Source: sub ScanOutwards."""
        times, points = self._track.times(), self._track.points
        start = times[index]
        index += direction
        while 0 <= index < len(times) and abs(times[index] - start) <= limit:
            if points[times[index]].get(name) is not None:
                return index
            index += direction
        return None

    def nearby(self, position: Position, name: str) -> Fix:
        """Return the fix, or that of a point nearby if only that one has a value.

        Source: sub FindFix.
        """
        index, fix = position.index, position.fix
        if fix.get(name) is not None or index is None:
            return fix
        times, limit = self._track.times(), self._options.max_extrapolation_seconds
        if position.direction is not None:
            found = self._scan(name, index, position.direction, limit)
        else:
            before = self._scan(name, index, -1, limit)
            after = self._scan(name, index, 1, limit)
            if before is None or after is None:
                found = after if before is None else before
            else:
                is_earlier = times[index] - times[before] < times[after] - times[index]
                found = before if is_earlier else after
        if found is None:
            return fix
        self._tell_fixes(f"Taking {name} from fix", times[found])
        return self._track.points[times[found]]

    # --- tags ------------------------------------------------------------------------------

    def values(self, position: Position, group: str = "") -> GeotagValues:
        """Return the values of the GPS tags for a position, in the order of ExifTool.

        ``group`` is that of the tags to write, such as ``XMP`` or ``Keys``, if it was given.
        """
        found = GeotagValues()
        for name, value, is_for_existing in self.steps(position, group):
            (found.only_existing if is_for_existing else found.tags)[name] = value
        return found

    def steps(self, position: Position, group: str = "") -> Iterator[Step]:
        """Yield the tags one by one, and tell what other points are used just before their tags."""
        track, fix, moment = self._track, position.fix, position.moment
        altitude = fix.get("alt")
        if altitude is None and "alt" in track.kinds:
            altitude = self.nearby(position, "alt").get("alt")
        latitude, longitude = fix.get("lat"), fix.get("lon")
        coordinates = [latitude, longitude, *([] if altitude is None else [altitude])]
        yield "GPSCoordinates", " ".join(map(perl_string, coordinates)), False
        kind = group.lower()
        if kind in {"quicktime", "keys", "itemlist", "userdata"}:
            return
        height = None if altitude is None else as_number(altitude)
        yield "GPSLatitude", latitude, False
        yield "GPSLongitude", longitude, False
        yield "GPSAltitude", None if height is None else abs(height), False
        yield "GPSAltitudeRef", None if height is None else int(height < 0), False
        if track.kinds & {"track", "speed"}:
            yield from self._movement(position)
        if "orient" in track.kinds:
            yield from self._orientation(position)
        if "atemp" in track.kinds:
            yield "AmbientTemperature", self.nearby(position, "atemp").get("atemp"), False
        if "err" in track.kinds:
            yield "GPSHPositioningError", fix.get("err"), False
        if "dop" in track.kinds:
            yield from self._precision(fix)
        date_text, time_text = _shown_moment(moment)
        is_xmp = "xmp" in kind
        if not is_xmp:
            yield "GPSLatitudeRef", _direction_of(latitude, "NS"), False
            yield "GPSLongitudeRef", _direction_of(longitude, "EW"), False
            yield "GPSDateStamp", date_text, False
            yield "GPSTimeStamp", time_text, False
        if kind not in {"exif", "gps"}:
            yield "GPSDateTime", f"{date_text or ''} {time_text}", not is_xmp
        for name in sorted(self._user_names):
            if fix.get(name) is not None:
                yield name.removeprefix("_"), fix[name], False

    def _movement(self, position: Position) -> Iterator[Step]:
        fix = self.nearby(position, "track" if "track" in self._track.kinds else "speed")
        course, speed = fix.get("track"), fix.get("speed")
        unit: str | None = None
        if speed is not None:
            unit, factor = _SPEED_UNITS.get(self._options.speed_unit, ("N", 0))
            speed = as_number(speed) * factor if factor else speed
        yield "GPSTrack", course, False
        yield "GPSTrackRef", None if course is None else "T", False
        yield "GPSSpeed", speed, False
        yield "GPSSpeedRef", unit, False

    def _orientation(self, position: Position) -> Iterator[Step]:
        fix = self.nearby(position, "dir")
        yield "GPSImgDirection", fix.get("dir"), False
        yield "GPSImgDirectionRef", None if fix.get("dir") is None else "T", False
        yield "CameraElevationAngle", fix.get("pitch"), False
        yield "GPSPitch", fix.get("pitch"), False
        yield "GPSRoll", fix.get("roll"), False

    def _precision(self, fix: Fix) -> Iterator[Step]:
        """Yield the tags about how exact a position is."""
        quality, mode = fix.get("pdop"), 3
        if quality is None:
            horizontal, vertical = fix.get("hdop"), fix.get("vdop")
            if horizontal is None:
                return
            if vertical is None:
                quality, mode = horizontal, 2
            else:
                quality = sqrt(as_number(horizontal) ** 2 + as_number(vertical) ** 2)
        yield "GPSMeasureMode", mode, False
        yield "GPSDOP", quality, False
        if self._options.position_error in {"", "0"}:
            return
        try:
            error = _evaluated(self._options.position_error, quality)
        except ExpressionError as problem:
            self.warn(f"Error calculating GPSHPositioningError: {str(problem).removesuffix('.')}")
        else:
            yield "GPSHPositioningError", error, False


def _shown_moment(moment: Moment) -> tuple[str | None, str]:
    """Return the date, if there is one, and the time as they are written."""
    clock = time.gmtime(int(moment.seconds))
    fraction = _FRACTION_RE.search(perl_string(moment.seconds))
    time_text = f"{clock.tm_hour:02d}:{clock.tm_min:02d}:{clock.tm_sec:02d}"
    time_text += fraction[0] if fraction else ""
    if not moment.has_date:
        return None, time_text
    return f"{clock.tm_year:02d}:{clock.tm_mon:02d}:{clock.tm_mday:02d}", time_text


def _evaluated(expression: str, quality: FixValue) -> FixValue:
    """Return the value of an expression with ``$GPSDOP``."""
    source = re.sub("gpsdop", "GPSDOP", expression, count=1, flags=re.IGNORECASE)
    session = Session(file_type="", tiff_type="")
    value = evaluate(session, source.replace("$GPSDOP", "$val"), {"$val": quality})
    return value if isinstance(value, (str, int, float)) else None


def _between(name: str, first: float, second: float, part: float) -> float:
    """Return a value between two others. Angles take the shorter way."""
    limit = _ANGLES.get(name)
    if limit is not None and abs(second - first) > 180:
        if first < second:
            first += 360
        else:
            second += 360
        value = second * part + first * (1 - part)
        return value - 360 if value >= limit else value
    return second * part + first * (1 - part)


def _direction_of(value: FixValue, names: str) -> str | None:
    if value is None:
        return None
    return names[0] if as_number(value) > 0 else names[1]
