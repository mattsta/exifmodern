"""Choose the tags to show for a request, put them in order, and change their values."""

from __future__ import annotations

lazy import re
lazy from collections.abc import Callable, Sequence
lazy from dataclasses import replace
lazy from pathlib import Path

lazy from exifmodern.given_path import GivenPath
lazy from exifmodern.json_types import JsonObject
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import readable, words
lazy from exifmodern.public_api.rendering import describe_tag
lazy from exifmodern.public_api.request_rules import (
    escapes_html,
    requested_names,
    selection_of,
    sorts_by_group,
)
lazy from exifmodern.public_api.requests import Diagnostic, MetadataReadRequest, OutputRenderRequest
lazy from exifmodern.public_api.tag_selection import (
    OutputTag,
    group_label,
    in_file_order,
    in_group_order,
    keeps_empty_groups,
    output_tags,
    select_tags,
    uses_hex_ids,
    without_repeated_keys,
)
lazy from exifmodern.read_graph_runtime.models import (
    BinaryTagListValue,
    BinaryTagValue,
    ReadGraph,
    ReadTag,
    StructuredData,
    StructureValue,
    TagValue,
)
lazy from exifmodern.read_graph_runtime.value_text import set_structure_format
lazy from exifmodern.renderer import JsonRecord, RenderIssue, classify_missing_tag
lazy from exifmodern.safe_expression.vm import perl_text
lazy from exifmodern.table_engine.escaping import escape_html, escape_xml
lazy from exifmodern.table_engine.expressions import ExpressionError, compile_expression, evaluate
lazy from exifmodern.table_engine.session import Session


@dataclass(frozen=True, slots=True)
class ShownTags:
    """What a request shows of one file."""

    # every tag, as text output prints them
    lines: list[OutputTag]
    # one tag for each key, as JSON output has them
    record: JsonRecord
    # requested tags that the file does not have
    missing: tuple[RenderIssue, ...]
    # the lines and those that --b hides, whose groups are still named in XML
    found: tuple[OutputTag, ...] = ()


def shown_tags(graph: ReadGraph, request: MetadataReadRequest) -> ShownTags:
    render = request.render
    visible = [
        tag
        for tag in graph.tags
        if not _is_hidden_parameter(tag)
        and (not request.geolocation_only or tag.name.startswith("Geolocation"))
    ]
    settings = dict(render.exiftool_options)
    set_structure_format(settings.get("StructFormat", ""))
    uses_hex_ids.set(settings.get("HexTagIDs", "0") != "0")
    keeps_empty_groups.set(render.keeps_empty_groups)
    selection = selection_of(request)
    selected = select_tags(
        visible,
        selection.requests,
        selection.exclusions,
        keeps_duplicates=selection.keeps_duplicates,
        group_options=dict(selection.group_options),
    )
    # XML output always names the groups
    names_groups = render.include_group_names or render.format == "xml"
    families = (render.group_name_families or (1,)) if names_groups else None
    positions = {id(tag): number for number, tag in enumerate(graph.tags)}
    lines: list[OutputTag] = []
    missing: list[RenderIssue] = []
    for item in selected:
        if item.tag is not None:
            lines.extend(
                output_tags([item], families, is_numeric=render.numeric_output, positions=positions)
            )
            continue
        issue = classify_missing_tag(graph, item.request.removeprefix("-").removesuffix("#"))
        missing.append(issue)
        # in a table, the columns are in the order in which tags are asked for
        if render.missing_tag_value is not None or render.format == "csv":
            lines.append(_forced_missing_line(issue, render, families))
    lines = _sorted_lines(lines, render, is_grouped=sorts_by_group(request))
    if render.binary_output and render.format in {"json", "php", "xml"}:
        lines = _lines_without_protected_data(lines, request)
    lines = _lines_with_changed_values(lines, render)
    found = tuple(lines)
    if render.suppress_binary_tags:
        lines = [line for line in lines if not _has_binary_data(line.value)]
    record = record_from_lines(GivenPath(graph.source_file), lines)
    return ShownTags(lines, record, tuple(missing), found)


def _lines_without_protected_data(
    lines: list[OutputTag], request: MetadataReadRequest
) -> list[OutputTag]:
    """Leave out blocks of data that are only printed if they are asked for by name.

    Source: ../exiftool/exiftool, sub GetImageInfo, "avoid extracting Unsafe binary tags".
    """
    render = request.render
    if render.output_file_routing.unsafe_binary_policy == "request_all_allows_unsafe":
        return lines
    names = {name.lower().rstrip("#") for name in requested_names(request.tags)}
    kinds = (BinaryTagValue, BinaryTagListValue, StructureValue, list)
    return [
        line
        for line in lines
        if line.tag is None
        or not line.tag.is_protected
        or line.tag.name.lower() in names
        or not isinstance(line.value, kinds)
    ]


