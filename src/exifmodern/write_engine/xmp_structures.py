"""Delete and add structures in XMP.

Source: lib/Image/ExifTool/XMPStruct.pl, subs DeleteStruct, AddNewStruct and AddNewTag.
"""

from __future__ import annotations

lazy import re
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.tables import package_hash
lazy from exifmodern.table_engine.xmp import tag_id_of
lazy from exifmodern.write_engine.conversions import NewItem
lazy from exifmodern.write_engine.new_values import NewValue
lazy from exifmodern.write_engine.rules import WriteRule
lazy from exifmodern.write_engine.structures import Structure, structure_of
lazy from exifmodern.write_engine.writer import Writer
lazy from exifmodern.write_engine.xmp_paths import (
    any_index,
    field_path,
    index_place,
    next_index,
    numbered,
    property_path,
    with_index,
    with_known_prefixes,
)
lazy from exifmodern.write_engine.xmp_source import Properties, Property

# stands for the fields of an empty structure. It is sorted behind all names.
EMPTY_FIELD = "~dummy~"
_INDEX = re.compile(r" \d+", re.ASCII)
_LAST_INDEX = re.compile(r"(.*) \d+", re.ASCII)
_ESCAPES = str.maketrans({"&": "&amp;", ">": "&gt;", "<": "&lt;", "'": "&#39;", '"': "&quot;"})


def escape_xml(text: str) -> str:
    """Source: XMP.pm, sub EscapeXML."""
    return text.translate(_ESCAPES)


def shown_path(path: str) -> str:
    """Return a path for a message, with the name that ExifTool has for its first namespace."""
    prefix = re.match(r"\w+", path, re.ASCII)
    if prefix is None:
        return f"XMP-{path}"
    name = package_hash("Image::ExifTool::XMP::stdXlatNS").get(prefix[0], prefix[0])
    return f"XMP-{name}{path[prefix.end() :]}"


@dataclass(slots=True)
class StructureAdder:
    """Puts structures into properties, each field as a property of its own."""

    properties: Properties
    # prefixes in use, with their URIs
    namespaces: dict[str, str] = field(default_factory=dict)
    # to tell what is added, unless this is only to compare with
    writer: Writer | None = None

    def add(self, path: str, definition: Structure, fields: dict[str, NewItem]) -> int:
        """Add a structure and return the number of its values."""
        count = 0
        languages: dict[str, int] = {}
        for name in sorted(fields) or [EMPTY_FIELD]:
            if name == EMPTY_FIELD:
                empty = f"{definition.namespace or ''}:{EMPTY_FIELD}"
                empty = with_known_prefixes(empty, self.namespaces)
                self._add_text(f"{path}/{empty}", None, "", languages)
                count += 1
                continue
            rule = definition.field(name)
            if rule is None:
                continue
            if added := self._add_field(path, definition, rule, fields[name], languages):
                count += added
                if rule.defines("Flat") and not definition.owns(rule):
                    self._add_types_around(path, rule)
        if definition.type_name and count:
            self.add_type(path, definition)
        return count

    def add_type(self, path: str, definition: Structure) -> None:
        """Tell what kind of structure one is, as some definitions of users want."""
        type_path = f"{path}/{with_known_prefixes('rdf:type', self.namespaces)}"
        if type_path in self.properties:
            return
        self.properties[type_path] = Property("", {"rdf:resource": definition.type_name})
        if self.writer is not None:
            self.writer.say_value(f"+ {shown_path(type_path)}", definition.type_name)

    def _add_types_around(self, base: str, rule: WriteRule) -> None:
        """Add the types of the structures around a tag that is a field of any kind.

        Source: sub AddStructType with a base path.
        """
        names = property_path(rule).split("/")[:-1]
        while names:
            known = rule.table.rules(tag_id_of(names)[0])
            definition = structure_of(known[0]) if len(known) == 1 else None
            if definition is not None and definition.type_name:
                place = with_known_prefixes("/".join(names), self.namespaces)
                # ExifTool does not tell of these
                StructureAdder(self.properties, self.namespaces).add_type(
                    f"{base}/{place}", definition
                )
            names.pop()

    def _add_field(
        self,
        outer: str,
        definition: Structure,
        rule: WriteRule,
        value: NewItem,
        languages: dict[str, int],
    ) -> int:
        own_path = field_path(definition, rule)
        path = f"{outer}/{with_known_prefixes(own_path, self.namespaces)}"
        inner = structure_of(rule)
        if isinstance(value, dict):
            return 0 if inner is None else self.add(path, inner, value)
        if isinstance(value, str):
            self._add_text(path, rule, value, languages)
            return 1
        if not rule.info.has("List"):
            return 0
        is_single_list = len(_INDEX.findall(own_path)) == 1
        count = 0
        for item in value:
            place = path
            if count:
                known = with_known_prefixes(own_path, self.namespaces)
                place = f"{outer}/{_INDEX.sub(f' {numbered(count)}', known, count=1)}"
            if isinstance(item, dict):
                if inner is None or not self.add(place, inner, item):
                    continue
            elif isinstance(item, str) and (item or is_single_list):
                # empty items are left out of a list whose items are lists
                self._add_text(place, rule, item, languages)
            count += 1
        return count

    def _add_text(
        self, path: str, rule: WriteRule | None, text: str, languages: dict[str, int]
    ) -> None:
        """Source: sub AddNewTag."""
        value = escape_xml(text)
        attributes: dict[str, str] = {}
        if rule is not None and rule.has("Resource"):
            attributes["rdf:resource"], value = value, ""
        if rule is not None and rule.text("Writable") == "lang-alt":
            index = languages.get(path, 0)
            languages[path] = index + 1
            if index:
                path = _LAST_INDEX.sub(rf"\g<1> {numbered(index)}", path, count=1)
            attributes["xml:lang"] = rule.language or "x-default"
        self.properties[path] = Property(value, attributes)
        if self.writer is not None:
            self.writer.say_value(f"+ {shown_path(path)}", value)


