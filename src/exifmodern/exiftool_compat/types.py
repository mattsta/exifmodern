"""Shared scalar types and coercion helpers for ExifTool compatibility adapters."""

from __future__ import annotations

lazy import math
lazy import re

PERL_NUMBER_RE = re.compile(
    r"[ \t\n\r\f\v]*([+-]?(?:(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?|inf(?:inity)?|nan))",
    re.IGNORECASE | re.ASCII,
)

type ExifToolScalar = str | int | float | bool | None


class ExifToolCompatibilityError(ValueError):
    """Raised when an exact-name ExifTool helper receives invalid VM inputs."""


def perl_number(value: ExifToolScalar) -> int | float:
    """Convert to a number as Perl does: a leading number if there is one, else zero."""
    if value is None:
        return 0
    if isinstance(value, int | float):
        return int(value) if isinstance(value, bool) else value
    match = PERL_NUMBER_RE.match(value)
    if match is None:
        return 0
    text = match.group(1)
    return int(text) if text.lstrip("+-").isdigit() else float(text)


def numeric_value(value: ExifToolScalar) -> float:
    return float(perl_number(value))


def int_value(value: ExifToolScalar) -> int:
    number = perl_number(value)
    if isinstance(number, float) and not math.isfinite(number):
        raise ExifToolCompatibilityError(f"ExifTool helper needs a finite number, got {value!r}.")
    return int(number)


_LARGEST = 1 << 64


def string_value(value: ExifToolScalar) -> str:
    """Convert to a string as Perl does."""
    if value is None or value is False:
        return ""
    if value is True:
        return "1"
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Inf" if value > 0 else "-Inf"
        return f"{value:.15g}" if value else "0"
    if isinstance(value, int) and abs(value) >= _LARGEST:
        # larger numbers are floating-point ones in Perl
        return f"{float(value):.15g}"
    return str(value)


def byte_values(value: ExifToolScalar) -> list[int]:
    return [ord(character) & 0xFF for character in string_value(value)]


def perl_truthy(value: ExifToolScalar) -> bool:
    if value is None:
        return False
    if value is False:
        return False
    if value == 0:
        return False
    if value == "":
        return False
    return value != "0"