def _sorted_lines(
    lines: list[OutputTag], render: OutputRenderRequest, *, is_grouped: bool
) -> list[OutputTag]:
    """Source: ../exiftool/lib/Image/ExifTool.pm, sub GetTagList."""
    order = render.sort_order
    if render.sort_output:
        shows_names = render.short_output_level > 0 or render.format in {
            "xml",
            "json",
            "php",
            "csv",
        }
        order = "Tag" if shows_names else "Descr"
    elif is_grouped:
        order = "Input"
    if order in {"Tag", "Alpha"}:
        lines = sorted(lines, key=_name_with_copy_number)
    elif order == "Descr":
        lines = sorted(
            lines, key=lambda line: (describe_tag(line, {}, render), _name_with_copy_number(line))
        )
    # the option -sort is for the tags of each group as well
    usual = order if render.sort_output else "File"
    second = dict(render.exiftool_options).get("Sort2") or usual
    if is_grouped or order.startswith("Group"):
        if second == "File":
            lines = in_file_order(lines)
        elif second in {"Tag", "Alpha"}:
            lines = sorted(lines, key=_name_with_copy_number)
        elif second == "Descr":
            lines = sorted(lines, key=lambda line: describe_tag(line, {}, render))
    if is_grouped:
        # the groups stay in the order in which they begin in the file
        return in_group_order(lines, first=in_file_order(lines))
    if (match := re.match(r"Group([\d:]*)", order)) is not None:
        families = tuple(int(number) for number in (match[1] or "0").split(":"))
        return in_group_order(
            lines,
            first=in_file_order(lines),
            name=lambda line: "" if line.tag is None else group_label(line.tag, families),
        )
    return in_file_order(lines) if order == "File" else lines


def _name_with_copy_number(line: OutputTag) -> str:
    number = 0 if line.tag is None else line.tag.provenance.duplicate_instance_ordinal
    return f"{line.name} ({number})" if number else line.name


# tags that a file does not have come after all that it has
_LAST_POSITION = 1 << 60


def _forced_missing_line(
    issue: RenderIssue, render: OutputRenderRequest, families: tuple[int, ...] | None
) -> OutputTag:
    """Return a line for a tag that the file does not have. Source: sub GetGroup."""
    group = None if families is None else "Main" if 3 in families else ""
    if group == "" and render.format in {"json", "php", "xml", "csv"} and 4 not in (families or ()):
        group = "Unknown"
    return OutputTag(
        group, issue.requested_tag.name, render.missing_tag_value, None, position=_LAST_POSITION
    )


def _with_each_text(value: TagValue, change: Callable[[str], str]) -> TagValue:
    if isinstance(value, StructureValue):
        content = _structure_with_each_text(value.content, change)
        return StructureValue(content) if isinstance(content, (dict, list)) else None
    if isinstance(value, str):
        return change(value)
    if isinstance(value, list):
        return [change(item) if isinstance(item, str) else item for item in value]
    return value


def _structure_with_each_text(
    value: StructuredData, change: Callable[[str], str]
) -> StructuredData:
    if isinstance(value, dict):
        return {name: _structure_with_each_text(item, change) for name, item in value.items()}
    if isinstance(value, list):
        return [_structure_with_each_text(item, change) for item in value]
    return change(value) if isinstance(value, str) else value


def _item_of(value: TagValue, index: int) -> TagValue | None:
    """Return one item of a list, and any other value as it is."""
    if isinstance(value, StructureValue) and isinstance(value.content, list):
        try:
            item = value.content[index]
        except IndexError:
            return None
        return StructureValue(item) if isinstance(item, (dict, list)) else item
    if isinstance(value, BinaryTagListValue):
        return _list_item_value(value.items, index)
    return _list_item_value(value, index) if isinstance(value, list) else value


def _lines_with_changed_values(
    lines: list[OutputTag], render: OutputRenderRequest
) -> list[OutputTag]:
    """Apply the options that take one item of a list, escape values, or filter them."""
    # ExifTool ignores -ex for JSON and PHP
    uses_html = escapes_html(render)
    formats = {"xml"} if uses_html else {"xml", "json", "php"}
    if (uses_html or render.escape == "XML") and render.format not in formats:
        escape = escape_html if uses_html else escape_xml
        lines = [replace(line, value=_with_each_text(line.value, escape)) for line in lines]
    if render.list_item_index is not None:
        items = [
            replace(line, value=_item_of(line.value, render.list_item_index)) for line in lines
        ]
        # -f shows what a list does not have, too
        missing = None if render.binary_output else render.missing_tag_value
        lines = [
            replace(line, value=missing, is_forced=True) if line.value is None else line
            for line in items
            if line.value is not None or missing is not None
        ]
    if render.output_filter is not None and not render.numeric_output:
        change = output_filter(render.output_filter)
        if change is not None:
            lines = [
                line if line.is_unconverted else replace(line, value=_with_each(line.value, change))
                for line in lines
            ]
    return lines


