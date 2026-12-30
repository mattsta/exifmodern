"""Carry out a command that writes files.

Source: exiftool, the end of the main loop, and subs GetImageInfo, SetImageInfo and DoHardLink.
"""

from __future__ import annotations

lazy import re
lazy import shutil
lazy import sys
lazy from collections import Counter
lazy from dataclasses import field
lazy from typing import BinaryIO

lazy from exifmodern.exiftool_command.command import Command, unsuitable_format
lazy from exifmodern.exiftool_command.file_names import (
    FileNumbers,
    file_name_from_format,
    other_file_name,
)
lazy from exifmodern.exiftool_command.file_selection import (
    FileSelection,
    files_in_order,
    meets_conditions,
    tell_of_placeholder,
)
lazy from exifmodern.exiftool_command.interruptions import uninterrupted
lazy from exifmodern.exiftool_command.messages import Messages
lazy from exifmodern.exiftool_command.new_file_values import (
    CommandError,
    CommandValues,
    FileProblem,
    absolute_name,
)
lazy from exifmodern.exiftool_command.progress import FileLists, Outcome, Progress
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import standard_input, system_path
lazy from exifmodern.public_api.output_files import OpenedFile, OutputFiles
lazy from exifmodern.read_graph_runtime.file_tags import FileTags, SourceFileError, read_file_tags
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import user_changes
lazy from exifmodern.write_engine.file_system import (
    copy_attributes,
    delete,
    exists,
    file_times,
    is_directory,
    is_same_file,
    new_file_name,
    open_file,
    rename,
    set_file_name,
    set_file_times,
    set_modify_date,
    set_system_tags,
)
lazy from exifmodern.write_engine.files import (
    can_write,
    is_creatable_name,
    new_writer,
    type_of_name,
)
lazy from exifmodern.write_engine.new_values import NewValues
lazy from exifmodern.write_engine.whole_file import Written, write_whole_file
lazy from exifmodern.write_engine.writer import Writer

_STANDARD_OUTPUT = re.compile(r"-(\.\w+)?")
_EVERYTHING = re.compile(r"(\*:)?\*")
_BLOCK = 1 << 16
# how often there was a warning
_COUNT = re.compile(r" \[x\d+\]$")
# metadata that is all there is in files of a type
_FORCED_COPIES = {"ICC": "ICC_Profile", "VRD": "CanonVRD", "DR4": "CanonDR4"}


@dataclass(slots=True)
class Counts:
    """How many files were dealt with, and how."""

    created: int = 0
    updated: int = 0
    unchanged: int = 0
    copied: int = 0
    not_updated: int = 0
    not_created: int = 0
    not_chosen: int = 0
    # restored and deleted originals count here
    read: int = 0
    unreadable: int = 0
    links: Counter[str] = field(default_factory=Counter)

    @property
    def written(self) -> int:
        return (
            self.updated
            + self.not_updated
            + self.unchanged
            + self.copied
            + self.created
            + self.not_created
        )


def _in_order_of_tags(session: Session) -> list[str]:
    """Return the warnings about a file, with the preferred one first, as the tags have them.

    That is not the first one if another belongs to the main directory.
    """
    warnings = session.warnings
    if len(warnings) < 2:
        return warnings
    names = sorted(key for key in session.tags if re.fullmatch(r"Warning( \(\d+\))?", key))
    texts = [_COUNT.sub("", perl_string(session.tags[name].raw)) for name in names]
    return [
        *(text for text in warnings if text not in texts),
        *(text for text in texts if text in warnings),
    ]


@dataclass(slots=True)
class _Output:
    """Where a new file goes."""

    # the file to read, or an empty name to make one from tags only
    source: str
    # None for standard output
    target: str | None = None
    # the type of a file that has no name to tell it
    wanted_type: str = ""
    # the target replaces the source
    is_temporary: bool = False
    # the target is deleted if it does not come to a new file
    is_unfinished: bool = False
    # the new name, if it differs only in the case of its letters
    same_file: str = ""
    hard_link: str | None = None
    symbolic_link: str | None = None
    test_name: str | None = None

    @property
    def has_links(self) -> bool:
        return not self.hard_link is self.symbolic_link is self.test_name is None


