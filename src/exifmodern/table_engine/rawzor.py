"""Rawzor files, which are compressed raw files of cameras.

The metadata of the raw file are in one block, compressed with bzip2, so they can be read without
the pixels. Source: ../exiftool/lib/Image/ExifTool/Rawzor.pm.
"""

from __future__ import annotations

lazy import bz2

lazy from exifmodern.table_engine.directories import handle_tag
lazy from exifmodern.table_engine.file_types import (
    override_file_type,
    set_file_type,
    unreadable_reason,
)
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import tag_table
lazy from exifmodern.table_engine.values import FileData, get_integer
lazy from exifmodern.table_engine.whole_files import read_inner_file

_HEADER_SIZE, _BLOCK_HEADER_SIZE = 46, 44
_NEWEST_VERSION = 199
_MAX_SIZE = 200_000_000


def read_rawzor(session: Session, file: FileData, extension: str) -> bool:
    """Source: sub ProcessRWZ."""
    header = file[0:_HEADER_SIZE]
    if len(header) < _HEADER_SIZE or not header.startswith(b"rawzor"):
        return False
    session.byte_order = "II"
    version, creator = (get_integer(header, at, 2, "II") for at in (6, 8))
    size, original_size = (get_integer(header, at, 8, "II") for at in (10, 18))
    table = tag_table("Image::ExifTool::Rawzor::Main")
    handle_tag(session, table, "RawzorRequiredVersion", version)
    handle_tag(session, table, "RawzorCreatorVersion", creator)
    handle_tag(session, table, "OriginalFileSize", original_size)
    if size:
        handle_tag(session, table, "CompressionFactor", original_size / size)
    if problem := _read_original(session, file, extension, version, original_size):
        session.warn(problem)
        return True
    known = session.tags.get("FileType")
    kind = known.raw if known is not None else None
    handle_tag(session, table, "OriginalFileType", kind or "Unknown")
    if kind:
        override_file_type(session, "RWZ")
    else:
        set_file_type(session, extension)
    return True


def _read_original(
    session: Session, file: FileData, extension: str, version: int, original_size: int
) -> str:
    """Read the file that was compressed, with zeros for its pixels. Return what is wrong."""
    if original_size > _MAX_SIZE:
        return "Original file too large to extract metadata"
    if version > _NEWEST_VERSION:
        return f"Version {version} Rawzor images not yet supported"
    position = get_integer(file[0:_HEADER_SIZE], 38, 8, "II")
    if position > 0x7FFFFFFF:
        return "Bad metadata offset"
    header = file[position : position + _BLOCK_HEADER_SIZE]
    if len(header) < _BLOCK_HEADER_SIZE:
        return "Error reading metadata header"
    size, length = get_integer(header, 36, 4, "II"), get_integer(header, 40, 4, "II")
    if not size:
        return ""
    # the metadata are three parts of the original: its start, one in the middle, and its end
    end_0, start_1, end_1, start_2 = (get_integer(header, at, 8, "II") for at in (0, 8, 16, 24))
    position += _BLOCK_HEADER_SIZE
    data = file[position : position + length]
    parts_size = end_0 + end_1 - start_1 + original_size - start_2
    is_ordered = end_0 <= start_1 <= end_1 <= start_2 <= original_size
    if len(data) < length or not is_ordered or parts_size != size:
        return "Error reading image metadata"
    metadata = _decompressed(data, size)
    if metadata is None:
        return "Error uncompressing image metadata"
    middle = end_0 + end_1 - start_1
    original = b"".join(
        (
            metadata[:end_0],
            bytes(start_1 - end_0),
            metadata[end_0:middle],
            bytes(start_2 - end_1),
            metadata[middle:],
        )
    )
    session.fields["DontValidateImageData"] = "1"
    if not read_inner_file(session, original):
        session.add_extra_tag("Error", unreadable_reason(original, extension))
    return ""


def _decompressed(data: bytes, size: int) -> bytes | None:
    decompressor = bz2.BZ2Decompressor()
    try:
        result = decompressor.decompress(data, size + 1)
    except OSError:
        return None
    return result if decompressor.eof and len(result) == size else None
