"""Find tags by name in ExifTool's TagLookup, and which of them can be written."""

from __future__ import annotations

lazy from pathlib import Path

lazy from exifmodern.json_types import JsonObject, load_json_object
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.public_api.requests import Diagnostic, PublicOperationStatus
lazy from exifmodern.services.tag_lookup_runtime import (
    TagLookupRuntimeCapability,
    TagLookupRuntimeRequest,
    TagLookupRuntimeResult,
    TagLookupSelectionResult,
    load_tag_lookup_runtime_service,
    tag_lookup_capability_from_result,
)


@dataclass(frozen=True)
class TagLookupCapabilitySummary:
    package_path: Path
    package_loaded: bool
    table_count: int
    lookup_tag_count: int
    tag_exists_count: int
    composite_module_count: int
    queried_tag_count: int
    wildcard_query_count: int
    resolved_tag_count: int
    exists_only_tag_count: int
    missing_tag_count: int
    writable_candidate_count: int
    writable_selection_count: int
    writable_resolved_count: int
    writable_ambiguous_count: int
    writable_blocked_count: int
    writable_not_found_count: int
    evidence_ids: tuple[str, ...]


@dataclass(frozen=True)
class PublicTagLookupRequest:
    package_path: Path
    tag_names: tuple[str, ...] = ()
    writable_tag_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class PublicTagLookupResult:
    request: PublicTagLookupRequest
    status: PublicOperationStatus
    diagnostics: tuple[Diagnostic, ...] = ()
    tag_results: tuple[TagLookupRuntimeResult, ...] = ()
    writable_selections: tuple[TagLookupSelectionResult, ...] = ()
    summary: TagLookupCapabilitySummary | None = None


def index_problem(package_path: Path) -> str | None:
    """Return why a path cannot be used as an index of tags, or ``None`` if it can."""
    if not package_path.exists():
        return f"Generated-index package does not exist: {package_path}"
    try:
        load_json_object(package_path)
    except OSError, ValueError:
        return f"This is no generated-index package, such as manifest.json: {package_path}"
    return None


def query_tag_lookup(request: PublicTagLookupRequest) -> PublicTagLookupResult:
    if (problem := index_problem(request.package_path)) is not None:
        return PublicTagLookupResult(
            request=request,
            status="unsupported",
            diagnostics=(
                Diagnostic(
                    code="tag_lookup_package_missing",
                    message=problem,
                    details={
                        "tag_lookup_package_path": str(request.package_path),
                        "tag_names": list(request.tag_names),
                        "writable_tag_names": list(request.writable_tag_names),
                        "evidence_ids": list(_tag_lookup_capability_evidence_ids()),
                    },
                ),
            ),
        )

    service = load_tag_lookup_runtime_service(request.package_path)
    tag_results = tuple(
        service.resolve(TagLookupRuntimeRequest(tag_name)) for tag_name in request.tag_names
    )
    writable_selections = service.select_writable_tags(request.writable_tag_names)
    capabilities = tuple(tag_lookup_capability_from_result(result) for result in tag_results)
    summary, diagnostics = tag_lookup_summary(
        request.package_path,
        request.tag_names,
        request.writable_tag_names,
        capabilities,
        writable_selections,
    )
    return PublicTagLookupResult(
        request=request,
        status="unsupported" if diagnostics else "ok",
        diagnostics=diagnostics,
        tag_results=tag_results,
        writable_selections=writable_selections,
        summary=summary,
    )


