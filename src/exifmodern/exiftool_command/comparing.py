"""The option -diff, which prints how the tags of two files differ.

Source: exiftool, sub GetImageInfo, "print differences if requested".
"""

from __future__ import annotations

lazy from collections.abc import Callable, Iterable, Iterator
lazy from dataclasses import field, replace
lazy from itertools import groupby, takewhile

lazy from exifmodern.exiftool_command.command import Command
lazy from exifmodern.exiftool_command.file_names import file_name_from_format
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import readable, words
lazy from exifmodern.public_api.output_files import OutputFiles
lazy from exifmodern.public_api.reading import read_metadata
lazy from exifmodern.public_api.rendering import describe_tag
lazy from exifmodern.public_api.requests import (
    Diagnostic,
    MetadataReadRecord,
    MetadataReadRequest,
    MetadataReadResult,
    OutputFileRoutingRequest,
    OutputRenderRequest,
)
lazy from exifmodern.public_api.tag_selection import OutputTag
lazy from exifmodern.public_api.text_output import clean_text, html_file_comment
lazy from exifmodern.read_graph_runtime.models import (
    BinaryTagValue,
    StructuredData,
    StructureValue,
    TagValue,
)
lazy from exifmodern.read_graph_runtime.value_text import as_structure, scalar_text, serialized
lazy from exifmodern.write_engine.file_system import exists

_NAME_WIDTH = 32
_GROUP_WIDTH = 15
# from this level of -v on, the names are printed again for the second file
_REPEATS_NAMES = 3
# the level of -s for the shortest output
_VALUES_ONLY = 3


def read_and_compare(
    command: Command, request: MetadataReadRequest, names: list[str]
) -> MetadataReadResult:
    """Read files, and return the differences to other files as their text."""
    is_binary = request.render.binary_output
    render = replace(
        request.render,
        format="text",
        # tags that are missing are needed to know where to stop
        missing_tag_value="",
        allow_duplicate_tags=True,
        include_group_names=True,
        group_name_families=request.render.group_name_families or (1,),
        # their tags are in the order of the groups, also if they were asked for by name
        group_headings=True,
        sorts_by_group=True,
        verbose_level=0,
        output_file_routing=OutputFileRoutingRequest(),
        # with -b, the values are those before their conversion to text, and still told as text
        binary_output=False,
        numeric_output=request.render.numeric_output or is_binary,
        short_output_level=_VALUES_ONLY if is_binary else request.render.short_output_level,
    )
    request = replace(request, render=render)
    result = read_metadata(request, [readable(name) for name in names])
    records: list[MetadataReadRecord] = []
    problems: list[Diagnostic] = []
    for record in result.records:
        file = words(str(record.values["SourceFile"]))
        other = file_name_from_format(command.compares_with or "", names[record.position - 1])
        found = _read_other(request, file, other or "")
        if isinstance(found, MetadataReadRecord):
            comparison = _Comparison(command, render)
            text = comparison.text(record, found, readable(file), readable(other or ""))
            if command.main_format == "html":
                text = html_file_comment(readable(file)) + text
            records.append(replace(record, rendered_text=text, verbose_text=""))
        else:
            details = {"position": record.position}
            problems.append(Diagnostic("file_read_failed", readable(found), {**details}))
    files = _write(command, [names[record.position - 1] for record in records], records)
    return replace(
        result,
        records=tuple(records),
        diagnostics=(*result.diagnostics, *problems),
        output_files=files,
    )


def _read_other(request: MetadataReadRequest, file: str, other: str) -> MetadataReadRecord | str:
    """Read the second file, or return what is wrong with it."""
    if file == other:
        return f"Error: Diffing file with itself - {other}"
    if not exists(other):
        return f"Error: Diff file not found - {other}"
    plain = replace(request, conditions=(), source_files=())
    record = read_metadata(plain, [readable(other)]).records[0]
    error = next((text for text in record.messages if text.startswith("Error: ")), "")
    return words(f"{error} - {readable(other)}") if error else record


def _write(
    command: Command, sources: list[str], records: list[MetadataReadRecord]
) -> OutputFiles | None:
    if not command.text_output:
        return None
    overwrites = command.text_overwrites
    files = OutputFiles(
        command.text_output, replaces=bool(overwrites & 1), appends=bool(overwrites & 2)
    )
    files.write_sources(
        zip(sources, records, strict=True),
        lambda group: "".join(item.rendered_text for item in group).encode(
            "utf-8", "surrogateescape"
        ),
    )
    return files


