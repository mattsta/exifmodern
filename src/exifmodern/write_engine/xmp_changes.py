"""Change the properties of XMP: delete, replace and add the values of tags.

Source: lib/Image/ExifTool/WriteXMP.pl, the middle of sub WriteXMP.
"""

from __future__ import annotations

lazy import re
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.xmp import convert_date, converted_value, tag_id_of, unescape
lazy from exifmodern.write_engine.conversions import NewItem
lazy from exifmodern.write_engine.new_values import NewValue
lazy from exifmodern.write_engine.rules import WriteRule
lazy from exifmodern.write_engine.structures import structure_of
lazy from exifmodern.write_engine.writer import Writer
lazy from exifmodern.write_engine.xmp_paths import (
    any_index,
    index_place,
    next_index,
    property_path,
    with_index,
    with_known_prefixes,
)
lazy from exifmodern.write_engine.xmp_source import Properties, Property
lazy from exifmodern.write_engine.xmp_structures import (
    StructureAdder,
    delete_structures,
    escape_xml,
)

# tags that are attributes of the elements around all properties
_OUTSIDE = frozenset({"rdf:about", "x:xmptk"})
_DEFAULT_LANGUAGE = "x-default"
_LIST_LEVEL = r"/rdf:(Bag|Seq|Alt)"
_LISTS = re.compile(r"/rdf:(?:Bag|Seq|Alt)/")
_LAST_INDEX = re.compile(r"\d+$", re.ASCII)
_REPEATED_INDEX = re.compile(r" \d(\d+)$", re.ASCII)
_LANGUAGE_IN_LIST = re.compile(r"(.* )\d(\d+)(.*? \d+)$", re.ASCII)
_NOT_IN_URI = re.compile(r"[^a-z0-9:/?#\[\]@!$&'()*+,;=.\-_~]", re.IGNORECASE | re.ASCII)
_PATTERN_FLAGS = re.ASCII | re.DOTALL


@dataclass(slots=True)
class _DeletedLanguages:
    """What was deleted for the same tag in other languages. New values take these places."""

    # paths by languages
    places: dict[str, list[str]] = field(default_factory=dict)
    # paths, without the last index, of lists where all languages were deleted
    lists: set[str] = field(default_factory=set)
    # of the first value that was added
    first_new: str = ""


@dataclass(slots=True)
class _Change:
    """What happens to one tag."""

    rule: WriteRule
    entry: NewValue
    path: str
    old: Property | None
    overwriting: int
    # in small letters, and empty if the tag is not for languages
    language: str = ""
    attributes: dict[str, str] = field(default_factory=dict)
    is_deleted: bool = False
    is_added: bool = False
    # paths of other deleted values
    places: list[str] = field(default_factory=list)

    @property
    def is_default_language(self) -> bool:
        return self.rule.language in {"", _DEFAULT_LANGUAGE}

    @property
    def is_list(self) -> bool:
        return self.rule.info.has("List")


def _without_repetition(path: str, properties: Properties) -> str:
    """Return a path that no property has, by counting up its last index."""
    while path in properties:
        found = _REPEATED_INDEX.search(path)
        if found is None:
            break
        number = int(found[1]) + 1
        # as ExifTool does it, which has the digits of the old number in front
        path = f"{path[: found.start()]} {len(str(number))}{number}"
    return path


