"""Load ExifTool's exported tag tables, one table at a time."""

from __future__ import annotations

lazy import json
lazy import re
lazy import sys
lazy from collections.abc import Collection, Iterable, Mapping
lazy from dataclasses import field, replace
lazy from functools import cache, cached_property
lazy from pathlib import Path
lazy from typing import Protocol

lazy from exifmodern.json_types import JsonObject, JsonValue
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.package_resources import tag_tables_path
lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    HashReferenceEntry,
    HashReferenceValue,
)

_SUPPORT_MODULE = "Support"
# the only tag table that an expression looks into, for the name of another tag
_TABLES_IN_EXPRESSIONS = frozenset(["Image::ExifTool::Matroska::Main"])
_WRITE_PREFIX = "Write"

type CodePoints = str | dict[int, CodePoints]
type PerlData = str | list[PerlData] | dict[str, PerlData] | None


@dataclass(frozen=True, slots=True)
class PerlCode:
    """A Perl subroutine. ``source`` reads its arguments from ``@_``."""

    name: str
    source: str


@dataclass(slots=True)
class Lookup:
    """A hash conversion. ``bits`` names flags, ``other`` handles values not in the hash."""

    entries: dict[str, str]
    bits: dict[str, str] | None
    other: PerlCode | None
    _reference: HashReferenceValue | None = field(default=None, repr=False)

    @property
    def reference(self) -> HashReferenceValue:
        """The lookup as the VM sees it."""
        if self._reference is None:
            entries = (HashReferenceEntry(key, value) for key, value in self.entries.items())
            self._reference = HashReferenceValue(tuple(entries))
        return self._reference


type Conversion = str | PerlCode | Lookup | list[Conversion | None]
type Relist = list[int | list[int]]


@dataclass(slots=True)
class TagInfo:
    """One entry of a tag table. Names follow ExifTool's (see its lib/Image/ExifTool/README)."""

    table: TagTable
    tag_id: str
    properties: JsonObject
    name: str
    unknown: int
    raw_conv: Conversion | None
    value_conv: Conversion | None
    print_conv: Conversion | None
    sub_directory: dict[str, str] | None

    def text(self, key: str) -> str:
        """Return a property, or an empty string if the tag does not have it."""
        value = self.properties.get(key)
        return value if isinstance(value, str) else ""

    def number(self, key: str) -> int:
        """Return a property that is a whole number, or zero."""
        return int(self.text(key) or 0)

    def has(self, key: str) -> bool:
        """Whether a flag is set, by Perl's rules."""
        value = self.properties.get(key)
        return value is not None and value != "" and value != "0"

    def group(self, family: int) -> str:
        groups = self.properties.get("Groups")
        own = groups.get(str(family)) if isinstance(groups, dict) else None
        return own if isinstance(own, str) and own else self.table.group(family)

    @property
    def index(self) -> int | None:
        """The place among the alternatives for this tag, if there are several."""
        others = self.table.tags(self.tag_id)
        if len(others) < 2:
            return None
        return next((place for place, other in enumerate(others) if other is self), None)

    def in_language(self, code: str) -> TagInfo:
        """Return the entry for this tag in a language. Source: Writer.pl, sub GetLangInfo."""
        return replace(
            self,
            tag_id=f"{self.tag_id}-{code}",
            name=f"{self.name}-{code}",
            properties={
                **self.properties,
                "Description": f"{make_description(self.name)} ({code})",
                "LangCode": code,
            },
        )

    @property
    def relist(self) -> Relist:
        value = self.properties.get("Relist")
        items = value if isinstance(value, list) else []
        return [
            [int(str(index)) for index in item] if isinstance(item, list) else int(str(item))
            for item in items
        ]

    @property
    def requires(self) -> dict[int, str]:
        return self._composite_inputs("Require")

    @property
    def desires(self) -> dict[int, str]:
        return self._composite_inputs("Desire")

    @property
    def inhibits(self) -> dict[int, str]:
        return self._composite_inputs("Inhibit")

    def _composite_inputs(self, key: str) -> dict[int, str]:
        value = self.properties.get(key)
        return {int(i): str(n) for i, n in value.items()} if isinstance(value, dict) else {}


