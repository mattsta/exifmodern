"""Rebuild small uncompressed images in a TIFF file as TIFF files of their own.

Source: ../exiftool/lib/Image/ExifTool/Exif.pm, subs RebuildTIFF and GenerateTIFF.
"""

from __future__ import annotations

lazy import struct
lazy from itertools import count

lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.session import FoundTag, Session
lazy from exifmodern.table_engine.values import ByteOrder

_DEFAULTS = {"PlanarConfiguration": "1", "Orientation": "1"}
_NEEDED = (
    *("ImageWidth", "ImageHeight", "BitsPerSample", "PhotometricInterpretation"),
    *("StripOffsets", "SamplesPerPixel", "RowsPerStrip", "StripByteCounts"),
    *("PlanarConfiguration", "Orientation"),
)
_SHORT, _LONG, _RATIONAL = 3, 4, 5
_LARGEST_THUMBNAIL = 256

type RebuiltImage = tuple[FoundTag, bytes, bool]


def rebuild_tiff_images(session: Session) -> list[RebuiltImage]:
    """Return each image with the tag that marks it, and whether it is a thumbnail."""
    images: list[RebuiltImage] = []
    has_thumbnail = False
    for index in count():
        marker = session.tags.get(f"SubfileType ({index})" if index else "SubfileType")
        if marker is None:
            return images
        if perl_string(marker.raw) != "1" or _value(session, "Compression", marker.group1) != "1":
            continue
        found = {name: _value(session, name, marker.group1) for name in _NEEDED}
        values = _DEFAULTS | {name: value for name, value in found.items() if value is not None}
        if len(values) < len(_NEEDED):
            continue
        pixels = _strips(session, values)
        if pixels is None:
            continue
        is_thumbnail = not has_thumbnail and to_integer(values["ImageWidth"]) <= _LARGEST_THUMBNAIL
        has_thumbnail |= is_thumbnail
        images.append((marker, _tiff(values, pixels, session.byte_order), is_thumbnail))
    return images


def _value(session: Session, name: str, group1: str) -> str | None:
    """Source: ../ExifTool.pm, sub FindValue."""
    for index in count():
        tag = session.tags.get(f"{name} ({index})" if index else name)
        if tag is None:
            return None
        if tag.group1 == group1:
            return perl_string(tag.raw)
    return None


def _row_size(values: dict[str, str]) -> int:
    bits = values["BitsPerSample"].split()
    return to_integer(values["ImageWidth"]) * sum((to_integer(item) + 7) // 8 for item in bits)


def _strips(session: Session, values: dict[str, str]) -> bytes | None:
    file = session.file
    size = _row_size(values) * to_integer(values["RowsPerStrip"])
    offsets, lengths = values["StripOffsets"].split(), values["StripByteCounts"].split()
    pixels = b""
    for index, offset in enumerate(map(to_integer, offsets)):
        if file is None or index >= len(lengths) or to_integer(lengths[index]) != size:
            return None
        strip = file[offset : offset + size]
        if len(strip) != size:
            session.warn("Error reading binary data from file")
            return None
        pixels += strip
    return pixels


def _tiff(values: dict[str, str], pixels: bytes, order: ByteOrder) -> bytes:
    height = to_integer(values["ImageHeight"])
    bits = [to_integer(item) & 0xFFFF for item in values["BitsPerSample"].split()]
    entries = [
        (0xFE, _LONG, [0]),
        (0x100, _LONG, [to_integer(values["ImageWidth"])]),
        (0x101, _LONG, [height]),
        (0x102, _SHORT, bits),
        (0x103, _SHORT, [1]),
        (0x106, _SHORT, [to_integer(values["PhotometricInterpretation"])]),
        (0x111, _LONG, [0]),
        (0x112, _SHORT, [to_integer(values["Orientation"])]),
        (0x115, _SHORT, [to_integer(values["SamplesPerPixel"])]),
        (0x116, _LONG, [height]),
        (0x117, _LONG, [height * _row_size(values)]),
        (0x11A, _RATIONAL, [72, 1]),
        (0x11B, _RATIONAL, [72, 1]),
        (0x11C, _SHORT, [to_integer(values["PlanarConfiguration"])]),
        (0x128, _SHORT, [2]),
    ]
    prefix = "<" if order == "II" else ">"
    first_value = 10 + 12 * len(entries) + 4
    packed = [
        struct.pack(f"{prefix}{len(numbers)}{'H' if kind == _SHORT else 'I'}", *numbers)
        for _tag_id, kind, numbers in entries
    ]
    pixel_offset = first_value + sum(len(item) for item in packed if len(item) > 4)
    directory, tail = b"", b""
    for (tag_id, kind, numbers), item in zip(entries, packed, strict=True):
        value = struct.pack(f"{prefix}I", pixel_offset) if tag_id == 0x111 else item
        if len(value) > 4:
            tail += value
            value = struct.pack(f"{prefix}I", first_value + len(tail) - len(item))
        length = 1 if kind == _RATIONAL else len(numbers)
        directory += struct.pack(f"{prefix}HHI", tag_id, kind, length) + value.ljust(4, b"\0")
    header = order.encode() + struct.pack(f"{prefix}HIH", 42, 8, len(entries))
    return header + directory + b"\0\0\0\0" + tail + pixels
