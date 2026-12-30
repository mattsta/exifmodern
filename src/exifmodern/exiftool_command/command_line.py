"""Run the commands of a command line one after another.

``-execute`` ends a command, ``-common_args`` is for all of them, and with ``-stay_open`` the
arguments come from a file that goes on to grow, or from a pipe.

Source: exiftool, the loop over commands, and subs ReadStayOpen and Cleanup.
"""

from __future__ import annotations

lazy import os
lazy import re
lazy import sys
lazy import time
lazy from collections.abc import Sequence
lazy from dataclasses import field
lazy from io import BufferedReader, BytesIO

lazy from exifmodern.configuration.loading import Configuration, load_configuration
lazy from exifmodern.configuration.perl_data import PerlDataError, read_perl_data
lazy from exifmodern.exiftool_command.arguments import ArgumentReader, argument_from_line
lazy from exifmodern.exiftool_command.command import Command, finish_options
lazy from exifmodern.exiftool_command.lists import print_lists
lazy from exifmodern.exiftool_command.messages import Messages
lazy from exifmodern.exiftool_command.new_file_values import CommandError
lazy from exifmodern.exiftool_command.reading import run_reading
lazy from exifmodern.exiftool_command.writing import WritingRun
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import standard_input, system_path, words
lazy from exifmodern.table_engine.tables import user_changes
lazy from exifmodern.write_engine.file_system import exists

# how a file with arguments stays open
_CLOSED, _WAITS_FOR_FILE, _IS_READ, _WAITS_FOR_OTHER_FILE = range(4)
_PAUSE = 0.01
_BLOCK = 1 << 16
_STATUS = re.compile(r"\$\{status\}", re.IGNORECASE)
# options that take the next argument, whatever it is. A number may follow those with "#".
_WITH_VALUE = frozenset(
    [
        "-tagsfromfile",
        "-addtagsfromfile",
        "-alltagsfromfile",
        "-@",
        "-api",
        "-c",
        "-coordformat",
        "-config",
        "-csvdelim",
        "-d",
        "-dateformat",
        "-diff",
        "-echo",
        "-echo#",
        "-efile",
        "-efile#",
        "-efile!",
        "-efile#!",
        "-ext",
        "--ext",
        "-ext+",
        "--ext+",
        "-extension",
        "--extension",
        "-extension+",
        "--extension+",
        "-fileorder",
        "-fileorder#",
        "-file#",
        "-geotag",
        "-globaltimeshift",
        "-i",
        "-ignore",
        "-if",
        "-if#",
        "-listitem",
        "-o",
        "-out",
        "-o-",
        "-out-",
        "-p",
        "-printformat",
        "-p-",
        "-printformat-",
        "-password",
        "-require",
        "-sep",
        "-separator",
        "-srcfile",
        "-stay_open",
        "-use",
        "-userparam",
        "-w",
        "-w!",
        "-w+",
        "-w+!",
        "-w!+",
        "-textout",
        "-textout!",
        "-textout+",
        "-textout+!",
        "-textout!+",
        "-tagout",
        "-tagout!",
        "-tagout+",
        "-tagout+!",
        "-tagout!+",
        "-wext",
        "-wm",
        "-writemode",
        "-x",
        "-exclude",
    ]
)
# these differ from the same letters in lower case
_WITHOUT_VALUE = frozenset({"-D", "-P", "-X"})


