"""Read files for a request: the function ``read_metadata``."""

from __future__ import annotations

lazy import re
lazy from collections.abc import Iterable, Iterator, Sequence
lazy from dataclasses import replace
lazy from pathlib import Path

lazy from exifmodern.given_path import GivenPath
lazy from exifmodern.perl_text import readable
lazy from exifmodern.public_api.diagnostics import (
    diagnostic_for_filter,
    diagnostics_for_csv,
    failed_condition_diagnostic,
    file_messages,
    graph_diagnostics,
    is_blocking,
    missing_numbers_diagnostic,
    missing_tags_diagnostic,
    operation_deferred,
    read_status,
    tags_without_values,
)
lazy from exifmodern.public_api.graphs import (
    CURRENT_REQUEST,
    chosen_graph,
    found_names,
    source_file,
    tags_of_graph,
)
lazy from exifmodern.public_api.plot import Plot, PlotError, PlotTag
lazy from exifmodern.public_api.rendering import render_lines
lazy from exifmodern.public_api.rendering import render_records_csv as _render_records_csv
lazy from exifmodern.public_api.request_rules import (
    LINE_FORMATS,
    has_named_values,
    has_tags_to_show,
    print_format_of,
    selection_problems,
)
lazy from exifmodern.public_api.requests import (
    Diagnostic,
    MetadataReadRecord,
    MetadataReadRequest,
    MetadataReadResult,
    OutputRenderRequest,
)
lazy from exifmodern.public_api.shown_tags import (
    lines_allowed_as_binary,
    record_from_lines,
    shown_tags,
)
lazy from exifmodern.public_api.tag_selection import OutputTag
lazy from exifmodern.public_api.tag_texts import FormattedFile, FormattedText
lazy from exifmodern.public_api.written_output import (
    as_bytes,
    binary_items,
    text_of_result,
    write_output_files,
    write_whole_output,
)
lazy from exifmodern.read_graph_runtime.file_tags import FileTags
lazy from exifmodern.read_graph_runtime.models import (
    BinaryTagListValue,
    BinaryTagValue,
    ReadGraph,
    StructureValue,
    file_number,
)
lazy from exifmodern.safe_expression.vm import perl_string


def read_metadata(
    request: MetadataReadRequest, names: Sequence[str] | None = None
) -> MetadataReadResult:
    """Read files. ``names`` are those that were found already, and are read in their order."""
    if request.render.format == "xml":
        # the groups in XML are those of family 1, whatever was asked for
        request = replace(request, render=replace(request.render, group_name_families=()))
    request = replace(request, render=_with_html_dump_level(request.render))
    if request.conditions and request.render.keeps_tags_with_verbose:
        # ExifTool reads a file for its conditions without this, and then not again
        render = replace(request.render, verbose_level=0, html_dump_level=0)
        request = replace(request, render=render)
    names = found_names(request) if names is None else names
    paths = [GivenPath(name) for name in names]
    token = CURRENT_REQUEST.set(request)
    try:
        return _read_metadata(request, paths)
    finally:
        CURRENT_REQUEST.reset(token)


def _with_html_dump_level(render: OutputRenderRequest) -> OutputRenderRequest:
    """With HTML output, -v makes a page of the file. Source: the end of the options in exiftool."""
    is_verbose_html = render.format == "html" and not render.keeps_tags_with_verbose
    if render.format != "html_dump" and not (is_verbose_html and render.verbose_level):
        return render
    level = max(1, render.html_dump_level, render.verbose_level)
    return replace(render, format="html", html_dump_level=level, verbose_level=0)


