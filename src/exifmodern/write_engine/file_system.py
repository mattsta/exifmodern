"""Write what the file system knows of a file: its name, its times, its permissions and links.

Source: lib/Image/ExifTool/Writer.pl, subs SetFileModifyDate, SetFileName, SetSystemTags,
CopyFileAttrs, SetFileTime, GetNewFileName and IsSameFile; ExifTool.pm, sub CreateDirectory.
"""

from __future__ import annotations

lazy import os
lazy import shutil
lazy import stat
lazy from collections.abc import Callable
lazy from typing import BinaryIO, Literal

lazy from exifmodern.perl_text import system_name, system_path, words
lazy from exifmodern.table_engine.numbers import decimal
lazy from exifmodern.write_engine.conversions import NewItem
lazy from exifmodern.write_engine.mac_tags import set_mac_tags
lazy from exifmodern.write_engine.tag_names import extra_rule
lazy from exifmodern.write_engine.writer import Writer

# whether a file was changed, or nothing was to do, or it did not work
type Done = Literal[1, 0, -1]
type LinkKind = Literal["Link", "SymLink", "Test"]

_PERMISSIONS = 0o7777


# --- files --------------------------------------------------------------------------------------


def exists(name: str, *, for_writing: bool = False) -> bool:
    """Whether there is a file. One can write to a pipe as if it were not there.

    A link to a file that is gone is there for writing, because a new file would follow it.
    """
    try:
        mode = system_path(name).stat().st_mode
    except ValueError:
        return False
    except OSError:
        return for_writing and system_path(name).is_symlink()
    return not (for_writing and stat.S_ISFIFO(mode))


def is_directory(name: str) -> bool:
    try:
        return system_path(name).is_dir()
    except ValueError:
        return False


def open_file(name: str, mode: Literal["rb", "wb", "r+b", "w+b"]) -> BinaryIO | None:
    """Open a file, which the caller closes. Return nothing if that is not possible."""
    try:
        return system_path(name).open(mode)
    except OSError:
        return None


def rename(old: str, new: str) -> bool:
    try:
        system_path(old).rename(system_path(new))
    except OSError:
        return False
    return True


def delete(name: str) -> bool:
    try:
        system_path(name).unlink()
    except OSError:
        return False
    return True


def create_directory(name: str) -> str | None:
    """Create the directory for a file. Return nothing if it is there, or else what went wrong."""
    directory = name[: name.rfind("/") + 1]
    if not directory or is_directory(directory):
        return None
    path = ""
    result: str | None = None
    for part in directory.rstrip("/").split("/"):
        path += part
        if part and not is_directory(path):
            try:
                system_path(path).mkdir()
            except OSError:
                return f"Error creating directory {path}"
            result = ""
        path += "/"
    return result


def can_append(name: str) -> bool:
    """Whether a file can be written. A new one is there after this, and it is empty."""
    try:
        with system_path(name).open("ab"):
            return True
    except OSError:
        return False


def new_file_name(old: str, new: str) -> str:
    """Return the path for a new name, a new directory, or both."""
    directory, slash, name = old.rpartition("/")
    if new.endswith("/"):
        return new + name
    return new if "/" in new else directory + slash + new


def is_same_file(first: str, second: str) -> bool:
    """Whether two names that differ only in their case are of one file."""
    if first.lower() != second.lower():
        return False
    try:
        return system_path(first).samefile(system_path(second))
    except OSError:
        return False


def file_times(name: str) -> tuple[int, int] | None:
    """Return when a file was read and changed, in seconds."""
    try:
        status = system_path(name).stat()
    except OSError:
        return None
    return int(status.st_atime), int(status.st_mtime)


def set_file_times(writer: Writer, name: str, times: tuple[int, int]) -> bool:
    """Set when a file was read and changed. Writes a warning if that is not possible."""
    if not _change_times(writer, name, times):
        if _can_open(name, "r+b"):
            writer.warn("Error setting file time")
        return False
    return True


def _change_times(writer: Writer, name: str, times: tuple[int, int]) -> bool:
    """Set the times of a file, also of one that cannot be opened. Source: sub SetFileTime."""
    path = system_path(name)
    is_open = _can_open(name, "r+b")
    if not (is_open or _can_open(name, "rb") or path.is_dir()):
        writer.warn(f"GetFileTime error for '{name}'")
    try:
        os.utime(path, times)
    except OSError:
        if not is_open:
            writer.warn("Error updating file time")
        return False
    return True


def _can_open(name: str, mode: Literal["rb", "r+b"]) -> bool:
    file = open_file(name, mode)
    if file is not None:
        file.close()
    return file is not None


def copy_attributes(writer: Writer, source: str, target: str) -> None:
    """Give a new file the permissions and owners of the old one, if they are not written."""
    try:
        status = system_path(source).stat()
    except OSError:
        return
    path = system_path(target)
    values = writer.values
    if values.value(values.find_by_name("FilePermissions")) is None:
        _ignore_errors(lambda: path.chmod(status.st_mode & _PERMISSIONS))
    user, group = writer.value_by_name("FileUserID"), writer.value_by_name("FileGroupID")
    if user is None or group is None:
        user_number = status.st_uid if user is None else _number(user)
        group_number = status.st_gid if group is None else _number(group)
        _ignore_errors(lambda: os.chown(path, user_number, group_number))


def _ignore_errors(change: Callable[[], None]) -> bool:
    try:
        change()
    except OSError:
        return False
    return True


