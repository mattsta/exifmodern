"""Read the tags of a file for a request, with those of other files, and check conditions."""

from __future__ import annotations

lazy import bz2
lazy import re
lazy import tempfile
lazy import time
lazy import zlib
lazy from collections.abc import Callable
lazy from contextvars import ContextVar
lazy from dataclasses import replace
lazy from pathlib import Path

lazy from exifmodern.exiftool_command.command import Command
lazy from exifmodern.exiftool_command.file_names import file_name_from_format, other_file_name
lazy from exifmodern.exiftool_command.file_selection import (
    FileSelection,
    files_in_order,
    unmet_condition,
)
lazy from exifmodern.exiftool_command.messages import Messages
lazy from exifmodern.exiftool_command.options import CommandOptions
lazy from exifmodern.given_path import GivenPath
lazy from exifmodern.json_types import JsonValue
lazy from exifmodern.package_resources import missing_package_file
lazy from exifmodern.perl_text import readable, upper_first, words
lazy from exifmodern.public_api.request_rules import (
    escapes_html,
    keeps_duplicates,
    missing_value,
    named_tags,
    requested_names,
    sets_tags,
    sort_option,
    wanted_tags,
)
lazy from exifmodern.public_api.requests import Diagnostic, MetadataReadRequest, OutputRenderRequest
lazy from exifmodern.public_api.shown_tags import output_filter
lazy from exifmodern.public_api.tag_texts import OPTIONS_FOR_SET_TAGS, tags_for_texts
lazy from exifmodern.public_api.user_params import PublicUserParam, original_file_user_params
lazy from exifmodern.public_api.xml_output import XML_ENCODINGS
lazy from exifmodern.read_dispatch import build_dispatched_read_graph, build_inline_read_graph
lazy from exifmodern.read_graph_runtime.exif_tags import (
    DAMAGED_FILE_ERRORS,
    KEEP_BYTES,
    tags_of_several_files,
)
lazy from exifmodern.read_graph_runtime.file_system import IS_PIPE, file_system_tags
lazy from exifmodern.read_graph_runtime.file_tags import FileTags
lazy from exifmodern.read_graph_runtime.models import (
    ReadGraph,
    ReadGraphRuntimeOptions,
    ReadTag,
    TagProvenance,
)
lazy from exifmodern.table_engine.escaping import escape_html, escape_xml
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import user_changes
lazy from exifmodern.write_engine.file_system import exists

# the files that are read, with their names as a user wrote them


CURRENT_REQUEST: ContextVar[MetadataReadRequest | None] = ContextVar(
    "_PUBLIC_READ_GRAPH_REQUEST",
    default=None,
)


def chosen_graph(
    path: Path,
    original: Path,
    request: MetadataReadRequest,
    position: int,
    *,
    failed: list[tuple[int, str, str]],
    others: list[Diagnostic],
) -> ReadGraph | None:
    """Read a file, and return its tags if they meet the conditions.

    If not, the file is added to those that ``failed``, or a diagnostic to the ``others`` tells why
    it cannot be read.
    """
    name = path.as_posix()
    if not name:
        details: dict[str, JsonValue] = {"path": name, "position": position}
        message = 'Error: Zero-length file name - ""'
        others.append(Diagnostic("error_file_not_found", message, details=details))
        return None
    speed = _condition_speed(request)
    if speed is not None:
        # the conditions see only what a fast reading finds, and the file is read again after them
        quick = replace(
            request,
            conditions=tuple(replace(item, raw_option="-if") for item in request.conditions),
            fast_scan_level=speed,
        )
        if chosen_graph(path, original, quick, position, failed=failed, others=others) is None:
            return None
        request = replace(request, conditions=())
    problem: Diagnostic | None = None
    try:
        graph = graph_for_request(path, request)
    except (FileNotFoundError, NotADirectoryError) as error:
        if (ours := missing_package_file(error)) is not None:
            message = f"Error: The installation of ExifModern lacks {ours} - {name}"
            problem = Diagnostic("file_read_failed", message)
        else:
            problem = Diagnostic("error_file_not_found", f"Error: File not found - {name}")
    except OSError as error:
        problem = Diagnostic("file_read_failed", f"Error: {error.strerror} - {name}")
    if problem is not None:
        # ExifTool looks at the conditions first
        graph = ReadGraph(1, 0, name, [], [])
    graph = _with_user_params(graph, request, original)
    graph = _with_alternate_files(graph, request, original)
    if (warning := _unmet_condition(graph, request, original)) is not None:
        failed.append((position, name, warning))
        return None
    if problem is None:
        return graph
    others.append(replace(problem, details={"path": str(path), "position": position}))
    return None


