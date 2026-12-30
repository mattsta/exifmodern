"""Perl's scalar value model: numeric, string, and boolean conversion.

Perl scalars hold a 64-bit integer (IV/UV), a double (NV), or a string, and arithmetic
prefers integers whenever that is exact. Python's ``int`` stands in for IV/UV and ``float``
for NV. Results that Perl would *print* as integers are returned as ``int``, so
``10 / 2`` is ``5`` rather than ``5.0``.
"""

from __future__ import annotations

import math
import re

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.errors import (
    SafeExpressionUnsupportedError,
    SafeExpressionVmError,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ArrayReferenceValue,
    BitwiseOperator,
    ComparisonOperator,
    HashReferenceValue,
    NumericOperator,
    NumericUnaryOperator,
    ScalarReferenceValue,
    UnaryNumericFunction,
    VmValue,
)

type Number = int | float

IV_MIN = -(2**63)
IV_MAX = 2**63 - 1
UV_MAX = 2**64 - 1
_EXACT_DOUBLE = 2**53
_TWO_TO_64 = 2.0**64
_PRINTS_AS_INTEGER = 10**15
_REFERENCES = (ScalarReferenceValue, ArrayReferenceValue, HashReferenceValue)
_NUMBER_PREFIX_RE = re.compile(
    r"[ \t\n\r\f\v]*(?:([+-]?\d+)(?![\d.eE])"
    r"|([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)"
    r"|([+-]?)(?:(inf(?:inity)?)|nan))",
    re.IGNORECASE | re.ASCII,
)


# Perl increments these as text: "az"++ is "ba", and long digit strings carry.
_MAGIC_INCREMENT_RE = re.compile(r"[A-Za-z]+[0-9]*|[0-9]{20,}")


def require_scalar(value: VmValue, use: str) -> None:
    if isinstance(value, list):
        raise SafeExpressionVmError(f"A list cannot be used as a {use}.")
    if isinstance(value, _REFERENCES):
        raise SafeExpressionVmError(f"A reference cannot be used as a {use}.")


def to_number(value: VmValue) -> Number:
    """Convert to a number the way Perl does: numeric prefix, else zero."""
    if isinstance(value, float):
        return value
    if isinstance(value, int):
        number = int(value)
        return number if IV_MIN <= number <= UV_MAX else _to_double(number)
    if value is None:
        return 0
    if isinstance(value, str):
        return _parse_number(value)
    require_scalar(value, "number")
    raise AssertionError("unreachable")


def _to_double(value: int) -> float:
    try:
        return float(value)
    except OverflowError:
        return math.inf if value > 0 else -math.inf


def _parse_number(text: str) -> Number:
    match = _NUMBER_PREFIX_RE.match(text)
    if match is None:
        return 0
    integer, decimal, sign, infinity = match.groups()
    if integer is not None:
        # Avoid Python's quadratic parse (and its digit limit) for absurd inputs.
        if len(integer) > 25:
            return float(integer)
        number = int(integer)
        return number if IV_MIN <= number <= UV_MAX else float(number)
    if decimal is not None:
        return float(decimal)
    if infinity is not None:
        return -math.inf if sign == "-" else math.inf
    return math.nan


def _prefer_integer(value: Number) -> Number:
    """Turn a double that is certainly an exact integer into an integer operand."""
    if isinstance(value, float) and abs(value) < _EXACT_DOUBLE and value.is_integer():
        return int(value)
    return value


def _operand(value: VmValue) -> Number:
    """Read an arithmetic operand.

    Perl computes in integers when both operands are integral, except that undef and
    strings that are not entirely numeric always force floating point.
    """
    if value is None:
        return 0.0
    number = to_number(value)
    if not isinstance(value, str):
        return _prefer_integer(number)
    if not _looks_like_number(value):
        return float(number)
    # Numeric strings such as "1e17" become integers across the whole 64-bit range.
    if isinstance(number, float) and IV_MIN <= number < _TWO_TO_64:
        return int(number) if number.is_integer() else number
    return number


def _looks_like_number(text: str) -> bool:
    match = _NUMBER_PREFIX_RE.match(text)
    return match is not None and text[match.end() :].strip(" \t\n\r\f\v") == ""


def tidy(value: Number) -> Number:
    """Return ``int`` for a double that Perl prints without a decimal point."""
    if (
        isinstance(value, float)
        and -_PRINTS_AS_INTEGER < value < _PRINTS_AS_INTEGER
        and value.is_integer()
        and not (value == 0 and math.copysign(1.0, value) < 0)
    ):
        return int(value)
    return value


