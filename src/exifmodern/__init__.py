"""Python-native ExifModern metadata API."""

from __future__ import annotations

lazy from exifmodern.api import (
    ExifModernBytes,
    ExifModernEdit,
    ExifModernFile,
    MetadataDeleteTags,
    MetadataPath,
    MetadataTagAssignments,
    MetadataTagNames,
    MetadataValues,
    delete_tags,
    find_private_data,
    from_bytes,
    open_file,
    read_args,
    read_bytes,
    read_file,
    read_files,
    remove_gps,
    remove_private_data,
    set_tags,
    write_file,
)
lazy from exifmodern.compatibility import VERSION as __version__
lazy from exifmodern.configuration.loading import Configuration, load_configuration

__all__ = [
    "Configuration",
    "ExifModernBytes",
    "ExifModernEdit",
    "ExifModernFile",
    "MetadataDeleteTags",
    "MetadataPath",
    "MetadataTagAssignments",
    "MetadataTagNames",
    "MetadataValues",
    "__version__",
    "delete_tags",
    "find_private_data",
    "from_bytes",
    "load_configuration",
    "open_file",
    "read_args",
    "read_bytes",
    "read_file",
    "read_files",
    "remove_gps",
    "remove_private_data",
    "set_tags",
    "write_file",
]
