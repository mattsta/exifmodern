"""``pack`` / ``unpack`` and fixed-width binary reads.

Binary data travels through the VM as Perl does it: a string with one character per byte.
"""

from __future__ import annotations

import math
import struct
from collections.abc import Sequence
from typing import Literal

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.errors import SafeExpressionLimitError, SafeExpressionVmError
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    BinaryReadKind,
    ScalarReferenceValue,
    VmScalar,
    VmValue,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.pack_template import (
    STRING_CODES,
    TemplateGroup,
    TemplateItem,
    TemplatePart,
    parse_pack_template,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import (
    format_number,
    to_integer,
    to_number,
    to_string,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.sprintf import character

type ByteOrder = Literal["little", "big"]

_INTEGER_WIDTHS = {
    "c": 1, "C": 1, "n": 2, "v": 2, "s": 2, "S": 2,
    "N": 4, "V": 4, "l": 4, "L": 4, "q": 8, "Q": 8,
}  # fmt: skip
_SIGNED_CODES = frozenset("cslq")
_FLOAT_FORMATS = {"f": "f", "d": "d"}
_READ_FORMATS: dict[BinaryReadKind, str] = {
    "uint8": "B",
    "int16": "h",
    "uint16": "H",
    "int32": "i",
    "uint32": "I",
    "float32": "f",
    "float64": "d",
}


def to_bytes(value: VmValue) -> bytes:
    """Read a binary string, rejecting characters that do not fit in a byte."""
    text = to_string(value)
    try:
        return text.encode("latin-1")
    except UnicodeEncodeError as error:
        raise SafeExpressionVmError(
            f"Wide character U+{ord(text[error.start]):04X} in binary data."
        ) from error


def byte_order(value: VmValue) -> ByteOrder:
    text = to_string(value)
    if text == "II":
        return "little"
    if text == "MM":
        return "big"
    raise SafeExpressionVmError(f"$byte_order must be 'II' or 'MM', got {text!r}.")


def read_binary_value(
    value: VmValue, offset: int, kind: BinaryReadKind, order: ByteOrder
) -> int | float | None:
    """Read one number, or return ``None`` if too few bytes remain at ``offset``."""
    source = value.value if isinstance(value, ScalarReferenceValue) else value
    data = to_bytes(source)
    layout = struct.Struct(("<" if order == "little" else ">") + _READ_FORMATS[kind])
    # ExifTool unpacks these kinds in place, where a bad offset is fatal, and copies the
    # bytes for the others, where it is not.
    is_fatal = offset > len(data) and kind in {"uint8", "uint16", "uint32"}
    if is_fatal:
        raise SafeExpressionVmError("'x' outside of string in unpack.")
    if offset < 0:
        raise SafeExpressionVmError(
            f"Offset {offset} is outside {len(data)} bytes of data."
        )
    if offset + layout.size > len(data):
        return None
    result = layout.unpack_from(data, offset)[0]
    assert isinstance(result, (int, float))
    return result


def pack_int16(value: VmValue, order: ByteOrder) -> str:
    number = to_number(value)
    if not math.isfinite(number):
        raise SafeExpressionVmError(f"Cannot pack {format_number(number)} with 'n'.")
    unsigned = number + 0x10000 if number < 0 else number
    return (to_integer(unsigned) & 0xFFFF).to_bytes(2, order).decode("latin-1")


def unpack_binary(template: str, value: VmValue, max_items: int) -> list[VmScalar]:
    values: list[VmScalar] = []
    _unpack_parts(parse_pack_template(template), to_bytes(value), 0, values, max_items)
    return values


def _unpack_parts(
    parts: Sequence[TemplatePart],
    data: bytes,
    offset: int,
    values: list[VmScalar],
    max_items: int,
) -> int:
    """Append what the parts of a template read, and return the offset after it."""
    for part in parts:
        if isinstance(part, TemplateGroup):
            offset = _unpack_group(part, data, offset, values, max_items)
        elif part.code in STRING_CODES:
            text_value, offset = _unpack_text(part, data, offset)
            values.append(text_value)
        elif part.code in "xX":
            offset = _skip(part, data, offset)
        else:
            offset = _unpack_numbers(part, data, offset, values)
        if len(values) > max_items:
            raise SafeExpressionLimitError("unpack produced too many values.")
    return offset


def _unpack_group(
    group: TemplateGroup,
    data: bytes,
    offset: int,
    values: list[VmScalar],
    max_items: int,
) -> int:
    """A counted group goes on at the end of the data, where its items are empty."""
    for _ in range(len(data) - offset if group.repeat_all else _count(group)):
        before = offset, len(values)
        offset = _unpack_parts(group.items, data, offset, values, max_items)
        is_at_end = group.repeat_all and offset == len(data)
        if is_at_end or (offset, len(values)) == before:
            break
    return offset


def _count(part: TemplatePart, default: int = 1) -> int:
    return default if part.count is None else part.count


def _skip(item: TemplateItem, data: bytes, offset: int) -> int:
    if item.code == "X":
        moved = offset - (0 if item.repeat_all else _count(item))
        if moved < 0:
            raise SafeExpressionVmError("'X' outside of string in unpack.")
        return moved
    if item.repeat_all:
        return len(data)
    if offset + _count(item) > len(data):
        raise SafeExpressionVmError("'x' outside of string in unpack.")
    return offset + _count(item)


def _unpack_text(item: TemplateItem, data: bytes, offset: int) -> tuple[str, int]:
    available = len(data) - offset
    if item.code in "HhBb":
        per_byte = 2 if item.code in "Hh" else 8
        digits = available * per_byte if item.repeat_all else _count(item)
        used = min((digits + per_byte - 1) // per_byte, available)
        chunk = data[offset : offset + used]
        if item.code in "Hh":
            pairs = (f"{byte:02x}" for byte in chunk)
        else:
            pairs = (f"{byte:08b}" for byte in chunk)
        text = "".join(pair if item.code in "HB" else pair[::-1] for pair in pairs)
        return text[:digits], offset + used
    length = available if item.repeat_all else min(_count(item), available)
    text = data[offset : offset + length].decode("latin-1")
    if item.code == "Z":
        terminator = text.find("\0")
        if terminator >= 0:
            if item.repeat_all:
                length = terminator + 1
            text = text[:terminator]
    elif item.code == "A":
        text = text.rstrip(" \0\t\n\r\f\v")
    return text, offset + length


def _unpack_numbers(
    item: TemplateItem, data: bytes, offset: int, values: list[VmScalar]
) -> int:
    code = item.code
    is_float = code in _FLOAT_FORMATS
    width = struct.calcsize(f"<{code}") if is_float else _INTEGER_WIDTHS[code]
    available = (len(data) - offset) // width
    count = available if item.repeat_all else min(_count(item), available)
    for position in range(offset, offset + count * width, width):
        chunk = data[position : position + width]
        if is_float:
            prefix = "<" if item.byte_order == "little" else ">"
            values.append(struct.unpack(f"{prefix}{code}", chunk)[0])
        else:
            values.append(
                int.from_bytes(chunk, item.byte_order, signed=code in _SIGNED_CODES)
            )
    return offset + count * width


def pack_binary(template: str, values: Sequence[VmScalar], max_length: int) -> str:
    packer = _Packer(values, max_length)
    packer.add(parse_pack_template(template))
    return "".join(packer.output)


class _Packer:
    """Puts values together, in the order in which a template asks for them."""

    def __init__(self, values: Sequence[VmScalar], max_length: int) -> None:
        self.output: list[str] = []
        self._remaining = list(reversed(values))
        self._length = 0
        self._max_length = max_length

    def add(self, parts: Sequence[TemplatePart]) -> None:
        for part in parts:
            if isinstance(part, TemplateGroup):
                self._add_group(part)
                continue
            if _count(part) > self._max_length:
                raise SafeExpressionLimitError("pack field is too long.")
            if part.code == "X":
                self._go_back(0 if part.repeat_all else _count(part))
                continue
            piece = self._piece(part)
            self._length += len(piece)
            if self._length > self._max_length:
                raise SafeExpressionLimitError("pack result is too long.")
            self.output.append(piece)

    def _add_group(self, group: TemplateGroup) -> None:
        for _ in range(len(self._remaining) if group.repeat_all else _count(group)):
            before = len(self._remaining), self._length
            self.add(group.items)
            is_at_end = group.repeat_all and not self._remaining
            if is_at_end or (len(self._remaining), self._length) == before:
                break

    def _go_back(self, count: int) -> None:
        kept = self._length - count
        if kept < 0:
            raise SafeExpressionVmError("'X' outside of string in pack.")
        self.output, self._length = ["".join(self.output)[:kept]], kept

    def _next(self) -> VmScalar:
        return self._remaining.pop() if self._remaining else None

    def _piece(self, item: TemplateItem) -> str:
        if item.code == "x":
            return "\0" * (0 if item.repeat_all else _count(item))
        if item.code in STRING_CODES:
            return _pack_text(item, to_string(self._next()))
        count = len(self._remaining) if item.repeat_all else _count(item)
        return "".join(_pack_number(item, self._next()) for _ in range(count))


def _pack_text(item: TemplateItem, text: str) -> str:
    if item.code in "aAZ":
        if item.repeat_all:
            return text + "\0" if item.code == "Z" else text
        size = _count(item)
        if item.code == "Z":
            return text[: max(size - 1, 0)].ljust(size, "\0")
        return text[:size].ljust(size, " " if item.code == "A" else "\0")
    per_byte = 2 if item.code in "Hh" else 8
    digits = len(text) if item.repeat_all else _count(item)
    text = text[:digits].ljust(-(-digits // per_byte) * per_byte, "0")
    packed: list[str] = []
    for index in range(0, len(text), per_byte):
        group = text[index : index + per_byte]
        if item.code in "hb":
            group = group[::-1]
        if per_byte == 8:
            packed.append(chr(int("".join(str(ord(c) & 1) for c in group), 2)))
        else:
            packed.append(chr(_nibble(group[0]) << 4 | _nibble(group[1])))
    return "".join(packed)


def _nibble(digit: str) -> int:
    """Perl packs letters by their low bits, so even non-hex digits have a value."""
    code = ord(digit)
    return (code + 9) & 0xF if digit.isascii() and digit.isalpha() else code & 0xF


def _pack_number(item: TemplateItem, value: VmScalar) -> str:
    code = item.code
    number = to_number(value)
    if code not in _FLOAT_FORMATS and not math.isfinite(number):
        raise SafeExpressionVmError(
            f"Cannot pack {format_number(number)} with {code!r}."
        )
    if code in "UW":
        return character(to_integer(value))
    if code in _FLOAT_FORMATS:
        prefix = "<" if item.byte_order == "little" else ">"
        number = float(number)
        try:
            packed = struct.pack(f"{prefix}{code}", number)
        except OverflowError:
            packed = struct.pack(
                f"{prefix}{code}", float("inf") * (1 if number > 0 else -1)
            )
        return packed.decode("latin-1")
    width = _INTEGER_WIDTHS[code]
    mask = (1 << (8 * width)) - 1
    return (to_integer(value) & mask).to_bytes(width, item.byte_order).decode("latin-1")
