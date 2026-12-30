"""Keep the second picture that a JPEG photo has for HDR displays.

Phones store how much brighter each place can be as a small gray picture after the usual one. All
metadata are deleted from a photo first, and with them the table that leads to this map. So the map
is taken out of the original here, cleaned to its pixels and to the numbers that tell how to use it,
and put behind the clean photo with a new table.

Three descriptions are known: that of Apple, whose older version has two numbers in the maker notes,
that of Adobe and Google in XMP, and that of ISO 21496-1. If the map has none, it is left out.
"""

from __future__ import annotations

lazy import re
lazy import struct
lazy from collections.abc import Iterator
lazy from pathlib import Path

lazy from exifmodern.light_dataclasses import dataclass

_START, _END = b"\xff\xd8", b"\xff\xd9"
_SCAN, _APP0, _APP1, _APP2, _APP14 = 0xDA, 0xE0, 0xE1, 0xE2, 0xEE
# JFIF and Adobe tell about the colours. Others are tables and the picture itself
_OF_THE_PIXELS = frozenset({_APP0, _APP14, *range(0xC0, 0xE0)})
_XMP = b"http://ns.adobe.com/xap/1.0/\0"
_MPF, _ICC = b"MPF\0", b"ICC_PROFILE\0"
_ISO = b"urn:iso:std:iso:ts:21496:-1\0"
_APPLE_MAP = "urn:com:apple:photo:2020:aux:hdrgainmap"
_NAMESPACES = {
    "HDRGainMap": "http://ns.apple.com/HDRGainMap/1.0/",
    "apdi": "http://ns.apple.com/pixeldatainfo/1.0/",
    "hdrgm": "http://ns.adobe.com/hdr-gain-map/1.0/",
}
# a property of these with a number, a boolean or a list of numbers. Others are left out
_PROPERTY = re.compile(
    r"""\b(HDRGainMap|apdi|hdrgm):(\w+)(?:\s*=\s*["']([^"'<>&]{1,60})["']|>(.{1,400}?)</\1:\2>)""",
    re.DOTALL,
)
_ITEM = re.compile(r"<rdf:li[^>]*>\s*([^<]*?)\s*</rdf:li>")
_PLAIN = re.compile(r"[-+.\d]+(?:[eE][-+]?\d+)?|True|False")
_APPLE_MARK = b"AMPF"
_APPLE_HEADER = b"Apple iOS\0\0\1MM"
_HEADROOM, _GAIN = 0x21, 0x30
_SIGNED_RATIONAL = 10


@dataclass(frozen=True)
class GainMap:
    """A clean map, and what has to be in the metadata of the photo for it."""

    picture: bytes
    # segments for the photo itself, such as the version that ISO 21496-1 requires
    segments: bytes
    # whether the photo needs a list of its pictures in XMP
    has_directory: bool
    version: str
    # maker notes of Apple with two numbers, or nothing
    maker_note: bytes = b""
    # the header of JFIF, if it has the mark of Apple for photos with several pictures
    header: bytes = b""


def find_gain_map(path: Path) -> GainMap | None:
    """Return the clean map of a photo, if it has one with a known description."""
    data = path.read_bytes()
    if not data.startswith(_START):
        return None
    try:
        main = list(_segments(data))
        for position in _other_pictures(data, main):
            if found := _clean_map(data[position:]):
                picture, namespaces = found
                return _with_photo(data, main, picture, namespaces)
    except IndexError, struct.error:
        # the table or the pictures are damaged
        return None
    return None


def attach_gain_map(path: Path, found: GainMap) -> None:
    """Put a map behind a clean photo, with a table that leads to it."""
    data = path.read_bytes()
    if found.header:
        # macOS only looks for a map if this mark is in the first segment
        old = next(_segments(data))
        data = _START + found.header + data[old[2] if old[0] == _APP0 else len(_START) :]
    segments = list(_segments(data))
    # after JFIF, EXIF and XMP, as cameras write it
    before = [segment for segment in segments if segment[0] in {_APP0, _APP1}]
    place = before[-1][2] if before else len(_START)
    head, rest = data[:place] + found.segments, data[place : segments[-1][2] + len(_END)]
    size = len(head) + len(_table(0, 0, 0)) + len(rest)
    # positions count from the header of the table, which comes after the name of the segment
    start = len(head) + 4 + len(_MPF)
    table = _table(size, len(found.picture), size - start)
    path.write_bytes(head + table + rest + found.picture)


