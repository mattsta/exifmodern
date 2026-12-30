"""Find the files that a command is for, and those that conditions choose.

Source: exiftool, subs ProcessFiles, ScanDir and AcceptFile, and the parts of the main loop and of
sub GetImageInfo for -fileOrder and -if.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Callable, Mapping, Sequence
lazy from dataclasses import field

lazy from exifmodern.exiftool_command.command import Command
lazy from exifmodern.exiftool_command.messages import Messages
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import system_path, words
lazy from exifmodern.read_graph_runtime.file_tags import (
    FileTags,
    FoundValue,
    SourceFileError,
    read_file_tags,
    requested_tags,
    structure_text,
)
lazy from exifmodern.table_engine.file_types import is_supported_name
lazy from exifmodern.table_engine.session import OptionValue
lazy from exifmodern.table_engine.tag_shortcuts import expand_shortcuts
lazy from exifmodern.write_engine.file_system import exists, is_directory
lazy from exifmodern.write_engine.files import can_write, type_of_name
lazy from exifmodern.write_engine.tag_text import TagText

_NUMBER = re.compile(r"[+-]?(?=\d|\.\d)\d*(\.\d*)?([Ee]([+-]?\d+))?", re.ASCII)
_LAST = "~"
_PLACEHOLDERS = {"DIR": "directory", "FILE": "file"}


@dataclass(slots=True)
class FileSelection:
    """The files of a command."""

    command: Command
    messages: Messages
    # the type of the files to take from directories, or "" for all that can be written
    wanted_type: str = ""
    # take all files that can be read
    is_for_reading: bool = False
    # whether more than one file may be meant
    is_several: bool = False
    has_valid_file: bool = False
    is_filtered: bool = False
    directories: int = 0
    # what conditions called for the last file, of End and EndDir, and what follows from it
    called: set[str] = field(default_factory=set)
    has_ended: bool = False
    closed: set[str] = field(default_factory=set)

    def forget(self) -> None:
        """Begin again: the files were only looked at."""
        self.directories = 0
        self.is_several = self.has_valid_file = self.is_filtered = False
        self.has_ended = False
        self.closed.clear()

    def visit(self, names: list[str], take: Callable[[str], None]) -> None:
        """Call a function for each file, also for those in directories."""
        command = self.command
        for name in names:
            if is_directory(name) and not command.treats_directory_as_file:
                self.is_several = self.has_valid_file = True
                self._scan(name, take, set())
            elif command.filters and not self._accepts(name):
                if exists(name):
                    self.is_filtered = True
                    if command.is_verbose:
                        self.messages.say(f"-------- {name} (wrong extension)")
                else:
                    self.messages.fail(f"Error: File not found - {name}")
                    tell_of_placeholder(self.messages, name)
            else:
                self.has_valid_file = True
                directory = name.rpartition("/")[0]
                if directory in self.closed:
                    continue
                take(name)
                if self._ends(name, name):
                    self.closed.add(directory)
            if self.has_ended:
                break

    def _scan(
        self, directory: str, take: Callable[[str], None], visited: set[tuple[int, int]]
    ) -> None:
        """Take the files of a directory. ``visited`` are those before, by device and number."""
        command = self.command
        try:
            status = system_path(directory).stat()
        except OSError:
            status = None
        if status is not None and status.st_ino:
            identity = (status.st_dev, status.st_ino)
            if identity in visited:
                # the empty line after it is ExifTool's
                self.messages.warn_unless_unwanted(f"Skipping directory cycle - {directory}\n")
                return
            visited.add(identity)
        if directory in command.ignored:
            return
        try:
            names = [words(path.name) for path in system_path(directory).iterdir()]
        except OSError:
            self.messages.warn(f"Error opening directory {directory}")
            return
        directory = directory if directory.endswith("/") else f"{directory}/"
        for name in names:
            path = directory + name
            if is_directory(path):
                if self._enters(name, path):
                    self._scan(path, take, visited)
                    if self.has_ended:
                        break
                continue
            if directory.removesuffix("/") in self.closed:
                continue
            if command.ignores_hidden and name.startswith("."):
                continue
            accepted = self._accepts(name) if command.filters else None
            if accepted == 0:
                continue
            if accepted == 1 or self._is_wanted(name):
                take(path)
                if self._ends(name, path):
                    self.closed.add(directory.removesuffix("/"))
                if self.has_ended:
                    break
        self.directories += 1

    def _ends(self, name: str, path: str) -> bool:
        """Do what conditions called for a file. Return whether its directory is finished."""
        called, self.called = self.called, set()
        if "End" in called:
            self.messages.warn(f"End called - {name}")
            self.has_ended = True
            if name != path:
                return False
        if "EndDir" in called:
            self.messages.warn(f"EndDir called - {path}")
        return "EndDir" in called

    def _enters(self, name: str, path: str) -> bool:
        command = self.command
        if not command.recursion or (name.startswith(".") and command.recursion == 1):
            return False
        is_link = "SYMLINKS" in command.ignored and _is_link(path)
        return name not in command.ignored and not is_link

    def _is_wanted(self, name: str) -> bool:
        if self.is_for_reading:
            is_compressed = name.lower().endswith((".gz", ".bz2"))
            return is_supported_name(name) or (self.command.reads_compressed and is_compressed)
        if self.wanted_type:
            return type_of_name(name) == self.wanted_type
        return can_write(name)

    def _accepts(self, name: str) -> int:
        """Return 0 to refuse a file, 1 if its extension was asked for, and 2 if not."""
        filters = self.command.filters
        extension = name.rpartition(".")[2].upper() if "." in name else ""
        for known in (extension, "*"):
            if known in filters:
                return int(filters[known])
        return 0 if self.command.only_filtered else 2


def files_in_order(
    names: list[str], order: Sequence[str], options: Mapping[str, OptionValue]
) -> list[str]:
    """Sort files by the values of tags, and those with the same values by name.

    A tag after a minus sign sorts in the opposite direction.
    """
    tags = [tag.removeprefix("-") for tag in order]
    keys: dict[str, list[tuple[bool, float, str]]] = {
        name: [_sort_key(value) for value in _values(name, tags, options)] for name in names
    }
    ordered = sorted(names)
    for index in range(len(order) - 1, -1, -1):
        is_reversed = order[index].startswith("-")
        ordered.sort(key=lambda name: keys[name][index], reverse=is_reversed)
    return ordered


def _is_link(path: str) -> bool:
    return system_path(path).is_symlink()


def _values(name: str, tags: list[str], options: Mapping[str, OptionValue]) -> list[str]:
    try:
        found = read_file_tags(name, {**options, "RequestTags": requested_tags(tags)})
    except SourceFileError:
        return [_LAST] * len(tags)
    values: list[str] = []
    for tag in tags:
        keys = found.find([tag], with_duplicates=False)
        value = (
            found.value(keys[0], "ValueConv" if tag.endswith("#") else "PrintConv")
            if keys
            else None
        )
        values.append(_LAST if value is None else _text(value))
    return values


def _text(value: FoundValue) -> str:
    if isinstance(value, bytes):
        return value.decode("latin-1")
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return ", ".join(map(str, value))
    return value if isinstance(value, str) else structure_text(value)


def _sort_key(value: str) -> tuple[bool, float, str]:
    """Numbers come first, and those inside text count by their value."""
    if _NUMBER.fullmatch(value):
        return False, float(value), ""
    return True, 0, re.sub(r"\d+", lambda number: number[0].rjust(12, "0"), value)


def tell_of_placeholder(messages: Messages, name: str) -> None:
    """Help those who type a word from the documentation. Source: sub FileNotFound."""
    if kind := _PLACEHOLDERS.get(name):
        messages.warn(f'You were meant to enter any valid {kind} name, not "{name}" literally.')


def meets_conditions(
    command: Command, selection: FileSelection, name: str, source: str | bytes, prepare: Prepare
) -> bool:
    """Whether a file is one of those that -if chooses."""
    if command.fails_condition:
        return False
    options = dict(command.options.values)
    if command.condition_speed is not None:
        options["FastScan"] = command.condition_speed
    known = str(options.get("RequestTags") or "")
    wanted = requested_tags(expand_shortcuts([*command.requested, *command.tags]))
    options["RequestTags"] = f"{known} {wanted}".strip()
    try:
        tags = read_file_tags(source, options)
    except SourceFileError:
        # the tags of the file are missing, and that is all
        tags = read_file_tags(b"", options)
        tags.session.tags.clear()
    prepare(tags)
    problem = unmet_condition(tags, command.conditions)
    selection.called |= tags.session.called_ends
    if problem and command.is_verbose:
        selection.messages.warn(f"Condition: {problem} - {name}")
    return problem is None


def unmet_condition(tags: FileTags, conditions: Sequence[str]) -> str | None:
    """Return what Perl warns about in the first condition that is not met, or an empty text.

    A condition with a warning counts as not met. Without any of these, return ``None``.
    """
    ignores_missing = tags.session.has_option("IgnoreMinorErrors")
    text = TagText(tags, tags.keys, lambda problem: None, ignores_missing=ignores_missing)
    for condition in conditions:
        is_met, warning = text.is_true(condition)
        if warning or not is_met:
            return warning
    return None


type Prepare = Callable[[FileTags], None]
