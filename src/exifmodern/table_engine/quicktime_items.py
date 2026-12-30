"""The items of HEIC and AVIF files: where each one is, and what its properties are.

Source: ../exiftool/lib/Image/ExifTool/QuickTime.pm, subs ParseItemLocation,
ParseContentDescribes, ParseItemInfoEntry, ParseItemPropAssoc, ParseAlternatives and
HandleItemInfo.
"""

from __future__ import annotations

lazy import re
lazy import struct
lazy import zlib
lazy from collections.abc import Callable
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.directories import Directory, process_directory
lazy from exifmodern.table_engine.jpeg import read_loose_segments
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import tag_table
lazy from exifmodern.table_engine.tiff import process_tiff
lazy from exifmodern.table_engine.values import FileData
lazy from exifmodern.table_engine.verbose import VerboseOutput

_PREFIX = "Image::ExifTool::"
_IMAGE_KINDS = frozenset({"av01", "avc1", "hvc1", "lhv1", "hvt1"})
_KINDS = {
    "Exif": "EXIF",
    "application/rdf+xml": "XMP",
    "jpeg": "PreviewImage",
    "tmap": "GainMap",
    "uri ": "PLIST",
}
_TABLES = {
    "EXIF": f"{_PREFIX}Exif::Main",
    "GainMap": f"{_PREFIX}QuickTime::GainMap",
    "PLIST": f"{_PREFIX}PLIST::Main",
    "XMP": f"{_PREFIX}XMP::Main",
}
# the sizes that numbers in an "iloc" box may have
_WIDTHS = frozenset({0, 4, 8})
_TIFF_HEADERS = (b"MM\0*", b"II*\0")
_JPEG_SIZE_RE = re.compile(rb".{556}\xff\xc0\0\x11.(..)(..)", re.DOTALL)


@dataclass(slots=True)
class Extent:
    """A part of the data of an item, and where its length is in the "iloc" atom."""

    offset: int
    length: int
    length_size: int
    length_position: int


@dataclass(slots=True)
class Item:
    kind: str = ""
    content_type: str = ""
    encoding: str = ""
    is_protected: bool = False
    method: int = 0
    is_elsewhere: bool = False
    base: int = 0
    extents: list[Extent] = field(default_factory=list)
    properties: list[int] = field(default_factory=list)
    refers_to: set[int] = field(default_factory=set)
    document: str = ""


@dataclass(slots=True)
class Items:
    """All items by number."""

    by_id: dict[int, Item] = field(default_factory=dict)
    # where the item data that is not in an "mdat" atom starts
    data_offset: int | None = None
    primary: int = 0
    _undocumented: int = 0

    def item(self, number: int) -> Item:
        return self.by_id.setdefault(number, Item())

    def document_of_property(self, index: int, not_inherited: int) -> str | None:
        """Return the document that a property belongs to, ``""`` for that of the primary item.

        ``None`` means that its item needs a new one: see ``give_document``.
        """
        primary = self.by_id.get(self.primary, Item())
        document, lowest = "", None
        for number in sorted(self.by_id, reverse=True):
            item = self.by_id[number]
            for _use in range(item.properties.count(index)):
                refers_to_primary = not not_inherited and self.primary in item.refers_to
                is_referred_to = not_inherited != 1 and number in primary.refers_to
                if number == self.primary or refers_to_primary or is_referred_to:
                    return ""
                if item.document:
                    document = min(document or item.document, item.document, key=int)
                else:
                    lowest = number
        if document or lowest is None:
            return document
        self._undocumented = lowest
        return None

    def give_document(self, document: str) -> None:
        self.by_id[self._undocumented].document = document


class _Cursor:
    """Reads numbers and strings one after another."""

    def __init__(self, data: bytes, position: int) -> None:
        self._data = data
        self.position = position

    def has(self, size: int) -> bool:
        return self.position + size <= len(self._data)

    def number(self, size: int) -> int:
        self.position += size
        return int.from_bytes(self._data[self.position - size : self.position])

    def text(self) -> str:
        piece = self._data[self.position :].partition(b"\0")[0]
        self.position = min(len(self._data), self.position + len(piece) + 1)
        return piece.decode("latin-1")


