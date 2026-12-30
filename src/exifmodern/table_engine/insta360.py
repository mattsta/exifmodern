"""Read the trailer that Insta360 cameras write after videos and pictures.

Source: ../exiftool/lib/Image/ExifTool/QuickTimeStream.pl, sub ProcessInsta360.
"""

from __future__ import annotations

lazy import re
lazy import struct

lazy from exifmodern.exiftool_compat.core import convert_unix_time
lazy from exifmodern.exiftool_compat.tiff import make_tiff_header
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_string
lazy from exifmodern.table_engine.directories import Directory, handle_tag
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable, tag_table
lazy from exifmodern.table_engine.timed_metadata import (
    METERS_PER_SECOND,
    documents,
    joined,
    start_document,
    store,
)
lazy from exifmodern.table_engine.values import FileData

MAGIC = b"8db42d694ccc418790edff439fe026bf"
_FOOTER_SIZE, _RECORD_FOOTER_SIZE = 78, 6
# the sizes of the entries in a record; 0 if it varies
_ENTRY_SIZES = {0x000: 0, 0x200: 0, 0x300: 0, 0x400: 16, 0x600: 8, 0x700: 53}
_MAX_READINGS = 20000
_LONG_READING, _SHORT_READING = 56, 20


def read_insta360(session: Session, file: FileData, end: int, name: str = "Insta360") -> int:
    """Read the trailer before ``end``. Return its length, or 0 if there is none."""
    footer = file[max(0, end - _FOOTER_SIZE) : end]
    if len(footer) < _FOOTER_SIZE or not footer.endswith(MAGIC):
        return 0
    length = int.from_bytes(footer[38:42], "little")
    if length > end:
        session.warn("Bad Insta360 trailer size")
        return 0
    session.show_trailer(name, end - length, file, length)
    if not session.has_option("ExtractEmbedded"):
        session.warn(
            "Use ExtractEmbedded option to extract timed metadata from Insta360 trailer", 3
        )
        return length
    group0, group1 = session.group0, session.group1
    session.group0 = "Trailer"
    session.set_group1("Insta360")
    session.byte_order = "II"
    with documents(session):
        footer = footer[:_RECORD_FOOTER_SIZE]
        _read_records(session, file[end - length : end], footer, end - length)
    session.byte_order = "MM"
    session.group0 = group0
    session.set_group1(group1)
    return length


def process_insta360(session: Session, directory: Directory, _table: TagTable) -> bool:
    """Read the content of a box, which is not in memory."""
    if directory.file is None:
        return False
    end = directory.start + directory.length
    return bool(read_insta360(session, directory.file, end, directory.name))


def _read_records(session: Session, trailer: bytes, footer: bytes, start: int) -> None:
    """Read the records from the last one to the first, or in the order of their list.

    The trailer is at ``start`` in the file.
    """
    position = len(trailer) - _FOOTER_SIZE
    entries: list[tuple[int, int]] | None = None
    while True:
        kind, length = struct.unpack("<HI", footer)
        position -= length
        if position < 0:
            return
        if session.verbose is not None:
            place = f"offset 0x{start + position:x}, {length} bytes"
            session.verbose.say(f"Insta360 Record 0x{kind:x} ({place}):")
            session.verbose.dump(trailer[position : position + length])
        if kind == 0:
            if not length:
                return
            if entries is None:
                entries = _listed_records(trailer[position : position + length], len(trailer))
        elif not _read_record(session, kind, trailer[position : position + length]):
            return
        if entries is not None:
            if not entries:
                return
            position, _length = entries.pop(0)
        else:
            position -= _RECORD_FOOTER_SIZE
        if position < 0:
            return
        footer = trailer[position : position + _RECORD_FOOTER_SIZE]
        if len(footer) < _RECORD_FOOTER_SIZE:
            return


