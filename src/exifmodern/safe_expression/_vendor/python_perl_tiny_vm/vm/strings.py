"""String builtins: ``split``, ``substr``, ``tr``, case mapping, ``hex`` / ``oct``."""

from __future__ import annotations

import re
import string
from collections.abc import Callable

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    Transliterate,
    UnaryScalarFunction,
    VmScalar,
    VmValue,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.regex_translation import (
    PERL_SPACE,
    compiled_regex,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import (
    UV_MAX,
    Number,
    tidy,
    to_integer,
    to_string,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.containers import REFERENCES, reference_type
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.sprintf import character

_AWK_SEPARATOR = f"[{PERL_SPACE}]+"
_LEADING_SPACE_RE = re.compile(f"[{PERL_SPACE}]+")
_FLOAT_TEXT_RE = re.compile(
    r"[+-]?(?=\d|\.\d)\d*(\.\d*)?([Ee]([+-]?\d+))?\n?", re.ASCII
)
_FLOAT_COMMA_TEXT_RE = re.compile(
    r"[+-]?(?=\d|,\d)\d*(,\d*)?([Ee]([+-]?\d+))?\n?", re.ASCII
)
_FLOAT_SEARCH_RE = re.compile(
    r"[+-]?(?=\d|\.\d)\d*(?:\.\d*)?(?:[Ee](?:[+-]?\d+))?", re.ASCII
)
_INTEGER_TEXT_RE = re.compile(r"[+-]?\d+\n?", re.ASCII)
_BASE_PREFIXES = {"x": 16, "b": 2, "o": 8}
_DIGITS = {
    2: re.compile("[01_]*"),
    8: re.compile("[0-7_]*"),
    16: re.compile("[0-9a-fA-F_]*"),
}


def split_string(
    pattern: str | None,
    flags: str,
    text: str,
    limit: int | None,
    byte_strings: bool = False,
) -> list[VmScalar]:
    """Perl ``split``. ``pattern=None`` is whitespace mode (``split ' '``)."""
    if pattern is None:
        pattern, flags = _AWK_SEPARATOR, ""
        leading = compiled_regex(pattern, flags, byte_strings).match(text)
        text = text[leading.end() :] if leading is not None else text
    if text == "":
        return []
    regex = compiled_regex(pattern, flags, byte_strings)
    fields: list[VmScalar] = []
    start = 0
    remaining = limit if limit is not None and limit > 0 else None
    splits = 0
    while start < len(text) and (remaining is None or splits < remaining - 1):
        # A separator must end beyond the current field start, or split // would loop.
        match = regex.search(text, start)
        if match is not None and match.end() == start:
            match = regex.search(text, start + 1)
        if match is None:
            break
        if match.end() > 0 and not (match.start() == match.end() == 0):
            fields.append(text[start : match.start()])
            fields.extend(match.groups())
            splits += 1
        start = match.end()
    fields.append(text[start:])
    if not limit:
        while fields and (fields[-1] is None or fields[-1] == ""):
            fields.pop()
    return fields


def substr_string(text: str, start: int, length: int | None) -> str | None:
    size = len(text)
    begin = start if start >= 0 else size + start
    end = size
    if length is not None:
        end = begin + length if length >= 0 else size + length
    if begin > size or (begin < 0 and end < 0):
        return None
    begin = max(begin, 0)
    return text[begin : max(min(end, size), begin)]


def string_index(text: str, needle: str, start: int | None, from_end: bool) -> int:
    if from_end:
        limit = len(text) if start is None else start
        if limit < 0:
            return 0 if needle == "" else -1
        return text.rfind(needle, 0, min(limit, len(text)) + len(needle))
    begin = min(max(start or 0, 0), len(text))
    return text.find(needle, begin)


def transliterate(instruction: Transliterate, text: str) -> tuple[str, int]:
    """Apply ``tr///`` and return the new text and the number of characters matched."""
    search, replacement = instruction.search, instruction.replacement
    mapping: dict[str, str | None] = {}
    if not instruction.complement:
        if not replacement and not instruction.delete:
            replacement = search
        for index, item in enumerate(search):
            if item in mapping:
                continue
            if index < len(replacement):
                mapping[item] = replacement[index]
            else:
                mapping[item] = None if instruction.delete else replacement[-1]
    searched = set(search)

    def mapped(item: str) -> str | None:
        if not instruction.complement:
            return mapping[item]
        if instruction.delete:
            return None
        return replacement[-1] if replacement else item

    output: list[str] = []
    matched = 0
    previous: str | None = None
    for item in text:
        if (item in searched) == instruction.complement:
            output.append(item)
            previous = None
            continue
        matched += 1
        new = mapped(item)
        if new is None or (instruction.squeeze and new == previous):
            continue
        output.append(new)
        previous = new
    return "".join(output), matched


def is_float_text(value: VmValue) -> bool:
    text = to_string(value)
    return (
        _FLOAT_TEXT_RE.fullmatch(text) is not None
        or _FLOAT_COMMA_TEXT_RE.fullmatch(text) is not None
    )


def _decimal_point(value: VmValue) -> VmScalar:
    if isinstance(value, str) and _FLOAT_TEXT_RE.fullmatch(value) is None:
        return value.replace(",", ".")
    return value if not isinstance(value, list) else None


def _to_float(value: VmValue) -> Number | None:
    if value is None:
        return None
    match = _FLOAT_SEARCH_RE.search(to_string(value))
    return None if match is None else tidy(float(match[0]))


def _based_integer(text: str, base: int) -> Number:
    match = _DIGITS[base].match(text)
    digits = match[0].replace("_", "") if match is not None else ""
    number = int(digits or "0", base)
    return number if number <= UV_MAX else float(number)


def _hex(value: VmValue) -> Number:
    text = to_string(value)
    if text[:2].lower() == "0x":
        text = text[2:]
    elif text[:1].lower() == "x":
        text = text[1:]
    return _based_integer(text, 16)


def _oct(value: VmValue) -> Number:
    leading = _LEADING_SPACE_RE.match(text := to_string(value))
    text = text[leading.end() :] if leading is not None else text
    prefix = text[1:2].lower() if text[:1] == "0" else text[:1].lower()
    base = _BASE_PREFIXES.get(prefix)
    if base is None:
        return _based_integer(text, 8)
    return _based_integer(text[2 if text[0] == "0" else 1 :], base)


def _ref(value: VmValue) -> str:
    return reference_type(value) if isinstance(value, REFERENCES) else ""


def _ucfirst(value: VmValue) -> str:
    text = to_string(value)
    return text[:1].title() + text[1:]


def _lcfirst(value: VmValue) -> str:
    text = to_string(value)
    return text[:1].lower() + text[1:]


_TO_UPPER = str.maketrans(string.ascii_lowercase, string.ascii_uppercase)
_TO_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def _first_changed(value: VmValue, table: dict[int, int]) -> str:
    text = to_string(value)
    return text[:1].translate(table) + text[1:]


# those that treat bytes differently from characters
BYTE_FUNCTIONS: dict[UnaryScalarFunction, Callable[[VmValue], VmScalar]] = {
    "lc": lambda value: to_string(value).translate(_TO_LOWER),
    "lcfirst": lambda value: _first_changed(value, _TO_LOWER),
    "uc": lambda value: to_string(value).translate(_TO_UPPER),
    "ucfirst": lambda value: _first_changed(value, _TO_UPPER),
}
SCALAR_FUNCTIONS: dict[UnaryScalarFunction, Callable[[VmValue], VmScalar]] = {
    "chr": lambda value: character(to_integer(value)),
    "decimal_point": _decimal_point,
    "defined": lambda value: value is not None,
    "hex": _hex,
    "is_float": is_float_text,
    "is_int": lambda value: _INTEGER_TEXT_RE.fullmatch(to_string(value)) is not None,
    "lc": lambda value: to_string(value).lower(),
    "lcfirst": _lcfirst,
    "length": lambda value: None if value is None else len(to_string(value)),
    "oct": _oct,
    "ord": lambda value: ord(text[0]) if (text := to_string(value)) else 0,
    "ref": _ref,
    "to_float": _to_float,
    "uc": lambda value: to_string(value).upper(),
    "ucfirst": _ucfirst,
}
