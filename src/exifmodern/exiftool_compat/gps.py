"""GPS exact-helper compatibility adapters."""

from __future__ import annotations

lazy import re

lazy from exifmodern.exiftool_compat.types import (
    ExifToolCompatibilityError,
    ExifToolScalar,
    int_value,
    numeric_value,
    perl_truthy,
    string_value,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.sprintf import perl_sprintf

GPS_NUMERIC_RE = re.compile(r"([+-]?(?=\d|\.\d)\d*(?:\.\d*)?(?:[Ee][+-]\d+)?)")
GPS_COMBINED_COORDINATES_RE = re.compile(
    r"^(.*(?:N(?:orth)?|S(?:outh)?)),\s*(.*(?:E(?:ast)?|W(?:est)?))$",
    re.IGNORECASE,
)
GPS_NEGATIVE_REFERENCE_RE = re.compile(r"[^A-Z](S(outh)?|W(est)?)\s*$", re.IGNORECASE)


_MAX_LENGTH = 1000
_FORMAT_CODE = re.compile(r"%(?:%|[^%]*?[diouxXDOUeEfFgGcs])")


def gps_to_degrees(values: list[ExifToolScalar]) -> ExifToolScalar:
    if not 1 <= len(values) <= 3:
        raise ExifToolCompatibilityError(
            f"Image::ExifTool::GPS::ToDegrees expected 1 to 3 arguments, got {len(values)}."
        )
    value_text = string_value(values[0])
    if re.search(r"\b(inf|undef)\b", value_text):
        return ""
    coordinate = string_value(values[2]) if len(values) >= 3 and values[2] is not None else ""
    if coordinate in {"lat", "lon"}:
        combined = GPS_COMBINED_COORDINATES_RE.match(value_text)
        if combined is not None:
            value_text = combined.group(1) if coordinate == "lat" else combined.group(2)
    numeric_parts = [float(match) for match in GPS_NUMERIC_RE.findall(value_text)]
    if not numeric_parts:
        return ""
    degrees = numeric_parts[0]
    minutes = numeric_parts[1] if len(numeric_parts) >= 2 else 0.0
    seconds = numeric_parts[2] if len(numeric_parts) >= 3 else 0.0
    result = degrees + (minutes + seconds / 60) / 60
    do_sign = len(values) >= 2 and perl_truthy(values[1])
    if do_sign:
        if GPS_NEGATIVE_REFERENCE_RE.search(value_text):
            result = -result
    elif result < 0:
        result = -result
    return result


def gps_to_dms(values: list[ExifToolScalar], coordinate_format: str = "") -> ExifToolScalar:
    if not 2 <= len(values) <= 4:
        raise ExifToolCompatibilityError(
            f"Image::ExifTool::GPS::ToDMS expected 2 to 4 arguments, got {len(values)}."
        )
    value = values[1]
    value_text = string_value(value)
    do_print_conv = values[2] if len(values) >= 3 else None
    do_print_conv_text = string_value(do_print_conv) if do_print_conv is not None else ""
    reference = string_value(values[3]) if len(values) >= 4 and values[3] is not None else ""
    if len(value_text) == 0:
        if do_print_conv_text == "1":
            return value
        return None
    degrees_value = numeric_value(value)
    int_value(degrees_value)  # Refuses infinities, for which ExifTool prints "Inf deg NaN'".
    sign = ""
    minus = ""
    negative_unformatted = False
    if reference:
        if degrees_value < 0:
            degrees_value = -degrees_value
            reference = negative_gps_reference(reference)
            sign = "-"
            minus = "-"
        else:
            sign = "+"
        if do_print_conv_text != "2":
            reference = f" {reference}"
    else:
        if do_print_conv_text == "3":
            negative_unformatted = degrees_value < 0
            do_print_conv_text = ""
        degrees_value = abs(degrees_value)
    if do_print_conv_text:
        if do_print_conv_text == "1":
            template = gps_print_template(coordinate_format, reference, sign, minus)
        else:
            template = f"%d,%.8f{reference}"
        codes = [code for code in _FORMAT_CODE.findall(template) if code != "%%"][:3]
        coordinates = gps_dms_coordinates(degrees_value, len(codes), codes[-1] if codes else "")
        rendered = perl_sprintf(template, coordinates, _MAX_LENGTH)
        if do_print_conv_text == "2":
            rendered = trim_xmp_gps_dms(rendered, reference)
        return rendered
    coordinates = gps_dms_coordinates(degrees_value, 3, "")
    if negative_unformatted:
        coordinates = [-coordinate for coordinate in coordinates]
    return " ".join(string_value(coordinate) for coordinate in coordinates) + reference


def negative_gps_reference(reference: str) -> str:
    if reference == "N":
        return "S"
    if reference == "E":
        return "W"
    return reference


def gps_print_template(pattern: str, reference: str, sign: str, minus: str) -> str:
    """Return what to print. ``pattern`` is that of the -c option, or empty."""
    if not pattern:
        return "%d deg %d' %.2f\"" + reference
    if not reference:
        # without a direction there is no telling the sign
        return pattern.replace("%+", "%")
    if "%+" in pattern:
        return pattern.replace("%+", f"{sign}%")
    if "%-" in pattern:
        return pattern.replace("%-", f"{minus}%")
    return pattern + reference


def gps_dms_coordinates(degrees_value: float, count: int, last_code: str) -> list[float | int]:
    """Split a coordinate into ``count`` parts. ``last_code`` prints the last one, if it is given.

    Minutes and seconds that are rounded to 60 count for the part before them.
    """
    if count < 2:
        return [degrees_value]
    degrees = int(degrees_value)
    minutes = (degrees_value - degrees) * 60
    coordinates: list[float | int] = [degrees, minutes]
    if count > 2:
        coordinates = [degrees, int(minutes)]
        coordinates.append((degrees_value - degrees - int(minutes) / 60) * 3600)
    if last_code:
        coordinates[-1] = numeric_value(perl_sprintf(last_code, coordinates[-1:], _MAX_LENGTH))
    if coordinates[-1] >= 60:
        coordinates[-1] -= 60
        coordinates[-2] += 1
        if count > 2 and coordinates[-2] >= 60:
            coordinates[-2] -= 60
            coordinates[-3] += 1
    return coordinates


def trim_xmp_gps_dms(rendered: str, reference: str) -> str:
    if not reference:
        return re.sub(r"(\d)0+$", r"\1", rendered)
    escaped_reference = re.escape(reference)
    return re.sub(rf"(\d)0+{escaped_reference}$", rf"\1{reference}", rendered)
