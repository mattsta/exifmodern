"""Tell which file a command is at, with -v and -progress, and list files with -efile.

Source: exiftool, subs ProcessFiles, Progress, SetWindowTitle, EFile and CreateDirectory.
"""

from __future__ import annotations

lazy import re
lazy from enum import IntEnum

lazy from exifmodern.exiftool_command.command import Command
lazy from exifmodern.exiftool_command.messages import Messages
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import system_path
lazy from exifmodern.write_engine.file_system import create_directory

_TITLE_CODE = re.compile(r"%([%bfpr])")


@dataclass(slots=True)
class Progress:
    """Counts files. Not every one may be shown."""

    command: Command
    messages: Messages
    # how many files there are, if they were counted
    file_count: int | None = None
    position: int = 0
    # the number of the next file to show, or None to calculate it
    _next_shown: int | None = 0
    # what follows the name of the file, or None not to show it
    _text: str | None = ""
    _title: str = ""

    def count(self, name: str) -> None:
        """Take note of another file."""
        command, step = self.command, self.command.progress_step
        if self.file_count is not None:
            if self._next_shown is None:
                following = self.position + step
                self._next_shown = min(following - following % step, self.file_count)
            self.position += 1
            is_due = self.position >= self._next_shown
            if command.progress:
                self._text = f" [{self.position}/{self.file_count}]" if is_due else None
        if command.window_title is not None:
            if self._next_shown is not None and self.position >= self._next_shown:
                self._set_title(name)
                has_count = self.file_count is not None
                self._next_shown = None if has_count else self._next_shown + step
            if self.file_count is None:
                self.position += 1

    def line(self, text: str) -> str:
        """Return a line about the file, or nothing if this one is not shown."""
        if self._text is None:
            return ""
        if self.file_count is not None:
            self._next_shown = None
        return f"{text}{self._text}\n"

    def _set_title(self, name: str) -> None:
        """Show the progress in the title of the window. Only terminals like xterm have one."""
        title = self.command.window_title or ""
        width = re.search(r"%(\d+)b", title)
        size = int(width[1]) if width else 20
        title = title.replace(width[0], "%b", 1) if width else title
        count = self.file_count or 0
        fraction = self.position / count if count else 0
        filled = int(fraction * size + 0.5)
        shown = {
            "b": "I" * filled + "." * (size - filled),
            "f": name,
            "p": str(int(100 * fraction + 0.5)),
            "r": f"{self.position}/{count}" if count else "0/0",
            "%": "%",
        }
        self._change_title(_TITLE_CODE.sub(lambda code: shown[code[1]], title))

    def _change_title(self, title: str) -> None:
        if title != self._title:
            self._title = title
            self.messages.print_error(f"\033]0;{title}\007")

    def finish(self) -> None:
        """Take the title of the window away."""
        self._change_title("")


class Outcome(IntEnum):
    """What became of a file, by the lists of -efile."""

    FAILED = 0
    UNCHANGED = 1
    NOT_CHOSEN = 2
    UPDATED = 3
    CREATED = 4


@dataclass(slots=True)
class FileLists:
    """The files of -efile, and the directories that a command makes."""

    command: Command
    messages: Messages
    new_directories: int = 0

    def add(self, name: str, outcome: Outcome) -> None:
        """Add a file to one of the lists."""
        file = self.command.lists_of_files.get(outcome)
        if not file or name in {"", "-"}:
            return
        self.create_directory(file)
        try:
            with system_path(file).open("ab") as opened:
                opened.write(name.encode("latin-1") + b"\n")
        except OSError:
            self.messages.warn(f"Error opening '{file}' for append")
            # several lists may go to one file
            known = self.command.lists_of_files
            self.command.lists_of_files = {key: name for key, name in known.items() if name != file}

    def create_directory(self, name: str) -> None:
        """Create the directory for a file, if it is not there."""
        problem = create_directory(name)
        if problem:
            self.messages.fail(problem)
        elif problem is not None:
            if self.command.is_verbose:
                self.messages.say(f"Created directory {name.rpartition('/')[0]}")
            self.new_directories += 1
