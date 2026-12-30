"""Write a new file from an old one, with all that belongs to it in the file system.

Source: lib/Image/ExifTool/Writer.pl, sub WriteInfo.
"""

from __future__ import annotations

lazy import shutil
lazy import sys
lazy from io import BytesIO
lazy from tempfile import TemporaryFile
lazy from typing import BinaryIO, Literal

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import system_path
lazy from exifmodern.table_engine.values import FileContent
lazy from exifmodern.write_engine.file_system import (
    delete,
    exists,
    file_times,
    open_file,
    set_modify_date,
    set_system_tags,
)
lazy from exifmodern.write_engine.files import check_changes, new_writer, write_data
lazy from exifmodern.write_engine.new_values import NewValues
lazy from exifmodern.write_engine.writer import Writer

_RESOURCE_FORK = "/..namedfork/rsrc"


@dataclass(frozen=True, slots=True)
class Written:
    """0 after an error, 1 if there is a new file, and 2 if it is the same as the old one."""

    status: Literal[0, 1, 2]
    # it has the errors, the warnings, and what the option Verbose says
    writer: Writer


def write_whole_file(
    values: NewValues,
    source: str | bytes,
    target: str | BinaryIO,
    wanted_type: str = "",
    name: str = "",
) -> Written:
    """Write a file with new values.

    ``source`` is the name of a file, or its data, or an empty name to make a new file.
    ``target`` is the name of a file that is not there, or a stream. ``wanted_type`` is the type of
    the new file if its name does not tell it. ``name`` is what data is called.
    """
    if isinstance(source, bytes):
        with BytesIO(source) as file:
            return _write(values, file, name, target, wanted_type, is_file=False)
    if not source:
        return _write(values, None, "", target, wanted_type)
    opened = open_file(source, "rb")
    if opened is None:
        writer = new_writer(values, None)
        writer.error("Error opening file")
        return Written(0, writer)
    with opened:
        return _write(values, opened, source, target, wanted_type)


def _write(
    values: NewValues,
    file: BinaryIO | None,
    source: str,
    target: str | BinaryIO,
    wanted_type: str,
    *,
    is_file: bool = True,
) -> Written:
    writer = new_writer(values, None if file is None else FileContent(file))
    if not isinstance(target, str):
        _write_to_stream(writer, file, source, target, wanted_type)
        return _finished(writer)
    if exists(target, for_writing=True):
        writer.error(f"File already exists: {target}")
        return Written(0, writer)
    output = open_file(target, "w+b")
    if output is None:
        writer.error(f"Error creating file: {target}")
        return Written(0, writer)
    times = file_times(source) if source and is_file else None
    try:
        with output:
            _write_content(writer, file, source, output, wanted_type, target)
        if not writer.errors and source and is_file:
            _copy_resource_fork(writer, source, target)
    except BaseException:
        # an unfinished file would be in the way the next time
        delete(target)
        raise
    if writer.errors:
        delete(target)
        return Written(0, writer)
    if set_system_tags(writer, target) > 0:
        writer.changes += 1
    if source:
        set_modify_date(writer, target, times[1] if times else None)
    return _finished(writer)


def _finished(writer: Writer) -> Written:
    check_changes(writer)
    if writer.errors:
        return Written(0, writer)
    return Written(1 if writer.changes else 2, writer)


def _write_to_stream(
    writer: Writer, file: BinaryIO | None, source: str, stream: BinaryIO, wanted_type: str
) -> None:
    """Write to standard output, which has no way back."""
    with TemporaryFile() as output:
        _write_content(writer, file, source, output, wanted_type, "")
        output.seek(0)
        shutil.copyfileobj(output, stream)


def _write_content(
    writer: Writer,
    file: BinaryIO | None,
    source: str,
    output: BinaryIO,
    wanted_type: str,
    target: str,
) -> None:
    try:
        if file is not None:
            write_data(writer, FileContent(file), output, source, wanted_type)
        else:
            write_data(writer, None, output, f"new.{wanted_type}" if wanted_type else target)
    except OSError:
        writer.error("Error writing output file")


def _copy_resource_fork(writer: Writer, source: str, target: str) -> None:
    """Copy the second part that files on macOS may have, or leave it out if it is deleted."""
    if sys.platform != "darwin":
        return
    try:
        size = system_path(source + _RESOURCE_FORK).stat().st_size
    except OSError:
        return
    if not size:
        return
    if "RSRC" in writer.values.deleted_groups:
        writer.say(0, "Deleting Mac OS resource fork")
        writer.changes += 1
        return
    writer.say(0, "Copying Mac OS resource fork")
    fork = open_file(source + _RESOURCE_FORK, "rb")
    if fork is None:
        writer.error("Error opening Mac OS resource fork", 2)
        return
    with fork:
        output = open_file(target + _RESOURCE_FORK, "wb")
        if output is None:
            writer.warn("Error creating Mac OS resource fork")
            return
        try:
            with output:
                shutil.copyfileobj(fork, output)
        except OSError:
            writer.error("Error copying Mac OS resource fork", 2)
