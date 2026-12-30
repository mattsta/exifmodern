"""The points of a track, and what the readers of track logs share.

Source: ../exiftool/lib/Image/ExifTool/Geotag.pm.
"""

from __future__ import annotations

lazy import calendar
lazy import re
lazy import time
lazy from collections import Counter
lazy from collections.abc import Mapping
lazy from dataclasses import field

lazy from exifmodern.exiftool_compat.core import convert_unix_time
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_number
lazy from exifmodern.safe_expression.vm import perl_string

type FixValue = str | int | float | None
# What is known about a point by ExifTool's names, such as "lat", "alt" or "pdop". ``None`` is a
# value that was refused. Text is as it was in the log.
type Fix = dict[str, FixValue]

# the level of a message that is a warning
IS_WARNING = -1

SECONDS_PER_DAY = 24 * 3600
_SECONDS_IN_400_YEARS = 146097 * SECONDS_PER_DAY
# kilometers per hour, and others, in a knot
SPEED_FACTORS = {"km/h": 1.852, "mph": 1.150779448, "m/s": 0.514444}
# tags of XML logs, in lower case, and what they are. Those without a name contain a point.
XML_TAGS = {
    **dict.fromkeys(("lat", "latitude", "latitudedegrees"), "lat"),
    **dict.fromkeys(("lon", "longitude", "longitudedegrees"), "lon"),
    **dict.fromkeys(("ele", "elevation", "alt", "altitude", "altitudemeters"), "alt"),
    **dict.fromkeys(("time", "when", "end"), "time"),
    **{"fix": "fixtype", "hdop": "hdop", "vdop": "vdop", "pdop": "pdop", "sat": "nsats"},
    **{"atemp": "atemp", "coordinates": "coords", "coord": "coords", "begin": "begin"},
    **{"course": "dir", "pitch": "pitch", "roll": "roll", "speed": "speed"},
    "accuracy_horizontal": "err",
    **dict.fromkeys(("wpt", "trkpt", "rtept", "trackpoint", "placemark"), ""),
}
# the kinds of information that a track has if one of its points has a value
KINDS = {
    **{"track": "track", "speed": "track", "alt": "alt"},
    **{"dir": "orient", "pitch": "orient", "roll": "orient"},
    **{"hdop": "dop", "pdop": "dop", "vdop": "dop"},
}


class GeotagError(Exception):
    """Why there is no track or no position, as ExifTool says it."""


@dataclass(frozen=True, slots=True)
class GeotagOptions:
    """ExifTool's options for geotagging, by the names that they have there."""

    # how far apart two points may be to find one between them, and how far away a point may be
    max_interpolation_seconds: float = 1800  # GeoMaxIntSecs
    max_extrapolation_seconds: float = 1800  # GeoMaxExtSecs
    max_hdop: float = 0  # GeoMaxHDOP
    max_pdop: float = 0  # GeoMaxPDOP
    min_satellites: float = 0  # GeoMinSats
    speed_unit: str = ""  # GeoSpeedRef
    position_error: str = ""  # GeoHPosErr, an expression with $GPSDOP
    user_tags: str = ""  # GeoUserTag
    csv_delimiter: str = ","  # CSVDelim
    quicktime_utc: bool = False  # QuickTimeUTC

    def user_tag_names(self) -> tuple[dict[str, str], list[str]]:
        """Return the names of tags to write by those of tags in logs, and warnings.

        Source: sub InitUserTags.
        """
        names: dict[str, str] = {}
        warnings = []
        for item in re.split(r"\s*,\s*", self.user_tags):
            match = re.match(r"(.+)=(.+)$", item)
            if match is None:
                continue
            if XML_TAGS.get(match[2].lower()):
                warnings.append(f"User-defined GPX tag '{match[2]}' conflicts with existing tag")
            else:
                # an underscore keeps them apart from the names of ``Fix``
                names[match[2].lower()] = f"_{match[1]}"
        return names, warnings


