"""Print the result of reading files as the ``exiftool`` command does.

Source: exiftool, sub GetImageInfo and the summary at the end of the main loop.
"""

from __future__ import annotations

lazy import sys
lazy from dataclasses import field
lazy from io import TextIOWrapper

lazy from exifmodern.exiftool_command.command import Command
lazy from exifmodern.exiftool_command.file_selection import tell_of_placeholder
lazy from exifmodern.exiftool_command.messages import Messages
lazy from exifmodern.exiftool_command.progress import FileLists, Outcome, Progress
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import words
lazy from exifmodern.public_api.output_files import OutputFiles
lazy from exifmodern.public_api.requests import MetadataReadRecord, MetadataReadResult
lazy from exifmodern.public_api.text_output import html_file_comment

_TEXT_FORMATS = frozenset({"text", "tab"})
_LINE_FORMATS = _TEXT_FORMATS | {"html"}
_UNREADABLE = frozenset({"error_file_not_found", "file_read_failed"})
# what the readers tell about themselves, and what ExifTool says in other ways or not at all
_SILENT = frozenset(
    {
        "files_failed_condition",
        "print_format_tag_not_rendered",
        "read_graph_diagnostic",
        "requested_tag_not_rendered",
    }
)
_REFUSED = 2


@dataclass(slots=True)
class ReadOutput:
    """What one command prints about the files it has read."""

    command: Command
    messages: Messages
    result: MetadataReadResult
    names: list[str]
    # how many were looked at
    directories: int
    lists: FileLists
    progress: Progress = field(init=False)

    def __post_init__(self) -> None:
        self.progress = Progress(self.command, self.messages)
        if self.command.progress is not None:
            self.progress.file_count = len(self.names)

    @property
    def _is_text(self) -> bool:
        render = self.result.request.render
        return render.format in _TEXT_FORMATS and not render.print_format_templates

    @property
    def _prints_only_values(self) -> bool:
        """Whether -b is given for text. In other formats, binary data are text, too."""
        render, command = self.result.request.render, self.command
        compares_values = command.is_binary and not command.is_verbose
        is_binary = render.binary_output or (command.compares_with is not None and compares_values)
        return is_binary and render.format in _TEXT_FORMATS

    @property
    def _writes_files(self) -> bool:
        return bool(self.command.text_output)

    @property
    def _writes_file_for_all(self) -> bool:
        """Whether there is one output file for all, which has no verbose output in it."""
        command = self.command
        return self._writes_files and (command.is_csv or command.is_plotting)

    def print(self, *, is_several: bool) -> int:
        """Print the tags to stdout and messages to stderr, and return the exit status."""
        for stream in (sys.stdout, sys.stderr):
            if isinstance(stream, TextIOWrapper):
                # some text has the bytes of the file, whatever they mean
                stream.reconfigure(errors="surrogateescape")
        unreadable = self._print_files(is_several=is_several)
        self._print_diagnostics()
        files = self.result.output_files
        if files is not None:
            unreadable += self._tell_of_output_files(files)
        self.progress.finish()
        # in other formats, binary data are text
        is_binary = self._prints_only_values
        if not self.command.quietness and (not is_binary or self._writes_files):
            command = self.command
            is_for_all = command.is_csv or command.is_plotting
            uses_stderr = command.has_own_format and (is_for_all or not self._writes_files)
            text = "".join(self._summary(unreadable))
            (self.messages.print_error if uses_stderr else self.messages.print)(text)
        return self._status(unreadable)

    def _status(self, unreadable: int) -> int:
        result = self.result
        # a file with an error counts as read, but not as a success
        messages = [message for record in result.records for message in record.messages]
        has_error = any(message.startswith("Error") for message in messages)
        if unreadable or self.messages.has_failed or has_error:
            return 1
        if result.condition_failed_count and not result.records:
            return 2
        return 0 if result.status in {"ok", "condition_failed"} else _REFUSED

    # --- files -------------------------------------------------------------------------

    def _print_files(self, *, is_several: bool) -> int:
        """Print what was found in each file, and return how many could not be read."""
        result, render = self.result, self.result.request.render
        records = {record.position: record for record in result.records}
        failed = {number: found for number, *found in result.failed_condition}
        problems = {
            diagnostic.details["position"]: diagnostic.message
            for diagnostic in result.diagnostics
            if diagnostic.code in _UNREADABLE and diagnostic.details is not None
        }
        shows_lines = self._is_text and not render.binary_output and not self._writes_files
        # with a template, the text has verbose output in it
        is_told_early = not (
            render.print_format_templates
            or (self._writes_files and not self._writes_file_for_all)
            or render.binary_output
        )
        has_heading = (is_several and not self.command.quietness) or bool(self.command.progress)
        # the differences have a heading of their own
        has_heading = has_heading and self.command.compares_with is None
        for position, name in enumerate(self.names, 1):
            self.progress.count(name)
            if position in failed:
                self._tell_failed_condition(*map(words, failed[position]))
            elif position in problems:
                self._tell_unreadable(words(problems[position]))
            if position not in records:
                continue
            record = records[position]
            shown = words(str(record.values["SourceFile"]))
            if shows_lines and has_heading:
                self.messages.print(self.progress.line(f"======== {shown}"))
            elif self.command.progress:
                self.messages.print_error(self.progress.line(f"======== {shown}"))
            if shows_lines or is_told_early:
                self._print_record(record)
            self._print_messages(record, shown)
        if not shows_lines and not (is_told_early and self._is_line_by_line):
            self._print_whole()
        return len(problems)

    def _tell_failed_condition(self, name: str, problem: str) -> None:
        self.lists.add(name, Outcome.NOT_CHOSEN)
        if self.command.is_verbose:
            if problem:
                self.messages.warn(f"Condition: {problem} - {name}")
            self.messages.print(self.progress.line(f"-------- {name} (failed condition)"))

    def _tell_unreadable(self, text: str) -> None:
        name = text.rpartition(" - ")[2]
        self.messages.warn(text)
        tell_of_placeholder(self.messages, name)
        self.lists.add(name, Outcome.FAILED)

    @property
    def _is_line_by_line(self) -> bool:
        """Whether each file has its own output, and nothing comes before or after them."""
        render = self.result.request.render
        is_verbose = bool(render.verbose_level or render.html_dump_level)
        return is_verbose and render.format in _LINE_FORMATS

    def _print_record(self, record: MetadataReadRecord) -> None:
        render = self.result.request.render
        text = record.verbose_text
        if self._is_text or self._is_line_by_line:
            text += record.rendered_text
        if self._is_line_by_line and render.format == "html" and not render.html_dump_level:
            text = html_file_comment(str(record.values["SourceFile"])) + text
        if text:
            print(text, end="")

    def _print_whole(self) -> None:
        if self._writes_files:
            return
        if self.result.rendered_binary:
            sys.stdout.flush()
            sys.stdout.buffer.write(self.result.rendered_binary)
        else:
            print(self.result.rendered_text, end="")

    def _print_messages(self, record: MetadataReadRecord, name: str) -> None:
        """Print warnings and errors of a file, unless they are among its tags."""
        render = self.result.request.render
        if any(message.startswith("Error") for message in record.messages):
            self.lists.add(name, Outcome.FAILED)
        files = self.result.output_files
        if files is not None and (problem := files.unread.get(words(record.path.as_posix()))):
            self.messages.warn(words(f"{problem} - {record.values['SourceFile']}"))
            return
        # the warnings of other files are among their tags
        lines = record.found_lines or record.lines
        has_tags = any(line.tag is not None and not line.is_forced for line in lines)
        # -b prints values alone, but not in a format that has names
        only_values = self._prints_only_values
        if has_tags and not (only_values or render.print_format_templates):
            return
        for message in record.messages:
            is_unwanted = render.ignore_minor_errors and "[minor]" in message.lower()
            if message.startswith("Error") or not is_unwanted:
                self.messages.warn(words(f"{message} - {record.values['SourceFile']}"))

    # --- messages ----------------------------------------------------------------------

    def _print_diagnostics(self) -> None:
        others = (item for item in self.result.diagnostics if item.code not in _UNREADABLE)
        for diagnostic in others:
            if diagnostic.message.startswith("Error: "):
                self.messages.fail(words(diagnostic.message))
            elif diagnostic.code == "plot_warning":
                self.messages.warn(words(diagnostic.message))
            elif diagnostic.code not in _SILENT:
                self.messages.warn(words(f"{diagnostic.code}: {diagnostic.message}"))

    def _tell_of_output_files(self, files: OutputFiles) -> int:
        """Print messages about output files, and return how many could not be written."""
        for note in files.notes:
            self.messages.print(f"{note}\n")
        for message in files.messages:
            self.messages.warn(message)
        return files.failures

    def _summary(self, unreadable: int) -> list[str]:
        """Return the lines at the end. Source: the end of the main loop."""
        files, directories = self.result.output_files, self.directories
        read, failed = len(self.result.records), self.result.condition_failed_count
        read -= 0 if files is None else files.skipped
        total = read + unreadable
        # a table for all files does not count here
        has_texts = self._writes_files and not (self.command.is_csv or self.command.is_plotting)
        if not (directories or failed or total > 1 or has_texts):
            return []
        new_directories = self.lists.new_directories
        created = appended = 0
        if files is not None:
            new_directories += files.new_directories
            created, appended = len(files.created), len(files.appended)
        lines = (
            (directories, directories, "directories scanned"),
            (new_directories, new_directories, "directories created"),
            (failed, failed, "files failed condition"),
            (total + failed > 1 or directories, read, "image files read"),
            (unreadable, unreadable, "files could not be read"),
            (self._writes_files, created, "output files created"),
            (appended, appended, "output files appended"),
        )
        return [f"{number:5d} {what}\n" for is_shown, number, what in lines if is_shown]
