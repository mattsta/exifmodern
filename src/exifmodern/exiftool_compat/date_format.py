"""Print dates in the format of ExifTool's -d option.

Source: ../exiftool/lib/Image/ExifTool.pm, sub ConvertDateTime.
"""

from __future__ import annotations

lazy import calendar
lazy import re
lazy import time
lazy from datetime import UTC, datetime, timedelta

_ZONE = re.compile(r"([-+]\d{2}:\d{2}|Z)$", re.ASCII)
_FRACTION = re.compile(r"%(-?)\.?(\d*)f")
_NUMERIC_ZONE = re.compile(r"[-+]\d{2}:\d{2}")


def format_date_time(text: str, pattern: str, *, is_strict: bool = False) -> str | None:
    """Return a date in another format.

    Text that is not recognized as one stays as it is, or is left out if that is strict.
    """
    zone_match = _ZONE.search(text)
    zone = zone_match[1] if zone_match else ""
    text = text[: zone_match.start()] if zone_match else text
    numbers = [int(number) for number in re.findall(r"\d+", text)]
    if not numbers or not 1000 <= numbers[0] < 3000:
        return None if is_strict else text
    year, month, day, hour, minute, second = [*numbers[:6], *(1, 1, 1, 0, 0, 0)[len(numbers) :]]
    moment = _moment(year, month, day, hour, minute, second)
    if match := _FRACTION.search(pattern):
        fraction, carries = _fraction(text, match[2])
        if carries:
            moment += timedelta(seconds=1)
        shown = fraction.removeprefix(".") if match[1] else fraction
        pattern = _replaced(pattern, r"%-?\.?\d*f", shown)
    if re.search(r"%:?[sz]", pattern):
        zone = zone or moment.replace(tzinfo=None).astimezone().strftime("%:z")
        zone = zone if _NUMERIC_ZONE.fullmatch(zone) else "+00:00"
        sign = -1 if zone[0] == "-" else 1
        offset = sign * (int(zone[1:3]) * 3600 + int(zone[4:6]) * 60)
        pattern = _replaced(pattern, "%:z", zone)
        pattern = _replaced(pattern, "%z", zone.replace(":", ""))
        seconds = calendar.timegm(moment.timetuple()) - offset
        pattern = _replaced(pattern, "%s", str(seconds))
    return time.strftime(pattern, moment.timetuple())


def _moment(year: int, month: int, day: int, hour: int, minute: int, second: int) -> datetime:
    """Return the time, where numbers that are too large carry over, as in C."""
    year, month = year + (month - 1) // 12, (month - 1) % 12 + 1
    start = datetime(year, month, 1, tzinfo=UTC)
    return start + timedelta(days=day - 1, hours=hour, minutes=minute, seconds=second)


def _fraction(text: str, digits: str) -> tuple[str, bool]:
    """Return the fraction of the seconds, and whether rounding it gives another second."""
    match = re.search(r"\.\d+", text)
    if match is None:
        return ("." + "0" * int(digits) if digits and int(digits) else ""), False
    if not digits:
        return match[0], False
    wanted = int(digits)
    if len(match[0]) <= wanted + 1:
        return match[0].ljust(wanted + 1, "0"), False
    rounded = f"{float(match[0]):.{wanted}f}"
    return rounded[1:], rounded[0] != "0"


def _replaced(pattern: str, code: str, text: str) -> str:
    """Replace a code, but not where its percent sign is one that was written twice."""
    return re.sub(rf"(^|[^%])((?:%%)*){code}", lambda match: match[1] + match[2] + text, pattern)
