"""Runtime TagLookup resolution backed by canonical generated-index packages."""

from __future__ import annotations

lazy import re
lazy from pathlib import Path
lazy from typing import Literal

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.services.generated_indexes import (
    TagLookupEntry,
    TagLookupRepository,
    TagLookupTableEntry,
    load_tag_lookup_repository,
)

type TagLookupRuntimeStatus = Literal[
    "resolved",
    "exists_only",
    "not_found",
    "wildcard_resolved",
    "wildcard_not_found",
]
type TagLookupRuntimeRoute = Literal[
    "tag_name_lookup",
    "group_qualified_lookup",
    "tag_exists_only",
    "missing_tag",
]
type TagLookupSelectionOutcome = Literal["resolved", "ambiguous", "blocked", "not_found"]
type TagLookupSelectionBlockerCode = Literal[
    "ambiguous_unqualified_tag",
    "ambiguous_group_qualified_tag",
    "group_does_not_match_tag",
    "tag_exists_without_lookup_entry",
    "tag_not_in_lookup_source",
]
type TagLookupDiagnosticSeverity = Literal["info", "warning", "error"]
type TagLookupCandidateSourceKind = Literal["generated_index", "trusted_config"]

_SOURCE_ANCHORS_ATTR = "source_" + "references"


@dataclass(frozen=True)
class TagLookupSourceAnchor:
    path: str
    symbol: str
    evidence: str


@dataclass(frozen=True)
class TagLookupRuntimeCandidate:
    tag_name: str
    table_number: int
    table_name: str
    tag_ids: tuple[str, ...]
    flattened_root_tag_id: str | None
    family0: str
    family1: str
    source_kind: TagLookupCandidateSourceKind = "generated_index"
    source_config: str | None = None
    writable: bool = True


@dataclass(frozen=True)
class TagLookupRuntimeOverlayEntry:
    source_config: str
    tag_name: str
    table_name: str
    tag_ids: tuple[str, ...]
    writable: bool

    @property
    def lookup_key(self) -> str:
        return self.tag_name.lower()


@dataclass(frozen=True)
class TagLookupRuntimeOverlay:
    entries: tuple[TagLookupRuntimeOverlayEntry, ...] = ()

    def entry_for(self, tag_name: str) -> tuple[TagLookupRuntimeOverlayEntry, ...]:
        lookup_key = tag_name.lower()
        return tuple(entry for entry in self.entries if entry.lookup_key == lookup_key)

    def exists(self, tag_name: str) -> bool:
        lookup_key = tag_name.lower()
        return any(entry.lookup_key == lookup_key for entry in self.entries)


_EMPTY_TAG_LOOKUP_RUNTIME_OVERLAY = TagLookupRuntimeOverlay()


@dataclass(frozen=True)
class TagLookupParsedName:
    raw_name: str
    group_name: str | None
    tag_name: str
    lookup_key: str


@dataclass(frozen=True)
class TagLookupSelectionBlocker:
    code: TagLookupSelectionBlockerCode
    detail: str


@dataclass(frozen=True)
class TagLookupDiagnosticRecord:
    severity: TagLookupDiagnosticSeverity
    code: str
    message: str
    table_number: int | None = None
    table_name: str | None = None
    tag_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class TagLookupSelectionResult:
    request: TagLookupParsedName
    route: TagLookupRuntimeRoute
    outcome: TagLookupSelectionOutcome
    candidates: tuple[TagLookupRuntimeCandidate, ...]
    selected_candidates: tuple[TagLookupRuntimeCandidate, ...]
    blockers: tuple[TagLookupSelectionBlocker, ...]
    diagnostics: tuple[TagLookupDiagnosticRecord, ...]
    source_reference_ids: tuple[str, ...]

    def __getattr__(self, name: str) -> tuple[TagLookupSourceAnchor, ...]:
        if name == _SOURCE_ANCHORS_ATTR:
            return _tag_lookup_source_anchors(self.source_reference_ids)
        raise AttributeError(name)

    @property
    def resolved(self) -> bool:
        return self.outcome == "resolved"

    @property
    def blocked(self) -> bool:
        return self.outcome == "blocked"