@dataclass(eq=False)
class TagTable:
    name: str
    properties: JsonObject
    _tags: dict[str, list[TagInfo]] = field(default_factory=dict)

    def text(self, key: str) -> str:
        value = self.properties.get(key)
        return value if isinstance(value, str) else ""

    def group(self, family: int) -> str:
        groups = self.properties["GROUPS"]
        value = groups.get(str(family)) if isinstance(groups, dict) else None
        return value if isinstance(value, str) else ""

    @cached_property
    def _raw_tags(self) -> dict[str, JsonValue]:
        tags = self.properties.get("TAGS", {})
        assert isinstance(tags, dict)
        return tags

    @cached_property
    def tag_ids(self) -> list[str]:
        return list(self._raw_tags)

    @cached_property
    def described_tag_ids(self) -> list[str]:
        """The tags that have a description which their name does not give."""
        return [
            key
            for key, entries in self._raw_tags.items()
            if isinstance(entries, list)
            and any(isinstance(entry, dict) and "Description" in entry for entry in entries)
        ]

    @cached_property
    def print_conv(self) -> Conversion | None:
        return _conversion(self.properties.get("PRINT_CONV"))

    @cached_property
    def variables(self) -> JsonObject:
        value = self.properties.get("VARS")
        return value if isinstance(value, dict) else {}

    def tags(self, tag_id: str) -> list[TagInfo]:
        """Return the alternatives for a tag, in the order their conditions are tried."""
        found = self._tags.get(tag_id)
        if found is None:
            raw = self._raw_tags.get(tag_id)
            items = raw if isinstance(raw, list) else []
            found = [
                tag_info_from_json(self, tag_id, item) for item in items if isinstance(item, dict)
            ]
            self._tags[tag_id] = found
        return found

    def defines(self, tag_id: str) -> bool:
        """Whether the table has a tag, apart from entries that were made while reading."""
        return tag_id in self._raw_tags

    def add(self, info: TagInfo) -> None:
        """Remember an entry made while reading, such as one for an unknown tag."""
        self._tags[info.tag_id] = [*self.tags(info.tag_id), info]

    @property
    def added_ids(self) -> list[str]:
        """The tags that have only entries made while reading."""
        return [key for key, infos in self._tags.items() if infos and key not in self._raw_tags]


# names that tables use for themselves, so that a tag needs another ID
SPECIAL_TAGS = frozenset(
    [
        "TABLE_NAME",
        "SHORT_NAME",
        "PROCESS_PROC",
        "WRITE_PROC",
        "CHECK_PROC",
        "GROUPS",
        "FORMAT",
        "FIRST_ENTRY",
        "TAG_PREFIX",
        "PRINT_CONV",
        "WRITABLE",
        "TABLE_DESC",
        "NOTES",
        "IS_OFFSET",
        "IS_SUBDIR",
        "EXTRACT_UNKNOWN",
        "NAMESPACE",
        "PREFERRED",
        "SRC_TABLE",
        "PRIORITY",
        "AVOID",
        "WRITE_GROUP",
        "LANG_INFO",
        "VARS",
        "DATAMEMBER",
        "SET_GROUP1",
        "PERMANENT",
        "INIT_TABLE",
    ]
)


def tag_name(text: str) -> str:
    """Make a valid tag name, as AddTagToTable does."""
    name = "".join(c for c in text if c.isascii() and (c.isalnum() or c in "-_"))
    name = upper_first(name)
    return name if len(name) > 1 and name[0].isalpha() else f"Tag{name}"


def name_from_id(tag_id: str) -> str:
    """Make a tag name from words in an ID, as HandleTag does with the option MakeTagInfo."""
    name = re.sub(r"([A-Z]) ([A-Z][ A-Z])", r"\1_\2", tag_id)
    name = re.sub(r"[^A-Za-z][a-z]", lambda found: found[0].upper(), name)
    return tag_name(re.sub(r"([a-z])_([A-Z])", r"\1\2", name))