class XmpChanger:
    """Applies all new values for XMP to the properties. ``count`` is the number of changes."""

    def __init__(
        self,
        writer: Writer,
        properties: Properties,
        namespaces: dict[str, str],
        *,
        write_group: str = "",
        prefers_xmp: bool = False,
    ) -> None:
        self._writer = writer
        self._properties = properties
        self._namespaces = namespaces
        self._write_group = write_group
        # tags are created here even if they may be in another group as well
        self._prefers_xmp = prefers_xmp
        self._languages = _DeletedLanguages()
        # by the first path. Tags of other namespaces with the same name can come in between
        self._all_languages: dict[str, _DeletedLanguages] = {}
        self.count = 0

    def apply(self) -> None:
        for entry in self._entries():
            rule = entry.rule
            path = property_path(rule)
            if not path:
                self._writer.warn(f"Can't write XMP:{rule.info.tag_id} (namespace unknown)")
            elif path in _OUTSIDE:
                self.count += 1
            else:
                self._apply(entry, with_known_prefixes(path, self._namespaces))

    def _entries(self) -> list[NewValue]:
        """Return the new values: structures first, so that tags can replace their fields.

        Languages come last, in the order in which they were set.
        """
        entries: list[NewValue] = []
        for rule in self._writer.values.rules():
            if rule.info.group(0) != "XMP" or rule.info.name == "XMP":
                continue
            entry = self._writer.values.find(rule)
            if entry is not None and self._write_group in {"", entry.write_group}:
                entries.append(entry)
        plain = sorted(
            (entry for entry in entries if not entry.rule.language),
            key=lambda entry: entry.rule.info.name,
        )
        others = sorted(
            (entry for entry in entries if entry.rule.language), key=lambda entry: entry.order
        )
        return sorted([*plain, *others], key=lambda entry: not entry.rule.has("Struct"))

    def _apply(self, entry: NewValue, path: str) -> None:
        rule = entry.rule
        old = self._properties.get(path)
        if old is None:
            path, old = self._repaired(rule, path)
        change = _Change(rule, entry, path, old, self._writer.is_overwriting(entry))
        if rule.text("Writable") == "lang-alt":
            self._begin_language(change)
        if rule.has("Struct"):
            goes_on = self._change_structures(change)
        elif old is not None:
            goes_on = not entry.only_creates and self._change_old(change, old)
        else:
            goes_on = True
        if goes_on and (
            change.is_deleted or change.is_added or (old is None and self._is_creating(change))
        ):
            self._add_values(change)

    def _is_creating(self, change: _Change) -> bool:
        entry, rule = change.entry, change.rule
        if entry.creates:
            return True
        is_wanted = rule.has("Struct") or (self._prefers_xmp and entry.shift is None)
        return is_wanted and not rule.info.has("Avoid") and not entry.only_edits

    def _group(self, rule: WriteRule) -> str:
        return rule.info.group(1)

    # --- wrong names and lists -----------------------------------------------------------

    def _repaired(self, rule: WriteRule, path: str) -> tuple[str, Property | None]:
        """Look for a property with the wrong case or kind of list, and correct it.

        MicrosoftPhoto and software of Adobe write such. Returns the path and the property.
        """
        rules = self._structures_around(rule, path)
        if not (rules and rule.has("Struct")):
            rules.append(rule)
        old: Property | None = None
        has_failed = False
        for index, part in enumerate(rules):
            is_last = index == len(rules) - 1
            wanted = with_known_prefixes(property_path(part), self._namespaces)
            pattern = _WrongPath(wanted, is_last=is_last)
            matches = sorted(filter(pattern.matches, self._properties))
            if not matches:
                break
            if pattern.is_right(matches[0]):
                if is_last:
                    path, old = matches[0], self._properties[matches[0]]
                continue
            corrected = self._correct(part, pattern, matches, is_refused=has_failed)
            has_failed = not corrected
            if is_last and corrected:
                old = self._properties.get(path) or self._properties.get(corrected)
        return path, old

    def _structures_around(self, rule: WriteRule, path: str) -> list[WriteRule]:
        """Return the structures that a field is in, the outermost first, or the tag itself."""
        found: list[WriteRule] = []
        if not rule.has("Struct") and not rule.defines("Flat"):
            return found
        names = path.split("/")
        while names:
            known = rule.table.rules(tag_id_of(names)[0])
            if len(known) == 1 and known[0].has("Struct") and known[0] not in found[:1]:
                found.insert(0, known[0])
            names.pop()
        if not found:
            self._writer.warn(f"Error finding parent structure for {rule.info.name}")
        return found

    def _correct(
        self, rule: WriteRule, pattern: _WrongPath, matches: list[str], *, is_refused: bool
    ) -> str:
        """Give properties their right paths. Return the first, or nothing if it cannot be done."""
        properties = self._properties
        corrected = [pattern.corrected(match) for match in matches]
        name = f"{self._group(rule)}:{rule.info.name}"
        what = "tag ID case" if corrected[0].lower() == matches[0].lower() else "list type"
        is_used = is_refused or any(
            new in properties and new != match
            for new, match in zip(corrected, matches, strict=True)
        )
        if is_used or len({*corrected}) < len(corrected):
            self._writer.warn(f"Incorrect {what} for existing {name} (not changed)")
            return ""
        changed = [pair for pair in zip(matches, corrected, strict=True) if pair[0] != pair[1]]
        for match, new in changed:
            properties[new] = properties.pop(match)
            if pattern.loses_language(match):
                properties[new].attributes.pop("xml:lang", None)
        if changed:
            self._writer.warn(f"Fixed incorrect {what} for {name}", 1)
            self.count += 1
        return corrected[0]

    # --- languages -----------------------------------------------------------------------

    def _begin_language(self, change: _Change) -> None:
        """Find the places that were left by this language when others were changed."""
        change.language = (change.rule.language or _DEFAULT_LANGUAGE).lower()
        self._languages = self._all_languages.setdefault(change.path, _DeletedLanguages())
        change.places = [*self._languages.places.get(change.language, ())]
        missing = [
            f"{start}10"
            for start in self._languages.lists
            if not any(place.startswith(start) for place in change.places)
        ]
        if missing:
            change.places = sorted([*change.places, *missing])

    # --- deleting ------------------------------------------------------------------------

    def _change_structures(self, change: _Change) -> bool:
        entry = change.entry
        deletion = delete_structures(self._writer, self._properties, change.path, entry)
        self.count += deletion.count
        change.path, change.is_deleted = deletion.path, deletion.count > 0
        is_avoided = not deletion.was_there and not entry.creates and change.rule.info.has("Avoid")
        change.is_added = deletion.is_added and not is_avoided
        if deletion.was_there and entry.only_creates:
            return False
        return bool(change.is_deleted or change.is_added or change.overwriting)

    def _change_old(self, change: _Change, old: Property) -> bool:
        """Delete old values. Return whether new ones can be written."""
        change.attributes = {**old.attributes}
        path = change.path
        if change.overwriting:
            languages = _LanguagesHere()
            adds_language = self._delete_old(change, languages)
            if not (change.places or change.is_list or adds_language):
                return False
            if change.places:
                change.path = _without_repetition(change.places.pop(0), self._properties)
                change.is_deleted = True
                return True
            if not change.is_list and not languages.has_any:
                return False
            path = self._next_list_without(change, languages)
            place = index_place(path)
            if place is None:
                return False
        elif change.language and self._languages.first_new:
            path = self._languages.first_new
            # the default language goes in front of the others
            change.overwriting = 1
            place = index_place(path)
        else:
            place = index_place(path, is_list_of_languages=bool(change.language))
        change.path = path
        if place is not None:
            change.is_added = True
            self._make_room(change, place)
        return True

    def _delete_old(self, change: _Change, languages: _LanguagesHere) -> bool:
        """Delete the values that are replaced. Return whether to add a language to a list."""
        paths = [change.path]
        if " " in change.path:
            pattern = re.compile(any_index(change.path), _PATTERN_FLAGS)
            paths = sorted(filter(pattern.fullmatch, self._properties))
        usual, adds_language = change.overwriting, None
        is_all_deleted = False
        for path in paths:
            old = self._properties[path]
            shown = old.value
            language = ""
            if change.language:
                language = old.attributes.get("xml:lang", "").lower() or _DEFAULT_LANGUAGE
                if languages.enter(path, language):
                    change.overwriting = usual
                if adds_language is None:
                    adds_language = bool(change.entry.creates)
                if change.overwriting < 0:
                    if language != change.language:
                        continue
                    # it is added only where this one is replaced
                    adds_language = bool(self._replaced_value(change, old)[0])
                    if not adds_language:
                        continue
                if language == _DEFAULT_LANGUAGE and not change.rule.language:
                    # XMP must have the default language, so the others go with it
                    is_all_deleted = True
                    change.overwriting = 1
                elif change.rule.language and not is_all_deleted:
                    if change.rule.language.lower() != language:
                        continue
            elif change.overwriting < 0:
                is_replaced, shown = self._replaced_value(change, old)
                if not is_replaced:
                    continue
            self._say_deleted(change.rule, old, shown)
            self._delete(change, path, old, language, is_all_deleted=is_all_deleted)
            languages.leave(language)
        return bool(adds_language)

    def _replaced_value(self, change: _Change, old: Property) -> tuple[int, str]:
        """Return whether a value is replaced, and the text that was compared."""
        value = old.value
        if change.entry.shift is not None and not change.language:
            # the value to shift is one that was read
            match change.rule.text("Writable"):
                case "rational":
                    value, _ = converted_value(value, "rational", is_new=False)
                case "date":
                    value = convert_date(value)
        return self._writer.is_overwriting(change.entry, unescape(value)), value

    def _say_deleted(self, rule: WriteRule, old: Property, shown: str) -> None:
        name = rule.info.name
        if rule.language:
            name = name.removesuffix(f"-{rule.language}")
        if code := old.attributes.get("xml:lang"):
            name += f"-{code}"
        self._writer.say_value(f"- {self._group(rule)}:{name}", shown)

    def _delete(
        self, change: _Change, path: str, old: Property, language: str, *, is_all_deleted: bool
    ) -> None:
        if not change.places:
            change.attributes = {**old.attributes}
        if language == change.language:
            change.places.append(path)
        else:
            self._languages.places.setdefault(language, []).append(path)
        if is_all_deleted:
            self._languages.lists.add(_LAST_INDEX.sub("", path))
        properties = self._properties
        del properties[path]
        self.count += 1
        # the type of a structure goes with its last field
        outer, slash, _ = path.rpartition("/")
        if slash and f"{outer}/rdf:type" in properties:
            left = [other for other in properties if other.startswith(f"{outer}/")]
            if len(left) == 1:
                del properties[f"{outer}/rdf:type"]

    def _next_list_without(self, change: _Change, languages: _LanguagesHere) -> str:
        """Return a place in a list of lists where the language is not there yet."""
        path = change.path
        for pattern, known in sorted(languages.lists.items()):
            if not re.fullmatch(pattern, path, _PATTERN_FLAGS):
                continue
            if not known.get(change.language):
                break
            found = _LANGUAGE_IN_LIST.match(path)
            if found is None:
                self._writer.error("Internal error writing lang-alt list")
                break
            path = f"{found[1]}{next_index(f'0{found[2]}')}{found[3]}"
        return path

    # --- adding --------------------------------------------------------------------------

    def _make_room(self, change: _Change, place: tuple[int, int]) -> None:
        """Find the index for a value that is added to a list."""
        properties, path = self._properties, change.path
        index = path[slice(*place)]
        if change.overwriting and change.language and change.is_default_language:
            # the default language is always the first one, and the others move
            moving = properties.get(path)
            while moving is not None:
                index = next_index(index)
                other = with_index(path, place, index)
                following = properties.get(other)
                properties[other], moving = moving, following
            return
        while path in properties:
            index = next_index(index)
            path = with_index(change.path, place, index)
        change.path = path

    def _add_values(self, change: _Change) -> None:
        values = self._writer.values.values(change.entry)
        if not values:
            return
        if change.language:
            change.attributes["xml:lang"] = change.rule.language or _DEFAULT_LANGUAGE
            if change.is_added:
                self._languages.first_new = change.path
        # all values after the last deleted one get this place, with one more index
        index, more = "", ""
        for number, value in enumerate(values):
            if number:
                if not more and change.places:
                    place = change.places.pop(0)
                    change.path = _without_repetition(place, self._properties)
                elif (
                    span := index_place(change.path, is_list_of_languages=bool(change.language))
                ) is not None:
                    index = change.path[slice(*span)]
                    index = index[: len(index) - len(more)]
                    more = next_index(more) if more else "10"
                    change.path = with_index(change.path, span, index + more)
            self._add_value(change, value)
        if change.rule.defines("Flat"):
            self._delete_empty_structures(change.path)

    def _add_value(self, change: _Change, value: NewItem) -> None:
        rule, path = change.rule, change.path
        if isinstance(value, dict):
            definition = structure_of(rule)
            assert definition is not None
            adder = StructureAdder(self._properties, self._namespaces, self._writer)
            self.count += bool(adder.add(path, definition, value))
            return
        assert isinstance(value, str)
        text = escape_xml(value)
        attributes = {**change.attributes}
        group = self._group(rule)
        if rule.has("Resource") and not _NOT_IN_URI.search(text):
            attributes["rdf:resource"] = text
            self._properties[path] = Property("", attributes)
        else:
            if rule.has("Resource"):
                self._writer.warn(
                    f"{group}:{rule.info.name} written as a literal because value is not a valid "
                    "URI",
                    1,
                )
            # they would stand for another value
            for name in ("rdf:value", "rdf:resource"):
                attributes.pop(name, None)
                change.attributes.pop(name, None)
            self._properties[path] = Property(text, attributes)
        self._writer.say_value(f"+ {group}:{rule.info.name}", text)
        self._add_types_around(rule, path)
        self.count += 1

    def _add_types_around(self, rule: WriteRule, path: str) -> None:
        """Add the types of the structures that a field is in. Source: sub AddStructType."""
        if not rule.defines("Flat"):
            return
        for outer in self._structures_around(rule, path):
            definition = structure_of(outer)
            if definition is None or not definition.type_name or outer is rule:
                continue
            start = with_known_prefixes(property_path(outer), self._namespaces)
            if found := re.match(any_index(start), path, _PATTERN_FLAGS):
                adder = StructureAdder(self._properties, self._namespaces)
                adder.add_type(found[0], definition)

    def _delete_empty_structures(self, path: str) -> None:
        """Delete values of the structures around a field. Other software writes empty ones."""
        while "/" in path:
            path = path.rpartition("/")[0]
            old = self._properties.pop(path, None)
            if old is not None and old.value.strip(" \t\r\n\f\v"):
                self._writer.error(f"Improperly structured XMP ({path})", 1)


