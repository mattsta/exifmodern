"""Global ExifTool helper compatibility adapters."""

from __future__ import annotations

lazy import calendar
lazy import re
lazy import time

lazy from exifmodern.exiftool_compat.types import (
    ExifToolCompatibilityError,
    ExifToolScalar,
    int_value,
    numeric_value,
    perl_truthy,
    string_value,
)

EXIF_DATETIME_RE = re.compile(r"^(\d+)[-:](\d+)[-:](\d+)\s+(\d+):(\d+):(\d+)(.*)")
TIMEZONE_RE = re.compile(r"(?:Z|([-+])(\d+):(\d+))", re.IGNORECASE)
FRACTIONAL_SECONDS_RE = re.compile(r"^(\.\d+)")


def convert_file_size(value: ExifToolScalar, unit: str = "SI") -> ExifToolScalar:
    size = numeric_value(value)
    if unit == "Binary":
        return _binary_file_size(size, string_value(value))
    if size < 2000:
        return f"{string_value(value)} bytes"
    if size < 10000:
        return f"{size / 1000:.1f} kB"
    if size < 2_000_000:
        return f"{size / 1000:.0f} kB"
    if size < 10_000_000:
        return f"{size / 1_000_000:.1f} MB"
    if size < 2_000_000_000:
        return f"{size / 1_000_000:.0f} MB"
    if size < 10_000_000_000:
        return f"{size / 1_000_000_000:.1f} GB"
    return f"{size / 1_000_000_000:.0f} GB"


def _binary_file_size(size: float, text: str) -> str:
    if size < 2048:
        return f"{text} bytes"
    for name in ("KiB", "MiB", "GiB"):
        size /= 1024
        if size < 10:
            return f"{size:.1f} {name}"
        if size < 2048:
            break
    return f"{size:.0f} {name}"


def time_zone_string(value: ExifToolScalar) -> ExifToolScalar:
    minutes = numeric_value(value)
    sign = "+"
    if minutes < 0:
        sign = "-"
        minutes = -minutes
    rounded_minutes = int_value(minutes + 0.5)
    hours = int(rounded_minutes / 60)
    return f"{sign}{hours:02d}:{rounded_minutes - hours * 60:02d}"


def convert_unix_time(values: list[ExifToolScalar], *, keeps_utc: bool = False) -> ExifToolScalar:
    """Return a date, in local time if the second value is true and ``keeps_utc`` is not."""
    if not 1 <= len(values) <= 3:
        raise ExifToolCompatibilityError(
            f"ConvertUnixTime expected 1 to 3 arguments, got {len(values)}."
        )
    timestamp = numeric_value(values[0])
    if timestamp == 0:
        return "0000:00:00 00:00:00"
    to_local = len(values) >= 2 and perl_truthy(values[1])
    decimals = int_value(values[2]) if len(values) >= 3 and values[2] is not None else 0
    trim = decimals < 0
    if trim:
        decimals = -decimals
    integer_timestamp = int_value(timestamp)
    fraction = timestamp - integer_timestamp
    if fraction < 0:
        fraction += 1
        integer_timestamp -= 1
    fraction_text = f"{fraction:.{decimals}f}"
    if fraction_text[0] == "1":
        integer_timestamp += 1
    fraction_text = fraction_text[1:]
    if trim:
        fraction_text = fraction_text.rstrip("0").removesuffix(".")
    try:
        date_parts = utc_parts = time.gmtime(integer_timestamp)
        if to_local and not keeps_utc:
            date_parts = time.localtime(integer_timestamp)
    except OverflowError, OSError, ValueError:
        # Perl has no date for such a time either, and ExifTool prints its empty fields
        return f"1900:01:00 00:00:00{fraction_text}"
    timezone = ""
    if to_local:
        timezone = "Z" if keeps_utc else unix_timezone_text(date_parts, utc_parts)
    return (
        f"{date_parts.tm_year:4d}:{date_parts.tm_mon:02d}:{date_parts.tm_mday:02d} "
        f"{date_parts.tm_hour:02d}:{date_parts.tm_min:02d}:{date_parts.tm_sec:02d}"
        f"{fraction_text}{timezone}"
    )


def unix_timezone_text(local: time.struct_time, utc: time.struct_time) -> str:
    """Port of Image::ExifTool::GetTimeZone and TimeZoneString.

    ExifTool compares hours and minutes only, which matters for historical zones whose
    offsets include seconds.
    """
    minutes = (local.tm_hour * 60 + local.tm_min) - (utc.tm_hour * 60 + utc.tm_min)
    if local.tm_mday != utc.tm_mday:
        utc_day = utc.tm_mday
        if abs(local.tm_mday - utc_day) != 1:
            # One of the dates has wrapped into the next month.
            utc_day = local.tm_mday - (1 if local.tm_mday == 1 else -1)
        minutes += (local.tm_mday - utc_day) * 24 * 60
    return string_value(time_zone_string(minutes))


def get_unix_time(values: list[ExifToolScalar]) -> ExifToolScalar:
    if not 1 <= len(values) <= 2:
        raise ExifToolCompatibilityError(
            f"GetUnixTime expected 1 to 2 arguments, got {len(values)}."
        )
    time_text = string_value(values[0])
    if time_text == "0000:00:00 00:00:00":
        return 0
    match = EXIF_DATETIME_RE.match(time_text)
    if match is None:
        return None
    is_local = len(values) >= 2 and perl_truthy(values[1])
    timezone_text = match.group(7)
    timezone_seconds = 0
    timezone_match = TIMEZONE_RE.search(timezone_text)
    if is_local:
        if timezone_match is not None:
            sign = timezone_match.group(1)
            if sign is not None:
                timezone_seconds = (
                    int(timezone_match.group(2)) * 60 + int(timezone_match.group(3))
                ) * (-60 if sign == "-" else 60)
            is_local = False
        elif len(values) >= 2 and string_value(values[1]) == "2":
            is_local = False
    try:
        timestamp = unix_timestamp(
            int(match.group(1)),
            int(match.group(2)),
            int(match.group(3)),
            int(match.group(4)),
            int(match.group(5)),
            int(match.group(6)),
            is_local,
        )
    except ValueError:
        return None
    result = timestamp - timezone_seconds
    fractional_seconds = FRACTIONAL_SECONDS_RE.match(timezone_text)
    if fractional_seconds is not None:
        result += float(fractional_seconds.group(1))
    if result.is_integer():
        return int(result)
    return result


def unix_timestamp(
    year: int,
    month: int,
    day: int,
    hour: int,
    minute: int,
    second: int,
    is_local: bool,
) -> float:
    date_tuple = (year, month, day, hour, minute, second, 0, 0, -1)
    if is_local:
        return time.mktime(date_tuple)
    return float(calendar.timegm(date_tuple))
