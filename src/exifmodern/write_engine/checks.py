"""Whether a value fits its tag. Tables name the check for their tags in CHECK_PROC."""

from __future__ import annotations

lazy import re

lazy from exifmodern.exiftool_compat.core import get_unix_time
lazy from exifmodern.exiftool_compat.types import perl_number
lazy from exifmodern.table_engine.charsets import recode_text
lazy from exifmodern.table_engine.numbers import (
    ValueFormatError,
    check_value,
    is_hexadecimal,
    is_integer,
)
lazy from exifmodern.write_engine.new_values import NewValues
lazy from exifmodern.write_engine.rules import WriteRule

_WITH_UNITS = re.compile(r"(.*)\((.*)\)")
_PDF_REAL = re.compile(r"[+-]?(?=\d|\.\d)\d*(\.\d*)?", re.ASCII)
_GUID_DIGITS = 32
# by the bits of a tag's number that tell its type
_CANON_RAW_FORMATS = {0x00: "int8u", 0x08: "string", 0x10: "int16u", 0x18: "int32u"}
_IPTC_FORMAT = re.compile(r"(string|digits|undef)\[?(\d+),?(\d*)\]?")


def check_exif(rule: WriteRule, value: str) -> str:
    """Source: WriteExif.pl, sub CheckExif."""
    number_format = rule.info.text("Format") or rule.text("Writable")
    number_format = number_format or rule.table.text("WRITABLE")
    if number_format in {"", "1"}:
        if rule.info.group(0) == "MakerNotes":
            return value
        raise ValueFormatError("No writable format")
    return check_value(value, number_format, rule.info.number("Count"))


def check_binary_data(rule: WriteRule, value: str) -> str:
    """Source: Writer.pl, sub CheckBinaryData."""
    number_format = rule.info.text("Format") or rule.info.table.text("FORMAT") or "int8u"
    number_format, _, count = number_format.partition("[")
    count = count.rstrip("]")
    # the count is not known yet if it depends on what is in the file
    return check_value(value, number_format, int(count) if count.isdigit() else -bool(count))


