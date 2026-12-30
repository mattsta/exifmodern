"""Write ICC profiles, which ExifTool changes only as a whole. Source: ICC_Profile.pm."""

from __future__ import annotations

lazy from typing import BinaryIO

lazy from exifmodern.table_engine.bitmap_files import is_icc_profile
lazy from exifmodern.table_engine.tables import TagTable
lazy from exifmodern.table_engine.values import FileData
lazy from exifmodern.write_engine.tag_names import extra_rule
lazy from exifmodern.write_engine.writer import OldDirectory, Writer

_NAME = "ICC_Profile"
_CHECKED_BYTES = 24


def write_icc_profile(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Return the new profile. Its tags cannot be written one by one."""
    # other profiles, such as AsShotICCProfile, are not meant by this tag
    return _new_profile(writer) if directory.name == _NAME else None


def _new_profile(writer: Writer) -> bytes | None:
    rule = extra_rule(_NAME)
    entry = writer.values.find(rule) if rule is not None else None
    new = writer.new_data(entry) or b""
    if not writer.is_overwriting(entry, new.decode("latin-1")):
        return None
    writer.changes += 1
    return new


def write_icc_file(writer: Writer, data: FileData, output: BinaryIO) -> bool:
    """Source: sub WriteICC."""
    head = data[0:_CHECKED_BYTES]
    if head and not is_icc_profile(head):
        return False
    if profile := _new_profile(writer):
        output.write(profile)
    else:
        writer.error("No ICC information to write")
    return True