def new_tag_info(
    table: TagTable,
    tag_id: str,
    name: str,
    *,
    unknown: int = 0,
    value_conv: str | None = None,
    print_conv: Conversion | None = None,
) -> TagInfo:
    """Make an entry that is not in an exported table."""
    return TagInfo(
        table=table,
        tag_id=tag_id,
        properties={"Unknown": str(unknown), "AddedUnknown": "1"} if unknown else {},
        name=name,
        unknown=unknown,
        raw_conv=None,
        value_conv=value_conv,
        print_conv=print_conv,
        sub_directory=None,
    )


def tag_info_from_json(table: TagTable, tag_id: str, properties: JsonObject) -> TagInfo:
    """Return an entry as the exported tables have it."""
    sub_directory = properties.get("SubDirectory")
    print_conv = properties.get("PrintConv")
    return TagInfo(
        table=table,
        tag_id=tag_id,
        properties=properties,
        name=str(properties["Name"]),
        unknown=int(str(properties.get("Unknown") or 0)),
        raw_conv=_conversion(properties.get("RawConv")),
        value_conv=_conversion(properties.get("ValueConv")),
        # "PrintConv => undef" turns off the table's default
        print_conv=table.print_conv if "PrintConv" not in properties else _conversion(print_conv),
        sub_directory={key: str(value) for key, value in sub_directory.items()}
        if isinstance(sub_directory, dict)
        else None,
    )


def conversion_from_json(value: JsonValue) -> Conversion | None:
    """Return a conversion as the exported tables have it."""
    return _conversion(value)


def _conversion(value: JsonValue) -> Conversion | None:
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, list):
        return [_conversion(item) for item in value]
    if not isinstance(value, dict):
        raise TypeError(f"Unexpected conversion in a tag table: {value!r}")
    reference = value.get("ref")
    if isinstance(reference, str):
        return _shared_conversion(reference)
    if "code" in value:
        return PerlCode(str(value["code"]), str(value["source"]))
    entries, bits = value["lookup"], value.get("bits")
    other = _conversion(value.get("other"))
    assert isinstance(entries, dict)
    return Lookup(
        entries={key: str(item) for key, item in entries.items()},
        bits={key: str(item) for key, item in bits.items()} if isinstance(bits, dict) else None,
        other=other if isinstance(other, PerlCode) else None,
    )


def shared_value(reference: str) -> JsonValue:
    """Return what several tags have in common. Its name begins with that of its file."""
    return _module(reference.partition("#")[0]).shared(reference)


@cache
def _shared_conversion(reference: str) -> Conversion | None:
    return _conversion(shared_value(reference))


class TableChanges(Protocol):
    """What a configuration of the user adds to the exported files, or replaces in them."""

    def names(self, module: str, kind: str) -> Collection[str]:
        """Return what there is in a module besides what ExifTool has."""
        ...

    def changed(self, module: str, kind: str, name: str, known: JsonValue) -> JsonValue:
        """Return a table, a shared value or a function as it is with the configuration."""
        ...

    def unwritable_types(self) -> dict[str, list[str]]:
        """Return the types of files that must not be written, by the type they are based on."""
        ...

    def missing_structures(self) -> list[str]:
        """Return the names of structures that tags have, but that are not defined."""
        ...

    def missing_tables(self) -> list[str]:
        """Return the names of tables that tags lead to, but that nobody defined."""
        ...

    def mie_groups(self) -> dict[str, str]:
        """Return the groups of MIE that the user adds, with the groups that they are in."""
        ...

    def file_types(self) -> list[str]:
        """Return the extensions of files that the user adds."""
        ...

    def tags(self) -> Iterable[tuple[str, str, str]]:
        """Return the table, the ID and the name of each tag of the user."""
        ...


_changes: TableChanges | None = None
_CACHED = type(cache(len))


def use_changes(changes: TableChanges | None) -> None:
    """Use a configuration for all that is read and written from now on, or none.

    Much is remembered that was made from the tables, so all of that has to be forgotten.
    """
    global _changes
    _changes = changes
    _made_tables.clear()
    _told_tags.clear()
    for name, module in [*sys.modules.items()]:
        if name.startswith("exifmodern."):
            for value in [*vars(module).values()]:
                if isinstance(value, _CACHED):
                    value.cache_clear()


