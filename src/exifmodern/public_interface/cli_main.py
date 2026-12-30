"""The command ``exifmodern``, which takes the arguments of ``exiftool`` or has a subcommand."""

from __future__ import annotations

lazy import os
lazy import sys
lazy from collections.abc import Sequence
lazy from pathlib import Path

lazy from exifmodern.exiftool_command.command_line import run_command_line
lazy from exifmodern.public_interface.read_command import (
    READ_HELP,
    ReadCommandError,
    exiftool_arguments,
)
lazy from exifmodern.public_interface.subcommands import run_subcommand

SUBCOMMANDS = {
    "read": "read metadata from files, with the options of exiftool",
    "inspect": "tell how files are made up, as JSON",
    "write": "write metadata, and print the result as JSON",
    "privacy": "remove what files tell about their owner, and check the result",
    "server": "take commands from other programs on this computer",
    "capabilities": "tell what the program can do",
    "tag-lookup": "find tags by name, and which can be written",
    "listgeo": "list the cities of the geolocation database",
    "package-data": "tell where the data of the package is",
}
_HELP = frozenset({"-h", "-help", "--help"})


def main(argv: Sequence[str] | None = None) -> int:
    """Run the program, and return its exit status.

    Without arguments from the caller, this is the whole process, and it ends here. Python would
    first take apart all modules and tables one by one. Nothing needs that: files are closed where
    they are written, and there are no threads or functions that wait for the end.
    """
    if argv is not None:
        return _status(argv)
    status = _status(sys.argv[1:])
    if sys.stderr is not None:
        sys.stderr.flush()
    os._exit(status)


def _status(argv: Sequence[str]) -> int:
    arguments = [*argv]
    try:
        status = _run(arguments)
        sys.stdout.flush()
    except BrokenPipeError:
        # nobody reads the output any more, and Python would complain at the end
        # It stays open, as standard output does.
        sys.stdout = Path(os.devnull).open("w", encoding="utf-8")  # noqa: SIM115
        return 0
    except KeyboardInterrupt:
        # Ctrl-C: whoever pressed it knows why the program ends
        return 1
    return status


def _run(arguments: list[str]) -> int:
    name = arguments[0] if arguments else ""
    if name in SUBCOMMANDS and name != "read":
        return run_subcommand(name, arguments[1:])
    if name == "read":
        del arguments[0]
        if arguments and arguments[0] in _HELP:
            sys.stdout.write(READ_HELP)
            return 0
        try:
            arguments = exiftool_arguments(arguments)
        except ReadCommandError as error:
            print(f"exifmodern read: error: {error}", file=sys.stderr)
            return 2
    if not arguments or (len(arguments) == 1 and arguments[0] in _HELP):
        sys.stdout.write(_help_text())
        return 0
    return run_command_line(arguments)


def _help_text() -> str:
    rows = "\n".join(f"    {name:<16}{text}" for name, text in SUBCOMMANDS.items())
    return (
        "usage: exifmodern [OPTIONS] FILE ...\n"
        "       exifmodern COMMAND ...\n"
        "\n"
        "Read, inspect and write the metadata of files.\n"
        "\n"
        "The options are those of exiftool, such as -j, -G1 or -Artist=me. Its documentation\n"
        "has all of them: https://exiftool.org/exiftool_pod.html\n"
        "\n"
        "commands:\n"
        f"{rows}\n"
        "\n"
        "Each command has the option --help.\n"
    )


if __name__ == "__main__":
    raise SystemExit(main())
