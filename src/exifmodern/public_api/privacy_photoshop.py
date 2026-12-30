"""Remove from a Photoshop file without layers what its picture does not need.

A PSD file has a list of resources: how it was printed, guides, paths, names, thumbnails, and many
that are not documented. ExifTool can delete few of them, so only those with a known use are kept.
"""

from __future__ import annotations

lazy from collections.abc import Iterator
lazy from pathlib import Path

_SIGNATURE = b"8BPS\0"
_HEADER_SIZE = 26
_RESOURCE_TYPES = frozenset({b"8BIM", b"PHUT", b"DCSR", b"AgHg", b"MeSa"})
_VERSION_INFO = 1057
_KEPT = frozenset(
    {
        1005,  # resolution
        1028,  # IPTC, 1058 EXIF and 1060 XMP: what is still there was asked for
        1039,  # colour profile
        1041,  # that there is no colour profile on purpose
        1046,  # number of colours in a table
        1047,  # the transparent colour
        1058,
        1060,
        1064,  # shape of the pixels
        _VERSION_INFO,
    }
)
# layers with 16 and 32 bits for each colour are at another place
_OTHER_LAYERS = (b"8BIMLr16", b"8BIMLr32", b"8BIMLayr")
_NOT_COMPRESSED, _RUN_LENGTHS = 0, 1


def is_photoshop(path: Path) -> bool:
    """Whether a file is a PSD or PSB file."""
    with path.open("rb") as file:
        return file.read(5) == _SIGNATURE


def has_layers(path: Path) -> bool:
    """Whether there is more than the complete picture in a PSD or PSB file."""
    data = path.read_bytes()
    _resources, layers, image = _sections(data)
    width = 8 if data[5] == 2 else 4
    if data[layers:image] == _EMPTY_LAYER[data[5]]:
        return False
    section = data[layers + width : image]
    count = int.from_bytes(section[width : width + 2])
    return bool(count) or any(name in section for name in _OTHER_LAYERS)


def has_picture(path: Path) -> bool:
    """Whether a file has the picture that its layers make up. Photoshop can leave it out."""
    data = path.read_bytes()
    resources, layers, _image = _sections(data)
    versions = (
        content
        for _kind, number, content in _each_resource(data[resources + 4 : layers])
        if number == _VERSION_INFO
    )
    # older versions always wrote it, and nothing about it
    return all(content[4:5] != b"\0" for content in versions)


def clean_photoshop(path: Path) -> None:
    """Write a PSD or PSB file again, with the picture and what is needed to show it."""
    data = path.read_bytes()
    resources, layers, image = _sections(data)
    kept = b"".join(_kept_resources(data[resources + 4 : layers]))
    section = _layers_of_copy(data, layers)
    picture = data[image : _end_of_picture(data, image)]
    path.write_bytes(data[:resources] + len(kept).to_bytes(4) + kept + section + picture)


def _empty_layer(width: int) -> bytes:
    """Return a section with one layer that has no pixels, no name and nothing else.

    The number of layers is negative, which tells that the picture is transparent. There is no other
    way to tell that. ``width`` is the size of a length, which is larger in PSB files.
    """
    channels = b"".join(number.to_bytes(2, signed=True) + (2).to_bytes(width) for number in _RGBA)
    blending = b"8BIMnorm" + bytes((255, 0, 0, 0))
    # no mask, no ranges for blending, and an empty name
    extra = bytes(12)
    record = bytes(16) + len(_RGBA).to_bytes(2) + channels + blending
    record += len(extra).to_bytes(4) + extra
    # the channels are not compressed, and nothing follows that
    info = (-1).to_bytes(2, signed=True) + record + bytes(2 * len(_RGBA))
    content = len(info).to_bytes(width) + info + bytes(4)
    return len(content).to_bytes(width) + content


_RGBA = (-1, 0, 1, 2)
# by the version of the format
_EMPTY_LAYER = {1: _empty_layer(4), 2: _empty_layer(8)}


def _layers_of_copy(data: bytes, start: int) -> bytes:
    """Return the section that follows the resources, without any of the layers."""
    width = 8 if data[5] == 2 else 4
    count = data[start + 2 * width : start + 2 * width + 2]
    has_section = any(data[start : start + width])
    is_transparent = has_section and int.from_bytes(count, signed=True) < 0
    return _EMPTY_LAYER[data[5]] if is_transparent else bytes(width)


def _sections(data: bytes) -> tuple[int, int, int]:
    """Return where the resources, the layers and the picture start."""
    resources = _HEADER_SIZE + 4 + int.from_bytes(data[_HEADER_SIZE : _HEADER_SIZE + 4])
    layers = resources + 4 + int.from_bytes(data[resources : resources + 4])
    width = 8 if data[5] == 2 else 4
    image = layers + width + int.from_bytes(data[layers : layers + width])
    if image + 2 > len(data):
        raise ValueError("The file is cut off")
    return resources, layers, image


def _each_resource(data: bytes) -> Iterator[tuple[bytes, int, bytes]]:
    """Yield the type, the number and the content of each resource."""
    position = 0
    while position + 12 <= len(data) and data[position : position + 4] in _RESOURCE_TYPES:
        kind, number = data[position : position + 4], int.from_bytes(data[position + 4 :][:2])
        # the name has its length before it, and both have an even size together
        position += 6 + (data[position + 6] + 2) // 2 * 2
        size = int.from_bytes(data[position : position + 4])
        content = data[position + 4 : position + 4 + size]
        position += 4 + size + size % 2
        yield kind, number, content


def _kept_resources(data: bytes) -> Iterator[bytes]:
    for kind, number, content in _each_resource(data):
        if number not in _KEPT:
            continue
        if number == _VERSION_INFO:
            # the names of the programs that wrote and read it become empty
            content = content[:5] + bytes(8) + content[-4:]
        yield kind + number.to_bytes(2) + bytes(2) + len(content).to_bytes(4) + content
        if len(content) % 2:
            yield b"\0"


def _end_of_picture(data: bytes, start: int) -> int:
    """Return the end of the pixels, as anything can follow them."""
    channels, height, width, depth = (
        int.from_bytes(data[first:last]) for first, last in ((12, 14), (14, 18), (18, 22), (22, 24))
    )
    is_big, rows = data[5] == 2, channels * height
    compression, start = int.from_bytes(data[start : start + 2]), start + 2
    if compression == _NOT_COMPRESSED:
        return start + rows * ((width * depth + 7) // 8)
    if compression == _RUN_LENGTHS:
        size = 4 if is_big else 2
        lengths = (
            int.from_bytes(data[start + row * size : start + (row + 1) * size])
            for row in range(rows)
        )
        return start + rows * size + sum(lengths)
    return len(data)
