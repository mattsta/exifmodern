"""Messages about a request and its files, and the status that follows from them."""

from __future__ import annotations

lazy from collections.abc import Sequence
lazy from pathlib import Path

lazy from exifmodern.json_types import JsonArray
lazy from exifmodern.public_api.requests import (
    Diagnostic,
    MetadataReadRecord,
    MetadataReadRequest,
    OutputRenderRequest,
    PublicOperationStatus,
    UnsupportedReason,
)
lazy from exifmodern.public_api.shown_tags import output_filter
lazy from exifmodern.read_graph_runtime.exif_tags import TAG_TABLE_SOURCE
lazy from exifmodern.read_graph_runtime.models import ReadGraph
lazy from exifmodern.renderer import RenderIssue, format_render_issues
lazy from exifmodern.table_engine.tables import has_print_conversion


def diagnostic_for_filter(path: Path, render: OutputRenderRequest) -> Diagnostic | None:
    if render.output_filter is None:
        return None
    if output_filter(render.output_filter) is not None:
        return None
    return Diagnostic(
        code="public_output_filter_not_connected",
        message=(f"{path}: the expression of the option Filter is not supported"),
        details={
            "filter": render.output_filter,
        },
    )


def graph_diagnostics(graph: ReadGraph) -> tuple[str, ...]:
    return tuple(
        diagnostic for diagnostic in graph.diagnostics if not _is_for_information(diagnostic)
    )


def _is_for_information(diagnostic: str) -> bool:
    return diagnostic.startswith(
        (
            "Matroska traversal is bounded to source-defined EBML header",
            "Matroska 0x23a2 binary track payload is source-defined",
            "Element 0x8538067 extends beyond its parent payload.",
            "A writable Matroska metadata transaction requires a Segment element.",
        )
    )


def read_status(
    records: tuple[MetadataReadRecord, ...],
    diagnostics: Sequence[Diagnostic],
    *,
    condition_failed_count: int = 0,
) -> PublicOperationStatus:
    if any(is_blocking(diagnostic) for diagnostic in diagnostics):
        return "unsupported"
    if records:
        return "ok"
    if condition_failed_count:
        return "condition_failed"
    return "unsupported" if diagnostics else "ok"


def is_blocking(diagnostic: Diagnostic) -> bool:
    return diagnostic.code not in {
        "read_graph_diagnostic",
        "requested_tag_not_rendered",
        "files_failed_condition",
        "plot_warning",
        "print_format_tag_not_rendered",
        "structured_xmp_list_item_boundaries_unavailable",
        "unsafe_binary_output_blocked",
    }


def file_messages(graph: ReadGraph, *, with_all: bool) -> tuple[str, ...]:
    """Return the warnings and errors of a file. Source: ../exiftool/exiftool, sub PrintErrors."""
    messages = []
    for name in ("Warning", "Error"):
        found = [tag for tag in graph.tags if tag.name == name]
        shown = [tag for tag in found if not tag.is_duplicate]
        if with_all:
            others = [tag for tag in found if tag.is_duplicate]
            # they are sorted as text: 1, 10, 11, 2
            shown += sorted(others, key=lambda tag: tag.provenance.family_4_instance_group or "")
        messages += [f"{name}: {tag.value}" for tag in shown]
    return tuple(messages)


def missing_tags_diagnostic(path: Path, issues: tuple[RenderIssue, ...]) -> Diagnostic:
    """Tell which requested tags a file does not have. That is no error in ExifTool."""
    requested = [_render_issue_requested_tag(issue) for issue in issues]
    return Diagnostic(
        code="requested_tag_not_rendered",
        message=f"{path}: {format_render_issues(list(issues))}",
        details={"path": path.as_posix(), "requested_tags": [*requested]},
    )


def failed_condition_diagnostic(
    condition_failed_count: int,
    request: MetadataReadRequest,
) -> Diagnostic:
    return Diagnostic(
        code="files_failed_condition",
        message=f"{condition_failed_count:5d} files failed condition",
        details={
            "condition_failed_count": condition_failed_count,
            "conditions": [
                {
                    "raw_option": condition.raw_option,
                    "expression": condition.expression,
                    "pass_number": condition.pass_number,
                }
                for condition in request.conditions
            ],
        },
    )


def _render_issue_requested_tag(issue: RenderIssue) -> str:
    requested_tag = issue.requested_tag
    if requested_tag.group is None:
        return requested_tag.name
    return f"{requested_tag.group}:{requested_tag.name}"


def diagnostics_for_csv(
    records: list[MetadataReadRecord],
    request: MetadataReadRequest,
    diagnostics: list[Diagnostic],
) -> list[Diagnostic]:
    if request.render.format != "csv" or not request.tags:
        return diagnostics
    rendered_headers = {key for record in records for key in record.values}
    filtered: list[Diagnostic] = []
    for diagnostic in diagnostics:
        if not _is_empty_cell(diagnostic, rendered_headers):
            filtered.append(diagnostic)
    return filtered


def _is_empty_cell(
    diagnostic: Diagnostic,
    rendered_headers: set[str],
) -> bool:
    if diagnostic.code != "requested_tag_not_rendered" or diagnostic.details is None:
        return False
    requested_tags = diagnostic.details.get("requested_tags")
    if not isinstance(requested_tags, list):
        return False
    return bool(requested_tags) and all(
        isinstance(tag, str) and tag in rendered_headers for tag in requested_tags
    )


def tags_without_values(graph: ReadGraph) -> list[str]:
    """Return the tags whose reader gives only their text, though ExifTool has a number."""
    return [
        f"{tag.provenance.group}:{tag.name}"
        for tag in graph.tags
        if tag.numeric_value is None
        and tag.provenance.source != TAG_TABLE_SOURCE
        and has_print_conversion(tag.provenance.table_name, tag.name)
    ]


def missing_numbers_diagnostic(tag_names: list[str]) -> Diagnostic:
    names: JsonArray = [*dict.fromkeys(tag_names)]
    return Diagnostic(
        code="numeric_output_not_connected",
        message=f"-n prints converted text for {len(names)} tags: {', '.join(map(str, names))}",
        details={"tags": names},
    )


def operation_deferred(reason: UnsupportedReason, message: str) -> Diagnostic:
    return Diagnostic(code=reason, message=message)
