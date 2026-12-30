"""XMP structures: their text, and whether they fit their definition.

Source: lib/Image/ExifTool/XMPStruct.pl, subs InflateStruct and CheckStruct.
"""

from __future__ import annotations

lazy import re
lazy from dataclasses import field, replace
lazy from functools import cache

lazy from exifmodern.json_types import JsonObject
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.table_engine.numbers import ValueFormatError
lazy from exifmodern.table_engine.tables import (
    TagTable,
    package_hash,
    shared_value,
    tag_info_from_json,
)
lazy from exifmodern.table_engine.xmp import decode_base64
lazy from exifmodern.write_engine.conversions import (
    ConversionError,
    NewItem,
    ValueKind,
    convert_back,
)
lazy from exifmodern.write_engine.dispatch import checked_value
lazy from exifmodern.write_engine.languages import split_language
lazy from exifmodern.write_engine.new_values import NewValues
lazy from exifmodern.write_engine.rules import WriteRule, rule_from_json
lazy from exifmodern.write_engine.tag_names import find_writable_tags
lazy from exifmodern.write_engine.xmp_values import check_plain_xmp

_NAME = re.compile(r"\s*([-\w:.]+#?)\s*=", re.ASCII)
_JSON_NAME = re.compile(r'\s*"(.*?)"\s*:', re.DOTALL)
_JSON_NUMBER = re.compile(r"[+-]?(?=\d|\.\d)\d*(\.\d*)?([Ee]([+-]?\d+))?", re.ASCII)
_JSON_ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}
_LONGEST_SHOWN = 30
_AVOIDED = 10


# --- text ------------------------------------------------------------------------------------


class TextParser:
    """Reads ``{field=value,other=[a,b]}``, or JSON. Keeps the first thing that is wrong."""

    def __init__(self, text: str, *, is_json: bool = False) -> None:
        self._text = text
        self._position = 0
        self._is_json = is_json
        self.warning = ""

    def parse(self, closing: str = "") -> NewItem:
        """Return the next value. One that is not in brackets ends before ``closing``."""
        if self._takes(r"\s*\{"):
            return self._structure()
        if self._takes(r"\s*\["):
            items: list[NewItem] = [self.parse("]")]
            while self._takes(r"\s*,"):
                items.append(self.parse("]"))
            if not self._takes(r"\s*\]"):
                self._warn("Missing closing bracket for list")
            return items
        self._takes(r"\s+")
        return self._json_value() if self._is_json else self._plain(closing)

    def _structure(self) -> NewItem:
        fields: dict[str, NewItem] = {}
        pattern = _JSON_NAME if self._is_json else _NAME
        while found := pattern.match(self._text, self._position):
            self._position = found.end()
            fields[found[1]] = self.parse("}")
            if not self._takes(r"\s*,"):
                break
        if not self._takes(r"\s*\}"):
            if rest := self._text[self._position :]:
                rest = re.split(r"[\r\n]", rest.lstrip())[0]
                rest = rest[:27] + "..." if len(rest) > _LONGEST_SHOWN else rest
                self._warn(f"Invalid structure field at '{rest}'")
            else:
                self._warn("Missing closing brace for structure")
        return fields

    def _plain(self, closing: str) -> str:
        """Read up to a delimiter. ``|`` stands before a character that is meant as it is."""
        text, value = self._text, ""
        ends = {",", "|", closing}
        while self._position < len(text):
            character = text[self._position]
            if character in ends and character != "|":
                break
            if character == "|":
                self._position += 1
                character = text[self._position : self._position + 1]
            value += character
            self._position += 1
        return value

    def _json_value(self) -> str:
        if self._takes('"'):
            return self._json_text()
        if found := re.compile(r"(true|false)\b").match(self._text, self._position):
            self._position = found.end()
            return f'"{found[1].capitalize()}"'
        if found := _JSON_NUMBER.match(self._text, self._position):
            self._position = found.end()
            return found[0]
        self._warn("Unknown JSON object")
        return '""'

    def _json_text(self) -> str:
        found = re.compile(r'((?:[^"\\]|\\.)*)"', re.DOTALL).match(self._text, self._position)
        if found is None:
            return ""
        self._position = found.end()
        if found[1].startswith("base64:"):
            return decode_base64(found[1].removeprefix("base64:"))
        return re.sub(r"\\(.)", lambda part: _JSON_ESCAPES.get(part[1], part[0]), found[1])

    def _takes(self, pattern: str) -> bool:
        found = re.compile(pattern).match(self._text, self._position)
        if found:
            self._position = found.end()
        return found is not None

    def _warn(self, text: str) -> None:
        self.warning = self.warning or text