def check_iptc(values: NewValues, rule: WriteRule, value: str) -> str:
    """Source: WriteIPTC.pl, sub CheckIPTC."""
    number_format = rule.info.text("Format") or rule.info.table.text("FORMAT")
    if number_format.startswith("int"):
        return _iptc_number(value, int(number_format.removeprefix("int").rstrip("us")) // 8)
    found = _IPTC_FORMAT.match(number_format)
    if found is None:
        raise ValueFormatError(f"Bad IPTC Format ({number_format})")
    kind, shortest = found[1], int(found[2])
    longest = int(found[3] or 0) or shortest
    if kind == "digits":
        if not re.fullmatch(r"\d*\n?", value, re.ASCII):
            raise ValueFormatError("Non-numeric characters in value")
        value = value.zfill(shortest) if value else value
    if kind == "string":
        # it is cut when its character set is known
        return value
    is_lenient = values.option("IgnoreMinorErrors") not in {"", "0"}
    name = f"IPTC:{rule.info.name}"
    if len(value) < shortest:
        if not is_lenient:
            raise ValueFormatError(f"[Minor] String too short (minlen is {shortest})")
        values.check_warning = f"String too short for {name} (written anyway)"
    elif len(value) > longest and not is_lenient:
        values.check_warning = f"[Minor] {name} exceeds length limit (truncated)"
        value = value[:longest]
    return value


def _iptc_number(value: str, size: int) -> str:
    if size not in {1, 2, 4}:
        raise ValueFormatError(f"Can't write {size}-byte integer")
    if not is_integer(value):
        if not is_hexadecimal(value):
            raise ValueFormatError("Not an integer")
        value = str(int(value, 16))
    if int(value) >> size * 8:
        raise ValueFormatError(f"Value too large for {size}-byte format")
    return value


def check_canon_custom(value: str) -> str:
    """Source: CanonCustom.pm, sub CheckCanonCustom."""
    return check_value(value, "int8u", 0)


def check_canon_raw(values: NewValues, rule: WriteRule, value: str) -> str:
    """Source: WriteCanonRaw.pl, sub CheckCanonRaw."""
    info = rule.info
    if info.name in {"JpgFromRaw", "ThumbnailImage"}:
        if not value.startswith("\xff\xd8") and values.option("IgnoreMinorErrors") in {"", "0"}:
            raise ValueFormatError("[Minor] Not a valid image")
        return value
    number_format = info.text("Format")
    if not number_format and info.tag_id.isdigit():
        number_format = _CANON_RAW_FORMATS.get(int(info.tag_id) >> 8 & 0x38, "")
    return check_value(value, number_format, info.number("Count")) if number_format else value


def check_mie(values: NewValues, rule: WriteRule, value: str) -> str:
    """Source: MIE.pm, sub CheckMIE."""
    number_format = rule.text("Writable") or rule.table.text("WRITABLE")
    if number_format in {"", "0", "1"}:
        raise ValueFormatError("No writable format")
    count = rule.info.number("Count")
    allowed = rule.properties.get("Units")
    units = [str(unit) for unit in allowed] if isinstance(allowed, list) else []
    if units and (found := _WITH_UNITS.match(value)):
        unit = next((unit for unit in units if unit.lower() == found[2].lower()), None)
        if unit is None:
            raise ValueFormatError(f"Allowed units: ({'|'.join(units)})")
        return f"{check_value(found[1], number_format, count)}({unit})"
    if not number_format.startswith(("utf", "string", "undef")) and value.endswith(")"):
        raise ValueFormatError("Units not supported")
    charset = values.option("Charset") or "UTF8"
    if number_format == "string" and charset != "UTF8" and not value.isascii():
        value = recode_text(value, charset, "UTF8", "MM")
    return check_value(value, number_format, count)


def check_pdf(rule: WriteRule, value: str) -> str:
    """Source: WritePDF.pl, sub CheckPDF."""
    number_format = rule.text("Writable") or rule.table.text("WRITABLE")
    match number_format:
        case "" | "0":
            raise ValueFormatError("No writable format")
        case "string":
            pass
        case "date":
            if not re.match(r"\d{4}", value, re.ASCII):
                raise ValueFormatError("Bad date format")
        case "integer":
            if not is_integer(value):
                raise ValueFormatError("Not an integer")
        case "real":
            if not _PDF_REAL.fullmatch(value):
                raise ValueFormatError("Not a real number")
        case "boolean":
            is_false = value in {"", "0"} or value[0] in "fF"
            return "false" if is_false else "true"
        case "name":
            if "\0" in value:
                raise ValueFormatError("Invalid PDF name")
        case _:
            raise ValueFormatError(f"Invalid PDF format '{number_format}'")
    return value


def check_quicktime(rule: WriteRule, value: str) -> str:
    """Source: WriteQuickTime.pl, sub CheckQTValue."""
    number_format = (
        rule.info.text("Format") or rule.text("Writable") or rule.info.table.text("FORMAT")
    )
    if number_format in {"", "0"}:
        return value
    return check_value(value, number_format, rule.info.number("Count"))


def check_xtra(rule: WriteRule, value: str) -> str:
    """Source: Microsoft.pm, sub CheckXtra."""
    number_format = rule.text("Writable")
    if number_format in {"", "0"}:
        raise ValueFormatError("Unknown format")
    if number_format.startswith("int"):
        if not is_integer(value):
            raise ValueFormatError("Not an integer")
    elif number_format in {"date", "vt_filetime"}:
        if not perl_number(get_unix_time([value, 1])):
            raise ValueFormatError("Invalid format")
    elif number_format == "GUID" and len(value.replace("-", "")) != _GUID_DIGITS:
        raise ValueFormatError("Invalid format")
    return value
