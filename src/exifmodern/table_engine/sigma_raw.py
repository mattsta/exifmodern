"""Read Sigma X3F files. Source: ../exiftool/lib/Image/ExifTool/SigmaRaw.pm."""

from __future__ import annotations

lazy import struct

lazy from exifmodern.table_engine.binary_data import process_binary_data
lazy from exifmodern.table_engine.directories import (
    Directory,
    handle_tag,
    process_directory,
    sub_table,
)
lazy from exifmodern.table_engine.jpeg import read_embedded_jpeg
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, new_tag_info, tag_table
lazy from exifmodern.table_engine.values import FileData

_PREFIX = "Image::ExifTool::SigmaRaw::"
_EXTENDED_SIZE = 160
_JPEG_HEADER = b"SECi\0\0\x02\0\x02\0\0\0\x12\0\0\0"
_MAX_ENTRIES = 10_000


def read_x3f(session: Session, file: FileData) -> bool:
    header = file[0:0x300]
    if len(header) < 40 or not header.startswith(b"FOVb"):
        return False
    session.byte_order = "II"
    minor, major = struct.unpack_from("<HH", header, 4)
    version = float(f"{major}.{minor}")
    if version > 5:
        message = f"Untested X3F version ({major}.{minor}). Please submit sample for testing"
        session.warn(message, 1)
    size, wanted = 40, 40
    if version >= 4:
        size = wanted = 0x300
    elif version > 2:
        # a text was added at the end in version 2.3
        size = 104 if version > 2.2 else 72
        wanted = size + _EXTENDED_SIZE
    if len(header) < wanted:
        session.warn("Error reading X3F header")
        return True
    table = tag_table(f"{_PREFIX}Main")
    name = "Header4" if version >= 4 else "Header"
    handle_tag(session, table, name, data=header[:wanted], size=size)
    pointer = file[len(file) - 4 : len(file)]
    if problem := _read_directory(session, file, int.from_bytes(pointer, "little"), table):
        session.warn(problem)
    return True


def _read_directory(session: Session, file: FileData, start: int, table: TagTable) -> str:
    """Read the sections of a file. Returns what is wrong, or an empty text.

    Source: sub ProcessX3FDirectory.
    """
    head = file[start : start + 12]
    if len(head) < 12:
        return "Truncated X3F image"
    if not head.startswith(b"SECd"):
        return "Bad section header"
    count = min(int.from_bytes(head[8:12], "little"), _MAX_ENTRIES)
    entries = file[start + 12 : start + 12 + 12 * count]
    if len(entries) < 12 * count:
        return "Truncated X3F directory"
    verbose = session.verbose
    with session.directory("SigmaRaw"):
        if verbose is not None:
            verbose.directory("X3F Subsection", count)
        for index, (offset, size, raw_tag) in enumerate(struct.iter_unpack("<II4s", entries)):
            tag = raw_tag.decode("latin-1")
            choice = session.choose(table, tag)
            if verbose is not None:
                verbose.note(f"{index}) {tag} Subsection ({size} bytes):")
                shown = file[offset : offset + size]
                if verbose.level > 2 and len(shown) < size:
                    return "Truncated image"
                verbose.dump(shown)
            if not isinstance(choice, TagInfo):
                continue
            if choice.name == "PreviewImage":
                header = file[offset : offset + 28]
                if len(header) < 28:
                    return "Error reading PreviewImage header"
                if not header.startswith(_JPEG_HEADER):
                    if session.wants_image_hash and header[8:9] != b"\x02":
                        data = file[offset + 28 : offset + size]
                        session.hash_image(data, "SigmaRaw IMAG", size - 28)
                    continue
                offset, size = offset + 28, size - 28
            data = file[offset : offset + size]
            if len(data) < size:
                return f"Error reading {choice.name} data"
            if choice.name == "PreviewImage" and data.startswith(b"\xff\xd8\xff\xe1"):
                session.fields["IsJpgFromRaw"] = 1
                again = session.choose(table, tag)
                session.fields.pop("IsJpgFromRaw", None)
                choice = again if isinstance(again, TagInfo) else choice
            if choice.sub_directory is not None:
                directory = Directory(data=data, length=size, may_repeat=True, tag_info=choice)
                process_directory(session, directory, sub_table(choice, table))
                continue
            if choice.name == "JpgFromRaw":
                read_embedded_jpeg(session, data, offset)
                session.byte_order = "II"
            session.found(choice, data.decode("latin-1"))
    return ""


def process_header(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read the header, and the optional extension after it."""
    process_binary_data(session, directory, table)
    start = directory.start + directory.length
    extension = directory.data[start : start + _EXTENDED_SIZE]
    if len(extension) == _EXTENDED_SIZE:
        extended, verbose = tag_table(f"{_PREFIX}HeaderExt"), session.verbose
        if verbose is not None:
            verbose.directory("X3F HeaderExt", 32)
            verbose.dump(directory.data, start)
        for index, tag in enumerate(extension[:32]):
            if tag:
                position = start + 32 + index * 4
                handle_tag(
                    session,
                    extended,
                    str(tag),
                    data=directory.data,
                    start=position,
                    size=4,
                    index=index,
                )
        if verbose is not None:
            verbose.note(f"({extension[:32].count(0)} entries unused)")
    return True


def process_properties(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read pairs of names and values in 16-bit characters."""
    data = directory.data
    if len(data) < 24 or not data.startswith(b"SECp"):
        session.warn("Bad properties header")
        return False
    count, kind, length = struct.unpack_from("<8xII4xI", data)
    if len(data) < 24 + 8 * count + length:
        session.warn("Truncated Property directory")
        return False
    if session.verbose is not None:
        session.verbose.directory("Properties", count)
    if kind:
        session.warn(f"Unsupported character format {kind}")
        return False
    start = 24 + 8 * count
    text = data[start : start + length * 2]
    characters = len(text) // 2

    def text_at(position: int) -> str:
        end = position
        while end < characters and text[end * 2 : end * 2 + 2] != b"\0\0":
            end += 1
        decoded = text[position * 2 : end * 2].decode("utf-16-le", "surrogatepass")
        return decoded.encode("utf-8", "surrogatepass").decode("latin-1")

    pairs = struct.iter_unpack("<II", data[24:start])
    for index, (name_position, value_position) in enumerate(pairs):
        if name_position >= characters or value_position >= characters:
            session.warn("Bad Property pointer")
            return False
        tag, value = text_at(name_position), text_at(value_position)
        info = None
        if not table.tags(tag) and session.unknown_level and tag.isidentifier():
            info = new_tag_info(table, tag, f"SigmaRaw_{tag}", unknown=1)
        handle_tag(
            session,
            table,
            tag,
            value,
            info=info,
            data=data,
            start=start + 2 * value_position,
            size=2 * (len(value) + 1),
            index=index,
        )
    return True