@cache
def user_lenses() -> frozenset[str]:
    """Return the names of the lenses that the user has."""
    name = "Image::ExifTool::userLens"
    has_any = _changes is not None and name in _changes.names(_SUPPORT_MODULE, "shared")
    return frozenset(package_hash(name)) if has_any else frozenset()


def user_changes() -> TableChanges | None:
    """Return the configuration that is in use."""
    return _changes


class _Module:
    """One exported file. Its first line is an index, so entries are parsed one by one."""

    def __init__(self, name: str) -> None:
        self._name = name
        path = _path(name)
        is_there = _changes is None or path.is_file()
        index, _, self._body = path.read_bytes().partition(b"\n") if is_there else (b"{}", b"", b"")
        self._index: dict[str, dict[str, tuple[int, int]]] = json.loads(index)

    def table(self, name: str) -> JsonObject:
        value = self._load("tables", name)
        assert isinstance(value, dict)
        return value

    def shared(self, name: str) -> JsonValue:
        return self._load("shared", name)

    def _load(self, kind: str, name: str) -> JsonValue:
        value: JsonValue = None
        place = self._index.get(kind, {}).get(name)
        if place is not None:
            offset, length = place
            value = json.loads(self._body[offset : offset + length])
        if _changes is not None:
            value = _changes.changed(self._name, kind, name, value)
        if value is None and place is None:
            raise KeyError(name)
        return value

    def function(self, name: str) -> str:
        return str(self._load("functions", name))

    def names(self, kind: str) -> list[str]:
        more = _changes.names(self._name, kind) if _changes is not None else ()
        return list(dict.fromkeys((*self._index.get(kind, {}), *more)))


def _path(name: str) -> Path:
    return tag_tables_path() / f"{name}.tables"


@cache
def _module(name: str) -> _Module:
    return _Module(name)


def module_name(table_name: str) -> str:
    """Return the module that has a table, such as ``Canon`` for its ``Main`` table."""
    parts = table_name.split("::")
    return parts[2] if len(parts) > 2 else "ExifTool"


@dataclass(frozen=True, slots=True)
class Translation:
    """The description of a tag, and the texts that its PrintConv gives, in a language."""

    description: str
    values: dict[str, str]


_made_tables: dict[str, TagTable] = {}
# the tags that readers added to tables, by table and tag: ExifTool tells of each only once
_told_tags: set[tuple[str, str]] = set()


def is_first_time(table: TagTable, tag_id: str) -> bool:
    """Whether nobody was told yet that this tag was added to a table."""
    key = (table.name, tag_id)
    is_first = key not in _told_tags
    _told_tags.add(key)
    return is_first


def make_table(name: str, properties: JsonObject) -> None:
    """Add a table for data that no exported table describes, if there is none yet."""
    if name not in _made_tables:
        _made_tables[name] = TagTable(name, {"TAGS": {}, **properties})


@cache
def tag_table(name: str) -> TagTable:
    """Return a table by its full Perl name, such as ``Image::ExifTool::Canon::Main``."""
    if name in _made_tables:
        return _made_tables[name]
    return TagTable(name, _module(module_name(name)).table(name))


def all_table_names() -> list[str]:
    paths = sorted(tag_tables_path().glob("*.tables"))
    # what tables say about writing is apart
    readable = [path.stem for path in paths if not path.stem.startswith(_WRITE_PREFIX)]
    return [name for module in readable for name in _module(module).names("tables")]


def has_module(name: str) -> bool:
    has_more = _changes is not None and bool(_changes.names(name, "tables"))
    return has_more or _path(name).is_file()


def is_exported(module: str) -> bool:
    """Whether ExifTool itself has tables in a module."""
    return _path(module).is_file()


def has_table(name: str) -> bool:
    return name in _module(module_name(name)).names("tables")


def module_table(module: str, name: str) -> JsonObject | None:
    """Return the entry for a table in a module, or ``None`` if it has none."""
    return _module(module).table(name) if name in _module(module).names("tables") else None


