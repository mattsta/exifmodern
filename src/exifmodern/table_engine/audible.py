"""Read Audible audio books. Source: ../exiftool/lib/Image/ExifTool/Audible.pm, sub ProcessAA."""

from __future__ import annotations

lazy import re

lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import Directory, handle_tag, new_tag
lazy from exifmodern.table_engine.document_files import unescape_html
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable, tag_name, tag_table
lazy from exifmodern.table_engine.values import FileData, get_integer

_DICTIONARY, _CHAPTERS, _COVER = 2, 6, 11
# where the type of a picture is
_COVER_TYPE = 0x0A
_MAX_CONTENTS, _MAX_CHUNK, _MAX_ENTRIES = 0xC00, 100000000, 0x200


def read_audible(session: Session, file: FileData, extension: str) -> bool:
    head = file[0:16]
    if len(head) < 16 or head[4:8] != b"\x57\x90\x75\x36":
        return False
    if get_integer(head, 0, 4, "MM") != len(file):
        return False
    set_file_type(session, extension)
    session.byte_order = "MM"
    size = 12 * get_integer(head, 8, 4, "MM")
    if size > _MAX_CONTENTS:
        session.warn("Invalid TOC")
        return True
    contents = file[16 : 16 + size]
    if len(contents) < size:
        session.warn("Truncated TOC")
        return True
    table = tag_table("Image::ExifTool::Audible::Main")
    for entry in range(0, size, 12):
        kind, offset, length = (get_integer(contents, entry + at, 4, "MM") for at in (0, 4, 8))
        if kind not in {_DICTIONARY, _CHAPTERS, _COVER} or not length:
            continue
        if kind == _CHAPTERS:
            count = file[offset : offset + 4]
            if length >= 4 and len(count) == 4:
                handle_tag(session, table, "_chapter_count", int.from_bytes(count))
            continue
        if length > _MAX_CHUNK:
            session.warn(f"Chunk {kind} too big")
            continue
        data = file[offset : offset + length]
        if len(data) < length:
            session.warn(f"Chunk {kind} read error")
            break
        if kind == _COVER:
            _read_cover(session, table, data, offset)
        else:
            _read_dictionary(session, table, data, offset)
    return True


def _read_cover(session: Session, table: TagTable, data: bytes, offset: int) -> None:
    if len(data) < 8:
        return
    size, start = (get_integer(data, at, 4, "MM") for at in (0, 4))
    start -= offset
    if start >= 8 and start + size <= len(data):
        handle_tag(session, table, "_cover_art", data[start : start + size].decode("latin-1"))


def _read_dictionary(session: Session, table: TagTable, data: bytes, offset: int) -> None:
    if len(data) < 4:
        session.warn("Bad dictionary")
        return
    count, position = get_integer(data, 0, 4, "MM"), 4
    if count > _MAX_ENTRIES:
        session.warn("Bad dictionary count")
        return
    if session.verbose is not None:
        session.verbose.directory("Audible Metadata", count)
    for index in range(count):
        start = position + 9
        if start > len(data):
            session.warn("Truncated dictionary")
            break
        middle = start + get_integer(data, position + 1, 4, "MM")
        position = middle + get_integer(data, position + 5, 4, "MM")
        if position > len(data):
            session.warn("Bad dictionary entry")
            break
        tag = data[start:middle].decode("latin-1")
        if not table.tags(tag):
            name = re.sub(r"_(.)", lambda match: match[1].upper(), tag_name(tag))
            new_tag(table, tag, name)
        value = unescape_html(data[middle:position].decode("latin-1"))
        handle_tag(
            session,
            table,
            tag,
            decode_text(value, "UTF8", "MM"),
            data=data,
            start=middle,
            size=position - middle,
            data_position=offset,
            index=index,
        )


# --- atoms in M4B files ---------------------------------------------------------------------------


def process_audible_meta(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read the tags of an audio book or of a chapter. Source: sub ProcessAudible_meta."""
    data, order = directory.data, session.byte_order
    if len(data) < 4:
        return False
    count, position = get_integer(data, 0, 4, order), 4
    if session.verbose is not None:
        session.verbose.directory("Audible_meta", count)
    for index in range(count):
        if position + 3 > len(data) or data[position] not in {0, 0x80}:
            break
        middle = position + 3 + get_integer(data, position + 1, 2, order)
        tag = data[position + 3 : middle].decode("latin-1")
        start = middle + 6
        if start > len(data) or not tag or get_integer(data, middle, 2, order) != 1:
            break
        size = get_integer(data, middle + 2, 4, order)
        position = start + size
        if position > len(data):
            break
        if not table.tags(tag):
            new_tag(table, tag, tag_name(tag if re.search(r"[a-z]", tag) else tag.lower()))
        value = data[start:position].decode("latin-1")
        handle_tag(
            session,
            table,
            tag,
            decode_text(value, "UTF8", order),
            data=data,
            start=start,
            size=size,
            data_position=directory.data_position,
            index=index,
        )
    return True


def process_audible_cvrx(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read the picture of an audio book. Source: sub ProcessAudible_cvrx."""
    data, order = directory.data, session.byte_order
    middle = _COVER_TYPE + get_integer(data, _COVER_TYPE - 2, 2, order)
    size = get_integer(data, middle + 2, 4, order)
    if len(data) < _COVER_TYPE or middle + 6 + size > len(data):
        return False
    if session.verbose is not None:
        session.verbose.directory("Audible_cvrx", size=len(data))
    places = {
        "CoverArtType": (_COVER_TYPE, middle - _COVER_TYPE),
        "CoverArt": (middle + 6, size),
    }
    for tag, (start, length) in places.items():
        handle_tag(
            session,
            table,
            tag,
            data=data,
            start=start,
            size=length,
            data_position=directory.data_position,
        )
    return True
