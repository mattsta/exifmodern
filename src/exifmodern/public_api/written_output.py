"""Write what was read to files: for each source file, for each tag, or all in one."""

from __future__ import annotations

lazy from collections.abc import Sequence

lazy from exifmodern.exiftool_command.file_names import TagParts
lazy from exifmodern.perl_text import words
lazy from exifmodern.public_api.binary_extension import suggested_extension
lazy from exifmodern.public_api.output_files import OpenedFile, OutputFiles
lazy from exifmodern.public_api.rendering import render_lines
lazy from exifmodern.public_api.rendering import render_records_csv as _render_records_csv
lazy from exifmodern.public_api.rendering import render_records_html as _render_records_html
lazy from exifmodern.public_api.rendering import render_records_json as _render_records_json
lazy from exifmodern.public_api.rendering import render_records_php as _render_records_php
lazy from exifmodern.public_api.rendering import render_records_xml as _render_records_xml
lazy from exifmodern.public_api.rendering import (
    rendered_text_for_charset as _rendered_text_for_charset,
)
lazy from exifmodern.public_api.rendering import text_value as _text_value
lazy from exifmodern.public_api.requests import (
    MetadataReadRecord,
    MetadataReadRequest,
    OutputPerTagFileRouting,
    OutputRenderRequest,
)
lazy from exifmodern.public_api.tag_selection import OutputTag, tag_groups
lazy from exifmodern.public_api.tag_texts import text_of_files
lazy from exifmodern.read_graph_runtime.models import BinaryTagListValue, BinaryTagValue, TagValue


def write_output_files(
    records: list[MetadataReadRecord], request: MetadataReadRequest
) -> OutputFiles | None:
    """Write what was read to the files that -w or -W ask for."""
    render = request.render
    files = _output_files(render)
    if files is None:
        return None
    if render.format == "csv":
        return write_whole_output(_render_records_csv(records, request), request)
    if files.is_by_tag:
        for record in records:
            _write_tag_files(files, record, render)
        return files

    def rendered(group: Sequence[MetadataReadRecord]) -> bytes:
        return _output_for_records(group, request)

    files.write_sources(
        ((_name_in_perl(record), record) for record in records),
        rendered,
        lambda record: _has_output(record, render),
        lambda record: _shown_error(record, render),
    )
    return files


def _shown_error(record: MetadataReadRecord, render: OutputRenderRequest) -> str:
    """Return the error of a file that counts as not read.

    That is only with verbose output, because ExifTool opens the output file before the source then.
    The error has to be among the tags that were asked for.
    """
    if not (render.verbose_level or render.html_dump_level):
        return ""
    is_among_tags = render.print_format_templates or any(
        line.tag is not None and line.name == "Error" for line in record.lines
    )
    errors = (message for message in record.messages if message.startswith("Error"))
    return words(next(errors, "")) if is_among_tags else ""


def _output_files(render: OutputRenderRequest) -> OutputFiles | None:
    routing = render.output_file_routing
    chosen = routing.per_tag_file or routing.per_source_file
    if chosen is None or not chosen.format_template:
        return None
    policy = chosen.overwrite_policy
    return OutputFiles(
        words(chosen.format_template),
        replaces=policy in {"overwrite_existing", "overwrite_new_then_append"},
        appends=policy in {"append_existing", "overwrite_new_then_append"},
        is_by_tag=routing.per_tag_file is not None,
        is_whole_name=routing.per_source_file is not None and routing.per_source_file.is_whole_name,
        is_verbose=render.verbose_level > 0,
    )


def _name_in_perl(record: MetadataReadRecord) -> str:
    return words(record.path.as_posix())


def write_whole_output(text: str, request: MetadataReadRequest) -> OutputFiles | None:
    """Write a table or a plot of all files, whose name is not a format."""
    files = _output_files(request.render)
    routing = request.render.output_file_routing.per_source_file
    if files is not None and routing is not None:
        name = words(routing.format_template)
        files.write(OpenedFile(name, appends=False), as_bytes(text))
    return files