def parse_item_box(
    session: Session,
    items: Items,
    name: str,
    data: bytes,
    tell_missing: Callable[[str], bool] | None = None,
) -> bool:
    """Note what a box says about items. Return ``False`` if it is another kind of box.

    ``tell_missing`` gets a message if a box is too short. Without it, that is a warning.
    """
    match name.removeprefix(f"{_PREFIX}QuickTime::"):
        case "ParseItemLocation":
            _parse_locations(session, items, data)
            has_places = any(item.extents for item in items.by_id.values())
            if session.verbose is not None and has_places and _has_strange_sizes(data):
                # ExifTool has no numbers then, but tells about them all the same
                session.warn("RawConv ItemLocation: Use of uninitialized value in sprintf")
        case "ParseItemInfoEntry":
            _parse_entry(session, items, data)
        case "ParseContentDescribes":
            _parse_reference(session, items, data, tell_missing or session.warn)
        case "ParseItemPropAssoc":
            parse_associations(session, items, data)
        case "ParseAlternatives":
            _show_alternatives(session, data)
        case _:
            return False
    return True


def location_sizes(data: bytes) -> str:
    """Tell how many bytes the numbers of an "iloc" box have, for verbose output."""
    offset, length, base, index = data[4] >> 4, data[4] & 0xF, data[5] >> 4, data[5] & 0xF
    return f"Byte sizes: base={base}, offset={offset}, len={length}, idx={index}"


def _has_strange_sizes(data: bytes) -> bool:
    return not {data[4] >> 4, data[5] >> 4} <= _WIDTHS


def _parse_locations(session: Session, items: Items, data: bytes) -> None:
    if len(data) < 8:
        return
    version, sizes = data[0], int.from_bytes(data[4:6])
    offset_size, length_size, base_size, index_size = (sizes >> s & 0xF for s in (12, 8, 4, 0))
    if session.verbose is not None:
        session.verbose.note(f"  {location_sizes(data)}", above=1)
    wide = 2 if version < 2 else 4
    cursor = _Cursor(data, 6)
    for _item in range(cursor.number(wide)):
        if not cursor.has(wide):
            return
        number = cursor.number(wide)
        item = items.item(number)
        if version in {1, 2}:
            if not cursor.has(2):
                return
            item.method = cursor.number(2) & 0xF
        if not cursor.has(2):
            return
        item.is_elsewhere = bool(cursor.number(2))
        base = cursor.number(base_size)
        item.base = base if base_size in _WIDTHS else 0
        if not cursor.has(2):
            return
        extents = []
        for _extent in range(cursor.number(2)):
            index = cursor.number(index_size) or int(not index_size) if version in {1, 2} else None
            if not cursor.has(offset_size + length_size):
                return
            offset, length = cursor.number(offset_size), cursor.number(length_size)
            if length_size not in _WIDTHS:
                return
            offset = offset if offset_size in _WIDTHS else 0
            extents.append(Extent(offset, length, length_size, cursor.position - length_size))
            if session.verbose is not None:
                method = item.method if version in {1, 2} else ""
                place = f"base=0x{item.base:x} offset=0x{offset:x} len=0x{length:x}"
                if index is not None and index_size in _WIDTHS:
                    place += f" idx=0x{index:x}"
                session.verbose.note(f"  Item {number}: const_meth={method} {place}", above=1)
            if not length_size:
                # all of the data are in one part
                break
        item.extents = extents


def _parse_entry(session: Session, items: Items, data: bytes) -> None:
    if len(data) < 8:
        return
    version, cursor = data[0], _Cursor(data, 4)
    # versions that are not known have no number
    number = cursor.number({3: 4}.get(version, 2)) if version <= 3 else 0
    if version > 1 and not cursor.has(6):
        return
    item = items.item(number)
    item.is_protected = bool(cursor.number(2))
    if version > 1:
        item.kind = data[cursor.position : cursor.position + 4].decode("latin-1")
        cursor.position += 4
    name = cursor.text()
    if version < 2 or item.kind == "mime":
        item.content_type = cursor.text()
        item.encoding = cursor.text()
    if session.verbose is not None:
        details = f"Type={item.kind} Name={name} ContentType={item.content_type}"
        is_primary = number and number == int(session.text("PrimaryItem") or 0)
        remark = " (PrimaryItem)" if is_primary else ""
        session.verbose.note(f"  Item {number}: {details}{remark}", above=1)
    if number <= int(session.text("LastItemID") or -1):
        session.warn("Item info entries are out of order")
    session.fields["LastItemID"] = number