def _segments(data: bytes) -> Iterator[tuple[int, int, int]]:
    """Yield the marker, the start and the end of each segment. A scan ends at the next marker."""
    position = len(_START)
    while data[position] == 0xFF:
        marker = data[position + 1]
        if marker == _END[1]:
            return
        if marker == 0xFF:
            position += 1
            continue
        end = position + 2 + int.from_bytes(data[position + 2 : position + 4])
        if marker == _SCAN:
            found = _NEXT_MARKER.search(data, end)
            if found is None:
                raise IndexError
            end = found.start()
        yield marker, position, end
        position = end


# zeros after 255 belong to the pixels, and the markers in between divide them
_NEXT_MARKER = re.compile(rb"\xff+[^\x00\xff\xd0-\xd7]")


def _other_pictures(data: bytes, segments: list[tuple[int, int, int]]) -> Iterator[int]:
    """Yield where the pictures start that the table of a photo has after the first one."""
    for marker, start, end in segments:
        header = start + 4 + len(_MPF)
        if marker != _APP2 or data[start + 4 : header] != _MPF:
            continue
        order = "<" if data[header : header + 2] == b"II" else ">"
        entries = header + struct.unpack_from(f"{order}I", data, header + 4)[0]
        for index in range(struct.unpack_from(f"{order}H", data, entries)[0]):
            tag, _kind, size, place = struct.unpack_from(
                f"{order}2H2I", data, entries + 2 + 12 * index
            )
            if tag != 0xB002:
                continue
            for item in range(header + place + 16, min(header + place + size, end), 16):
                offset = struct.unpack_from(f"{order}I", data, item + 8)[0]
                if offset and data[header + offset :][:2] == _START:
                    yield header + offset


def _clean_map(data: bytes) -> tuple[bytes, frozenset[str]] | None:
    """Return a map with its pixels and its description, and the names of what describes it."""
    parts, properties, namespaces = [_START], dict[str, str](), set[str]()
    segments = list(_segments(data))
    for marker, start, end in segments:
        content = data[start + 4 : end]
        if marker == _APP1 and content.startswith(_XMP):
            properties |= _properties(content.decode("utf-8", "replace"))
        elif marker == _APP2 and content.startswith(_ISO):
            namespaces.add("ISO")
            parts.append(data[start:end])
        elif marker in _OF_THE_PIXELS or content.startswith(_ICC):
            parts.append(data[start:end])
    if _APPLE_MAP in properties.values():
        namespaces.add("HDRGainMap")
    if "hdrgm:Version" in properties:
        namespaces.add("hdrgm")
    if not namespaces:
        return None
    if properties:
        # after the header of JFIF, which has to be first
        has_header = parts[1:] and parts[1].startswith(bytes((0xFF, _APP0)))
        parts.insert(2 if has_header else 1, _xmp_segment(properties))
    return b"".join(parts) + _END, frozenset(namespaces)


def _properties(text: str) -> dict[str, str]:
    """Return the known properties as XML, if their values are plain."""
    found: dict[str, str] = {}
    for prefix, name, short, long in _PROPERTY.findall(text):
        value = short or long.strip()
        items = _ITEM.findall(value)
        if value == _APPLE_MAP or _PLAIN.fullmatch(value):
            found[f"{prefix}:{name}"] = value
        elif items and all(map(_PLAIN.fullmatch, items)):
            texts = "".join(f"<rdf:li>{item}</rdf:li>" for item in items)
            found[f"{prefix}:{name}"] = f"<rdf:Seq>{texts}</rdf:Seq>"
    return found