def _listed_records(data: bytes, size: int) -> list[tuple[int, int]]:
    """Return where the footers of the records are that a table lists."""
    return [
        (offset + length, length)
        for kind, length, offset in struct.iter_unpack("<HII", data[: len(data) // 10 * 10])
        if kind and length and offset + length < size
    ]


def _read_record(session: Session, kind: int, data: bytes) -> bool:
    """Read a record, and return whether to go on."""
    if kind == 0x101:
        _read_maker_notes(session, data)
        return True
    size = _ENTRY_SIZES.get(kind)
    if kind == 0x300:
        size = _reading_size(data)
        if len(data) > _MAX_READINGS * size and session.warn(
            "Insta360 accelerometer data is huge. Processing only the first "
            f"{_MAX_READINGS} records",
            2,
        ):
            data = data[: _MAX_READINGS * size]
    elif kind == 0x200:
        size = len(data)
    if not size:
        return True
    if len(data) % size and kind != 0x700:
        session.warn(f"Unexpected Insta360 record 0x{kind:x} length")
        return True
    if kind == 0x200:
        _store_preview(session, data)
        return True
    for position in range(0, len(data) - size + 1, size):
        entry = data[position : position + size]
        if kind == 0x700:
            if not _store_position(session, entry):
                break
            continue
        start_document(session)
        moment = f"{int.from_bytes(entry[:8], 'little') / 1000:.3f}"
        if kind == 0x600:
            store(session, {"VideoTimeStamp": moment})
        elif kind == 0x400:
            exposure = struct.unpack_from("<d", entry, 8)[0]
            store(session, {"TimeCode": moment, "ExposureTime": exposure})
        else:
            values = (
                struct.unpack_from("<6d", entry, 8)
                if size == _LONG_READING
                else [(value - 0x8000) / 1000 for value in struct.unpack_from("<6H", entry, 8)]
            )
            store(
                session,
                {
                    "TimeCode": moment,
                    "Accelerometer": joined(values[:3]),
                    "AngularVelocity": joined(values[3:]),
                },
            )
    return True


def _reading_size(data: bytes) -> int:
    fits_short, fits_long = (len(data) % size == 0 for size in (_SHORT_READING, _LONG_READING))
    if fits_long != fits_short:
        return _LONG_READING if fits_long else _SHORT_READING
    return _LONG_READING if data[16:19] == bytes(3) else _SHORT_READING


def _store_preview(session: Session, data: bytes) -> None:
    if data.startswith(b"\xff\xd8\xff"):
        session.add_extra_tag("PreviewImage", data.decode("latin-1"))
    elif data[:4] == b"\1\0\0\0" and data[8:9] == b"\1" and len(data) >= 40:
        if int.from_bytes(data[4:8], "little") == len(data):
            width, height = struct.unpack_from("<2I", data, 16)
            header = to_string(make_tiff_header([width, height, 1, 8]))
            image = header + data[40:].decode("latin-1")
            session.add_extra_tag("PreviewTIFF", image)


def _store_position(session: Session, entry: bytes) -> bool:
    """Store a position, and return whether the ones after it can be valid."""
    seconds, unknown, milliseconds, state = struct.unpack_from("<IIHc", entry)
    north, east = entry[19:20], entry[28:29]
    # some have the letter O for the west
    if north not in {b"N", b"S"} or east not in {b"E", b"W", b"O"}:
        if state == b"V":
            return True
        session.warn("Unrecognized INSV GPS format")
        return False
    if state != b"A":
        return True
    latitude, longitude = (struct.unpack_from("<d", entry, at)[0] for at in (11, 20))
    speed, track, altitude = struct.unpack_from("<3d", entry, 29)
    fraction = re.sub("0+$", "", f".{milliseconds:03d}") if milliseconds else ""
    start_document(session)
    store(
        session,
        {
            "GPSDateTime": f"{to_string(convert_unix_time([seconds]))}{fraction}Z",
            "GPSLatitude": -abs(latitude) if north == b"S" else latitude,
            "GPSLongitude": longitude if east == b"E" else -abs(longitude),
            "GPSSpeed": speed * METERS_PER_SECOND,
            "GPSTrack": track,
            "GPSAltitude": altitude,
        },
    )
    if session.unknown_level:
        store(session, {"Unknown02": unknown})
    return True


def _read_maker_notes(session: Session, data: bytes) -> None:
    table, position = tag_table("Image::ExifTool::QuickTime::INSV_MakerNotes"), 0
    for _index in range(4):
        if position + 2 > len(data):
            return
        tag, length = data[position], data[position + 1]
        value = data[position + 2 : position + 2 + length]
        if len(value) < length:
            return
        handle_tag(session, table, str(tag), value.decode("latin-1"))
        position += 2 + length
