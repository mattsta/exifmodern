"""Tell why a tag that was asked for is not in a file."""

from __future__ import annotations

lazy from typing import Literal

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.read_graph_runtime.models import (
    GroupName,
    ReadGraph,
    TagName,
    TagValue,
)

type JsonRecord = dict[str, TagValue]
type RenderIssueKind = Literal["absent_source_data"]


@dataclass(frozen=True)
class RequestedTag:
    group: GroupName | None
    name: TagName


@dataclass(frozen=True)
class RenderIssue:
    requested_tag: RequestedTag
    kind: RenderIssueKind
    message: str


def classify_missing_tag(graph: ReadGraph, request: str) -> RenderIssue:
    """Return why there is nothing for a request such as ``EXIF:Make``: the group or the tag."""
    group, colon, tag = request.partition(":")
    requested_tag = RequestedTag(group, tag) if colon else RequestedTag(None, request)
    if requested_tag.group is not None and not graph_has_group(graph, requested_tag.group):
        return RenderIssue(
            requested_tag=requested_tag,
            kind="absent_source_data",
            message=f"The file has nothing in the group {requested_tag.group}.",
        )
    return RenderIssue(
        requested_tag=requested_tag,
        kind="absent_source_data",
        message=f"The file has no {format_requested_tag(requested_tag)}.",
    )


def graph_has_group(graph: ReadGraph, group: GroupName) -> bool:
    """Whether a file has a tag in a group. The graph itself may only have those asked for."""
    groups = {
        name
        for tag in graph.tags
        for name in (
            tag.provenance.group,
            tag.provenance.family_0_group,
            tag.provenance.family_1_group,
            tag.provenance.family_2_group,
        )
    }
    if group not in groups and graph.open_session is not None:
        for found in graph.open_session().tags.values():
            groups |= {found.group0, found.group1, found.group2}
    return group in groups


def format_render_issues(issues: list[RenderIssue]) -> str:
    return "; ".join(
        f"{issue.kind}: {format_requested_tag(issue.requested_tag)} ({issue.message})"
        for issue in issues
    )


def format_requested_tag(tag: RequestedTag) -> str:
    if tag.group is None:
        return tag.name
    return f"{tag.group}:{tag.name}"
