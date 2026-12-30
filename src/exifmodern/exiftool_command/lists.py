"""The options that print what ExifTool knows, and need no files: -ver, -list, -lang and so on.

Source: ../exiftool/exiftool, TagInfoXML.pm.
"""

from __future__ import annotations

lazy import platform
lazy import re
lazy import sys
lazy from collections.abc import Callable, Iterable, Iterator
lazy from functools import cache

lazy from exifmodern.compatibility import EXIFTOOL_COMPATIBILITY_VERSION, VERSION
lazy from exifmodern.exiftool_command.command import Command
lazy from exifmodern.exiftool_command.geolocation_list import geolocation_list_request
lazy from exifmodern.exiftool_command.messages import Messages
lazy from exifmodern.json_types import JsonObject, JsonValue, load_json_object
lazy from exifmodern.package_resources import generated_index_path
lazy from exifmodern.perl_text import words
lazy from exifmodern.public_api.places import list_geolocation
lazy from exifmodern.table_engine.charsets import encoded_text
lazy from exifmodern.table_engine.escaping import escape_html
lazy from exifmodern.table_engine.file_types import is_supported_name
lazy from exifmodern.table_engine.tables import (
    Translation,
    package_hash,
    tag_table,
    translations,
    user_changes,
)
lazy from exifmodern.write_engine.files import can_write
lazy from exifmodern.write_engine.rules import table_rule

_LINE_LENGTH = 77


def print_lists(command: Command, messages: Messages) -> None:
    """Print each list that a command asks for."""
    for request in command.lists:
        if request.group is not None and "ifd" in request.group.lower():
            messages.warn("Can't list tags for specific IFD")
        elif request.kind == "geo":
            _print_places(command, messages)
        else:
            text = "".join(_text(command, request.kind, request.group))
            # the version may be all that is asked for, and is wanted soon
            messages.print(text if text.isascii() else words(text))


def _text(command: Command, kind: str, group: str | None) -> Iterable[str]:
    is_quiet = command.quietness > 0
    match kind:
        case "ver":
            return _version(command)
        case "x":
            return _tag_tables(command, group)
        case "lang":
            return [list_of_languages(command)]
        case "api":
            options = [f"  {name!s:<17} - {text}\n" for name, text in _pairs("api_options")]
            return ["Available API Options:\n", *options]
    is_long = command.shortness < 0 or command.is_verbose
    return [
        _described(title, names, is_quiet=is_quiet)
        if is_long and names and title.endswith("file extensions")
        else _wrapped(title, names, is_quiet=is_quiet)
        for title, names in _names(kind, group)
    ]


def _version(command: Command) -> list[str]:
    if not command.is_verbose:
        return [f"{VERSION}\n"]
    return [
        f"ExifModern version {VERSION}, as ExifTool {EXIFTOOL_COMPATIBILITY_VERSION}\n",
        f"Python version {platform.python_version()}\n",
        f"Platform: {sys.platform}\n",
    ]


def list_of_languages(command: Command) -> str:
    """Return the languages of -lang."""
    title = "" if command.quietness else "Available languages:\n"
    text = title + "".join(
        f"  {str(code).replace('_', '-')} - {name}\n" for code, name in _pairs("languages")
    )
    if command.escapes_html:
        text = escape_html(text)
    return encoded_text(text, str(command.options.get("Charset") or "UTF8"))


def _print_places(command: Command, messages: Messages) -> None:
    request = geolocation_list_request(
        command.options,
        sort_by_city=bool(command.is_sorted),
        include_title=not command.quietness,
    )
    result = list_geolocation(request)
    if result.warning:
        messages.warn(result.warning)
    charset = str(command.options.get("Charset") or "UTF8")
    messages.print(words(encoded_text(result.rendered_text, charset)))


