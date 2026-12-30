"""Remove the hidden pictures and data of a HEIC or AVIF file, without moving anything.

Beside the picture, phones store maps of distances, and outlines of persons, skin and hair. The
description of such a map has the calibration of the lens of this one phone. The writer of tags
cannot delete them, as they are items of their own.

What the picture consists of stays, with transparency and the map for HDR displays. The list of
items becomes shorter, with free space after it, and the data of the others become zeros.
"""

from __future__ import annotations

lazy import struct
lazy from collections.abc import Iterable, Iterator
lazy from dataclasses import field
lazy from pathlib import Path
lazy from typing import BinaryIO

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.public_api.privacy_atoms import (
    FREE,
    Atom,
    UnknownStructureError,
    atom_inside,
    atoms_in,
    atoms_of_file,
    clear_unused,
)

_PICTURES = frozenset({b"hvc1", b"av01", b"grid", b"iden", b"iovl", b"tmap", b"jpeg", b"avc1"})
_METADATA_TYPES = frozenset({b"Exif", b"mime"})
_XMP = b"application/rdf+xml"
# what a picture needs to look right: transparency, and brightness on HDR displays
_KEPT_MAPS = frozenset(
    {
        b"urn:mpeg:hevc:2015:auxid:1",
        b"urn:mpeg:avc:2015:auxid:1",
        b"urn:mpeg:mpegB:cicp:systems:auxiliary:alpha",
        b"urn:com:apple:photo:2020:aux:hdrgainmap",
    }
)
_IS_HIDDEN = 1


@dataclass(slots=True)
class _Item:
    kind: bytes
    is_hidden: bool
    content_type: bytes
    # links to other items by their type, such as "dimg" for the parts of a picture
    links: dict[bytes, list[int]] = field(default_factory=dict)
    # what kind of map this is
    map_type: bytes = b""


class _Numbers:
    """Reads numbers one after the other."""

    def __init__(self, data: bytes, position: int = 0) -> None:
        self.data = data
        self.position = position

    def take(self, size: int) -> int:
        """Return the next number, which has ``size`` bytes."""
        start, self.position = self.position, self.position + size
        if self.position > len(self.data):
            raise UnknownStructureError
        return int.from_bytes(self.data[start : self.position])


def clean_picture(path: Path) -> None:
    """Remove the items of a HEIC or AVIF file that its picture does not need."""
    with path.open("r+b") as file:
        try:
            _clean(file)
        except UnknownStructureError, struct.error, IndexError:
            return


def _clean(file: BinaryIO) -> None:
    atoms = atoms_of_file(file)
    lists = [atom for atom in atoms if atom.kind == b"meta"]
    # with "moov", tracks also use the media data
    if len(lists) != 1 or any(atom.kind in {b"moov", b"moof"} for atom in atoms):
        return
    file.seek(lists[0].content)
    data = file.read(lists[0].end - lists[0].content)
    whole = Atom(b"meta", 0, 4, len(data))
    items = _items(data, whole)
    kept = _kept_items(items, _main_item(data, whole))
    if not kept:
        return
    pictures = {number for number in kept if items[number].kind in _PICTURES}
    places = atom_inside(data, whole, b"iloc")
    locations, used, used_inside = _locations(data[places.content : places.end], kept, pictures)
    parts = [data[:4]]
    for atom in atoms_in(data, 4, len(data)):
        content = data[atom.content : atom.end]
        match atom.kind:
            case b"iloc":
                content = locations
            case b"iinf":
                content = _item_list(content, kept)
            case b"iref":
                content = _links(content, kept)
            case b"iprp":
                content = _properties(content, kept)
            case b"idat":
                content = _only_used(content, used_inside)
            case b"free" | b"skip":
                continue
        parts.append((len(content) + 8).to_bytes(4) + atom.kind + content)
    new = b"".join(parts)
    left = len(data) - len(new)
    if left < 0 or 0 < left < 8:
        raise UnknownStructureError
    file.seek(lists[0].content)
    file.write(new + (left.to_bytes(4) + FREE + bytes(left - 8) if left else b""))
    clear_unused(file, atoms, used)


def _main_item(data: bytes, whole: Atom) -> int:
    main = atom_inside(data, whole, b"pitm")
    return int.from_bytes(data[main.content + 4 : main.end])


def _items(data: bytes, whole: Atom) -> dict[int, _Item]:
    items: dict[int, _Item] = {}
    entries = atom_inside(data, whole, b"iinf")
    start = entries.content + (8 if data[entries.content] else 6)
    for entry in atoms_in(data, start, entries.end):
        content = data[entry.content : entry.end]
        number, rest = _item_number(content)
        texts = content[rest + 6 :].split(b"\0")
        content_type = texts[1] if len(texts) > 1 else b""
        kind = content[rest + 2 : rest + 6]
        items[number] = _Item(kind, bool(content[3] & _IS_HIDDEN), content_type)
    for atom in atoms_in(data, 4, len(data)):
        if atom.kind == b"iref":
            for kind, source, targets, _entry in _each_link(data[atom.content : atom.end]):
                if source in items:
                    items[source].links.setdefault(kind, []).extend(targets)
    for number, map_type in _map_types(data, whole):
        if number in items:
            items[number].map_type = map_type
    return items


def _item_number(content: bytes) -> tuple[int, int]:
    """Return the number of an entry in the list of items, and where it goes on."""
    if content[0] not in {2, 3}:
        raise UnknownStructureError
    size = 2 if content[0] == 2 else 4
    return int.from_bytes(content[4 : 4 + size]), 4 + size