def _parse_reference(
    session: Session, items: Items, data: bytes, tell_missing: Callable[[str], bool]
) -> None:
    size = 4 if session.text("ItemRefVersion") not in {"", "0"} else 2
    if len(data) < size + 4:
        return
    cursor = _Cursor(data, 0)
    item, count = items.item(cursor.number(size)), cursor.number(2)
    available = (len(data) - cursor.position) // size
    if count > available:
        tell_missing("Missing values in ContentDescribes box")
    elif count < available:
        session.warn("Ignored extra values in ContentDescribes box", 1)
        # ExifTool keeps the count instead of the numbers here
        item.refers_to.add(count)
        return
    item.refers_to |= {cursor.number(size) for _reference in range(available)}


def parse_associations(session: Session, items: Items, data: bytes) -> None:
    if len(data) < 8:
        return
    size = 4 if data[0] else 2
    wide = 2 if data[3] & 1 else 1
    cursor, last = _Cursor(data, 8), -1
    for _item in range(int.from_bytes(data[4:8])):
        if not cursor.has(size + 1):
            return
        number = cursor.number(size)
        count = cursor.number(1)
        if not cursor.has(count * wide):
            return
        mask = 0x7FFF if wide == 2 else 0x7F
        properties = [cursor.number(wide) & mask for _use in range(count)]
        items.item(number).properties = properties
        if session.verbose is not None:
            shown = " ".join(map(str, properties))
            session.verbose.note(f"  Item {number} properties: {shown}", above=1)
        if number <= last:
            session.warn("Item property association entries are out of order")
        last = number


def _show_alternatives(session: Session, data: bytes) -> None:
    """Tell which items may stand for each other. This has no tag."""
    if session.verbose is None or len(data) <= 12:
        return
    group, count = struct.unpack_from(">II", data, 4)
    if 12 + 4 * count <= len(data):
        shown = " ".join(map(str, struct.unpack_from(f">{count}I", data, 12)))
        session.verbose.note(f"  Group {group} alternatives: {shown}", above=1)


def read_items(session: Session, items: Items) -> None:
    """Read the metadata that is stored as items. Source: sub HandleItemInfo."""
    if session.file is None or not items.by_id:
        return
    primary = int(session.text("PrimaryItem") or 0)
    items.primary = primary
    verbose = session.verbose
    if verbose is not None:
        verbose.directory("Processing items from ItemInformation", len(items.by_id))
    for number in sorted(items.by_id):
        item = items.by_id[number]
        kind = item.content_type or item.kind
        if not kind:
            continue
        name = _KINDS.get(kind, "")
        if verbose is not None:
            size = sum(extent.length for extent in item.extents)
            encoding = f", {item.encoding} encoded" if item.encoding else ""
            verbose.note(f"Item {number}) '{kind}' ({size} bytes{encoding})")
        if problem := _problem(items, item, kind):
            if name:
                session.warn(problem)
        if problem or item.is_elsewhere:
            _tell_not_extracted(verbose, "Not this file" if item.is_elsewhere else problem)
            continue
        if verbose is not None:
            _show_item(verbose, session.file, items, item)
        if kind in _IMAGE_KINDS and session.wants_image_hash:
            total = 0
            for extent in item.extents:
                start = _item_base(items, item) + extent.offset
                image = session.file[start : start + extent.length]
                session.hash_image(image)
                total += len(image)
            if verbose is not None and total:
                verbose.note(f"(ImageDataHash: {total} bytes of {kind} data)")
        if not name:
            continue
        data = _item_data(session.file, items, item)
        if item.encoding and data:
            inflater = zlib.decompressobj()
            try:
                data = inflater.decompress(data)
            except zlib.error:
                data = b""
            if not inflater.eof:
                problem = f"Error inflating {name} metadata"
                session.warn(problem)
                _tell_not_extracted(verbose, problem)
                continue
            if verbose is not None:
                verbose.note(f"Inflated Item {number}) '{kind}' ({len(data)} bytes)")
                verbose.dump(data)
        if data:
            _read_item(session, items, item, name, data)


def _tell_not_extracted(verbose: VerboseOutput | None, problem: str) -> None:
    if verbose is not None:
        verbose.note(f"    [not extracted]  ({problem})", above=2)