@dataclass(slots=True)
class WritingRun:
    """One command that writes files."""

    command: Command
    messages: Messages
    values: NewValues = field(init=False)
    file_values: CommandValues = field(init=False)
    selection: FileSelection = field(init=False)
    progress: Progress = field(init=False)
    lists: FileLists = field(init=False)
    counts: Counts = field(default_factory=Counts)
    numbers: FileNumbers = field(default_factory=FileNumbers)
    # the names of the files that are different now, or new
    written: list[str] = field(default_factory=list)
    # with -w, where -v writes what it tells
    texts: OutputFiles | None = None
    _originals: list[str] = field(default_factory=list)
    _stdin: bytes | None = None
    # standard input was read before it is written, or there is a file on standard output
    _has_used_stdin: bool = False
    _has_file_on_stdout: bool = False
    # ExifTool tells these only once, unless it reads or writes a file in between
    _quick_warnings: set[str] = field(default_factory=set)
    _file: str = ""

    def __post_init__(self) -> None:
        options = self.command.options
        self.values = NewValues(options.values)
        if (changes := user_changes()) is not None:
            for name in changes.missing_structures():
                self.messages.print_error(f"No definition for structure '{name}'\n")
        self.file_values = CommandValues(
            self.command, self.messages, self.values, self._prepare, self._source
        )
        self.selection = FileSelection(self.command, self.messages)
        self.progress = Progress(self.command, self.messages)
        self.lists = FileLists(self.command, self.messages)
        if self.command.text_output:
            overwrites = self.command.text_overwrites
            self.texts = OutputFiles(
                self.command.text_output,
                replaces=bool(overwrites & 1),
                appends=bool(overwrites & 2),
                is_by_tag=self.command.is_text_by_tag,
                is_whole_name=self.command.is_text_name_whole,
                is_verbose=True,
            )

    # --- the command -------------------------------------------------------------------

    def prepare(self) -> None:
        """Check the options, and set the values that are the same for all files.

        Raises ``CommandError``.
        """
        command, messages = self.command, self.messages
        # ExifTool means to do so for -o -, too, but it looks at the wrong variable, and its
        # messages are in the middle of the file
        is_piped = command.output is not None and _STANDARD_OUTPUT.fullmatch(command.output)
        messages.says_on_stderr |= command.uses_stdin or bool(is_piped)
        messages.unwanted = str(command.options.get("NoWarning") or "")
        if command.originals is not None and (command.assignments or command.tags):
            self._refuse_with_originals(command.originals)
        if command.overwrites > 1 and command.output is not None:
            self._stop("Can't overwrite in place when -o option is used")
        if problem := unsuitable_format(command):
            self._stop(problem)
        if not command.files:
            if command.output is None:
                self._stop("No file specified")
            command.files.append("")
        if command.assignments:
            self.file_values.set_all()
            is_writing = self.file_values.count or command.output is not None or command.tags
            if not is_writing and not self._imports:
                self._stop("Nothing to do.")
        elif any(map(_EVERYTHING.fullmatch, command.exclusions)):
            self._stop("All tags excluded -- nothing to do.")
        self._check_writing()
        if command.output is not None or (self.file_values.steps and self.file_values.needs_save):
            self.values.save()
        if command.is_binary and not command.verbosity:
            # what is printed is for a program then
            messages.says_on_stderr = True
            self.values.session.options["PrintConv"] = 0
        self._choose_files()

    @property
    def _imports(self) -> bool:
        return bool(self.command.import_kind and self.command.import_save)

    def _stop(self, text: str) -> None:
        self.messages.fail(text)
        raise CommandError

    def _refuse_with_originals(self, originals: int) -> None:
        if not self.command.assignments:
            verb = "deleting" if originals else "restoring from"
            self._stop(f"Can't specify tags when {verb} originals")
        if originals:
            self.messages.fail("Can't use -delete_original when writing.")
            self._stop("Maybe you meant -overwrite_original ?")
        self._stop("It makes no sense to use -restore_original when writing")

    def _check_writing(self) -> None:
        command = self.command
        if not (self.file_values.count or self._imports):
            return
        if command.compares_with is not None:
            self._stop("Can't use -diff option when writing tags")
        if command.is_plotting:
            self._stop("Can't use -plot option when writing tags")
        is_import = bool(command.is_csv or command.import_kind)
        if command.tags and command.output is None and not is_import:
            several = len(command.tags) > 1
            shown = f"{command.tags[0]} ..." if several else command.tags[0]
            s = "s" if several else ""
            self.messages.warn(f"Ignored superfluous tag name{s} or invalid option{s}: -{shown}")

    def _choose_files(self) -> None:
        output = self.command.output
        if output is not None and (kind := type_of_name(output)):
            if not can_write(output):
                self._stop(f"Can't write {kind} files")
            if not is_creatable_name(kind):
                self.selection.wanted_type = kind

    def run(self) -> int:
        """Write all files, and return the exit status."""
        command = self.command
        names = command.files
        self.selection.is_several = len(names) > 1
        if command.order or command.progress is not None:
            found: list[str] = []
            self.selection.visit(names, found.append)
            names = self._in_order(found) if command.order else found
            # they are counted again
            self.selection.directories = self.selection.directories if found else 0
        if command.progress is not None:
            self.progress.file_count = len(names)
        self._store_absolute_names()
        self.selection.visit(names, self._take_file)
        if self.selection.is_filtered and not self.selection.has_valid_file:
            self.messages.fail("No file with specified extension")
        if command.originals is not None:
            self._finish_originals(command.originals)
        elif not command.quietness:
            is_for_programs = command.is_binary or self._has_file_on_stdout
            if command.is_verbose or not is_for_programs:
                self._print_summary()
        self.progress.finish()
        counts = self.counts
        if counts.not_updated or counts.not_created or counts.unreadable:
            return 1
        if self.messages.has_failed:
            return 1
        if counts.not_chosen and not (counts.read or counts.written):
            return 2
        return 0

    def _in_order(self, names: list[str]) -> list[str]:
        command = self.command
        options = {
            "FastScan": command.order_speed or None,
            "PrintConv": command.options.get("PrintConv"),
        }
        return files_in_order(names, command.order, options)

    def _store_absolute_names(self) -> None:
        """Find the entries of an imported file by the full path, and in lower case."""
        database = self.command.database
        for name, entry in [*database.items()]:
            # ExifTool has no path for the entry for all files
            if name == "*":
                if (self.command.verbosity or 0) > 1:
                    self.messages.say(f"Imported entry for '{name}' (no full path)")
                continue
            path = absolute_name(name)
            database.setdefault(path, entry)
            if (self.command.verbosity or 0) > 1:
                self.messages.say(f"Imported entry for '{name}' (full path: '{path}')")
            database.setdefault(path.lower(), entry)

    def _print_summary(self) -> None:
        """Source: the end of the main loop."""
        counts, links = self.counts, self.counts.links
        total = counts.read + counts.unreadable
        directories = self.selection.directories
        text_output = bool(self.command.text_output)
        created = {} if self.texts is None else self.texts.created
        appended = {} if self.texts is None else self.texts.appended
        if not (
            directories or counts.written or counts.not_chosen or total > 1 or text_output or links
        ):
            return
        edited = counts.written - counts.created - counts.not_created - counts.copied
        moved = "moved" if self.command.overwrites else "copied"
        lines = (
            (directories, directories, "directories scanned"),
            (self.lists.new_directories, self.lists.new_directories, "directories created"),
            (counts.not_chosen, counts.not_chosen, "files failed condition"),
            (counts.created, counts.created, "image files created"),
            (edited, counts.updated, "image files updated"),
            (counts.unchanged, counts.unchanged, "image files unchanged"),
            (counts.copied, counts.copied, f"image files {moved}"),
            (counts.not_updated, counts.not_updated, "files weren't updated due to errors"),
            (counts.not_created, counts.not_created, "files weren't created due to errors"),
            (
                total + counts.not_chosen > 1 or (directories and not counts.written),
                counts.read,
                "image files read",
            ),
            (counts.unreadable, counts.unreadable, "files could not be read"),
            (text_output, len(created), "output files created"),
            (bool(appended), len(appended), "output files appended"),
            (links["Link"] + links["-Link"], links["Link"], "hard links created"),
            (links["-Link"], links["-Link"], "hard links could not be created"),
            (links["SymLink"] + links["-SymLink"], links["SymLink"], "symbolic links created"),
            (links["-SymLink"], links["-SymLink"], "symbolic links could not be created"),
        )
        text = "".join(f"{number:5d} {what}\n" for is_shown, number, what in lines if is_shown)
        uses_stderr = self.messages.says_on_stderr
        if self.command.has_own_format and not text_output:
            uses_stderr = True
        (self.messages.print_error if uses_stderr else self.messages.print)(text)

    def _finish_originals(self, originals: int) -> None:
        counts, messages = self.counts, self.messages
        directories = self.selection.directories
        if not self.command.quietness:
            for number, what in (
                (directories, "directories scanned"),
                (self.lists.new_directories, "directories created"),
                (counts.not_chosen, "files failed condition"),
            ):
                if number:
                    messages.print(f"{number:5d} {what}\n")
            messages.print(f"{counts.read:5d} image files found\n")
        if self._originals:
            count = len(self._originals)
            if originals == 1:
                messages.print(f"{count:5d} originals will be deleted!  Are you sure [y/n]? ")
                if not re.match(r"(y|yes)\s*$", sys.stdin.readline(), re.IGNORECASE):
                    messages.warn("Originals not deleted.")
                    raise CommandError
            counts.updated = sum(map(delete, self._originals))
            counts.unreadable = count - counts.updated
        if self.command.quietness:
            return
        done, bad = (
            ("original files deleted", "originals not deleted due to errors")
            if originals
            else ("image files restored from original", "files not restored due to errors")
        )
        if counts.read and not counts.updated and not counts.unreadable:
            messages.print(f"{0:5d} original files found\n")
            return
        if counts.read:
            messages.print(f"{counts.updated:5d} {done}\n")
        if counts.unreadable:
            messages.print(f"{counts.unreadable:5d} {bad}\n")

    # --- reading -----------------------------------------------------------------------

    def _source(self, name: str) -> str | bytes:
        """Return a name, or the data of standard input, which is read once."""
        if name != "-":
            return name
        self._has_used_stdin = True
        return self.standard_input()

    def standard_input(self) -> bytes:
        if self._stdin is None:
            self._stdin = standard_input().read()
        return self._stdin

    def _prepare(self, tags: FileTags) -> None:
        """Give a file the values of the user, and the tags of other files."""
        tags.user_values = {**self.command.options.user_values, **tags.user_values}
        for group, pattern in sorted(self.command.alternate_files.items()):
            name = other_file_name(pattern, self._file, tags)
            if name is None:
                continue
            options = {**self.command.options.values, "Duplicates": 1}
            try:
                tags.alternates[group] = read_file_tags(self._source(name), options)
            except SourceFileError:
                tags.session.warn(f'Error opening file "{name}"')

    # --- one file ----------------------------------------------------------------------

    def _take_file(self, original: str) -> None:
        """Source: sub GetImageInfo."""
        command, counts = self.command, self.counts
        self._file = original
        self.progress.count(original)
        if not original and command.output is None:
            self.messages.warn('Error: Zero-length file name - ""')
            counts.unreadable += 1
            return
        file = self._source_name(original)
        if command.conditions and not meets_conditions(
            command, self.selection, file, self._source(file), self._prepare
        ):
            if command.is_verbose:
                self._show_progress(f"-------- {file} (failed condition)")
            self.lists.add(file, Outcome.NOT_CHOSEN)
            counts.not_chosen += 1
            return
        if command.originals is not None:
            if command.verbosity is not None:
                self._show_progress(f"======== {file}")
            self._take_original(file, command.originals)
            return
        self.numbers.count(original)
        opened = None
        if command.verbosity and self.texts is not None and not self.texts.is_by_tag:
            opened = self._open_text(self.texts, original)
            if opened is None:
                self.lists.add(file, Outcome.FAILED)
                counts.unreadable += 1
                return
        if command.verbosity is not None:
            self._show_progress(f"======== {file}")
        self.messages.file = [] if opened is not None else None
        try:
            writer = self._write_file(file, original)
        except FileProblem as problem:
            counts.not_updated += problem.counts
            self._finish_text(opened, has_failed=True)
            return
        if writer is not None:
            self._print_problems(writer, file)
        self._finish_text(opened, has_failed=writer is not None and bool(writer.errors))

    def _open_text(self, texts: OutputFiles, original: str) -> OpenedFile | None:
        """Choose the file for what -v tells, or say why there is none. It has to be writable."""
        known = texts.new_directories
        texts.next_source(original)
        opened = texts.open(original)
        if opened is not None and not texts.can_write(opened):
            opened = None
        self.lists.new_directories += texts.new_directories - known
        for note in texts.notes:
            self.messages.say(note)
        for message in texts.messages:
            self.messages.warn(message)
        texts.notes.clear()
        texts.messages.clear()
        return opened

    def _finish_text(self, opened: OpenedFile | None, *, has_failed: bool) -> None:
        """Write what -v told of a file to its text file, unless there was an error."""
        text, self.messages.file = self.messages.file, None
        if self.texts is None or opened is None:
            return
        if has_failed and not opened.appends:
            delete(opened.name)
            return
        self.texts.write(opened, "".join(text or []).encode("latin-1"))

    def _source_name(self, original: str) -> str:
        """Return the file to read, which -srcfile may choose."""
        first = ""
        for pattern in self.command.source_formats:
            name = original if pattern == "@" else file_name_from_format(pattern, original)
            assert name is not None
            if exists(name):
                first = name
                break
            if self.command.is_verbose:
                self.messages.say(f"Source file {name} does not exist")
            first = first or name
        if self.command.source_formats:
            directory, slash, name = original.rpartition("/")
            values = self.command.options.user_values
            values["originaldirectory#"] = directory if slash else "."
            values["originalfilename#"] = name
        return first or original

    def _print_problems(self, writer: Writer, file: str) -> None:
        """Print warnings and errors: the first of each, or all with -a. Source: PrintErrors."""
        shows_all = self.command.options.is_on("Duplicates")
        warnings = _in_order_of_tags(writer.session)
        for kind, texts in (("Warning", warnings), ("Error", writer.errors)):
            for text in texts if shows_all else texts[:1]:
                self.messages.warn(f"{kind}: {text} - {file}")

    def _take_original(self, file: str, originals: int) -> None:
        """Restore a file, or take note of the original to delete."""
        original = f"{file}_original"
        self.counts.read += 1
        if not exists(original):
            return
        if originals:
            if self.command.is_verbose:
                self.messages.say(f"Scheduled for deletion: {original}")
            self._originals.append(original)
        elif rename(original, file):
            if self.command.is_verbose:
                self.messages.say(f"Restored from {original}")
            self.lists.add(file, Outcome.UPDATED)
            self.counts.updated += 1
        else:
            self.messages.warn(f"Error renaming {original}")
            self.lists.add(file, Outcome.FAILED)
            self.counts.unreadable += 1

    def _show_progress(self, text: str) -> None:
        if line := self.progress.line(text):
            self.messages.say(line.removesuffix("\n"))

    # --- writing -----------------------------------------------------------------------

    def _fail(self, text: str, file: str, outcome: Outcome = Outcome.FAILED) -> FileProblem:
        """Print why a file is not written, and return the exception to raise."""
        self.messages.warn(text)
        self.lists.add(file, outcome)
        return FileProblem()

    def _write_file(self, file: str, original: str) -> Writer | None:
        """Write one file, and return the writer if it has something to say.

        Source: sub SetImageInfo.
        """
        output = _Output(source=file)
        # those of values for all files are not about this one
        self.values.session.warnings.clear()
        is_restored = False
        more_tags: list[str] | None = None
        if self.command.output is not None:
            found = self._output_file(self.command.output, output, original)
            if found is None:
                self.counts.not_created += 1
                return None
            is_restored, more_tags = found
        if self.file_values.steps:
            if not is_restored:
                self.values.restore()
            self.file_values.set_for(file, original, more_tags)
        is_stdout = output.target is None and (file == "-" if self.command.output is None else True)
        if is_stdout:
            return self._write_to_stdout(output, file)
        earlier = self.values.session.warnings
        writer = new_writer(self.values, None)
        writer.session.warnings += earlier
        self._name_output(output, file, original, writer)
        if output.target is not None:
            if self.command.verbosity is not None:
                self.messages.say(f"'{file}' --> '{output.target}'")
            self.lists.create_directory(output.target)
            output.is_unfinished = self.command.output is not None
        if not output.is_unfinished and self._write_without_file(output, file, writer):
            warnings = writer.session.warnings
            warnings[:] = [text for text in warnings if text not in self._quick_warnings]
            self._quick_warnings.update(warnings)
            return writer
        return self._write_target(output, file)

    def _write_to_stdout(self, output: _Output, file: str) -> Writer:
        self._has_file_on_stdout = True
        stream: BinaryIO = sys.stdout.buffer
        sys.stdout.flush()
        was_used = self._has_used_stdin
        source = self._source(output.source) if output.source else ""
        name = "" if was_used else output.source
        done = write_whole_file(self.values, source, stream, output.wanted_type, name)
        self._quick_warnings.clear()
        stream.flush()
        self._say_all(done.writer)
        if done.status == 1:
            self.lists.add(file, Outcome.UPDATED)
            self.counts.updated += 1
        elif done.status:
            self.lists.add(file, Outcome.UNCHANGED)
            self.counts.copied += 1
            self._say_unchanged(output.source)
        else:
            self.lists.add(file, Outcome.FAILED)
            self.counts.not_updated += 1
        return done.writer

    def _say_all(self, writer: Writer) -> None:
        for text in writer.messages:
            self.messages.tell(text)
        writer.messages.clear()
        for note in writer.notes:
            self.messages.print_error(f"{note}\n")
        writer.notes.clear()

    def _say_unchanged(self, file: str) -> None:
        if self.command.verbosity is not None:
            self.messages.say(f"Nothing changed in {file}")

    # --- names -------------------------------------------------------------------------

    def _output_file(
        self, pattern: str, output: _Output, original: str
    ) -> tuple[bool, list[str] | None] | None:
        """Find out where -o writes a file, or return ``None`` if it cannot be made.

        Also returns whether the new values were restored, and tags to copy with others.
        """
        file, messages = output.source, self.messages
        is_restored = False
        more_tags: list[str] | None = None
        kind = ""
        target: str | None = None
        if standard := _STANDARD_OUTPUT.fullmatch(pattern):
            kind = type_of_name(pattern) if standard[1] else ""
        else:
            target = file_name_from_format(pattern, original) or ""
            if not target:
                name = original
                messages.warn(f"Error: Can't create file with zero-length name from {name}")
                self.lists.add(file, Outcome.FAILED)
                return None
        is_folder = target is not None and (
            (is_directory(target) and not self.command.treats_directory_as_file)
            or target.endswith("/")
        )
        if target is not None and is_folder:
            target += "" if target.endswith("/") else "/"
            target += file.rpartition("/")[2]
        else:
            kind = kind or type_of_name(target or "-")
            output.wanted_type = kind
            is_other = kind and (type_of_name(file) != kind or kind == "ICC")
            if is_other and file != "-":
                if not is_creatable_name(kind):
                    what = "other types" if type_of_name(file) else "scratch"
                    messages.warn_once(f"Error: Can't create {kind} files from {what}")
                    self.lists.add(file, Outcome.FAILED)
                    return None
                if file:
                    self.values.restore()
                    is_restored = True
                    more_tags = self._tags_for_type(kind, file)
                    output.source = ""
        if target is not None:
            target = self.numbers.unused_name(target)
            if exists(target, for_writing=True) and not self.command.may_rename:
                raise self._fail(f"Error: '{target}' already exists - {file}", file)
        output.target = target
        return is_restored, more_tags

    def _tags_for_type(self, kind: str, file: str) -> list[str] | None:
        """Copy tags into a new file of another type, or return those to copy with others."""
        command = self.command
        tags = [*command.tags, *(f"-{tag}" for tag in command.exclusions)]
        if forced := _FORCED_COPIES.get(kind):
            tags.append(forced)
        if not command.copies or (tags and "@" not in command.copies):
            self.file_values.copy_all_from(file, tags)
        elif tags:
            return [*tags, *command.copies["@"].requests]
        return None

    def _new_name(self, writer: Writer, tag: str, original: str) -> str | None:
        """Return the value of a tag that is a name of a file, with its codes replaced."""
        value = writer.values.value(self.values.find_by_name(tag))
        return None if value is None else file_name_from_format(str(value), original)

    def _name_output(self, output: _Output, infile: str, original: str, writer: Writer) -> None:
        """Apply the tags for names: FileName, Directory, HardLink, SymLink and TestName."""
        output.hard_link = self._new_name(writer, "HardLink", original)
        output.symbolic_link = self._new_name(writer, "SymLink", original)
        test_name = writer.values.value(self.values.find_by_name("TestName"))
        name = writer.values.value(self.values.find_by_name("FileName"))
        directory = writer.values.value(self.values.find_by_name("Directory"))
        if name == "":
            self.messages.warn_unless_unwanted(f"New file name is empty - {infile}")
            name = None
        if test_name is not None:
            problem = ""
            if name is not None or directory is not None:
                problem = "You shouldn't write FileName or Directory with TestFile"
            if output.target is not None:
                problem = "The -o option shouldn't be used with TestFile"
            if problem:
                raise self._fail(f"Error: {problem} - {infile}", infile)
            tested = file_name_from_format(str(test_name), original) or ""
            output.test_name = new_file_name(output.source, tested) if output.source else tested
        if name is None and directory is None:
            if not (self.command.may_rename and output.target is not None):
                return
        target = output.target
        if name:
            new_name = file_name_from_format(str(name), original) or ""
            if target is not None:
                target = new_file_name(output.source, target) if output.source else target
                target = new_file_name(target, new_name)
            elif output.source:
                target = new_file_name(output.source, new_name)
        if directory:
            folder = file_name_from_format(str(directory), original) or ""
            target = new_file_name(target if target is not None else output.source, folder)
        if target is None:
            return
        target = self.numbers.unused_name(target, infile)
        output.target = target
        if exists(target, for_writing=True):
            if infile == target:
                output.target = None
            elif is_same_file(infile, target):
                output.same_file = target
            else:
                raise self._fail(f"Error: '{target}' already exists - {infile}", infile)

    # --- changes in the file system only -----------------------------------------------

    def _write_without_file(self, output: _Output, file: str, writer: Writer) -> bool:
        """Do what needs no new file. Return whether that was all there was to do."""
        count, pseudo = self.values.counts()
        if count != pseudo and is_directory(output.source):
            if self.command.verbosity is not None:
                self.messages.say(f"Can't write real tags to a directory - {file}")
            count = pseudo
        if exists(output.source):
            if not count:
                self._say_unchanged(output.source)
                self.lists.add(file, Outcome.UNCHANGED)
                self.counts.unchanged += 1
                return True
        elif is_creatable_name(output.source):
            if count == pseudo:
                raise self._fail(
                    f"Error: Nothing to write - {output.source}", file, Outcome.UNCHANGED
                )
            if output.target is None:
                output.target, output.source = output.source, ""
        else:
            self.messages.warn(f"Error: File not found - {output.source}")
            self.lists.add(file, Outcome.FAILED)
            tell_of_placeholder(self.messages, output.source)
            raise FileProblem
        if count != pseudo:
            self._choose_temporary_file(output, file)
            return False
        self._write_system_tags(output, file, writer)
        return True

    def _write_system_tags(self, output: _Output, file: str, writer: Writer) -> None:
        """Rename a file, or change its date, quickly."""
        # nothing of a file comes before these messages
        writer.indent = ""
        name = output.source
        results = [0]
        if output.target is not None:
            results = [set_file_name(writer, name, output.target)]
            if results[0] > 0:
                name = output.target
        if results[0] >= 0:
            results += [set_modify_date(writer, name), set_system_tags(writer, name)]
        self._say_all(writer)
        if max(results) > 0:
            self.written.append(name)
            self.lists.add(file, Outcome.UPDATED)
            self.counts.updated += 1
        elif min(results) < 0:
            self.lists.add(file, Outcome.FAILED)
            self.counts.not_updated += 1
            return
        else:
            self.lists.add(file, Outcome.UNCHANGED)
            self.counts.unchanged += 1
        self._make_links(output, name, writer)

    def _make_links(self, output: _Output, name: str, writer: Writer) -> None:
        """Source: sub DoHardLink."""
        links = self.counts.links
        if output.hard_link is not None:
            link = self.numbers.unused_name(output.hard_link)
            links["Link" if set_file_name(writer, name, link, "Link") > 0 else "-Link"] += 1
        if output.symbolic_link is not None:
            link = self.numbers.unused_name(output.symbolic_link)
            done = set_file_name(writer, name, link, "SymLink")
            links["SymLink" if done > 0 else "-SymLink"] += 1
        if output.test_name is not None:
            used = self.numbers.used
            test_name = self.numbers.unused_name(output.test_name, name)
            if used.get(test_name):
                writer.warn(f"File '{test_name}' would exist")
            else:
                is_free = used.get(test_name) is False
                if set_file_name(writer, name, test_name, "Test", is_free=is_free) == 1:
                    used[test_name], used[name] = True, False
        self._say_all(writer)

    def _choose_temporary_file(self, output: _Output, file: str) -> None:
        if output.target is None or output.same_file:
            target = f"{output.source}_exiftool_tmp"
            if exists(target):
                raise self._fail(f"Error: Temporary file already exists: {target}", file)
            output.target, output.is_temporary = target, True
        output.is_unfinished = True

    # --- files -------------------------------------------------------------------------

    def _write_target(self, output: _Output, file: str) -> Writer:
        try:
            return self._write_whole_target(output, file)
        except KeyboardInterrupt:
            if output.is_temporary and output.target is not None and exists(output.target):
                delete(output.target)
            raise

    def _write_whole_target(self, output: _Output, file: str) -> Writer:
        assert output.target is not None
        was_used = self._has_used_stdin
        source = self._source(output.source) if output.source else ""
        name = "" if was_used else output.source
        done = write_whole_file(self.values, source, output.target, output.wanted_type, name)
        self._quick_warnings.clear()
        self._say_all(done.writer)
        if done.status and output.has_links:
            self._make_links(output, output.target, done.writer)
        times = self._times_to_keep(output, done)
        if done.status == 1:
            self._put_in_place(output, file, done.writer, times)
        elif done.status:
            self._leave_unchanged(output, file, done.writer, times)
        else:
            self.lists.add(file, Outcome.FAILED)
            delete(output.target)
            self.counts.not_updated += 1
        return done.writer

    def _times_to_keep(self, output: _Output, done: Written) -> tuple[int, int] | None:
        if not (self.command.keeps_times and output.source and done.status):
            return None
        if "FileModifyDate" in done.writer.written:
            return None
        return file_times(output.source)

    def _put_in_place(
        self, output: _Output, file: str, writer: Writer, times: tuple[int, int] | None
    ) -> None:
        """Let a new file take the place of the old one, or stay next to it."""
        target, counts = output.target, self.counts
        assert target is not None
        if not output.is_temporary:
            self.written.append(target)
        if not (output.source and exists(output.source)):
            self.lists.add(file, Outcome.CREATED)
            counts.created += 1
            return
        if times is not None:
            set_file_times(writer, target, times)
        if output.is_temporary:
            with uninterrupted():
                self._replace(output, file, writer, times)
        elif self.command.overwrites:
            self.lists.add(file, Outcome.UPDATED)
            if not delete(output.source):
                self.messages.warn(f"Error erasing original {output.source}")
            counts.updated += 1
        else:
            self.lists.add(file, Outcome.CREATED)
            counts.created += 1

    def _replace(
        self, output: _Output, file: str, writer: Writer, times: tuple[int, int] | None
    ) -> None:
        source, target = output.source, output.target
        assert target is not None
        copy_attributes(writer, source, target)
        original = f"{source}_original"
        if not self.command.overwrites and not exists(original):
            if not rename(source, original) or exists(source):
                self.messages.fail(f"Error renaming {source}")
                delete(target)
                return
        final = output.same_file or source
        if self.command.overwrites > 1:
            self._overwrite(source, target, file, writer, times)
            return
        if not rename(target, final) and not (delete(source) and rename(target, final)):
            self.messages.warn(f"Error renaming temporary file to {final}")
            self.lists.add(file, Outcome.FAILED)
            if exists(source):
                delete(target)
            self.counts.not_updated += 1
            return
        self.written.append(final)
        self.lists.add(file, Outcome.UPDATED)
        self.counts.updated += 1

    def _overwrite(
        self,
        source: str,
        target: str,
        file: str,
        writer: Writer,
        times: tuple[int, int] | None,
    ) -> None:
        """Replace what is in a file, which keeps its attributes and links."""
        old = open_file(source, "r+b")
        if old is None:
            self.messages.warn(f"Error opening {source} for writing")
            self.lists.add(file, Outcome.FAILED)
            delete(target)
            self.counts.not_updated += 1
            return
        try:
            with old, system_path(target).open("rb") as new:
                shutil.copyfileobj(new, old, _BLOCK)
                old.truncate()
        except OSError:
            self.messages.warn(f"Couldn't overwrite in place - {source}")
            if not rename(target, source):
                self.messages.fail(f"Error renaming {target} to {source}")
                return
        else:
            set_modify_date(writer, source)
            self._say_all(writer)
            delete(target)
            if times is not None:
                set_file_times(writer, source, times)
        self.written.append(source)
        self.lists.add(file, Outcome.UPDATED)
        self.counts.updated += 1

    def _leave_unchanged(
        self, output: _Output, file: str, writer: Writer, times: tuple[int, int] | None
    ) -> None:
        assert output.target is not None
        self.lists.add(file, Outcome.UNCHANGED)
        if output.is_temporary:
            delete(output.target)
            self.counts.unchanged += 1
        elif self.command.output_needs_change:
            # the option -o- makes no copy without a change
            delete(output.target)
            self.counts.unchanged += 1
        else:
            self.written.append(output.target)
            if times is not None:
                set_file_times(writer, output.target, times)
            if self.command.overwrites and not delete(output.source):
                self.messages.warn(f"Error erasing original {output.source}")
            self.counts.copied += 1
        self._say_unchanged(output.source)
