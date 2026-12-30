"""Find the key of a text in a lookup. Source: lib/Image/ExifTool/Writer.pl, sub ReverseLookup."""

from __future__ import annotations

lazy import re

lazy from exifmodern.safe_expression.vm import perl_string

_UNKNOWN = re.compile(r"Unknown\s*\((.*)\)\n?", re.ASCII | re.IGNORECASE)
_HEXADECIMAL = re.compile(r"0x([\da-fA-F]+)\n?", re.ASCII)
_LARGEST = 0xFFFFFFFFFFFFFFFF


def key_for(value: str, names: dict[str, str]) -> tuple[str | None, bool]:
    """Return the key of a text, and whether more than one could be meant.

    A text may be a part of the one in the lookup if only one has it. The number in a text such as
    "Unknown (5)" is a key by itself.
    """
    if unknown := _UNKNOWN.fullmatch(value):
        text = unknown[1]
        if hexadecimal := _HEXADECIMAL.fullmatch(text):
            number = int(hexadecimal[1], 16)
            text = perl_string(number if number <= _LARGEST else float(number))
        return text, False
    wanted = value.rstrip()
    exact = [key for key, name in names.items() if name == wanted]
    if exact:
        return min(exact), False
    lower = _lower(wanted)
    known = {key: _lower(name) for key, name in names.items()}
    same = [key for key, name in known.items() if name == lower]
    if same:
        return min(same), False
    partial = [key for key, name in known.items() if name.startswith(lower)]
    partial = partial or [key for key, name in known.items() if lower in name]
    return (partial[0], False) if len(partial) == 1 else (None, len(partial) > 1)


def _lower(text: str) -> str:
    """Return text with small letters. Perl leaves bytes above ASCII as they are."""
    return text.encode("latin-1").lower().decode("latin-1")