def _has_output(record: MetadataReadRecord, render: OutputRenderRequest) -> bool:
    is_page = render.html_dump_level > 0 or render.print_format_templates
    if render.format == "html" and not is_page:
        # a table without rows does not count
        return bool(record.lines or record.verbose_text)
    return bool(
        record.rendered_binary or record.rendered_text or record.verbose_text or record.lines
    )


def _output_for_records(
    records: Sequence[MetadataReadRecord], request: MetadataReadRequest
) -> bytes:
    """Return the content of an output file, which is empty if nothing was asked for."""
    render = request.render
    if not any(_has_output(record, render) for record in records):
        return b""
    if render.binary_output and render.format in {"text", "tab"}:
        return b"".join(record.rendered_binary for record in records)
    verbose = "".join(record.verbose_text for record in records)
    # a table does not need the name of its file here
    formatted = [record.formatted for record in records if record.formatted is not None]
    if len(formatted) > 1:
        text = text_of_files(formatted)
    elif render.print_format_templates or render.format == "html":
        text = "".join(record.rendered_text for record in records)
    else:
        text = text_of_result([*records], request)
    return as_bytes(verbose + text)


def as_bytes(text: str) -> bytes:
    return text.encode("utf-8", "surrogateescape")


def _write_tag_files(
    files: OutputFiles, record: MetadataReadRecord, render: OutputRenderRequest
) -> None:
    """Write a file for each tag, and with -b one for each item of a list."""
    source = _name_in_perl(record)
    files.next_source(source)
    for line in record.lines:
        for data in _tag_contents(line, record, render):
            extension = "txt"
            if render.binary_output:
                extension = suggested_extension(data, line.name, record.raw_name)
            if not _is_wanted_extension(extension, render.output_file_routing.per_tag_file):
                if render.verbose_level > 1:
                    files.notes.append(f"Not writing {extension} output file for {line.name}")
                break
            groups = () if line.tag is None else tag_groups(line.tag)
            parts = TagParts(line.name, groups, extension, words(record.original_name))
            opened = files.open(source, parts)
            if opened is None:
                break
            files.write(opened, data, keeps_empty=True)
            if render.verbose_level:
                files.notes.append(f"Wrote {line.name} to {opened.name}")


def _tag_contents(
    line: OutputTag, record: MetadataReadRecord, render: OutputRenderRequest
) -> list[bytes]:
    if not render.binary_output:
        text = render_lines([line], record.values, render)
        # a file for a tag has only the row of a table
        return [as_bytes(text.removeprefix("<table>\n").removesuffix("</table>\n"))]
    after = as_bytes(render.binary_terminator)
    return [data + after for data in binary_items(line.value)]


def binary_items(value: TagValue) -> list[bytes]:
    if isinstance(value, BinaryTagValue):
        return [value.data]
    if isinstance(value, BinaryTagListValue):
        return [as_bytes(item) if isinstance(item, str) else item.data for item in value.items]
    items = value if isinstance(value, list) else [value]
    return [as_bytes(_text_value(item)) for item in items]


def _is_wanted_extension(extension: str, routing: OutputPerTagFileRouting | None) -> bool:
    filters = () if routing is None else routing.extension_filters
    wanted = {item.extension for item in filters if item.mode == "include"}
    unwanted = {item.extension for item in filters if item.mode == "exclude"}
    return extension not in unwanted and (not wanted or extension in wanted)


def text_of_result(records: list[MetadataReadRecord], request: MetadataReadRequest) -> str:
    render = request.render
    if not records and render.format == "xml":
        return ""
    if render.format == "json":
        return _render_records_json(records, render).decode("utf-8")
    if render.format == "xml":
        return _rendered_text_for_charset(_render_records_xml(records, render), render)
    if render.format == "csv":
        return _render_records_csv(records, request)
    if render.format == "html" and not render.html_dump_level:
        return _render_records_html(records, render)
    if render.format == "php":
        return _render_records_php(records, render)
    rendered_text = "".join(record.rendered_text for record in records)
    return _rendered_text_for_charset(rendered_text, render)
