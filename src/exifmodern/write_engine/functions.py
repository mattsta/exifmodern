"""Functions that expressions for writing call. They get text as Perl has it."""

from __future__ import annotations

lazy import grp
lazy import pwd
lazy import re
lazy from base64 import b64encode
lazy from collections.abc import Callable

lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.external_functions import (
    ExternalFunctionError,
    ExternalHashReference,
    ExternalScalarReference,
    ExternalValue,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import (
    to_integer,
    to_number,
)
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.charsets import recode_text
lazy from exifmodern.table_engine.expressions import CURRENT_CONTEXT, ExpressionContext
lazy from exifmodern.table_engine.numbers import decimal, integer, is_rational, rationalize
lazy from exifmodern.table_engine.perl_warnings import warning_for
lazy from exifmodern.table_engine.tables import Lookup, package_variable
lazy from exifmodern.write_engine.dates import DATE_CONVERSIONS, DATE_FUNCTIONS
lazy from exifmodern.write_engine.image_values import (
    iptc_digest,
    photoshop_thumbnail,
    sony_preview,
    track_matrix,
)
lazy from exifmodern.write_engine.lookups import key_for
lazy from exifmodern.write_engine.maker_functions import (
    MAKER_CONVERSIONS,
    MAKER_FUNCTIONS,
    lens_limits,
)

type WriteFunction = Callable[[list[ExternalValue]], ExternalValue]
# replaces a whole conversion. The lookup is there for its subroutine OTHER.
type InverseConversion = Callable[
    [ExpressionContext, str, Lookup | None], str | int | float | list[str] | None
]

_LINE = 45
_COMPONENTS = 4
_PACK_SIZES = {"C": 1, "c": 1, "S": 2, "L": 4}
_LENS_NUMBERS = 4
_SHORTEST_PROFILE = 24
_COLOR_SPACE = re.compile(
    "XYZ |Lab |Luv |YCbr|Yxy |RGB |GRAY|HSV |HLS |CMYK|CMY |[2-9A-F]CLR|nc..|\0{4}"
)


def argument_text(value: ExternalValue) -> str:
    """Return an argument of a function as Perl prints it."""
    if isinstance(value, ExternalScalarReference):
        return perl_string(value.value)
    if value is None or isinstance(value, (str, int, float)):
        return perl_string(value)
    raise ExternalFunctionError("Expected text")


def _session() -> ExpressionContext:
    return CURRENT_CONTEXT.get()


def is_true(value: ExternalValue) -> bool:
    """Whether Perl takes an argument for true."""
    return value not in {None, "", 0, "0"}


def _encode(values: list[ExternalValue]) -> ExternalValue:
    if len(values) == 1:
        return values[0]
    session = _session()
    order = argument_text(values[2]) if len(values) > 2 else ""
    source = str(session.option("Charset") or "UTF8")
    try:
        return recode_text(
            argument_text(values[0]),
            source,
            argument_text(values[1]),
            order or session.byte_order,
            session.warn,
        )
    except LookupError as error:
        session.warn(f"Unsupported character set ({error.args[0]})")
        return values[0]


def _check_image(values: list[ExternalValue]) -> ExternalValue:
    data = argument_text(values[0])
    if data and not data.startswith("\xff\xd8") and not _session().option("IgnoreMinorErrors"):
        return "[Minor] Not a valid image"
    return None


def _convert_file_name(values: list[ExternalValue]) -> ExternalValue:
    """The system has UTF-8. What the user calls files is changed where the arguments are read."""
    session = _session()
    if not session.option("CharsetFileName"):
        return values[0]
    target = str(session.option("Charset") or "UTF8")
    return recode_text(argument_text(values[0]), "UTF8", target, session.byte_order)


def _inverse_file_name(values: list[ExternalValue]) -> ExternalValue:
    charset = _session().option("CharsetFileName")
    name = _encode([values[0], "UTF8"]) if charset else values[0]
    return argument_text(name).replace("\\", "/")


def _user_number(values: list[ExternalValue]) -> ExternalValue:
    try:
        return pwd.getpwnam(argument_text(values[0])).pw_uid
    except KeyError:
        return None


def _group_number(values: list[ExternalValue]) -> ExternalValue:
    try:
        return grp.getgrnam(argument_text(values[0])).gr_gid
    except KeyError:
        return None


def _get_new_value(values: list[ExternalValue]) -> ExternalValue:
    look_up = _session().new_value_of
    return None if look_up is None else look_up(argument_text(values[0]))


def _encode_exif_text(values: list[ExternalValue]) -> ExternalValue:
    """Source: WriteExif.pl, sub EncodeExifText."""
    text = argument_text(values[1])
    if text.isascii():
        return f"ASCII\0\0\0{text}"
    order = argument_text(_get_new_value(["ExifUnicodeByteOrder"]))
    return f"UNICODE\0{argument_text(_encode([text, 'UTF16', order]))}"


def _pack_number(values: list[ExternalValue]) -> ExternalValue:
    """Source: ExifTool.pm, sub DoPackStd."""
    session, value = _session(), values[1]
    if warning := warning_for(["number", "pack", "", value], session.known_texts):
        session.heard = warning
    size = _PACK_SIZES[argument_text(values[0])]
    number = to_integer(value if isinstance(value, (int, float)) else argument_text(value))
    return integer(number, size, session.byte_order).decode("latin-1")


def _pack_fraction(values: list[ExternalValue]) -> ExternalValue:
    """Source: Writer.pl, sub SetRational64u."""
    session, text = _session(), argument_text(values[0])
    if text not in {"inf", "undef"} and not is_rational(text):
        warning = warning_for(["number", "numeric eq (==)", "$val", text], session.known_texts)
        session.heard = warning or session.heard
        text = perl_string(to_number(text))
    parts = rationalize(text, 0xFFFFFFFF)
    return b"".join(integer(part, 4, session.byte_order) for part in parts).decode("latin-1")


def _reverse_lookup(values: list[ExternalValue]) -> ExternalValue:
    """Source: Writer.pl, sub ReverseLookup."""
    names = values[1]
    if values[0] is None or not isinstance(names, ExternalHashReference):
        return None
    entries = {entry.key: argument_text(entry.value) for entry in names.entries}
    return key_for(argument_text(values[0]), entries)[0]


def _encode_base64(values: list[ExternalValue]) -> ExternalValue:
    """Source: WriteXMP.pl, sub EncodeBase64."""
    data = argument_text(values[0]).encode("latin-1")
    lines = [data[start : start + _LINE] for start in range(0, len(data), _LINE)]
    end = "" if len(values) > 1 and is_true(values[1]) else "\n"
    return "".join(b64encode(line).decode() + end for line in lines)


def _validate_profile(values: list[ExternalValue]) -> ExternalValue:
    """Source: ICC_Profile.pm, sub ValidateICC."""
    data = argument_text(values[0])
    if len(data) < _SHORTEST_PROFILE:
        return "Invalid ICC profile"
    classes = package_variable("Image::ExifTool::ICC_Profile::profileClass")
    assert isinstance(classes, dict)
    problem = "" if classes.get(data[12:16]) else "profile class"
    if not _COLOR_SPACE.search(data[16:20]):
        problem = "color space"
    if not _COLOR_SPACE.search(data[20:24]):
        problem = "connection space"
    return f"Invalid ICC profile (bad {problem})" if problem else None


def _evaluate_fraction(values: list[ExternalValue]) -> ExternalValue:
    return _calculated(argument_text(values[0]))


def _calculated(text: str) -> float | str | None:
    """Calculate a fraction such as "1/250", which is all that tables use Perl's eval for."""
    if octal := re.fullmatch(r"(0[0-7]+)\.([\d.]+)", text, re.ASCII):
        # after a number that begins with 0, a point puts texts together
        rest = _calculated(octal[2])
        return None if rest is None else f"{int(octal[1], 8)}{perl_string(rest)}"
    if re.fullmatch(r"\d+(?:\.\d+){2,}", text, re.ASCII):
        # to Perl, this is a version: a character for each number
        return "".join(chr(int(number)) for number in text.split("."))
    result = 0.0
    for index, part in enumerate(text.split("/")):
        if re.fullmatch(r"0[0-7]*", part):
            number = float(int(part, 8))
        elif re.fullmatch(r"[1-9]\d*(?:\.\d*)?|0?\.\d+", part, re.ASCII):
            number = float(part)
        else:
            return None
        if index and not number:
            return None
        result = result / number if index else number
    return result


def hexadecimal(text: str) -> int:
    """Return the number that Perl's hex makes of the digits at the start of a text."""
    found = re.match(r"(?:0?x)?([\da-f]*)", text, re.ASCII | re.IGNORECASE)
    return int(found[1], 16) if found is not None and found[1] else 0


def _lens_info(_context: ExpressionContext, text: str, _lookup: Lookup | None) -> str:
    """Source: Exif.pm, sub ConvertLensInfo."""
    limits = lens_limits(text, r"\d+(?:\.\d+)?|\?")
    return text if limits is None else " ".join(limits).replace("?", "undef")


def _lens_fractions(_context: ExpressionContext, text: str, _lookup: Lookup | None) -> str:
    """Return the four numbers of a lens as fractions. Source: XMP.pm, tag LensInfo."""
    fractions = _fractions(text)
    return text if fractions is None else " ".join(fractions)


def _lens_fraction_list(
    _context: ExpressionContext, text: str, _lookup: Lookup | None
) -> list[str] | str:
    """Source: XMP.pm, tag LensSpecification."""
    return _fractions(text) or text


def _fractions(text: str) -> list[str] | None:
    numbers = [decimal(number) or number for number in text.split()]
    known = {"inf": "1/0", "undef": "0/0"}
    if len(numbers) != _LENS_NUMBERS or any(
        number not in known and decimal(number) is None for number in numbers
    ):
        return None
    return [known.get(number) or "/".join(map(str, rationalize(number))) for number in numbers]


def _data_mining_rules(context: ExpressionContext, text: str, _lookup: Lookup | None) -> str | None:
    """Return the number of pairs, and a number for each word. Source: Exif.pm, LearningOptOutIn."""
    uses, states = (
        {key: str(name) for key, name in names.items()}
        for variable in ("use", "ind")
        if isinstance(names := package_variable(f"Image::ExifTool::Exif::{variable}"), dict)
    )
    parts = re.split("; ?", text)
    while parts and not parts[-1]:
        parts.pop()
    numbers = []
    for index, part in enumerate(parts):
        key, is_ambiguous = key_for(part, states if index % 2 else uses)
        if key is None:
            reason = "multiple" if is_ambiguous else "no"
            context.heard = f'Can\'t convert "{part}" ({reason} matches)'
            return None
        numbers.append(key)
    return " ".join([str(len(numbers) // 2), *numbers])


def _components(_context: ExpressionContext, text: str, lookup: Lookup | None) -> str | None:
    """Return the numbers for the names of color components. Source: Exif.pm, tag 0x9101."""
    keys = {} if lookup is None else {name.lower(): key for key, name in lookup.entries.items()}
    names = re.split(r",?\s+", text, flags=re.ASCII)
    while names and not names[-1]:
        names.pop()
    if len(names) == 1:
        names = re.findall("Y|Cb|Cr|R|G|B", names[0])
    numbers = [number for name in names if (number := keys.get(name.lower())) is not None]
    if len(numbers) < len(names):
        return None
    return ", ".join(numbers + ["0"] * (_COMPONENTS - len(numbers)))


# subroutines and expressions of tables that the VM cannot run. Those without a name of their own
# are named after the table, the tag and the property that they are for.
WRITE_CONVERSIONS: dict[str, InverseConversion] = {
    "Image::ExifTool::Exif::ConvertLensInfo": _lens_info,
    "Image::ExifTool::Exif::Main/37511/PrintConvInv": _data_mining_rules,
    "Image::ExifTool::Photoshop::Main/1033/ValueConvInv": photoshop_thumbnail,
    "Image::ExifTool::Photoshop::Main/1036/ValueConvInv": photoshop_thumbnail,
    "Image::ExifTool::Photoshop::Main/1061/ValueConvInv": iptc_digest,
    "Image::ExifTool::Sony::Main/8193/ValueConvInv": sony_preview,
    "Image::ExifTool::Exif::Main/37121/PrintConv/OTHER": _components,
    "Image::ExifTool::QuickTime::GetMatrixStructure": track_matrix,
    "Image::ExifTool::XMP::aux/LensInfo/ValueConvInv": _lens_fractions,
    "Image::ExifTool::XMP::exifEX/LensSpecification/ValueConvInv": _lens_fraction_list,
    **DATE_CONVERSIONS,
    **MAKER_CONVERSIONS,
}
# name: (function, minimum, maximum arguments)
WRITE_FUNCTIONS: dict[str, tuple[WriteFunction, int, int]] = {
    "CheckImage": (_check_image, 1, 1),
    "ConvertFileName": (_convert_file_name, 1, 1),
    "Encode": (_encode, 1, 3),
    "Image::ExifTool::Exif::EncodeExifText": (_encode_exif_text, 2, 2),
    "Image::ExifTool::ICC_Profile::ValidateICC": (_validate_profile, 1, 1),
    "Image::ExifTool::XMP::EncodeBase64": (_encode_base64, 1, 2),
    "GetNewValue": (_get_new_value, 1, 1),
    "InverseFileName": (_inverse_file_name, 1, 1),
    "DoPackStd": (_pack_number, 2, 4),
    "ReverseLookup": (_reverse_lookup, 2, 2),
    "SetRational64u": (_pack_fraction, 1, 3),
    "eval": (_evaluate_fraction, 1, 1),
    "getgrnam": (_group_number, 1, 1),
    "getpwnam": (_user_number, 1, 1),
    **DATE_FUNCTIONS,
    **MAKER_FUNCTIONS,
}
