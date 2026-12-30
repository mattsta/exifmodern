"""Move dates and times by a difference such as ``1:30`` or ``0:0:1 0``.

Source: ../exiftool/lib/Image/ExifTool/Shift.pl.
"""

from __future__ import annotations

lazy import calendar
lazy import re
lazy import time
lazy from dataclasses import field
lazy from datetime import UTC, datetime
lazy from typing import Literal

lazy from exifmodern.light_dataclasses import dataclass

type _Mode = Literal["DateTime", "Date", "Time", ""]
# year, month, day, hour, minute, second, and the hours and minutes of the time zone
type _Parts = list[str | None]
type _Numbers = list[float | None]

_NUMBER_RE = re.compile(r"(?=\d|\.\d)\d*(?:\.\d*)?", re.ASCII)
_SIGNED_RE = re.compile(r"[-+](?=\d|\.\d)\d*(?:\.\d*)?", re.ASCII)
_MINIMUM = (0, 1, 1, 0, 0, 0)
_MAXIMUM = (10000, 12, 28, 24, 60, 60)
_ZONE_HOUR, _ZONE_MINUTE = 6, 7


class TimeShiftError(ValueError):
    """A time, or a shift, that is not understood."""


@dataclass(slots=True)
class ShiftOffsets:
    """What the first shift came to, in seconds. The others then move by as much."""

    seconds: dict[_Mode, float] = field(default_factory=dict)
    zone_minutes: float | None = None


def shift_time(
    text: str, shift: str, direction: int = 0, offsets: ShiftOffsets | None = None
) -> str:
    """Return a date, a time or both, moved by ``shift``.

    Without a ``direction``, it is the sign of the shift.
    """
    if not direction:
        direction = -1 if shift.startswith("-") else 1
        shift = shift.removeprefix("-").removeprefix("+") if shift[:1] in {"-", "+"} else shift
    parts = _split(text)
    if parts is None:
        raise TimeShiftError(f"Invalid time string ({text})")
    if parts[0] == "0000":
        raise TimeShiftError("Can't shift from year 0000")
    mode: _Mode = ""
    if parts[0] is not None:
        mode = "Date" if parts[3] is None else "DateTime"
    elif parts[3] is not None:
        mode = "Time"
    decimals = len((parts[5] or "").partition(".")[2])
    has_zone = parts[_ZONE_HOUR] is not None
    if (
        offsets is None
        or mode not in offsets.seconds
        or (has_zone and offsets.zone_minutes is None)
    ):
        difference = _split(shift, parts)
        if difference is None:
            raise TimeShiftError(f"Invalid shift string ({shift})")
        if difference[_ZONE_HOUR] is not None and not has_zone:
            text, parts = _with_zone(text, parts)
        moved, rounding = _moved(parts, difference, direction, decimals)
        if offsets is not None:
            _keep_offsets(offsets, mode, parts, moved, rounding)
    else:
        if offsets.zone_minutes and not has_zone:
            text, parts = _with_zone(text, parts)
        moved = _moved_by_offsets(parts, mode, offsets, decimals)
    return _with_numbers(text, parts, moved)


def days_in_month(month: int, year: int) -> int:
    """``month`` may be out of range, and then stands for one in another year."""
    year, month = year + (month - 1) // 12, (month - 1) % 12 + 1
    # calendar knows no year 0, which is a leap year like the year 400
    return calendar.monthrange(year % 400 + 400, month)[1]


def _with_zone(text: str, parts: _Parts) -> tuple[str, _Parts]:
    if not text.endswith("Z"):
        return text, parts
    return f"{text.removesuffix('Z')}+00:00", [*parts[:6], "0", "0"]


