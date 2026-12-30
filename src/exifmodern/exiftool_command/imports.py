"""Read CSV and JSON files that have the tags for other files.

Source: lib/Image/ExifTool/Import.pm.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Iterator
lazy from contextlib import suppress

lazy from exifmodern.exiftool_command.command import FileValues, ImportedValue
lazy from exifmodern.table_engine.charsets import recode_text
lazy from exifmodern.table_engine.xmp import decode_base64

_BYTE_ORDER_MARK = "\xef\xbb\xbf"
_LINE_END = re.compile(r"\r\n|\r|\n")
_TAG_NAME = re.compile(r"([-_0-9A-Z]+:)*[-_0-9A-Z]+#?", re.IGNORECASE)
_QUOTES_AT_END = re.compile(r'("+)\s*$')
_JSON_TEXT = re.compile(r'((?:[^"\\]|\\.)*)"', re.DOTALL)
_JSON_WORD = re.compile(r"[^\s:,}\]]+")
_JSON_ESCAPES = {"t": "\t", "n": "\n", "r": "\r", "b": "\b", "f": "\f"}
# UTF-16 has zeros
_NOT_UTF8 = " (doesn't look like UTF-8)"
_FIRST_PART = 64
_BASE64 = re.compile(r"base64:[A-Za-z0-9+/]*={0,2}")


# --- CSV ----------------------------------------------------------------------------------------


def read_csv(
    text: str, database: dict[str, FileValues], missing: str | None, delimiter: str
) -> str:
    """Add the lines of a CSV file to a database. Return what is wrong, or an empty text.

    A tag whose value is ``missing`` is to be deleted.
    """
    names: list[str] = []
    is_found = False
    for values in _csv_rows(text, delimiter):
        if not names:
            names, problem = _csv_names(values)
            if problem:
                return problem
            continue
        row: FileValues = {
            name: None if value == missing else value
            for name, value in zip(names, values, strict=False)
            if value or missing == ""
        }
        if file := row.get("SourceFile"):
            database[str(file)] = row
            is_found = True
    return "" if is_found else "No SourceFile column in CSV file"


def _csv_names(values: list[str]) -> tuple[list[str], str]:
    names: list[str] = []
    for value in values:
        # an empty name is that of a comma too much
        if not value:
            break
        name = value if names else value.removeprefix(_BYTE_ORDER_MARK)
        if not _TAG_NAME.fullmatch(name):
            if "\0" in name:
                return names, f"Format error in CSV file{_NOT_UTF8}"
            return names, f"Invalid tag name '{name}' in CSV file"
        names.append(name)
    if not names:
        return names, "No tags found in CSV file"
    if names[0].lower() == "sourcefile":
        names[0] = "SourceFile"
    return names, ""


def _csv_rows(text: str, delimiter: str) -> Iterator[list[str]]:
    """Yield the values of each line. One in quotes may go on in the next line."""
    ending = _LINE_END.search(text)
    lines = iter(text.splitlines(keepends=True) if ending is None else _lines(text, ending[0]))
    for line in lines:
        tokens = _split(line, delimiter)
        values: list[str] = []
        while tokens:
            value = tokens.pop(0).lstrip(" ")
            if not value.startswith('"'):
                values.append(value.rstrip(" \n\r"))
                continue
            value = value[1:]
            while not _is_closed(value):
                if tokens:
                    value += delimiter + tokens.pop(0)
                    continue
                following = next(lines, None)
                if following is None:
                    break
                tokens = _split(following, delimiter)
                if not tokens:
                    break
                value += tokens.pop(0)
            values.append(re.sub(r'"\s*$', "", value).replace('""', '"'))
        yield values


def _lines(text: str, ending: str) -> Iterator[str]:
    start = 0
    while start < len(text):
        end = text.find(ending, start)
        end = len(text) if end < 0 else end + len(ending)
        yield text[start:end]
        start = end


def _split(line: str, delimiter: str) -> list[str]:
    """Split a line. Perl's function split leaves out empty parts at the end."""
    parts = line.split(delimiter)
    while parts and not parts[-1]:
        parts.pop()
    return parts


