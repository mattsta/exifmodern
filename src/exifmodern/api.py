"""Python-native ExifModern file facade.

This module provides the ergonomic ``import exifmodern`` layer. It delegates to
the structured public API.
"""

from __future__ import annotations

lazy import contextlib
lazy from collections.abc import Mapping, Sequence
lazy from dataclasses import field as dataclass_field
lazy from dataclasses import replace
lazy from functools import cached_property
lazy from pathlib import Path
lazy from tempfile import NamedTemporaryFile

lazy from exifmodern.exiftool_command.reading import request_from_arguments
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.public_api import (
    Diagnostic,
    MetadataAssignment,
    MetadataCopy,
    MetadataReadRecord,
    MetadataReadRequest,
    MetadataReadResult,
    MetadataWriteRequest,
    MetadataWriteResult,
    OutputRenderRequest,
    PublicOperationStatus,
    privacy,
    read_metadata,
    write_metadata,
)
lazy from exifmodern.public_api.privacy import PrivacyFileResult, PrivacyRequest, PrivateItem
lazy from exifmodern.public_api.writing import (
    MetadataChange,
    WritePolicy,
)
lazy from exifmodern.read_graph_runtime.models import (
    TagValue,
)
lazy from exifmodern.renderer import JsonRecord

type MetadataPath = str | Path
type MetadataTagNames = Sequence[str]
type MetadataValues = Mapping[str, TagValue]
type MetadataTagAssignments = Mapping[str, str]
type MetadataDeleteTags = Sequence[str]


@dataclass(frozen=True)
class ExifModernFile:
    """Lazy, typed metadata view over one file.

    Creating the object is cheap. Metadata is read on first access to
    ``result``, ``record``, ``values``, ``rendered_text``, or related helpers.
    """

    path: Path
    tags: tuple[str, ...] = ()
    render: OutputRenderRequest = dataclass_field(default_factory=OutputRenderRequest)
    fast_scan_level: int | None = None

    @classmethod
    def from_path(
        cls,
        path: MetadataPath,
        *,
        tags: MetadataTagNames = (),
        render: OutputRenderRequest | None = None,
        fast_scan_level: int | None = None,
    ) -> ExifModernFile:
        return cls(
            Path(path),
            tuple(tags),
            OutputRenderRequest() if render is None else render,
            fast_scan_level,
        )

    @cached_property
    def request(self) -> MetadataReadRequest:
        return MetadataReadRequest(
            paths=(self.path,),
            tags=self.tags,
            fast_scan_level=self.fast_scan_level,
            render=self.render,
        )

    @cached_property
    def result(self) -> MetadataReadResult:
        return read_metadata(self.request)

    @cached_property
    def record(self) -> MetadataReadRecord | None:
        return self.result.records[0] if self.result.records else None

    @cached_property
    def values(self) -> MetadataValues:
        record = self.record
        return {} if record is None else record.values

    @property
    def status(self) -> PublicOperationStatus:
        return self.result.status

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def diagnostics(self) -> tuple[Diagnostic, ...]:
        return self.result.diagnostics

    @property
    def rendered_text(self) -> str:
        record = self.record
        if record is None:
            return ""
        # some formats have one text for all files, which are one file here
        return record.rendered_text or self.result.rendered_text

    @property
    def rendered_binary(self) -> bytes:
        record = self.record
        return b"" if record is None else record.rendered_binary

    def value(self, tag_name: str) -> TagValue | None:
        return self.values.get(tag_name)

    def text(self, tag_name: str) -> str | None:
        return _tag_value_text(self.value(tag_name))

    def require(self, tag_name: str) -> TagValue:
        value = self.value(tag_name)
        if value is None:
            raise KeyError(tag_name)
        return value

    def group_values(self, group_name: str) -> JsonRecord:
        prefix = f"{group_name}:"
        grouped: JsonRecord = {}
        for key, value in self.values.items():
            if key.startswith(prefix):
                grouped[key.removeprefix(prefix)] = value
        return grouped

    def with_tags(self, *tag_names: str) -> ExifModernFile:
        return ExifModernFile(
            self.path,
            tuple(tag_names),
            self.render,
            self.fast_scan_level,
        )

    def with_render(self, render: OutputRenderRequest) -> ExifModernFile:
        return ExifModernFile(
            self.path,
            self.tags,
            render,
            self.fast_scan_level,
        )

    def write(
        self,
        *,
        assignments: MetadataTagAssignments | None = None,
        delete_tags: MetadataDeleteTags = (),
        output_path: MetadataPath | None = None,
        policy: WritePolicy = "preserve_original",
        preserve_file_times: bool = False,
    ) -> MetadataWriteResult:
        return write_file(
            self.path,
            assignments={} if assignments is None else assignments,
            delete_tags=delete_tags,
            output_path=output_path,
            policy=policy,
            preserve_file_times=preserve_file_times,
        )

    def set_tags(
        self,
        assignments: MetadataTagAssignments,
        *,
        output_path: MetadataPath | None = None,
        policy: WritePolicy = "preserve_original",
    ) -> MetadataWriteResult:
        return self.write(
            assignments=assignments,
            output_path=output_path,
            policy=policy,
        )

    def delete_tags(
        self,
        *tag_names: str,
        output_path: MetadataPath | None = None,
        policy: WritePolicy = "preserve_original",
    ) -> MetadataWriteResult:
        return self.write(
            delete_tags=tag_names,
            output_path=output_path,
            policy=policy,
        )

    def remove_gps(
        self,
        *,
        output_path: MetadataPath | None = None,
        policy: WritePolicy = "preserve_original",
    ) -> MetadataWriteResult:
        return self.delete_tags("GPS:All", output_path=output_path, policy=policy)

    def remove_private_data(
        self,
        *,
        output_path: MetadataPath | None = None,
        in_place: bool = False,
        keep: Sequence[str] = (),
        strict: bool = False,
    ) -> PrivacyFileResult:
        return remove_private_data(
            self.path, output_path=output_path, in_place=in_place, keep=keep, strict=strict
        )

    def edit(self) -> ExifModernEdit:
        return ExifModernEdit(self.path)