def _names(kind: str, group: str | None) -> Iterator[tuple[str, list[str]]]:
    """Yield the titles and the names of a list."""
    match kind:
        case "" | "w":
            title = "Writable" if kind else "Available"
            title += f" {group} tags" if group else " tags"
            yield title, _tag_names("writable" if kind else "available", group)
            if not kind and not group:
                shortcuts = package_hash("Image::ExifTool::Shortcuts::Main")
                yield "Command-line shortcuts", sorted({*_strings("shortcuts"), *shortcuts})
        case "f":
            more = [name for name in _own_types() if is_supported_name(name)]
            yield "Supported file extensions", sorted({*_strings("supported"), *more})
        case "r":
            names = {str(name) for name, _ in _pairs("file_types")}
            yield "Recognized file extensions", sorted({*names, *_own_types()})
        case "wf":
            more = [name for name in _own_types() if can_write(name)]
            yield "Writable file extensions", sorted({*_strings("writable_types"), *more})
        case "d":
            yield "Deletable groups", _strings("deletable")
        case "charset":
            yield "Available character sets", _strings("charsets")
        case _:
            family = str(int(kind[1:] or 0))
            groups = _object(_lists()["groups"]).get(family, [])
            assert isinstance(groups, list)
            own = (
                {groups.split(" ")[int(family)] for groups, _ in _own_tags("available")}
                if family in "012"
                else set[str]()
            )
            shown = [str(name) for name in groups]
            # their case does not count
            shown = sorted({*shown, *own}, key=str.lower) if own else shown
            yield f"Groups in family {family}", shown


def _own_types() -> list[str]:
    """Return the extensions of files that a configuration adds."""
    changes = user_changes()
    return [] if changes is None else changes.file_types()


def _own_tags(kind: str) -> Iterator[tuple[str, str]]:
    """Yield the groups and the names of the tags that a configuration adds."""
    changes = user_changes()
    for table_name, tag_id, name in changes.tags() if changes is not None else ():
        for rule in table_rule(tag_table(table_name)).rules(tag_id):
            # ExifTool hides those that are added to its own tables
            is_shown = rule.info.sub_directory is None and not rule.info.has("Hidden")
            if is_shown and (kind == "available" or rule.is_writable):
                yield " ".join(rule.info.group(family) for family in range(3)), name


def _tag_names(kind: str, group: str | None) -> list[str]:
    source = _lists()
    # ExifTool only loads these tags if it is asked for them
    if group is not None and group.lower() == "mwg":
        source = _object(source["mwg"])
    is_wanted = _group_filter(group)
    found: set[str] = set()
    for groups, names in _object(source[kind]).items():
        if is_wanted(groups):
            assert isinstance(names, list)
            found.update(str(name) for name in names)
    found.update(name for groups, name in _own_tags(kind) if is_wanted(groups))
    return sorted(found)


def _group_filter(group: str | None) -> Callable[[str], bool]:
    """Return a function that tells whether tags with some groups are wanted."""
    if group is None:
        return lambda groups: True
    patterns = [_pattern(part) for part in group.split(":")]

    @cache
    def is_wanted(groups: str) -> bool:
        # that of the document, and that of a copy
        names = [*groups.split(" "), "Main", ""]
        return all(any(map(pattern.fullmatch, names)) for pattern in patterns)

    return is_wanted


def _pattern(text: str) -> re.Pattern[str]:
    try:
        return re.compile(text, re.IGNORECASE)
    except re.error:
        return re.compile(re.escape(text), re.IGNORECASE)


def _wrapped(title: str, names: Iterable[str], *, is_quiet: bool) -> str:
    text = "" if is_quiet else f"{title}:\n"
    margin = pad = "" if is_quiet else "  "
    length = 0
    is_empty = True
    for name in names:
        if length + len(name) > _LINE_LENGTH:
            text += "\n"
            length, pad = 0, margin
        text += pad + name
        length += len(name) + 1
        pad = " "
        is_empty = False
    return text + (f"{pad}[empty list]\n" if is_empty else "\n")


def _described(title: str, names: Iterable[str], *, is_quiet: bool) -> str:
    descriptions = {str(name): str(text) for name, text in _pairs("file_types")}
    lines = [] if is_quiet else [f"{title}:"]
    lines.extend(f"  {name:<11} {descriptions[name]}" for name in names)
    return "\n".join(lines) + "\n"