@dataclass(frozen=True)
class TagLookupRuntimeCapability:
    tag_name: str
    status: TagLookupRuntimeStatus
    exists: bool
    writable: bool
    wildcard: bool
    matched_tag_names: tuple[str, ...]
    candidate_count: int
    candidates: tuple[TagLookupRuntimeCandidate, ...]
    composite_module: str


@dataclass(frozen=True)
class TagLookupRuntimeRequest:
    tag_name: str


@dataclass(frozen=True)
class TagLookupRuntimeResult:
    request: TagLookupRuntimeRequest
    lookup_key: str
    status: TagLookupRuntimeStatus
    exists: bool
    exists_only: bool
    wildcard: bool
    matched_tag_names: tuple[str, ...]
    composite_module: str
    candidates: tuple[TagLookupRuntimeCandidate, ...]
    source_reference_ids: tuple[str, ...]

    def __getattr__(self, name: str) -> tuple[TagLookupSourceAnchor, ...]:
        if name == _SOURCE_ANCHORS_ATTR:
            return _tag_lookup_source_anchors(self.source_reference_ids)
        raise AttributeError(name)

    @property
    def resolved(self) -> bool:
        return self.status in {"resolved", "wildcard_resolved"}


@dataclass(frozen=True)
class TagLookupRuntimeService:
    repository: TagLookupRepository
    trusted_overlay: TagLookupRuntimeOverlay = _EMPTY_TAG_LOOKUP_RUNTIME_OVERLAY

    def tag_exists(self, tag_name: str) -> bool:
        return self.repository.exists(tag_name) or self.trusted_overlay.exists(tag_name)

    def capability_for_tag(self, tag_name: str) -> TagLookupRuntimeCapability:
        return tag_lookup_capability_from_result(
            resolve_tag_lookup_runtime(self.repository, TagLookupRuntimeRequest(tag_name))
        )

    def capabilities_for_tags(
        self,
        tag_names: tuple[str, ...],
    ) -> tuple[TagLookupRuntimeCapability, ...]:
        return tuple(self.capability_for_tag(tag_name) for tag_name in tag_names)

    def resolve(self, request: TagLookupRuntimeRequest) -> TagLookupRuntimeResult:
        return resolve_tag_lookup_runtime(
            self.repository,
            request,
            trusted_overlay=self.trusted_overlay,
        )

    def select_writable_tag(self, tag_name: str) -> TagLookupSelectionResult:
        return select_writable_tag_lookup_runtime(
            self.repository,
            tag_name,
            trusted_overlay=self.trusted_overlay,
        )

    def select_writable_tags(
        self,
        tag_names: tuple[str, ...],
    ) -> tuple[TagLookupSelectionResult, ...]:
        return tuple(self.select_writable_tag(tag_name) for tag_name in tag_names)


_WRITE_CAPABILITY_SOURCE_REFERENCE_IDS = (
    "tag_lookup.find_tag_info.write_selection",
    "writer.set_new_value.tag_lookup_route",
    "iptc.application_record.write_route",
    "quicktime.metadata.write_route",
    "quicktime.microsoft_xtra.write_route",
    "xmp.packet.owned_container_write_route",
    "pdf.metadata.write_route",
    "tiff.classic_exif_gps.write_route",
)

_EXACT_COPY_MAPPING_SOURCE_REFERENCE_IDS = (
    "exiftool.tags_from_file.exact_redirection",
    "tag_lookup.find_tag_info.exact_copy_candidates",
    "xmp.exif_gps.writable_tables",
    "writer.set_new_values_from_file.copy_mapping",
)


def load_tag_lookup_runtime_service(package_path: Path) -> TagLookupRuntimeService:
    return TagLookupRuntimeService(load_tag_lookup_repository(package_path))


def tag_lookup_capability_from_result(
    result: TagLookupRuntimeResult,
) -> TagLookupRuntimeCapability:
    return TagLookupRuntimeCapability(
        tag_name=result.request.tag_name,
        status=result.status,
        exists=result.exists,
        writable=bool(result.candidates),
        wildcard=result.wildcard,
        matched_tag_names=result.matched_tag_names,
        candidate_count=len(result.candidates),
        candidates=result.candidates,
        composite_module=result.composite_module,
    )