@dataclass(frozen=True)
class ExifModernEdit:
    """Pending file edit session.

    Edit methods return a new session with one more change. Changes are made in their order.
    No bytes are written until ``save()`` or ``save_in_place()`` is called.
    """

    path: Path
    changes: tuple[MetadataChange, ...] = ()
    preserve_file_times: bool = False

    def set(self, tag: str, value: str) -> ExifModernEdit:
        """Give a tag a value. Values of the same list tag are added up."""
        return self._with(MetadataAssignment(tag, value))

    def add(self, tag: str, value: str) -> ExifModernEdit:
        """Add a value to a list, or shift a date or a number."""
        return self._with(MetadataAssignment(tag, value, "add_list_value"))

    def delete_value(self, tag: str, value: str) -> ExifModernEdit:
        """Delete a tag, or an item of a list, if it has this value."""
        return self._with(MetadataAssignment(tag, value, "delete_list_value"))

    def set_tags(self, assignments: MetadataTagAssignments) -> ExifModernEdit:
        return self._with(*_metadata_assignments(assignments))

    def delete(self, *tag_names: str) -> ExifModernEdit:
        return self._with(*_metadata_deletes(tag_names))

    def copy_from(self, source: MetadataPath, *tag_names: str) -> ExifModernEdit:
        """Copy tags from another file, or all of them if there are no names."""
        return self._with(MetadataCopy(Path(source), tag_names))

    def remove_gps(self) -> ExifModernEdit:
        return self.delete("GPS:All")

    def with_preserve_file_times(self, preserve: bool = True) -> ExifModernEdit:
        return replace(self, preserve_file_times=preserve)

    def request(
        self,
        *,
        output_path: MetadataPath | None = None,
        policy: WritePolicy = "preserve_original",
    ) -> MetadataWriteRequest:
        return MetadataWriteRequest(
            (self.path,),
            self.changes,
            policy,
            self.preserve_file_times,
            None if output_path is None else str(output_path),
        )

    def save(
        self,
        *,
        output_path: MetadataPath,
        policy: WritePolicy = "preserve_original",
    ) -> MetadataWriteResult:
        return write_metadata(self.request(output_path=output_path, policy=policy))

    def save_in_place(self) -> MetadataWriteResult:
        return write_metadata(self.request(policy="overwrite_original"))

    def _with(self, *changes: MetadataChange) -> ExifModernEdit:
        return replace(self, changes=(*self.changes, *changes))


