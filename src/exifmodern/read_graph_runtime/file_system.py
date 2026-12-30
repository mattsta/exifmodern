"""Tags that ExifTool reports for every file: its own version and what the file system knows."""

from __future__ import annotations

lazy from pathlib import Path

lazy from exifmodern.compatibility import EXIFTOOL_COMPATIBILITY_VERSION
lazy from exifmodern.exiftool_compat.core import convert_unix_time
lazy from exifmodern.json_types import JsonObject
lazy from exifmodern.read_graph_runtime.exif_tags import tags_by_name
lazy from exifmodern.read_graph_runtime.models import (
    ReadGraphRuntimeOptions,
    ReadTag,
    TagProvenance,
    TagValue,
    current_dispatch_read_graph_runtime_options,
)
lazy from exifmodern.services.system_metadata import (
    exiftool_permissions,
    numeric_system_tags,
    read_system_tags,
    resource_fork_size,
)
lazy from exifmodern.table_engine.verbose import VerboseOutput

_TABLE = "Image::ExifTool::Extra"
_FOLLOWERS = {"FileName": "BaseName", "Directory": "FilePath"}
_MAC_TABLES = "Image::ExifTool::MacOS::"
# what tags_by_name tells of itself, if it is about macOS
_TOLD_BEFORE = frozenset({"FileCreateDate", "Warning"})
# an option of our own: the content comes from another program, which has compressed it
IS_PIPE = "IsPipe"
_PIPE_PERMISSIONS = 0o010660


def file_system_tags(
    path: Path,
    display_path: str,
    options: ReadGraphRuntimeOptions | None = None,
    verbose: VerboseOutput | None = None,
) -> list[ReadTag]:
    """Return the tags. ``verbose`` is told about those that programs of macOS find."""
    options = options or current_dispatch_read_graph_runtime_options()
    version = TagProvenance("ExifTool", _TABLE, "ExifToolVersion", "derived-warning")
    tags = [ReadTag("ExifToolVersion", EXIFTOOL_COMPATIBILITY_VERSION, version, None)]
    program_tags, tags_of_file = tags_by_name(path, options, verbose)
    tags += program_tags
    try:
        values = read_system_tags(path, display_path)
        numbers = numeric_system_tags(path)
    except OSError:
        return tags
    if dict(options.exiftool_options).get(IS_PIPE):
        values, numbers = _as_of_pipe(values, numbers)
    for name, value in values.items():
        if not isinstance(value, str | int | float):
            continue
        number: TagValue | None = numbers.get(name)
        if name.endswith("Date"):
            value = number = _date_with_options(path, name, options) or value
        tags.append(ReadTag(name, value, _system_provenance(name), None, number))
        # these follow the tag that they are a part of, or that is a part of them
        follower = _FOLLOWERS.get(name)
        tags += [tag for tag in tags_of_file if tag.name == follower]
    return tags + [tag for tag in tags_of_file if tag.name not in _FOLLOWERS.values()]


def _as_of_pipe(values: JsonObject, numbers: dict[str, int]) -> tuple[JsonObject, dict[str, int]]:
    """Return what the system knows of a pipe. It has no size."""
    shown = {
        **values,
        "FilePermissions": exiftool_permissions(_PIPE_PERMISSIONS),
    }
    del shown["FileSize"]
    return shown, {**numbers, "FilePermissions": int(f"{_PIPE_PERMISSIONS:o}")}


def tell_file_system_tags(verbose: VerboseOutput, path: Path, tags: list[ReadTag]) -> None:
    """Tell about these tags as ExifTool does while it adds them: before any conversion.

    ``file_system_tags`` told about those of macOS already.
    """
    try:
        status = path.stat()
    except OSError:
        return
    values = {
        "FileSize": status.st_size,
        "ResourceForkSize": resource_fork_size(path),
        **{name: int(getattr(status, field)) for name, field in _TIMES.items()},
    }
    for tag in tags:
        if tag.name in _TOLD_BEFORE or tag.provenance.table_name.startswith(_MAC_TABLES):
            continue
        value = values.get(tag.name, tag.value)
        if tag.name == "FilePermissions":
            value = int(str(tag.numeric_value), 8)
        if isinstance(value, str | int | float):
            shown = value.encode().decode("latin-1") if isinstance(value, str) else value
            verbose.value(tag.name, shown)


_TIMES = {
    "FileModifyDate": "st_mtime",
    "FileAccessDate": "st_atime",
    "FileInodeChangeDate": "st_ctime",
}


def _date_with_options(path: Path, name: str, options: ReadGraphRuntimeOptions) -> str:
    """Return a date with the fractions or the time zone that options ask for, if any do."""
    settings = dict(options.exiftool_options)
    digits = settings.get("SystemTimeRes", "0")
    keeps_utc = settings.get("KeepUTCTime", "0") not in {"", "0"}
    if (digits == "0" and not keeps_utc) or name not in _TIMES:
        return ""
    # like ExifTool, without the fraction that the file system knows
    seconds = int(getattr(path.stat(), _TIMES[name]))
    return str(convert_unix_time([seconds, 1, digits], keeps_utc=keeps_utc))


def _system_provenance(name: str) -> TagProvenance:
    return TagProvenance(
        "System",
        _TABLE,
        name,
        "filesystem",
        family_0_group="File",
        family_1_group="System",
        family_2_group="Time" if name.endswith("Date") else "Other",
    )