def _read_metadata(request: MetadataReadRequest, paths: Sequence[Path]) -> MetadataReadResult:
    if (
        request.render.binary_output
        and not has_named_values(request.render)
        and not request.render.print_format_templates
    ):
        return _read_binary(request, paths)

    if request.render.format == "plot":
        return _read_for_plot(request, paths)

    if request.render.format not in ("text", "json", "xml", "csv", "tab", "html", "php"):
        return MetadataReadResult(
            request=request,
            status="not_yet_implemented",
            diagnostics=(
                operation_deferred(
                    "renderer_not_connected",
                    "Public read execution is connected for text, JSON, XML, CSV, tab, "
                    "HTML, and PHP output only.",
                ),
            ),
        )

    records: list[MetadataReadRecord] = []
    diagnostics: list[Diagnostic] = []
    tags_without_number: list[str] = []
    failed_condition: list[tuple[int, str, str]] = []
    shows_tags = has_tags_to_show(request)
    print_format = print_format_of(request.render)
    formatted_text = FormattedText()
    for position, original_path in enumerate(paths, 1):
        file_number.set(position - 1)
        path = source_file(original_path, request)
        graph = chosen_graph(
            path, original_path, request, position, failed=failed_condition, others=diagnostics
        )
        if graph is None:
            continue
        output = shown_tags(graph, request)
        issues = output.missing if request.render.missing_tag_value is None else ()
        messages = file_messages(graph, with_all=request.render.allow_duplicate_tags)
        if not messages:
            messages = tuple(f"Warning: {problem}" for problem in selection_problems(request))[:1]
        rendered = "".join(f"{line}\n" for line in graph.printed_lines)
        # the page of -htmlDump is a part of the output for a file, unless that has its own form
        has_page = (
            request.render.html_dump_level > 0
            and request.render.format in LINE_FORMATS
            and print_format is None
        )
        if has_page:
            rendered = graph.verbose_text + rendered
        formatted: FormattedFile | None = None
        if print_format is not None:
            known = tags_of_graph(graph, request, original_path)
            formatted = print_format.for_file(known)
            rendered += formatted_text.add(formatted)
            if request.render.output_file_routing.per_source_file is not None:
                rendered += formatted_text.end()
            messages = tuple(
                map(readable, known.messages(with_all=request.render.allow_duplicate_tags))
            )
        elif shows_tags:
            rendered += render_lines(output.lines, output.record, request.render)
        if request.render.numeric_output:
            shown = replace(graph, tags=[line.tag for line in output.lines if line.tag is not None])
            tags_without_number.extend(tags_without_values(shown))
        if issues:
            diagnostics.append(missing_tags_diagnostic(path, issues))
        for graph_diagnostic in graph_diagnostics(graph):
            diagnostics.append(
                Diagnostic(
                    code="read_graph_diagnostic",
                    message=f"{path}: {graph_diagnostic}",
                )
            )
        filter_diagnostic = diagnostic_for_filter(path, request.render)
        if filter_diagnostic is not None:
            diagnostics.append(filter_diagnostic)
        original_name, raw_name = _original_names(graph)
        records.append(
            MetadataReadRecord(
                path=path,
                values=output.record,
                rendered_text=rendered,
                lines=tuple(output.lines),
                found_lines=output.found,
                messages=messages,
                position=position,
                verbose_text="" if has_page else graph.verbose_text,
                original_name=original_name,
                raw_name=raw_name,
                formatted=formatted,
            )
        )

    files = write_output_files(records, request)

    if request.render.numeric_output and tags_without_number:
        diagnostics.append(missing_numbers_diagnostic(tags_without_number))
    diagnostics = diagnostics_for_csv(records, request, diagnostics)

    condition_failed_count = len(failed_condition)
    if condition_failed_count and not any(is_blocking(diagnostic) for diagnostic in diagnostics):
        diagnostics.append(failed_condition_diagnostic(condition_failed_count, request))

    shows_tags = shows_tags or request.render.html_dump_level > 0
    if (condition_failed_count and not records) or not shows_tags:
        is_table = request.render.format == "csv" and not shows_tags
        rendered_text = _render_records_csv([], request) if is_table else ""
    elif print_format is not None:
        rendered_text = "".join(record.verbose_text + record.rendered_text for record in records)
        rendered_text += formatted_text.end()
    else:
        rendered_text = text_of_result(records, request)

    return MetadataReadResult(
        request=request,
        status=read_status(
            tuple(records),
            diagnostics,
            condition_failed_count=condition_failed_count,
        ),
        diagnostics=tuple(diagnostics),
        records=tuple(records),
        file_count=len(paths),
        rendered_text=rendered_text,
        output_files=files,
        failed_condition=tuple(failed_condition),
        condition_failed_count=condition_failed_count,
    )


# the tags with the name of the original file, the preferred one first
_ORIGINAL_NAMES = ("OriginalRawFileName", "OriginalFileName")


def _original_names(graph: ReadGraph) -> tuple[str, str | None]:
    """Return the name that a file had in the camera or in a converter, and that of a raw file."""
    # only these values become text, because others can have the size of a preview image
    names = {
        tag.name: str(tag.value)
        for tag in graph.tags
        if tag.name in _ORIGINAL_NAMES and not tag.is_duplicate
    }
    first = next(filter(None, (names.get(name) for name in _ORIGINAL_NAMES)), "")
    return first, names.get(_ORIGINAL_NAMES[0])


def _read_for_plot(request: MetadataReadRequest, paths: Sequence[Path]) -> MetadataReadResult:
    records: list[MetadataReadRecord] = []
    diagnostics: list[Diagnostic] = []
    plot = Plot(
        request.render.plot_settings, uses_documents=request.render.extract_embedded_level > 0
    )
    failed_condition: list[tuple[int, str, str]] = []
    for position, original_path in enumerate(paths, 1):
        file_number.set(position - 1)
        path = source_file(original_path, request)
        graph = chosen_graph(
            path, original_path, request, position, failed=failed_condition, others=diagnostics
        )
        if graph is None:
            continue
        for graph_diagnostic in graph_diagnostics(graph):
            diagnostics.append(
                Diagnostic(
                    code="read_graph_diagnostic",
                    message=f"{path}: {graph_diagnostic}",
                )
            )
        lines = shown_tags(graph, request).lines
        plot.add(_plot_tags(lines))
        records.append(
            MetadataReadRecord(
                path=path,
                values={"SourceFile": path.as_posix()},
                rendered_text="",
                lines=tuple(lines),
                messages=file_messages(graph, with_all=request.render.allow_duplicate_tags),
                verbose_text=graph.verbose_text,
                position=position,
            )
        )

    condition_failed_count = len(failed_condition)
    if condition_failed_count and not any(is_blocking(diagnostic) for diagnostic in diagnostics):
        diagnostics.append(failed_condition_diagnostic(condition_failed_count, request))

    try:
        rendered_text = plot.draw()
    except PlotError as error:
        rendered_text = error.image
        diagnostics.append(Diagnostic("plot_error", f"Error: {error}"))
    else:
        if plot.warning:
            diagnostics.append(Diagnostic("plot_warning", f"Warning: {plot.warning}"))
    status = read_status(
        tuple(records),
        diagnostics,
        condition_failed_count=condition_failed_count,
    )
    return MetadataReadResult(
        request=request,
        status=status,
        diagnostics=tuple(diagnostics),
        records=tuple(records),
        file_count=len(paths),
        rendered_text=rendered_text,
        output_files=write_whole_output(rendered_text, request),
        failed_condition=tuple(failed_condition),
        condition_failed_count=condition_failed_count,
    )


