"""Carry out a command that reads files.

The options become a request of the Python API, whose result is printed as ExifTool does it.

Source: exiftool, the end of the main loop.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Iterable, Iterator, Sequence
lazy from functools import partial

lazy from exifmodern.exiftool_command.arguments import ArgumentReader
lazy from exifmodern.exiftool_command.command import (
    Command,
    finish_options,
    unsuitable_format,
)
lazy from exifmodern.exiftool_command.comparing import read_and_compare
lazy from exifmodern.exiftool_command.file_selection import (
    FileSelection,
    files_in_order,
    meets_conditions,
)
lazy from exifmodern.exiftool_command.messages import Messages
lazy from exifmodern.exiftool_command.progress import FileLists
lazy from exifmodern.exiftool_command.read_output import ReadOutput
lazy from exifmodern.given_path import GivenPath
lazy from exifmodern.perl_text import readable, words
lazy from exifmodern.public_api.reading import read_metadata
lazy from exifmodern.public_api.requests import (
    ExtensionFilter,
    MetadataReadRequest,
    OutputEscape,
    OutputFileOverwritePolicy,
    OutputFileRoutingRequest,
    OutputPerSourceFileRouting,
    OutputPerTagFileRouting,
    OutputRenderRequest,
    OutputTagFileExtensionFilter,
    PublicPrintFormatTemplate,
    PublicReadAlternateFile,
    PublicReadCondition,
    PublicReadFileOrder,
    PublicReadSourceFile,
    PublicReadTagExclusion,
    RenderFormat,
)
lazy from exifmodern.public_api.user_params import PublicUserParam
lazy from exifmodern.read_dispatch import INLINE_NAME
lazy from exifmodern.read_graph_runtime.file_tags import FileTags
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer
lazy from exifmodern.table_engine.tag_shortcuts import expand_shortcuts
lazy from exifmodern.write_engine.file_system import can_append, delete, exists

# options of the API that have a place of their own in a request
# what ends the processing of files, if a condition calls it
_END_RE = re.compile(r"\bEnd(?:Dir)?\(")
_IN_REQUEST = frozenset(
    [
        "Charset",
        "Duplicates",
        "Escape",
        "ExtractEmbedded",
        "Filter",
        "HtmlDump",
        "IgnoreMinorErrors",
        "Lang",
        "List",
        "ListItem",
        "ListJoin",
        "ListSep",
        "ListSplit",
        "MissingTagValue",
        "Plot",
        "PrintConv",
        "RequestAll",
        "Sort",
        "Struct",
        "TimeZone",
        "Unknown",
        "UserParam",
        "Verbose",
    ]
)
# options that are on without a value, so none at all switches them off
_ON_BY_DEFAULT = frozenset(
    [
        "ByteUnit",
        "Composite",
        "ExtendedXMP",
        "GeolocAltNames",
        "HexTagIDs",
        "ImageHashType",
        "LargeFileSupport",
        "LimitLongValues",
        "SystemTimeRes",
        "XMPAutoConv",
    ]
)
# from RequestAll=3 on, ExifTool also extracts tags with a lot of data
_LARGE_TAGS_LEVEL = 2
_POLICIES: tuple[OutputFileOverwritePolicy, ...] = (
    "error_if_exists",
    "overwrite_existing",
    "append_existing",
    "overwrite_new_then_append",
)
_VALUES_ONLY = 3


def run_reading(command: Command, messages: Messages) -> int:
    """Read the files of a command, print what was found, and return the exit status."""
    if problem := _problem(command, messages):
        messages.fail(problem)
        return 1
    lists = FileLists(command, messages)
    if command.text_output and (command.is_csv or command.is_plotting):
        lists.create_directory(command.text_output)
        if not _can_write(command.text_output):
            messages.fail(f"Error creating {command.text_output}")
            return 1
    request = read_request(command)
    messages.unwanted = str(command.options.get("NoWarning") or "")
    selection = FileSelection(command, messages, is_for_reading=True)
    names: list[str] = []
    if request.geolocation_only:
        names.append(INLINE_NAME)
    else:
        ends = any(_END_RE.search(condition) for condition in command.conditions)
        take = partial(_take_until_end, command, selection, names) if ends else names.append
        selection.visit(command.files, names.append if command.order else take)
    if command.order:
        speed = {
            "FastScan": command.order_speed or None,
            "PrintConv": command.options.get("PrintConv"),
        }
        names = files_in_order(names, command.order, speed)
        if ends:
            ordered, names = names, []
            take = partial(_take_until_end, command, selection, names)
            selection.visit(ordered, take)
    if command.compares_with is not None:
        result = read_and_compare(command, request, names)
    else:
        result = read_metadata(request, [readable(name) for name in names])
    output = ReadOutput(command, messages, result, names, selection.directories, lists)
    status = output.print(is_several=selection.is_several or len(command.files) > 1)
    if selection.is_filtered and not selection.has_valid_file:
        messages.fail("No file with specified extension")
        return 1
    return status


def _can_write(name: str) -> bool:
    """Whether the file for all files can be written, before they are read."""
    was_there = exists(name, for_writing=True)
    result = can_append(name)
    if result and not was_there:
        delete(name)
    return result


def _take_until_end(
    command: Command, selection: FileSelection, names: list[str], name: str
) -> None:
    """Take a file, and look whether a condition ends the processing after it."""
    names.append(name)

    def prepare(tags: FileTags) -> None:
        tags.user_values = {**command.options.user_values, **tags.user_values}

    meets_conditions(command, selection, name, name, prepare)


def request_from_arguments(arguments: Sequence[str]) -> MetadataReadRequest:
    """Return the request for a command of ``exiftool`` that reads files.

    Raises ``ValueError`` if it is for something else, or wrong.
    """
    messages = Messages()
    messages.hold()
    reader = ArgumentReader([words(argument) for argument in arguments], messages)
    reader.read_first()
    if not reader.is_bad:
        reader.read_again()
    command = reader.command
    if not reader.is_bad:
        finish_options(command, has_failed_before=False)
        if problem := _problem(command, messages):
            messages.fail(problem)
    if messages.has_failed:
        raise ValueError(messages.take_errors().strip())
    does_more = command.writes or command.lists or command.compares_with is not None
    if does_more or reader.arguments:
        raise ValueError("these arguments do more than to read files")
    return read_request(command)


def _problem(command: Command, messages: Messages) -> str:
    """Return why a command cannot be carried out, or an empty text."""
    if problem := unsuitable_format(command):
        return problem
    if command.is_csv and command.templates:
        messages.warn("The -csv option has no effect when -p is used")
        command.is_csv = False
    if (command.is_csv or command.is_plotting) and (name := command.text_output):
        if command.text_overwrites > 1:
            return "Can not append to multi-file output format"
        if not command.text_overwrites and exists(name, for_writing=True):
            return f"Output file {name} already exists"
    return "" if command.files or command.asks_for_a_place else "No file specified"


# --- the request -----------------------------------------------------------------------


def read_request(command: Command) -> MetadataReadRequest:
    """Return what a command asks for. Its files may have to be found in directories."""
    is_place = command.asks_for_a_place
    speed = "" if command.condition_speed is None else str(command.condition_speed)
    return MetadataReadRequest(
        paths=tuple(
            GivenPath(readable(name)) for name in ([INLINE_NAME] if is_place else command.files)
        ),
        tags=tuple(
            "all" if tag.lower() in {"all", "*"} else readable(tag)
            for tag in _expanded(command.tags)
        ),
        tag_exclusions=tuple(
            PublicReadTagExclusion(_exclusion(tag))
            for tag in _expanded(command.exclusions, keeps_suffix=False)
        ),
        recursive=command.recursion > 0,
        recurse_dot_directories=command.recursion > 1,
        ignore_directories=tuple(readable(name) for name in sorted(command.ignored)),
        extension_filters=tuple(
            ExtensionFilter(
                readable(extension),
                "exclude"
                if not is_wanted
                else "include"
                if command.only_filtered
                else "include_extra",
            )
            for extension, is_wanted in command.filters.items()
        ),
        conditions=tuple(
            PublicReadCondition(f"-if{speed}", readable(condition), int(speed or 0))
            for condition in command.conditions
        ),
        file_order=tuple(
            PublicReadFileOrder("-fileOrder", tag, command.order_speed) for tag in command.order
        ),
        alternate_files=tuple(
            PublicReadAlternateFile(
                f"-{group.lower()}", GivenPath(readable(name)), int(group.removeprefix("File"))
            )
            for group, name in command.alternate_files.items()
        ),
        source_files=tuple(
            PublicReadSourceFile("-srcfile", GivenPath(readable(name)))
            for name in command.source_formats
        ),
        user_params=tuple(_user_params(command)),
        render=_render_request(command),
        geolocation_only=is_place,
    )


def _expanded(names: Iterable[str], *, keeps_suffix: bool = True) -> Iterator[str]:
    """Expand shortcuts. Those of the user can have names such as ``-Make``, which no tag has."""
    for name in expand_shortcuts(names, keeps_suffix=keeps_suffix):
        # one sign is taken away later
        yield f"-{name}" if name.startswith("-") else name


def _exclusion(tag: str) -> str:
    return ":".join("*" if part.lower() == "all" else readable(part) for part in tag.split(":"))


def _user_params(command: Command) -> Iterator[PublicUserParam]:
    options = command.options
    for key, value in options.user_values.items():
        name = options.user_names.get(key, key)
        yield PublicUserParam(readable(name), key, readable(value), extracted=key.endswith("#"))


def _render_request(command: Command) -> OutputRenderRequest:
    options, main_format = command.options, _render_format(command)
    has_details = main_format in {"json", "php", "xml"}
    # a table has the IDs of its tags
    tag_ids = command.tag_ids or ("D" if has_details and command.is_tab_separated else "")
    is_binary = command.is_binary and (command.is_text_by_tag or not command.verbosity)
    shortness = _VALUES_ONLY if command.is_argument_format else command.shortness
    separators = command.binary_separators
    unknown = _number(command, "Unknown")
    level = command.verbosity or 0
    missing = options.get("MissingTagValue")
    list_item = options.get("ListItem")
    output_filter = options.get("Filter")
    return OutputRenderRequest(
        prints_bytes=True,
        format=main_format,
        include_group_names=command.group_families is not None or main_format == "xml",
        group_name_families=command.group_families or (),
        keeps_empty_groups=command.keeps_empty_groups,
        group_headings=(
            command.group_families is not None
            and not (command.names_groups or command.is_argument_format)
        ),
        argument_format=command.is_argument_format,
        include_unknown_tags=unknown > 0,
        unknown_tag_level=0 if unknown < 1 else 1 if unknown == 1 else 2,
        allow_duplicate_tags=options.is_on("Duplicates"),
        short_output_level=min(shortness, _VALUES_ONLY),
        short_tag_names=shortness > 0,
        very_short_output=shortness > 1,
        sort_output=bool(command.is_sorted),
        sort_order=str(options.get("Sort") or ""),
        sorts_by_group=command.is_sorted is not False,
        reads_compressed_files=command.reads_compressed,
        progress_step=command.progress_step if command.progress else 0,
        numeric_output=(
            options.values.get("PrintConv", 1) in {None, "", "0", 0}
            # other formats tell binary data in their own way
            or (is_binary and main_format == "plot")
        ),
        csv_delimiter=str(options.get("CSVDelim") or ","),
        list_separator=readable(str(options.values.get("ListSep", ", "))),
        join_list_values=command.joins_lists,
        binary_output=is_binary,
        binary_separator=readable(separators[0]) if separators else "\n",
        binary_terminator=readable("".join(separators[-1:])) if len(separators) > 1 else "",
        suppress_binary_tags=command.hides_binary,
        output_file_routing=_output_files(command),
        xml_tag_id_format="hex" if tag_ids == "H" else "decimal" if tag_ids else "none",
        xml_include_table_metadata=command.is_tab_separated,
        structured_output=options.is_on("Struct"),
        list_item_index=None if list_item is None else to_integer(list_item),
        missing_tag_value=(
            None if command.forced_value is None else readable(command.forced_value)
        ),
        missing_value_in_expressions=None if missing is None else readable(str(missing)),
        ignore_minor_errors=options.is_on("IgnoreMinorErrors"),
        print_format_templates=_templates(command),
        verbose_level=level or _number(command, "Verbose"),
        html_dump_level=0 if main_format == "html_dump" else _number(command, "HtmlDump"),
        keeps_tags_with_verbose=not level,
        extract_embedded_level=_number(command, "ExtractEmbedded"),
        request_all_level=_number(command, "RequestAll"),
        exiftool_options=tuple(_reader_options(command).items()),
        escape=_escape(command),
        escapes_c=command.escapes_c,
        output_filter=None if not output_filter else readable(str(output_filter)),
        output_charset=str(options.get("Charset") or "UTF8"),
        checked_charset=command.given_charset or ("default" if is_binary else ""),
        language_code=str(options.get("Lang") or "en"),
        plot_settings=readable(str(command.options.get("Plot") or "")),
    )


def _render_format(command: Command) -> RenderFormat:
    if command.is_plotting:
        return "plot"
    if command.is_csv:
        return "csv"
    if command.main_format:
        return command.main_format
    return "tab" if command.is_tab_separated else "text"


def _number(command: Command, name: str) -> int:
    return to_integer(command.options.get(name) or 0)


def _escape(command: Command) -> OutputEscape:
    if command.escapes_html:
        # XML that has attributes for the values is escaped later
        return "HTML"
    match command.options.get("Escape"):
        case "HTML":
            return "HTML"
        case "XML":
            return "XML"
    return ""


def _templates(command: Command) -> tuple[PublicPrintFormatTemplate, ...]:
    if not command.templates:
        return ()
    lines = tuple(map(readable, command.templates))
    return (PublicPrintFormatTemplate("inline", "", lines),)


def _reader_options(command: Command) -> dict[str, str]:
    """Return the options that the readers of files take."""
    found: dict[str, str] = {}
    for name, value in command.options.values.items():
        if name in _IN_REQUEST:
            continue
        if value is not None:
            found[name] = readable(str(value))
        elif name in _ON_BY_DEFAULT:
            found[name] = "0"
        elif name == "CharsetRIFF":
            # this leaves text as it is
            found[name] = ""
    if command.options.get("Struct") in {2, "2"}:
        found["Struct"] = "2"
    if command.options.is_on("PrintCSV"):
        found |= {"IgnoreTags": "all", "ExtractEmbedded": "1"}
    return found


def _output_files(command: Command) -> OutputFileRoutingRequest:
    allows_all = _number(command, "RequestAll") > _LARGE_TAGS_LEVEL
    name = readable(command.text_output)
    policy = _POLICIES[command.text_overwrites]
    by_tag = by_file = None
    if name and command.is_text_by_tag:
        by_tag = OutputPerTagFileRouting(name, policy, _extensions(command))
    elif name:
        by_file = OutputPerSourceFileRouting(name, policy, is_whole_name=command.is_text_name_whole)
    return OutputFileRoutingRequest(
        unsafe_binary_policy="request_all_allows_unsafe" if allows_all else "explicit_tags_only",
        per_source_file=by_file,
        per_tag_file=by_tag,
    )


def _extensions(command: Command) -> tuple[OutputTagFileExtensionFilter, ...]:
    known = command.text_extensions
    return tuple(
        OutputTagFileExtensionFilter(extension, "include" if is_wanted else "exclude")
        for extension, is_wanted in known.items()
        # all others are wanted then, too
        if not (is_wanted and known.get("*"))
    )
