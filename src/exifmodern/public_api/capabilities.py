"""Tell what the program can do, and look up tags for that."""

from __future__ import annotations

lazy from pathlib import Path

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.public_api.requests import Diagnostic, PublicOperationStatus
lazy from exifmodern.public_api.tag_lookup import (
    TagLookupCapabilitySummary,
    index_problem,
    tag_lookup_summary,
)
lazy from exifmodern.services.tag_lookup_runtime import (
    TagLookupRuntimeCapability,
    TagLookupSelectionResult,
    load_tag_lookup_runtime_service,
)


@dataclass(frozen=True)
class CapabilityQueryRequest:
    include_experimental: bool = False
    tag_names: tuple[str, ...] = ()
    writable_tag_names: tuple[str, ...] = ()
    tag_lookup_package_path: Path | None = None


@dataclass(frozen=True)
class CapabilitySurfaceDescriptor:
    name: str
    status: PublicOperationStatus
    summary: str


@dataclass(frozen=True)
class CapabilityDescriptor:
    name: str
    status: PublicOperationStatus
    summary: str
    surfaces: tuple[CapabilitySurfaceDescriptor, ...] = ()


@dataclass(frozen=True)
class CapabilityQueryResult:
    request: CapabilityQueryRequest
    status: PublicOperationStatus
    capabilities: tuple[CapabilityDescriptor, ...]
    diagnostics: tuple[Diagnostic, ...] = ()
    tag_lookup_summary: TagLookupCapabilitySummary | None = None
    tag_lookup_capabilities: tuple[TagLookupRuntimeCapability, ...] = ()
    tag_lookup_writable_selections: tuple[TagLookupSelectionResult, ...] = ()


_CAPABILITIES: tuple[CapabilityDescriptor, ...] = (
    CapabilityDescriptor(
        name="capabilities",
        status="ok",
        summary="What the program can do, and where it differs.",
    ),
    CapabilityDescriptor(
        name="read",
        status="ok",
        summary=(
            "Reads the metadata of all file types that ExifTool reads, with its "
            "options and output formats."
        ),
        surfaces=(
            CapabilitySurfaceDescriptor(
                name="native-jpeg-basic-read",
                status="ok",
                summary="Reads JPEG files with all their metadata.",
            ),
            CapabilitySurfaceDescriptor(
                name="native-riff-read",
                status="ok",
                summary="Reads WAV, AVI, WebP and other RIFF files.",
            ),
            CapabilitySurfaceDescriptor(
                name="native-png-textual-read",
                status="ok",
                summary="Reads PNG files, with their text and metadata chunks.",
            ),
            CapabilitySurfaceDescriptor(
                name="native-bmp-read",
                status="ok",
                summary="Reads the headers of BMP files.",
            ),
            CapabilitySurfaceDescriptor(
                name="native-mp3-read",
                status="ok",
                summary="Reads MP3 files, with their audio header and ID3 tags.",
            ),
            CapabilitySurfaceDescriptor(
                name="native-matroska-read",
                status="ok",
                summary="Reads Matroska and WebM files.",
            ),
            CapabilitySurfaceDescriptor(
                name="output-files",
                status="ok",
                summary=(
                    "Writes a file for each source or for each tag, with ExifTool's formats "
                    "for names (-w, -W)."
                ),
            ),
            CapabilitySurfaceDescriptor(
                name="conditions-formats-and-order",
                status="ok",
                summary=(
                    "Chooses files with -if, prints them with -p, and sorts them with -fileOrder."
                ),
            ),
            CapabilitySurfaceDescriptor(
                name="bounded-output-filter",
                status="ok",
                summary="Changes values with -api Filter.",
            ),
            CapabilitySurfaceDescriptor(
                name="full-exiftool-read-surface",
                status="ok",
                summary="Reads what ExifTool reads, with a few known differences.",
            ),
        ),
    ),
    CapabilityDescriptor(
        name="inspect",
        status="ok",
        summary="Tells how files are made up, with all tags.",
        surfaces=(
            CapabilitySurfaceDescriptor(
                name="native-jpeg-inspect",
                status="ok",
                summary="Lists the segments of JPEG files.",
            ),
            CapabilitySurfaceDescriptor(
                name="native-riff-inspect",
                status="ok",
                summary="Lists the chunks of WAV, AVI and WebP files.",
            ),
            CapabilitySurfaceDescriptor(
                name="full-exiftool-inspect-surface",
                status="not_yet_implemented",
                summary=(
                    "Other files have their tags only. -v3 and -htmlDump show their structure."
                ),
            ),
        ),
    ),
    CapabilityDescriptor(
        name="api-configuration",
        status="ok",
        summary="Takes the API options of ExifTool, but no Perl code.",
        surfaces=(
            CapabilitySurfaceDescriptor(
                name="reviewed-read-api-option-allow-list",
                status="ok",
                summary="Takes the options of -api that ExifTool has.",
            ),
            CapabilitySurfaceDescriptor(
                name="config-file-deferred",
                status="not_yet_implemented",
                summary="-config FILE ends with an error: such files are Perl programs.",
            ),
            CapabilitySurfaceDescriptor(
                name="perl-plugin-loading-blocked",
                status="not_yet_implemented",
                summary="-use loads no other Perl modules.",
            ),
        ),
    ),
    CapabilityDescriptor(
        name="geolocation",
        status="ok",
        summary=(
            "Finds the city near a position or with a name, and lists the cities of "
            "ExifTool's database."
        ),
        surfaces=(
            CapabilitySurfaceDescriptor(
                name="public-listgeo-runtime",
                status="ok",
                summary=(
                    "Lists cities with -listgeo, -sort, and the options GeolocFeature, "
                    "GeolocMinPop, GeolocAltNames and GeoDir."
                ),
            ),
            CapabilitySurfaceDescriptor(
                name="geolocation-tags",
                status="ok",
                summary="Adds the Geolocation tags with -api Geolocation, also without a file.",
            ),
        ),
    ),
    CapabilityDescriptor(
        name="write",
        status="ok",
        summary=(
            "Writes, copies and deletes metadata in all formats that ExifTool "
            "writes, with its rules."
        ),
    ),
    CapabilityDescriptor(
        name="privacy",
        status="ok",
        summary="Removes what files tell about their owner, and checks the result.",
    ),
)