@dataclass(frozen=True, slots=True)
class Deletion:
    """What became of the old structures of a tag."""

    # where a new one goes
    path: str
    # the number of properties that are gone
    count: int = 0
    was_there: bool = False
    # whether a new one is one more item of a list
    is_added: bool = False


def delete_structures(
    writer: Writer, properties: Properties, path: str, entry: NewValue
) -> Deletion:
    """Delete the structures of a tag that are to be replaced, and find a place for a new one."""
    any_place = any_index(path)
    pattern = re.compile(rf"({any_place})(/.*)?", re.ASCII | re.DOTALL)
    # each path with that of the structure that it is in
    roots = {name: found[1] for name in sorted(properties) if (found := pattern.fullmatch(name))}
    first_deleted = ""
    paths: list[str] = []
    if entry.old_values is None:
        paths = [*roots]
        first_deleted = roots[paths[0]] if paths else ""
    elif entry.old_values:
        matching = _matching_structures(properties, roots, path, entry)
        paths = sorted(name for root in matching for name in roots if name.startswith(root))
        first_deleted = min(matching, default="")
    if paths:
        for name in paths:
            old = properties.pop(name, None)
            writer.say_value(f"- {shown_path(name)}", "(undef)" if old is None else old.value)
        return Deletion(first_deleted, count=len(paths), was_there=True)
    if not entry.rule.info.has("List"):
        return Deletion(path, was_there=bool(roots))
    if not roots:
        return Deletion(path, is_added=True)
    last = [*roots.values()][-1]
    if (value := properties.pop(last, None)) is not None and value.value not in {"", "0"}:
        writer.error(f"Improperly structured XMP ({last})", 1)
    place = index_place(last)
    if place is None:
        return Deletion(path, was_there=True)
    new = with_index(last, place, next_index(last[slice(*place)]))
    return Deletion(new, was_there=True, is_added=True)


def _matching_structures(
    properties: Properties, roots: dict[str, str], path: str, entry: NewValue
) -> list[str]:
    """Return the structures that have all fields of an old value, with the same values."""
    definition = structure_of(entry.rule)
    assert definition is not None
    found: list[str] = []
    candidates: list[str] = []
    for value in entry.old_values or []:
        wanted: Properties = {}
        if not isinstance(value, dict) or not StructureAdder(wanted).add(path, definition, value):
            continue
        matches: dict[str, int] = {}
        for name, property_wanted in wanted.items():
            if " " in name:
                pattern = re.compile(any_index(name), re.ASCII)
                candidates = [other for other in roots if pattern.fullmatch(other)]
            else:
                # those of the fields before are compared again, as in ExifTool
                candidates.append(name)
            for candidate in candidates:
                old = properties.get(candidate)
                if old is None or candidate not in roots or old.value != property_wanted.value:
                    continue
                language = property_wanted.attributes.get("xml:lang")
                if language is None or old.attributes.get("xml:lang") == language:
                    root = roots[candidate]
                    matches[root] = matches.get(root, 0) + 1
        found += [root for root, count in sorted(matches.items()) if count == len(wanted)]
    return found
