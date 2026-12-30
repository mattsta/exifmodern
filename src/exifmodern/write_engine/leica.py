"""Write maker notes that Leica puts after the image of a JPEG file.

Source: lib/Image/ExifTool/Panasonic.pm, sub ProcessLeicaTrailer.
"""

from __future__ import annotations

lazy from exifmodern.table_engine.directories import sub_table
lazy from exifmodern.table_engine.leica import (
    HEADER_SIZE,
    LeicaTrailer,
    TrailerNotes,
    find_trailer_notes,
)
lazy from exifmodern.table_engine.values import FileData
lazy from exifmodern.write_engine.old_ifd import LOAD_PREVIEW
lazy from exifmodern.write_engine.writer import OldDirectory, Writer


def write_leica_notes(
    writer: Writer, file: FileData, trailer: LeicaTrailer, place: tuple[int, int], position: int
) -> tuple[bytes | None, int]:
    """Return the new trailer, and how much garbage it has before the maker notes.

    ``place`` is the position and the size of the old one, and ``position`` where the new one
    goes. There is no new one if the old one stays.
    """
    session = writer.session
    order = session.byte_order
    session.fields["LeicaTrailerPos"] = None
    notes = find_trailer_notes(session, file, trailer, place, lambda text: writer.say(0, text))
    if notes is None:
        # ExifTool sets a wrong pointer here
        return None, -place[0]
    if session.text("Model") != "S2":
        writer.warn("Leica MakerNote trailer too messed up to edit.  Copying as a block", 1)
        return notes.data, notes.start
    try:
        return _write(writer, notes, position), notes.start
    finally:
        session.byte_order = order


def _write(writer: Writer, notes: TrailerNotes, position: int) -> bytes | None:
    header = notes.data[: notes.directory_start]
    directory = OldDirectory(
        notes.data,
        notes.directory_start,
        len(notes.data) - notes.directory_start,
        data_position=notes.position - notes.shift,
        base=notes.shift,
        name="MakerNotes",
        name_in_table=notes.info.name,
        parent="ExifIFD",
        tag_info=notes.info,
        new_position=position + len(header),
        has_address=True,
    )
    new = writer.write_directory(directory, sub_table(notes.info, notes.info.table))
    preview, writer.preview = writer.preview, None
    if not new:
        return new
    if preview is not None:
        data = bytearray(new)
        # it counts from the header
        preview.fixup.set_pointers(data, "PreviewImage", len(data) + HEADER_SIZE)
        new = bytes(data) + (LOAD_PREVIEW if preview.data is None else preview.data)
    return header + new