def graph_for_request(
    path: Path,
    request: MetadataReadRequest,
) -> ReadGraph:
    token = CURRENT_REQUEST.set(request)
    try:
        return _guarded_graph(path)
    finally:
        CURRENT_REQUEST.reset(token)


def _guarded_graph(
    path: Path,
    request: MetadataReadRequest | None = None,
) -> ReadGraph:
    if request is None:
        request = CURRENT_REQUEST.get()
    try:
        options = _runtime_options(request)
        if request is not None and request.geolocation_only:
            return build_inline_read_graph(options)
        return _graph_of_file(path, request)
    except DAMAGED_FILE_ERRORS as error:
        # Readers and conversions keep what was found before. This is for the steps after them:
        # warn about the file, keep what the file system says about it, and go on.
        return _file_system_read_graph(path, f"File format error ({type(error).__name__}: {error})")


def _file_system_read_graph(path: Path, diagnostic: str) -> ReadGraph:
    warning = TagProvenance("ExifTool", "Image::ExifTool::Extra", "Warning", "derived-warning")
    return ReadGraph(
        schema_version=1,
        generated_at_epoch=int(time.time()),
        source_file=path.as_posix(),
        tags=[
            *file_system_tags(path, path.as_posix()),
            ReadTag("Warning", diagnostic, warning, None),
        ],
        diagnostics=[diagnostic],
    )


def _graph_of_file(
    path: Path,
    request: MetadataReadRequest | None,
) -> ReadGraph:
    runtime_options = _runtime_options(request)
    reads_compressed = request is not None and request.render.reads_compressed_files
    if reads_compressed and path.suffix.lower() in _COMPRESSED_FILES:
        return _compressed_read_graph(path, runtime_options)
    return build_dispatched_read_graph(
        path,
        display_path=path.as_posix(),
        runtime_options=runtime_options,
    )


_COMPRESSED_FILES = frozenset({".gz", ".bz2"})
# for zlib: a header of gzip, and the largest window
_GZIP_WINDOW = 31


def _decompressed(path: Path) -> bytes:
    """Return the content of a compressed file, or of a damaged one what comes out before."""
    data, result = path.read_bytes(), b""
    is_bzip = path.suffix.lower() == ".bz2"
    while data:
        decoder = bz2.BZ2Decompressor() if is_bzip else zlib.decompressobj(_GZIP_WINDOW)
        try:
            result += decoder.decompress(data)
        except OSError, zlib.error:
            break
        # a file can have several parts
        data = decoder.unused_data
    return result


def _compressed_read_graph(path: Path, options: ReadGraphRuntimeOptions) -> ReadGraph:
    """Read what is in a compressed file. ExifTool sees a pipe then, and not the file."""
    options = replace(options, exiftool_options=(*options.exiftool_options, (IS_PIPE, "1")))

    with tempfile.TemporaryDirectory() as directory:
        contents = Path(directory, path.name)
        contents.write_bytes(_decompressed(path))
        return build_dispatched_read_graph(
            contents, display_path=path.as_posix(), runtime_options=options
        )