# --- definitions -----------------------------------------------------------------------------


@dataclass(slots=True, eq=False)
class Structure:
    """The definition of a structure, with rules for its fields."""

    name: str
    # None if a field can be any XMP tag
    namespace: str | None
    type_name: str
    _fields: JsonObject
    _table: TagTable
    _rules: dict[str, WriteRule] = field(default_factory=dict)

    @property
    def field_names(self) -> list[str]:
        return [*self._fields]

    def find(self, name: str) -> tuple[str, WriteRule] | None:
        """Return a field and its name in the right case, or one that is made for the name."""
        if known := self._own(name):
            return known
        if self.namespace is None:
            return self._any_tag(name)
        source, code = split_language(name)
        found = self._own(source) if code is not None else None
        if found is None or found[1].text("Writable") != "lang-alt":
            return None
        if not code:
            return name, found[1]
        return f"{found[0]}-{code}", replace(found[1], language=code, source=found[1])

    def field(self, name: str) -> WriteRule | None:
        """Return a field by its name in the right case."""
        found = self.find(name)
        return found[1] if found is not None and found[0] == name else None

    def flattened_field(self, name: str) -> WriteRule | None:
        """Return a field by what it adds to the ID of the structure in the ID of its own tag."""
        key = next((key for key in self._fields if upper_first(key) == name), None)
        return None if key is None else self.field(key)

    def owns(self, rule: WriteRule) -> bool:
        """Whether a field belongs to this structure, and is not any tag that can be in it."""
        return rule.info.table is self._table

    def _own(self, name: str) -> tuple[str, WriteRule] | None:
        if name not in self._fields:
            matching = [key for key in self._fields if key.lower() == name.lower()]
            if not matching:
                return None
            # one in lower case comes first
            name = max(matching)
        if name not in self._rules:
            properties = self._fields[name]
            assert isinstance(properties, dict)
            info = tag_info_from_json(self._table, name, {"Name": name, **properties})
            self._rules[name] = rule_from_json(info, properties)
        return name, self._rules[name]

    def _any_tag(self, name: str) -> tuple[str, WriteRule] | None:
        group, colon, tag = name.rpartition(":")
        group = group.lower() if colon and group != "XMP" else ""
        code: str | None = None
        rules = find_writable_tags(tag)
        if not rules:
            tag, code = split_language(tag)
            rules = find_writable_tags(tag) if code is not None else []
        best: WriteRule | None = None
        best_priority = 0
        for rule in rules:
            if rule.info.group(0) != "XMP" or (group and group != rule.info.group(1).lower()):
                continue
            if code is not None and rule.text("Writable") != "lang-alt":
                continue
            priority = int(rule.info.text("Priority") or 0) or 1
            priority -= _AVOIDED if rule.info.has("Avoid") else 0
            if best is None or priority > best_priority:
                best, best_priority = rule, priority
        if best is None:
            return None
        shown = f"{best.info.group(1)}:{best.info.name}" if group else best.info.name
        if code:
            return f"{shown}-{code}", replace(best, language=code, source=best)
        return shown, best


# the URIs of namespaces that only structures have, by their prefixes
_STRUCTURE_NAMESPACES: dict[str, str] = {}


def namespace_uri(prefix: str) -> str:
    """Return the URI of a namespace, or an empty string. Source: XMP.pm, sub RegisterNamespace."""
    known = package_hash("Image::ExifTool::XMP::nsURI").get(prefix)
    return known or _STRUCTURE_NAMESPACES.get(prefix, "")


@cache
def structure(reference: str) -> Structure:
    """Return the definition that a rule refers to."""
    data = shared_value(reference)
    assert isinstance(data, dict)
    space, fields = data.get("NAMESPACE"), data.get("fields")
    if isinstance(space, dict):
        # a prefix with its URI
        _STRUCTURE_NAMESPACES.update((prefix, str(uri)) for prefix, uri in space.items())
        space = next(iter(space))
    namespace = str(space) if space else None
    name = str(data.get("STRUCT_NAME") or f"XMP {namespace or ''}")
    groups: JsonObject = {"0": "XMP", "1": f"XMP-{namespace or ''}", "2": "Unknown"}
    return Structure(
        name=name,
        namespace=namespace,
        type_name=str(data.get("TYPE") or ""),
        _fields={key: value for key, value in fields.items() if key != "GROUPS"}
        if isinstance(fields, dict)
        else {},
        _table=TagTable(name, {"GROUPS": groups, "TAGS": {}}),
    )


