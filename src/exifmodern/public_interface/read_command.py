"""The command ``exifmodern read``: the options of exiftool, and some longer names for them."""

from __future__ import annotations

lazy from collections.abc import Sequence

# what each value of --format is for exiftool
_FORMATS: dict[str, tuple[str, ...]] = {
    "text": (),
    "json": ("-j",),
    "xml": ("-X",),
    "csv": ("-csv",),
    "tab": ("-t",),
    "html": ("-h",),
    "php": ("-php",),
    "html_dump": ("-htmlDump",),
}
_LONG_NAMES = {
    "--group-names": "-G",
    "--allow-duplicates": "-a",
    "--short-names": "-s",
    "--very-short": "-S",
    "--veryShort": "-S",
    "--veryshort": "-S",
    "--recursive": "-r",
    "--csv-delim": "-csvDelim",
    # exiftool tells the table of each tag if -t is there as well as -X
    "--xml-table-metadata": "-t",
}
_TAG_OPTIONS = frozenset({"-tag", "--tag"})

READ_HELP = """\
usage: exifmodern read [OPTIONS] FILE ...

Read metadata from files. All options of exiftool work: https://exiftool.org/exiftool_pod.html

These names are for this command only:
    --format FORMAT        text, json, xml, csv, tab, html, php or html_dump
    --tag TAG, -tag TAG    show this tag; may be repeated
    --group-names          show the group of each tag, as -G
    --allow-duplicates     show tags that are there more than once, as -a
    --short-names          show names instead of descriptions, as -s
    --very-short           show names without columns, as -S
    --recursive            read the folders in folders, as -r
    --csv-delim TEXT       what is between the values of -csv, as -csvDelim
    --xml-table-metadata   tell the table of each tag in XML, as -t with -X

Often used options of exiftool:
    -j  -X  -csv           JSON, XML or CSV
    -G1  -a  -s            groups, duplicates, short names
    -n                     values as numbers, without conversions
    -TAG  --TAG            show or leave out a tag
    -ext EXT  -r           choose files, and read folders in folders
"""


class ReadCommandError(ValueError):
    """An option of this command has no value, or a wrong one."""


def exiftool_arguments(arguments: Sequence[str]) -> list[str]:
    """Return arguments of ``exifmodern read`` as exiftool has them."""
    result: list[str] = []
    remaining = iter(arguments)
    for argument in remaining:
        if argument == "--":
            return [*result, argument, *remaining]
        name, equals, value = argument.partition("=")
        if name in _LONG_NAMES:
            result.append(_LONG_NAMES[name])
            if equals:
                result.append(value)
        elif name == "--format" or argument in _TAG_OPTIONS or (name == "--tag" and equals):
            given = value if equals else next(remaining, None)
            if given is None:
                raise ReadCommandError(f"argument {name}: expected one argument")
            result += _format(given) if name == "--format" else (f"-{given}",)
        else:
            result.append(argument)
    return result


def _format(name: str) -> tuple[str, ...]:
    if name not in _FORMATS:
        choices = ", ".join(_FORMATS)
        raise ReadCommandError(f"argument --format: {name!r} is none of: {choices}")
    return _FORMATS[name]
