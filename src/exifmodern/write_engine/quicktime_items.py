"""Write the metadata that HEIC and AVIF files store as items, in the media data.

Source: lib/Image/ExifTool/WriteQuickTime.pl, subs Handle_iloc and WriteItemInfo.
"""

from __future__ import annotations

lazy import re
lazy import struct
lazy import zlib

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.quicktime_items import Item, Items
lazy from exifmodern.table_engine.tables import tag_table
lazy from exifmodern.write_engine.quicktime_atoms import MovieChanges
lazy from exifmodern.write_engine.quicktime_media import MediaEdit, Place, PlaceKind
lazy from exifmodern.write_engine.writer import JPEG_WRITER, TIFF_WRITER, OldDirectory, Writer

_NAMES = {"Exif": "EXIF", "application/rdf+xml": "XMP"}
_WIDTHS = frozenset({0, 4, 8})
_LARGEST_INT16, _LARGEST_INT32 = 0xFFFF, 0xFFFFFFFF
# before the TIFF header: the length of the rest, and a name
_EXIF_HEADER = b"\0\0\0\x06Exif\0\0"
_TIFF_START = re.compile(rb"MM\0\*|II\*\0")
# of a whole box: its size and name, and four bytes with its version
_BOX_HEADER = 8
_COUNT = 12
_LOCATION_COUNT = 14
_ON_THIS_FILE = 0


class _GivenUpError(Exception):
    """No more metadata is added. The writer has the message."""


@dataclass(frozen=True, slots=True)
class _Layout:
    """The sizes of the numbers in an "iloc" box."""

    version: int
    offset: int
    length: int
    base: int
    index: int

    @classmethod
    def read(cls, data: bytes | bytearray) -> _Layout:
        sizes = int.from_bytes(data[4:6])
        return cls(data[0], *(sizes >> shift & 0xF for shift in (12, 8, 4, 0)))

    @property
    def number(self) -> int:
        """The size of the number of an item, and of how many there are."""
        return 2 if self.version < 2 else 4

    @property
    def has_method(self) -> bool:
        return self.version in {1, 2}


def add_item_places(
    writer: Writer, movie: MovieChanges, data: bytes, start: int, places: list[Place]
) -> bool:
    """Note the offsets in an "iloc" box, whose data is at ``start`` in the output.

    An item has a base and an offset for each of its parts. Only the larger one is changed.
    Return ``False`` if the box is broken.
    """
    if len(data) < 8:
        return False
    layout = _Layout.read(data)
    if not {layout.offset, layout.length, layout.base, layout.index} <= _WIDTHS:
        return False
    position = 6 + layout.number
    if len(data) < position:
        return False

    def number(at: int, size: int) -> int:
        return int.from_bytes(data[at : at + size])

    for index in range(number(6, layout.number)):
        fixed = layout.number + (4 if layout.has_method else 2)
        if position + fixed > len(data):
            return False
        item = number(position, layout.number)
        # other methods count from somewhere that moves along
        is_fixed = layout.has_method and bool(number(position + layout.number, 2) & 0xF)
        position += fixed
        if reference := number(position - 2, 2):
            if reference > len(movie.references):
                writer.error(f"No data reference for iloc entry {index}")
                return False
            kind, flags = movie.references[reference - 1]
            is_fixed = is_fixed or flags != 1 or kind == "rsrc"
        base, base_place = number(position, layout.base), position
        position += layout.base
        if position + 2 > len(data):
            return False
        count = number(position, 2)
        position += 2
        offsets = []
        for _extent in range(count):
            position += layout.index if layout.has_method else 0
            if position + layout.offset + layout.length > len(data):
                return False
            offsets.append((position, number(position, layout.offset)))
            position += layout.offset + layout.length
        if is_fixed:
            continue
        lowest = min((offset for _place, offset in offsets), default=0)
        if lowest > base:
            places += [
                _offset_place(start + place, layout.offset, base, item)
                for place, _offset in offsets
            ]
        elif base:
            places.append(_offset_place(start + base_place, layout.base, lowest, item))
    return True