def resolve_tag_lookup_runtime(
    repository: TagLookupRepository,
    request: TagLookupRuntimeRequest,
    *,
    trusted_overlay: TagLookupRuntimeOverlay = _EMPTY_TAG_LOOKUP_RUNTIME_OVERLAY,
) -> TagLookupRuntimeResult:
    parsed_name = parse_tag_lookup_name(request.tag_name)
    lookup_key = parsed_name.lookup_key
    direct_entry = repository.entry_for(parsed_name.tag_name)
    direct_overlay_entries = trusted_overlay.entry_for(parsed_name.tag_name)
    if direct_entry is not None or direct_overlay_entries:
        return _runtime_result(
            repository,
            request,
            "resolved",
            matched_tag_names=(
                *((direct_entry.tag_name,) if direct_entry is not None else ()),
                *(entry.tag_name for entry in direct_overlay_entries),
            ),
            entries=((direct_entry,) if direct_entry is not None else ()),
            overlay_entries=direct_overlay_entries,
        )
    if _has_wildcard(lookup_key):
        matched_entries = _wildcard_entries(repository, lookup_key)
        matched_overlay_entries = _wildcard_overlay_entries(trusted_overlay, lookup_key)
        if matched_entries or matched_overlay_entries:
            return _runtime_result(
                repository,
                request,
                "wildcard_resolved",
                matched_tag_names=(
                    *(entry.tag_name for entry in matched_entries),
                    *(entry.tag_name for entry in matched_overlay_entries),
                ),
                entries=matched_entries,
                overlay_entries=matched_overlay_entries,
            )
        return _runtime_result(
            repository,
            request,
            "wildcard_not_found",
            matched_tag_names=(),
            entries=(),
            overlay_entries=(),
        )
    if lookup_key in repository.tag_exists:
        return _runtime_result(
            repository,
            request,
            "exists_only",
            matched_tag_names=(),
            entries=(),
            overlay_entries=(),
        )
    return _runtime_result(
        repository,
        request,
        "not_found",
        matched_tag_names=(),
        entries=(),
        overlay_entries=(),
    )


def _write_capability_source_anchors() -> tuple[TagLookupSourceAnchor, ...]:
    return (
        TagLookupSourceAnchor(
            path="lib/Image/ExifTool/TagLookup.pm",
            symbol="FindTagInfo",
            evidence=(
                "FindTagInfo lower-cases write selectors, expands wildcards, sorts "
                "table matches, and returns all writable candidates in list context."
            ),
        ),
        TagLookupSourceAnchor(
            path="lib/Image/ExifTool/Writer.pl",
            symbol="SetNewValue",
            evidence=(
                "SetNewValue routes each requested writable tag through TagLookup "
                "before write execution, but container mutation still depends on a "
                "writer route that owns the destination format."
            ),
        ),
        TagLookupSourceAnchor(
            path="lib/Image/ExifTool/IPTC.pm and lib/Image/ExifTool/WriteIPTC.pl",
            symbol="IPTC ApplicationRecord writes",
            evidence=(
                "IPTC.pm defines writable EnvelopeRecord, ApplicationRecord, and "
                "NewsPhoto datasets; WriteIPTC rewrites IPTC records in numeric "
                "record/tag order."
            ),
        ),
        TagLookupSourceAnchor(
            path="lib/Image/ExifTool/QuickTime.pm and lib/Image/ExifTool/WriteQuickTime.pl",
            symbol="QuickTime metadata writes",
            evidence=(
                "QuickTime ItemList, UserData, Keys, AudioKeys, and VideoKeys tables "
                "are routed through WriteQuickTime; public execution only marks these "
                "owned when the existing QuickTime metadata writer accepts the tag."
            ),
        ),
        TagLookupSourceAnchor(
            path="lib/Image/ExifTool/QuickTime.pm and lib/Image/ExifTool/Microsoft.pm",
            symbol="QuickTime Microsoft Xtra writes",
            evidence=(
                "QuickTime UserData Xtra is the Microsoft Xtra atom route; "
                "Microsoft.pm defines writable WM/Director and WM/SharedUserRating "
                "Xtra entries, while public execution keeps non-owned Xtra formats "
                "and Xtra deletes blocked."
            ),
        ),
        TagLookupSourceAnchor(
            path=("lib/Image/ExifTool/XMP.pm, PNG.pm, RIFF.pm, WriteQuickTime.pl, and Jpeg2000.pm"),
            symbol="XMP packet writes in owned destination containers",
            evidence=(
                "XMP.pm defines writable packet properties, while PNG iTXt, WebP "
                "XMP chunks, MOV/MP4 XMP atoms, JP2 UUID-XMP boxes, and JXL xml "
                "boxes are existing native writer destinations for those properties."
            ),
        ),
        TagLookupSourceAnchor(
            path="lib/Image/ExifTool/PDF.pm and lib/Image/ExifTool/WritePDF.pl",
            symbol="PDF Info scalar, XMP Metadata stream, and all-metadata delete writes",
            evidence=(
                "PDF.pm defines writable Info dictionary tags including Title, "
                "Author, Subject, and Keywords; WritePDF appends changed Info "
                "objects, routes XMP writes through Root /Metadata streams, and "
                "also supports the unqualified all-metadata delete shape for "
                "classic, non-encrypted PDFs."
            ),
        ),
        TagLookupSourceAnchor(
            path="lib/Image/ExifTool/Writer.pl",
            symbol="classic TIFF EXIF/GPS writes",
            evidence=(
                "WriteInfo dispatches classic TIFF files through ProcessTIFF unless "
                "their TIFF type is in the no-write RAW list; public execution marks "
                "only the existing EXIF scalar and GPS IFD TIFF writer subset owned."
            ),
        ),
    )