def to_integer(value: VmValue) -> int:
    """Convert to a signed or unsigned 64-bit integer, truncating toward zero."""
    number = to_number(value)
    if isinstance(number, int):
        return number
    if math.isnan(number):
        return 0
    if number >= UV_MAX:
        return UV_MAX
    if number <= IV_MIN:
        return IV_MIN
    return int(number)


def _to_unsigned(value: VmValue) -> int:
    return to_integer(value) & UV_MAX


def format_number(value: Number) -> str:
    if isinstance(value, int):
        return str(value)
    if value == 0:
        return "0"  # Perl drops the sign of negative zero.
    if math.isinf(value):
        return "Inf" if value > 0 else "-Inf"
    if math.isnan(value):
        return "NaN"
    return f"{value:.15g}"


def to_string(value: VmValue) -> str:
    if isinstance(value, str):
        return value
    if value is None or value is False:
        return ""
    if value is True:
        return "1"
    if isinstance(value, (int, float)):
        return format_number(to_number(value))
    require_scalar(value, "string")
    raise AssertionError("unreachable")


def perl_truthy(value: VmValue) -> bool:
    if isinstance(value, _REFERENCES):
        return True
    if isinstance(value, str):
        return value not in {"", "0"}
    return bool(value)


def numeric_binary(left: VmValue, operator: NumericOperator, right: VmValue) -> Number:
    a, b = _operand(left), _operand(right)
    match operator:
        case "add" | "sub" | "mul":
            return _ring_operation(a, operator, b)
        case "div":
            return _divide(a, b)
        case "mod":
            return _modulo(a, b)
        case "pow":
            return _power(a, b)
    raise SafeExpressionVmError(f"Unsupported numeric operator: {operator}")


def _ring_operation(a: Number, operator: str, b: Number) -> Number:
    if isinstance(a, int) and isinstance(b, int):
        exact = a + b if operator == "add" else a - b if operator == "sub" else a * b
        if IV_MIN <= exact <= UV_MAX:
            return exact
    x, y = float(a), float(b)
    return tidy(x + y if operator == "add" else x - y if operator == "sub" else x * y)


def _divide(a: Number, b: Number) -> Number:
    if b == 0:
        raise SafeExpressionVmError("Illegal division by zero.")
    if isinstance(a, int) and isinstance(b, int) and abs(a) > _EXACT_DOUBLE:
        quotient, remainder = divmod(abs(a), abs(b))
        if remainder == 0:
            return quotient if (a < 0) == (b < 0) else -quotient
    return tidy(float(a) / float(b))


def _modulo(a: Number, b: Number) -> Number:
    if abs(b) < 0.5 or (abs(b) < 1 and abs(a) <= UV_MAX):
        raise SafeExpressionVmError("Illegal modulus zero.")
    if any(isinstance(item, float) and not math.isfinite(item) for item in (a, b)):
        if isinstance(b, float) and math.isinf(b) and math.isfinite(a):
            return a if (a < 0) == (b < 0) or a == 0 else b
        return math.nan
    left, right = int(a), int(b)
    if max(abs(left), abs(right)) <= UV_MAX:
        if right == 0:
            raise SafeExpressionVmError("Illegal modulus zero.")
        return left % right
    # Beyond 64 bits Perl uses fmod on the magnitudes, rounding only the divisor.
    dividend = abs(float(a))
    divisor = float(b) if isinstance(b, int) else math.floor(abs(b) + 0.5)
    divisor = abs(float(divisor))
    if divisor == 0:
        raise SafeExpressionVmError("Illegal modulus zero.")
    remainder = math.fmod(dividend, divisor)
    if remainder and (a < 0) != (b < 0):
        remainder = divisor - remainder
    return tidy(-remainder if b < 0 and remainder else remainder)


def _power(a: Number, b: Number) -> Number:
    if isinstance(a, int) and isinstance(b, int) and b >= 0:
        if abs(a) <= 1:
            return a if b % 2 else abs(a) if b else 1
        is_power_of_two = abs(a).bit_count() == 1
        if a.bit_length() * b <= 64 and not is_power_of_two:
            exact = int(a**b)
            if IV_MIN <= exact <= UV_MAX:
                return exact
    try:
        result = math.pow(a, b)
    except OverflowError:
        # Perl multiplies out powers of two, so only they see the parity of a huge b.
        exact = isinstance(a, int) and abs(a).bit_count() == 1
        is_odd = (b if exact else float(b)) % 2 == 1
        result = -math.inf if a < 0 and is_odd else math.inf
    except ValueError:
        result = math.inf if a == 0 else math.nan
    return tidy(result)


