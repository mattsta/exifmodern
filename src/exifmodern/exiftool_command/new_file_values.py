"""Set the new values of a command: those for all files, and those that depend on the file.

Source: exiftool, the part of the main loop that validates tags to write, and subs DoSetFromFile,
SlurpFile and a part of SetImageInfo.
"""

from __future__ import annotations

lazy import os
lazy import re
lazy from collections.abc import Callable
lazy from dataclasses import field

lazy from exifmodern.exiftool_command.command import (
    Command,
    CopyList,
    FileValues,
    ImportedValue,
    SavePoint,
)
lazy from exifmodern.exiftool_command.file_names import file_name_from_format
lazy from exifmodern.exiftool_command.messages import Messages
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import system_name, system_path, words
lazy from exifmodern.read_graph_runtime.file_tags import (
    FileTags,
    FoundValue,
    tags_from_values,
)
lazy from exifmodern.table_engine.charsets import recode_text
lazy from exifmodern.table_engine.escaping import unescape_html, unescape_xml
lazy from exifmodern.write_engine.conversions import NewItem
lazy from exifmodern.write_engine.copied_tags import CopySettings, copy_from_file, copy_tags
lazy from exifmodern.write_engine.file_system import exists
lazy from exifmodern.write_engine.new_values import NewValues, SetOptions
lazy from exifmodern.write_engine.tag_names import is_writable_name

