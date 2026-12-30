"""Whether a value fits an XMP tag. Source: lib/Image/ExifTool/WriteXMP.pl, sub CheckXMP."""

from __future__ import annotations

lazy import re

lazy from exifmodern.table_engine.charsets import recode_text
lazy from exifmodern.table_engine.numbers import (
    ValueFormatError,
    decimal,
    is_hexadecimal,
    is_integer,
    is_rational,
    rationalize,
)
lazy from exifmodern.write_engine.conversions import ValueKind
lazy from exifmodern.write_engine.new_values import NewValues
lazy from exifmodern.write_engine.rules import WriteRule

_TIME = r"(\d{2}:\d{2}(?::\d{2}(?:\.\d*)?)?)"
_DATE_TIMES = (
    re.compile(rf"(\d{{4}}):(\d{{2}}):(\d{{2}}) {_TIME}(.*)", re.ASCII),
    re.compile(rf"(\d{{4}})-(\d{{2}})-(\d{{2}})T{_TIME}(.*)", re.ASCII),
)
_DATE = re.compile(r"\s*\d{4}(:\d{2}){0,2}\s*", re.ASCII)
_ONLY_TIME = re.compile(rf"\s*{_TIME}(.*)\s*", re.ASCII)
_ZONE = re.compile(r"Z|[+-]\d{2}:\d{2}", re.ASCII)
_NOT_IN_XML = dict.fromkeys((*range(9), 0x0B, 0x0C, *range(0x0E, 0x20)), ".")
_UTF8 = re.compile(
    rb"[\xc2-\xdf][\x80-\xbf]|\xe0[\xa0-\xbf][\x80-\xbf]|[\xe1-\xec\xee][\x80-\xbf]{2}"
    rb"|\xed[\x80-\x9f][\x80-\xbf]|\xef(?!\xbf[\xbe\xbf])[\x80-\xbf]{2}"
    rb"|\xf0[\x90-\xbf][\x80-\xbf]{2}|[\xf1-\xf3][\x80-\xbf]{3}|\xf4[\x80-\x8f][\x80-\xbf]{2}"
    rb"|([\x80-\xff])"
)
_PACKET_START = re.compile(r"\0*<\0*\?\0*x\0*p\0*a\0*c\0*k\0*e\0*t")
_PACKET_END = re.compile(r"""(e\0*n\0*d\0*=\0*['"]\0*)([rw])(\0*['"]\0*\?\0*>)""")
_PACKET_END_SIZE = 32
PACKET_OPEN = "<?xpacket begin='\xef\xbb\xbf' id='W5M0MpCehiHzreSzNTczkc9d'?>\n"
PACKET_CLOSE = "<?xpacket end='{mode}'?>"
_LARGEST = 0xFFFFFFFF


def check_plain_xmp(values: NewValues, rule: WriteRule, value: str, kind: ValueKind) -> str:
    """Return a value that is not a structure as it can be written."""
    number_format = rule.text("Writable")
    match number_format:
        case "" | "0" | "string" | "lang-alt":
            return _text(values, value)
        case "rational" | "real":
            is_rational_tag = number_format == "rational"
            number = decimal(value)
            if number is None:
                is_special = value in {"inf", "undef"} or is_rational(value)
                if not is_rational_tag or not is_special:
                    raise ValueFormatError("Not a floating point number")
                number = value
            if not is_rational_tag:
                return number
            if is_rational(number):
                return number.strip().removeprefix("+")
            return "/".join(map(str, rationalize(number, _LARGEST)))
        case "integer":
            if is_integer(value):
                return value
            if is_hexadecimal(value):
                return str(int(value, 16))
            raise ValueFormatError("Not an integer")
        case "date":
            if date := xmp_date(value):
                return date
            raise ValueFormatError("Invalid date/time (use YYYY:mm:dd HH:MM:SS[.ss][+/-HH:MM|Z])")
        case "boolean":
            is_false = value in {"", "0"} or re.search("false|^no$", value, re.IGNORECASE)
            # those in lower case stay if they are not what is printed
            if kind != "PrintConv" and value == ("false" if is_false else "true"):
                return value
            return "False" if is_false else "True"
        case "1":
            if packet := valid_packet(value):
                return packet
            raise ValueFormatError("Invalid XMP data")
    raise ValueFormatError(f"Unknown XMP format: {number_format}")


def _text(values: NewValues, value: str) -> str:
    charset = values.option("Charset") or "UTF8"
    if charset != "UTF8":
        return value if value.isascii() else recode_text(value, charset, "UTF8", "MM")
    value = value.translate(_NOT_IN_XML)
    fixed = fix_utf8(value)
    if fixed != value:
        values.warn_once("Malformed UTF-8 character(s)")
    return fixed


def fix_utf8(text: str, instead: str = "?") -> str:
    """Replace bytes that are not UTF-8. Source: XMP.pm, sub FixUTF8."""
    if text.isascii():
        return text
    data = text.encode("latin-1")
    other = instead.encode("latin-1")
    return _UTF8.sub(lambda found: other if found[1] else found[0], data).decode("latin-1")


def xmp_date(text: str) -> str | None:
    """Return a date as XMP has it, or ``None`` if it is none. Source: sub FormatXMPDate."""
    if found := _DATE_TIMES[0].search(text) or _DATE_TIMES[1].search(text):
        date, zone = f"{found[1]}-{found[2]}-{found[3]}T{found[4]}", found[5]
    elif _DATE.fullmatch(text):
        return text.replace(":", "-")
    elif found := _ONLY_TIME.match(text):
        date, zone = found[1], found[2]
    else:
        return None
    if zone and zone != "0" and not _ZONE.fullmatch(zone.removesuffix("\n")):
        return None
    return date + (zone if zone != "0" else "")


def valid_packet(text: str, mode: str = "w") -> str:
    """Return an XMP packet with its start and end, or an empty string if it is none.

    ``mode`` is what the packet says of changes: "w" or "r". Source: sub ValidateXMP.
    """
    text = re.sub(r"^\s*<!--.*?-->\s*", "", text, count=1, flags=re.DOTALL)
    if not _PACKET_START.match(text):
        if not re.match(r"<x(mp)?:x[ma]pmeta", text):
            return ""
        text = PACKET_OPEN + text + PACKET_CLOSE.format(mode="w")
    start, end = text[:-_PACKET_END_SIZE], text[-_PACKET_END_SIZE:]
    changed, count = _PACKET_END.subn(rf"\g<1>{mode}\g<3>", end, count=1)
    return start + changed if count else ""