def _xmp_segment(properties: dict[str, str]) -> bytes:
    prefixes = sorted({name.partition(":")[0] for name in properties})
    spaces = "".join(f' xmlns:{prefix}="{_NAMESPACES[prefix]}"' for prefix in prefixes)
    fields = "".join(f"<{name}>{value}</{name}>" for name, value in sorted(properties.items()))
    text = (
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
        '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        f'<rdf:Description rdf:about=""{spaces}>{fields}</rdf:Description></rdf:RDF></x:xmpmeta>'
    )
    return _segment(_APP1, _XMP + text.encode())


def _segment(marker: int, content: bytes) -> bytes:
    return bytes((0xFF, marker)) + (len(content) + 2).to_bytes(2) + content


def _with_photo(
    data: bytes, segments: list[tuple[int, int, int]], picture: bytes, namespaces: frozenset[str]
) -> GainMap | None:
    """Add what the photo itself has to say about its map."""
    kept, version, note, header = b"", "", b"", b""
    for marker, start, end in segments:
        content = data[start + 4 : end]
        if marker == _APP2 and content.startswith(_ISO):
            kept += data[start:end]
        elif marker == _APP1 and content.startswith(_XMP):
            properties = _properties(content.decode("utf-8", "replace"))
            version = properties.get("hdrgm:Version", version)
        elif marker == _APP0 and content.startswith(b"JFIF\0") and content.endswith(_APPLE_MARK):
            header = data[start:end]
        elif marker == _APP1 and (place := content.find(_APPLE_HEADER)) >= 0:
            note = _short_maker_note(content[place:])
    has_headroom = b"HDRGainMapHeadroom" in picture
    if namespaces == {"HDRGainMap"} and not has_headroom and not note:
        # nobody can tell how bright the picture should be
        return None
    has_directory = "hdrgm" in namespaces and bool(version)
    needs_note = "HDRGainMap" in namespaces and not has_headroom
    return GainMap(picture, kept, has_directory, version, note if needs_note else b"", header)


def _short_maker_note(note: bytes) -> bytes:
    """Return maker notes of Apple with only the two numbers that belong to the map."""
    start = len(_APPLE_HEADER)
    numbers: dict[int, bytes] = {}
    for index in range(int.from_bytes(note[start : start + 2])):
        entry = start + 2 + 12 * index
        tag, kind, count, place = struct.unpack_from(">2H2I", note, entry)
        if tag in {_HEADROOM, _GAIN} and (kind, count) == (_SIGNED_RATIONAL, 1):
            numbers[tag] = note[place : place + 8]
    if len(numbers) < 2 or any(len(number) < 8 for number in numbers.values()):
        return b""
    values = start + 2 + 12 * len(numbers) + 4
    entries = b"".join(
        struct.pack(">2H2I", tag, _SIGNED_RATIONAL, 1, values + 8 * index)
        for index, tag in enumerate(sorted(numbers))
    )
    contents = b"".join(numbers[tag] for tag in sorted(numbers))
    return _APPLE_HEADER + len(numbers).to_bytes(2) + entries + bytes(4) + contents


def _table(size: int, map_size: int, map_start: int) -> bytes:
    """Return the segment that lists the photo and its map. Source: CIPA DC-007."""
    entries = (
        struct.pack(">2HI4s", 0xB000, 7, 4, b"0100"),
        struct.pack(">2H2I", 0xB001, 4, 1, 2),
        struct.pack(">2H2I", 0xB002, 7, 32, 8 + 2 + 3 * 12 + 4),
    )
    # the first is the main picture, and what the second is has no number of its own
    pictures = struct.pack(">3I2H", 0x030000, size, 0, 0, 0)
    pictures += struct.pack(">3I2H", 0, map_size, map_start, 0, 0)
    header = b"MM\0*" + (8).to_bytes(4) + len(entries).to_bytes(2)
    return _segment(_APP2, _MPF + header + b"".join(entries) + bytes(4) + pictures)