def _each_link(content: bytes) -> Iterator[tuple[bytes, int, list[int], bytes]]:
    size = 4 if content[0] else 2
    for atom in atoms_in(content, 4, len(content)):
        numbers = _Numbers(content[: atom.end], atom.content)
        source, count = numbers.take(size), numbers.take(2)
        targets = [numbers.take(size) for _target in range(count)]
        yield atom.kind, source, targets, content[atom.start : atom.end]


def _each_owner(content: bytes) -> Iterator[tuple[int, list[int], bytes]]:
    """Yield items with the numbers of their properties, and the bytes that tell so."""
    numbers = _Numbers(content, 4)
    width = 2 if content[3] & 1 else 1
    for _entry in range(numbers.take(4)):
        start = numbers.position
        item = numbers.take(4 if content[0] else 2)
        mask = 0x7FFF if width == 2 else 0x7F
        properties = [numbers.take(width) & mask for _property in range(numbers.take(1))]
        yield item, properties, content[start : numbers.position]


def _map_types(data: bytes, whole: Atom) -> Iterator[tuple[int, bytes]]:
    properties = atom_inside(data, whole, b"iprp")
    container = atom_inside(data, properties, b"ipco")
    known = {
        index: data[atom.content + 4 : atom.end].partition(b"\0")[0]
        for index, atom in enumerate(atoms_in(data, container.content, container.end), 1)
        if atom.kind == b"auxC"
    }
    for atom in atoms_in(data, properties.content, properties.end):
        if atom.kind == b"ipma":
            for item, owned, _entry in _each_owner(data[atom.content : atom.end]):
                for index in owned:
                    if index in known:
                        yield item, known[index]


def _kept_items(items: dict[int, _Item], main: int) -> set[int]:
    """Return the pictures that are shown, with their parts, and with maps and metadata of them."""
    if main not in items:
        return set()
    wanted = [main] + [
        number
        for number, item in items.items()
        if item.kind in _PICTURES and not item.is_hidden and not {b"auxl", b"thmb"} & {*item.links}
    ]
    kept = _with_parts(items, wanted)
    maps = [
        number
        for number, item in items.items()
        if item.map_type in _KEPT_MAPS and kept & {*item.links.get(b"auxl", ())}
    ]
    kept |= _with_parts(items, maps)
    for number, item in items.items():
        is_text = item.kind == b"Exif" or item.content_type == _XMP
        if item.kind in _METADATA_TYPES and is_text and kept & {*item.links.get(b"cdsc", ())}:
            kept.add(number)
    return kept


def _with_parts(items: dict[int, _Item], wanted: Iterable[int]) -> set[int]:
    found, waiting = set[int](), [*wanted]
    while waiting:
        number = waiting.pop()
        if number not in found and number in items:
            found.add(number)
            waiting += items[number].links.get(b"dimg", ())
    return found


def _item_list(content: bytes, kept: set[int]) -> bytes:
    size = 4 if content[0] else 2
    entries = [
        content[atom.start : atom.end]
        for atom in atoms_in(content, 4 + size, len(content))
        if _item_number(content[atom.content : atom.end])[0] in kept
    ]
    return content[:4] + len(entries).to_bytes(size) + b"".join(entries)


def _links(content: bytes, kept: set[int]) -> bytes:
    """Return the links between items that stay."""
    size, parts = 4 if content[0] else 2, [content[:4]]
    for kind, source, targets, _entry in _each_link(content):
        targets = [target for target in targets if target in kept]
        if source in kept and targets:
            numbers = b"".join(number.to_bytes(size) for number in targets)
            link = source.to_bytes(size) + len(targets).to_bytes(2) + numbers
            parts.append((len(link) + 8).to_bytes(4) + kind + link)
    return b"".join(parts)


def _properties(content: bytes, kept: set[int]) -> bytes:
    """Return the properties, which keep their numbers, and what items have them."""
    parts: list[bytes] = []
    for atom in atoms_in(content, 0, len(content)):
        inner = content[atom.content : atom.end]
        if atom.kind == b"ipma":
            entries = [entry for item, _owned, entry in _each_owner(inner) if item in kept]
            inner = inner[:4] + len(entries).to_bytes(4) + b"".join(entries)
        parts.append((len(inner) + 8).to_bytes(4) + atom.kind + inner)
    return b"".join(parts)


def _locations(
    content: bytes, kept: set[int], pictures: set[int]
) -> tuple[bytes, list[tuple[int, int]], list[tuple[int, int]]]:
    """Return where the items that stay are: as an atom, and as parts of the file and of "idat"."""
    version, sizes = content[0], int.from_bytes(content[4:6])
    offset_size, length_size = sizes >> 12, sizes >> 8 & 15
    base_size, index_size = sizes >> 4 & 15, sizes & 15 if version else 0
    numbers, width = _Numbers(content, 6), 4 if version > 1 else 2
    entries: list[bytes] = []
    in_file: list[tuple[int, int]] = []
    inside: list[tuple[int, int]] = []
    for _item in range(numbers.take(width)):
        begin, item = numbers.position, numbers.take(width)
        method = numbers.take(2) & 15 if version else 0
        numbers.take(2)
        base, places = numbers.take(base_size), []
        for _part in range(numbers.take(2)):
            numbers.take(index_size)
            start = base + numbers.take(offset_size)
            places.append((start, start + numbers.take(length_size)))
        if item not in kept:
            continue
        # a size of zero stands for everything
        if method > 1 or (item in pictures and any(start == end for start, end in places)):
            raise UnknownStructureError
        entries.append(content[begin : numbers.position])
        (inside if method else in_file).extend(places)
    return content[:6] + len(entries).to_bytes(width) + b"".join(entries), in_file, inside


def _only_used(content: bytes, used: Iterable[tuple[int, int]]) -> bytes:
    result = bytearray(len(content))
    for start, end in used:
        result[start:end] = content[start:end]
    return bytes(result)