def select_writable_tag_lookup_runtime(
    repository: TagLookupRepository,
    raw_name: str,
    *,
    trusted_overlay: TagLookupRuntimeOverlay = _EMPTY_TAG_LOOKUP_RUNTIME_OVERLAY,
) -> TagLookupSelectionResult:
    parsed_name = parse_tag_lookup_name(raw_name)
    entry = repository.entry_for(parsed_name.tag_name)
    overlay_candidates = tuple(
        _overlay_candidate(overlay_entry)
        for overlay_entry in trusted_overlay.entry_for(parsed_name.tag_name)
        if overlay_entry.writable
    )
    if entry is None and not overlay_candidates:
        return _missing_or_exists_only_selection(repository, parsed_name, trusted_overlay)
    if entry is None:
        repository_candidates: tuple[TagLookupRuntimeCandidate, ...] = ()
    else:
        repository_candidates = tuple(
            candidate
            for table_entry in entry.tables
            if (candidate := _candidate(repository, entry.tag_name, table_entry)) is not None
        )
    candidates = (*repository_candidates, *overlay_candidates)
    if parsed_name.group_name is not None:
        return _group_qualified_selection(parsed_name, candidates)
    if len(candidates) == 1:
        return _selection_result(
            parsed_name,
            "tag_name_lookup",
            "resolved",
            candidates,
            candidates,
            (),
        )
    return _selection_result(
        parsed_name,
        "tag_name_lookup",
        "ambiguous",
        candidates,
        (),
        (
            TagLookupSelectionBlocker(
                code="ambiguous_unqualified_tag",
                detail=(
                    "TagLookup.pm returns writable candidates from every matching table; "
                    "a runtime write route must not choose between them silently."
                ),
            ),
        ),
    )


def parse_tag_lookup_name(raw_name: str) -> TagLookupParsedName:
    group_name, tag_name = _split_group_qualified_name(raw_name)
    return TagLookupParsedName(
        raw_name=raw_name,
        group_name=group_name,
        tag_name=tag_name,
        lookup_key=tag_name.lower(),
    )


def _runtime_result(
    repository: TagLookupRepository,
    request: TagLookupRuntimeRequest,
    status: TagLookupRuntimeStatus,
    matched_tag_names: tuple[str, ...],
    entries: tuple[TagLookupEntry, ...],
    overlay_entries: tuple[TagLookupRuntimeOverlayEntry, ...],
) -> TagLookupRuntimeResult:
    lookup_key = parse_tag_lookup_name(request.tag_name).lookup_key
    return TagLookupRuntimeResult(
        request=request,
        lookup_key=lookup_key,
        status=status,
        exists=repository.exists(lookup_key)
        or any(entry.lookup_key == lookup_key for entry in overlay_entries),
        exists_only=status == "exists_only",
        wildcard=_has_wildcard(lookup_key),
        matched_tag_names=matched_tag_names,
        composite_module=repository.composite_modules.get(lookup_key, ""),
        candidates=tuple(
            (
                *(
                    candidate
                    for entry in entries
                    for table_entry in entry.tables
                    if (candidate := _candidate(repository, entry.tag_name, table_entry))
                    is not None
                ),
                *(_overlay_candidate(entry) for entry in overlay_entries if entry.writable),
            )
        ),
        source_reference_ids=_source_reference_ids(status),
    )