def _split(text: str, moved: _Parts | None = None) -> _Parts | None:
    """Split a time, or a shift for the time ``moved``. Source: sub SplitTime."""
    if moved is not None:
        text = re.sub(r"(^|[-+:\s]):", r"\g<1>0:", text)
        text = re.sub(r":([:\s]|$)", r":0\1", text)
    if match := re.match(r"(\d{4})-(\d{2})-(\d{2})", text, re.ASCII):
        text = f"{match[1]}:{match[2]}:{match[3]}{text[match.end() :]}".replace("T", " ")
    # the time zone becomes a word of its own
    words = re.sub(r"([-+])", r" \1", text, count=1).split()
    parts: _Parts = [None] * 8
    is_read = False
    for index, word in enumerate(words):
        numbers = _NUMBER_RE.findall(word)
        if not numbers:
            break
        following = words[index + 1] if index + 1 < len(words) else ""
        if word[0] in "+-":
            if parts[_ZONE_HOUR] is not None or len(numbers) > 2:
                return None
            sign = "-" if word[0] == "-" else ""
            parts[_ZONE_HOUR] = sign + numbers[0]
            parts[_ZONE_MINUTE] = sign + (numbers[1] if len(numbers) > 1 else "0")
        elif (
            following[:1].isdigit()
            or (moved is None and re.match(r"\d{3}", numbers[0], re.ASCII))
            or (moved is not None and moved[3] is None and parts[0] is None)
        ):
            if any(part is not None for part in parts) or len(numbers) > 3:
                return None
            if moved is None and len(numbers) != 3:
                return None
            # a shift with one number is one of days
            parts[:3] = ["0"] * (3 - len(numbers)) + numbers
        else:
            is_taken = parts[3] is not None or parts[_ZONE_HOUR] is not None
            if is_taken or len(numbers) > 3 or (moved is None and len(numbers) < 2):
                return None
            parts[3:6] = numbers + ["0"] * (3 - len(numbers))
        is_read = True
    if not is_read:
        return None
    if moved is not None:
        for start, end in ((0, 3), (3, 6), (6, 8)):
            if moved[start] is not None and parts[start] is None:
                parts[start:end] = ["0"] * (end - start)
    return parts


def _number(part: str | float | None) -> float:
    return float(part or 0)


def _moved(
    parts: _Parts, difference: _Parts, direction: int, decimals: int
) -> tuple[_Numbers, float]:
    """Add the parts one by one. Source: sub ShiftComponents.

    Also returns how much was lost by rounding.
    """
    count = 8 if parts[_ZONE_HOUR] is not None else 6 if parts[3] is not None else 3
    moved: _Numbers = [None] * 8
    carry = 0.0
    for index in range(count):
        value = _number(parts[index]) + direction * _number(difference[index]) + carry
        carry = 0.0
        if value != int(value) and index < 5:
            carry = (value - int(value)) * _MAXIMUM[index + 1]
            value = int(value)
        moved[index] = None if parts[index] is None else value
    rounding = 0.0
    seconds = moved[5]
    if seconds is not None and seconds != int(seconds):
        scale = 10**decimals
        rounded = int(seconds * scale + (0.5 if seconds > 0 else -0.5)) / scale
        rounding, moved[5] = seconds - rounded, rounded
    _carry_over(parts, moved)
    if moved[_ZONE_HOUR] is not None:
        minutes = _number(moved[_ZONE_HOUR]) * 60 + _number(moved[_ZONE_MINUTE])
        moved[6:8] = _zone_parts(minutes)
    return moved, rounding


def _zone_parts(minutes: float) -> list[float]:
    minutes += 0.5 if minutes > 0 else -0.5 if minutes < 0 else 0
    hours = int(minutes / 60)
    return [hours, int(minutes - hours * 60)]