def _charset_options(render: OutputRenderRequest) -> tuple[tuple[str, str], ...]:
    # in JSON, bytes that are no text are only shown with -b, in base64
    if not render.prints_bytes or (render.format == "json" and not render.binary_output):
        return ()
    charset = "UTF8" if render.format in {"json", "php"} else render.output_charset
    if render.format == "xml" and charset not in XML_ENCODINGS:
        charset = "UTF8"
    return ((KEEP_BYTES, "1"), ("Charset", charset))


# groups of these families are only there if they were asked for
_OPTION_OF_FAMILY = ((5, "SavePath"), (6, "SaveFormat"))
# they become a part of values, which readers have as Perl does: a character for each byte
_FORMATS_OF_VALUES = frozenset({"CoordFormat", "DateFormat"})


def _for_readers(option: tuple[str, str]) -> tuple[str, str]:
    name, value = option
    if name in _FORMATS_OF_VALUES and value and not value.isascii():
        return name, words(value)
    return option


def _runtime_options(
    request: MetadataReadRequest | None,
) -> ReadGraphRuntimeOptions:
    if request is None:
        return ReadGraphRuntimeOptions()
    request_all_level = request.render.request_all_level
    if request.render.output_file_routing.unsafe_binary_policy == "request_all_allows_unsafe":
        request_all_level = max(request_all_level, 3)
    unknown_tag_level = request.render.unknown_tag_level
    if request.render.include_unknown_tags and not unknown_tag_level:
        unknown_tag_level = 1
    if not request.render.include_unknown_tags:
        unknown_tag_level = 0
    settings = dict(request.render.exiftool_options)
    requested = settings.get("RequestTags", "")
    families = request.render.group_name_families
    structured = settings.get("Struct") or request.render.structured_output
    excluded = [exclusion.raw for exclusion in request.tag_exclusions]
    excluded += settings.get("Exclude", "").split()
    return ReadGraphRuntimeOptions(
        unknown_tag_level=unknown_tag_level,
        request_all_level=request_all_level,
        extract_embedded_level=request.render.extract_embedded_level,
        verbose_level=request.render.verbose_level,
        include_dynamic_unknown_ifd_tags=request.render.include_unknown_tags,
        wanted_tags=wanted_tags(request),
        exiftool_options=(
            *map(_for_readers, request.render.exiftool_options),
            *(
                (f"UserParam:{param.name.lower()}", str(param.value))
                for param in request.user_params
            ),
            *((("Escape", "HTML"),) if escapes_html(request.render) else ()),
            *((("Duplicates", "1"),) if keeps_duplicates(request.render) else ()),
            *(
                (("FastScan", str(request.fast_scan_level)),)
                if request.fast_scan_level is not None
                else ()
            ),
            *((("ScanForXMP", "1"),) if request.render.scan_for_xmp else ()),
            *(
                (("HtmlDump", str(request.render.html_dump_level)),)
                if request.render.html_dump_level
                else ()
            ),
            *((("Binary", "1"),) if request.render.binary_output else ()),
            *((("Struct", "1"),) if structured and structured != "2" else ()),
            *((name, "1") for family, name in _OPTION_OF_FAMILY if family in families),
            *_charset_options(request.render),
            *(
                (("Lang", request.render.language_code),)
                if request.render.language_code != "en"
                else ()
            ),
            *(
                (("ListSep", request.render.list_separator),)
                if request.render.list_separator != ", "
                else ()
            ),
            *((("IgnoreMinorErrors", "1"),) if request.render.ignore_minor_errors else ()),
            ("RequestTags", " ".join([*requested_names(named_tags(request)), requested])),
            ("Sort", sort_option(request)),
            *((("Exclude", " ".join(excluded)),) if excluded else ()),
            *(OPTIONS_FOR_SET_TAGS if sets_tags(request.render) else ()),
        ),
    )


