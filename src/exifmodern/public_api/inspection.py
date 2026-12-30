"""Tell how files are made up: their tags and, of JPEG and RIFF files, the parts."""

from __future__ import annotations

lazy from pathlib import Path

lazy from exifmodern.formats.jpeg.container import build_jpeg_inspection
lazy from exifmodern.formats.riff.container import RIFF_SIGNATURES, build_riff_inspection
lazy from exifmodern.json_types import JsonObject
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.public_api.reading import read_metadata
lazy from exifmodern.public_api.requests import (
    Diagnostic,
    MetadataReadRequest,
    OutputRenderRequest,
    PublicOperationStatus,
)
lazy from exifmodern.renderer import JsonRecord


@dataclass(frozen=True)
class FileInspectRequest:
    paths: tuple[Path, ...]


@dataclass(frozen=True)
class FileInspectRecord:
    path: Path
    file_type: str
    values: JsonRecord
    structure: JsonObject


@dataclass(frozen=True)
class FileInspectResult:
    request: FileInspectRequest
    status: PublicOperationStatus
    diagnostics: tuple[Diagnostic, ...]
    records: tuple[FileInspectRecord, ...] = ()


def inspect_file(request: FileInspectRequest) -> FileInspectResult:
    records: list[FileInspectRecord] = []
    diagnostics: list[Diagnostic] = []
    for path in request.paths:
        try:
            records.append(_inspect(path))
        except OSError as exc:
            message = f"Unable to inspect {path}: {exc}"
            diagnostics.append(Diagnostic("file_inspect_failed", message))
        except ValueError as exc:
            diagnostics.append(Diagnostic("unsupported_file_format", f"{path}: {exc}"))
    status: PublicOperationStatus = "ok" if records and not diagnostics else "unsupported"
    return FileInspectResult(request, status, tuple(diagnostics), tuple(records))


def _inspect(path: Path) -> FileInspectRecord:
    with path.open("rb") as file:
        signature = file.read(4)
    render = OutputRenderRequest(
        format="json",
        include_group_names=True,
        group_name_families=(1,),
        allow_duplicate_tags=True,
    )
    read = read_metadata(MetadataReadRequest((path,), render=render))
    values = read.records[0].values if read.records else {}
    file_type = str(values.get("File:FileType") or "")
    if not file_type:
        raise ValueError("this is no file that can be read")
    structure: JsonObject = {}
    if file_type == "JPEG":
        structure = build_jpeg_inspection(path)
    elif signature in RIFF_SIGNATURES:
        structure = build_riff_inspection(path, file_type)
    return FileInspectRecord(path, file_type, values, structure)