@dataclass(slots=True)
class _Comparison:
    """Compares the tags of two files, a group at a time."""

    command: Command
    render: OutputRenderRequest
    _lines: list[str] = field(default_factory=list)

    def text(
        self, record: MetadataReadRecord, other: MetadataReadRecord, file: str, other_file: str
    ) -> str:
        """Return all differences."""
        first = _by_group(_until_missing(record.lines))
        second = _by_group(_with_values(other.lines))
        # ExifTool stops at a tag that the second file does not have
        others = _by_group(_until_missing(other.lines))
        parts = [f"======== diff < {file} > {other_file}\n"]
        has_differences = False
        for group in dict.fromkeys([*first, *others]):
            self._lines = []
            same = self._compare(group, first.get(group, []), second.get(group, []))
            parts += [self._heading(group, same), *self._lines]
            has_differences = has_differences or bool(self._lines)
        if not has_differences:
            parts.append("(no metadata differences)\n")
        return "".join(parts)

    @property
    def _names_groups(self) -> bool:
        """Whether each line has its group, which it has unless -g is given."""
        command = self.command
        shows_values = command.is_binary and not command.is_verbose
        return command.group_families is None or command.names_groups or shows_values

    def _heading(self, group: str, same: int) -> str:
        level = self.command.verbosity or 0
        count = f"  ({same} same tag{'' if same == 1 else 's'})"
        text = count if level > 1 or (level and same) else ""
        if self._names_groups:
            return f"   {group:<13}{text}\n" if text else ""
        return f"---- {group} ----{text}\n" if text or self._lines else ""

    def _compare(self, group: str, first: list[OutputTag], second: list[OutputTag]) -> int:
        """Add the differences in a group, and return how many tags are the same."""
        left = [*second]
        same = 0
        for index, tag in enumerate(first):
            later = [item for item in first[index + 1 :] if item.name == tag.name]
            match = _match(tag, later, [item for item in left if item.name == tag.name])
            if match is not None:
                left = [item for item in left if item is not match]
            if match is not None and match.value == tag.value:
                same += 1
                continue
            self._add("<", group, tag)
            if match is not None:
                repeats = (self.command.verbosity or 0) >= _REPEATS_NAMES
                self._add(">", group, match, has_name=repeats)
        for tag in left:
            self._add(">", group, tag)
        return same

    def _add(self, sign: str, group: str, tag: OutputTag, *, has_name: bool = True) -> None:
        level = self.render.short_output_level
        name = describe_tag(tag, {}, self.render) if level < 1 else tag.name
        padding = " " * max(_NAME_WIDTH - len(name), 0) if level < 2 else ""
        label = ""
        if self._names_groups:
            label = f"[{group}]"
            label = f"{label:<{_GROUP_WIDTH}} " if level < 2 else f"{label} "
        if not has_name:
            name, label = " " * len(name), " " * len(label)
        text = _text(tag.value, self.render)
        self._lines.append(f"{sign} {label}{name}{padding}: {clean_text(text, self.render)}\n")


def _text(value: TagValue, render: OutputRenderRequest) -> str:
    """Return a value on one line. With -struct, binary data are text like all else."""
    if not render.structured_output:
        return scalar_text(value, list_separator=render.list_separator)
    value = as_structure(value)
    if isinstance(value, StructureValue):
        return serialized(_with_binary_as_text(value.content))
    if isinstance(value, BinaryTagValue):
        return serialized(_with_binary_as_text(value))
    return scalar_text(value)


def _with_binary_as_text(value: StructuredData) -> StructuredData:
    if isinstance(value, dict):
        return {name: _with_binary_as_text(item) for name, item in value.items()}
    if isinstance(value, list):
        return [_with_binary_as_text(item) for item in value]
    if isinstance(value, BinaryTagValue):
        if value.reported_size is not None:
            return f"Binary data {value.reported_size} bytes"
        return value.data.decode("utf-8", "surrogateescape")
    return value


def _by_group(tags: Iterable[OutputTag]) -> dict[str, list[OutputTag]]:
    """Return the tags by group. They are in the order of the groups already."""
    key: Callable[[OutputTag], str] = _group
    return {group: [*found] for group, found in groupby(tags, key)}


def _with_values(tags: Iterable[OutputTag], *, keeps_missing: bool = False) -> Iterator[OutputTag]:
    """Leave out tags without a value, such as a short list of which -listItem wants more."""
    for tag in tags:
        if not tag.is_forced and (keeps_missing or tag.tag is not None):
            yield tag


def _until_missing(tags: Iterable[OutputTag]) -> Iterator[OutputTag]:
    return takewhile(lambda tag: tag.tag is not None, _with_values(tags, keeps_missing=True))


def _group(tag: OutputTag) -> str:
    return tag.group or ""


def _match(tag: OutputTag, later: list[OutputTag], candidates: list[OutputTag]) -> OutputTag | None:
    """Return the tag of the other file to compare with, if there is one.

    It is not one that is the same as a later tag with this name.
    """
    used: list[OutputTag] = []
    for candidate in candidates:
        if candidate.value == tag.value:
            return candidate
        twin = next(
            (
                item
                for item in later
                if item.value == candidate.value and not any(item is known for known in used)
            ),
            None,
        )
        if twin is None:
            return candidate
        used.append(twin)
    return None
