"""Functions of ExifTool that only the code of users calls, from their configuration files."""

from __future__ import annotations

lazy import time

lazy from exifmodern.exiftool_compat.core import time_zone_string
lazy from exifmodern.table_engine.tables import file_type_tables

_DAYS = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)


def file_type_description(name: str) -> str:
    """Return what a type of files is, or its name if that is not known.

    Source: ExifTool.pm, sub GetFileType with a true second argument.
    """
    lookup = file_type_tables()["lookup"]
    assert isinstance(lookup, dict)
    extension = name.rpartition(".")[2] if "." in name else name
    found = lookup.get(extension.upper())
    while isinstance(found, str):
        found = lookup.get(found)
    return str(found[1]) if isinstance(found, list) and len(found) > 1 else name


def days_in_month(month: int, year: int) -> int:
    """Return the number of days. Source: Shift.pl, sub DaysInMonth."""
    year, month = year + (month - 1) // 12, (month - 1) % 12 + 1
    is_leap = not year % 4 and (year % 100 != 0 or not year % 400)
    return 29 if month == 2 and is_leap else _DAYS[month - 1]


def time_now() -> str:
    """Return the time in the zone of this computer. Source: Writer.pl, sub TimeNow."""
    now = time.localtime()
    zone = time_zone_string(now.tm_gmtoff / 60)
    return f"{time.strftime('%Y:%m:%d %H:%M:%S', now)}{zone}"