def _offset_place(position: int, size: int, base: int, item: int) -> Place:
    return Place(PlaceKind.OFFSET, "iloc", position, size, base, item)


def edit_items(
    writer: Writer,
    movie: MovieChanges,
    boxes: dict[str, tuple[int, int]],
    output: bytearray,
    places: list[Place],
) -> list[MediaEdit]:
    """Change the metadata items, and the boxes about them in ``output``.

    Return what changes in the media data.
    """
    if movie.items is None or writer.session.file is None:
        return []
    edits = _ItemEditor(writer, movie.items, boxes, output, places).edit()
    movie.items = None
    return edits


class _ItemEditor:
    def __init__(
        self,
        writer: Writer,
        items: Items,
        boxes: dict[str, tuple[int, int]],
        output: bytearray,
        places: list[Place],
    ) -> None:
        self._writer = writer
        self._session = writer.session
        self._items = items
        self._boxes = boxes
        self._output = output
        self._places = places
        self._edits: list[MediaEdit] = []
        self._has_primary = self._session.fields.get("PrimaryItem") is not None
        # the first item is the main one if nothing says so
        self._primary: int | None = min(items.by_id, default=None)
        if self._has_primary:
            self._primary = int(self._session.text("PrimaryItem"))
        # the highest number so far, and those of groups of items, once new items need them
        self._last = 0
        self._groups: set[int] = set()
        # an item that tells how to show the main one on a screen with more brightness
        self._tone_map: int | None = None
        # what is added to the boxes, by their names
        self._added: dict[str, bytes] = {}
        self._count = 0
        # of a new box for references
        self._reference_version = 0

    def edit(self) -> list[MediaEdit]:
        done = set()
        for number in sorted(self._items.by_id):
            item = self._items.by_id[number]
            if self._primary not in item.refers_to:
                continue
            kind = item.content_type or item.kind
            if kind == "tmap":
                self._tone_map = number
            name = _NAMES.get(kind, "")
            if not name or name not in self._writer.edited:
                continue
            done.add(name)
            if problem := self._problem(item, kind):
                self._writer.warn(problem)
            elif not self._edit_item(number, item, name):
                return []
        try:
            for name in ("EXIF", "XMP"):
                if name not in done and self._writer.added.get(name):
                    self._add_item(name)
        except _GivenUpError:
            pass
        if self._count and not self._add_to_boxes():
            return []
        return self._edits

    def _problem(self, item: Item, kind: str) -> str:
        """Return why an item cannot be changed."""
        if item.is_elsewhere:
            return f"{kind} metadata is not in this file"
        if item.method != _ON_THIS_FILE:
            return f"Can't currently extract {kind} with construction method {item.method}"
        if item.is_protected:
            return f"Can't currently decode protected {kind} metadata"
        if item.encoding and item.encoding != "deflate":
            return f"Can't currently decode {item.encoding} encoded {kind} metadata"
        if not item.extents:
            return f"No Extents for {kind} item"
        return "" if "iloc" in self._boxes else "Missing iloc box"

    # --- items that are there ----------------------------------------------------------

    def _edit_item(self, number: int, item: Item, name: str) -> bool:
        """Write an item again. Return ``False`` if nothing can be written."""
        writer = self._writer
        data, edits = self._read(item)
        compress = self._session.option("Compress")
        if compress is not None and self._session.has_option("Compress") != bool(item.encoding):
            message = f"Can't currently change compression when rewriting {name} in HEIC"
            writer.warn(message, 1)
        if item.encoding:
            writer.say(0, f"  (Inflating stored {name} metadata)")
            inflater = zlib.decompressobj()
            try:
                data = inflater.decompress(data)
            except zlib.error:
                data = b""
            if not inflater.eof:
                writer.warn(f"Error inflating {name} metadata")
                return True
        header = self._header(name, data)
        if header is None:
            return True
        procedure = TIFF_WRITER if name == "EXIF" else ""
        if is_loose := name == "EXIF" and len(header) == 14 and header[4:6] == b"\xff\xe1":
            if {"EXIF", "IFD0"} & writer.values.deleted_groups.keys():
                # new EXIF is written as usual
                header, data = _EXIF_HEADER, b""
            else:
                procedure = JPEG_WRITER
                writer.edited["APP1"] = "JPEG"
        # the header of new data is not in the old one
        start = len(header) if data else 0
        header = b"" if is_loose and data else header
        directory = OldDirectory(data=data, start=start, length=len(data) - start)
        changes = writer.changes
        # they are only warnings, because the file can do without this part
        writer.demoted_errors = 1
        new = self._write(directory, name, procedure)
        if writer.demoted_errors > 1:
            writer.changes, new = changes, None
        writer.demoted_errors = 0
        is_changed = writer.changes != changes
        # this counts when the media data has changed
        writer.changes = changes
        # deleting an empty directory is no change
        if new is None or not is_changed or not (directory.length or new):
            return True
        new = header + new if new else new
        if item.encoding:
            writer.say(0, f"  (Re-deflating new {name} metadata)")
            new = _deflated(new)
        edits[0].data, edits[0].item = new, number
        self._edits += edits
        if not self._set_length(item, len(new)):
            return False
        if len(item.extents) != 1:
            message = f"Can't yet handle {name} in multiple parts. Please submit sample for testing"
            writer.error(message)
        return True

    def _read(self, item: Item) -> tuple[bytes, list[MediaEdit]]:
        """Return the data of an item, and an edit for each part of it."""
        file = self._session.file
        assert file is not None
        data, edits = b"", []
        for extent in item.extents:
            start = item.base + extent.offset
            piece = file[start : start + extent.length]
            if extent.length and not piece:
                break
            data += piece
            edits.append(MediaEdit(start, start + extent.length))
        return data, edits or [MediaEdit()]

    def _header(self, name: str, data: bytes) -> bytes | None:
        """Return what is before the metadata in an item, or ``None`` after a warning."""
        if name == "XMP":
            return b""
        if not data:
            return _EXIF_HEADER
        if _TIFF_START.match(data):
            self._writer.warn("Missing Exif header")
            return b""
        length = 4 + int.from_bytes(data[:4])
        if len(data) < max(length, 4):
            self._writer.warn("Invalid Exif header")
            return None
        return data[:length]

    def _write(self, directory: OldDirectory, name: str, procedure: str) -> bytes | None:
        table = tag_table(f"Image::ExifTool::{'Exif' if name == 'EXIF' else name}::Main")
        return self._writer.write_directory(directory, table, procedure)

    def _set_length(self, item: Item, length: int) -> bool:
        """Store the new length of an item with its first part. Others are empty."""
        start = self._boxes["iloc"][0] + _BOX_HEADER
        for extent in item.extents:
            if extent.length_size != 8 and (extent.length_size != 4 or length > _LARGEST_INT32):
                self._writer.error("Can't yet promote iloc length to 64 bits")
                return False
            size = extent.length_size
            place = start + extent.length_position
            self._output[place : place + size] = length.to_bytes(size)
            length = 0
        return True

    # --- new items ---------------------------------------------------------------------

    def _give_up(self, name: str, reason: str) -> _GivenUpError:
        message = f"Can't create {name}. {reason}"
        self._writer.warn(message)
        return _GivenUpError(message)

    def _add_item(self, name: str) -> None:
        writer, boxes = self._writer, self._boxes
        if missing := [box for box in ("iinf", "iloc") if box not in boxes]:
            what = " and ".join(missing) + " boxes" if len(missing) > 1 else f"{missing[0]} box"
            raise self._give_up(name, f"Missing expected {what}")
        if self._primary is None:
            raise self._give_up(name, "No items to reference")
        if not self._has_primary:
            self._added["hdlr"] = _primary_box(self._primary)
            message = f"Added missing PrimaryItemReference (for item {self._primary})"
            writer.warn(message, 1)
        changes = writer.changes
        procedure = TIFF_WRITER if name == "EXIF" else ""
        data = self._write(OldDirectory(data=b""), name, procedure)
        if data is None or writer.changes == changes:
            return
        if "iref" not in boxes:
            # an empty one that is created below
            start, length = boxes["iinf"]
            boxes["iref"] = (start + length, 0)
            version = self._reference_version = int(self._primary > _LARGEST_INT16)
        else:
            # for a second item, ExifTool finds something else where the new box will be
            place = boxes["iref"][0] + _BOX_HEADER
            version = next(iter(self._output[place : place + 1]), 0)
        number, kind = self._next_number(name, has_wide_references=version != 0), b"Exif\0"
        if name == "EXIF":
            data = _EXIF_HEADER + data
        else:
            kind = b"mime\0application/rdf+xml\0"
            if self._session.has_option("Compress") and data:
                writer.say(0, f"  (Deflating new {name} metadata)")
                data, kind = _deflated(data), kind + b"deflate\0"
        self._add_to("iinf", _entry_box(number, kind))
        self._add_to("iref", self._reference_box(number, version))
        self._add_location(name, number, len(data))
        self._edits.append(MediaEdit(data=data, item=number))
        self._count += 1
        # this counts when the media data has changed
        writer.changes = changes

    def _next_number(self, name: str, *, has_wide_references: bool) -> int:
        """Return a number for a new item that comes after all others."""
        if not self._last:
            self._last = max(self._items.by_id, default=0)
            groups = _group_numbers(self._output, self._boxes.get("grpl"))
            if groups is None:
                raise self._fail("Invalid entity group box")
            self._groups = groups
        self._last += 1
        while self._last in self._groups:
            self._last += 1
        version = self._output[self._boxes["iloc"][0] + _BOX_HEADER]
        largest = _LARGEST_INT32 if has_wide_references and version >= 2 else _LARGEST_INT16
        if self._last > largest:
            raise self._fail(f"Can't create {name}. Item ID too large for iref or iloc")
        return self._last

    def _fail(self, message: str) -> _GivenUpError:
        self._writer.error(message)
        return _GivenUpError(message)

    def _add_to(self, box: str, data: bytes) -> None:
        self._added[box] = self._added.get(box, b"") + data

    def _reference_box(self, number: int, version: int) -> bytes:
        """Say that an item describes the main one, and the one with its brightness."""
        targets = [self._primary or 0]
        targets += [] if self._tone_map is None else [self._tone_map]
        code = "I" if version else "H"
        mask = _LARGEST_INT32 if version else _LARGEST_INT16
        numbers = [number, *targets]
        data = struct.pack(
            f">{code}H{len(targets)}{code}",
            numbers[0] & mask,
            len(targets),
            *(target & mask for target in targets),
        )
        return (len(data) + _BOX_HEADER).to_bytes(4) + b"cdsc" + data

    def _add_location(self, name: str, number: int, length: int) -> None:
        """Add an item to the "iloc" box. Its offset is set when the place is known."""
        start, size = self._boxes["iloc"]
        layout = _Layout.read(self._output[start + _BOX_HEADER : start + _BOX_HEADER + 6])
        if layout.version > 2:
            raise self._give_up(name, f"Unsupported iloc version {layout.version}")
        entry = (number & _LARGEST_INT32).to_bytes(4)[-layout.number :]
        entry += bytes(4 if layout.has_method else 2)
        place = start + size + len(self._added.get("iloc", b"")) + len(entry)
        entry += bytes(_width(layout.base)) + b"\0\x01"
        entry += bytes(_width(layout.index) if layout.has_method else 0)
        offset_place = place + layout.base + 2 + (layout.index if layout.has_method else 0)
        entry += bytes(_width(layout.offset))
        entry += (length & (1 << 8 * _width(layout.length)) - 1).to_bytes(_width(layout.length))
        self._add_to("iloc", entry)
        if layout.offset:
            if layout.offset not in _WIDTHS:
                raise self._give_up(name, "Invalid iloc offset size")
            self._places.append(_offset_place(offset_place, layout.offset, 0, number))
        elif layout.base in _WIDTHS - {0}:
            # without room for an offset, the base has it
            self._places.append(_offset_place(place, layout.base, 0, number))
        else:
            raise self._give_up(name, "Invalid iloc offset+base size")

    def _add_to_boxes(self) -> bool:
        """Put the entries for new items into their boxes. Return whether they fit."""
        output, added = self._output, 0
        # the new "iref" box has no size yet, and goes before what follows
        for name in sorted(self._boxes, key=lambda name: self._boxes[name]):
            start, size = self._boxes[name]
            start += added
            new = self._added.get(name, b"")
            if new:
                if not size:
                    header = (len(new) + _COUNT).to_bytes(4) + name.encode("latin-1")
                    new = header + bytes([self._reference_version, 0, 0, 0]) + new
                elif name != "hdlr":
                    length = int.from_bytes(output[start : start + 4]) + len(new)
                    output[start : start + 4] = length.to_bytes(4)
                if name in {"iinf", "iloc"} and not self._raise_count(name, start):
                    return False
                if name == "iloc":
                    for place in self._places:
                        place.position += added
                output[start + size : start + size] = new
            self._boxes[name] = (start, size + len(new))
            added += len(new)
        return True

    def _raise_count(self, name: str, box: int) -> bool:
        """Change the number of items in a box. Return whether there is room for it."""
        version = self._output[box + _BOX_HEADER]
        is_wide = version != 0 if name == "iinf" else version > 1
        place = box + (_COUNT if name == "iinf" else _LOCATION_COUNT)
        size = 4 if is_wide else 2
        count = int.from_bytes(self._output[place : place + size]) + self._count
        if count >= 1 << 8 * size:
            self._writer.error("Can't currently handle rollover to long item count")
            return False
        self._output[place : place + size] = count.to_bytes(size)
        return True