_MINUS_AT_END = re.compile(r"([-+]|\xe2\x88\x92)$")
_COPY = re.compile(r"(All)?TagsFromFile", re.IGNORECASE)
_ALTERNATE_GROUP = re.compile(r"\bfile\d+:", re.IGNORECASE)
# These would rename files or make links. ExifTool forgets that a name can end with "#".
_FILE_ENTRY = re.compile(
    r"(?<![-\w])(SourceFile|Directory|FileName|SymLink|HardLink)#?$", re.IGNORECASE | re.ASCII
)
_ESCAPES = {
    **{"a": "\a", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"},
    **{"0": "\0", "\\": "\\"},
}


@dataclass(frozen=True, slots=True)
class CopyFrom:
    """A step for each file: copy tags from another one, whose name may depend on the file."""

    file: str


@dataclass(frozen=True, slots=True)
class ValueFrom:
    """A step for each file: set a tag to the content of a file with a name for each."""

    tag: str
    file: str
    options: SetOptions


@dataclass(frozen=True, slots=True)
class Imported:
    """A step for each file: set what a CSV or JSON file has for it."""


type Step = CopyFrom | ValueFrom | Imported


class CommandError(Exception):
    """The command ends here. What there is to say was said."""


@dataclass(slots=True)
class FileProblem(Exception):
    """A file is not written, and the message was printed."""

    counts: bool = True


type Prepare = Callable[[FileTags], None]


@dataclass(slots=True)
class CommandValues:
    """The new values of a command."""

    command: Command
    messages: Messages
    values: NewValues
    prepare: Prepare
    # reads a file whose name may be "-" for standard input
    source: Callable[[str], str | bytes]
    # how many times something was set that a file can have
    count: int = 0
    # what is done for each file
    steps: list[Step] = field(default_factory=list)
    needs_save: bool = True
    _copied: dict[str, int] = field(default_factory=dict)

    def _say_all(self) -> None:
        """Print what -v tells of the values that were set."""
        for text in self.values.messages:
            self.messages.tell(text)
        self.values.messages.clear()

    # --- for all files -----------------------------------------------------------------

    def set_all(self) -> None:
        """Set the values that do not depend on the file. Raises ``CommandError``."""
        saves = 0
        if self.command.usual_geotime and self.command.is_verbose:
            self.messages.say(f'Using default "-{self.command.usual_geotime}"')
        for assignment in self.command.assignments:
            if isinstance(assignment, SavePoint):
                saves = self.values.save()
                self.needs_save = False
                if assignment.number == self.command.import_save:
                    self.steps.append(Imported())
                continue
            tag, equals, value = assignment.partition("=")
            if equals:
                self._assign(tag, value, saves)
        for tag in self.command.exclusions:
            done = self.values.set(tag, None, SetOptions(replace=2))
            if done.message:
                self.messages.print_error(f"{done.message}\n")
            self.needs_save = True
        self._say_all()

    def _assign(self, tag: str, text: str, saves: int) -> None:
        # what $1 and $2 are in Perl after each step, because some conversions use them
        last_match = (tag, text)
        tag, count = re.subn(r"\ball\b", "*", tag, flags=re.IGNORECASE)
        value: str | None = text
        if not text:
            mark = re.search(r"\^([-+]*)$", tag)
            value = None if mark is None else ""
            tag = tag if mark is None else tag[: mark.start()] + mark[1]
            last_match = last_match if mark is None else (mark[1], "")
        if _COPY.fullmatch(tag):
            self._copy_for_all(value)
            return
        protected = 0 if "?" in tag or "*" in tag else 1
        if count or not protected:
            last_match = ("", "")
        if tag.endswith("<") and value is not None:
            tag = tag[:-1]
            if file_name_from_format(value) is None:
                self._take_value_step(tag, value, protected, saves)
                return
            content = self._content(value)
            if content is None:
                return
            value = content
        elif tag.endswith("<"):
            tag = tag[:-1]
        adds = deletes = False
        if sign := _MINUS_AT_END.search(tag):
            tag, last_match = tag[: sign.start()], (sign[1], "")
            adds, deletes = sign[1] == "+", sign[1] != "+"
            if sign[1] == "-" and value is None:
                value = ""
        if self.command.escapes_c and value is not None:
            value = _without_escapes(value)
        options = SetOptions(
            adds=adds, deletes=deletes, protected=protected, shift=0, earlier_match=last_match
        )
        done = self.values.set(tag, self._unescaped(value), options)
        self._say_all()
        self.needs_save = True
        self.count += bool(done.count)
        if done.message:
            self.messages.warn_unless_unwanted(done.message)

    def _unescaped(self, value: str | None) -> str | None:
        """Undo -E and -ex. Source: sub Sanitize."""
        escape = self.command.options.get("Escape")
        if value is None or not escape or "&" not in value:
            return value
        if escape == "XML":
            return unescape_xml(value)
        return unescape_html(value, str(self.command.options.get("Charset") or "UTF8"))

    def _content(self, name: str) -> str | None:
        try:
            with system_path(name).open("rb") as file:
                return file.read().decode("latin-1")
        except IsADirectoryError:
            # Perl can open a folder, and only fails to read it
            self.messages.warn(f"Error reading {name}")
            return None
        except OSError:
            self.messages.warn(f"Error opening file {name}")
            return None

    def _take_value_step(self, tag: str, file: str, protected: int, saves: int) -> None:
        """Take note of a tag whose value is in a file with a name for each file."""
        adds = deletes = False
        if sign := _MINUS_AT_END.search(tag):
            tag = tag[: sign.start()]
            adds, deletes = sign[1] == "+", sign[1] != "+"
        can_be_written = is_writable_name(tag.rpartition(":")[2])
        if can_be_written:
            options = SetOptions(
                adds=adds, deletes=deletes, protected=protected, shift=0, protect_saved=saves
            )
            self.steps.append(ValueFrom(tag, file, options))
            self.count += 1
        else:
            problem = "does not exist" if can_be_written is None else "is not writable"
            self.messages.warn(f"Tag '{tag}' {problem}")

    def _copy_for_all(self, name: str | None) -> None:
        if name is None:
            self.messages.fail("Need file name for -tagsFromFile")
            raise CommandError
        self.count += 1
        copies = self.command.copies[name]
        needs_others = any(_ALTERNATE_GROUP.search(request) for request in copies.requests)
        if name == "@" or file_name_from_format(name) is None or needs_others:
            self.steps.append(CopyFrom(name))
            return
        if not (exists(name) or name == "-"):
            self.messages.fail(f"File '{name}' does not exist for -tagsFromFile option")
            raise CommandError
        self._copy(name, self._copies(name, self._copied))
        self.needs_save = True

    def _copies(self, name: str, used: dict[str, int]) -> CopyList:
        """Return the tags for a file, in turn if it was named several times."""
        earlier = self.command.earlier_copies.get(name, [])
        index = used.get(name, 0)
        if earlier:
            used[name] = index + 1
        return earlier[index] if index < len(earlier) else self.command.copies[name]

    def _copy(self, name: str, copies: CopyList) -> None:
        """Copy tags from a file. Source: sub DoSetFromFile."""
        if self.command.is_verbose:
            self.messages.say(f"Setting new values from {name}")
        settings = CopySettings(replaces=copies.replaces, protect_saved=copies.protect_saved)
        done = copy_from_file(
            self.values, self.source(name), copies.requests, settings, self.prepare
        )
        self._say_all()
        shown = done.warnings if self.command.options.is_on("Duplicates") else done.warnings[:1]
        if done.error:
            shown = [] if self.messages.is_unwanted(done.error) else [done.error]
        for warning in shown:
            self.messages.warn(f"Warning: {warning} - {name}")
        if not done.names:
            self.messages.warn_unless_unwanted(f"No writable tags set from {name}")

    # --- for one file ------------------------------------------------------------------

    def copy_all_from(self, name: str, tags: list[str]) -> None:
        """Set what a new file of another type can have from the old one."""
        self._copy(name, CopyList(requests=tags))

    def set_for(self, name: str, original: str, more_tags: list[str] | None) -> None:
        """Set the values for a file. ``more_tags`` are copied from the file itself, too."""
        used: dict[str, int] = {}
        for step in self.steps:
            match step:
                case CopyFrom():
                    source = original
                    earlier = self.command.earlier_copies.get(step.file, [])
                    is_last = used.get(step.file, 0) >= len(earlier)
                    copies = self._copies(step.file, used)
                    if step.file != "@":
                        source = file_name_from_format(step.file, original) or ""
                    elif more_tags is not None and is_last:
                        copies = CopyList(copies.protect_saved, copies.replaces, more_tags)
                    self._copy(source, copies)
                case ValueFrom():
                    self._set_from_file(step, original)
                case Imported():
                    self._set_imported(name)
            self._say_all()

    def _set_from_file(self, step: ValueFrom, original: str) -> None:
        file = file_name_from_format(step.file, original)
        content = None if file is None else self._content(file)
        is_set = False
        if content is not None:
            if self.command.is_verbose:
                self.messages.say(f"Reading {step.tag} from {file}")
            done = self.values.set(step.tag, self._unescaped(content), step.options)
            is_set = bool(done.count)
            if done.message:
                self.messages.warn(done.message)
        if not is_set:
            protect = step.options.protect_saved
            done = self.values.set(step.tag, None, SetOptions(replace=2, protect_saved=protect))
            if done.message:
                self.messages.print_error(f"{done.message}\n")

    # --- CSV and JSON ------------------------------------------------------------------

    def _entries(self, name: str) -> list[FileValues]:
        """Return what the database has for all files, and for this one."""
        database = self.command.database
        shown = name
        if self.command.options.get("CharsetFileName"):
            target = str(self.command.options.get("Charset") or "UTF8")
            shown = recode_text(name, "UTF8", target, "MM")
        absolute = absolute_name(shown)
        own = next(
            (
                database[known]
                for known in (shown, absolute, shown.lower(), absolute.lower())
                if known in database
            ),
            None,
        )
        found = [database["*"]] if "*" in database else []
        return found if own is None else [*found, own]

    def _set_imported(self, name: str) -> None:
        """Set the values that a CSV or JSON file has for a file."""
        command, messages = self.command, self.messages
        entries = self._entries(name)
        charset = self.values.session.options.get("Charset")
        if command.import_kind == "JSON":
            self.values.session.options["Charset"] = "UTF8"
        printed: dict[str, FoundValue] = {}
        unconverted: dict[str, FoundValue] = {}
        for entry in entries:
            if command.is_verbose:
                messages.say(f"Setting new values from {command.import_kind} database")
                if command.tags:
                    messages.say(f"Including tags: {' '.join(command.tags)}")
                if command.import_exclusions:
                    messages.say(f"Excluding tags: {' '.join(command.import_exclusions)}")
            for tag, value in entry.items():
                if _FILE_ENTRY.search(tag):
                    continue
                if command.tags:
                    chosen = unconverted if tag.endswith("#") else printed
                    if (found := _found_value(value)) is not None:
                        chosen[tag.removesuffix("#")] = found
                elif not self._is_excluded(tag):
                    self._set_entry(tag, value)
        if command.tags:
            self._copy_entries(printed, unconverted)
        if charset is None:
            self.values.session.options.pop("Charset", None)
        else:
            self.values.session.options["Charset"] = charset
        if not entries:
            messages.warn(f"No SourceFile '{name}' in imported {command.import_kind} database")
            absolute = absolute_name(name)
            if absolute != name:
                messages.warn(f"(full path: '{absolute}')")
            raise FileProblem(counts=False)

    def _set_entry(self, tag: str, value: ImportedValue) -> None:
        adds = self.command.adds_imports
        options = SetOptions(
            protected=1, adds=adds, adds_if_list=adds, protect_saved=self.command.import_save
        )
        done = self.values.set(tag, _new_value(value), options)
        if done.message and self.command.is_verbose:
            self.messages.warn(done.message)

    def _is_excluded(self, tag: str) -> bool:
        """Whether a tag is not wanted. A "#" in its name has to be in both names."""
        *groups, name = tag.split(":")
        for excluded in self.command.import_exclusions:
            text = re.sub(r"[^-\w:#?*]", "", excluded, flags=re.ASCII)
            text = re.sub(r"(^|:)(all:)+", r"\1", text, flags=re.IGNORECASE)
            text = re.sub(r"(^|:)all(#?)$", r"\1*\2", text, flags=re.IGNORECASE)
            *wanted, pattern = text.replace("?", ".").replace("*", ".*").split(":")
            if _matches(pattern, name) and all(
                any(_matches(part, own) for own in groups) for part in wanted
            ):
                return True
        return False

    def _copy_entries(
        self, printed: dict[str, FoundValue], unconverted: dict[str, FoundValue]
    ) -> None:
        """Set only the tags that were named, which may also change them."""
        requests = [*self.command.tags, *(f"-{tag}" for tag in self.command.import_exclusions)]
        adds = self.command.adds_imports
        for entries in (printed, unconverted):
            if not entries:
                continue
            settings = CopySettings(
                form="ValueConv" if entries is unconverted else None,
                replaces=False,
                adds_if_list=adds,
            )
            copy_tags(self.values, tags_from_values(entries), requests, settings)


def _matches(pattern: str, name: str) -> bool:
    return re.fullmatch(pattern, name, re.IGNORECASE) is not None


def absolute_name(name: str) -> str:
    return words(os.path.realpath(system_name(name)))


def _new_value(value: ImportedValue) -> NewItem | None:
    if isinstance(value, dict):
        fields = {name: _new_value(item) for name, item in value.items()}
        return {name: item for name, item in fields.items() if item is not None}
    if isinstance(value, list):
        return [item for part in value if (item := _new_value(part)) is not None]
    return value


def _found_value(value: ImportedValue) -> FoundValue | None:
    if isinstance(value, dict):
        fields = {name: _found_value(item) for name, item in value.items()}
        return {name: item for name, item in fields.items() if item is not None}
    if isinstance(value, list):
        return [item for part in value if (item := _found_value(part)) is not None]
    return value


def _without_escapes(text: str) -> str:
    return re.sub(
        r"\\(x([0-9a-fA-F]{2})|.)",
        lambda part: chr(int(part[2], 16)) if part[2] else _ESCAPES.get(part[1], part[1]),
        text,
        flags=re.DOTALL,
    )
