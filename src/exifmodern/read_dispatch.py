"""Read a file with the reader for its type.

``table_engine`` knows the types, tries their readers in ExifTool's order, and tells why a file
cannot be read.
"""

from __future__ import annotations

lazy import time
lazy from collections.abc import Callable
lazy from dataclasses import replace
lazy from io import BytesIO
lazy from pathlib import Path

lazy from exifmodern.perl_text import standard_input
lazy from exifmodern.read_graph_runtime.exif_tags import (
    PrintedText,
    read_closed_file,
    read_directory,
    read_whole_file,
)
lazy from exifmodern.read_graph_runtime.file_system import (
    file_system_tags,
    tell_file_system_tags,
)
lazy from exifmodern.read_graph_runtime.models import (
    ReadGraph,
    ReadGraphRuntimeOptions,
    ReadTag,
    reset_dispatch_read_graph_runtime_options,
    set_dispatch_read_graph_runtime_options,
)
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.values import FileContent
lazy from exifmodern.table_engine.verbose import VerboseOutput

# the name that ExifTool shows for an option's value which stands for a file
INLINE_NAME = " "
_EMPTY_JSON = b"{}"


def build_inline_read_graph(options: ReadGraphRuntimeOptions) -> ReadGraph:
    """Return the tags that options give without a file. ExifTool reads empty JSON data then."""
    printed = PrintedText(file_name=INLINE_NAME)
    tags, open_session = read_whole_file([], _EMPTY_JSON, "", options, printed)
    return _finished_graph(INLINE_NAME, tags, open_session, printed)


def build_dispatched_read_graph(
    path: Path,
    *,
    display_path: str | None = None,
    runtime_options: ReadGraphRuntimeOptions | None = None,
) -> ReadGraph:
    """Return the tags of a file. ``display_path`` is what they call it."""
    name = path.as_posix() if display_path is None else display_path
    options = ReadGraphRuntimeOptions() if runtime_options is None else runtime_options
    verbose = VerboseOutput(options.verbose_level) if options.verbose_level else None
    printed = PrintedText(verbose, file_name=name)
    token = set_dispatch_read_graph_runtime_options(options)
    try:
        tags, open_session = _read_path(path, name, options, printed)
    finally:
        reset_dispatch_read_graph_runtime_options(token)
    graph = _finished_graph(name, tags, open_session, printed)
    if not printed.lines:
        return graph
    data = "\n".join(printed.lines).encode("latin-1", "replace")
    lines = data.decode("utf-8", "surrogateescape").split("\n")
    return replace(graph, printed_lines=tuple(lines))


def _read_path(
    path: Path, name: str, options: ReadGraphRuntimeOptions, printed: PrintedText
) -> tuple[list[ReadTag], Callable[[], Session]]:
    """Read a file, a directory, or standard input with the name ``-``."""
    is_stream = name == "-"
    system_path = _STANDARD_INPUT if is_stream else path
    about_mac_tags = None if printed.verbose is None else VerboseOutput(printed.verbose.level)
    tags = file_system_tags(system_path, name, verbose=about_mac_tags)
    if is_stream:
        tags = [tag for tag in tags if tag.name not in {"FileName", "Directory"}]

    def tell() -> None:
        if printed.verbose is not None:
            tell_file_system_tags(printed.verbose, system_path, tags)
            if about_mac_tags is not None:
                printed.verbose.append(about_mac_tags)

    if path.is_dir() and not is_stream:
        tell()
        return read_directory(tags, options, printed)
    try:
        opened = BytesIO(standard_input().read()) if is_stream else path.open("rb")
    except PermissionError:
        # ExifTool only tells its name then
        tags = [tag for tag in tags if tag.name in _TAGS_OF_CLOSED_FILE]
        tell()
        return read_closed_file(tags, options, printed)
    with opened:
        # a pipe, as in "exifmodern <(curl ...)", can only be read once from its start
        content = opened if opened.seekable() else BytesIO(opened.read())
        tell()
        file_name = "" if is_stream else path.name
        return read_whole_file(tags, FileContent(content), file_name, options, printed)


_TAGS_OF_CLOSED_FILE = frozenset(
    {"ExifToolVersion", "FileName", "BaseName", "Directory", "FilePath"}
)
_STANDARD_INPUT = Path("/dev/stdin")


def _finished_graph(
    name: str, tags: list[ReadTag], open_session: Callable[[], Session], printed: PrintedText
) -> ReadGraph:
    text = "" if printed.verbose is None else printed.verbose.text
    return ReadGraph(
        schema_version=1,
        generated_at_epoch=int(time.time()),
        source_file=name,
        tags=tags,
        diagnostics=[],
        verbose_text=text.encode("latin-1", "replace").decode("utf-8", "surrogateescape")
        + printed.page,
        is_finished=True,
        open_session=open_session,
    )