def _is_closed(value: str) -> bool:
    found = _QUOTES_AT_END.search(value)
    return found is not None and len(found[1]) % 2 == 1


# --- JSON ---------------------------------------------------------------------------------------


class _JsonError(Exception):
    pass


class _NoValue(Exception):
    """There is a closing bracket or a comma where a value could be."""


class _JsonReader:
    """Reads JSON as ExifTool does, which takes some text that is not right."""

    def __init__(self, text: str, charset: str) -> None:
        self._text = text.removeprefix(_BYTE_ORDER_MARK)
        self._position = 0
        self._charset = charset

    def _character(self) -> str:
        """Return the next character that is not a space."""
        found = re.compile(r"\S").search(self._text, self._position)
        if found is None:
            raise _JsonError
        self._position = found.end()
        return found[0]

    def value(self) -> ImportedValue:
        character = self._character()
        if character == "{":
            return self._object()
        if character == "[":
            return self._list()
        if character == '"':
            return self._string()
        if character in "]},":
            self._position -= 1
            raise _NoValue
        found = _JSON_WORD.match(self._text, self._position)
        self._position = found.end() if found else self._position
        if self._position >= len(self._text):
            raise _JsonError
        return character + (found[0] if found else "")

    def _object(self) -> ImportedValue:
        fields: dict[str, ImportedValue] = {}
        while True:
            try:
                name = self.value()
            except _NoValue:
                pass
            else:
                if self._character() != ":":
                    raise _JsonError
                try:
                    fields[str(name)] = self.value()
                except _NoValue as error:
                    raise _JsonError from error
            following = self._character()
            if following == "}":
                return fields
            if following != ",":
                raise _JsonError

    def _list(self) -> ImportedValue:
        items: list[ImportedValue] = []
        while True:
            with suppress(_NoValue):
                items.append(self.value())
            following = self._character()
            if following == "]":
                return items
            if following != ",":
                raise _JsonError

    def _string(self) -> str:
        found = _JSON_TEXT.match(self._text, self._position)
        if found is None:
            raise _JsonError
        self._position = found.end()
        text = re.sub(r"\\u([0-9a-f]{4})", self._encoded, found[1], flags=re.IGNORECASE)
        text = re.sub(
            r"\\(.)", lambda part: _JSON_ESCAPES.get(part[1], part[1]), text, flags=re.DOTALL
        )
        if _BASE64.fullmatch(text) and len(text) % 4 == 3:
            return decode_base64(text.removeprefix("base64:"))
        return text

    def _encoded(self, found: re.Match[str]) -> str:
        character = chr(int(found[1], 16)).encode("utf-8", "surrogatepass").decode("latin-1")
        return recode_text(character, "UTF8", self._charset, "MM")


def read_json(text: str, database: dict[str, FileValues], missing: str | None, charset: str) -> str:
    """Add the objects of a JSON file to a database. Return what is wrong, or an empty text."""
    try:
        content = _JsonReader(text, charset).value()
    except _JsonError, _NoValue:
        content = None
    objects = content if isinstance(content, list) else [content]
    if not isinstance(content, (list, dict)):
        hint = _NOT_UTF8 if "\0" in text[:_FIRST_PART] else ""
        return f"Format error in JSON file{hint}"
    is_found = False
    for item in objects:
        if not isinstance(item, dict):
            continue
        if "SourceFile" not in item:
            name = next((key for key in item if key.lower() == "sourcefile"), "")
            item["SourceFile"] = item.pop(name) if name else "*"
        if missing is not None:
            for key, value in item.items():
                item[key] = None if value == missing else value
        database[str(item["SourceFile"])] = item
        is_found = True
    return "" if is_found else "No valid JSON objects in JSON file"
