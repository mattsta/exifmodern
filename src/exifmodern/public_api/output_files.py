"""Write what was read to files, with the options -w and -W.

Source: ../exiftool/exiftool, subs OpenOutputFile and GetImageInfo.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Callable, Iterable, Sequence
lazy from dataclasses import field

lazy from exifmodern.exiftool_command.file_names import (
    FileNumbers,
    TagParts,
    file_name_from_format,
)
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import system_path
lazy from exifmodern.write_engine.file_system import can_append, create_directory, delete, exists

_HAS_CODE = re.compile(r"%[-+]?\d*[.:]?\d*[lun]?[dDfFeEtgsocC]", re.ASCII)
_HAS_TAG_CODE = re.compile(r"%[-+]?\d*[.:]?\d*[lun]?[tgso]", re.ASCII)
_EXTENSION = re.compile(r"\.[^./]*$")


@dataclass(frozen=True, slots=True)
class OpenedFile:
    """An output file. ``appends`` if something stays in it."""

    name: str
    appends: bool


@dataclass(slots=True)
class OutputFiles:
    """The output files of a command, whose names come from a format or an extension."""

    pattern: str
    # replace files that are there, or add to them. With both, replace only old files.
    replaces: bool = False
    appends: bool = False
    # each tag has a file of its own
    is_by_tag: bool = False
    # the pattern is the name of a file, even if it has no codes, and not an extension
    is_whole_name: bool = False
    # whether to note which directories were made
    is_verbose: bool = False
    created: dict[str, None] = field(default_factory=dict)
    appended: dict[str, None] = field(default_factory=dict)
    new_directories: int = 0
    # how many files could not be opened, and how many sources have no output because of that
    failures: int = 0
    skipped: int = 0
    # the sources that could not be read, with the reason
    unread: dict[str, str] = field(default_factory=dict)
    messages: list[str] = field(default_factory=list)
    # what -v tells
    notes: list[str] = field(default_factory=list)
    _numbers: FileNumbers = field(default_factory=FileNumbers)

    def __post_init__(self) -> None:
        if self.is_by_tag and self.appends and not _HAS_TAG_CODE.search(self.pattern):
            # the tags of a file all go to one output file
            self.is_by_tag, self.is_whole_name = False, True
        elif not (self.is_by_tag or self.is_whole_name or re.search(r"[.%]", self.pattern)):
            self.pattern = f".{self.pattern}"
        self.is_whole_name |= self.is_by_tag or _HAS_CODE.search(self.pattern) is not None

    def next_source(self, source: str) -> None:
        """Take note of another file that is read, for the codes %c and %C."""
        self._numbers.count(source)

    def open(self, source: str, tag: TagParts | None = None) -> OpenedFile | None:
        """Choose the file for a source, or for one of its tags, or return ``None``."""
        if self.is_whole_name:
            formatted = file_name_from_format(self.pattern, source, tag)
            assert formatted is not None
            name = self._numbers.unused_name(formatted)
            problem = create_directory(name)
            if problem:
                self.messages.append(problem)
            self.new_directories += problem == ""
            if problem == "" and self.is_verbose:
                self.notes.append(f"Created directory {name.rpartition('/')[0]}")
        else:
            name = _EXTENSION.sub("", source) + self.pattern
        if not exists(name, for_writing=True):
            return OpenedFile(name, appends=False)
        if not (self.replaces or self.appends):
            self._fail(f"Output file {name} already exists for {source}")
            return None
        is_ours = name in self.created or name in self.appended
        return OpenedFile(name, appends=self.appends and (is_ours or not self.replaces))

    def _fail(self, message: str) -> None:
        self.messages.append(message)
        self.failures += 1

    def can_write(self, file: OpenedFile) -> bool:
        """Whether a file can be written. A new one is there after this, and it is empty."""
        result = can_append(file.name)
        if not result:
            self._fail_to_open(file)
        return result

    def _fail_to_open(self, file: OpenedFile) -> None:
        self._fail(f"Error {'appending to' if file.appends else 'creating'} {file.name}")

    def write(self, file: OpenedFile, data: bytes, *, keeps_empty: bool = False) -> bool:
        """Write a file, and return whether that worked. An empty one is only kept for a tag."""
        try:
            with system_path(file.name).open("ab" if file.appends else "wb") as opened:
                opened.write(data)
        except OSError:
            self._fail_to_open(file)
            return False
        if not file.appends:
            if data or keeps_empty:
                self.created[file.name] = None
            else:
                delete(file.name)
        elif file.name not in self.created:
            self.appended[file.name] = None
        return True

    def write_sources[Record](
        self,
        records: Iterable[tuple[str, Record]],
        render: Callable[[Sequence[Record]], bytes],
        has_output: Callable[[Record], bool] = lambda _record: True,
        problem_of: Callable[[Record], str] = lambda _record: "",
    ) -> None:
        """Write a file for each record, or for several if they have the same output file.

        ExifTool deletes a new file again if the first record has no output, and then the next one
        is the first. ``problem_of`` returns why a source could not be read. It has no output file
        then.
        """
        collected: dict[str, tuple[OpenedFile, list[Record]]] = {}
        for source, record in records:
            self.next_source(source)
            file = self.open(source)
            if file is None:
                self.skipped += 1
                continue
            if problem := problem_of(record):
                self.unread[source] = problem
                self.failures += 1
                self.skipped += 1
                continue
            if not self.appends:
                self.skipped += not self.write(file, render([record]))
            elif file.name in collected:
                collected[file.name][1].append(record)
            elif file.appends or has_output(record):
                collected[file.name] = file, [record]
            else:
                self.skipped += not self.write(file, b"")
        for file, group in collected.values():
            if not self.write(file, render(group)):
                # ExifTool tries it again for each record
                self.skipped += len(group)
                for _ in group[1:]:
                    self._fail(self.messages[-1])
