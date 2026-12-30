"""Find the tags that a name stands for. Source: TagLookup.pm, sub FindTagInfo."""

from __future__ import annotations

lazy import re
lazy from collections.abc import Collection
lazy from dataclasses import replace
lazy from functools import cache

lazy from exifmodern.json_types import JsonObject, JsonValue, load_json_object
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.package_resources import generated_index_path
lazy from exifmodern.table_engine.session import artist_list
lazy from exifmodern.table_engine.tables import package_variable, tag_table, user_changes
lazy from exifmodern.write_engine.rules import WriteRule, table_rule

EXTRA_TABLE = "Image::ExifTool::Extra"
COMPOSITE_TABLE = "Image::ExifTool::Composite"
_ANY = r"[-\w]"
_EXIF_TABLE = "Image::ExifTool::Exif::Main"
_ARTIST = "315"


@dataclass(frozen=True, slots=True)
class _Index:
    """The writable tags by their names in lower case, with the numbers of their tables."""

    tables: list[JsonValue]
    writable: dict[str, JsonObject]
    # the names of all other tags
    known: list[JsonValue]

    def places(self, name: str) -> list[tuple[str, list[str]]]:
        """Return the tables that have a writable tag, with its IDs there."""
        places = {}
        for place in _items(self.writable[name]["tables"]):
            assert isinstance(place, dict)
            places[int(str(place["table_number"]))] = [str(i) for i in _items(place["tag_ids"])]
        return [(str(self.tables[number]), ids) for number, ids in sorted(places.items())]

    def add(self, table_name: str, tag_id: str, name: str) -> None:
        """Add a tag of the user. Source: TagLookup.pm, sub AddTags."""
        if table_name not in self.tables:
            self.tables.append(table_name)
        number = str(self.tables.index(table_name))
        entry = self.writable.setdefault(name, {"tag_name": name, "tables": []})
        places = _items(entry["tables"])
        for place in places:
            if isinstance(place, dict) and str(place["table_number"]) == number:
                if tag_id not in (ids := _items(place["tag_ids"])):
                    ids.append(tag_id)
                return
        places.append({"table_number": number, "tag_ids": [tag_id]})


@cache
def _index() -> _Index:
    data = load_json_object(generated_index_path("tag_lookup"))
    tables, writable, known = (_items(data[key]) for key in ("table_list", "lookup", "tag_exists"))
    index = _Index(
        tables=tables,
        writable={str(entry["tag_name"]): entry for entry in writable if isinstance(entry, dict)},
        known=known,
    )
    if (changes := user_changes()) is not None:
        for table_name, tag_id, name in changes.tags():
            index.add(table_name, tag_id, name.lower())
    return index


def _items(value: JsonValue) -> list[JsonValue]:
    assert isinstance(value, list)
    return value


def tag_exists(name: str) -> bool:
    """Whether any tag has a name, writable or not. Source: sub TagExists."""
    lower = name.lower()
    index = _index()
    return lower in index.writable or lower in index.known


def is_writable_name(name: str) -> bool | None:
    """Whether the first tag with a name that says so can be written, or ``None`` without any.

    Source: Writer.pl, sub IsWritable.
    """
    rules = find_writable_tags(name)
    if not rules:
        return False if tag_exists(name) else None
    for rule in rules:
        if rule.defines("Writable"):
            return rule.has("Writable")
        if rule.table.has("WRITABLE"):
            return True
    return False


def extra_rule(name: str) -> WriteRule | None:
    """Return a tag that belongs to no format, such as ``FileName`` or ``EXIF``."""
    return next(iter(table_rule(tag_table(EXTRA_TABLE)).rules(name)), None)


def composite_rule(name: str, modules: Collection[str] = ()) -> WriteRule | None:
    """Return a tag that is made from others, by its name.

    Several modules may have one. ExifTool takes that of the module it loaded last, and
    ``modules`` were loaded for files that it read before.

    Source: sub GetCompositeTagInfo.
    """
    tag_ids = _composite_ids().get(name)
    if not tag_ids:
        return None
    loaded = [tag_id for tag_id in tag_ids if tag_id.partition("-")[0] in {*modules, "UserDefined"}]
    return table_rule(tag_table(COMPOSITE_TABLE)).rules([*tag_ids[:1], *loaded][-1])[0]


@cache
def _composite_ids() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    table = tag_table(COMPOSITE_TABLE)
    for tag_id in table.tag_ids:
        for info in table.tags(tag_id):
            found.setdefault(info.name, []).append(tag_id)
    return found


def find_writable_tags(name: str, *, with_mwg: bool = False) -> list[WriteRule]:
    """Return the writable tags with a name, whatever its case. ``*`` and ``?`` are wildcards.

    ``with_mwg`` adds the tags of the Metadata Working Group.
    """
    found = _writable_tags(name)
    if not with_mwg:
        return found
    pattern = _pattern(name.lower())
    others = [rule for rule in mwg_rules() if pattern.fullmatch(rule.info.name.lower())]
    return [mwg_artist() if _is_artist(rule) else rule for rule in found] + others


@cache
def mwg_rules() -> list[WriteRule]:
    """Return the Composite tags of the Metadata Working Group. Source: MWG.pm, sub Load."""
    table = tag_table(COMPOSITE_TABLE)
    rules = [table_rule(table).rules(tag_id)[0] for tag_id in table.tag_ids]
    return [rule for rule in rules if rule.info.group(1) == "MWG"]


def _is_artist(rule: WriteRule) -> bool:
    return rule.info.tag_id == _ARTIST and rule.info.table.name == _EXIF_TABLE


@cache
def mwg_artist() -> WriteRule:
    """Return EXIF:Artist as a list of artists in one string. Source: MWG.pm, sub Load."""
    rule = table_rule(tag_table(_EXIF_TABLE)).rules(_ARTIST)[0]
    return replace(rule, info=artist_list(rule.info))


def _writable_tags(name: str) -> list[WriteRule]:
    lower = name.lower()
    writable = _index().writable
    names = [lower] if lower in writable else []
    if not names and ("?" in lower or "*" in lower):
        names = sorted(filter(_pattern(lower).fullmatch, writable))
    found: list[WriteRule] = []
    for matching in names:
        for table_name, tag_ids in _index().places(matching):
            table = table_rule(tag_table(table_name))
            for tag_id in tag_ids:
                rules = table.rules(tag_id)
                # alternatives for an ID may have different names
                found.extend(
                    rule for rule in rules if len(rules) == 1 or rule.info.name.lower() == lower
                )
    return found


def _pattern(name: str) -> re.Pattern[str]:
    return re.compile(name.replace("*", f"{_ANY}*").replace("?", _ANY))


def shortcut_tags(name: str) -> list[str]:
    """Return the tags that a name such as AllDates stands for, or none."""
    shortcuts = package_variable("Image::ExifTool::Shortcuts::Main")
    assert isinstance(shortcuts, dict)
    tags = next((tags for key, tags in shortcuts.items() if key.lower() == name.lower()), None)
    return [str(tag) for tag in tags] if isinstance(tags, list) else []