@cache
def _loaded_modules() -> dict[str, frozenset[str]]:
    value = _module(_SUPPORT_MODULE).shared("modules")
    assert isinstance(value, dict)
    return {
        name: frozenset(map(str, items)) for name, items in value.items() if isinstance(items, list)
    }


def modules_loaded_with(table_name: str) -> frozenset[str]:
    """Return the module that has a table, and those that Perl loads with it."""
    name = module_name(table_name)
    return _loaded_modules().get(name, frozenset({name}))


@cache
def package_variables() -> frozenset[str]:
    """Return the names of the package variables that expressions may read."""
    return frozenset(_module(_SUPPORT_MODULE).names("shared")) | _TABLES_IN_EXPRESSIONS


@cache
def file_type_tables() -> JsonObject:
    """Return ExifTool's tables about file types, by a name of our own."""
    value = _module(_SUPPORT_MODULE).shared("file_types")
    assert isinstance(value, dict)
    return value


@cache
def translations(language: str) -> dict[str, Translation]:
    """Return what a language has for each tag, by its name."""
    try:
        value = _module("Lang").shared(language)
    except KeyError:
        return {}
    assert isinstance(value, dict)
    result = {}
    for name, entry in value.items():
        details = entry if isinstance(entry, dict) else {"Description": entry}
        printed = details.get("PrintConv")
        values = printed.items() if isinstance(printed, dict) else ()
        result[name] = Translation(
            str(details.get("Description") or ""), {text: str(other) for text, other in values}
        )
    return result


@cache
def character_set(name: str) -> Mapping[int, CodePoints] | None:
    """Return the code points of a character set's codes, or ``None`` if ExifTool has none."""
    try:
        value = _module("Charset").shared(name)
    except KeyError:
        return None
    assert isinstance(value, dict)
    return {int(code): _code_points(points) for code, points in value.items()}


def _code_points(value: JsonValue) -> CodePoints:
    if isinstance(value, dict):
        # codes of two bytes, by the second one
        return {int(code): _code_points(points) for code, points in value.items()}
    points = value if isinstance(value, list) else [value]
    return "".join(chr(int(str(point))) for point in points)


@cache
def package_variable(name: str) -> PerlData:
    """Return the value of a package variable, such as ``Image::ExifTool::H264::convMake``."""
    if name in _TABLES_IN_EXPRESSIONS:
        table = tag_table(name)
        infos = {tag_id: table.tags(tag_id) for tag_id in table.tag_ids}
        return {
            tag_id: {"Name": found[0].name} for tag_id, found in infos.items() if len(found) == 1
        }
    value = _module(_SUPPORT_MODULE).shared(name)
    assert isinstance(value, dict)
    return _perl_data(next(iter(value.values())))


@cache
def package_hash(name: str) -> dict[str, str]:
    """Return a package variable that is a hash of texts."""
    value = _module(_SUPPORT_MODULE).shared(name)
    entries = value.get("hash") if isinstance(value, dict) else None
    assert isinstance(entries, dict)
    return {key: str(item) for key, item in entries.items()}