def _carry_over(parts: _Parts, moved: _Numbers) -> None:
    carry = 0
    for index in range(5, -1, -1):
        if parts[index] is None:
            carry = 0
            continue
        value = _number(moved[index]) + carry
        carry = 0
        low, size = _MINIMUM[index], _MAXIMUM[index]
        if index == 2:
            value, carry = _day_in_month(value, int(_number(moved[1])), int(_number(moved[0])))
        elif value < low or value >= size + low:
            carry = int((value - low) // size)
            value -= carry * size
        moved[index] = value


def _day_in_month(day: float, month: int, year: int) -> tuple[float, int]:
    carry = 0
    if day < 1:
        while day < 1:
            carry -= 1
            day += days_in_month(month + carry, year)
    elif day >= 29:
        while day > (days := days_in_month(month + carry, year)):
            day -= days
            carry += 1
            if day <= 28:
                break
    return day, carry


def _seconds_since_epoch(parts: _Parts | _Numbers) -> float:
    date = [2000, 1, 1] if parts[0] is None else [int(_number(part)) for part in parts[:3]]
    clock = [0.0, 0.0, 0.0] if parts[3] is None else [_number(part) for part in parts[3:6]]
    if clock[0] > 23 or clock[1] > 59:
        raise ValueError("time out of range")
    hour, minute, second = (int(number) for number in clock)
    moment = datetime(date[0], date[1], date[2], hour, minute, second, tzinfo=UTC)
    fractions = [number - int(number) for number in clock]
    return (
        calendar.timegm(moment.timetuple()) + (fractions[0] * 60 + fractions[1]) * 60 + fractions[2]
    )


def _keep_offsets(
    offsets: ShiftOffsets, mode: _Mode, parts: _Parts, moved: _Numbers, rounding: float
) -> None:
    if mode:
        try:
            seconds = _seconds_since_epoch(moved) - _seconds_since_epoch(parts)
        except ValueError, OverflowError:
            # not a time that there is, so the next one is moved part by part too
            pass
        else:
            offsets.seconds[mode] = seconds + rounding
    if parts[_ZONE_HOUR] is not None:
        hours = _number(moved[_ZONE_HOUR]) - _number(parts[_ZONE_HOUR])
        minutes = _number(moved[_ZONE_MINUTE]) - _number(parts[_ZONE_MINUTE])
        offsets.zone_minutes = hours * 60 + minutes


def _moved_by_offsets(parts: _Parts, mode: _Mode, offsets: ShiftOffsets, decimals: int) -> _Numbers:
    moved: _Numbers = [None] * 8
    if mode:
        try:
            seconds = _seconds_since_epoch(parts) + offsets.seconds[mode]
            whole = int(seconds)
            fraction = seconds - whole
            if fraction and fraction + 0.5 * 10**-decimals >= 1:
                whole, fraction = whole + 1, 0
            found = time.gmtime(whole)
        except (ValueError, OverflowError, OSError) as error:
            raise TimeShiftError(str(error)) from error
        moved[:6] = [*found[:5], found.tm_sec + fraction]
    if parts[_ZONE_HOUR] is not None:
        minutes = _number(parts[_ZONE_HOUR]) * 60 + _number(parts[_ZONE_MINUTE])
        moved[6:8] = _zone_parts(minutes + (offsets.zone_minutes or 0))
    return moved


def _with_numbers(text: str, parts: _Parts, moved: _Numbers) -> str:
    """Put the new numbers in the places of the old ones."""
    position = 0
    is_negative = False
    for index, (part, new) in enumerate(zip(parts, moved, strict=True)):
        if part is None or new is None:
            continue
        if index == _ZONE_HOUR:
            minutes = _number(moved[_ZONE_MINUTE])
            is_negative = new < 0 or minutes < 0
            if new == _number(part) and minutes == _number(parts[_ZONE_MINUTE]):
                break
        match = (_SIGNED_RE if index == _ZONE_HOUR else _NUMBER_RE).search(text, position)
        if match is None:
            break
        position = match.end()
        if index != _ZONE_HOUR and new == _number(part):
            continue
        sign = ("-" if is_negative else "+") if index == _ZONE_HOUR else ""
        value = -new if is_negative and index >= _ZONE_HOUR else new
        width = len(match[0]) - len(sign)
        decimals = len(match[0].partition(".")[2])
        number = f"{value:0{width}.{decimals}f}" if decimals else f"{int(value):0{width}d}"
        text = f"{text[: match.start()]}{sign}{number}{text[match.end() :]}"
        position = match.start() + len(sign) + len(number)
    return text
