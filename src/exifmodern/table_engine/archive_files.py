"""Read what gzip and RAR archives tell about the files in them. ZIP has its own module.

Each reader names its source, a sub in ../exiftool/lib/Image/ExifTool/ZIP.pm.
"""

from __future__ import annotations

lazy import struct

lazy from exifmodern.table_engine.directories import Directory, handle_tag, process_directory
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable, tag_table
lazy from exifmodern.table_engine.values import FileData, Stream, get_integer

_PREFIX = "Image::ExifTool::ZIP::"
_NAME_LIMIT = 4096


# --- gzip ---------------------------------------------------------------------------------------

_HAS_MORE, _HAS_NAME, _HAS_COMMENT = 0x04, 0x08, 0x10


def read_gzip(session: Session, file: FileData, extension: str) -> bool:
    """Source: sub ProcessGZIP."""
    head = file[0:10]
    if len(head) < 9 or not head.startswith(b"\x1f\x8b\x08"):
        return False
    set_file_type(session, extension)
    session.byte_order = "II"
    table, flags = tag_table(f"{_PREFIX}GZIP"), head[3]
    handle_tag(session, table, "2", head[2])
    handle_tag(session, table, "3", flags)
    handle_tag(session, table, "4", get_integer(head, 4, 4, "II"))
    handle_tag(session, table, "8", head[8])
    if len(head) == 9:
        session.warn("Error extracting value for OperatingSystem")
        return True
    handle_tag(session, table, "9", head[9])
    position = 10
    if flags & _HAS_MORE:
        position += 2 + int.from_bytes(file[10:12], "little")
        if len(file) < position:
            return True
    wanted = [tag for tag, flag in (("10", _HAS_NAME), ("11", _HAS_COMMENT)) if flags & flag]
    if wanted and position < len(file):
        parts = file[position : position + _NAME_LIMIT].split(b"\0")
        for tag, text in zip(wanted, parts, strict=False):
            handle_tag(session, table, tag, text.decode("latin-1"))
    return True


# --- RAR ----------------------------------------------------------------------------------------

_OLD_FILE, _OLD_COMMENT, _HAS_LONG_SIZE = 0x74, 0x75, 0x8000
_FILE, _SERVICE, _ENCRYPTION = 2, 3, 4


def read_rar(session: Session, file: FileData, extension: str) -> bool:
    """Source: sub ProcessRAR."""
    start = file[0:8]
    table = tag_table(f"{_PREFIX}RAR5")
    if start.startswith(b"Rar!\x1a\x07\0"):
        set_file_type(session, extension)
        session.byte_order = "II"
        handle_tag(session, table, "FileVersion", "RAR v4")
        count = _read_old_rar(session, file)
    elif start == b"Rar!\x1a\x07\x01\0":
        set_file_type(session, extension)
        handle_tag(session, table, "FileVersion", "RAR v5")
        count = _read_new_rar(session, file, table)
    else:
        return False
    session.fields.pop("DOC_NUM", None)
    if count > 1 and not session.option("Duplicates"):
        session.warn(f"Use the Duplicates option to extract tags for all {count} files", 1)
    return True


def _read_old_rar(session: Session, file: FileData) -> int:
    """Read the blocks of version 4, and return how many files there are."""
    table, stream, count = tag_table(f"{_PREFIX}RAR"), Stream(file, 7), 0
    while len(head := stream.read(7)) == 7:
        kind, flags, size = struct.unpack("<xxBHH", head)
        size -= 7
        if flags & _HAS_LONG_SIZE:
            more = stream.read(4)
            if len(more) < 4:
                break
            size += int.from_bytes(more, "little") - 4
        if size < 0:
            break
        end = stream.position + size
        if kind == _OLD_FILE and size:
            wanted = min(size, _NAME_LIMIT)
            data = stream.read(wanted)
            if len(data) < wanted:
                break
            count += 1
            session.fields["DOC_NUM"] = str(count)
            block = struct.pack("<I", size & 0xFFFFFFFF) + data
            directory = Directory(data=block, length=len(block), may_repeat=True)
            process_directory(session, directory, table)
        elif kind == _OLD_COMMENT and size > 6:
            data = stream.read(size)
            if len(data) < size:
                break
            if data[3] == 0x30:
                session.add_extra_tag("Comment", data[6:].decode("latin-1"))
        stream.position = end
    return count


def _read_number(stream: Stream) -> int:
    """Read a number with 7 bits in each byte, the lowest ones first. Source: sub ReadULEB."""
    result = shift = 0
    while byte := stream.read(1):
        result += (byte[0] & 0x7F) << shift
        shift += 7
        if not byte[0] & 0x80 or shift > 63:
            break
    return result


def _read_new_rar(session: Session, file: FileData, table: TagTable) -> int:
    """Read the headers of version 5, and return how many files there are."""
    stream, count, verbose = Stream(file, 8), 0, session.verbose
    if verbose is not None:
        verbose.enter()
    while True:
        stream.position += 4  # the checksum
        size = _read_number(stream)
        data = stream.read(size)
        if not size or len(data) < size:
            break
        header = Stream(data)
        kind = _read_number(header)
        if kind == _ENCRYPTION:
            session.warn("File is encrypted.")
            break
        if kind not in {_FILE, _SERVICE}:
            continue
        if verbose is not None and kind == _FILE:
            verbose.directory("RAR5 file", size=size)
        flags = _read_number(header)
        _read_number(header)
        packed_size = _read_number(header) if flags & 2 else 0
        if kind == _FILE:
            if flags & 2:
                handle_tag(session, table, "CompressedSize", packed_size)
            if not _read_file_header(session, header, table):
                break
            count += 1
            session.fields["DOC_NUM"] = str(count)
        stream.position += packed_size
    if verbose is not None:
        verbose.leave()
    return count


def _read_file_header(session: Session, header: Stream, table: TagTable) -> bool:
    flags, size = _read_number(header), _read_number(header)
    if not flags & 8:
        handle_tag(session, table, "UncompressedSize", size)
    _read_number(header)
    if flags & 2:
        modified = header.read(4)
        if len(modified) < 4:
            return False
        handle_tag(session, table, "ModifyDate", int.from_bytes(modified, "little"))
    header.position += 4 if flags & 4 else 0
    _read_number(header)
    handle_tag(session, table, "OperatingSystem", _read_number(header))
    length = header.read(1)
    if not length:
        return False
    name = header.read(length[0])
    if len(name) < length[0]:
        return False
    handle_tag(session, table, "ArchivedFileName", name.rstrip(b"\0").decode("latin-1"))
    return True
