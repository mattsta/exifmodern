"""Decode Perl literals: numbers, quoted strings, ``qw``, ``m//``, ``s///``, ``tr///``."""

from __future__ import annotations

import re
from collections.abc import Callable

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.ast import (
    AstNode,
    FunctionCall,
    StringLiteral,
    ValInterpolatedString,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.errors import SafeExpressionCompileError
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.records import dataclass

type ParseExpression = Callable[[str], AstNode]

_CLOSING = {"{": "}", "(": ")", "[": "]", "<": ">"}
_SIMPLE_ESCAPES = {
    "t": "\t",
    "n": "\n",
    "r": "\r",
    "f": "\f",
    "b": "\b",
    "a": "\a",
    "e": "\x1b",
}
_CASES_OF_ONE = {"u": "ucfirst", "l": "lcfirst"}
_CASES_OF_ALL = {"U": "uc", "L": "lc"}
_SUPPORTED_CASES = frozenset("ulULE")
_UNSUPPORTED_CASES = frozenset("QF")
_CASE_OF_REST_FIRST_RE = re.compile(
    r"(?<!\\)((?:\\\\)*)(\\L(?=\\u)|\\U(?=\\l))(\\[ul])"
)
_ESCAPE_RE = re.compile(
    r"""\\(?:
        x\{\s*(?P<hex_braced>[0-9A-Fa-f_]*)\s*\}
      | x(?P<hex>[0-9A-Fa-f]{0,2})
      | o\{\s*(?P<octal_braced>[0-7]+)\s*\}
      | (?P<octal>[0-7]{1,3})
      | N\{U\+(?P<unicode>[0-9A-Fa-f]+)\}
      | c(?P<control>[@-_a-z?])
      | (?P<other>[\s\S])
    )""",
    re.VERBOSE,
)
_NAME = r"[A-Za-z_]\w*"
_INTERPOLATED_SCALAR_RE = re.compile(
    rf"\$(?:_\b|[1-9]\d*|&|\$?{_NAME}(?:::\w+)*|\{{\s*(?:\^?{_NAME}|[1-9]\d*|&)\s*\}})"
)
_INTERPOLATED_ARRAY_RE = re.compile(rf"@(?:\$?{_NAME}(?:::\w+)*|\{{\s*{_NAME}\s*\}})")
_BRACED_NAME_RE = re.compile(
    rf"[$@]\{{\s*\^?{_NAME}\s*\}}|\$\{{\s*(?:[1-9]\d*|&)\s*\}}"
)
_AMBIGUOUS_NAME_RE = re.compile(r"'[A-Za-z_]|::")
# a variable in a pattern. "$" before "|", ")" or the end is an anchor.
_PATTERN_VARIABLE_RE = re.compile(
    rf"\$\{{\s*(?:{_NAME}|[1-9]\d*|&)\s*\}}|\$(?:\$?{_NAME}|[1-9]\d*|&)|@{_NAME}"
)
_QUANTIFIER_RE = re.compile(r"\{\s*(?:\d+\s*(?:,\s*\d*)?|,\s*\d+)\s*\}")


def number_literal(text: str) -> int | float:
    digits = text.replace("_", "").lower()
    try:
        if digits.startswith("0x"):
            return int(digits, 16)
        if digits.startswith("0b"):
            return int(digits, 2)
        if len(digits) > 1 and digits[0] == "0" and digits.isdigit():
            return int(digits, 8)
        return int(digits) if digits.isdigit() else float(digits)
    except ValueError as error:
        raise SafeExpressionCompileError(f"Invalid number: {text}") from error


@dataclass(frozen=True, slots=True)
class QuoteLike:
    """The pieces of a quote-like operator such as ``s{a}{b}g``."""

    delimiter: str
    bodies: tuple[str, ...]
    flags: str


def split_quote_like(text: str, prefix_length: int, bodies: int) -> QuoteLike:
    """Split a quote-like token the lexer has already validated."""
    index = prefix_length
    while text[index].isspace():
        index += 1
    opening = text[index]
    closing = _CLOSING.get(opening, opening)
    collected: list[str] = []
    for position in range(bodies):
        if position == 0 or opening != closing:
            index = text.index(opening, index) + 1
        end = _closing_index(text, index, opening, closing)
        collected.append(text[index:end])
        index = end + 1
    return QuoteLike(opening, tuple(collected), text[index:])


def _closing_index(text: str, start: int, opening: str, closing: str) -> int:
    depth = 0
    index = start
    while index < len(text):
        character = text[index]
        if character == "\\":
            index += 2
            continue
        if character == closing and depth == 0:
            return index
        if opening != closing:
            depth += (character == opening) - (character == closing)
        index += 1
    raise SafeExpressionCompileError(f"Unterminated quote-like operator: {text}")


def unescape_delimiter(body: str, delimiter: str) -> str:
    """Drop the backslash from an escaped delimiter that is not a metacharacter."""
    if delimiter in _CLOSING or delimiter == "|":
        return body
    return re.sub(
        r"\\([\s\S])",
        lambda match: delimiter if match[1] == delimiter else match[0],
        body,
    )


def single_quoted_text(body: str, delimiter: str = "'") -> str:
    """Decode a single-quoted body: only ``\\\\`` and escaped delimiters are special."""
    special = "\\" + delimiter + _CLOSING.get(delimiter, "")
    return re.sub(
        r"\\([\s\S])",
        lambda match: match[1] if match[1] in special else match[0],
        body,
    )


def decode_escape(text: str, index: int) -> tuple[str, int]:
    """Decode the double-quote escape at ``index``; return the text and next index."""
    match = _ESCAPE_RE.match(text, index)
    if match is None:
        raise SafeExpressionCompileError("Trailing backslash in string.")
    kind = match.lastgroup
    value = match[kind] if kind is not None else ""
    if kind == "other":
        if value in _UNSUPPORTED_CASES:
            raise SafeExpressionCompileError(f"The escape \\{value} is not supported.")
        if value == "N":
            raise SafeExpressionCompileError("Named characters are not supported.")
        return _SIMPLE_ESCAPES.get(value, value), match.end()
    if kind == "control":
        return chr(ord(value.upper()) ^ 0x40), match.end()
    base = 8 if kind in {"octal", "octal_braced"} else 16
    codepoint = int(value.replace("_", "") or "0", base)
    if codepoint > 0x10FFFF:
        raise SafeExpressionCompileError(f"Codepoint out of range: {match[0]}")
    return chr(codepoint), match.end()


class _Parts:
    """The parts of a string. A case escape is a function of all that follows it."""

    def __init__(self) -> None:
        self._parts: list[AstNode] = []
        self._literal: list[str] = []
        # each open escape, with what came before it
        self._open: list[tuple[str, list[AstNode]]] = []

    def add_text(self, text: str) -> None:
        self._literal.append(text)

    def add(self, part: AstNode) -> None:
        self._end_literal()
        self._parts.append(part)

    def change_case(self, escape: str) -> None:
        """Begin another case, or end one. Source: toke.c of Perl, function yylex."""
        self._end_literal()
        if escape not in _CASES_OF_ONE:
            # only one of these is in force, and it ends with those of one character in it
            while any(name in _CASES_OF_ALL for name, _parts in self._open):
                if self._close() in _CASES_OF_ALL:
                    break
            else:
                while escape == "E" and self._open:
                    self._close()
        if escape != "E":
            self._open.append((escape, self._parts))
            self._parts = []

    def finish(self) -> tuple[AstNode, ...]:
        self._end_literal()
        while self._open:
            self._close()
        return tuple(self._parts)

    def _end_literal(self) -> None:
        if self._literal:
            self._parts.append(StringLiteral("".join(self._literal)))
            self._literal.clear()

    def _close(self) -> str:
        inner = ValInterpolatedString(tuple(self._parts))
        escape, self._parts = self._open.pop()
        function = (_CASES_OF_ONE | _CASES_OF_ALL)[escape]
        self._parts.append(FunctionCall(function, (inner,)))
        return escape


def interpolated_parts(body: str, parse: ParseExpression) -> tuple[AstNode, ...]:
    """Split a double-quoted body into literal and expression parts."""
    # Perl reads these two the other way round
    body = _CASE_OF_REST_FIRST_RE.sub(r"\1\3\2", body)
    parts = _Parts()
    index = 0
    while index < len(body):
        character = body[index]
        if character == "\\":
            if body[index + 1 : index + 2] in _SUPPORTED_CASES:
                parts.change_case(body[index + 1])
                index += 2
                continue
            text, index = decode_escape(body, index)
            parts.add_text(text)
            continue
        source, end = _interpolation_at(body, index)
        if source is None:
            parts.add_text(character)
            index += 1
            continue
        parts.add(parse(source))
        index = end
    return parts.finish()


def pattern_parts(body: str, parse: ParseExpression) -> tuple[AstNode, ...]:
    """Split a pattern into text and variables. Without variables, there are no parts.

    Escapes stay as they are, because they belong to the pattern.
    """
    parts: list[AstNode] = []
    start = index = 0
    while index < len(body):
        if body[index] == "\\":
            index += 2
            continue
        match = _PATTERN_VARIABLE_RE.match(body, index)
        if match is None:
            index += 1
            continue
        end = _end_of_pattern_variable(body, match)
        if start < index:
            parts.append(StringLiteral(body[start:index]))
        name = re.sub(r"[{}\s]", "", match[0])
        parts.append(parse(name + body[match.end() : end]))
        start = index = end
    if parts and start < len(body):
        parts.append(StringLiteral(body[start:]))
    return tuple(parts)


def _end_of_pattern_variable(body: str, match: re.Match[str]) -> int:
    """Include the keys of a hash, but no quantifier such as ``{2,3}``."""
    end = match.end()
    if match[0][-1] == "}":
        return end
    if _AMBIGUOUS_NAME_RE.match(body, end) is not None:
        raise SafeExpressionCompileError(
            f"Perl reads {body[match.start() : end + 2]!r} as a package name; "
            "put braces around the name."
        )
    if match[0][0] == "$" and match[0][1] not in "&123456789":
        while body[end : end + 1] == "{" and not _QUANTIFIER_RE.match(body, end):
            end = _balanced_end(body, end)
    if body.startswith(("[", "->[", "->{"), end):
        raise SafeExpressionCompileError(
            f"Perl guesses what {body[end]!r} after a variable in a regex means; "
            "put braces around the name."
        )
    return end


def _interpolation_at(body: str, index: int) -> tuple[str | None, int]:
    """Return the variable expression starting at ``index``, if there is one."""
    sigil = body[index]
    if sigil not in "$@":
        return None, index
    following = body[index + 1 : index + 2]
    if sigil == "@" and not (following.isalpha() or following in {"_", "$", "{", ":"}):
        return None, index
    if following == "{" and _BRACED_NAME_RE.match(body, index) is None:
        end = _balanced_end(body, index + 1)
        if sigil == "@":
            end = _end_of_slice(body, end)
        while sigil == "$" and body[end : end + 1] in {"{", "["}:
            end = _balanced_end(body, end)
        return body[index:end], end
    pattern = _INTERPOLATED_SCALAR_RE if sigil == "$" else _INTERPOLATED_ARRAY_RE
    match = pattern.match(body, index)
    if match is None:
        raise SafeExpressionCompileError(
            f"Unsupported interpolation in string at {body[index : index + 12]!r}."
        )
    name = re.sub(r"[{}\s]", "", match[0])
    end = match.end()
    if match[0][-1] != "}" and _AMBIGUOUS_NAME_RE.match(body, end) is not None:
        raise SafeExpressionCompileError(
            f"Perl reads {body[index : end + 2]!r} as a package name; "
            f"write ${{{name[1:]}}} instead."
        )
    return _with_subscripts(body, name, end)


def _end_of_slice(body: str, end: int) -> int:
    return _balanced_end(body, end) if body[end : end + 1] in {"[", "{"} else end


def _with_subscripts(body: str, name: str, start: int) -> tuple[str, int]:
    end = start
    if name.startswith("@"):
        end = _end_of_slice(body, end)
        return name + body[start:end], end
    if not body.startswith(("[", "{", "->[", "->{"), end) or (
        body.startswith("->", end) and name.startswith("$$")
    ):
        return name, end
    while body.startswith(("[", "{", "->[", "->{"), end):
        end = _balanced_end(body, end + 2 * body.startswith("->", end))
    return name + body[start:end], end


def _balanced_end(text: str, start: int) -> int:
    opening = text[start]
    return _closing_index(text, start + 1, opening, _CLOSING[opening]) + 1