def geotag_options(options: Mapping[str, str | int | None]) -> GeotagOptions:
    """Return the options for geotagging among those with ExifTool's names."""

    def number(name: str, default: float = 0) -> float:
        value = options.get(name)
        return default if value is None else to_number(value)

    def text(name: str, default: str = "") -> str:
        value = options.get(name)
        return default if value is None else str(value)

    return GeotagOptions(
        max_interpolation_seconds=number("GeoMaxIntSecs", 1800),
        max_extrapolation_seconds=number("GeoMaxExtSecs", 1800),
        max_hdop=number("GeoMaxHDOP"),
        max_pdop=number("GeoMaxPDOP"),
        min_satellites=number("GeoMinSats"),
        speed_unit=text("GeoSpeedRef"),
        position_error=text("GeoHPosErr"),
        user_tags=text("GeoUserTag"),
        csv_delimiter=text("CSVDelim", ","),
        quicktime_utc=text("QuickTimeUTC") not in {"", "0"},
    )


@dataclass(eq=False, slots=True)
class Track:
    """The points of one track log or of several, by their times in seconds since 1970.

    The time of a point without a date is in the first day of 1970.
    """

    points: dict[float, Fix] = field(default_factory=dict)
    # the kinds of information that some points have
    kinds: set[str] = field(default_factory=lambda: {"pos"})
    # whether some points have a date, and whether some have none
    has_dates: bool = False
    lacks_dates: bool = False
    # write the date and time, but no position
    is_only_for_time: bool = False
    # that of the last log: "XML", "NMEA", "IGC", "CSV", "JSON", "Winplus", "Bramor", "70Mai" or
    # "", for GPS tags in any other file
    format: str = ""
    warnings: list[str] = field(default_factory=list)
    # what ExifTool prints with -v, with the level from which on it does
    messages: list[tuple[int, str]] = field(default_factory=list)
    # the points of the last log, which ExifTool lists before the last message for -v4
    last_times: list[float] = field(default_factory=list)
    _times: list[float] | None = None

    def tell(self, level: int, text: str) -> None:
        self.messages.append((level, text))

    def warn(self, text: str) -> None:
        self.warnings.append(text)
        self.tell(IS_WARNING, text)

    def times(self) -> list[float]:
        """Return the times of all points in their order."""
        if self._times is None:
            self._times = sorted(self.points)
        return self._times

    def forget_order(self) -> None:
        self._times = None


@dataclass(eq=False, slots=True)
class LogState:
    """What is found while one log is read."""

    track: Track
    user_tags: dict[str, str]
    # the times of points in the order of the log
    times: list[float] = field(default_factory=list)
    count: int = 0
    has_dates: bool = False
    lacks_dates: bool = False
    # whether a point tells how exact it is
    has_quality: bool = False
    is_unordered: bool = False
    # "data", or the file with its name, for messages
    place: str = "data"
    # problems that are only told once
    told: set[str] = field(default_factory=set)
    # how many points were left out, by the option that says so
    ignored: Counter[str] = field(default_factory=Counter)

    def tell_once(self, problem: str) -> None:
        if problem not in self.told:
            self.told.add(problem)
            self.track.tell(0, f"{problem} in {self.place}")

    def add(self, moment: float, fix: Fix) -> float:
        """Store a point. A later one with the same time takes its place."""
        moment = exact_time(moment)
        self.track.points[moment] = fix
        self.times.append(moment)
        self.count += 1
        return moment

    def add_dated(self, moment: float, fix: Fix) -> None:
        self.has_dates = True
        self.add(moment, fix)

    def remove_last(self, moment: float) -> None:
        """Take a point back, to add it with a date."""
        moment = exact_time(moment)
        self.track.points.pop(moment, None)
        if self.times and self.times[-1] == moment:
            self.times.pop()
        self.count -= 1


def exact_time(moment: float) -> float:
    """Return a time with the digits that a key of a hash in Perl has."""
    return float(f"{moment:.15g}")


def as_number(value: FixValue) -> float:
    """Return a value as a number, as Perl does: 0 for text without one."""
    return to_number(value)


