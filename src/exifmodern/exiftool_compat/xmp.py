"""XMP exact-helper compatibility adapters."""

from __future__ import annotations

lazy import re

lazy from exifmodern.exiftool_compat.types import (
    ExifToolCompatibilityError,
    ExifToolScalar,
    perl_truthy,
    string_value,
)

XMP_STANDARD_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}:\d{2})(:\d{2})?\s*(\S*)$")
XMP_PARTIAL_DATE_RE = re.compile(r"^(\d{4})(-\d{2}){0,2}")


def convert_xmp_date(values: list[ExifToolScalar]) -> ExifToolScalar:
    if not 1 <= len(values) <= 2:
        raise ExifToolCompatibilityError(
            f"Image::ExifTool::XMP::ConvertXMPDate expected 1 to 2 arguments, got {len(values)}."
        )
    value = values[0]
    text = string_value(value)
    standard_date = XMP_STANDARD_DATE_RE.match(text)
    if standard_date is not None:
        seconds = standard_date.group(5) or ""
        timezone = standard_date.group(6)
        return (
            f"{standard_date.group(1)}:{standard_date.group(2)}:{standard_date.group(3)} "
            f"{standard_date.group(4)}{seconds}{timezone}"
        )
    unsure = len(values) >= 2 and perl_truthy(values[1])
    if not unsure and XMP_PARTIAL_DATE_RE.match(text):
        return text.replace("-", ":")
    return value