def tag_lookup_summary(
    package_path: Path,
    tag_names: tuple[str, ...],
    writable_tag_names: tuple[str, ...],
    capabilities: tuple[TagLookupRuntimeCapability, ...],
    writable_selections: tuple[TagLookupSelectionResult, ...],
) -> tuple[TagLookupCapabilitySummary | None, tuple[Diagnostic, ...]]:
    service = load_tag_lookup_runtime_service(package_path)
    repository = service.repository
    if not repository.has_data:
        return (
            TagLookupCapabilitySummary(
                package_path=package_path,
                package_loaded=False,
                table_count=0,
                lookup_tag_count=0,
                tag_exists_count=0,
                composite_module_count=0,
                queried_tag_count=len(tag_names),
                wildcard_query_count=_tag_lookup_wildcard_query_count(tag_names),
                resolved_tag_count=0,
                exists_only_tag_count=0,
                missing_tag_count=0,
                writable_candidate_count=0,
                writable_selection_count=len(writable_tag_names),
                writable_resolved_count=0,
                writable_ambiguous_count=0,
                writable_blocked_count=0,
                writable_not_found_count=0,
                evidence_ids=_tag_lookup_capability_evidence_ids(),
            ),
            (
                Diagnostic(
                    code="tag_lookup_package_has_no_tag_lookup_index",
                    message=(
                        "Generated-index package loaded, but it does not contain a "
                        "tag_lookup index."
                    ),
                    details={"tag_lookup_package_path": str(package_path)},
                ),
            ),
        )
    return (
        TagLookupCapabilitySummary(
            package_path=package_path,
            package_loaded=True,
            table_count=len(repository.table_list),
            lookup_tag_count=len(repository.lookup),
            tag_exists_count=len(repository.tag_exists),
            composite_module_count=len(repository.composite_modules),
            queried_tag_count=len(tag_names),
            wildcard_query_count=_tag_lookup_wildcard_query_count(tag_names),
            resolved_tag_count=sum(
                1
                for capability in capabilities
                if capability.status in {"resolved", "wildcard_resolved"}
            ),
            exists_only_tag_count=sum(
                1 for capability in capabilities if capability.status == "exists_only"
            ),
            missing_tag_count=sum(
                1
                for capability in capabilities
                if capability.status in {"not_found", "wildcard_not_found"}
            ),
            writable_candidate_count=sum(capability.candidate_count for capability in capabilities),
            writable_selection_count=len(writable_tag_names),
            writable_resolved_count=sum(
                1 for selection in writable_selections if selection.outcome == "resolved"
            ),
            writable_ambiguous_count=sum(
                1 for selection in writable_selections if selection.outcome == "ambiguous"
            ),
            writable_blocked_count=sum(
                1 for selection in writable_selections if selection.outcome == "blocked"
            ),
            writable_not_found_count=sum(
                1 for selection in writable_selections if selection.outcome == "not_found"
            ),
            evidence_ids=_tag_lookup_capability_evidence_ids(),
        ),
        (),
    )


def _tag_lookup_wildcard_query_count(tag_names: tuple[str, ...]) -> int:
    return sum(1 for tag_name in tag_names if "*" in tag_name or "?" in tag_name)


def _tag_lookup_capability_evidence_ids() -> tuple[str, ...]:
    return ("public.tag-lookup.capability",)


def writable_selection_diagnostics(
    package_path: Path, changes: tuple[tuple[str, str], ...]
) -> tuple[Diagnostic, ...]:
    """Tell which tags the changes concern. Each has an operation and the name of a tag."""
    names = tuple(name for _, name in changes)
    if not names:
        return ()
    details: JsonObject = {"tag_lookup_package_path": str(package_path)}
    if (problem := index_problem(package_path)) is not None:
        return (
            Diagnostic(
                code="tag_lookup_writable_selection_package_missing",
                message=problem,
                details=details | {"writable_tag_names": list(names)},
            ),
        )
    selections = load_tag_lookup_runtime_service(package_path).select_writable_tags(names)
    outcomes = [selection.outcome for selection in selections]
    counts: JsonObject = {
        outcome: outcomes.count(outcome)
        for outcome in ("resolved", "ambiguous", "blocked", "not_found")
    }
    summary = Diagnostic(
        code="tag_lookup_writable_selection_summary",
        message="What TagLookup says of the tags to write. It does not change what is written.",
        details=details | {"selection_count": len(selections), "outcome_counts": counts},
    )
    return (
        summary,
        *(
            Diagnostic(
                code=f"tag_lookup_writable_selection_{selection.outcome}",
                message=f"TagLookup says of {operation} {name}: {selection.outcome}.",
                details={"operation": operation, "tag": name},
            )
            for (operation, name), selection in zip(changes, selections, strict=True)
        ),
    )