@dataclass(frozen=True)
class ExifModernBytes:
    """Lazy metadata view over bytes already held in memory.

    The current production reader is path-oriented, so this facade writes bytes
    to a private temporary file for the duration of one structured read and
    deletes the file immediately after extraction.
    """

    data: bytes
    suffix: str = ""
    tags: tuple[str, ...] = ()
    render: OutputRenderRequest = dataclass_field(default_factory=OutputRenderRequest)
    fast_scan_level: int | None = None

    @cached_property
    def result(self) -> MetadataReadResult:
        return _read_bytes_via_temporary_file(
            self.data,
            suffix=self.suffix,
            tags=self.tags,
            render=self.render,
            fast_scan_level=self.fast_scan_level,
        )

    @cached_property
    def record(self) -> MetadataReadRecord | None:
        return self.result.records[0] if self.result.records else None

    @cached_property
    def values(self) -> MetadataValues:
        record = self.record
        return {} if record is None else record.values

    @property
    def status(self) -> PublicOperationStatus:
        return self.result.status

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def diagnostics(self) -> tuple[Diagnostic, ...]:
        return self.result.diagnostics

    def value(self, tag_name: str) -> TagValue | None:
        return self.values.get(tag_name)

    def text(self, tag_name: str) -> str | None:
        return _tag_value_text(self.value(tag_name))


def open_file(
    path: MetadataPath,
    *,
    tags: MetadataTagNames = (),
    render: OutputRenderRequest | None = None,
    fast_scan_level: int | None = None,
) -> ExifModernFile:
    return ExifModernFile.from_path(
        path,
        tags=tags,
        render=render,
        fast_scan_level=fast_scan_level,
    )


def from_bytes(
    data: bytes,
    *,
    suffix: str = "",
    tags: MetadataTagNames = (),
    render: OutputRenderRequest | None = None,
    fast_scan_level: int | None = None,
) -> ExifModernBytes:
    return ExifModernBytes(
        data,
        suffix,
        tuple(tags),
        OutputRenderRequest() if render is None else render,
        fast_scan_level,
    )


def read_file(
    path: MetadataPath,
    *,
    tags: MetadataTagNames = (),
    render: OutputRenderRequest | None = None,
    fast_scan_level: int | None = None,
) -> MetadataValues:
    return open_file(
        path,
        tags=tags,
        render=render,
        fast_scan_level=fast_scan_level,
    ).values


def read_bytes(
    data: bytes,
    *,
    suffix: str = "",
    tags: MetadataTagNames = (),
    render: OutputRenderRequest | None = None,
    fast_scan_level: int | None = None,
) -> MetadataValues:
    return from_bytes(
        data,
        suffix=suffix,
        tags=tags,
        render=render,
        fast_scan_level=fast_scan_level,
    ).values


def read_files(
    paths: Sequence[MetadataPath],
    *,
    tags: MetadataTagNames = (),
    render: OutputRenderRequest | None = None,
    fast_scan_level: int | None = None,
) -> MetadataReadResult:
    return read_metadata(
        MetadataReadRequest(
            paths=tuple(Path(path) for path in paths),
            tags=tuple(tags),
            render=OutputRenderRequest() if render is None else render,
            fast_scan_level=fast_scan_level,
        )
    )