def _perl_data(value: JsonValue) -> PerlData:
    if isinstance(value, dict):
        return {key: _perl_data(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_perl_data(item) for item in value]
    return None if value is None else str(value)


@cache
def perl_function_names() -> frozenset[str]:
    """Return the ExifTool subroutines whose source was exported because expressions call them.

    Those of the package ``Image::ExifTool`` have no package in their name.
    """
    return frozenset(_module(_SUPPORT_MODULE).names("functions"))


@cache
def perl_function_source(name: str) -> str:
    return _module(_SUPPORT_MODULE).function(name)


@cache
def _priorities(table_name: str) -> dict[str, int]:
    """Return the priorities that a table gives its tags, by tag name. "" has the default."""
    try:
        table = tag_table(table_name)
    except FileNotFoundError, KeyError:
        return {}
    default = table.text("PRIORITY")
    result = {"": int(default)} if default else {}
    for tag_id in table.tag_ids:
        for info in table.tags(tag_id):
            if priority := info.text("Priority"):
                result[info.name] = int(priority)
            elif not default and info.has("Avoid"):
                result[info.name] = 0
    return result


def make_description(tag_name: str) -> str:
    """Return a tag's name as words. Source: ExifTool.pm, sub MakeDescription."""
    desc = upper_first(tag_name)
    desc = desc.replace("_", " ")
    desc = re.sub(r" [a-z]", lambda match: match[0].upper(), desc)
    tag_id_match = re.search(r" (0x[\da-f]+)$", desc, flags=re.IGNORECASE)
    tag_id = None
    if tag_id_match is not None:
        tag_id = tag_id_match.group(1)
        desc = desc[: tag_id_match.start()]
    desc = re.sub(r"([a-z])([A-Z\d])", r"\1 \2", desc)
    desc = re.sub(r"([A-Z])([A-Z][a-z])", r"\1 \2", desc)
    desc = re.sub(r"(\d)([A-Z]\S)", r"\1 \2", desc)
    if tag_id is not None:
        desc = f"{desc} {tag_id}"
    return desc


@cache
def _descriptions(table_name: str) -> dict[str, str] | None:
    try:
        table = tag_table(table_name)
    except FileNotFoundError, KeyError:
        return None
    return {
        entry.name: entry.text("Description")
        for key in reversed(table.described_tag_ids)
        for entry in reversed(table.tags(key))
        if entry.text("Description")
    }


def tag_description(table_name: str, tag_name: str) -> str | None:
    """Return the words that ExifTool prints for a tag, or an empty string for the usual ones.

    Those are made of the tag's name. The result is ``None`` if the table is unknown.
    """
    descriptions = _descriptions(table_name)
    return None if descriptions is None else descriptions.get(tag_name, "")


@cache
def _converted_names(table_name: str) -> frozenset[str]:
    try:
        table = tag_table(table_name)
    except FileNotFoundError, KeyError:
        return frozenset()
    return frozenset(
        info.name for key in table.tag_ids for info in table.tags(key) if info.print_conv
    )


def value_before_printing(table_name: str, tag_name: str, text: str) -> str | None:
    """Return the value that ExifTool prints as ``text``, if its table has exactly one."""
    if tag_name not in _converted_names(table_name):
        return None
    table = tag_table(table_name)
    values = {
        value
        for key in table.tag_ids
        for info in table.tags(key)
        if info.name == tag_name and isinstance(info.print_conv, Lookup)
        for value, printed in info.print_conv.entries.items()
        if printed == text
    }
    return values.pop() if len(values) == 1 else None


def has_print_conversion(table_name: str, tag_name: str) -> bool:
    """Whether ExifTool converts a tag to text, so that ``-n`` prints something else."""
    return tag_name in _converted_names(table_name)


@cache
def _general_groups(table_name: str) -> dict[str, str]:
    """Return the family 0 group of each tag by name, and that of the table as ``""``."""
    try:
        table = tag_table(table_name)
    except FileNotFoundError, KeyError:
        return {}
    groups = {info.name: info.group(0) for key in table.tag_ids for info in table.tags(key)}
    return {**groups, "": table.group(0)}


def general_group(table_name: str, tag_name: str) -> str:
    """Return a tag's group in family 0, or ``""`` if the table is unknown."""
    groups = _general_groups(table_name)
    return groups.get(tag_name) or groups.get("", "")


def tag_priority(table_name: str, tag_name: str) -> int | None:
    """Return the priority of a tag that another reader found, or ``None`` for the usual one."""
    priorities = _priorities(table_name)
    return priorities.get(tag_name, priorities.get(""))


def is_same_id(tag_id: str, wanted: str) -> bool:
    """Whether a group such as ``ID-0x10e`` is for a tag. Source: sub IsSameID."""
    while True:
        if wanted == tag_id:
            return True
        if tag_id.isdecimal():
            digits = re.sub(r"^0x0*", "", wanted)
            if digits != wanted and digits == f"{int(tag_id):x}":
                return True
        elif wanted == re.sub(r"[^-\w]", lambda found: f"{ord(found[0]):02x}", tag_id):
            return True
        shorter = tag_id.partition("-")[0]
        if shorter == tag_id:
            return False
        tag_id = shorter
