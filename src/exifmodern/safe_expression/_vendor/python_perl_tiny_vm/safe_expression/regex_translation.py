"""Translate Perl regular expressions into equivalent Python :mod:`re` patterns.

Anything whose meaning cannot be preserved — ``\\Q…\\E``, ``\\K``, ``\\p{…}``, recursion — is
rejected rather than being passed through and silently matching something else. A pattern
with variables is translated when it runs, and any other when the source is compiled.
"""

from __future__ import annotations

import re
import warnings
from functools import lru_cache

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.errors import SafeExpressionCompileError
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.records import dataclass

# Perl's \s. Python's additionally matches the separators \x1c-\x1f.
PERL_SPACE = (
    "\\t-\\r \\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000"
)
_ASCII_SPACE = "\\t-\\r "
_HORIZONTAL = "\\t \\xa0\\u1680\\u2000-\\u200a\\u202f\\u205f\\u3000"
_VERTICAL = "\\n-\\r\\x85\\u2028\\u2029"

_POSIX_CLASSES = {
    "alnum": "a-zA-Z0-9",
    "alpha": "a-zA-Z",
    "ascii": "\\x00-\\x7f",
    "blank": _HORIZONTAL,
    "cntrl": "\\x00-\\x1f\\x7f",
    "digit": "0-9",
    "graph": "!-~",
    "lower": "a-z",
    "print": " -~",
    "punct": "!-/:-@\\[-`{-~",
    "space": PERL_SPACE,
    "upper": "A-Z",
    "word": "a-zA-Z0-9_",
    "xdigit": "0-9A-Fa-f",
}
_ESCAPES_OUTSIDE_CLASS = {
    "s": f"[{PERL_SPACE}]",
    "S": f"[^{PERL_SPACE}]",
    "h": f"[{_HORIZONTAL}]",
    "H": f"[^{_HORIZONTAL}]",
    "v": f"[{_VERTICAL}]",
    "V": f"[^{_VERTICAL}]",
    "R": f"(?:\\r\\n|[{_VERTICAL}])",
    "N": "[^\\n]",
    "z": "\\Z",
    "Z": "(?=\\n?\\Z)",
    "e": "\\x1b",
}
_ESCAPES_INSIDE_CLASS = {
    "s": PERL_SPACE,
    "h": _HORIZONTAL,
    "v": _VERTICAL,
    "e": "\\x1b",
}
_SHARED_OUTSIDE = frozenset("dDwWbBAtnrfa")
_SHARED_INSIDE = frozenset("dDwWSbtnrfa")
_FLAG_VALUES = {
    "i": re.IGNORECASE,
    "m": re.MULTILINE,
    "s": re.DOTALL,
    "x": re.VERBOSE,
    "a": re.ASCII,
}
_NAMED_GROUP_RE = re.compile(r"\(\?(?:<([A-Za-z_]\w*)>|'([A-Za-z_]\w*)')")
_GROUP_REFERENCE_RE = re.compile(
    r"\\(?:g(\d+)|g\{(\d+)\}|[gk]\{([A-Za-z_]\w*)\}|k<([A-Za-z_]\w*)>)"
)
_HEX_ESCAPE_RE = re.compile(r"\\x(?:\{\s*([0-9A-Fa-f]*)\s*\}|([0-9A-Fa-f]{0,2}))")


@dataclass(frozen=True, slots=True)
class TranslatedRegex:
    pattern: str
    flags: str


@lru_cache(maxsize=1024)
def compiled_regex(
    pattern: str, flags: str, byte_strings: bool = False
) -> re.Pattern[str]:
    """Compile an already-translated pattern, for text or for bytes."""
    value = 0
    if byte_strings:
        # The translation wrote out \\s; the rest depends on the flag.
        pattern, value = pattern.replace(PERL_SPACE, _ASCII_SPACE), re.ASCII
    for flag in flags:
        value |= _FLAG_VALUES[flag]
    return re.compile(pattern, value)


@lru_cache(maxsize=1024)
def translate_regex(
    pattern: str, flags: str = "", *, is_interpolated: bool = False
) -> TranslatedRegex:
    """Translate a Perl pattern, validating the result with Python's engine.

    In a pattern whose variables were replaced by their values, ``$`` is always an anchor
    and ``@`` a character: Perl does not look for variables in a value.
    """
    unsupported = sorted(set(flags) - set(_FLAG_VALUES) - {"o"})
    if unsupported:
        raise SafeExpressionCompileError(
            f"Unsupported regex flags: {''.join(unsupported)}"
        )
    kept_flags = "".join(flag for flag in sorted(set(flags)) if flag in _FLAG_VALUES)
    translated = _Translator(pattern, kept_flags, is_interpolated).run()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            compiled_regex(translated, kept_flags)
    except (re.PatternError, OverflowError, RecursionError) as error:
        raise SafeExpressionCompileError(
            f"Invalid regex /{pattern}/: {error}"
        ) from error
    return TranslatedRegex(translated, kept_flags)