def record_from_lines(path: Path, lines: list[OutputTag]) -> JsonRecord:
    record: JsonRecord = {"SourceFile": path.as_posix()}
    shown = [line for line in lines if line.tag is not None or line.value is not None]
    record.update({line.key: line.value for line in without_repeated_keys(shown)})
    return record


def lines_allowed_as_binary(
    lines: list[OutputTag],
    request: MetadataReadRequest,
    path: Path,
) -> tuple[list[OutputTag], tuple[Diagnostic, ...]]:
    if request.render.output_file_routing.unsafe_binary_policy == "request_all_allows_unsafe":
        return lines, ()

    kept: list[OutputTag] = []
    diagnostics: list[Diagnostic] = []
    for line in lines:
        is_binary = isinstance(line.value, BinaryTagValue | BinaryTagListValue)
        reason = _reason_to_block(line.tag, request) if is_binary else None
        if reason is None:
            kept.append(line)
        else:
            diagnostics.append(_blocked_diagnostic(path, line.key, line.tag, reason=reason))
    return kept, tuple(diagnostics)


def _reason_to_block(
    tag: ReadTag | None,
    request: MetadataReadRequest,
) -> str | None:
    if request.render.output_file_routing.unsafe_binary_policy == "suppress_binary_tags":
        return "binary_output_suppressed"
    return None


def _blocked_diagnostic(
    path: Path,
    label: str,
    tag: ReadTag | None,
    *,
    reason: str,
) -> Diagnostic:
    details: JsonObject = {
        "path": path.as_posix(),
        "label": label,
        "reason": reason,
        "unsafe_binary_policy": "explicit_tags_only",
    }
    if tag is not None:
        details["tag_name"] = tag.name
        details["group_name"] = tag.provenance.group
        details["table_name"] = tag.provenance.table_name
    return Diagnostic(
        code="unsafe_binary_output_blocked",
        message=(
            f"{path}: blocked binary output for {label} because the public binary "
            f"policy classified it as {reason}."
        ),
        details=details,
    )


def _is_hidden_parameter(tag: ReadTag) -> bool:
    """Whether a user parameter is just for conditions and formats: its name has no "#"."""
    return tag.provenance.group == "UserParam" and not (tag.provenance.tag_id or "").endswith("#")


def output_filter(expression: str) -> Callable[[str | float], str] | None:
    """Return the function that ``-api Filter`` makes of an expression that changes ``$_``.

    A value is only replaced if ``$_`` still has one after it, even if the expression ends early.
    Source: ExifTool.pm, sub Filter.
    """
    # the line feed ends a comment
    source = f"$_ = $val; eval {{ {words(expression)}\n}}; $_"
    if not expression.strip() or isinstance(compile_expression(source), str):
        return None
    session = Session(file_type="", tiff_type="")

    def change(value: str | float) -> str:
        # Perl works on the bytes of the text
        given = words(value) if isinstance(value, str) else value
        try:
            result = evaluate(session, source, {"$val": given})
        except ExpressionError:
            result = None
        return readable(perl_text(given if result is None else result))

    return change


def _with_each(value: TagValue, change: Callable[[str | float], str]) -> TagValue:
    if isinstance(value, str | bool | int | float):
        return change(value)
    if isinstance(value, BinaryTagValue):
        return _changed_data(value, change)
    if isinstance(value, BinaryTagListValue):
        parts = (item if isinstance(item, BinaryTagValue) else change(item) for item in value.items)
        return BinaryTagListValue(
            tuple(
                _changed_data(part, change) if isinstance(part, BinaryTagValue) else part
                for part in parts
            )
        )
    if isinstance(value, StructureValue):
        content = _with_each_field(value.content, change)
        return StructureValue(content) if isinstance(content, (dict, list)) else None
    if isinstance(value, list):
        items: list[str | int | float | bool | None] = [
            None if item is None else change(item) for item in value
        ]
        return items
    return value


def _with_each_field(value: StructuredData, change: Callable[[str | float], str]) -> StructuredData:
    if isinstance(value, dict):
        return {name: _with_each_field(item, change) for name, item in value.items()}
    if isinstance(value, list):
        return [_with_each_field(item, change) for item in value]
    if isinstance(value, BinaryTagValue):
        return _changed_data(value, change)
    return None if value is None else change(value)


def _changed_data(value: BinaryTagValue, change: Callable[[str | float], str]) -> BinaryTagValue:
    """Filter binary data like text. For data that nobody asked for, that is what ExifTool says."""
    data = value.data
    if value.reported_size is not None:
        data = f"Binary data {value.reported_size} bytes".encode()
    return BinaryTagValue(
        change(data.decode("utf-8", "surrogateescape")).encode("utf-8", "surrogateescape")
    )


def _has_binary_data(value: TagValue) -> bool:
    if isinstance(value, (BinaryTagValue, BinaryTagListValue)):
        return True
    if isinstance(value, list):
        return any(_has_binary_data(item) for item in value)
    return False


def _list_item_value(values: Sequence[TagValue], index: int) -> TagValue | None:
    try:
        return values[index]
    except IndexError:
        return None