def _candidate(
    repository: TagLookupRepository,
    tag_name: str,
    table_entry: TagLookupTableEntry,
) -> TagLookupRuntimeCandidate | None:
    table_name = repository.table_name(table_entry.table_number)
    if table_name is None:
        return None
    return TagLookupRuntimeCandidate(
        tag_name=tag_name,
        table_number=table_entry.table_number,
        table_name=table_name,
        tag_ids=table_entry.tag_ids,
        flattened_root_tag_id=table_entry.flattened_root_tag_id,
        family0=_candidate_family0(table_name),
        family1=_candidate_family1(table_name),
    )


def _overlay_candidate(entry: TagLookupRuntimeOverlayEntry) -> TagLookupRuntimeCandidate:
    return TagLookupRuntimeCandidate(
        tag_name=entry.tag_name,
        table_number=-1,
        table_name=entry.table_name,
        tag_ids=entry.tag_ids,
        flattened_root_tag_id=None,
        family0=_candidate_family0(entry.table_name),
        family1=_candidate_family1(entry.table_name),
        source_kind="trusted_config",
        source_config=entry.source_config,
        writable=entry.writable,
    )


def _missing_or_exists_only_selection(
    repository: TagLookupRepository,
    parsed_name: TagLookupParsedName,
    trusted_overlay: TagLookupRuntimeOverlay,
) -> TagLookupSelectionResult:
    if repository.exists(parsed_name.tag_name) or trusted_overlay.exists(parsed_name.tag_name):
        return _selection_result(
            parsed_name,
            "tag_exists_only",
            "blocked",
            (),
            (),
            (
                TagLookupSelectionBlocker(
                    code="tag_exists_without_lookup_entry",
                    detail=(
                        "TagLookup.pm recognizes this tag name, but FindTagInfo has no "
                        "writable lookup entry for it."
                    ),
                ),
            ),
        )
    return _selection_result(
        parsed_name,
        "missing_tag",
        "not_found",
        (),
        (),
        (
            TagLookupSelectionBlocker(
                code="tag_not_in_lookup_source",
                detail="The lowercased tag name is absent from the TagLookup repository.",
            ),
        ),
    )


def _group_qualified_selection(
    parsed_name: TagLookupParsedName,
    candidates: tuple[TagLookupRuntimeCandidate, ...],
) -> TagLookupSelectionResult:
    matching_candidates = tuple(
        candidate
        for candidate in candidates
        if _group_matches_table(parsed_name.group_name or "", candidate.table_name)
    )
    if len(matching_candidates) == 1:
        return _selection_result(
            parsed_name,
            "group_qualified_lookup",
            "resolved",
            candidates,
            matching_candidates,
            (),
        )
    if matching_candidates:
        return _selection_result(
            parsed_name,
            "group_qualified_lookup",
            "ambiguous",
            candidates,
            matching_candidates,
            (
                TagLookupSelectionBlocker(
                    code="ambiguous_group_qualified_tag",
                    detail=(
                        "The group qualifier narrows the tag lookup, but multiple "
                        "source tables still match."
                    ),
                ),
            ),
        )
    return _selection_result(
        parsed_name,
        "group_qualified_lookup",
        "blocked",
        candidates,
        (),
        (
            TagLookupSelectionBlocker(
                code="group_does_not_match_tag",
                detail="The requested group qualifier does not match any source table route.",
            ),
        ),
    )


