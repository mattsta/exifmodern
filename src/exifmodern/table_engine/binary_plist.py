"""Read Apple property lists in their binary form.

Source: ../exiftool/lib/Image/ExifTool/PLIST.pm, subs ProcessBinaryPLIST and ExtractObject. This
does not use ``plistlib``, because ExifTool gets what it can from a damaged list.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Callable
lazy from dataclasses import field

lazy from exifmodern.exiftool_compat.core import convert_unix_time
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
)
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.values import StructureItem, get_integer, read_value

# stores the value of a key: its complete name, the value, and whether that has a date
type StoreValue = Callable[[str, StructureItem, bool], None]

_TRAILER_SIZE = 32
_MAX_DEPTH = 100
# a list may contain itself, or others many times, which can make it huge
_MAX_OBJECTS = 1_000_000
_SIZES = frozenset({1, 2, 3, 4, 8})
_REAL_FORMATS = {4: "float", 8: "double"}
_CONSTANTS = {0x00: "<null>", 0x08: "False", 0x09: "True", 0x0F: "<fill>"}
_GUID_SIZE = 16
_LARGE = 1_000_000
# seconds from the epoch of Unix to that of property lists, in 2001
_EPOCH = 11323 * 24 * 3600


@dataclass(slots=True)
class BinaryPlist:
    """A list whose keys go to ``store``, or make up a structure without that."""

    data: bytes
    store: StoreValue | None = None
    # called with a problem that does not end reading
    warn: Callable[[str], bool] | None = None
    # whether to read large data, and not only tell their size
    reads_large_data: bool = True
    _places: list[int] = field(default_factory=list)
    _reference_size: int = 0
    _position: int = 0
    _objects: int = 0
    _has_date: bool = False

    def read(self) -> StructureItem:
        """Return the value at the top, or ``None`` if there is none."""
        trailer = self.data[-_TRAILER_SIZE:]
        if len(trailer) < _TRAILER_SIZE:
            return None
        size, self._reference_size = trailer[6], trailer[7]
        count, top, start = (get_integer(trailer, at, 8, "MM") for at in (8, 16, 24))
        if top >= count or size not in _SIZES or self._reference_size not in _SIZES:
            return None
        table = self.data[start : start + size * count]
        if len(table) < size * count:
            return None
        self._places = [int.from_bytes(table[at : at + size]) for at in range(0, len(table), size)]
        self._position = self._places[top]
        return self._object("", 0)

    def _take(self, size: int) -> bytes | None:
        piece = self.data[self._position : self._position + size]
        self._position += len(piece)
        return piece if len(piece) == size else None

    def _object(self, parent: str, depth: int) -> StructureItem:
        """Read the object at the current position. Source: sub ExtractObject."""
        self._objects += 1
        if self._objects > _MAX_OBJECTS:
            if self.warn is not None:
                self.warn("Too many objects in PLIST")
            return None
        head = self._take(1)
        if not head:
            return None
        kind, size = head[0] >> 4, head[0] & 0x0F
        match kind:
            case 0:
                return _CONSTANTS.get(size)
            case 1:
                content = self._take(1 << size) if 1 << size in _SIZES else None
                return None if content is None else int.from_bytes(content)
            case 2 | 3:
                return self._number(1 << size, is_date=kind == 3)
            case 8:
                return self._identifier(size + 1)
        if size == 0x0F:
            # the size is an object of its own
            long_size = perl_string(_scalar(self._object("", depth + 1)))
            if not re.fullmatch(r"\d+", long_size, re.ASCII):
                return None
            size = int(long_size)
        match kind:
            case 4:
                if size >= _LARGE and not self.reads_large_data:
                    return ScalarReferenceValue(f"Binary data {size} bytes")
                content = self._take(size)
                return None if content is None else ScalarReferenceValue(content.decode("latin-1"))
            case 5:
                content = self._take(size)
                return None if content is None else content.decode("latin-1")
            case 6:
                content = self._take(size * 2)
                return (
                    None
                    if content is None
                    else decode_text(content.decode("latin-1"), "UTF16", "MM")
                )
            case 10 | 12 | 13:
                return self._collection(size, parent, depth, has_keys=kind == 13)
            case _:
                return None

    def _number(self, size: int, *, is_date: bool) -> StructureItem:
        if size not in _REAL_FORMATS:
            return None
        content = self._take(size)
        if content is None:
            return None
        value, _ = read_value(content, 0, _REAL_FORMATS[size], 1, size, "MM")
        if not is_date or not isinstance(value, (int, float)):
            return value
        self._has_date = True
        return convert_unix_time([value + _EPOCH, 1])

    def _identifier(self, size: int) -> StructureItem:
        content = self._take(size)
        if content is None:
            return None
        if size in _SIZES:
            return int.from_bytes(content)
        if size != _GUID_SIZE:
            return f"0x{content.hex()}"
        text = (content[3::-1] + content[5:3:-1] + content[7:5:-1] + content[8:]).hex().upper()
        return "-".join((text[:8], text[8:12], text[12:16], text[16:20], text[20:]))

    def _collection(self, size: int, parent: str, depth: int, *, has_keys: bool) -> StructureItem:
        if depth >= _MAX_DEPTH:
            if self.warn is not None:
                self.warn("Deep recursion in PLIST")
            return None
        width = self._reference_size
        content = self._take(size * width * (2 if has_keys else 1))
        if content is None:
            return None
        references = [
            int.from_bytes(content[at : at + width]) for at in range(0, len(content), width)
        ]
        if any(reference >= len(self._places) for reference in references):
            return 0
        if has_keys:
            return self._dictionary(references, parent, depth)
        items: list[StructureItem] = []
        for reference in references:
            self._position = self._places[reference]
            item = self._object(parent, depth + 1)
            if item is not None and not isinstance(item, dict):
                items.append(item)
        return items

    def _dictionary(self, references: list[int], parent: str, depth: int) -> StructureItem:
        """Read a dictionary. Its result is empty if the values are stored as tags."""
        if len(parent) > 1000:
            if self.warn is not None:
                self.warn("Possible deep recursion while parsing PLIST")
            return None
        size, result = len(references) // 2, dict[str, StructureItem]()
        for index in range(size):
            self._position = self._places[references[index]]
            key = perl_string(_scalar(self._object("", depth + 1)))
            if not key:
                continue
            self._position = self._places[references[index + size]]
            name = f"{parent}/{key}" if parent else key
            self._has_date = False
            value = self._object(name, depth + 1)
            if value is None:
                continue
            if self.store is None:
                result[_field_name(key, index)] = value
            elif not isinstance(value, dict):
                self.store(name, value, self._has_date)
        return result


def _scalar(value: StructureItem) -> str | int | float | None:
    return value if isinstance(value, (str, int, float)) else None


def _field_name(key: str, index: int) -> str:
    """Return the name for a field of a structure, which allows fewer characters."""
    if not re.fullmatch(r"[-_a-zA-Z0-9]+", key):
        return f"Tag{index}"
    return key if re.match(r"[_a-zA-Z]", key) else f"_{key}"
