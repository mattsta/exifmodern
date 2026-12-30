"""Offsets in data that is still being put together. Source: lib/Image/ExifTool/Fixup.pm."""

from __future__ import annotations

lazy from collections.abc import Iterator
lazy from dataclasses import field
lazy from typing import Literal

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.values import ByteOrder


@dataclass(frozen=True, slots=True)
class PointerKind:
    byte_order: ByteOrder
    # what the pointer leads to, such as "PreviewImage", if somebody has to know later
    marker: str = ""
    size: int = 4

    def get(self, data: bytearray, position: int, *, signed: bool = False) -> int:
        piece = data[position : position + self.size]
        order: Literal["little", "big"] = "little" if self.byte_order == "II" else "big"
        return int.from_bytes(piece, order, signed=signed)

    def set(self, data: bytearray, position: int, value: int) -> None:
        order: Literal["little", "big"] = "little" if self.byte_order == "II" else "big"
        mask = (1 << self.size * 8) - 1
        data[position : position + self.size] = (value & mask).to_bytes(self.size, order)


@dataclass(slots=True, eq=False)
class Fixup:
    """The places of pointers in a block of data, and in the blocks inside it.

    When the block is put at another place, ``start`` moves the pointers and what they point to,
    and ``shift`` moves only what they point to.
    """

    start: int = 0
    shift: int = 0
    _pointers: dict[PointerKind, list[int]] = field(default_factory=dict)
    _inner: list[Fixup] = field(default_factory=list)

    def copy(self) -> Fixup:
        return Fixup(
            self.start,
            self.shift,
            {kind: [*positions] for kind, positions in self._pointers.items()},
            [inner.copy() for inner in self._inner],
        )

    def add(self, position: int, kind: PointerKind) -> None:
        self._pointers.setdefault(kind, []).append(position)

    def include(self, inner: Fixup) -> None:
        self._inner.append(inner)

    def apply(self, data: bytearray) -> None:
        """Change the pointers in ``data``, and count all of them as this block's own."""
        shift = self.shift + self.start
        if self.start or shift:
            for kind, positions in self._pointers.items():
                positions[:] = [position + self.start for position in positions]
                if shift:
                    for position in positions:
                        kind.set(data, position, kind.get(data, position, signed=True) + shift)
        for inner in self._inner:
            inner.start += self.start
            inner.shift += self.shift
            inner.apply(data)
            for kind, positions in inner._pointers.items():
                self._pointers.setdefault(kind, []).extend(positions)
            inner._pointers = {}
        self._inner = []
        self.start = self.shift = 0

    def is_empty(self) -> bool:
        """Whether this block has no pointers of its own."""
        return not any(self._pointers.values())

    def keep_only(self, marker: str) -> None:
        """Forget the pointers of this block that lead to something else."""
        self._pointers = {
            kind: found for kind, found in self._pointers.items() if kind.marker == marker
        }

    def has_marker(self, marker: str) -> bool:
        return any(True for _ in self._marked(marker, 0))

    def set_pointers(self, data: bytearray, marker: str, value: int) -> None:
        for kind, position in self._marked(marker, 0):
            kind.set(data, position, value)

    def pointers(self, data: bytearray, marker: str) -> list[int]:
        return [kind.get(data, position) for kind, position in self._marked(marker, 0)]

    def _marked(self, marker: str, start: int) -> Iterator[tuple[PointerKind, int]]:
        start += self.start
        for kind, positions in self._pointers.items():
            if kind.marker == marker:
                yield from ((kind, position + start) for position in positions)
        for inner in self._inner:
            yield from inner._marked(marker, start)