def _tag_tables(command: Command, group: str | None) -> Iterator[str]:
    """Yield the lines of ``-listx``, an XML file of the tags with what they can have."""
    yield "<?xml version='1.0' encoding='UTF-8'?>\n"
    yield f"<!-- Generated by ExifModern for ExifTool {EXIFTOOL_COMPATIBILITY_VERSION} -->\n"
    yield "<taginfo>\n\n"
    is_short = command.shortness > 0
    languages = {} if is_short else _translations(command.language)
    is_wanted = _group_filter(group)
    tables = _tags()["mwg" if group is not None and group.lower() == "mwg" else "tables"]
    assert isinstance(tables, list)
    for table in tables:
        assert isinstance(table, list)
        name, group_0, group_1, group_2, description, tags = table
        assert isinstance(tags, list)
        usual_groups = f"{group_0} {group_1} {group_2}"
        is_open = False
        for tag in tags:
            assert isinstance(tag, list)
            if not is_wanted(str(tag[-1]) or usual_groups):
                continue
            if not is_open:
                is_open = True
                yield f"<table name='{name}' g0='{group_0}' g1='{group_1}' g2='{group_2}'>\n"
                if not is_short:
                    yield f" <desc lang='en'>{description}</desc>\n"
                    for code, known in languages.items():
                        if found := known.get(f"Image::ExifTool::{name}"):
                            text = _escaped(_decoded(found.description))
                            yield f" <desc lang='{code}'>{text}</desc>\n"
            yield from _tag(command, tag, languages)
        if is_open:
            yield "</table>\n\n"
    yield "</taginfo>\n"


def _translations(language: str) -> dict[str, dict[str, Translation]]:
    codes = [str(code) for code, _ in _pairs("languages")]
    wanted = [code for code in codes if code == language] if language else sorted(codes)
    return {code: words for code in wanted if (words := translations(code))}


def _tag(
    command: Command, tag: list[JsonValue], languages: dict[str, dict[str, Translation]]
) -> Iterator[str]:
    identifier, name, index, kind, flags, groups, struct, description, values, _ = tag
    line = f" <tag id='{identifier}' name='{name}'" + (f" index='{index}'" if index else "")
    line += str(kind) + (f"{flags}{groups}{struct}" if command.is_forced else str(groups))
    if command.shortness > 0:
        yield line + "/>\n"
        return
    yield line + ">\n"
    translated = {code: words[str(name)] for code, words in languages.items() if name in words}
    english = _unescaped(str(description))
    others = [
        f"  <desc lang='{code}'>{_escaped(text)}</desc>\n"
        for code, words in translated.items()
        if (text := _decoded(words.description)) and text != english
    ]
    if not (command.language and others):
        yield f"  <desc lang='en'>{description}</desc>\n"
    yield from others
    assert isinstance(values, list)
    for entry in values:
        assert isinstance(entry, list)
        number, pairs = entry
        assert isinstance(pairs, list)
        yield f"  <values index='{number}'>\n" if number else "  <values>\n"
        for pair in pairs:
            assert isinstance(pair, list)
            yield from _value(command, str(pair[0]), str(pair[1]), translated)
        yield "  </values>\n"
    yield " </tag>\n"


def _value(
    command: Command, key: str, value: str, translated: dict[str, Translation]
) -> Iterator[str]:
    yield f"   <key id='{key}'>\n"
    english = _unescaped(value).encode().decode("latin-1")
    others = [
        f"    <val lang='{code}'>{_escaped(_decoded(other))}</val>\n"
        for code, words in translated.items()
        if (other := words.values.get(english)) is not None and other != english
    ]
    if not (command.language and others):
        yield f"    <val lang='en'>{value}</val>\n"
    yield from others
    yield "   </key>\n"


_ESCAPES = {"&": "&amp;", ">": "&gt;", "<": "&lt;", "'": "&#39;", '"': "&quot;"}


def _escaped(text: str) -> str:
    return re.sub("[&><'\"]", lambda found: _ESCAPES[found[0]], text)


def _decoded(text: str) -> str:
    """Return a translation as text: the tables have it as Perl does, a character for a byte."""
    return text.encode("latin-1").decode()


def _unescaped(text: str) -> str:
    if "&" not in text:
        return text
    for character, escape in reversed(_ESCAPES.items()):
        text = text.replace(escape, character)
    return text


@cache
def _lists() -> JsonObject:
    return load_json_object(generated_index_path("lists"))


@cache
def _tags() -> JsonObject:
    return load_json_object(generated_index_path("tags"))


def _object(value: JsonValue) -> JsonObject:
    assert isinstance(value, dict)
    return value


def _strings(name: str) -> list[str]:
    value = _lists()[name]
    assert isinstance(value, list)
    return [str(item) for item in value]


def _pairs(name: str) -> list[list[JsonValue]]:
    value = _lists()[name]
    assert isinstance(value, list)
    return [item for item in value if isinstance(item, list)]