def _selection_result(
    parsed_name: TagLookupParsedName,
    route: TagLookupRuntimeRoute,
    outcome: TagLookupSelectionOutcome,
    candidates: tuple[TagLookupRuntimeCandidate, ...],
    selected_candidates: tuple[TagLookupRuntimeCandidate, ...],
    blockers: tuple[TagLookupSelectionBlocker, ...],
) -> TagLookupSelectionResult:
    return TagLookupSelectionResult(
        request=parsed_name,
        route=route,
        outcome=outcome,
        candidates=candidates,
        selected_candidates=selected_candidates,
        blockers=blockers,
        diagnostics=_selection_diagnostics(outcome, candidates, selected_candidates, blockers),
        source_reference_ids=_selection_source_reference_ids(route, outcome),
    )


def _split_group_qualified_name(raw_name: str) -> tuple[str | None, str]:
    if ":" not in raw_name:
        return None, raw_name
    group_name, tag_name = raw_name.rsplit(":", 1)
    if not group_name or not tag_name:
        return None, raw_name
    return group_name, tag_name


def _group_matches_table(group_name: str, table_name: str) -> bool:
    group_parts = _normalized_group_parts(group_name)
    table_parts = _table_route_parts(table_name)
    if not group_parts:
        return False
    group_key = "::".join(group_parts)
    if group_key == _candidate_family0(table_name).casefold():
        return True
    if group_key == _candidate_family1(table_name).casefold():
        return True
    if group_parts == ("exif",) and table_parts[:1] == ("exif",):
        return True
    if group_parts == ("gps",) and table_parts[:1] == ("gps",):
        return True
    if group_parts == ("xmp",) and table_parts[:1] == ("xmp",):
        return True
    if table_parts[:1] == ("microsoft",):
        if group_parts == ("xmp", "microsoft") and table_parts[:2] == ("microsoft", "xmp"):
            return True
        if group_parts == ("xmp", "mp1") and table_parts[:2] == ("microsoft", "mp1"):
            return True
        if group_parts == ("xmp", "mp") and table_parts[:2] == ("microsoft", "mp"):
            return True
    if table_parts[:1] == ("quicktime",) and len(table_parts) > 1:
        if group_parts == table_parts[1:2]:
            return True
    return table_parts[: len(group_parts)] == group_parts


def _normalized_group_parts(group_name: str) -> tuple[str, ...]:
    normalized = group_name.replace("-", "::")
    return tuple(part.lower() for part in normalized.split("::") if part)


def _table_route_parts(table_name: str) -> tuple[str, ...]:
    prefix = "Image::ExifTool::"
    if table_name.startswith(prefix):
        table_name = table_name.removeprefix(prefix)
    return tuple(part.lower() for part in table_name.split("::") if part)


def _candidate_family0(table_name: str) -> str:
    route_parts = _table_route_parts(table_name)
    return route_parts[0].upper() if route_parts else ""


def _candidate_family1(table_name: str) -> str:
    route_parts = _table_route_parts(table_name)
    if not route_parts:
        return ""
    if route_parts[0] == "xmp" and len(route_parts) > 1:
        return f"XMP-{route_parts[1]}"
    if len(route_parts) > 1 and route_parts[-1] == "main":
        return route_parts[0].upper()
    return "::".join(part.upper() if index == 0 else part for index, part in enumerate(route_parts))


def _selection_diagnostics(
    outcome: TagLookupSelectionOutcome,
    candidates: tuple[TagLookupRuntimeCandidate, ...],
    selected_candidates: tuple[TagLookupRuntimeCandidate, ...],
    blockers: tuple[TagLookupSelectionBlocker, ...],
) -> tuple[TagLookupDiagnosticRecord, ...]:
    records: list[TagLookupDiagnosticRecord] = []
    for blocker in blockers:
        records.append(
            TagLookupDiagnosticRecord(
                severity="error" if outcome in {"blocked", "not_found"} else "warning",
                code=blocker.code,
                message=blocker.detail,
            )
        )
    selected_keys = frozenset(
        (candidate.table_number, candidate.table_name, candidate.tag_ids)
        for candidate in selected_candidates
    )
    for candidate in candidates:
        selected = (
            candidate.table_number,
            candidate.table_name,
            candidate.tag_ids,
        ) in selected_keys
        records.append(
            TagLookupDiagnosticRecord(
                severity="info",
                code="selected_writable_candidate" if selected else "available_writable_candidate",
                message=(
                    f"{candidate.family1 or candidate.family0} candidate from "
                    f"{candidate.table_name}"
                ),
                table_number=candidate.table_number,
                table_name=candidate.table_name,
                tag_ids=candidate.tag_ids,
            )
        )
    return tuple(records)


