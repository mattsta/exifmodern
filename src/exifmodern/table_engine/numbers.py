"""Turn values, which are text, into the bytes of a number format.

Source: lib/Image/ExifTool/Writer.pl, subs Rationalize, WriteValue and CheckValue. Text has a
character for each byte, as Perl has it.
"""

from __future__ import annotations

lazy import re
lazy import struct

lazy from exifmodern.table_engine.values import ByteOrder

# in Perl, a line end may follow
_INTEGER = re.compile(r"[+-]?\d+\n?", re.ASCII)
_HEXADECIMAL = re.compile(r"(?:0x)?[0-9a-f]{1,8}\n?", re.ASCII | re.IGNORECASE)
_RATIONAL = re.compile(r"\+?(-?\d+)/(\d+)\n?", re.ASCII)
_FLOAT = re.compile(r"[+-]?(?=\d|\.\d)\d*(?:\.\d*)?(?:[Ee][+-]?\d+)?\n?", re.ASCII)
_NOT_NUMBERS = frozenset({"inf", "undef"})
_SMALL_ERROR = 1e-8
# a value that marks pointers to be corrected later
_PLACEHOLDER = 0xFEEDFEED

_RANGES = {
    "int8u": (0, 0xFF),
    "int8s": (-0x80, 0x7F),
    "int16u": (0, 0xFFFF),
    "int16uRev": (0, 0xFFFF),
    "int16s": (-0x8000, 0x7FFF),
    "int32u": (0, 0xFFFFFFFF),
    "int32s": (-0x80000000, 0x7FFFFFFF),
    "int64u": (0, 0xFFFFFFFFFFFFFFFF),
    "int64s": (-0x8000000000000000, 0x7FFFFFFFFFFFFFFF),
}
_SIZES = {**{name: int(name[3:].rstrip("suRev")) // 8 for name in _RANGES}, "ifd": 4}
# the numbers of bytes in half of it, and the largest numerator and denominator
_RATIONALS = {
    "rational32u": (2, 0xFFFF),
    "rational32s": (2, 0x7FFF),
    "rational64u": (4, 0xFFFFFFFF),
    "rational64s": (4, 0x7FFFFFFF),
}
_FIXED = {"fixed16u": 2, "fixed16s": 2, "fixed32u": 4, "fixed32s": 4}
_FLOATS = {"float": "f", "double": "d"}


class ValueFormatError(ValueError):
    """A value does not fit in its format. The text says why, as ExifTool does."""


def is_integer(text: str) -> bool:
    return _INTEGER.fullmatch(text) is not None


def is_hexadecimal(text: str) -> bool:
    return _HEXADECIMAL.fullmatch(text) is not None


def is_rational(text: str) -> bool:
    return _RATIONAL.fullmatch(text) is not None


def decimal(text: str) -> str | None:
    """Return a number with a decimal point instead of a comma, or ``None`` if it is none."""
    if _FLOAT.fullmatch(text):
        return text
    other = text.replace(",", ".")
    return other if "." not in text and _FLOAT.fullmatch(other) else None


def rationalize(text: str, limit: int = 0x7FFFFFFF) -> tuple[int, int]:
    """Return a numerator and a denominator for a number, with about 8 correct digits."""
    if text in _NOT_NUMBERS:
        return (1, 0) if text == "inf" else (0, 0)
    if found := _RATIONAL.fullmatch(text):
        return int(found[1]), int(found[2])
    value = float(text)
    if not value:
        return 0, 1
    sign, value = (-1, -value) if value < 0 else (1, value)
    best: tuple[int, int] | None = None
    parts: list[int] = []
    rest = value
    while True:
        # the continued fraction so far, with its last part rounded
        numerator, denominator = int(rest + 0.5), 1
        for part in parts:
            numerator, denominator = part * numerator + denominator, numerator
        if numerator > limit or denominator > limit:
            if best is None:
                return (sign, limit) if value < 1 else (sign * limit, 1)
            break
        best = numerator, denominator
        if abs((numerator / denominator - value) / value) < _SMALL_ERROR:
            break
        whole = int(rest)
        parts.insert(0, whole)
        rest -= whole
        if not rest:
            break
        rest = 1 / rest
    return best[0] * sign, best[1]


def check_value(text: str, number_format: str, count: int) -> str:
    """Return a value that can be written in a format, or raise ``ValueFormatError``.

    ``count`` is the number of values, 0 if there may be only one and -1 for any number.
    """
    if number_format in {"string", "undef"}:
        return _check_length(text, number_format, count)
    values = words(text) if count not in {0, 1} else [text]
    wanted = (len(values) if count < 0 else count) or 1
    if count < 0 and not values:
        return text
    if len(values) != wanted:
        problem = "Too many" if len(values) > wanted else "Not enough"
        raise ValueFormatError(f"{problem} values specified ({wanted} required)")
    for value in values:
        if number_format.startswith("int"):
            number = _checked_integer(value, number_format, is_only=wanted == 1)
            # ExifTool changes the whole text if it changes one number
            text = text if number == value else number
        elif number_format.startswith("rational") or number_format in _FLOATS:
            _check_fraction(value, number_format)
    return text


def _check_length(text: str, number_format: str, count: int) -> str:
    if count <= 0:
        return text
    if number_format == "string" and len(text) >= count:
        raise ValueFormatError("String too long")
    if len(text) > count:
        raise ValueFormatError("Data too long")
    return text.ljust(count, "\0")


def _check_fraction(text: str, number_format: str) -> None:
    is_rational_format = number_format.startswith("rational")
    is_unsigned = is_rational_format and number_format.endswith("u")
    number = decimal(text)
    if number is not None:
        if is_unsigned and float(number) < 0:
            raise ValueFormatError("Must be a positive number")
    elif is_rational_format and (found := _RATIONAL.fullmatch(text)):
        if is_unsigned and int(found[1]) < 0:
            raise ValueFormatError("Must be an unsigned rational")
    elif not is_rational_format or text not in _NOT_NUMBERS:
        raise ValueFormatError("Not a floating point number")


def _checked_integer(text: str, number_format: str, *, is_only: bool) -> str:
    if not is_integer(text):
        if is_hexadecimal(text):
            text = str(int(text, 16))
        else:
            number = decimal(text)
            if number is None or not is_only:
                raise ValueFormatError("Not an integer")
            text = str(_rounded(float(number)))
    if number_format not in _RANGES:
        raise ValueFormatError(f"Bad int format: {number_format}")
    lowest, highest = _RANGES[number_format]
    if int(text) < lowest:
        raise ValueFormatError(f"Value below {number_format} minimum")
    if int(text) > highest and int(text) != _PLACEHOLDER:
        raise ValueFormatError(f"Value above {number_format} maximum")
    return text


def write_value(text: str, number_format: str, count: int, byte_order: ByteOrder) -> bytes | None:
    """Return a value in a format, or ``None`` if it cannot have it.

    ``count`` is the number of values, 0 if there is one and -1 for as many as there are.
    """
    if number_format in {"string", "undef"}:
        data = text.encode("latin-1") + (b"\0" if number_format == "string" else b"")
        if count > 0 and len(data) != count:
            is_cut = len(data) > count and number_format == "string"
            data = data[: count - 1] + b"\0" if is_cut else data[:count].ljust(count, b"\0")
        return data
    values = words(text)
    wanted = len(values) if count < 0 else count or 1
    if len(values) < wanted:
        return None
    found = [_encoded(value, number_format, byte_order) for value in values[:wanted]]
    known = [data for data in found if data is not None]
    return b"".join(known) if len(known) == len(found) else None


def _encoded(text: str, number_format: str, byte_order: ByteOrder) -> bytes | None:
    if number_format in _SIZES:
        return _encoded_integer(text, number_format, byte_order)
    number = decimal(text)
    if number_format in _RATIONALS:
        if number is None and text not in _NOT_NUMBERS and not is_rational(text):
            return None
        size, limit = _RATIONALS[number_format]
        top, bottom = rationalize(number or text, limit)
        return integer(top, size, byte_order) + integer(bottom, size, byte_order)
    if number is None:
        return None
    if number_format in _FIXED:
        size = _FIXED[number_format]
        return integer(_rounded(float(number) * (1 << size * 4)), size, byte_order)
    if number_format in _FLOATS:
        return struct.pack(
            ("<" if byte_order == "II" else ">") + _FLOATS[number_format], float(number)
        )
    return None


def _encoded_integer(text: str, number_format: str, byte_order: ByteOrder) -> bytes | None:
    if is_integer(text):
        value = int(text)
    elif is_hexadecimal(text) and text[:2] in {"0x", "0X"}:
        value = int(text, 16)
    elif (number := decimal(text)) is not None:
        value = _rounded(float(number))
    elif is_hexadecimal(text):
        # Perl sees no number in these letters
        value = 0
    else:
        return None
    if number_format.endswith("Rev"):
        byte_order = "MM" if byte_order == "II" else "II"
    return integer(value, _SIZES[number_format], byte_order)


def integer(value: int, size: int, byte_order: ByteOrder) -> bytes:
    """Return the bytes of a whole number. One that is too large loses its upper bits."""
    return (value & ((1 << size * 8) - 1)).to_bytes(size, "little" if byte_order == "II" else "big")


def _rounded(value: float) -> int:
    return int(value - 0.5 if value < 0 else value + 0.5)


_WORD_RE = re.compile(r"[^ \t\n\r\f\v]+")


def words(text: str) -> list[str]:
    """Split text as Perl does with bytes. Python also splits at spaces that are not ASCII."""
    return _WORD_RE.findall(text)
