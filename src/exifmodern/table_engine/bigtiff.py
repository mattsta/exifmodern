"""Read BigTIFF images, whose offsets have 64 bits.

Source: ../exiftool/lib/Image/ExifTool/BigTIFF.pm.
"""

from __future__ import annotations

lazy import re

lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.directories import handle_tag
lazy from exifmodern.table_engine.exif_directory import FORMAT_NAMES
lazy from exifmodern.table_engine.exif_page import (
    ShownEntry,
    show_big_directory,
    show_big_entry,
)
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.html_dump import DumpFlag
lazy from exifmodern.table_engine.session import Choice, Session
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, tag_table
lazy from exifmodern.table_engine.values import FORMAT_SIZES, FileData, get_integer, read_value

_START = re.compile(rb"MM\0\x2b\0\x08\0\0|II\x2b\0\x08\0\0\0")
_MAX_OFFSET, _MAX_SIGNED = 0x7FFFFFFF, (1 << 63) - 1


def read_bigtiff(session: Session, file: FileData, extension: str) -> bool:
    """Source: sub ProcessBTF."""
    head = file[0:16]
    if len(head) < 16 or not _START.match(head):
        return False
    set_file_type(session, extension, "BTF")
    session.byte_order = "II" if head.startswith(b"II") else "MM"
    start = get_integer(head, 8, 8, session.byte_order)
    if session.page is not None:
        order = "Little" if session.byte_order == "II" else "Big"
        session.page.show(0, 8, "BigTIFF header", f"Byte order: {order} endian")
        session.page.show(8, 8, "IFD0 pointer", f"Offset: 0x{start:08x}")
    _read_directory(session, file, start, "IFD0", tag_table("Image::ExifTool::Exif::Main"))
    if session.text("FILE_TYPE") == "TIFF":
        add_page_count(session)
    return True


def add_page_count(session: Session) -> None:
    if session.fields.get("MultiPage"):
        session.add_extra_tag("PageCount", session.text("PageCount"))


def _read_directory(
    session: Session,
    file: FileData,
    start: int,
    name: str,
    table: TagTable,
    offset_name: str = "",
) -> None:
    if session.is_repeated(start, name, table):
        return
    with session.directory(name):
        _read_chain(session, file, start, name, table, offset_name)


def _read_chain(
    session: Session, file: FileData, start: int, name: str, table: TagTable, offset_name: str
) -> None:
    """Read a directory and those that follow it. Source: sub ProcessBigIFD.

    On the page of -htmlDump, ``offset_name`` is that of the offset to the directory.
    """
    order = session.byte_order
    while True:
        if start > _MAX_OFFSET and not session.has_option("LargeFileSupport"):
            session.warn("Huge offsets not supported (LargeFileSupport not set)")
            return
        head = file[start : start + 8]
        if start > _MAX_SIGNED:
            session.warn(f"Bad {name} offset")
            return
        if len(head) < 8:
            session.warn(f"Truncated {name} count")
            return
        count = get_integer(head, 0, 8, order)
        if session.verbose is not None and session.page is None:
            session.verbose.directory(name, count)
        size = count * 20
        if size > _MAX_OFFSET:
            session.warn("Huge directory counts not yet supported")
            return
        entries = file[start + 8 : start + 8 + size]
        if len(entries) < size:
            session.warn(f"Truncated {name} directory")
            return
        pointer = file[start + 8 + size : start + 16 + size]
        next_name = ""
        if session.page is not None:
            following = get_integer(pointer, 0, 8, order) if len(pointer) == 8 else None
            next_name = show_big_directory(session.page, start, name, count, following, offset_name)
        for index in range(count):
            if not _read_entry(session, file, entries, index, start + 8, name, table, offset_name):
                return
        offset_name = next_name
        match = re.fullmatch(r"(IFD|SubIFD)(\d*)", name)
        if match is None:
            return
        name = f"{match[1]}{int(match[2] or 0) + 1}"
        if len(pointer) < 8:
            session.warn(f"Bad {name} pointer")
            return
        start = get_integer(pointer, 0, 8, order)
        if not start or session.is_repeated(start, name, table):
            return


def _read_entry(
    session: Session,
    file: FileData,
    entries: bytes,
    index: int,
    position: int,
    directory: str,
    table: TagTable,
    offset_name: str,
) -> bool:
    """Read an entry, and return whether to go on with the next one."""
    order, entry = session.byte_order, index * 20
    tag, number = (get_integer(entries, entry + at, 2, order) for at in (0, 2))
    count = get_integer(entries, entry + 4, 8, order)
    format_name = FORMAT_NAMES.get(number)
    if format_name is None:
        if session.page is not None:
            tip = f"Bad format value: {number}"
            place, meaning = position + entry, "[invalid IFD entry]"
            session.page.show(place, 20, meaning, tip, DumpFlag.NEW_LINE, offset_name)
        session.warn(f"Unknown format ({number}) for {directory} tag 0x{tag:x}")
        return False
    size = count * FORMAT_SIZES[format_name]
    choice = session.choose(table, str(tag))
    verbose = session.verbose
    if choice is Choice.NONE and verbose is None and session.page is None:
        return True
    place = position + entry + 12
    # where ExifTool says that a value in the entry is
    shown_place = position + entry + 12
    data = entries[entry + 12 : entry + 12 + min(size, 8)]
    if size > 8:
        if size > _MAX_OFFSET:
            session.warn(f"Can't handle {directory} entry {index} (huge size)")
            return True
        place = shown_place = get_integer(entries, entry + 12, 8, order)
        if place > _MAX_OFFSET and not session.has_option("LargeFileSupport"):
            session.warn(f"Can't handle {directory} entry {index} (LargeFileSupport not set)")
            return True
        data = file[place : place + size]
        if len(data) < size:
            session.warn(f"Error reading {directory} entry {index}")
            return True
    if choice is Choice.NEEDS_VALUE:
        choice = session.choose(table, str(tag), data.decode("latin-1"))
    value, rational = read_value(data, 0, format_name, count, size, order)
    info = choice if isinstance(choice, TagInfo) else None
    inner_name = ""
    if session.page is not None:
        shown = ShownEntry(
            index=index,
            tag_id=tag,
            info=info,
            position=position + entry,
            offset=place,
            value_position=place,
            size=size,
            format_name=format_name,
            declared="",
            count=count,
            read_format=format_name,
            value=value,
            rational=rational,
            is_wrong_format=False,
            is_out_of_order=False,
        )
        inner_name = show_big_entry(session.page, directory, shown, offset_name)
    if verbose is not None and (info is None or info.has("SubIFD") or info.sub_directory is None):
        verbose.tag(
            str(tag),
            info,
            value,
            table=table,
            data=data,
            size=size,
            position=shown_place,
            index=index,
            format_name=format_name,
            count=count if info is not None and info.has("SubIFD") else 0,
        )
    if not isinstance(choice, TagInfo):
        return True
    if choice.has("SubIFD"):
        for number, offset in enumerate(perl_string(value).split()):
            name = f"{choice.name}{number or ''}"
            if offset.isdigit():
                _read_directory(session, file, int(offset), name, table, inner_name)
        return True
    if choice.sub_directory is None:
        session.set_group1(directory)
        session.found(choice, value, rational=rational, format_name=format_name)
        session.set_group1("")
    else:
        key = handle_tag(
            *(session, table, str(tag), value),
            data=data,
            start=0,
            size=size,
            data_position=place,
            format_name=format_name,
            info=choice,
            index=index,
        )
        if key is not None:
            session.tags[key].group1 = directory
    return True
