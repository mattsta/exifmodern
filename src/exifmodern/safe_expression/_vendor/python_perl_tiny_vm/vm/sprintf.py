"""Perl ``sprintf``.

Implemented directly rather than through Python's ``%`` operator, which differs on
missing arguments, ``%b``, ``%c``, ``%o`` prefixes, unsigned conversions, and more.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Sequence

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.errors import (
    SafeExpressionLimitError,
    SafeExpressionUnsupportedError,
    SafeExpressionVmError,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import VmScalar
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import (
    IV_MAX,
    UV_MAX,
    format_number,
    to_integer,
    to_number,
    to_string,
)

_DIRECTIVE_RE = re.compile(
    r"%(?:(?P<position>[1-9]\d*)\$)?(?P<flags>[ +\-0#]*)"
    r"(?P<width>\*|\d+)?(?:\.(?P<precision>\*|-?\d*))?"
    r"(?:hh|ll|[hlqLVzt])?(?P<conversion>[%csduioxXbBeEfFgGaADUO])"
)
_INTEGER_BASES = {"o": "o", "O": "o", "x": "x", "X": "X", "b": "b", "B": "b"}
_PREFIXES = {"x": "0x", "X": "0X", "b": "0b", "B": "0B"}


def perl_sprintf(template: str, values: Sequence[VmScalar], max_length: int) -> str:
    """Format ``values``; missing arguments are undef and extra ones are ignored."""
    arguments = _Arguments(values)
    output: list[str] = []
    length = 0
    position = 0

    def append(text: str) -> None:
        nonlocal length
        length += len(text)
        if length > max_length:
            raise SafeExpressionLimitError("sprintf result is too long.")
        output.append(text)

    for match in _DIRECTIVE_RE.finditer(template):
        append(template[position : match.start()])
        append(_format_directive(match, arguments, max_length))
        position = match.end()
    append(template[position:])
    return "".join(output)


class _Arguments:
    def __init__(self, values: Sequence[VmScalar]) -> None:
        self._values = values
        self._next = 0

    def next(self) -> VmScalar:
        self._next += 1
        return self.at(self._next)

    def at(self, position: int) -> VmScalar:
        return self._values[position - 1] if 0 < position <= len(self._values) else None


def _format_directive(
    match: re.Match[str], arguments: _Arguments, max_length: int
) -> str:
    conversion = match["conversion"]
    flags = set(match["flags"])
    width = _star_or_number(match["width"], arguments) or 0
    if width < 0:
        flags.add("-")
        width = -width
    precision = _star_or_number(match["precision"], arguments)
    if precision is not None and precision < 0:
        precision = None
    if max(width, precision or 0) > max_length:
        raise SafeExpressionLimitError("sprintf field is too wide.")
    value: VmScalar = None
    if match["position"]:
        value = arguments.at(int(match["position"]))
    elif conversion != "%":
        value = arguments.next()
    formatter = _FORMATTERS.get(conversion, _format_float)
    sign, body, zero_pad = formatter(value, conversion, flags, precision)
    padding = width - len(sign) - len(body)
    if padding <= 0:
        return sign + body
    if "-" in flags:
        return sign + body + " " * padding
    if "0" in flags and zero_pad:
        return sign + "0" * padding + body
    return " " * padding + sign + body


def _star_or_number(text: str | None, arguments: _Arguments) -> int | None:
    if text is None:
        return None
    if text == "*":
        return to_integer(arguments.next())
    return int(text or "0")


type _Formatted = tuple[str, str, bool]
type _Formatter = Callable[[VmScalar, str, set[str], int | None], _Formatted]


def _format_percent(
    _value: VmScalar, _conversion: str, _flags: set[str], _precision: int | None
) -> _Formatted:
    return "", "%", True


def _format_character(
    value: VmScalar, _conversion: str, _flags: set[str], _precision: int | None
) -> _Formatted:
    number = to_number(value)
    if isinstance(number, float) and not math.isfinite(number):
        raise SafeExpressionVmError(f"Cannot printf {format_number(number)} with 'c'.")
    return "", character(to_integer(number)), True


def character(codepoint: int) -> str:
    """``chr``: codepoints Python cannot represent are an error."""
    if codepoint < 0:
        return "\ufffd"
    if codepoint > 0x10FFFF:
        raise SafeExpressionVmError(f"Codepoint out of range: {codepoint}")
    return chr(codepoint)


def _format_string(
    value: VmScalar, _conversion: str, _flags: set[str], precision: int | None
) -> _Formatted:
    text = to_string(value)
    return "", text if precision is None else text[:precision], True


def _format_integer(
    value: VmScalar, conversion: str, flags: set[str], precision: int | None
) -> _Formatted:
    number = to_number(value)
    if isinstance(number, float) and not math.isfinite(number):
        return _format_float(value, "g", flags, None)
    integer = to_integer(number)
    sign = ""
    if conversion in "diD":
        if integer > IV_MAX:
            # As in C, the bits of an unsigned value are reinterpreted as signed.
            integer -= 2**64
        sign = _sign(integer < 0, flags)
        digits = str(abs(integer))
    elif conversion in "uU":
        digits = str(integer & UV_MAX)
    else:
        digits = format(integer & UV_MAX, _INTEGER_BASES[conversion])
        if "#" in flags and integer != 0 and conversion not in "oO":
            sign = _PREFIXES[conversion]
    if precision is not None:
        digits = "" if precision == 0 and integer == 0 else digits.zfill(precision)
    if conversion in "oO" and "#" in flags and not digits.startswith("0"):
        digits = f"0{digits}"
    return sign, digits, precision is None


def _format_float(
    value: VmScalar, conversion: str, flags: set[str], precision: int | None
) -> _Formatted:
    number = float(to_number(value))
    if math.isnan(number):
        return "", "NaN", True
    sign = _sign(math.copysign(1.0, number) < 0, flags)
    if math.isinf(number):
        # Perl pads before the sign here, and treats a space flag as a plus.
        return "", f"{sign.replace(' ', '+')}Inf", True
    if conversion in "aA":
        raise SafeExpressionUnsupportedError(
            "Hexadecimal float formats are not supported."
        )
    places = 6 if precision is None else precision
    alternate = "#" if "#" in flags else ""
    return sign, f"%{alternate}.{places}{conversion}" % abs(number), True


def _sign(negative: bool, flags: set[str]) -> str:
    if negative:
        return "-"
    return "+" if "+" in flags else " " if " " in flags else ""


_FORMATTERS: dict[str, _Formatter] = {
    "%": _format_percent,
    "c": _format_character,
    "s": _format_string,
    **dict.fromkeys("diuoxXbBDUO", _format_integer),
}
