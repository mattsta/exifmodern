"""Make names of files from formats such as ``%d%f_%c.%e``.

Source: exiftool, subs FilenameSPrintf, NextUnusedFilename and Num2Alpha.
"""

from __future__ import annotations

lazy import os
lazy import re
lazy from collections import Counter
lazy from collections.abc import Sequence
lazy from dataclasses import field

lazy from exifmodern.given_path import split_name
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import system_name
lazy from exifmodern.read_graph_runtime.file_tags import FileTags
lazy from exifmodern.write_engine.file_system import exists
lazy from exifmodern.write_engine.tag_text import MissingTagError, TagText

_HAS_PART = re.compile(r"%[-+]?\d*[.:]?\d*[lu]?[dDfFeEtgso]", re.ASCII)
_PART = re.compile(r"%([-+]?)(\d*)([.:]?)(\d*)([lu]?)([dDfFeEtgso])((?<=g)\d)?", re.ASCII)
_HAS_NUMBER = re.compile(r"%[-+]?\d*[.:]?\d*[lun]?[cC]", re.ASCII)
_NUMBER = re.compile(r"%([-+]?)(\d*)([.:]?)(\d*)([lun]?)([cC])", re.ASCII)
_FILE_PARTS = re.compile(r"(.*?)([^/]*?)(\.[^./]*)?", re.DOTALL)
_SEPARATORS = {"-": "-", "+": "_", "": ""}


@dataclass(frozen=True, slots=True)
class TagParts:
    """What a name may have of a tag that gets a file: %t, %g, %s and %o."""

    name: str
    groups: Sequence[str]
    extension: str
    original_name: str = ""


def file_name_from_format(
    pattern: str, file: str | None = None, tag: TagParts | None = None
) -> str | None:
    """Return a name for a file, or ``None`` if the format needs one and there is none."""
    if not _HAS_PART.search(pattern):
        return pattern
    if file is None:
        return None
    found = _FILE_PARTS.fullmatch(file)
    assert found is not None
    directory, name, extension = found[1], found[2], found[3] or ""
    parts = {
        "d": directory,
        "D": directory.rstrip("/"),
        "f": name,
        "F": name + extension,
        "e": extension[1:],
        "E": extension,
    }
    if tag is not None:
        # some programs store the folder as well
        original = re.sub(r"^.*[/\\]", "", tag.original_name, flags=re.DOTALL)
        parts |= {"t": tag.name, "s": tag.extension, "o": original}
        parts |= {f"g{family}": group for family, group in enumerate(tag.groups)}
    result = _PART.sub(lambda code: _part(code, parts), pattern)
    # a double slash is only fine at the beginning
    return re.sub(r"(?<!^)//", "/", result)


def _part(code: re.Match[str], parts: dict[str, str]) -> str:
    sign, separator, letter = code[1], code[3], code[6]
    if letter == "g":
        letter = f"g{int(code[7] or 0)}"
    text = parts.get(letter, "")
    skipped = int(code[4] or 0)
    by_level = letter in "dD" and separator == ":"
    items = _levels(text) if by_level else [*text]
    if skipped >= len(items):
        return ""
    width = int(code[2]) if code[2] else len(items) - skipped
    width = min(width, len(items) - skipped)
    start = len(items) - width - skipped if sign == "-" else skipped
    chosen = items[start : start + width]
    if by_level and items:
        shown = "/".join(chosen) + ("" if letter == "D" else "/")
    else:
        shown = "".join(chosen)
    if code[5]:
        shown = shown.upper() if code[5] == "u" else shown.lower()
    return shown


def _levels(text: str) -> list[str]:
    levels = text.split("/")
    while levels and not levels[-1]:
        levels.pop()
    return levels


def _letters(number: int) -> str:
    """Return a, b, ... z, aa, ab ... for the numbers from 0."""
    letters = chr(97 + number % 26)
    while number >= 26:
        number = number // 26 - 1
        letters = chr(97 + number % 26) + letters
    return letters


@dataclass(slots=True)
class FileNumbers:
    """Counts files, for the codes %c and %C, and knows which names are taken."""

    # of all files, and of those in the directory of the last one
    number: int = 0
    number_in_directory: int = 0
    _directories: Counter[str] = field(default_factory=Counter)
    # names that files got or would get, and those that they had. For TestName.
    used: dict[str, bool] = field(default_factory=dict)

    def count(self, file: str) -> None:
        self.number += 1
        directory, _ = split_name(file)
        self._directories[directory] += 1
        self.number_in_directory = self._directories[directory]

    def is_taken(self, name: str) -> bool:
        if name in self.used:
            return self.used[name]
        return exists(name, for_writing=True)

    def unused_name(self, pattern: str, allowed: str | None = None) -> str:
        """Return the first name for a format that no file has. ``allowed`` may be used again."""
        if not _HAS_NUMBER.search(pattern):
            return pattern
        copy = 0
        previous: str | None = None
        while True:
            name = self._numbered(pattern, copy)
            if not self.is_taken(name):
                return name
            if allowed is not None:
                if name == allowed:
                    return name
                if _absolute(name) == _absolute(allowed):
                    return allowed
            if name == previous:
                return name
            previous = name
            copy += 1

    def _numbered(self, pattern: str, copy: int) -> str:
        def number(code: re.Match[str]) -> str:
            sign, separator, kind = code[1], code[3], code[5]
            width, second = int(code[2] or 0), int(code[4] or 0)
            before = ""
            if code[6] == "C":
                if copy and separator == ":":
                    if sign == "-":
                        self.number_in_directory += 1
                    else:
                        self.number += 1
                counted = self.number_in_directory if sign == "-" else self.number
                shown, width = width + counted - 1, second
            else:
                if not (separator or copy):
                    return ""
                shown, width = copy, max(width, second)
                before = _SEPARATORS[sign]
            if kind and kind != "n":
                letters = _letters(shown).rjust(width, "a")
                return before + (letters.upper() if kind == "u" else letters)
            value = shown + bool(kind)
            return before + (f"{value:0{width}d}" if width else str(value))

        return _NUMBER.sub(number, pattern)


def _absolute(name: str) -> str:
    return os.path.realpath(system_name(name))


def other_file_name(pattern: str, file: str, tags: FileTags) -> str | None:
    """Return the name for -file1, which may have tags of the main file, or ``None``.

    ``@`` stands for the main file. A tag that is not there gives a warning.
    """
    name: str | None = file
    if pattern != "@":
        # a dollar sign in the name of the file is not that of a tag
        name = file_name_from_format(pattern, file.replace("$", "$$"))
    if name is None or "$" not in name:
        return name
    try:
        return TagText(tags, tags.keys, lambda problem: None).insert(name)
    except MissingTagError as error:
        tags.session.warn(str(error), 2)
        return None
