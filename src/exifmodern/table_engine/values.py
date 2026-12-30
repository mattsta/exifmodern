"""Read typed values from binary data, as ExifTool's ReadValue does.

Source: ../exiftool/lib/Image/ExifTool.pm, sub ReadValue and the Get... functions.
Text and undefined data are Perl byte strings: one character for each byte.
"""

from __future__ import annotations

lazy import math
lazy import struct
lazy from dataclasses import field
lazy from os import SEEK_END
lazy from typing import BinaryIO, Literal

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    VmScalar,
)
lazy from exifmodern.safe_expression.vm import perl_string

type ByteOrder = Literal["II", "MM"]
type RawValue = str | int | float
type FileData = bytes | FileContent
# a value, a list or the fields of a structure
type StructureItem = VmScalar | list[StructureItem] | dict[str, StructureItem]

FORMAT_SIZES = {
    "int8s": 1,
    "int8u": 1,
    "int16s": 2,
    "int16u": 2,
    "int16uRev": 2,
    "int32s": 4,
    "int32u": 4,
    "int32uRev": 4,
    "int64s": 8,
    "int64u": 8,
    "rational32s": 4,
    "rational32u": 4,
    "rational64s": 8,
    "rational64u": 8,
    "fixed16s": 2,
    "fixed16u": 2,
    "fixed32s": 4,
    "fixed32u": 4,
    "fixed64s": 8,
    "float": 4,
    "double": 8,
    "extended": 10,
    "unicode": 2,
    "complex": 8,
    "string": 1,
    "binary": 1,
    "undef": 1,
    "ifd": 4,
    "ifd64": 8,
    "ue7": 1,
    "utf8": 1,
}
_STRUCT_CODES = {
    "int8s": "b",
    "int8u": "B",
    "int16s": "h",
    "int16u": "H",
    "int32s": "i",
    "int32u": "I",
    "int64s": "q",
    "int64u": "Q",
    "ifd": "I",
    "ifd64": "Q",
    "float": "f",
    "double": "d",
}
_REVERSED = {"int16uRev": "H", "int32uRev": "I"}
# format: (struct code of each half, significant digits)
_RATIONALS = {
    "rational32s": ("h", 7),
    "rational32u": ("H", 7),
    "rational64s": ("i", 10),
    "rational64u": ("I", 10),
}
# format: (struct code, value of one, decimal places kept)
_FIXED = {
    "fixed16s": ("h", 0x100, 1e3),
    "fixed16u": ("H", 0x100, 1e3),
    "fixed32s": ("i", 0x10000, 1e5),
    "fixed32u": ("I", 0x10000, 1e5),
    "fixed64s": ("q", 1 << 32, 1e10),
}

_BLOCK = 0x10000


class FileContent:
    """A file's bytes, read only where they are used: ``content[start:end]``.

    A memory map would do the same, but reading through one changes the file's access time.
    """

    def __init__(self, file: BinaryIO) -> None:
        self._file = file
        self._size = file.seek(0, SEEK_END)

    def __len__(self) -> int:
        return self._size

    def __getitem__(self, part: slice[int, int, None]) -> bytes:
        start, stop, _step = part.indices(self._size)
        self._file.seek(start)
        return self._file.read(max(0, stop - start))

    def resource_fork(self) -> bytes | None:
        """Return the second part that a file can have on macOS, if that can be read."""
        try:
            with open(f"{self._file.name}/..namedfork/rsrc", "rb") as file:  # noqa: PTH123
                return file.read()
        except AttributeError, OSError:
            return None


@dataclass(slots=True)
class Stream:
    """A place in a file, or in other data, that moves on with each read."""

    data: FileData
    position: int = 0

    def read(self, size: int) -> bytes:
        piece = self.data[self.position : self.position + size]
        self.position += len(piece)
        return piece

    def read_line(self, end: bytes) -> bytes:
        """Read up to and with ``end``, or to the end of the data."""
        start, line = self.position, b""
        while piece := self.data[start + len(line) : start + len(line) + _BLOCK]:
            searched = max(0, len(line) - len(end) + 1)
            line += piece
            if (found := line.find(end, searched)) >= 0:
                line = line[: found + len(end)]
                break
        self.position = start + len(line)
        return line


def read_value(
    data: bytes,
    offset: int,
    format_name: str,
    count: int | None,
    size: int,
    byte_order: ByteOrder,
) -> tuple[RawValue | None, str | None]:
    """Return a value and, for rational numbers, its fractions as text.

    Several values are joined by spaces. ``count`` is ``None`` to use all of ``size``. The
    value is ``None`` when there is not enough data for one item.
    """
    length = FORMAT_SIZES.get(format_name, 1)
    if not count:
        if count is not None or size < length:
            return "", None
        count = size // length
    if length * count > size:
        count = size // length
        if count < 1:
            return None, None
    end = offset + count * length
    if offset < 0 or end > len(data):
        return None, None
    values, rationals = _unpack(data[offset:end], format_name, count, byte_order)
    value = values[0] if len(values) == 1 else " ".join(map(perl_string, values))
    return value, " ".join(rationals) if rationals else None


def _unpack(
    data: bytes, format_name: str, count: int, byte_order: ByteOrder
) -> tuple[list[RawValue], list[str]]:
    prefix = "<" if byte_order == "II" else ">"
    if code := _STRUCT_CODES.get(format_name):
        return list(struct.unpack(f"{prefix}{count}{code}", data)), []
    if rational := _RATIONALS.get(format_name):
        code, digits = rational
        numbers = struct.unpack(f"{prefix}{count * 2}{code}", data)
        pairs = list(zip(numbers[::2], numbers[1::2], strict=True))
        return [_ratio(n, d, digits) for n, d in pairs], [f"{n}/{d}" for n, d in pairs]
    if fixed := _FIXED.get(format_name):
        code, one, scale = fixed
        numbers = struct.unpack(f"{prefix}{count}{code}", data)
        return [int(n / one * scale + (-0.5 if n < 0 else 0.5)) / scale for n in numbers], []
    if code := _REVERSED.get(format_name):
        other = ">" if byte_order == "II" else "<"
        return list(struct.unpack(f"{other}{count}{code}", data)), []
    if format_name == "extended":
        items = (data[at : at + 10] for at in range(0, count * 10, 10))
        return [_extended(item if byte_order == "MM" else item[::-1]) for item in items], []
    text = data.decode("latin-1")
    return [text.partition("\0")[0] if format_name == "string" else text], []


def _extended(data: bytes) -> float:
    """Return a number of 80 bits. Source: sub GetExtended."""
    exponent = int.from_bytes(data[:2])
    try:
        value = math.ldexp(int.from_bytes(data[2:]), (exponent & 0x7FFF) - 16383 - 63)
    except OverflowError:
        value = math.inf
    return -value if exponent & 0x8000 else value


def _ratio(numerator: int, denominator: int, digits: int) -> str:
    if not denominator:
        return "inf" if numerator else "undef"
    return f"{numerator / denominator:.{digits}g}"


def get_integer(data: bytes | bytearray, offset: int, length: int, byte_order: ByteOrder) -> int:
    """Read an unsigned integer. Data past the end counts as zero, as in Perl."""
    piece = data[offset : offset + length] if offset >= 0 else b""
    if len(piece) < length:
        return 0
    return int.from_bytes(piece, "little" if byte_order == "II" else "big")


@dataclass(slots=True)
class PathPart:
    """A property around a value, and its places in the lists that it holds.

    A place is a number, after a digit that tells how many digits it has.
    """

    name: str
    places: list[str] = field(default_factory=list)
