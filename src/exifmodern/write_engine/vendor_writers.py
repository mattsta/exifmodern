"""Small writers for data of Kodak, Samsung and Panasonic, which wrap others."""

from __future__ import annotations

lazy from exifmodern.table_engine.fixups import Fixup
lazy from exifmodern.table_engine.numbers import integer
lazy from exifmodern.table_engine.tables import TagTable
lazy from exifmodern.table_engine.values import ByteOrder
lazy from exifmodern.write_engine.binary_data import write_binary_data
lazy from exifmodern.write_engine.exif import write_exif
lazy from exifmodern.write_engine.writer import OldDirectory, Writer

_ORDERS: dict[bytes, ByteOrder] = {b"II": "II", b"MM": "MM"}
_DISTORTION_SIZE = 32
# the checksums of Panasonic: where they are, and which bytes they are made from
_CHECKSUMS = (
    (2, range(4, 16)),
    (28, range(16, 28)),
    (0, range(2, 30, 2)),
    (30, range(3, 31, 2)),
)


def write_kodak_ifd(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Write a directory that begins with its byte order. Source: Kodak.pm, sub WriteKodakIFD."""
    start = directory.start
    if start <= 0 or start + 2 > len(directory.data):
        return b""
    order = _ORDERS.get(directory.data[start : start + 2])
    if order is None:
        return b""
    writer.session.byte_order = order
    directory.start += 2
    directory.length -= 2
    data = write_exif(writer, directory, table)
    if not data:
        return data
    if directory.fixup is not None:
        # the offsets count from the byte order, and nobody else changes them
        changed = bytearray(data)
        directory.fixup.shift += 2
        directory.fixup.apply(changed)
        directory.fixup = None
        data = bytes(changed)
    return writer.byte_order.encode() + data


def write_samsung_stmn(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Source: Samsung.pm, sub WriteSTMN."""
    directory.fixup = Fixup()
    data = write_binary_data(writer, directory, table)
    if writer.preview is not None:
        # it stays after the image, even if it fits into the EXIF segment
        writer.preview.is_trailer = True
    return data


def write_distortion_info(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Write numbers with checksums. Source: PanasonicRaw.pm, sub WriteDistortionInfo."""
    data = write_binary_data(writer, directory, table)
    if data is None or len(data) != _DISTORTION_SIZE:
        writer.warn("Error wriing DistortionInfo", 1)
        return data
    changed = bytearray(data)
    for position, places in _CHECKSUMS:
        total = 0
        for place in places:
            total = (73 * total + changed[place]) % 0xFFEF
        changed[position : position + 2] = integer(total, 2, writer.byte_order)
    return bytes(changed)