def read_args(args: Sequence[str]) -> MetadataReadResult:
    """Read files with the arguments of ``exiftool``, and return structured results.

    Raises ``ValueError`` if an argument is wrong, or does more than to read files.
    """
    request = request_from_arguments(args)
    # a command prints bytes, and values that nobody sees are not made for it
    return read_metadata(replace(request, render=replace(request.render, prints_bytes=False)))


def write_file(
    path: MetadataPath,
    *,
    assignments: MetadataTagAssignments | None = None,
    delete_tags: MetadataDeleteTags = (),
    output_path: MetadataPath | None = None,
    policy: WritePolicy = "preserve_original",
    preserve_file_times: bool = False,
) -> MetadataWriteResult:
    changes = (*_metadata_deletes(delete_tags), *_metadata_assignments(assignments or {}))
    output = None if output_path is None else str(output_path)
    return write_metadata(
        MetadataWriteRequest((Path(path),), changes, policy, preserve_file_times, output)
    )


def set_tags(
    path: MetadataPath,
    assignments: MetadataTagAssignments,
    *,
    output_path: MetadataPath | None = None,
    policy: WritePolicy = "preserve_original",
) -> MetadataWriteResult:
    return write_file(
        path,
        assignments=assignments,
        output_path=output_path,
        policy=policy,
    )


def delete_tags(
    path: MetadataPath,
    *tag_names: str,
    output_path: MetadataPath | None = None,
    policy: WritePolicy = "preserve_original",
) -> MetadataWriteResult:
    return write_file(
        path,
        delete_tags=tag_names,
        output_path=output_path,
        policy=policy,
    )


def remove_gps(
    path: MetadataPath,
    *,
    output_path: MetadataPath | None = None,
    policy: WritePolicy = "preserve_original",
) -> MetadataWriteResult:
    return delete_tags(path, "GPS:All", output_path=output_path, policy=policy)


def find_private_data(path: MetadataPath, *, keep: Sequence[str] = ()) -> tuple[PrivateItem, ...]:
    """Return the tags of a file that tell about its owner, such as positions and serial numbers."""
    return privacy.find_private_data(Path(path), keep=keep)


def remove_private_data(
    path: MetadataPath,
    *,
    output_path: MetadataPath | None = None,
    in_place: bool = False,
    keep: Sequence[str] = (),
    strict: bool = False,
) -> PrivacyFileResult:
    """Write a file without anything that tells about its owner, and check the result.

    Either ``output_path`` or ``in_place`` is needed. If something private remains, nothing is
    written, and the status is "failed". ``keep`` has names of tags that may stay. With ``strict``,
    the camera and the exposure are removed as well.
    """
    output = None if output_path is None else str(output_path)
    request = PrivacyRequest((Path(path),), tuple(keep), strict, output, in_place)
    return privacy.remove_private_data(request).files[0]


def _read_bytes_via_temporary_file(
    data: bytes,
    *,
    suffix: str,
    tags: tuple[str, ...],
    render: OutputRenderRequest,
    fast_scan_level: int | None,
) -> MetadataReadResult:
    temporary_path: Path | None = None
    try:
        with NamedTemporaryFile(prefix="exifmodern-", suffix=suffix, delete=False) as file:
            file.write(data)
            temporary_path = Path(file.name)
        return read_metadata(
            MetadataReadRequest(
                paths=(temporary_path,),
                tags=tags,
                render=render,
                fast_scan_level=fast_scan_level,
            )
        )
    finally:
        if temporary_path is not None:
            with contextlib.suppress(FileNotFoundError):
                temporary_path.unlink()


def _metadata_assignments(assignments: MetadataTagAssignments) -> tuple[MetadataAssignment, ...]:
    return tuple(MetadataAssignment(tag, value) for tag, value in assignments.items())


def _metadata_deletes(tag_names: MetadataDeleteTags) -> tuple[MetadataAssignment, ...]:
    return tuple(MetadataAssignment(tag, operation="delete") for tag in tag_names)


def _tag_value_text(value: TagValue | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, int | float | bool):
        return str(value)
    if isinstance(value, list):
        return ", ".join(str(item) for item in value)
    return None
