"""What a command prints, as bytes and in ExifTool's order.

Text is as Perl has it, with a character for each byte.

Source: exiftool, subs Warn, Error, WarnOnce and Warning.
"""

from __future__ import annotations

lazy import re
lazy import sys
lazy from dataclasses import field
lazy from io import TextIOWrapper
lazy from typing import BinaryIO, TextIO

lazy from exifmodern.light_dataclasses import dataclass


def _binary(stream: TextIO) -> BinaryIO | None:
    """Return the stream for bytes. A server and tests replace the usual ones by others."""
    return stream.buffer if isinstance(stream, TextIOWrapper) else None


def _write(stream: TextIO, data: bytes) -> None:
    binary = _binary(stream)
    if binary is None:
        stream.write(data.decode("utf-8", "replace"))
        return
    stream.flush()
    binary.write(data)
    binary.flush()


@dataclass(slots=True)
class Messages:
    """Prints for one command, and remembers whether something went wrong."""

    # how often -q was given
    quietness: int = 0
    has_failed: bool = False
    # warnings that a user does not want
    unwanted: str = ""
    # what -v prints goes to standard error if the file itself goes to standard output
    says_on_stderr: bool = False
    # what -v tells of a file goes here if -w is given
    file: list[str] | None = None
    _warned: set[str] = field(default_factory=set)
    # what is not printed yet, with the stream it is for
    _held: list[tuple[bool, bytes]] | None = None

    def hold(self) -> None:
        """Keep all that is printed from now on, until ``take_errors``."""
        self._held = []

    def take_errors(self) -> str:
        """Return what was held for standard error, and drop the rest."""
        held, self._held = self._held or [], None
        text = b"".join(data for is_error, data in held if is_error)
        return text.decode("utf-8", "replace")

    def _print(self, data: bytes, *, is_error: bool) -> None:
        if self._held is not None:
            self._held.append((is_error, data))
        else:
            _write(sys.stderr if is_error else sys.stdout, data)

    def print(self, text: str) -> None:
        self._print(text.encode("latin-1"), is_error=False)

    def print_error(self, text: str) -> None:
        self._print(text.encode("latin-1"), is_error=True)

    def say(self, text: str) -> None:
        """Tell what the program does, for -v."""
        (self.print_error if self.says_on_stderr else self.print)(f"{text}\n")

    def tell(self, text: str) -> None:
        """Tell what is found in a file and changed there, for -v. With -w, that goes to a file."""
        if self.file is None:
            self.say(text)
        else:
            self.file.append(f"{text}\n")

    def warn(self, text: str) -> None:
        if self.quietness < 2 or text.startswith("Error"):
            self.print_error(f"{text}\n")

    def warn_once(self, text: str) -> None:
        if text not in self._warned:
            self._warned.add(text)
            self.warn(text)

    def warn_unless_unwanted(self, text: str) -> None:
        """Print a warning that the option NoWarning may turn off."""
        if not self.is_unwanted(text):
            self.warn(f"Warning: {text}")

    def is_unwanted(self, text: str) -> bool:
        return bool(self.unwanted) and re.search(self.unwanted, text) is not None

    def fail(self, text: str) -> None:
        self.warn(text)
        self.has_failed = True