def _group_numbers(output: bytearray, place: tuple[int, int] | None) -> set[int] | None:
    """Return the numbers of groups of items, which no item may have.

    It is ``None`` if the box is broken. Source: sub GroupIDs.
    """
    numbers: set[int] = set()
    if place is None:
        return numbers
    position, end = place[0], place[0] + place[1]
    position += 16 if int.from_bytes(output[position : position + 4]) == 1 else 8
    while position < end:
        if position + 8 > end:
            return None
        size = int.from_bytes(output[position : position + 4])
        kind = bytes(output[position + 4 : position + 8])
        header = 8
        if size == 1:
            if position + 16 > end:
                return None
            size, header = int.from_bytes(output[position + 8 : position + 16]), 16
        if size < header or position + size > end:
            return None
        if kind not in {b"free", b"skip"}:
            header += 16 if kind == b"uuid" else 0
            if header + 12 > size:
                return None
            # after the version
            start = position + header + 4
            numbers.add(int.from_bytes(output[start : start + 4]))
        position += size
    return numbers


def _width(size: int) -> int:
    """Return how many bytes a number takes. ExifTool writes none for sizes it does not know."""
    return size if size in {4, 8} else 0


def _primary_box(number: int) -> bytes:
    if number <= _LARGEST_INT16:
        return struct.pack(">I4sIH", 14, b"pitm", 0, number)
    return struct.pack(">I4sB3xI", 16, b"pitm", 1, number)


def _entry_box(number: int, kind: bytes) -> bytes:
    """Return the box that tells what an item is. ``kind`` ends with the name, which is empty."""
    is_wide = number > _LARGEST_INT16
    data = struct.pack(">BBBB", 3 if is_wide else 2, 0, 0, 1)
    data += number.to_bytes(4 if is_wide else 2) + bytes(2) + kind
    return (len(data) + _BOX_HEADER).to_bytes(4) + b"infe" + data


def _deflated(data: bytes) -> bytes:
    """Compress data as Perl's Compress::Zlib does, which uses more memory than usual."""
    compressor = zlib.compressobj(memLevel=9)
    return compressor.compress(data) + compressor.flush()