@dataclass(slots=True)
class _LanguagesHere:
    """The languages that lists have: ``False`` for one that was deleted."""

    # by the paths of the lists, as patterns for any last index
    lists: dict[str, dict[str, bool]] = field(default_factory=dict)
    _current: str = ""
    has_any: bool = False

    def enter(self, path: str, language: str) -> bool:
        """Take note of a language. Return whether this is another list than before."""
        is_new = not self._current or not re.fullmatch(self._current, path, _PATTERN_FLAGS)
        if is_new:
            self._current = _LAST_INDEX.sub(r"\\d+", path)
        self.lists.setdefault(self._current, {})[language] = True
        self.has_any = True
        return is_new

    def leave(self, language: str) -> None:
        if language:
            self.lists[self._current][language] = False


class _WrongPath:
    """Finds properties that a tag must mean although their paths are not quite right."""

    def __init__(self, wanted: str, *, is_last: bool) -> None:
        self._names = wanted.split("/")
        exact = re.sub(r" \d+", r" \\d+", re.escape(wanted).replace("\\ ", " "), flags=re.ASCII)
        rest = "" if is_last else "(/.*)?"
        similar = exact
        # a tag that is no list may be in one
        self._plain = ""
        if _LISTS.search(similar):
            similar = _LISTS.sub(f"{_LIST_LEVEL}/", similar)
            last = f"{_LIST_LEVEL}/rdf:li \\d+"
            if similar.endswith(last):
                # and the list may be missing
                similar = similar.removesuffix(last) + ("(/.*)?" if is_last else "")
        elif is_last:
            self._plain = exact
            similar += f"({_LIST_LEVEL}/rdf:li \\d+)?"
        self._right = re.compile(exact + rest, _PATTERN_FLAGS)
        self._similar = re.compile(similar + rest, _PATTERN_FLAGS | re.IGNORECASE)

    def matches(self, path: str) -> bool:
        return self._similar.fullmatch(path) is not None

    def is_right(self, path: str) -> bool:
        return self._right.fullmatch(path) is not None

    def corrected(self, path: str) -> str:
        names = path.split("/")
        if self._plain:
            names = names[: len(self._names)]
        for index, wanted in enumerate(self._names):
            if index >= len(names):
                names.append(wanted)
            elif not re.search(r" \d+$", names[index], re.ASCII):
                names[index] = wanted
        return "/".join(names)

    def loses_language(self, path: str) -> bool:
        """Whether a value was in a list of languages where there is none."""
        return bool(self._plain) and not re.fullmatch(self._plain, path, _PATTERN_FLAGS)