def _show_item(verbose: VerboseOutput, file: FileData, items: Items, item: Item) -> None:
    """Print the start of the parts of an item, as if they were next to each other."""
    if verbose.level < 3:
        return
    limit, base, length = 96 if verbose.level == 3 else 2048, _item_base(items, item), 0
    shown = b""
    for extent in item.extents:
        wanted, start = min(limit - length, extent.length), base + extent.offset
        if wanted > 0:
            shown += file[start : start + wanted]
        length += extent.length
    if shown:
        verbose.dump(shown, position=item.extents[0].offset + base)
        if length > len(shown):
            verbose.note(f"    [snip {length - len(shown)} bytes]")


def _problem(items: Items, item: Item, kind: str) -> str:
    if item.method > 1:
        return f"Can't currently extract {kind} with construction method {item.method}"
    if item.method == 1 and items.data_offset is None:
        return f"No 'idat' for {kind} object with construction method 1"
    if item.is_protected:
        return f"Can't currently decode protected {kind} metadata"
    if item.encoding and item.encoding != "deflate":
        return f"Can't currently decode {item.encoding} encoded {kind} metadata"
    return "" if item.extents or item.is_elsewhere else f"No Extents for {kind} item"


def _item_base(items: Items, item: Item) -> int:
    return item.base + ((items.data_offset or 0) if item.method else 0)


def _item_data(file: FileData, items: Items, item: Item) -> bytes:
    base = _item_base(items, item)
    parts = []
    for extent in item.extents:
        start = base + extent.offset
        part = file[start : start + extent.length]
        if not part:
            break
        parts.append(part)
    return b"".join(parts)


def _read_item(session: Session, items: Items, item: Item, name: str, data: bytes) -> None:
    position = item.extents[0].offset + _item_base(items, item)
    if name == "PreviewImage":
        session.add_extra_tag(_preview_name(data), data.decode("latin-1"))
        return
    if name == "PLIST" and not data.startswith(b"bplist00"):
        return
    if name == "EXIF" and len(data) < 4:
        # ExifTool looks for the other kind then
        name = "XMP"
    start, is_loose = 0, False
    if name == "GainMap":
        # the version of the item is before the metadata, which have versions of their own
        if data[0]:
            return
        start = 1
    if name == "EXIF":
        if data.startswith(_TIFF_HEADERS):
            session.warn("Missing Exif header")
        elif data.startswith(b"Exif\0\0"):
            session.warn("Missing Exif header size")
            start = 6
        elif len(data) > 4:
            (skipped,) = struct.unpack_from(">I", data)
            start = 4 + skipped
            if start > len(data):
                session.warn("Invalid EXIF header")
                return
            # what comes after an empty header is not EXIF, but JPEG segments with EXIF in them
            is_loose = skipped == 10 and data[4:6] == b"\xff\xe1"
            start = 4 if is_loose else start
            if session.page is not None:
                session.page.show(position, 4, "Exif header length", f"Value: {skipped}")
                if skipped and not is_loose:
                    session.page.show(position + 4, skipped, "Exif header")
    directory = Directory(
        data=data,
        start=start,
        length=len(data) - start,
        data_position=-start,
        base=position + start,
        may_repeat=True,
    )
    # an item about another one than the primary item has a document of its own
    if items.primary and item.refers_to and items.primary not in item.refers_to:
        document = session.next_document()
        session.fields["DOC_NUM"] = document
        items.item(min(item.refers_to)).document = document
    base, table = session.base, tag_table(_TABLES[name])
    # ExifTool adds the position twice for offsets that are shown, and three times to find out
    # whether a directory was read before
    session.fields["BASE"] = base + position
    address = base + 3 * position + 2 * start
    if directory.length and session.is_repeated(address, name, table):
        pass
    elif is_loose:
        with session.directory("EXIF"):
            read_loose_segments(session, data, start)
    elif name == "EXIF":
        with session.directory("EXIF"):
            process_tiff(session, directory, table)
    else:
        process_directory(session, directory, table)
    session.fields["BASE"] = base
    session.fields.pop("DOC_NUM", None)


def _preview_name(data: bytes) -> str:
    if match := _JPEG_SIZE_RE.match(data):
        sizes = {int.from_bytes(match[1]), int.from_bytes(match[2])}
        if 160 in sizes:
            return "ThumbnailImage"
        if 1920 in sizes:
            return "OtherImage"
    return "PreviewImage"