def numeric_unary(operator: NumericUnaryOperator, value: VmValue) -> VmValue:
    if operator == "bit_not":
        if value is None or isinstance(value, str):
            return _complement_string(value or "")
        return _to_unsigned(value) ^ UV_MAX
    if isinstance(value, str):
        if value == "":
            return 0
        # Perl negates identifiers textually: -"foo" is "-foo".
        if (value[0].isascii() and value[0].isalpha()) or value[0] == "_":
            return f"-{value}"
        if value[0] == "+" or (value[0] == "-" and not _looks_like_number(value)):
            return ("+" if value[0] == "-" else "-") + value[1:]
        value = _operand(value)
    number = to_number(value)
    if isinstance(number, int):
        negated = -number
        return negated if negated >= IV_MIN else float(negated)
    return tidy(-number)


def _complement_string(value: str) -> str:
    if any(ord(character) > 0xFF for character in value):
        raise SafeExpressionVmError("~ needs a string of single-byte characters.")
    return "".join(chr(ord(character) ^ 0xFF) for character in value)


def increment(value: VmValue) -> Number:
    if isinstance(value, str) and _MAGIC_INCREMENT_RE.fullmatch(value) is not None:
        raise SafeExpressionUnsupportedError(
            "Magical string increment is not supported."
        )
    return numeric_binary(value, "add", 1)


def bitwise_binary(
    left: VmValue, operator: BitwiseOperator, right: VmValue
) -> int | str:
    if operator in {"shift_left", "shift_right"}:
        return _shift(_to_unsigned(left), operator, to_integer(right))
    if not isinstance(left, (int, float)) and not isinstance(right, (int, float)):
        # Neither side is a number, so Perl works on the characters.
        return _bitwise_strings(_plain_text(left), operator, _plain_text(right))
    a, b = _to_unsigned(left), _to_unsigned(right)
    if operator == "bit_and":
        return a & b
    return a | b if operator == "bit_or" else a ^ b


def _plain_text(value: VmValue) -> str:
    if value is None or isinstance(value, str):
        return value or ""
    require_scalar(value, "bitwise operand")
    raise AssertionError("unreachable")


def _shift(value: int, operator: BitwiseOperator, count: int) -> int:
    if (operator == "shift_left") == (count >= 0):
        return (value << abs(count)) & UV_MAX if abs(count) < 64 else 0
    return value >> abs(count) if abs(count) < 64 else 0


def _bitwise_strings(left: str, operator: BitwiseOperator, right: str) -> str:
    if operator == "bit_and":
        return "".join(chr(ord(a) & ord(b)) for a, b in zip(left, right, strict=False))
    width = max(len(left), len(right))
    pairs = zip(left.ljust(width, "\0"), right.ljust(width, "\0"), strict=True)
    if operator == "bit_or":
        return "".join(chr(ord(a) | ord(b)) for a, b in pairs)
    return "".join(chr(ord(a) ^ ord(b)) for a, b in pairs)


def compare(left: VmValue, operator: ComparisonOperator, right: VmValue) -> VmValue:
    if operator in {"num_eq", "num_ne", "num_cmp", "lt", "le", "gt", "ge"}:
        return _ordered(
            to_number(left), operator.removeprefix("num_"), to_number(right)
        )
    return _ordered(to_string(left), operator.removeprefix("str_"), to_string(right))


def _ordered[T: (Number, str)](a: T, operator: str, b: T) -> VmValue:
    match operator:
        case "eq":
            return a == b
        case "ne":
            return a != b
        case "lt":
            return a < b
        case "le":
            return a <= b
        case "gt":
            return a > b
        case "ge":
            return a >= b
        case "cmp":
            if a != a or b != b:
                return None
            return (a > b) - (a < b)
    raise SafeExpressionVmError(f"Unsupported comparison operator: {operator}")


def numeric_function(function: UnaryNumericFunction, value: VmValue) -> Number:
    number = _operand(value) if function == "abs" else to_number(value)
    if function == "abs":
        return abs(number)
    if function == "int":
        if isinstance(number, int) or not math.isfinite(number):
            return number
        truncated = math.trunc(number)
        return truncated if IV_MIN <= truncated <= UV_MAX else float(truncated)
    if function in {"log", "sqrt"}:
        if number < 0 or (function == "log" and number == 0):
            raise SafeExpressionVmError(
                f"Can't take {function} of {format_number(number)}."
            )
        return tidy(math.log(number) if function == "log" else math.sqrt(number))
    if function == "exp":
        try:
            return tidy(math.exp(number))
        except OverflowError:
            return math.inf
    if math.isinf(number):
        raise SafeExpressionVmError(f"Can't take {function} of an infinity.")
    return tidy(math.sin(number) if function == "sin" else math.cos(number))
