"""Move the media data of a movie, and correct the offsets that lead to it.

Source: the end of sub WriteQuickTime in lib/Image/ExifTool/WriteQuickTime.pl.
"""

from __future__ import annotations

lazy from collections.abc import Iterator
lazy from enum import Enum
lazy from typing import BinaryIO

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.values import FileData
lazy from exifmodern.write_engine.files import copy_data
lazy from exifmodern.write_engine.writer import Writer

_LARGEST_INT32 = 0xFFFFFFFF
# of the table that Canon's CR3 files have for some of their atoms: the header of its atom and
# the number of entries, then for each entry its number, an offset and a size
_TABLE_HEADER, _TABLE_ENTRY = 12, 20
_UUID_END = 24
_XMP, _PREVIEW, _MEDIA = 1, 2, 3
_TABLE_NUMBERS = {
    bytes.fromhex("be7acfcb97a942e89c71999491e3afac"): _XMP,
    bytes.fromhex("eaf42b5e1c984b88b9fbb7dc406e4d16"): _PREVIEW,
    bytes.fromhex("5766b829bb6a47c5bcfb8b9f2260d06d"): 5,
}


class MovieError(Exception):
    """The movie cannot be written. The writer has the message."""


class PlaceKind(Enum):
    """What is at a place that has to do with offsets."""

    # a table of offsets with 4 or 8 bytes each
    TABLE = "stco"
    WIDE_TABLE = "co64"
    # a single offset, of an item or a block of GPS data
    OFFSET = "offset"
    # the table of a CR3 file, and the atoms that it lists
    CANON_TABLE = "CTBO"
    UUID = "uuid"


@dataclass(slots=True)
class Place:
    """Where offsets are in the new data, or an atom that others point to."""

    kind: PlaceKind
    # the name for messages
    tag: str
    position: int
    length: int
    # what is added to the offset to find the data
    base: int = 0
    item: int | None = None


@dataclass(slots=True)
class Chunk:
    """A part of the media data. Only the first one of an "mdat" atom has the ``header``."""

    start: int
    # zero for the end of the file
    end: int
    header: bytes = b""
    new_start: int = 0
    # new data instead of that in the file, for an item
    data: bytes | None = None
    # the number of that item
    item: int | None = None

    @property
    def size(self) -> int:
        return self.end - self.start if self.data is None else len(self.data)


@dataclass(slots=True)
class MediaEdit:
    """Replace a part of the media data, or add to it if there is no place yet."""

    start: int = 0
    end: int = 0
    data: bytes | None = None
    item: int | None = None