def _plot_tags(lines: Iterable[OutputTag]) -> Iterator[PlotTag]:
    """Return the tags to plot. Structures have no numbers, but lists with some of them can."""
    for line in lines:
        if line.tag is None:
            continue
        found = re.search(r"\d+", line.tag.provenance.family_3_group or "")
        document = 0 if found is None else int(found[0])
        value = line.value
        if isinstance(value, StructureValue):
            if isinstance(value.content, list):
                # a structure keeps its place in the list, as the text that Perl has for it
                texts: list[str | None] = [
                    perl_string(item) if isinstance(item, (str, int, float)) else ""
                    for item in value.content
                ]
                yield PlotTag(line.tag.name, texts, document)
            continue
        if isinstance(value, BinaryTagListValue):
            value = [
                item if isinstance(item, str) else item.data.decode("latin-1")
                for item in value.items
            ]
        if isinstance(value, list):
            items = [None if item is None else perl_string(item) for item in value]
            yield PlotTag(line.tag.name, items, document)
        elif isinstance(value, BinaryTagValue):
            yield PlotTag(line.tag.name, value.data.decode("latin-1"), document)
        elif value is not None:
            yield PlotTag(line.tag.name, perl_string(value), document)


def _messages_after_conversion(graph: ReadGraph, request: MetadataReadRequest) -> tuple[str, ...]:
    """Return the messages of a file with those of conversions, as ExifTool prints them with -b."""
    with_all = request.render.allow_duplicate_tags
    if graph.open_session is None:
        return file_messages(graph, with_all=with_all)
    found = FileTags(graph.open_session()).messages(with_all=with_all)
    return tuple(map(readable, found))


def _read_binary(request: MetadataReadRequest, paths: Sequence[Path]) -> MetadataReadResult:
    records: list[MetadataReadRecord] = []
    diagnostics: list[Diagnostic] = []
    rendered_parts: list[bytes] = []
    failed_condition: list[tuple[int, str, str]] = []
    # binary output is of the values, not of their text
    request = replace(request, render=replace(request.render, numeric_output=True))
    for position, original_path in enumerate(paths, 1):
        file_number.set(position - 1)
        path = source_file(original_path, request)
        graph = chosen_graph(
            path, original_path, request, position, failed=failed_condition, others=diagnostics
        )
        if graph is None:
            continue
        output = shown_tags(graph, request)
        if output.missing:
            diagnostics.append(missing_tags_diagnostic(path, output.missing))
        for graph_diagnostic in graph_diagnostics(graph):
            diagnostics.append(
                Diagnostic(
                    code="read_graph_diagnostic",
                    message=f"{path}: {graph_diagnostic}",
                )
            )
        lines, binary_policy_diagnostics = lines_allowed_as_binary(
            output.lines,
            request,
            path,
        )
        diagnostics.extend(binary_policy_diagnostics)
        record = record_from_lines(path, lines)
        between = as_bytes(request.render.binary_separator)
        after = as_bytes(request.render.binary_terminator)
        rendered_binary = b"".join(between.join(binary_items(line.value)) + after for line in lines)
        original_name, raw_name = _original_names(graph)
        records.append(
            MetadataReadRecord(
                path=path,
                values=record,
                rendered_text="",
                rendered_binary=rendered_binary,
                lines=tuple(lines),
                messages=_messages_after_conversion(graph, request),
                original_name=original_name,
                raw_name=raw_name,
                position=position,
            )
        )
        rendered_parts.append(rendered_binary)
    condition_failed_count = len(failed_condition)
    if condition_failed_count and not any(is_blocking(diagnostic) for diagnostic in diagnostics):
        diagnostics.append(failed_condition_diagnostic(condition_failed_count, request))

    files = write_output_files(records, request)
    return MetadataReadResult(
        request=request,
        status=read_status(
            tuple(records),
            diagnostics,
            condition_failed_count=condition_failed_count,
        ),
        diagnostics=tuple(diagnostics),
        records=tuple(records),
        file_count=len(paths),
        rendered_binary=b"" if files is not None else b"".join(rendered_parts),
        output_files=files,
        failed_condition=tuple(failed_condition),
        condition_failed_count=condition_failed_count,
    )
