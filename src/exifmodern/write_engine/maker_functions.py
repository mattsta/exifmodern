"""What expressions for writing call for the tags of camera makers, and conversions for them.

Each function names its source, relative to lib/Image/ExifTool of ExifTool. Values are text as Perl
has it.
"""

from __future__ import annotations

lazy import re

lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.external_functions import (
    ExternalFunctionError,
    ExternalHashReference,
    ExternalValue,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer
lazy from exifmodern.table_engine.expressions import ExpressionContext
lazy from exifmodern.table_engine.numbers import is_integer
lazy from exifmodern.table_engine.tables import Lookup, package_variable
lazy from exifmodern.write_engine.functions import InverseConversion, WriteFunction, argument_text
lazy from exifmodern.write_engine.lookups import key_for

_CANON_ISO = {
    "0": "n/a",
    "14": "Auto High",
    "15": "Auto",
    "16": "50",
    "17": "100",
    "18": "200",
    "19": "400",
    "20": "800",
}
_FEWEST_CURVE_NUMBERS, _MOST_CURVE_NUMBERS = 4, 20
_PENTAX_FILTER_NUMBERS = 17
_RETOUCH_STEPS = 10


# --- Canon -----------------------------------------------------------------------------------


def _camera_iso(values: list[ExternalValue]) -> ExternalValue:
    """Source: Canon.pm, sub CameraISO, for both ways."""
    text = argument_text(values[0])
    if len(values) > 1 and argument_text(values[1]) not in {"", "0"}:
        key, _ = key_for(text, _CANON_ISO)
        if key is None and is_integer(text):
            return (int(text) & 0x3FFF) | 0x4000
        return key
    number = to_integer(text)
    if number == 0x7FFF:
        return None
    return number & 0x3FFF if number & 0x4000 else _CANON_ISO.get(text) or f"Unknown ({text})"


def _curve_points(values: list[ExternalValue]) -> ExternalValue:
    """Source: CanonVRD.pm, sub ToneCurvePrintInv."""
    pairs = re.findall(r"\((\d+),(\d+)\)", argument_text(values[0]), re.ASCII)
    numbers = [number for pair in pairs for number in pair]
    if not _FEWEST_CURVE_NUMBERS <= len(numbers) <= _MOST_CURVE_NUMBERS:
        return None
    unused = ["0"] * (_MOST_CURVE_NUMBERS - len(numbers))
    return " ".join([str(len(pairs)), *numbers, *unused])


# --- Nikon -----------------------------------------------------------------------------------


def _af_points(values: list[ExternalValue]) -> ExternalValue:
    """Return the bits for names such as "A1,B12". Source: Nikon.pm, sub PrintAFPointsInv."""
    names = values[1]
    if isinstance(names, ExternalHashReference):
        bits = {argument_text(entry.value): int(entry.key) - 1 for entry in names.entries}
    elif isinstance(names, tuple):
        bits = {argument_text(name): bit for bit, name in enumerate(names)}
    else:
        raise ExternalFunctionError("Expected the names of the points")
    data = bytearray((len(bits) + 7) // 8)
    for name in re.findall(r"[A-Za-z]\d+", argument_text(values[0]), re.ASCII):
        bit = bits.get(name.upper())
        if bit is not None and bit // 8 < len(data):
            data[bit // 8] |= 1 << bit % 8
    return data.hex(" ")


def _retouch_history(context: ExpressionContext, text: str, _lookup: Lookup | None) -> str:
    """Fill up the steps that are not there. In Perl, m//g only tells whether there is one."""
    has_more = re.search(r" \d", text, re.ASCII) is not None
    return text + " 0" * (_RETOUCH_STEPS - 1 - has_more)


def _picture_control(_values: list[ExternalValue]) -> ExternalValue:
    raise ExternalFunctionError("Undefined subroutine &Image::ExifTool::Nikon::PrintPCInv2 called")


# --- Pentax ----------------------------------------------------------------------------------


def _digital_filter(context: ExpressionContext, text: str, lookup: Lookup | None) -> str | None:
    """Source: Pentax.pm, sub PrintFilter."""
    settings = package_variable("Image::ExifTool::Pentax::filterSettings")
    assert isinstance(settings, dict) and lookup is not None
    names = {key: str(setting[0]) for key, setting in settings.items() if isinstance(setting, list)}
    parts = re.split(r",\s*", text, flags=re.ASCII)
    kind, _ = key_for(parts[0], lookup.entries)
    if kind is None or not text:
        return None
    numbers = [kind]
    while parts and not parts[-1]:
        parts.pop()
    for part in parts[1:]:
        found = re.fullmatch(r"(.*)=(.*)\n?", part)
        if found is None:
            return None
        key, _ = key_for(found[1], names)
        if key is None:
            return None
        setting = settings.get(key)
        styles = setting[1] if isinstance(setting, list) else None
        value: str | None = found[2]
        if isinstance(styles, dict):
            value, _ = key_for(found[2], {number: str(name) for number, name in styles.items()})
        elif not is_integer(found[2]):
            value = None
        if value is None:
            return None
        numbers += [key, value]
    return " ".join(numbers + ["0"] * (_PENTAX_FILTER_NUMBERS - len(numbers)))


# --- Sony ------------------------------------------------------------------------------------

# the bits for each word in the name of a lens. Source: Sony.pm, @lensFeatures
_LENS_FEATURES = {
    "PZ": 0x4000,
    "DT": 0x0100,
    "FE": 0x0200,
    "E": 0x0300,
    "STF": 0x0020,
    "Reflex": 0x0040,
    "Macro": 0x0060,
    "Fisheye": 0x0080,
    "ZA": 0x0004,
    "G": 0x0008,
    "SSM": 0x0001,
    "SAM": 0x0002,
    "OSS": 0x8000,
    "LE": 0x2000,
    "II": 0x0800,
}


def _lens_specification(
    context: ExpressionContext, text: str, _lookup: Lookup | None
) -> str | None:
    """Source: Sony.pm, sub PrintInvLensSpec."""
    return _lens_numbers(text, has_only_features=False)


def _lens_features(values: list[ExternalValue]) -> ExternalValue:
    has_only_features = len(values) > 2 and argument_text(values[2]) not in {"", "0"}
    return _lens_numbers(argument_text(values[0]), has_only_features=has_only_features)


def _lens_numbers(text: str, *, has_only_features: bool) -> str | None:
    if unknown := re.search(r"Unknown \((.*)\)", text, re.IGNORECASE):
        return unknown[1]
    lens = ""
    if not has_only_features:
        limits = lens_limits(text)
        if limits is None or limits[0] == "0":
            return None
        # a second number that is the same is not repeated
        short, long, wide, narrow = limits
        long = "0" if float(long) == float(short) else long
        narrow = "0" if float(narrow) == float(wide) else narrow
        lens = f" {short} {long} {wide} {narrow}"
    bits = 0
    for name, flags in _LENS_FEATURES.items():
        if re.search(rf"\b{name}\b", text, re.IGNORECASE | re.ASCII):
            bits |= flags
    return f"{bits >> 8:02x}{lens} {bits & 0xFF:02x}"


def lens_limits(text: str, number: str = r"\d+(?:\.\d+)?") -> tuple[str, str, str, str] | None:
    """Return the focal lengths and apertures in the name of a lens.

    Source: Exif.pm, sub GetLensInfo.
    """
    span = f"({number})(?:-({number}))?"
    found = re.search(rf"{span}\s*mm.*?(?:[fF]/?\s*){span}", text, re.ASCII)
    if found is None:
        return None
    short, long, wide, narrow = found.groups()
    return short, _second(long, short), wide, _second(narrow, wide)


def _second(number: str | None, first: str) -> str:
    return first if number is None or number == "0" else number


# --- PLUS ------------------------------------------------------------------------------------


def _media_summary_code(
    context: ExpressionContext, text: str, _lookup: Lookup | None
) -> str | None:
    """Source: PLUS.pm, %mediaMatrix and sub ValidateMediaSummary."""
    text = re.sub(r"\(.*?\)", "", _upper(text), flags=re.DOTALL)
    text = re.sub(
        r"\A\s*?PLUS\s+(V[0-9]+)\s+(U[0-9]+)\s*;", r"|PLUS|\1|\2|", text, count=1, flags=re.ASCII
    )
    text = re.sub(r"[^0-9A-Z|]", "", text.replace(";", "|"))
    parts = (text if text.endswith("|") else f"{text}|").split("|")
    while parts and not parts[-1]:
        parts.pop()
    context.heard = None
    if (problem := _media_problem(context, parts)) is not None:
        context.heard = f"{problem}\n"
        return None
    return "|".join(parts) + "|"


def _media_problem(context: ExpressionContext, parts: list[str]) -> str | None:
    """Correct the numbers of usages and their items, or return what cannot be corrected."""
    if len(parts) < 4 or parts[0]:
        return "Not a valid Media Summary Code"
    if parts[1] != "PLUS":
        return "Unrecognized Media Usage standard"
    if not re.match(r"V\d", parts[2], re.ASCII):
        context.heard = "Unrecognized Media Usage version\n"
    count = re.match(r"U(\d+)", parts[3], re.ASCII)
    if count is None:
        return "Invalid Media Usage count"
    if int(count[1]) != len(parts) - 4:
        context.heard = "Fixed incorrect number of Media Usages\n"
        parts[3] = f"U{len(parts) - 4:03}"
    for number, usage in enumerate(parts[4:], 1):
        letters = re.match(r"1I([A-Z])([A-Z])", usage)
        if letters is None:
            return f"Missing Media Usage {number} item count"
        if len(usage) % 4:
            return f"Incorrect Media Usage {number} length"
        items = (ord(letters[1]) - 65) * 26 + ord(letters[2]) - 65 + 1
        if len(usage) != 4 * (items + 1):
            items = len(usage) // 4 - 1
            context.heard = f"Fixed incorrect Media Usage {number} item count\n"
            first, second = divmod(items - 1, 26)
            parts[number + 3] = f"1I{chr(65 + first)}{chr(65 + second)}{usage[4:]}"
        for item in re.findall(".{4}", usage[4:]):
            if not re.fullmatch(r"\d[A-Z]{3}", item, re.ASCII):
                return f'Invalid item "{item}" for Media Usage {number}'
    return None


def _upper(text: str) -> str:
    """Return text with capital letters. Perl leaves bytes above ASCII as they are."""
    return text.encode("latin-1").upper().decode("latin-1")


MAKER_CONVERSIONS: dict[str, InverseConversion] = {
    "Image::ExifTool::Nikon::Main/158/ValueConvInv": _retouch_history,
    "Image::ExifTool::PLUS::XMP/MediaSummaryCode/PrintConv/OTHER": _media_summary_code,
    "Image::ExifTool::Pentax::PrintFilter": _digital_filter,
    "Image::ExifTool::Sony::PrintInvLensSpec": _lens_specification,
}
# name: (function, minimum, maximum arguments)
MAKER_FUNCTIONS: dict[str, tuple[WriteFunction, int, int]] = {
    "Image::ExifTool::Canon::CameraISO": (_camera_iso, 1, 2),
    "Image::ExifTool::CanonVRD::ToneCurvePrintInv": (_curve_points, 1, 1),
    "Image::ExifTool::Nikon::PrintAFPointsInv": (_af_points, 2, 2),
    # tables call it, but it is not in ExifTool
    "Image::ExifTool::Nikon::PrintPCInv2": (_picture_control, 2, 2),
    "Image::ExifTool::Sony::PrintInvLensSpec": (_lens_features, 1, 3),
}
