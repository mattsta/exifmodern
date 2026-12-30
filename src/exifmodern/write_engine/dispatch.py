"""Find our function for the one that a table names in CHECK_PROC."""

from __future__ import annotations

lazy from exifmodern.table_engine.numbers import ValueFormatError
lazy from exifmodern.write_engine.checks import (
    check_binary_data,
    check_canon_custom,
    check_canon_raw,
    check_exif,
    check_iptc,
    check_mie,
    check_pdf,
    check_quicktime,
    check_xtra,
)
lazy from exifmodern.write_engine.conversions import ConversionError, NewItem, ValueKind
lazy from exifmodern.write_engine.new_values import NewValues
lazy from exifmodern.write_engine.rules import WriteRule
lazy from exifmodern.write_engine.structures import check_structure
lazy from exifmodern.write_engine.xmp_values import check_plain_xmp

_PREFIX = "Image::ExifTool::"


def checked_value(values: NewValues, rule: WriteRule, value: NewItem, kind: ValueKind) -> NewItem:
    """Return a value as its tag can have it, or raise ``ConversionError``."""
    if isinstance(value, list):
        # each item is a structure, or a text that has one
        return [checked_value(values, rule, item, kind) for item in value]
    name = rule.table.text("CHECK_PROC").removeprefix(_PREFIX)
    try:
        match name:
            case "":
                return value
            case "CheckBinaryData":
                return check_binary_data(rule, _text(value))
            case "Exif::CheckExif":
                return check_exif(rule, _text(value))
            case "IPTC::CheckIPTC":
                return check_iptc(values, rule, _text(value))
            case "XMP::CheckXMP":
                if rule.has("Struct"):
                    return check_structure(values, rule, value, kind)
                return check_plain_xmp(values, rule, _text(value), kind)
            case "MIE::CheckMIE":
                return check_mie(values, rule, _text(value))
            case "QuickTime::CheckQTValue":
                return check_quicktime(rule, _text(value))
            case "PDF::CheckPDF":
                return check_pdf(rule, _text(value))
            case "Microsoft::CheckXtra":
                return check_xtra(rule, _text(value))
            case "CanonCustom::CheckCanonCustom":
                return check_canon_custom(_text(value))
            case "Canon::VignettingCorr/CHECK_PROC" | "Canon::VignettingCorrUnknown/CHECK_PROC":
                # how many numbers there can be is only known when the file is written
                return value
            case "CanonRaw::CheckCanonRaw":
                return check_canon_raw(values, rule, _text(value))
    except ValueFormatError as error:
        raise ConversionError(f"{error} for ") from error
    raise ConversionError(f"{name} is not there to check ")


def _text(value: NewItem) -> str:
    if not isinstance(value, str):
        raise ValueFormatError("Not a text")
    return value