def structure_of(rule: WriteRule) -> Structure | None:
    """Return the structure that a tag is, or ``None``."""
    entry = rule.properties.get("Struct")
    return structure(str(entry["ref"])) if isinstance(entry, dict) else None


# --- checks ----------------------------------------------------------------------------------


def check_structure(
    values: NewValues, rule: WriteRule, value: NewItem, kind: ValueKind = "PrintConv"
) -> NewItem:
    """Return a structure, or a list of them, as it can be written. Source: sub CheckXMP."""
    definition = structure_of(rule)
    assert definition is not None
    is_json = values.option("StructFormat") not in {"", "0"}
    warning = ""

    def inflated(text: str) -> NewItem:
        nonlocal warning
        parser = TextParser(text, is_json=is_json)
        parsed = parser.parse()
        warning = parser.warning or warning
        return parsed

    if isinstance(value, str):
        value = inflated(value)
        if value == "":
            return {}
    if isinstance(value, str):
        raise ValueFormatError("Improperly formed structure")
    if isinstance(value, dict):
        result: NewItem = _checked(values, definition, value, kind)
    else:
        if not rule.info.has("List"):
            raise ValueFormatError("Not a list tag")
        items: list[NewItem] = []
        for item in value:
            if isinstance(item, dict):
                items.append(_checked(values, definition, item, kind))
                continue
            parsed = inflated(item) if isinstance(item, str) else ""
            if not isinstance(parsed, dict):
                raise ValueFormatError("Improperly formed structure")
            items.append(parsed)
        result = items
    values.check_warning = warning or values.check_warning
    return result


def _checked(
    values: NewValues, definition: Structure, fields: dict[str, NewItem], kind: ValueKind
) -> dict[str, NewItem]:
    """Leave out the fields that cannot be written, and warn of the last one."""
    copy: dict[str, NewItem] = {}
    warning = ""
    for key in sorted(fields):
        try:
            if (
                field_value := _checked_field(values, definition, key, fields[key], kind)
            ) is not None:
                copy[field_value[0]] = field_value[1]
        except ValueFormatError as error:
            warning = str(error)
    if warning and not copy:
        raise ValueFormatError(warning)
    values.check_warning = warning or values.check_warning
    return copy


def _checked_field(
    values: NewValues, definition: Structure, key: str, value: NewItem, usual: ValueKind
) -> tuple[str, NewItem] | None:
    name = key.removesuffix("#")
    # "#" after a name turns off its print conversion
    kind: ValueKind = usual if name == key else "ValueConv"
    found = definition.find(name)
    if found is None:
        is_any = definition.namespace is None
        what = "a writable XMP tag" if is_any else f"a field of {definition.name}"
        raise ValueFormatError(f"'{name}' is not {what}")
    tag, rule = found
    inner, place = structure_of(rule), f"{tag} in {definition.name}"
    if isinstance(value, dict):
        if inner is None:
            raise ValueFormatError(f"{tag} is not a structure in {definition.name}")
        return tag, _checked(values, inner, value, usual)
    if isinstance(value, list):
        if not rule.info.has("List"):
            raise ValueFormatError(f"{tag} is not a list in {definition.name}")
        items: list[NewItem] = []
        for item in value:
            if isinstance(item, dict):
                if inner is None:
                    raise ValueFormatError(f"{tag} is not a structure in {definition.name}")
                items.append(_checked(values, inner, item, usual))
            elif isinstance(item, list):
                raise ValueFormatError(f"Invalid value for {place}")
            elif inner is not None:
                if item.strip():
                    raise ValueFormatError(f"{tag} items are not valid structures")
                items.append({})
            else:
                items.append(_checked_text(values, definition, tag, rule, item, kind) or "")
        return tag, items
    if inner is not None:
        raise ValueFormatError(f"Improperly formed structure in {definition.name} {tag}")
    text = _checked_text(values, definition, tag, rule, value, kind)
    if text is None:
        return None
    return tag, [text] if rule.info.has("List") else text


def _checked_text(
    values: NewValues, definition: Structure, tag: str, rule: WriteRule, text: str, kind: ValueKind
) -> str | None:
    try:
        converted = convert_back(values.session, rule, text, kind, "")
        if not definition.owns(rule):
            # the check of its own table comes first, so its character set is converted twice
            converted = checked_value(values, rule, converted, kind)
    except ConversionError as error:
        message = error.message(f"{definition.name}:{tag}")
        if message:
            raise ValueFormatError(message) from error
        return None
    assert isinstance(converted, str)
    try:
        return check_plain_xmp(values, rule, converted, "PrintConv")
    except ValueFormatError as error:
        raise ValueFormatError(f"{error} in {definition.name} {tag}") from error
