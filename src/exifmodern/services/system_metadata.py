"""Filesystem-backed System pseudo-tags."""

from __future__ import annotations

lazy import stat
lazy import sys
lazy from datetime import datetime
lazy from pathlib import Path

lazy from exifmodern.given_path import split_name
lazy from exifmodern.json_types import JsonObject


def read_system_tags(path: Path, display_path: str | None = None) -> JsonObject:
    path_stat = path.stat()
    directory, file_name = split_name(display_path or path.as_posix())
    fork_size = resource_fork_size(path)
    fork = {"ResourceForkSize": exiftool_file_size(fork_size)} if fork_size else {}
    # that of a pipe is only what waits in it
    has_size = not stat.S_ISFIFO(path_stat.st_mode)
    size = {"FileSize": exiftool_file_size(path_stat.st_size)} if has_size else {}
    return {
        "FileName": file_name,
        "Directory": directory,
        **size,
        **fork,
        "FileModifyDate": exiftool_datetime(path_stat.st_mtime),
        "FileAccessDate": exiftool_datetime(path_stat.st_atime),
        "FileInodeChangeDate": exiftool_datetime(path_stat.st_ctime),
        "FilePermissions": exiftool_permissions(path_stat.st_mode),
    }


def numeric_system_tags(path: Path) -> dict[str, int]:
    """Return the values that ``read_system_tags`` converts to other text, as ``-n`` shows them."""
    path_stat = path.stat()
    numbers = {"FileSize": path_stat.st_size, "FilePermissions": int(f"{path_stat.st_mode:o}")}
    if fork_size := resource_fork_size(path):
        numbers["ResourceForkSize"] = fork_size
    return numbers


def resource_fork_size(path: Path) -> int:
    """Return the size of the second part that a file can have on macOS."""
    if sys.platform != "darwin":
        return 0
    try:
        return (path / "..namedfork/rsrc").stat().st_size
    except OSError:
        return 0


def exiftool_file_size(size_bytes: int) -> str:
    if size_bytes < 2000:
        return f"{size_bytes} bytes"
    if size_bytes < 10000:
        return f"{size_bytes / 1000:.1f} kB"
    if size_bytes < 2000000:
        return f"{size_bytes / 1000:.0f} kB"
    if size_bytes < 10000000:
        return f"{size_bytes / 1000000:.1f} MB"
    if size_bytes < 2000000000:
        return f"{size_bytes / 1000000:.0f} MB"
    if size_bytes < 10000000000:
        return f"{size_bytes / 1000000000:.1f} GB"
    return f"{size_bytes / 1000000000:.0f} GB"


def exiftool_datetime(timestamp: float) -> str:
    value = datetime.fromtimestamp(timestamp).astimezone()
    offset = value.strftime("%z")
    return f"{value:%Y:%m:%d %H:%M:%S}{offset[:3]}:{offset[3:]}"


def exiftool_permissions(mode: int) -> str:
    type_character = exiftool_file_type_character(mode)
    permission_bits = (
        (stat.S_IRUSR, "r"),
        (stat.S_IWUSR, "w"),
        (stat.S_IXUSR, "x"),
        (stat.S_IRGRP, "r"),
        (stat.S_IWGRP, "w"),
        (stat.S_IXGRP, "x"),
        (stat.S_IROTH, "r"),
        (stat.S_IWOTH, "w"),
        (stat.S_IXOTH, "x"),
    )
    return type_character + "".join(char if mode & bit else "-" for bit, char in permission_bits)


def exiftool_file_type_character(mode: int) -> str:
    file_type = stat.S_IFMT(mode)
    return {
        stat.S_IFIFO: "p",
        stat.S_IFCHR: "c",
        stat.S_IFDIR: "d",
        stat.S_IFBLK: "b",
        stat.S_IFLNK: "l",
        stat.S_IFSOCK: "s",
    }.get(file_type, "-")