def query_capabilities(request: CapabilityQueryRequest) -> CapabilityQueryResult:
    tag_lookup_capabilities, capability_diagnostics = _query_tag_lookup_capabilities(request)
    writable_selections, selection_diagnostics = _query_tag_lookup_writable_selections(request)
    summary: TagLookupCapabilitySummary | None = None
    summary_diagnostics: tuple[Diagnostic, ...] = ()
    package_path = request.tag_lookup_package_path
    if package_path is not None and index_problem(package_path) is None:
        summary, summary_diagnostics = tag_lookup_summary(
            package_path,
            request.tag_names,
            request.writable_tag_names,
            tag_lookup_capabilities,
            writable_selections,
        )
    return CapabilityQueryResult(
        request=request,
        status="ok",
        capabilities=_CAPABILITIES,
        diagnostics=(*capability_diagnostics, *selection_diagnostics, *summary_diagnostics),
        tag_lookup_summary=summary,
        tag_lookup_capabilities=tag_lookup_capabilities,
        tag_lookup_writable_selections=writable_selections,
    )


def _query_tag_lookup_capabilities(
    request: CapabilityQueryRequest,
) -> tuple[tuple[TagLookupRuntimeCapability, ...], tuple[Diagnostic, ...]]:
    if not request.tag_names:
        return (), ()
    package_path = request.tag_lookup_package_path
    if package_path is None:
        return (
            (),
            (
                Diagnostic(
                    code="tag_lookup_package_required",
                    message=(
                        "Tag capability detail requires a generated-index package path; "
                        "the default capability report does not load package data."
                    ),
                    details={"tag_names": list(request.tag_names)},
                ),
            ),
        )
    if (problem := index_problem(package_path)) is not None:
        return (
            (),
            (
                Diagnostic(
                    code="tag_lookup_package_missing",
                    message=problem,
                    details={
                        "tag_lookup_package_path": str(package_path),
                        "tag_names": list(request.tag_names),
                    },
                ),
            ),
        )
    service = load_tag_lookup_runtime_service(package_path)
    return service.capabilities_for_tags(request.tag_names), ()


def _query_tag_lookup_writable_selections(
    request: CapabilityQueryRequest,
) -> tuple[tuple[TagLookupSelectionResult, ...], tuple[Diagnostic, ...]]:
    if not request.writable_tag_names:
        return (), ()
    package_path = request.tag_lookup_package_path
    if package_path is None:
        return (
            (),
            (
                Diagnostic(
                    code="tag_lookup_writable_selection_package_required",
                    message=(
                        "Writable tag selection diagnostics require a generated-index "
                        "package path; the default capability report does not load "
                        "package data."
                    ),
                    details={"writable_tag_names": list(request.writable_tag_names)},
                ),
            ),
        )
    if (problem := index_problem(package_path)) is not None:
        return (
            (),
            (
                Diagnostic(
                    code="tag_lookup_writable_selection_package_missing",
                    message=problem,
                    details={
                        "tag_lookup_package_path": str(package_path),
                        "writable_tag_names": list(request.writable_tag_names),
                    },
                ),
            ),
        )
    service = load_tag_lookup_runtime_service(package_path)
    return service.select_writable_tags(request.writable_tag_names), ()