class _Translator:
    def __init__(self, pattern: str, flags: str, is_interpolated: bool) -> None:
        self._text = pattern
        self._flags = flags
        self._is_interpolated = is_interpolated
        self._index = 0
        self._output: list[str] = []

    def run(self) -> str:
        while self._index < len(self._text):
            character = self._text[self._index]
            if character == "\\":
                self._escape(inside_class=False)
            elif character == "[":
                self._character_class()
            elif character == "$":
                self._dollar()
            elif character == "@" and self._looks_like_name(self._index + 1):
                raise self._interpolation_error()
            elif character == "^" and "m" in self._flags:
                # Unlike Python, Perl's /^/m does not match after a final newline.
                self._emit("(?:\\A|(?<=\\n)(?!\\Z))", 1)
            elif self._text.startswith(("(?<", "(?'"), self._index):
                self._named_group()
            else:
                self._emit(character, 1)
        return "".join(self._output)

    def _emit(self, text: str, consumed: int) -> None:
        self._output.append(text)
        self._index += consumed

    def _peek(self, offset: int) -> str:
        position = self._index + offset
        return self._text[position] if position < len(self._text) else ""

    def _looks_like_name(self, position: int) -> bool:
        if self._is_interpolated:
            return False
        character = self._text[position : position + 1]
        return character != "" and (character.isalnum() or character in "_{$")

    def _interpolation_error(self) -> SafeExpressionCompileError:
        return SafeExpressionCompileError(
            f"This variable in a regex is not supported: /{self._text}/"
        )

    def _dollar(self) -> None:
        following = self._peek(1)
        ignorable = "x" in self._flags and (following.isspace() or following == "#")
        if following in {"", "|", ")"} or ignorable or self._is_interpolated:
            self._emit("$", 1)
            return
        raise self._interpolation_error()

    def _named_group(self) -> None:
        match = _NAMED_GROUP_RE.match(self._text, self._index)
        if match is None:
            self._emit("(?", 2)
            return
        self._emit(f"(?P<{match[1] or match[2]}>", len(match[0]))

    def _escape(self, *, inside_class: bool) -> None:
        character = self._peek(1)
        if character == "":
            raise SafeExpressionCompileError(f"Trailing backslash: /{self._text}/")
        if character == "x":
            self._hex_escape()
            return
        translations = _ESCAPES_INSIDE_CLASS if inside_class else _ESCAPES_OUTSIDE_CLASS
        shared = _SHARED_INSIDE if inside_class else _SHARED_OUTSIDE
        if character in translations and not (
            character == "N" and self._peek(2) == "{"
        ):
            self._emit(translations[character], 2)
        elif character in shared or character.isdigit():
            self._emit(f"\\{character}", 2)
        elif not inside_class and character in "gk":
            self._group_reference()
        elif character.isalpha():
            raise SafeExpressionCompileError(
                f"Unsupported regex escape \\{character} in /{self._text}/"
            )
        else:
            self._emit(re.escape(character), 2)

    def _group_reference(self) -> None:
        match = _GROUP_REFERENCE_RE.match(self._text, self._index)
        if match is None:
            raise SafeExpressionCompileError(
                f"Unsupported group reference in /{self._text}/"
            )
        number = match[1] or match[2]
        name = match[3] or match[4]
        self._emit(f"(?:\\{number})" if number else f"(?P={name})", len(match[0]))

    def _hex_escape(self) -> None:
        match = _HEX_ESCAPE_RE.match(self._text, self._index)
        if match is None:
            raise SafeExpressionCompileError(f"Malformed \\x escape: /{self._text}/")
        codepoint = int(match[1] or match[2] or "0", 16)
        if codepoint > 0x10FFFF:
            raise SafeExpressionCompileError(f"Codepoint too large: /{self._text}/")
        self._emit(f"\\U{codepoint:08x}", len(match[0]))

    def _character_class(self) -> None:
        self._emit("[", 1)
        if self._peek(0) == "^":
            self._emit("^", 1)
        if self._peek(0) == "]":
            self._emit("\\]", 1)
        while True:
            character = self._peek(0)
            if character == "":
                raise SafeExpressionCompileError(f"Unterminated class: /{self._text}/")
            if character == "]":
                self._emit("]", 1)
                return
            if character == "\\":
                self._escape(inside_class=True)
            elif self._text.startswith("[:", self._index):
                self._posix_class()
            elif character in "$@" and self._looks_like_name(self._index + 1):
                raise self._interpolation_error()
            elif (
                character == "$" and self._peek(1) == "]" and not self._is_interpolated
            ):
                raise self._interpolation_error()  # the variable $]
            elif character in "[&|~" or (character == "-" and self._peek(-1) == "-"):
                # Python reserves these, doubled, for future set operations.
                self._emit(f"\\{character}", 1)
            else:
                self._emit(character, 1)

    def _posix_class(self) -> None:
        end = self._text.find(":]", self._index)
        name = self._text[self._index + 2 : end] if end >= 0 else ""
        if name not in _POSIX_CLASSES:
            raise SafeExpressionCompileError(
                f"Unsupported POSIX class [:{name}:] in /{self._text}/"
            )
        self._emit(_POSIX_CLASSES[name], end + 2 - self._index)
