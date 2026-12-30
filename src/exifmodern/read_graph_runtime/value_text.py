"""Print values as text, with lists and structures on one line.

Source: ../exiftool/exiftool, sub ConvertBinary, and
../exiftool/lib/Image/ExifTool/XMPStruct.pl, sub SerializeStruct.
"""

from __future__ import annotations

lazy import re
lazy from contextvars import ContextVar

lazy from exifmodern.read_graph_runtime.models import (
    BinaryTagListValue,
    BinaryTagValue,
    StructuredData,
    StructureValue,
    TagValue,
)

_JSON_WORD = re.compile(
    r"true|false|-?(?:[0-9]|[1-9][0-9]{1,14})(?:\.[0-9]{1,16})?(?:e[-+]?[0-9]{1,3})?", re.IGNORECASE
)
_JSON_ESCAPES = {'"': '\\"', "\\": "\\\\", "\t": "\\t", "\n": "\\n", "\r": "\\r"}
# how to print structures: "JSON", "JSONQ" with quotes around numbers, or ExifTool's own way
_structure_format: ContextVar[str] = ContextVar("structure_format", default="")


def set_structure_format(name: str) -> None:
    _structure_format.set(name)


def _json_text(text: str, *, has_quotes: bool = False) -> str:
    """Source: ../exiftool/lib/Image/ExifTool/Import.pm, sub EscapeJSON."""
    if not has_quotes and _JSON_WORD.fullmatch(text):
        return text.lower() if text[0] in "tTfF" else text
    text = re.sub(r'["\\\t\n\r]', lambda match: _JSON_ESCAPES[match[0]], text).replace("\0", "")
    return f'"{re.sub(r"[\x01-\x1f]", lambda match: f"\\u{ord(match[0]):04X}", text)}"'


def _serialized_json(value: StructuredData | PlainData, *, hint: str, has_quotes: bool) -> str:
    if isinstance(value, dict):
        fields = (
            f"{_json_text(name)}:{_serialized_json(item, hint=hint, has_quotes=has_quotes)}"
            for name, item in value.items()
        )
        return f"{{{','.join(fields)}}}"
    if isinstance(value, list):
        items = (_serialized_json(item, hint=hint, has_quotes=has_quotes) for item in value)
        return f"[{','.join(items)}]"
    if value is None:
        return "null"
    return _json_text(scalar_text(value, hint=hint), has_quotes=has_quotes)


def scalar_text(
    value: TagValue | StructuredData, *, list_separator: str = ", ", hint: str = ""
) -> str:
    """Return a value as text. ``hint`` follows the size of binary data."""
    if isinstance(value, StructureValue):
        return serialized(value.content, hint=hint)
    if isinstance(value, dict):
        return serialized(value, hint=hint)
    if isinstance(value, list) and any(isinstance(item, (dict, list)) for item in value):
        return serialized([*value], hint=hint)
    if isinstance(value, BinaryTagListValue):
        return list_separator.join(scalar_text(item, hint=hint) for item in value.items)
    if isinstance(value, BinaryTagValue):
        return f"(Binary data {value.byte_count} bytes{hint})"
    if isinstance(value, list):
        return list_separator.join(scalar_text(item, hint=hint) for item in value)
    if value is None:
        return ""
    return number_text(value) if isinstance(value, float) else str(value)


# a structure that is written, with text only
type PlainData = str | list[PlainData] | dict[str, PlainData]


def as_structure(value: TagValue) -> TagValue:
    """With -struct, ExifTool prints a plain list like one of structures."""
    if isinstance(value, BinaryTagListValue):
        return StructureValue([*value.items])
    return StructureValue([*value]) if isinstance(value, list) else value


def number_text(value: float) -> str:
    """Return a number as Perl does, with at most 15 significant digits."""
    return f"{value:.15g}" if isinstance(value, float) else str(value)


def serialized(value: StructuredData | PlainData, closing: str = "", *, hint: str = "") -> str:
    """Return a structure as one string, such as ``{City=London,Tags=[a,b]}``.

    A bar stands before each character that would end a value: ``closing`` is one of them.
    """
    if style := _structure_format.get():
        return _serialized_json(value, hint=hint, has_quotes=style == "JSONQ")
    if isinstance(value, dict):
        fields = (f"{name}={serialized(item, '}', hint=hint)}" for name, item in value.items())
        return f"{{{','.join(fields)}}}"
    if isinstance(value, list):
        return f"[{','.join(serialized(item, ']', hint=hint) for item in value)}]"
    text = scalar_text(value, hint=hint)
    text = re.sub(f"[{re.escape(closing)},|]", lambda match: f"|{match[0]}", text)
    return re.sub(r"^([\s\[{])", r"|\1", text)