class MediaMover:
    """Knows the new places of the media data that follows ``output``."""

    def __init__(
        self, writer: Writer, output: bytearray, places: list[Place], chunks: list[Chunk]
    ) -> None:
        self._writer = writer
        self._output = output
        self._places = places
        self.chunks = chunks

    def _fail(self, message: str) -> MovieError:
        self._writer.error(message)
        return MovieError(message)

    def move(self, edits: list[MediaEdit]) -> None:
        """Apply edits, and correct all offsets."""
        if not self.chunks:
            if any(place.kind is not PlaceKind.UUID for place in self._places):
                raise self._fail("Media data referenced but not found")
            if self._writer.kind != "MIF3":
                self._writer.warn("No media data", 1)
        for edit in edits:
            self._apply(edit)
        position = len(self._output)
        for chunk in self.chunks:
            position += len(chunk.header)
            chunk.new_start = position
            position += chunk.size
        for place in self._places:
            match place.kind:
                case PlaceKind.UUID:
                    continue
                case PlaceKind.CANON_TABLE:
                    if not self._correct_canon_table(place):
                        break
                case _:
                    self._correct(place)

    # --- edits -------------------------------------------------------------------------

    def _apply(self, edit: MediaEdit) -> None:
        for index, chunk in enumerate(self.chunks):
            # one that was added by another edit stays
            if chunk.item is not None or not _is_inside(edit, chunk):
                continue
            if not edit.start:
                edit.start = edit.end = chunk.start
            elif edit.start < chunk.start or (chunk.end and edit.end > chunk.end):
                raise self._fail("ItemInfo runs across mdat boundary")
            grown = len(edit.data or b"") - (edit.end - edit.start)
            if grown:
                self._grow_atom(index, grown)
            self.chunks[index : index + 1] = self._split(chunk, edit)
            self._writer.changes += 1
            return
        self._writer.error("Internal error modifying mdat")

    def _grow_atom(self, index: int, size: int) -> None:
        """Change the size in the header of the atom that a chunk is in."""
        while not self.chunks[index].header:
            index -= 1
        first = self.chunks[index]
        header, width = first.header, 8 if len(first.header) > 8 else 4
        old = int.from_bytes(header[-width:] if width > 4 else header[:4])
        if not old:
            # it goes to the end of the file
            return
        if width == 4 and old + size > _LARGEST_INT32:
            raise self._fail("Can't yet grow mdat across 4GB boundary")
        new = (old + size).to_bytes(width)
        first.header = header[:-width] + new if width > 4 else new + header[4:]

    def _split(self, chunk: Chunk, edit: MediaEdit) -> list[Chunk]:
        """Return a chunk without the old part, and with the new one."""
        added = Chunk(edit.start, edit.end, data=edit.data, item=edit.item)
        parts = [] if edit.data is None else [added]
        if edit.start > chunk.start:
            # what is left after it may be empty, but an offset can lead there
            rest = Chunk(edit.end, chunk.end)
            chunk.end = edit.start
            return [chunk, *parts, rest]
        if parts:
            added.header, chunk.header = chunk.header, b""
            if edit.item:
                self._point_to(edit.item, chunk.start)
        chunk.start = edit.end
        return [*parts, chunk]

    def _point_to(self, item: int, position: int) -> None:
        """Let the offset of an item lead to a place in the old file, to move with that."""
        places = [place for place in self._places if place.item == item]
        for place in places:
            self._output[place.position : place.position + place.length] = position.to_bytes(
                place.length
            )
        if len(places) != 1:
            self._writer.error("Internal error updating chunk offsets")

    # --- offsets -----------------------------------------------------------------------

    def _correct(self, place: Place) -> None:
        output, start, end = self._output, place.position, place.position + place.length
        width = 8 if place.kind is PlaceKind.WIDE_TABLE else 4
        if place.kind is PlaceKind.OFFSET:
            width = place.length
        else:
            if place.length < 8:
                return
            count = int.from_bytes(output[start + 4 : start + 8])
            start += 8
            if start + count * width > end:
                raise self._fail(f"Invalid {place.tag} table")
            end = start + count * width
        for position in range(start, end, width):
            old = int.from_bytes(output[position : position + width])
            new = old + self._shift_of(old + place.base, place)
            if new < 0:
                raise self._fail(f"Error fixing up {place.tag} offset")
            if width == 4 and new > _LARGEST_INT32:
                raise self._fail(f"Can't yet promote {place.tag} offset to 64 bits")
            output[position : position + width] = new.to_bytes(width)

    def _shift_of(self, position: int, place: Place) -> int:
        """Return how far the data at an old position moves."""
        chunks = self.chunks
        for index, chunk in enumerate(chunks):
            start, end = chunk.start, chunk.end
            if chunk.item is not None:
                # only its item leads there, but others may lead to where it is added
                if place.item != chunk.item and (position != start or start == end):
                    continue
            elif (
                position < start
                or (end and position > end)
                or (
                    position == end
                    and index + 1 < len(chunks)
                    and position == chunks[index + 1].start
                )
            ):
                continue
            return chunk.new_start - start
        raise self._fail(f"Chunk offset in {place.tag} atom is outside media data")

    def _correct_canon_table(self, table: Place) -> bool:
        """Correct the table of a CR3 file. Return whether that was possible."""
        output, error = self._output, self._writer.error
        if table.length <= _TABLE_HEADER:
            error("Invalid CTBO atom")
            return False
        if not self.chunks:
            error("Missing CR3 image data")
            return False
        first = table.position + _TABLE_HEADER
        count = int.from_bytes(output[first - 4 : first])
        if table.length < count * _TABLE_ENTRY + _TABLE_HEADER:
            error("Truncated CTBO atom")
            return False
        known = dict(self._listed_atoms())
        # the size of the media data is that of all of it, and stays
        chunk = self.chunks[0]
        known[_MEDIA] = (chunk.new_start - len(chunk.header), -1)
        for entry in range(first, first + count * _TABLE_ENTRY, _TABLE_ENTRY):
            number = int.from_bytes(output[entry : entry + 4])
            is_optional = number in {_XMP, _PREVIEW}
            if not any(output[entry + 12 : entry + 20]) and not is_optional:
                continue
            if number not in known and not is_optional:
                error(f"Can't handle CR3 CTBO ID number {number}")
                break
            position, size = known.get(number, (0, 0))
            output[entry + 4 : entry + 12] = position.to_bytes(8)
            if size >= 0:
                output[entry + 12 : entry + 20] = size.to_bytes(8)
        return True

    def _listed_atoms(self) -> Iterator[tuple[int, tuple[int, int]]]:
        """Yield the number in the table, the place and the size of the atoms that are there."""
        output = self._output
        for place in self._places:
            start = place.position
            # an atom that goes to the end of the file is not in the output
            if (
                place.kind is not PlaceKind.UUID
                or place.length < _UUID_END
                or start + _UUID_END > len(output)
            ):
                continue
            if int.from_bytes(output[start : start + 4]) == 1:
                if place.length < _UUID_END + 8:
                    continue
                start += 8
            number = _TABLE_NUMBERS.get(bytes(output[start + 8 : start + _UUID_END]))
            if number is not None:
                yield number, (place.position, place.length)

    # --- output ------------------------------------------------------------------------

    def check(self, file: FileData) -> None:
        """See whether the file has all of the media data."""
        copied = [chunk for chunk in self.chunks if chunk.data is None and chunk.size > 0]
        if any(chunk.end > len(file) for chunk in copied):
            self._writer.error("Truncated mdat atom")

    def write(self, file: FileData, output: BinaryIO) -> None:
        for chunk in self.chunks:
            output.write(chunk.header)
            if chunk.data is None:
                end = chunk.end or len(file)
                copy_data(file, chunk.start, end - chunk.start, output)
            else:
                output.write(chunk.data)


def _is_inside(edit: MediaEdit, chunk: Chunk) -> bool:
    """Whether an edit is for a chunk. A new part of the data goes to the first one."""
    if not edit.start:
        return True
    if (not chunk.end or edit.start < chunk.end) and edit.end > chunk.start:
        return True
    return edit.start == edit.end and edit.start in {chunk.start, chunk.end}