def _with_user_params(
    graph: ReadGraph,
    request: MetadataReadRequest,
    original_path: Path,
) -> ReadGraph:
    params = _user_params_for(request, original_path)
    available_params = sorted(
        (param for param in params if param.value is not None), key=lambda param: param.name
    )
    if not available_params:
        return graph
    user_param_tags = [
        ReadTag(
            name=_user_param_name(param),
            value=param.value,
            provenance=TagProvenance(
                group="UserParam",
                table_name="Image::ExifTool::UserParam",
                tag_id=param.name,
                source=graph.source_file,
                family_0_group="UserParam",
                family_1_group="UserParam",
                family_2_group="Other",
            ),
            schema=None,
        )
        for param in available_params
    ]
    user_param_tags = [
        _behind_tags_of_file(tag, graph) if param.extracted else tag
        for tag, param in zip(user_param_tags, available_params, strict=True)
    ]
    is_composite = (tag.provenance.group == "Composite" for tag in graph.tags)
    at = next((index for index, found in enumerate(is_composite) if found), len(graph.tags))
    return replace(graph, tags=[*graph.tags[:at], *user_param_tags, *graph.tags[at:]])


def _behind_tags_of_file(tag: ReadTag, graph: ReadGraph) -> ReadTag:
    """Name a parameter as the tag that a file has with this name, which is preferred to it."""
    same = [found for found in graph.tags if found.name.lower() == tag.name.lower()]
    if not same:
        return tag
    copies = [found.provenance.duplicate_instance_ordinal or 0 for found in same]
    number = max(copies) + 1
    provenance = replace(
        tag.provenance,
        family_4_instance_group=f"Copy{number}",
        duplicate_instance_ordinal=number,
    )
    return replace(tag, name=same[0].name, provenance=provenance, is_duplicate=True, priority=0)


def _user_params_for(
    request: MetadataReadRequest,
    original_path: Path,
) -> tuple[PublicUserParam, ...]:
    if not request.source_files:
        return request.user_params
    return (*request.user_params, *original_file_user_params(original_path))


def _user_param_name(param: PublicUserParam) -> str:
    name = re.split(r"\^?=", param.raw_argument, maxsplit=1)[0]
    name = re.sub(r"[^-\w]", "", name)
    return upper_first(name)


def source_file(original: Path, request: MetadataReadRequest) -> Path:
    """Return the file to read instead of another one, with the option -srcfile."""
    name = words(original.as_posix())
    first: str | None = None
    for source in request.source_files:
        pattern = words(source.path.as_posix())
        found = name if pattern == "@" else file_name_from_format(pattern, name)
        if found is None:
            continue
        if exists(found):
            return GivenPath(readable(found))
        first = first or found
    return original if first is None else GivenPath(readable(first))


def _with_alternate_files(
    graph: ReadGraph, request: MetadataReadRequest, original: Path
) -> ReadGraph:
    """Read the files of -file1 and so on. Their tags have the groups File1 and so on."""
    found: list[tuple[str, Callable[[], Session]]] = []
    tags = [*graph.tags]
    for alternate in sorted(request.alternate_files, key=lambda file: file.slot):
        known = tags_of_graph(graph, request, original)
        name = other_file_name(words(alternate.path.as_posix()), words(original.as_posix()), known)
        if name is None:
            continue
        try:
            other = graph_for_request(GivenPath(readable(name)), request)
        except OSError:
            warning = TagProvenance("ExifTool", "Image::ExifTool::Extra", "Warning", "derived")
            text = f'Error opening file "{readable(name)}"'
            known.session.warn(words(text))
            tags.append(ReadTag("Warning", text, warning, None))
            continue
        group = f"File{alternate.slot}"
        if other.open_session is not None:
            found.append((group, other.open_session))
        tags += _tags_of_other_file(other, group)
    if found and graph.open_session is not None and user_changes() is not None:
        # only Composite tags of the user can need tags of these files
        sessions = {name: open_session() for name, open_session in found}
        tags[len(graph.tags) : len(graph.tags)] = tags_of_several_files(
            graph.open_session(), sessions
        )
    return replace(graph, tags=tags, alternates=tuple(found))


