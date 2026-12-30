"""Read what cameras, drones and phones store for each frame or moment of a video.

Source: ../exiftool/lib/Image/ExifTool, the subroutine that each docstring names.
"""

from __future__ import annotations

lazy import re

lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.directories import Directory, handle_tag
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable
lazy from exifmodern.table_engine.timed_metadata import documents
lazy from exifmodern.table_engine.values import get_integer, read_value

# of the records by Sony: one without a size, and one with others inside
_SONY_LABEL, _SONY_LABEL_SIZE = 0x060E, 16
_SONY_CONTAINER = 0x8300
_PARROT_RECORD = re.compile(rb"[EP]\d")
_PARROT_FIRST_SIZE = 60
# these are longer than they say, because of what is appended to them
_PARROT_SIZES = {b"P2": 56, b"P3": 72}
_POSE_SIZE = 24


def process_rtmd(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read the settings of a Sony camera. Source: Sony.pm, sub Process_rtmd."""
    data, end = directory.data, len(directory.data)
    if end < 2:
        return False
    if session.verbose is not None:
        session.verbose.directory("Sony rtmd", size=end)
    order = session.byte_order
    position = get_integer(data, 0, 2, order)
    while position + 4 < end:
        tag, size = (get_integer(data, position + at, 2, order) for at in (0, 2))
        if not tag:
            break
        if tag == _SONY_LABEL:
            size = _SONY_LABEL_SIZE
        else:
            position += 4
            if tag == _SONY_CONTAINER:
                continue
        if position + size > end:
            break
        handle_tag(
            session,
            table,
            str(tag),
            data=data,
            start=position,
            size=size,
            data_position=directory.data_position + directory.base,
        )
        position += size
    return True


def process_mett(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read the flight data of a drone, or the sensors of a phone.

    Source: Parrot.pm, sub Process_mett.
    """
    data, position, end = directory.data, directory.start, len(directory.data)
    # where it is not known where the data are, there may be the same records again
    data_position = None if directory.may_repeat else directory.data_position
    if session.verbose is not None:
        session.verbose.directory("Parrot mett", size=end)
    kind = session.text("MetaType")
    if table.tags(kind):
        _read_phone_records(session, directory, table, kind)
        return True
    while position + 4 < end:
        name = data[position : position + 2]
        words = int.from_bytes(data[position + 2 : position + 4])
        if not _PARROT_RECORD.match(name):
            if end != _PARROT_FIRST_SIZE:
                break
            # a recording of the first version: without its time, it has the fields of others
            name, position = b"P1", position + 4
            size = end - position
        else:
            size = _PARROT_SIZES.get(name, words * 4 + 4)
        if position + size > end:
            break
        handle_tag(
            session,
            table,
            name.decode("latin-1"),
            data=data,
            start=position,
            size=size,
            data_position=data_position,
            base=directory.base,
        )
        position += size
    return True


def _read_phone_records(session: Session, directory: Directory, table: TagTable, kind: str) -> None:
    data, position, end = directory.data, directory.start, len(directory.data)
    while position < end - 2 and data[position : position + 1] == b"\n":
        size = data[position + 1]
        if position + size + 2 > end:
            session.warn(f"Unexpected length for {kind} record", 1)
            break
        # ExifTool finds the records, but then reads all of the data for each of them
        handle_tag(
            session,
            table,
            kind,
            data=data,
            data_position=directory.data_position,
            base=directory.base,
        )
        position += (size or end - position - 2) + 2


def process_pose(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read how a Kodak camera was moved. Source: Kodak.pm, sub ProcessPose."""
    data, size = directory.data, len(directory.data)
    if size < 0x14:
        return False
    count = get_integer(data, 0x10, 4, session.byte_order)
    if size < 0x14 + count * _POSE_SIZE:
        return False
    if session.verbose is not None:
        session.verbose.directory("Kodak pose", size=size)
    with documents(session):
        _read_poses(session, table, "AngularVelocity", data, 0x14, count)
    position = 0x14 + count * _POSE_SIZE
    if size < position + 0x10:
        return True
    count = get_integer(data, position + 0x0C, 4, session.byte_order)
    position += 0x10
    if size < position + count * _POSE_SIZE:
        return True
    with documents(session):
        _read_poses(session, table, "Accelerometer", data, position, count)
    if not session.has_option("ExtractEmbedded"):
        session.warn("Use the ExtractEmbedded option to extract all accelerometer data", 3)
    return True


def _read_poses(
    session: Session, table: TagTable, name: str, data: bytes, start: int, count: int
) -> None:
    """Store three numbers for each moment. The first are of the file, and not of a document."""
    if not session.has_option("ExtractEmbedded"):
        count = min(count, 1)
    for number in range(count):
        position = start + number * _POSE_SIZE
        value, _fractions = read_value(
            data, position, "rational64s", 3, _POSE_SIZE, session.byte_order
        )
        session.fields["DOC_NUM"] = str(number) if number else ""
        handle_tag(session, table, name, perl_string(value))