@dataclass(slots=True)
class CommandLine:
    """The arguments that are left, and what goes on from one command to the next."""

    arguments: list[str]
    _common: list[str] = field(default_factory=list)
    _waiting: list[str] = field(default_factory=list)
    # one command did something without files, so nobody needs help
    _is_helped: bool = False
    _state: int = _CLOSED
    _file_name: str = ""
    _file: BufferedReader | BytesIO | None = None
    _buffer: bytes = b""
    _configuration: Configuration | None = None

    def run(self) -> int:
        """Run all commands, and return the last exit status that is not 0."""
        if not self._load_configurations():
            return 1
        self._take_common()
        status = result = 0
        pauses = False
        while self.arguments or self._common or self._state >= _IS_READ:
            messages = Messages()
            reader = self._reader(messages, has_failed=status != 0)
            status = self._run_one(reader, messages)
            result = status or result
            self._finish(reader, messages, status)
            pauses = pauses or reader.pauses
        self._close()
        if pauses:
            Messages().print_error("-- press RETURN --\n")
            sys.stdin.readline()
        return result

    def _load_configurations(self) -> bool:
        """Take -config at the beginning, or the file in the home directory, and load them.

        Source: ../exiftool/lib/Image/ExifTool.pm, where it loads .ExifTool_config. Return whether
        that worked.
        """
        names: list[str] = []
        while self.arguments and self.arguments[0].lower() == "-config":
            names.append("".join(self.arguments[1:2]))
            del self.arguments[:2]
        is_default = not names
        if is_default:
            home = os.environ.get("EXIFTOOL_HOME") or os.environ.get("HOME") or "."
            default = os.path.join(home, ".ExifTool_config")  # noqa: PTH118
            if not os.path.exists(default):  # noqa: PTH110
                return True
            names = [words(default)]
        sources: list[str] = []
        for name in names:
            if not name:
                # this turns off the default, and all that come later
                break
            if name != "-" and not exists(name):
                # ExifTool goes on without it
                Messages().print_error("Config file not found\n")
                break
            data = standard_input().read() if name == "-" else system_path(name).read_bytes()
            try:
                read_perl_data(data.decode("latin-1"))
            except PerlDataError as error:
                Messages().fail(f"Error: ExifModern cannot use {name}: {error}")
                # nobody asked for the file in the home directory, so go on without it
                return is_default
            sources.append(data.decode("latin-1"))
        if sources:
            self._configuration = load_configuration(*sources)
            changes = user_changes()
            for name in [] if changes is None else changes.missing_tables():
                Messages().print_error(f"Can't find table {name}\n")
        return True

    def _take_common(self) -> None:
        """Take out what follows -common_args."""
        own: list[str] = []
        is_common = has_ended = False
        for argument in self.arguments:
            if argument.lower() == "-common_args" and not has_ended:
                is_common = True
            elif is_common:
                self._common.append(argument)
            else:
                has_ended = has_ended or argument == "--"
                own.append(argument)
        self.arguments = own

    def _reader(self, messages: Messages, *, has_failed: bool) -> ArgumentReader:
        def read_file(name: str) -> bool:
            return self._read_file(name, messages)

        def read_more() -> bool:
            return self._state >= _IS_READ and self._read_more(messages)

        def set_stay_open(value: str) -> None:
            self._set_stay_open(value, messages)

        command = Command()
        if (own := self._configuration) is not None:
            self.arguments[:0] = [words(argument) for argument in own.arguments]
            for name, value in own.options.items():
                if problem := command.options.set(name, value):
                    messages.warn(problem)
        return ArgumentReader(
            self.arguments,
            messages,
            common=self._common,
            waiting=self._waiting,
            has_failed_before=has_failed,
            read_file=read_file,
            read_more=read_more,
            set_stay_open=set_stay_open,
            command=command,
        )

    # --- one command -------------------------------------------------------------------

    def _run_one(self, reader: ArgumentReader, messages: Messages) -> int:
        """Run a command, and return its exit status."""
        reader.read_first()
        if not reader.is_bad:
            reader.read_again()
        command = reader.command
        self._is_helped = reader.is_helped = self._is_helped or reader.is_helped
        if command.lists:
            print_lists(command, messages)
        if reader.is_bad:
            return 1
        has_tags = bool(command.tags) and command.output is None
        has_work = bool(command.files or command.assignments) or has_tags
        if not (has_work or command.asks_for_a_place):
            return self._run_without_files(command, messages, is_helped=reader.is_helped)
        finish_options(command, has_failed_before=reader.has_failed_before)
        if not command.writes:
            return run_reading(command, messages)
        run = WritingRun(command, messages)
        try:
            run.prepare()
            return run.run()
        except CommandError:
            return int(messages.has_failed)

    def _run_without_files(self, command: Command, messages: Messages, *, is_helped: bool) -> int:
        if command.output is not None:
            messages.fail("Nothing to write")
            return 1
        if not is_helped:
            messages.print("Syntax:  exiftool [OPTIONS] FILE\n\n")
            messages.print("Consult the exiftool documentation for a full list of options.\n")
        return int(messages.has_failed)

    def _finish(self, reader: ArgumentReader, messages: Messages, status: int) -> None:
        """Print what comes after a command, and tell a program that waits that it is done."""
        for lines, print_text in (
            (reader.command.stdout_after, messages.print),
            (reader.command.stderr_after, messages.print_error),
        ):
            if lines:
                print_text(_STATUS.sub(str(status), "\n".join(lines) + "\n"))
        # ExifTool leaves the number out if it is not there, and all of it with -q
        if self._state >= _IS_READ and (reader.execute_id or not messages.quietness):
            messages.print(f"{{ready{reader.execute_id or ''}}}\n")

    # --- files with arguments ----------------------------------------------------------

    def _read_file(self, name: str, messages: Messages) -> bool:
        """Take the arguments in a file. Return whether that worked."""
        if self._state == _WAITS_FOR_FILE:
            self._waiting[:] = self.arguments
            self.arguments.clear()
        elif self._state == _WAITS_FOR_OTHER_FILE:
            if name not in {"", "-"} and name == self._file_name:
                self._state = _IS_READ
                messages.warn(f"Ignoring request to switch to the same -stay_open ARGFILE ({name})")
                return True
            self._close()
            self._state = _WAITS_FOR_FILE
        try:
            if self._state == _WAITS_FOR_FILE:
                self._file = standard_input() if name == "-" else _open(name)
                self._file_name, self._buffer, self._state = name, b"", _IS_READ
                self._is_helped = True
                return True
            if name == "-":
                data = standard_input().read()
            else:
                with system_path(name).open("rb") as file:
                    data = file.read()
        except OSError:
            return False
        # only a line feed ends a line in Perl
        lines = data.removeprefix(b"\xef\xbb\xbf").decode("latin-1").split("\n")
        found = (argument_from_line(line) for line in lines)
        self.arguments[:0] = [argument for argument in found if argument is not None]
        return True

    def _set_stay_open(self, value: str, messages: Messages) -> None:
        if value.lower() in {"1", "true"}:
            if self._state == _CLOSED:
                self._state = _WAITS_FOR_FILE
            elif self._state == _IS_READ:
                self._state = _WAITS_FOR_OTHER_FILE
            else:
                messages.warn("-stay_open already active")
        elif value.lower() in {"0", "false"}:
            if self._state >= _IS_READ:
                self._close()
                self.arguments += self._waiting
                self._waiting.clear()
            elif self._state == _CLOSED:
                messages.warn("-stay_open wasn't active")
            self._state = _CLOSED
        else:
            messages.warn("Invalid argument for -stay_open")

    def _close(self) -> None:
        if self._file is not None and self._file_name != "-":
            self._file.close()
        self._file = None

    def _read_more(self, messages: Messages) -> bool:
        """Wait for arguments up to the end of a command, or to another file."""
        found: list[str] = []
        option = ""
        is_value = False
        while True:
            line, newline, rest = self._buffer.partition(b"\n")
            if not newline:
                if not self._read_block(messages):
                    return False
                continue
            self._buffer = rest
            argument = argument_from_line(line.decode("latin-1") + "\n")
            if argument is None:
                continue
            found.append(argument)
            if is_value:
                is_value = False
                if option not in {"-stay_open", "-@"}:
                    continue
            else:
                option, is_value = argument.lower(), _takes_value(argument)
                if not re.fullmatch(r"-execute\d*", option):
                    continue
            self.arguments[:0] = found
            return True

    def _read_block(self, messages: Messages) -> bool:
        assert self._file is not None
        try:
            data = self._file.read1(_BLOCK)
        except OSError:
            messages.warn("Error reading from ARGFILE")
            self._close()
            self._state = _CLOSED
            return False
        if not data and self._file_name == "-":
            # the other program has closed its end of the pipe. ExifTool would go on waiting if
            # standard input is anything else, such as a file, but nothing can come from there.
            self._close()
            self._state = _CLOSED
            return False
        if not data:
            # the file may still grow
            time.sleep(_PAUSE)
        self._buffer += data
        return True


def _open(name: str) -> BufferedReader:
    return system_path(name).open("rb")


def _takes_value(argument: str) -> bool:
    if argument in _WITHOUT_VALUE:
        return False
    option = argument.lower()
    return option in _WITH_VALUE or re.sub(r"\d+(!?)$", r"#\1", option) in _WITH_VALUE


def run_command_line(arguments: Sequence[str]) -> int:
    """Run the commands of ``exiftool`` arguments, and return the exit status."""
    return CommandLine([words(argument) for argument in arguments]).run()
