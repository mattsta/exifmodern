"""Dates and times for writing, for functions that expressions call.

Each function names its source in ExifTool.
"""

from __future__ import annotations

lazy import re
lazy import time
lazy from calendar import monthrange
lazy from datetime import datetime

lazy from exifmodern.exiftool_compat.core import convert_unix_time, time_zone_string
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.external_functions import (
    ExternalFunctionError,
    ExternalValue,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer
lazy from exifmodern.table_engine.expressions import CURRENT_CONTEXT, ExpressionContext
lazy from exifmodern.table_engine.tables import Lookup, package_variable
lazy from exifmodern.write_engine.date_formats import DateFormatError, read_date
lazy from exifmodern.write_engine.functions import (
    InverseConversion,
    WriteFunction,
    argument_text,
    hexadecimal,
    is_true,
)

_ZONE = re.compile(r"([-+])(\d{1,2}):?(\d{2})\s*(?:DST)?$", re.ASCII | re.IGNORECASE)
_DATE_HELP = "Invalid date/time (use YYYY:mm:dd HH:MM:SS[.ss][+/-HH:MM|Z])"
_NUMBER = re.compile(r"\s*[-+]?(?:\d+\.?\d*|\.\d+)(?:e[-+]?\d+)?\s*", re.ASCII | re.IGNORECASE)
_FRACTION_FORMAT = re.compile(r"(?<!%)%f")
_ZONE_FORMAT = re.compile(r"(?<!%)%(:?)z")
_MONTHS = 12
_IPTC_TIME = re.compile(r"(.*?)\b(\d{1,2})(:?)(\d{2})(:?)(\d{2})(\S*)\s*$", re.ASCII | re.DOTALL)
_PNG_DATE = re.compile(
    r"(\d{4}):(\d{2}):(\d{2}) (\d{2})(:\d{2})(:\d{2})?(?:\.\d*)?\s*(\S*)", re.ASCII
)
_UNKNOWN_ZONE = 0x39
_USUAL_PARTS = 4
_PDF_LINE = 40


def time_now(session: ExpressionContext, *, with_zone: bool = True) -> str:
    """Return the current time. It stays the same for all that is written together."""
    known = session.text("Now")
    if not known:
        now = time.time()
        zone = time_zone_string(time.localtime(now).tm_gmtoff / 60)
        known = time.strftime("%Y:%m:%d %H:%M:%S", time.localtime(now)) + str(zone)
        session.update_field(["Now"], known)
    return known if with_zone else known[: len("YYYY:mm:dd HH:MM:SS")]


def _time_now(values: list[ExternalValue]) -> ExternalValue:
    return time_now(
        CURRENT_CONTEXT.get(), with_zone=not values or values[0] is None or is_true(values[0])
    )


def _inverse_date_time(values: list[ExternalValue]) -> ExternalValue:
    zone = values[1] if len(values) > 1 else None
    return inverse_date_time(
        CURRENT_CONTEXT.get(),
        argument_text(values[0]),
        with_zone=None if zone is None else is_true(zone),
        allows_date=len(values) > 2 and is_true(values[2]),
    )


def inverse_date_time(
    session: ExpressionContext,
    text: str,
    *,
    with_zone: bool | None = None,
    allows_date: bool = False,
) -> str | None:
    """Return a date and time as files have it, or ``None`` after a warning.

    ``with_zone`` tells whether a time zone is added or removed; ``None`` leaves it. Source: sub
    InverseDateTime.
    """
    date_format = str(session.option("DateFormat") or "")
    zone = fraction = ""
    if text.lower() == "now":
        return time_now(session, with_zone=with_zone is not False)
    if date_format:
        parsed = _parsed_date(session, text, date_format)
        if parsed is None:
            return None
        text, fraction, zone = parsed
    elif found := _ZONE.search(text):
        text, zone = text[: found.start()], f"{found[1]}{int(found[2]):02}:{found[3]}"
    elif text[-1:] in {"Z", "z"}:
        text, zone = text[:-1], "Z"

    result = None
    if year := re.search(r"\d{4}", text, re.ASCII):
        parts = [part.zfill(2) for part in re.findall(r"\d{1,2}", text[year.end() :], re.ASCII)]
        if len(parts) >= 3:
            if not date_format:
                found = re.search(r"\.\d+\s*$", text, re.ASCII) if len(parts) > 5 else None
                fraction = found[0].strip() if found else ""
            if with_zone is False:
                zone = fraction = ""
            elif with_zone and not zone:
                zone = local_zone(int(year[0]), parts)
            result = _checked_date(session, year[0], parts, allows_date=allows_date)
            if result is None:
                return None
            result += fraction + zone
        elif allows_date:
            result = ":".join([year[0], *parts])
    if not result:
        session.heard = f"{_DATE_HELP}\n"
    return result


def _checked_date(
    session: ExpressionContext, year: str, parts: list[str], *, allows_date: bool
) -> str | None:
    month, day, hour, minute, second = [*parts, "00", "00", "00"][:5]
    seconds = f":{second}" if len(parts) > 4 and int(second) < 60 else "" if allows_date else ":00"
    for name, value, lowest, highest in (
        ("Month", month, 1, 12),
        ("Day", day, 1, 31),
        ("Hour", hour, 0, 24),
        ("Minutes", minute, 0, 59),
    ):
        if not lowest <= int(value) <= highest:
            session.heard = f"{name} '{value}' out of range {lowest}..{highest}\n"
            return None
    return f"{year}:{month}:{day} {hour}:{minute}{seconds}"


def local_zone(year: int, parts: list[str]) -> str:
    """Return the time zone here at a date and time, or fail as Perl's Time::Local does."""
    month, day, hour, minute, second = (int(part) for part in [*parts, "00", "00"][:5])
    year = _full_year(year)
    days = monthrange(year, month)[1] if 1 <= month <= _MONTHS else 0
    for name, value, lowest, highest in (
        ("Month", month - 1, 0, _MONTHS - 1),
        ("Day", day, 1, days),
        ("Hour", hour, 0, 23),
        ("Minute", minute, 0, 59),
        ("Second", second, 0, 59),
    ):
        if not lowest <= value <= highest:
            shown = f"{value:02}" if name == "Day" else str(value)
            raise ExternalFunctionError(f"{name} '{shown}' out of range {lowest}..{highest}")
    difference = datetime(year, month, day, hour, minute, second).astimezone().utcoffset()
    return "Z" if difference is None else str(time_zone_string(difference.total_seconds() / 60))


def _full_year(year: int) -> int:
    """Return the year that Time::Local takes a number for."""
    if year >= 1000:
        return year
    if year >= 100:
        return year + 1900
    now = time.localtime().tm_year
    near = now - now % 100 + year
    return near - 100 if near > now + 50 else near + 100 if near <= now - 50 else near


def _parsed_date(
    session: ExpressionContext, text: str, date_format: str
) -> tuple[str, str, str] | None:
    """Return a date in the format of the option DateFormat, its fraction and its time zone.

    With the option StrictDate, a text in another format is refused.
    """
    fraction = zone = ""
    if _FRACTION_FORMAT.search(date_format):
        date_format = _FRACTION_FORMAT.sub("", date_format)
        if found := re.search(r"\.\d+(?!.*\.\d)", text, re.ASCII):
            text, fraction = text[: found.start()] + text[found.end() :], found[0]
    if wanted := _ZONE_FORMAT.search(date_format):
        date_format = _ZONE_FORMAT.sub("", date_format)
        if found := re.search(rf"([-+]\d{{2}}){wanted[1]}(\d{{2}})(?!.*[-+]\d\d)", text, re.ASCII):
            text, zone = text[: found.start()] + text[found.end() :], f"{found[1]}:{found[2]}"
    if date_format == "%s":
        if not _NUMBER.fullmatch(text):
            session.heard = f'Argument "{text}" isn\'t numeric in numeric eq (==)\n'
        return str(convert_unix_time([text, 1])), fraction, zone
    try:
        date, has_more = read_date(text, date_format)
    except DateFormatError:
        if is_true(session.option("StrictDate")):
            session.heard = "Invalid date/time (no year) using Time::Piece\n"
            return None
        return text, fraction, zone
    if has_more:
        session.heard = "Perhaps a format flag did not match the actual input?\n"
    # strftime does not fill up years of three digits everywhere
    shown = date.strftime(":%m:%d %H:%M:%S")
    return f"{date.year:04}{shown}", fraction, zone


def _iptc_time(values: list[ExternalValue]) -> ExternalValue:
    """Source: WriteIPTC.pl, sub IptcTime."""
    context, text = CURRENT_CONTEXT.get(), argument_text(values[0])
    found = _iptc_match(text)
    if found is None:
        context.heard = "Invalid time format (use HH:MM:SS[+/-HH:MM])\n"
        return None
    date, hour, _, minute, _, second, zone = found.groups()
    clock = [hour.zfill(2), minute, second]
    if numbers := re.search(r"([+-])(\d{1,2}):?(\d{2})", zone, re.ASCII):
        shown = f"{numbers[1]}{int(numbers[2]):02}{numbers[3]}"
    elif "z" in zone.lower():
        shown = "+0000"
    elif day := re.search(r"^(\d{4}):(\d{2}):(\d{2})\s*$", date, re.ASCII):
        shown = local_zone(int(day[1]), [day[2], day[3], *clock]).replace(":", "")
    else:
        shown = str(time_zone_string(time.localtime().tm_gmtoff / 60)).replace(":", "")
    return "".join(clock) + shown


def _iptc_match(text: str) -> re.Match[str] | None:
    """Return the parts of a time. There may be no second colon without the first one."""
    found = _IPTC_TIME.search(text)
    return found if found is not None and (found[3] or not found[5]) else None


def _png_date(context: ExpressionContext, text: str, _lookup: Lookup | None) -> str | None:
    """Source: PNG.pm, sub InversePNGDate."""
    found = _PNG_DATE.match(text)
    if found is None or not is_true(context.option("StrictDate")):
        return text
    year, month, day, hour, minute, second, zone = found.groups()
    numbers = package_variable("Image::ExifTool::PNG::monthNum")
    assert isinstance(numbers, dict)
    name = next((key for key, number in numbers.items() if number == str(int(month))), None)
    if name and (not zone or re.match(r"Z|[-+]\d{2}:?\d{2}", zone, re.ASCII)):
        zone = f" {zone.replace(':', '')}" if zone else ""
        return f"{day} {name} {year} {hour}{minute}{second or ''}{zone}"
    context.heard = f"{_DATE_HELP}\n"
    return None


def _event_time(context: ExpressionContext, text: str, _lookup: Lookup | None) -> str | None:
    """Return a date and time, or only a time. Source: DarwinCore.pm, %dateTimeInfo."""
    if found := inverse_date_time(context, text, allows_date=True):
        context.heard = None
        return found
    found = inverse_date_time(context, f"2000:01:01 {text}", allows_date=True)
    context.heard = None
    if found and " " in found:
        return found.rpartition(" ")[2]
    context.heard = "Invalid date/time or time-only value (use HH:MM:SS[.ss][+/-HH:MM|Z])"
    return None


def _track_duration(_context: ExpressionContext, text: str, _lookup: Lookup | None) -> float:
    """Return seconds for days, hours, minutes and seconds. Source: QuickTime.pm, tag gstd."""
    numbers = [float(number) for number in re.findall(r"\d+(?:\.\d+)?", text, re.ASCII)]
    days, hours, minutes, seconds = [*[0.0] * (_USUAL_PARTS - len(numbers)), *numbers][:4]
    total = ((days * 24 + hours) * 60 + minutes) * 60 + seconds
    return -total if text.startswith("-") else total


def _time_codes(_context: ExpressionContext, text: str, _lookup: Lookup | None) -> str:
    """Return the bytes of SMPTE time codes. Source: Exif.pm, tag TimeCodes."""
    codes = []
    for item in text.split():
        parts = item.split("T")
        while parts and not parts[-1]:
            # Perl drops what is empty at the end
            parts.pop()
        clock, date = parts[-1] if parts else "", parts[-2] if len(parts) > 1 else ""
        zone = _UNKNOWN_ZONE
        if found := re.search(r"([-+])(\d+):(\d+)$", clock, re.ASCII):
            clock = clock[: found.start()]
            zone = _time_code_zone(found[1], int(found[2]), int(found[3]))
        times = re.split(r"[:.]", clock)
        while times and not times[-1]:
            times.pop()
        times += ["00"] * (_USUAL_PARTS - len(times))
        end = ".00.00.00.00"
        if date not in {"", "0"}:
            days = [to_integer(number) for number in date.split("-")]
            if len(days) < 3:
                continue
            end = f".{days[2]:02}.{days[1]:02}.{days[0] % 100:02}.{zone:02x}"
            # both flags for the binary groups are set
            times[0] = f"{hexadecimal(times[0]) + 0xC0:02x}"
        codes.append(".".join(reversed(times[:_USUAL_PARTS])) + end)
    return " ".join(codes)


def _time_code_zone(sign: str, hours: int, minutes: int) -> int:
    """Return the number of a time zone in SMPTE 309M."""
    is_west = sign == "-"
    if minutes == 0:
        return hexadecimal(str(hours if is_west else 0x26 - hours))
    if minutes == 30:
        if is_west:
            zone = hours + 0x0A
            return zone + 0x0A if zone > 0x0F else zone
        zone = 0x3F - hours
        return zone - 0x0A if zone < 0x3A else zone
    if minutes == 45 and hours == 12 and not is_west:
        return 0x32
    return _UNKNOWN_ZONE


def _pdf_date(values: list[ExternalValue]) -> ExternalValue:
    """Return a date as PDF files have it. Source: WritePDF.pl, sub WritePDFValue."""
    text = re.sub(r"(:\d{2})\.\d*", r"\1", argument_text(values[1]), count=1, flags=re.ASCII)
    text = re.sub(r"([-+]\d{2}):(\d{2})", r"\1'\2'", text, count=1, flags=re.ASCII)
    text = "D:" + text.replace(" ", "").replace(":", "")
    if re.search(r"[\x00-\x08\x0a-\x1f\x7f\xff]", text):
        lines = (text[start : start + _PDF_LINE] for start in range(0, len(text), _PDF_LINE))
        return f"<{'\n'.join(line.encode('latin-1').hex() for line in lines)}>"
    return f"({re.sub(r'([()\\])', r'\\\1', text)})"


DATE_CONVERSIONS: dict[str, InverseConversion] = {
    "Image::ExifTool::DarwinCore::Main/EventEventTime/PrintConvInv": _event_time,
    "Image::ExifTool::DarwinCore::Main/HumanObservationEventTime/PrintConvInv": _event_time,
    "Image::ExifTool::DarwinCore::Main/MachineObservationEventTime/PrintConvInv": _event_time,
    # of the structures for these
    "DarwinCore Event/eventTime/PrintConvInv": _event_time,
    "Image::ExifTool::Exif::Main/51043/PrintConvInv": _time_codes,
    "Image::ExifTool::PNG::InversePNGDate": _png_date,
    "Image::ExifTool::QuickTime::ItemList/gstd/PrintConvInv": _track_duration,
}
# name: (function, minimum, maximum arguments)
DATE_FUNCTIONS: dict[str, tuple[WriteFunction, int, int]] = {
    "Image::ExifTool::IPTC::IptcTime": (_iptc_time, 1, 1),
    "Image::ExifTool::PDF::WritePDFValue": (_pdf_date, 3, 3),
    "InverseDateTime": (_inverse_date_time, 1, 3),
    "TimeNow": (_time_now, 0, 1),
}