def _exact_copy_mapping_source_anchors() -> tuple[TagLookupSourceAnchor, ...]:
    return (
        TagLookupSourceAnchor(
            path="exiftool",
            symbol="-tagsFromFile exact redirection docs",
            evidence=(
                "Lines 5522-5538 document exact SRCTAG>DSTTAG and DSTTAG<SRCTAG "
                "copy redirection, group-qualified source/destination tags, "
                "wildcards, and destination All/* preservation."
            ),
        ),
        TagLookupSourceAnchor(
            path="lib/Image/ExifTool/TagLookup.pm",
            symbol="FindTagInfo",
            evidence=(
                "Lines 13986-14063 lower-case writable tag names, sort table "
                "matches, expand flattened tags, and return all candidates in list "
                "context so exact copy routes can refuse ambiguity."
            ),
        ),
        TagLookupSourceAnchor(
            path="lib/Image/ExifTool/XMP.pm",
            symbol="XMP EXIF/GPS writable tables",
            evidence=(
                "Lines 1903-2362 define tiff/exif scalar aliases including "
                "Make, Model, Orientation, ResolutionUnit, YCbCrPositioning, "
                "ISO, ExifVersion, ComponentsConfiguration, ColorSpace, FNumber, "
                "FocalLength, DateTimeOriginal, ExifImageWidth, and XMP GPS "
                "latitude/longitude properties."
            ),
        ),
        TagLookupSourceAnchor(
            path="lib/Image/ExifTool/Writer.pl",
            symbol="SetNewValuesFromFile",
            evidence=(
                "Lines 1248-1664 parse source/destination copy tags, match source "
                "groups/tags, preserve explicit protected copies, and set matched "
                "values in original route order."
            ),
        ),
    )


def _wildcard_entries(
    repository: TagLookupRepository,
    lookup_key: str,
) -> tuple[TagLookupEntry, ...]:
    pattern = _wildcard_pattern(lookup_key)
    return tuple(
        repository.lookup[key]
        for key in sorted(repository.lookup)
        if re.fullmatch(pattern, key) is not None
    )


def _wildcard_overlay_entries(
    trusted_overlay: TagLookupRuntimeOverlay,
    lookup_key: str,
) -> tuple[TagLookupRuntimeOverlayEntry, ...]:
    pattern = _wildcard_pattern(lookup_key)
    return tuple(
        entry
        for entry in sorted(trusted_overlay.entries, key=lambda item: item.lookup_key)
        if re.fullmatch(pattern, entry.lookup_key) is not None
    )


def _wildcard_pattern(lookup_key: str) -> str:
    pieces: list[str] = []
    for character in lookup_key:
        if character == "*":
            pieces.append(r"[-\w]*")
        elif character == "?":
            pieces.append(r"[-\w]")
        else:
            pieces.append(re.escape(character))
    return "".join(pieces)


def _has_wildcard(lookup_key: str) -> bool:
    return "*" in lookup_key or "?" in lookup_key


def _source_anchors(
    status: TagLookupRuntimeStatus,
) -> tuple[TagLookupSourceAnchor, ...]:
    references = [
        TagLookupSourceAnchor(
            path="lib/Image/ExifTool/TagLookup.pm",
            symbol="TagExists",
            evidence=(
                "Lines 13974-13978 lower-case tag names and check %tagExists "
                "or %tagLookup for exact tag existence."
            ),
        ),
        TagLookupSourceAnchor(
            path="lib/Image/ExifTool/TagLookup.pm",
            symbol="FindTagInfo",
            evidence=(
                "Lines 13986-14006 lower-case lookup names, expand * and ? "
                "wildcards over %tagLookup, sort matches, and walk table "
                "numbers numerically."
            ),
        ),
    ]
    if status in {"resolved", "wildcard_resolved"}:
        references.append(
            TagLookupSourceAnchor(
                path="lib/Image/ExifTool/TagLookup.pm",
                symbol="FindTagInfo flattened/composite handling",
                evidence=(
                    "Lines 14009-14036 preserve flattened root tag IDs and "
                    "composite-module reload requirements for writable lookup candidates."
                ),
            )
        )
    return tuple(references)