def shown_time(moment: float) -> str:
    """Return a time for people. Source: sub PrintFixTime."""
    return f"{convert_unix_time([moment, None, 3])} UTC"


def utc_seconds(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0
) -> int:
    """Return seconds since 1970. Raises GeotagError as timegm of Perl's Time::Local does."""
    year = _checked_year(year, month, day, hour, minute, second)
    # Python has no year above 9999, but the calendar repeats after 400 years
    cycles = year // 400 - 5
    seconds = calendar.timegm((year - 400 * cycles, month, day, hour, minute, second))
    return seconds + cycles * _SECONDS_IN_400_YEARS


def local_seconds(year: int, month: int, day: int, hour: int, minute: int, second: int) -> float:
    """Return seconds since 1970 for a time in the time zone of the computer."""
    year = _checked_year(year, month, day, hour, minute, second)
    return time.mktime((year, month, day, hour, minute, second, 0, 0, -1))


def _checked_year(year: int, month: int, day: int, hour: int, minute: int, second: int) -> int:
    """Return the year, which is one within 50 years of now if it has two digits.

    Others below 1000 count from 1900, also negative ones.
    """
    if 0 <= year < 100:
        this_year = time.localtime().tm_year
        year += this_year - this_year % 100
        year += 100 if year < this_year - 50 else -100 if year > this_year + 50 else 0
    elif year < 1000:
        year += 1900
    if not 1 <= month <= 12:
        raise GeotagError(f"Month '{month - 1}' out of range 0..11")
    days = calendar.monthrange(2000 + year % 400, month)[1]
    if not 1 <= day <= days:
        raise GeotagError(f"Day '{day:02d}' out of range 1..{days}")
    for name, value, largest in (
        ("Hour", hour, 23),
        ("Minute", minute, 59),
        ("Second", second, 59),
    ):
        if not 0 <= value <= largest:
            raise GeotagError(f"{name} '{value}' out of range 0..{largest}")
    return year


_TIME_RE = re.compile(
    r"(\d{4})-(\d+)-(\d+)T(\d+):(\d+):(\d+)(\.\d+)?(?:([-+])(?:(\d+):(\d{2})\b|(\d{2})(\d{2})?\b))?",
    re.ASCII,
)


def xml_time(text: FixValue) -> float | None:
    """Return the seconds of a time such as ``2013-11-13T09:04:31Z``. Source: sub GetTime."""
    match = _TIME_RE.match(perl_string(text))
    if match is None:
        return None
    moment: float = utc_seconds(*(int(part) for part in match.group(1, 2, 3, 4, 5, 6)))
    moment += float(match[7] or 0)
    if match[8]:
        offset = (int(match[9] or match[11]) * 60 + int(match[10] or match[12] or 0)) * 60
        moment += offset if match[8] == "-" else -offset
    return moment


_DATE_TIME_RE = re.compile(r"(\d+)[-:](\d+)[-:](\d+)\s+(\d+):(\d+):(\d+)((\.\d+)?.*)", re.ASCII)
_ZONE_RE = re.compile(r"Z|([-+])(\d+):(\d+)", re.ASCII | re.IGNORECASE)


def unix_time(text: str, *, uses_zone: bool = True, is_local: bool = False) -> float | None:
    """Return the seconds of a date and time as ExifTool writes them. Source: sub GetUnixTime.

    Without a time zone in it, the time is that of UTC or of the computer.
    """
    if text == "0000:00:00 00:00:00":
        return 0
    match = _DATE_TIME_RE.match(text)
    if match is None:
        return None
    parts = [int(part) for part in match.group(1, 2, 3, 4, 5, 6)]
    zone = _ZONE_RE.search(match[7]) if uses_zone else None
    moment = local_seconds(*parts) if is_local and zone is None else utc_seconds(*parts)
    if zone is not None and zone[1]:
        offset = (int(zone[2]) * 60 + int(zone[3])) * 60
        moment += offset if zone[1] == "-" else -offset
    return moment + float(match[8] or 0)