def _number(value: NewItem) -> int:
    """Return a value as a number, by Perl's rules for text."""
    text = decimal(str(value))
    return int(float(text)) if text is not None else 0


# --- tags -----------------------------------------------------------------------------------------


def set_modify_date(writer: Writer, name: str, original: int | None = None) -> Done:
    """Set when a file was changed, to a new date or by moving the old one, ``original``."""
    values = writer.values
    entry = values.find_by_name("FileModifyDate")
    if values.value(entry) is None:
        return 0
    how = writer.is_overwriting(entry)
    if not how:
        return 0
    if how < 0:
        if original is None:
            times = file_times(name)
            if times is None:
                writer.warn(f"GetFileTime error for '{name}'")
                return 0
            original = times[1]
        if not writer.is_overwriting(entry, original):
            return 0
    value = values.value(entry)
    if value is None:
        return 0
    seconds = _number(value)
    if not _change_times(writer, name, (seconds, seconds)):
        writer.warn("Error setting FileModifyDate")
        return -1
    writer.changes += 1
    writer.written.add("FileModifyDate")
    writer.say_value("+ FileModifyDate", str(value))
    return 1


def set_file_name(
    writer: Writer, name: str, new_name: str, kind: LinkKind | None = None, *, is_free: bool = False
) -> Done:
    """Rename a file, or make a link to it, or with ``Test`` only tell what would be done.

    ``is_free`` tells that a file with the new name will not be there any more.
    """
    new_name = new_name.replace("\0", "")
    if not new_name:
        writer.warn("New file name is empty")
        return -1
    is_link = kind in {"Link", "SymLink"}
    if exists(new_name, for_writing=True) and not is_free:
        if name == new_name and not is_link:
            writer.warn("File name is unchanged")
            return 0
        if is_link or not is_same_file(name, new_name):
            writer.warn(f"File '{new_name}' already exists")
            return -1
    if kind == "Test":
        writer.messages.append(f"'{name}' --> '{new_name}'")
        return 1
    problem = create_directory(new_name)
    if problem:
        writer.warn(f"Error creating directory for '{new_name}'")
        return -1
    if problem is not None:
        writer.say(0, f"Created directory for '{new_name}'")
    if kind == "Link":
        return _link(writer, name, new_name)
    if kind == "SymLink":
        return _symbolic_link(writer, name, new_name)
    if not rename(name, new_name) and not _move(writer, name, new_name):
        return -1
    writer.changes += 1
    writer.say_value("+ FileName", new_name)
    return 1


def _link(writer: Writer, name: str, new_name: str) -> Done:
    if not _ignore_errors(lambda: os.link(system_path(name), system_path(new_name))):
        writer.warn(f"Error creating hard link '{new_name}'")
        return -1
    writer.changes += 1
    writer.say_value("+ HardLink", new_name)
    return 1


def _symbolic_link(writer: Writer, name: str, new_name: str) -> Done:
    new_name = new_name.removeprefix("./")
    if not name.startswith("/") and "/" in new_name:
        # the path has to be right from the directory of the link
        name = words(os.path.realpath(system_name(name)))
    if not _ignore_errors(lambda: system_path(new_name).symlink_to(system_path(name))):
        writer.warn(f"Error creating symbolic link '{new_name}'")
        return -1
    writer.changes += 1
    writer.say_value("+ SymLink", new_name)
    return 1


def _move(writer: Writer, name: str, new_name: str) -> bool:
    """Copy a file and delete the old one, for another file system."""
    source = open_file(name, "rb")
    if source is None:
        writer.error(f"Error opening '{name}'")
        return False
    with source:
        target = open_file(new_name, "wb")
        if target is None:
            writer.error(f"Error creating '{new_name}'")
            return False
        try:
            with target:
                shutil.copyfileobj(source, target)
        except OSError:
            delete(new_name)
            writer.error(f"Error writing '{new_name}'")
            return False
    if times := file_times(name):
        set_file_times(writer, new_name, times)
    if not delete(name):
        writer.warn("Error removing old file")
    return True


def set_system_tags(writer: Writer, name: str) -> Done:
    """Set permissions, owners, and what macOS keeps for a file."""
    result: Done = 0
    path = system_path(name)
    permissions = writer.value_by_name("FilePermissions")
    if permissions is not None:
        mode = _number(permissions) & _PERMISSIONS
        if _ignore_errors(lambda: path.chmod(mode)):
            writer.say_value("+ FilePermissions", str(permissions))
            result = 1
        else:
            writer.warn("Error setting FilePermissions")
            result = -1
    user, group = writer.value_by_name("FileUserID"), writer.value_by_name("FileGroupID")
    if user is not None or group is not None:
        user_number = -1 if user is None else _number(user)
        group_number = -1 if group is None else _number(group)
        if _ignore_errors(lambda: os.chown(path, user_number, group_number)):
            if user_number >= 0:
                writer.say_value("+ FileUserID", str(user))
            if group_number >= 0:
                writer.say_value("+ FileGroupID", str(group))
            result = 1
        else:
            writer.warn("Error setting FileGroup/UserID")
            result = result or -1
    mac_result = set_mac_tags(writer, name)
    if mac_result == 1 or not result:
        result = mac_result
    if (rule := extra_rule("ZoneIdentifier")) and writer.values.for_rule(rule):
        writer.warn("ZoneIdentifer is a Windows-only tag")
        result = result or -1
    return result
