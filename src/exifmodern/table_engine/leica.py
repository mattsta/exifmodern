"""Maker notes that some Leica cameras put after the image instead of into EXIF.

Source: ../exiftool/lib/Image/ExifTool/Panasonic.pm, sub ProcessLeicaTrailer.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Callable
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer
lazy from exifmodern.table_engine.directories import Directory, process_directory, sub_table
lazy from exifmodern.table_engine.fixups import Fixup
lazy from exifmodern.table_engine.html_dump import DumpFlag
lazy from exifmodern.table_engine.maker_notes import value_pointers
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagInfo
lazy from exifmodern.table_engine.values import FileData, get_integer
lazy from exifmodern.write_engine.rebuilt_notes import rebuild_maker_notes

# the header may come after some garbage
_HEADER = re.compile(rb"(.{0,256})LEICA\0.{4}", re.DOTALL)
HEADER_SIZE = 8
_PREVIEW_TAGS = frozenset({0x300, 0x301})
_NO_POINTER = 0xFFFFFFFF
# what models write between the directory and its first value: zeros, or something with a text
_S2_GAP, _M_GAP = 282, 114
_LENS_TYPE = re.compile(rb".{114}([\x20-\x7e]*\0*)", re.DOTALL)
_SHORTEST_LENS_TYPE = 50


@dataclass(slots=True, eq=False)
class LeicaTrailer:
    """Where the EXIF directory says that the maker notes are."""

    info: TagInfo
    position: int
    size: int
    # to set the pointer to them while a file is written
    fixup: Fixup = field(default_factory=Fixup)


@dataclass(slots=True)
class TrailerNotes:
    """Maker notes that were found. ``data`` is from ``position`` in the file."""

    data: bytes
    position: int
    # where the header is in the data
    start: int
    # to correct the offsets
    shift: int
    info: TagInfo

    @property
    def directory_start(self) -> int:
        return self.start + HEADER_SIZE


def find_trailer_notes(
    session: Session,
    file: FileData,
    trailer: LeicaTrailer,
    place: tuple[int, int] | None,
    say: Callable[[str], None] | None = None,
) -> TrailerNotes | None:
    """Look where EXIF says, or in the trailer at ``place``: its position and size.

    This sets the byte order. ``say`` tells what is found, for -v.
    """
    position, size = place or (trailer.position, trailer.size)
    # as in ExifTool, an empty trailer is one that cannot be read
    size = size or trailer.size
    if size <= 0:
        if place is not None:
            session.warn("Missing Leica MakerNote trailer", 1)
        return None
    data = file[position : position + size] if position >= 0 else b""
    if len(data) != size:
        if place is not None:
            session.warn("Error reading Leica MakerNote trailer", 1)
        return None
    found = _HEADER.match(data)
    if found is None or (found[1] and place is None):
        what = "offset" if place is None else "trailer"
        session.warn(f"Invalid Leica MakerNote {what}", 1)
        return None
    notes = TrailerNotes(data, position, len(found[1]), 0, trailer.info)
    if session.page is not None:
        begin, name = position + notes.start, trailer.info.name
        flags, meaning = DumpFlag.MAKER_NOTES, "Leica MakerNote trailer"
        session.page.show(begin, size - notes.start, f"{name} value", meaning, flags)
        session.page.show(begin, HEADER_SIZE, "MakerNotes header", name)
    elif say := say or (session.verbose.say if session.verbose is not None else None):
        place_text = f"({size} bytes at offset 0x{position:x})"
        say(f"Leica MakerNote trailer {place_text}:")
    session.fields["LeicaTrailerPos"] = position + notes.start
    count = get_integer(data, notes.directory_start, 2, session.byte_order)
    if count >> 8 > count & 0xFF:
        session.byte_order = "MM" if session.byte_order == "II" else "II"
    # with the wrong byte order, ExifTool does not find the values here
    values = notes.directory_start + 2 + 12 * count + 4
    if values < size:
        notes.shift = _offset_shift(session, notes, values)
    return notes


def _offset_shift(session: Session, notes: TrailerNotes, values: int) -> int:
    """Return how far the offsets are off, by where the first value should be."""
    pointers = value_pointers(notes.data, notes.directory_start, session.byte_order)
    known = [
        pointer
        for tag_id, pointer in pointers.items()
        if tag_id not in _PREVIEW_TAGS and pointer not in {0, _NO_POINTER}
    ]
    if not known:
        return 0
    expected = _expected_gap(session, notes.data, values)
    if expected is None:
        session.warn("Unrecognized Leica trailer structure")
        return 0
    gap = min(known) - (values + notes.position)
    option = session.option("FixBase")
    if gap == expected and option is None:
        return 0
    shift = expected - gap
    if option is None:
        session.warn(f"Possibly incorrect maker notes offsets (fixed by {shift})", 1)
        return shift
    shift = shift if option == "" else to_integer(option)
    session.warn(f"Adjusted MakerNotes base by {shift}", 1)
    return shift


def _expected_gap(session: Session, data: bytes, values: int) -> int | None:
    if session.text("Model") == "S2":
        rest = data[values:]
        zeros = len(rest) - len(rest.lstrip(b"\0"))
        if zeros == len(rest):
            return None
        # ExifTool leaves the zeros out when it writes
        return _S2_GAP if zeros >= _S2_GAP else 0
    found = _LENS_TYPE.match(data, values)
    return _M_GAP if found is not None and len(found[1]) >= _SHORTEST_LENS_TYPE else None


def read_leica_trailer(session: Session, file: FileData, place: tuple[int, int] | None) -> None:
    """Read the maker notes that are waiting, if they are where they should be."""
    trailer = session.leica_trailer
    if trailer is None:
        return
    if place is not None or trailer.size <= 0:
        # there is no other place to look
        session.leica_trailer = None
    order = session.byte_order
    notes = find_trailer_notes(session, file, trailer, place)
    if notes is not None:
        session.leica_trailer = None
        directory = _directory(notes)
        table = sub_table(notes.info, notes.info.table)
        process_directory(session, directory, table)
        if session.wants_block(notes.info.name):
            _store_block(session, notes)
    session.byte_order = order


def _directory(notes: TrailerNotes) -> Directory:
    return Directory(
        notes.data,
        notes.directory_start,
        len(notes.data) - notes.directory_start,
        data_position=notes.position - notes.shift,
        base=notes.shift,
        name="MakerNotes",
        tag_name=notes.info.name,
        parent="ExifIFD",
        tag_info=notes.info,
    )


def _store_block(session: Session, notes: TrailerNotes) -> None:
    directory = _directory(notes)
    directory.start -= HEADER_SIZE
    directory.length += HEADER_SIZE
    session.fields["MAKER_NOTE_BYTE_ORDER"] = session.byte_order
    rebuilt = rebuild_maker_notes(session, directory, sub_table(notes.info, notes.info.table))
    data, fixup = notes.data, None
    if rebuilt is not None:
        data, fixup = rebuilt
    elif len(notes.data) > 4:
        session.warn("Error rebuilding maker notes (may be corrupt)")
    key = session.found(notes.info, data.decode("latin-1"), group1="ExifIFD")
    if key is not None:
        session.tags[key].fixup = fixup
