"""What a request asks for, where several of its settings decide."""

from __future__ import annotations

lazy from collections.abc import Iterable, Iterator
lazy from functools import lru_cache

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.public_api.requests import MetadataReadRequest, OutputRenderRequest
lazy from exifmodern.public_api.tag_selection import parse_request, request_problems
lazy from exifmodern.public_api.tag_texts import PrintFormat, tags_in_text
lazy from exifmodern.read_graph_runtime.wanted_tags import NO_TAGS, WantedTags


def selection_problems(request: MetadataReadRequest) -> Iterator[str]:
    has_exclusions = bool(request.tag_exclusions)
    return request_problems(
        request.tags, considers_duplicates=request.render.allow_duplicate_tags or has_exclusions
    )


def sets_tags(render: OutputRenderRequest) -> bool:
    """Whether a format puts tags into an image."""
    lines = (line for template in render.print_format_templates for line in template.lines)
    return any("SetTags" in line for line in lines)


def print_format_of(render: OutputRenderRequest) -> PrintFormat | None:
    """Return what -p asks for, if it was given."""
    if not render.print_format_templates:
        return None
    result = PrintFormat(is_for_files=render.output_file_routing.per_source_file is not None)
    for template in render.print_format_templates:
        for line in template.lines:
            result.add(line)
    return result


# those that print tags line by line
LINE_FORMATS = frozenset({"text", "tab", "html"})


def has_tags_to_show(request: MetadataReadRequest) -> bool:
    """Whether to print tags. Verbose output has them all, so they must be asked for by name.

    Source: ../exiftool/exiftool, ``$disableOutput``.
    """
    is_selective = bool(request.tags or request.tag_exclusions)
    render = request.render
    is_shown_already = bool(render.verbose_level or render.html_dump_level)
    is_wanted = not is_shown_already or render.keeps_tags_with_verbose
    return is_wanted or is_selective or bool(render.print_format_templates)


def conditions_keep_duplicates(request: MetadataReadRequest) -> bool:
    """With -if, all tags are read to evaluate the condition, and then shown."""
    return (
        bool(request.conditions)
        and not request.tags
        and all(not condition.raw_option[-1:].isdigit() for condition in request.conditions)
    )


def sorts_by_group(request: MetadataReadRequest) -> bool:
    """Source: ../exiftool/exiftool, "sort by groups to look nicer"."""
    render = request.render
    names_groups = render.include_group_names or render.format == "xml"
    has_headings = render.group_headings and render.format not in {"csv", "xml"}
    return names_groups and (not request.tags or has_headings) and render.sorts_by_group


def sort_option(request: MetadataReadRequest) -> str:
    """Return ExifTool's option Sort, which also affects where Geolocation finds a place."""
    if sorts_by_group(request):
        return f"Group{':'.join(map(str, request.render.group_name_families or (1,)))}"
    return "Tag" if request.render.sort_output else request.render.sort_order


def escapes_html(render: OutputRenderRequest) -> bool:
    return render.escape == "HTML" or (render.format == "html" and not render.html_dump_level)


def has_named_values(render: OutputRenderRequest) -> bool:
    # Source: ../exiftool/exiftool lines 1542-1556, 1643-1661 and 5677-5690
    # keep -b inside CSV/HTML/XML/JSON/PHP renderers instead of switching to pure
    # binary stdout.
    return render.format in {"csv", "html", "json", "php", "xml", "plot"}


def requested_names(tags: Iterable[str]) -> Iterator[str]:
    """Return the names of requested tags, and those of their groups with a colon."""
    for tag in tags:
        *groups, name = tag.strip("-").split(":")
        yield name
        yield from (f"{group}:" for group in groups)


def named_tags(request: MetadataReadRequest) -> tuple[str, ...]:
    """Return the names of the tags that a user wants, and of those in conditions and formats."""
    lines = (line for template in request.render.print_format_templates for line in template.lines)
    texts = [*(condition.expression for condition in request.conditions), *lines]
    return (*request.tags, *(name for text in texts for name in tags_in_text(text)))


def missing_value(request: MetadataReadRequest) -> str | None:
    """Return what a tag that is missing is in a condition. Source: sub InsertTagValues."""
    render = request.render
    if render.missing_value_in_expressions is not None:
        return render.missing_value_in_expressions
    return render.missing_tag_value


def keeps_duplicates(render: OutputRenderRequest) -> bool:
    return render.allow_duplicate_tags or render.format in {"json", "php", "xml"}


@dataclass(frozen=True, slots=True)
class Selection:
    """Which tags a request shows. ``select_tags`` takes the parts of this."""

    requests: tuple[str, ...]
    exclusions: tuple[str, ...]
    keeps_duplicates: bool
    # ExifTool's options such as Group1, with the names of groups
    group_options: tuple[tuple[str, str], ...]


def selection_of(request: MetadataReadRequest) -> Selection:
    render = request.render
    settings = dict(render.exiftool_options)
    exclusions = [exclusion.raw for exclusion in request.tag_exclusions]
    exclusions += (settings.get("Exclude") or "").split()
    # templates can use all tags
    has_groups = not render.print_format_templates
    return Selection(
        tuple(request.tags),
        tuple(exclusions),
        keeps_duplicates(render) or conditions_keep_duplicates(request),
        tuple(
            (name, value)
            for name, value in settings.items()
            if name.startswith("Group") and has_groups
        ),
    )


def wanted_tags(request: MetadataReadRequest) -> WantedTags:
    """Return which tags the output of a request needs with their values."""
    render = request.render
    # Templates and conditions convert the tags that they use. The Python API returns all, and
    # verbose output has the warnings of all conversions.
    shows_none = (
        render.prints_bytes
        and not render.verbose_level
        and (bool(render.print_format_templates) or not has_tags_to_show(request))
    )
    if shows_none and not request.tags:
        return NO_TAGS
    return _wanted_tags(
        selection_of(request), has_text=not render.numeric_output, unique_in=_unique_in(request)
    )


def _unique_in(request: MetadataReadRequest) -> tuple[int, ...] | None:
    """Return in which groups the output has a name only once, or none if it shows copies."""
    render = request.render
    families = (render.group_name_families or (1,)) if render.include_group_names else ()
    shows_all = (
        not render.prints_bytes
        or render.format not in {"json", "php"}
        or render.verbose_level
        or render.print_format_templates
        or request.conditions
    )
    # what is asked for or left out by its group can leave the copy and not the main tag
    is_chosen = request.tags or request.tag_exclusions or render.exiftool_options
    return None if shows_all or is_chosen or max(families, default=0) > 3 else tuple(families)


@lru_cache(maxsize=32)
def _wanted_tags(
    selection: Selection, *, has_text: bool, unique_in: tuple[int, ...] | None
) -> WantedTags:
    requests = [parse_request(text) for text in selection.requests]
    exclusions = [parse_request(text) for text in selection.exclusions]
    return WantedTags(
        tuple(request.wanted() for request in requests) if requests else None,
        tuple(
            request.wanted()
            for request in exclusions
            if request.has_any_group or not request.groups
        ),
        keeps_copies=selection.keeps_duplicates
        or bool(selection.exclusions or selection.group_options),
        has_text=has_text,
        unique_in=unique_in,
    )