def tags_of_graph(graph: ReadGraph, request: MetadataReadRequest, original: Path) -> FileTags:
    """Return the tags of a file for conditions and for formats."""
    render = request.render
    options: dict[str, str | int | None] = {
        "ListSep": render.list_separator,
        "MissingTagValue": missing_value(request),
    }
    if render.numeric_output:
        options["PrintConv"] = 0
    if render.binary_output:
        options["Binary"] = 1
    if render.list_item_index is not None:
        options["ListItem"] = render.list_item_index
    params = _user_params_for(request, original)
    tags = tags_for_texts(
        None if graph.open_session is None else graph.open_session(),
        options,
        {param.name: str(param.value) for param in params if param.value is not None},
        {name: open_session() for name, open_session in graph.alternates},
    )
    escape, change = _changes_of_texts(render)
    for source in (tags, *tags.alternates.values()):
        source.escape, source.change_printed = escape, change
    return tags


def _changes_of_texts(
    render: OutputRenderRequest,
) -> tuple[Callable[[str], str] | None, Callable[[str], str] | None]:
    """Return what the options -E and -ex, and the option Filter, make of texts that Perl has."""

    def for_perl(change: Callable[[str], str] | None) -> Callable[[str], str] | None:
        return None if change is None else lambda text: words(change(readable(text)))

    escape: Callable[[str], str] | None = None
    is_escaped_later = render.format == "xml"
    if escapes_html(render) and not is_escaped_later:
        escape = escape_html
    elif render.escape == "XML" and not is_escaped_later:
        escape = escape_xml
    has_filter = render.output_filter is not None and not render.numeric_output
    change = output_filter(render.output_filter or "") if has_filter else None
    return for_perl(escape), for_perl(change)


def _condition_speed(request: MetadataReadRequest) -> int | None:
    """Return the number of an option such as -if4, which is the level of FastScan."""
    numbers = [item.raw_option.removeprefix("-if") for item in request.conditions]
    return int(numbers[0]) if numbers and numbers[0] else None


def _unmet_condition(graph: ReadGraph, request: MetadataReadRequest, original: Path) -> str | None:
    """Return what Perl warns about in a condition that is not met, or ``None`` if all are."""
    if not request.conditions:
        return None
    conditions = [words(condition.expression) for condition in request.conditions]
    return unmet_condition(tags_of_graph(graph, request, original), conditions)


def _tags_of_other_file(graph: ReadGraph, name: str) -> list[ReadTag]:
    return [
        replace(tag, provenance=replace(tag.provenance, family_8_group=name)) for tag in graph.tags
    ]


def found_names(request: MetadataReadRequest) -> list[str]:
    """Return the names of the files that a request is for, also of those in directories."""
    if request.geolocation_only:
        return [path.as_posix() for path in request.paths]
    filters = {
        item.extension.removeprefix(".").upper(): item.mode != "exclude"
        for item in request.extension_filters
    }
    options = CommandOptions()
    command = Command(
        options,
        recursion=2 if request.recurse_dot_directories else int(request.recursive),
        ignored={words(name) for name in request.ignore_directories},
        ignores_hidden="HIDDEN" in request.ignore_directories,
        filters=filters,
        only_filtered=any(item.mode == "include" for item in request.extension_filters),
        reads_compressed=request.render.reads_compressed_files,
    )
    names: list[str] = []
    selection = FileSelection(command, Messages(quietness=2), is_for_reading=True)
    selection.visit([words(path.as_posix()) for path in request.paths], names.append)
    if request.file_order:
        speeds = [order.fast_pass for order in request.file_order if order.fast_pass]
        settings: dict[str, str | int | None] = {
            "FastScan": min(speeds, default=None),
            "PrintConv": 0 if request.render.numeric_output else None,
        }
        names = files_in_order(names, [order.tag for order in request.file_order], settings)
    return [readable(name) for name in names]