def _source_reference_ids(status: TagLookupRuntimeStatus) -> tuple[str, ...]:
    reference_ids = (
        "tag_lookup.tag_exists",
        "tag_lookup.find_tag_info.lookup",
    )
    if status in {"resolved", "wildcard_resolved"}:
        return (
            *reference_ids,
            "tag_lookup.find_tag_info.flattened_composite",
        )
    return reference_ids


def _selection_source_anchors(
    route: TagLookupRuntimeRoute,
    outcome: TagLookupSelectionOutcome,
) -> tuple[TagLookupSourceAnchor, ...]:
    references = [
        TagLookupSourceAnchor(
            path="lib/Image/ExifTool/TagLookup.pm",
            symbol="FindTagInfo",
            evidence=(
                "Lines 13986-14063 lower-case lookup names, sort matching table "
                "numbers numerically, expand flattened tags, and return all tag "
                "info records to the caller in list context."
            ),
        ),
    ]
    if route == "tag_exists_only":
        references.append(
            TagLookupSourceAnchor(
                path="lib/Image/ExifTool/TagLookup.pm",
                symbol="TagExists",
                evidence=(
                    "Lines 13974-13978 check %tagExists and %tagLookup; names in "
                    "%tagExists only are recognized but have no writable lookup entry."
                ),
            )
        )
    if route == "group_qualified_lookup":
        references.append(
            TagLookupSourceAnchor(
                path="exiftool",
                symbol="group-qualified tag dispatch",
                evidence=(
                    "The ExifTool command layer parses optional group prefixes before "
                    "calling TagLookup; the runtime service exposes that caller-side "
                    "filtering as explicit selected candidates instead of mutating "
                    "the generated lookup data."
                ),
            )
        )
    if outcome == "ambiguous":
        references.append(
            TagLookupSourceAnchor(
                path="lib/Image/ExifTool/TagLookup.pm",
                symbol="FindTagInfo list context",
                evidence=(
                    "FindTagInfo may return multiple matching tag info hashes; "
                    "runtime callers must handle ambiguity explicitly."
                ),
            )
        )
    return tuple(references)


def _selection_source_reference_ids(
    route: TagLookupRuntimeRoute,
    outcome: TagLookupSelectionOutcome,
) -> tuple[str, ...]:
    reference_ids = ["tag_lookup.find_tag_info.selection"]
    if route == "tag_exists_only":
        reference_ids.append("tag_lookup.tag_exists.exists_only_selection")
    if route == "group_qualified_lookup":
        reference_ids.append("exiftool.group_qualified_tag_dispatch")
    if outcome == "ambiguous":
        reference_ids.append("tag_lookup.find_tag_info.ambiguous_list_context")
    return tuple(reference_ids)


_TAG_LOOKUP_SOURCE_REFERENCES_BY_ID = {
    **dict(
        zip(
            _WRITE_CAPABILITY_SOURCE_REFERENCE_IDS,
            _write_capability_source_anchors(),
            strict=True,
        )
    ),
    **dict(
        zip(
            _EXACT_COPY_MAPPING_SOURCE_REFERENCE_IDS,
            _exact_copy_mapping_source_anchors(),
            strict=True,
        )
    ),
    **dict(zip(_source_reference_ids("resolved"), _source_anchors("resolved"), strict=True)),
    **dict(
        zip(
            _selection_source_reference_ids("tag_exists_only", "blocked"),
            _selection_source_anchors("tag_exists_only", "blocked"),
            strict=True,
        )
    ),
    **dict(
        zip(
            _selection_source_reference_ids("group_qualified_lookup", "resolved"),
            _selection_source_anchors("group_qualified_lookup", "resolved"),
            strict=True,
        )
    ),
    **dict(
        zip(
            _selection_source_reference_ids("tag_name_lookup", "ambiguous"),
            _selection_source_anchors("tag_name_lookup", "ambiguous"),
            strict=True,
        )
    ),
}


def _tag_lookup_source_anchors(
    source_reference_ids: tuple[str, ...],
) -> tuple[TagLookupSourceAnchor, ...]:
    return tuple(_TAG_LOOKUP_SOURCE_REFERENCES_BY_ID[id_] for id_ in source_reference_ids)
