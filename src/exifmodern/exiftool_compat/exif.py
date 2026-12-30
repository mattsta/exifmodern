"""EXIF exact-helper compatibility adapters."""

from __future__ import annotations

lazy from exifmodern.exiftool_compat.types import (
    ExifToolScalar,
    int_value,
    numeric_value,
)


def print_fraction(value: ExifToolScalar) -> ExifToolScalar:
    if value is None:
        return None
    int_value(value)  # Refuses infinities.
    adjusted = numeric_value(value) * 1.00001
    if adjusted == 0:
        return "0"
    if int(adjusted) / adjusted > 0.999:
        return f"{int(adjusted):+d}"
    if int(adjusted * 2) / (adjusted * 2) > 0.999:
        return f"{int(adjusted * 2):+d}/2"
    if int(adjusted * 3) / (adjusted * 3) > 0.999:
        return f"{int(adjusted * 3):+d}/3"
    return f"{adjusted:+.3g}"
