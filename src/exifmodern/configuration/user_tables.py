"""Turn what a configuration file defines into entries like those of the exported tag tables.

All readers and writers get tables, lists and Perl functions from ``table_engine.tables``, and what
is made here goes in there. So nothing else has to know that a tag comes from the user.

Source: ../exiftool/lib/Image/ExifTool.pm, subs GetTagTable, SetupTagTable, AddTagToTable and
AddCompositeTags, and XMP.pm, subs RegisterNamespace and AddFlattenedTags.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Collection, Iterator

lazy from exifmodern.configuration.perl_data import Code, PerlFile, PerlItem
lazy from exifmodern.json_types import JsonObject, JsonValue
lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.table_engine.tables import (
    SPECIAL_TAGS,
    has_table,
    is_exported,
    module_name,
    module_table,
    tag_name,
)

type _Info = dict[str, PerlItem]
type _Table = dict[str, PerlItem]

_PREFIX = "Image::ExifTool::"
_USER = f"{_PREFIX}UserDefined"
_COMPOSITE = f"{_PREFIX}Composite"
_XMP_MAIN = f"{_PREFIX}XMP::Main"
_WRITE = "Write"
_SUPPORT = "Support"
_VARIABLES = f"{_USER}::Variables::"
# hashes of the user that are no tag tables
_NO_TABLES = frozenset({"Options", "Shortcuts", "FileTypes", "xmpStruct", "Variables"})
_CONVERSIONS = ("RawConv", "ValueConv", "PrintConv")
_INVERSES = ("RawConvInv", "ValueConvInv", "PrintConvInv")
_WRITE_CODE = ("DelCheck", "IsOverwriting", "WriteCheck", "WriteCondition", "WriteHook")
_INPUTS = ("Require", "Desire", "Inhibit")
# what an entry has that is not simply copied
_SPECIAL = frozenset(
    {*_CONVERSIONS, *_INVERSES, *_WRITE_CODE, *_INPUTS}
    | {"Flags", "Groups", "Struct", "SubDirectory", "WriteAlso", "Notes"}
)
_NO_FIELDS = frozenset({"STRUCT_NAME", "NAMESPACE", "NOTES", "TYPE", "GROUPS", "SORT_ORDER"})
_LOOKUP_NOTES = frozenset({"Notes", "PrintHex", "PrintInt", "PrintString", "PrintSort"})
_MAX_ID_LENGTH = 250
# hashes of ExifTool that a table begins with
TABLE_DEFAULTS: dict[str, _Table] = {
    f"%{_PREFIX}MIE::tableDefaults": {
        "PROCESS_PROC": f"{_PREFIX}MIE::ProcessMIE",
        "WRITE_PROC": f"{_PREFIX}MIE::ProcessMIE",
        "CHECK_PROC": f"{_PREFIX}MIE::CheckMIE",
        "LANG_INFO": f"{_PREFIX}MIE::GetLangInfo",
        "WRITABLE": "string",
        "PREFERRED": "1",
    },
    f"%{_PREFIX}XMP::xmpTableDefaults": {"WRITABLE": "string"},
}
# the first lines of a subroutine take its arguments: the value, and the ExifTool object
_ARGUMENTS_RE = re.compile(r"\A\s*my\s*\(([^)]*)\)\s*=\s*@_\s*;")
_OBJECT_NAMES = frozenset({"$self", "$et", "$exifTool", "$exiftool"})
_REFERENCE_RE = re.compile(r"\\[%@](Image::ExifTool::[\w:]+)")
# such as Image::ExifTool::Canon::Main
_IMAGE_TABLE_RE = re.compile(r"Image::.*?::(.*)")


def _missing_table(directory: _Info) -> str:
    """Return the name of the table that a tag leads to, if there is none with this name."""
    name = directory.get("TagTable")
    return name if isinstance(name, str) and not has_table(name) else ""


class UserTables:
    """The tables, lists and functions of a configuration."""

    def __init__(self, found: PerlFile) -> None:
        self._found = found
        self._structures: list[_Info] = []
        self._undefined: dict[str, _Info] = {}
        self._added: dict[str, _Table] = {}
        self._own: dict[str, _Table] = {}
        for name, value in found.hashes.get(_USER, {}).items():
            if isinstance(value, dict):
                self._added[name] = value
        for name, table in found.hashes.items():
            if name.startswith(f"{_USER}::") and name.rpartition("::")[2] not in _NO_TABLES:
                self._own[name] = _with_defaults(table)
        self._add_tables_of_packages()
        self._settings: dict[str, dict[str, str]] = {}
        for name, keys, value in found.changes:
            # single tags for a table, set one by one
            if name == _USER and len(keys) > 1:
                self._added.setdefault(keys[0], {})[keys[1]] = value
            elif len(keys) == 1 and isinstance(value, str) and keys[0] in SPECIAL_TAGS:
                self._settings.setdefault(name, {})[keys[0]] = value

    def _add_tables_of_packages(self) -> None:
        """Take the tables that tags lead to. Other hashes of a configuration are only data."""
        waiting = [*self._added.values(), *self._own.values()]
        while waiting:
            for entry in waiting.pop().values():
                for info in entry if isinstance(entry, list) else [entry]:
                    directory = info.get("SubDirectory") if isinstance(info, dict) else None
                    name = directory.get("TagTable") if isinstance(directory, dict) else None
                    if not isinstance(name, str) or name in self._own:
                        continue
                    is_known = name.startswith(_PREFIX) and is_exported(module_name(name))
                    if not is_known and name in self._found.hashes:
                        self._own[name] = _with_defaults(self._found.hashes[name])
                        waiting.append(self._own[name])

    # --- what table_engine.tables asks for --------------------------------------------------------

    def names(self, module: str, kind: str) -> Collection[str]:
        """Return what there is in a module besides what ExifTool has."""
        if kind == "tables":
            wanted = module.removeprefix(_WRITE)
            return [name for name in self._own if module_name(name) == wanted]
        if module != _SUPPORT:
            return [f"UserDefined#{number}" for number, _item in enumerate(self._structures)]
        return [*self._functions()] if kind == "functions" else [*self._variables()]

    def changed(self, module: str, kind: str, name: str, known: JsonValue) -> JsonValue:
        """Return something of a module as it is with this configuration."""
        if kind == "functions":
            return self._functions().get(name, known)
        if kind == "shared":
            return self._shared(module, name, known)
        if isinstance(known, dict):
            known = {**known, **self._settings.get(name, {})}
        is_writing = module.startswith(_WRITE)
        table = known if isinstance(known, dict) else self._new_table(name, is_writing=is_writing)
        if name == _COMPOSITE:
            return self._with_composites(table, is_writing=is_writing)
        added = self._own.get(name) or self._added.get(name)
        if not added or (known is None and not table):
            return known
        return self._with_tags(name, table, added, is_writing=is_writing)

    def unwritable_types(self) -> dict[str, list[str]]:
        """Return the types of files that ExifTool must not write, by the type they are based on."""
        found: dict[str, list[str]] = {}
        for name, info in self._found.hashes.get(f"{_USER}::FileTypes", {}).items():
            if isinstance(info, dict) and info.get("BaseType") and info.get("Writable") == "0":
                found.setdefault(str(info["BaseType"]), []).append(name.upper())
        return found

    def mie_groups(self) -> dict[str, str]:
        """Return the groups of MIE that the user adds, with the groups that they are in.

        Source: MIE.pm, sub UpdateMieMap.
        """
        found: dict[str, str] = {}
        for name, table in {**self._added, **self._own}.items():
            known = module_table(module_name(name), name) if name in self._added else None
            own_group = (known or table).get("WRITE_GROUP")
            for info in table.values():
                directory = info.get("SubDirectory") if isinstance(info, dict) else None
                inner = str(directory.get("TagTable")) if isinstance(directory, dict) else ""
                group = self._own.get(inner, {}).get("WRITE_GROUP")
                if isinstance(group, str) and group.startswith("MIE-") and own_group:
                    found[group] = str(own_group)
        return found

    def file_types(self) -> list[str]:
        """Return the extensions of files that the user adds."""
        return [name.upper() for name in self._found.hashes.get(f"{_USER}::FileTypes", {})]

    def cities(self) -> list[list[str]]:
        """Return the cities of the user, each with what the database has for one."""
        found = self._found.lists.get(f"{_USER}::Geolocation", [])
        return [
            ["" if value is None else str(value) for value in city]
            for city in found
            if isinstance(city, list)
        ]

    def names_of_places(self) -> dict[str, dict[bytes, bytes]]:
        """Return the names of places that the user has for some languages, by the language."""
        found = self._found.hashes.get("Image::ExifTool::Geolocation::geoLang", {})
        return {
            language: {
                key.encode("latin-1"): str(name).encode("latin-1") for key, name in names.items()
            }
            for language, names in found.items()
            if isinstance(names, dict)
        }

    def tags(self) -> Iterator[tuple[str, str, str]]:
        """Yield the table, the ID and the name of each tag of the user."""
        for table_name, table in {**self._added, **self._own}.items():
            prefix = "UserDefined-" if table_name == _COMPOSITE else ""
            for tag_id, info in self._complete(table_name, table).items():
                yield table_name, prefix + tag_id, str(info["Name"])

    # --- tables -----------------------------------------------------------------------------------

    def _new_table(self, name: str, *, is_writing: bool) -> JsonObject:
        """Return a table of the user without its tags. Source: sub GetTagTable."""
        table = self._own.get(name)
        if table is None:
            return {}
        in_image = _IMAGE_TABLE_RE.match(name)
        usual = name if in_image is None else in_image[1].partition("::")[0]
        prefix = name if in_image is None else in_image[1].removesuffix("::Main").replace("::", "_")
        groups = {key: str(value) for key, value in _dictionary(table.get("GROUPS")).items()}
        groups = {"0": usual, "1": usual, "2": "Other", **groups}
        is_xmp = groups["0"] == "XMP" or "NAMESPACE" in table
        result: JsonObject = {"GROUPS": {**groups}, "TAGS": {}, "TAG_PREFIX": prefix}
        for key, value in table.items():
            if key not in SPECIAL_TAGS or key in {"GROUPS", "NOTES", "NAMESPACE"}:
                continue
            if isinstance(value, Code):
                result[key] = value.name
            elif isinstance(value, str):
                result[key] = value
        if is_xmp:
            result["NAMESPACE"] = next(iter(_namespaces(table.get("NAMESPACE"))), "")
            if is_writing:
                for key, sub in (("WRITE_PROC", "WriteXMP"), ("CHECK_PROC", "CheckXMP")):
                    result.setdefault(key, f"{_PREFIX}XMP::{sub}")
                result.setdefault("LANG_INFO", f"{_PREFIX}XMP::GetLangInfo")
            elif table.get("PROCESS_PROC") is None:
                result.pop("PROCESS_PROC", None)
        return result

    def _with_tags(
        self, name: str, table: JsonObject, added: _Table, *, is_writing: bool
    ) -> JsonObject:
        known = table.get("TAGS")
        tags: JsonObject = {**known} if isinstance(known, dict) else {}
        for tag_id, info in self._complete(name, added).items():
            place = f"{name}/{tag_id}"
            entry = self._rule(info, place) if is_writing else self._entry(info, place)
            tags[tag_id] = [entry]
        return {**table, "TAGS": tags}

    def _with_composites(self, table: JsonObject, *, is_writing: bool) -> JsonObject:
        """Add Composite tags, which replace others with their ID. Source: sub AddCompositeTags."""
        added = self._added.get(_COMPOSITE)
        known = table.get("TAGS")
        if not added:
            return table
        tags: JsonObject = {**known} if isinstance(known, dict) else {}
        for tag_id, info in self._complete(_COMPOSITE, added).items():
            override = str(info.get("Override", "1") or "0")
            if override.startswith("-"):
                continue
            if override != "0":
                # the IDs of ExifTool's begin with the module they are from
                for other in [other for other in tags if other.partition("-")[2] == tag_id]:
                    del tags[other]
                tags.pop(tag_id, None)
            place = f"{_COMPOSITE}/{tag_id}"
            entry = self._rule(info, place) if is_writing else self._entry(info, place)
            if is_writing:
                entry["IsComposite"] = "1"
            tags[f"UserDefined-{tag_id}"] = [entry]
        return {**table, "TAGS": tags}

    # --- entries ----------------------------------------------------------------------------------

    def _complete(self, table_name: str, table: _Table) -> dict[str, _Info]:
        """Return the entries of a table with all that ExifTool adds, also for structures."""
        result: dict[str, _Info] = {}
        defaults = {**_dictionary(table.get("GROUPS"))}
        if table_name == _COMPOSITE:
            defaults = {"0": "Composite", "1": "Composite", "2": "Other", **defaults}
        for tag_id, item in table.items():
            if tag_id in SPECIAL_TAGS:
                continue
            for number, entry in enumerate(item if isinstance(item, list) else [item]):
                if number:
                    # ExifTool takes a list of alternatives, but only its own tables have any
                    break
                info = _expanded(entry)
                name = info.get("Name")
                info["Name"] = tag_name(name if isinstance(name, str) else tag_id)
                groups = info.get("Groups")
                own = groups if isinstance(groups, dict) else {}
                if own or defaults:
                    info["Groups"] = {**defaults, **own}
                if table_name in self._added and table_name != _COMPOSITE:
                    info.setdefault("Hidden", "1")
                if "AVOID" in table:
                    info.setdefault("Avoid", table["AVOID"])
                result[tag_id] = info
        for tag_id in [*result]:
            if self._structure(result[tag_id]) is not None:
                self._flatten(result, tag_id, result[tag_id], table)
        return result

    def _entry(self, info: _Info, place: str) -> JsonObject:
        """Return what an entry says about reading, as export_tag_tables.pl writes it."""
        result = _plain_properties(info)
        for key in _CONVERSIONS:
            if key in info:
                result[key] = self._conversion(info[key], f"{place}/{key}")
        for key in _INPUTS:
            if names := _inputs(info, key):
                result[key] = {**names}
        if isinstance(groups := info.get("Groups"), dict):
            result["Groups"] = {key: str(name) for key, name in groups.items()}
        if (structure := self._structure(info)) is not None:
            result["Struct"] = {"name": str(structure.get("STRUCT_NAME") or "")}
        if isinstance(directory := info.get("SubDirectory"), dict) and not (
            _missing_table(directory)
        ):
            result["SubDirectory"] = {
                key: value.name if isinstance(value, Code) else str(value)
                for key, value in directory.items()
                if value is not None and isinstance(value, (str, Code))
            }
        return result

    def _rule(self, info: _Info, place: str) -> JsonObject:
        """Return what an entry says about writing."""
        result = _plain_properties(info)
        for key in (*_WRITE_CODE, *_INVERSES):
            if key in info:
                result[key] = self._conversion(info[key], f"{place}/{key}")
        if isinstance(also := info.get("WriteAlso"), dict):
            result["WriteAlso"] = {
                name: self._conversion(code, f"{place}/WriteAlso") for name, code in also.items()
            }
        structure = self._structure(info)
        if structure is None and isinstance(info.get("Struct"), str):
            # it is not defined, so no value fits
            structure = self._undefined.setdefault(str(info["Struct"]), {})
        if structure is not None:
            if not any(structure is item for item in self._structures):
                self._structures.append(structure)
            number = next(i for i, item in enumerate(self._structures) if item is structure)
            result["Struct"] = {"ref": f"UserDefined#{number}"}
        return result

    def _conversion(self, value: PerlItem, place: str) -> JsonValue:
        if value is None:
            return None
        if isinstance(value, (str, float)):
            return self._with_variables(_REFERENCE_RE.sub(r"$\1", str(value)))
        if isinstance(value, Code):
            return {"code": place, "source": self._source(value, is_conversion=True)}
        if isinstance(value, list):
            return [self._conversion(item, place) for item in value]
        lookup = {
            key: str(item)
            for key, item in value.items()
            if isinstance(item, str) and key not in _LOOKUP_NOTES
        }
        result: JsonObject = {"lookup": {**lookup}}
        if isinstance(bits := value.get("BITMASK"), dict):
            result["bits"] = {key: str(item) for key, item in bits.items()}
        if isinstance(other := value.get("OTHER"), Code):
            result["other"] = self._conversion(other, f"{place}/OTHER")
        return result

    def missing_tables(self) -> list[str]:
        """Return the names of tables that tags lead to, but that nobody defined."""
        found = {
            _missing_table(directory): None
            for name, table in {**self._added, **self._own}.items()
            for info in self._complete(name, table).values()
            if isinstance(directory := info.get("SubDirectory"), dict)
        }
        return [name for name in found if name]

    # --- structures of XMP ------------------------------------------------------------------------

    def missing_structures(self) -> list[str]:
        """Return the names of structures that tags have, but that are not defined."""
        known = self._found.hashes.get(f"{_USER}::xmpStruct", {})
        found: list[str] = []

        def look(fields: _Info, seen: tuple[str, ...]) -> None:
            for info in fields.values():
                name = info.get("Struct") if isinstance(info, dict) else None
                if isinstance(name, str) and name not in seen:
                    inner = known.get(name)
                    if isinstance(inner, dict):
                        look(inner, (*seen, name))
                    else:
                        found.append(name)

        for table in [*self._own.values(), *self._added.values()]:
            look(table, ())
        return found

    def _structure(self, info: _Info) -> _Info | None:
        """Return the definition of a structure. Older configurations give it by its name."""
        value = info.get("Struct")
        if isinstance(value, str):
            named = self._found.hashes.get(f"{_USER}::xmpStruct", {}).get(value)
            value = named
            if isinstance(named, dict):
                named.setdefault("STRUCT_NAME", f"XMP {info['Struct']}")
        return value if isinstance(value, dict) else None

    def _flatten(
        self, entries: dict[str, _Info], tag_id: str, info: _Info, table: _Table, root: str = ""
    ) -> None:
        """Add a tag for each field of a structure. Source: XMP.pm, sub AddFlattenedTags."""
        structure = self._structure(info)
        assert structure is not None
        flat = str(info.get("FlatName") if info.get("FlatName") is not None else info["Name"])
        structure_groups = structure.get("GROUPS")
        for field, given in structure.items():
            if field in _NO_FIELDS:
                continue
            of_field = _expanded(given)
            field_name = upper_first(field)
            flat_id = tag_id + field_name
            known = entries.get(flat_id)
            if known is not None:
                if "Flat" not in known and known.get("NotFlat"):
                    continue
                result = {**{k: v for k, v in of_field.items() if k != "PropertyPath"}, **known}
                if known.get("List") != "0":
                    result.pop("List", None)
            else:
                name = flat + str(of_field.get("FlatName") or field_name)
                result = {**of_field, "Name": tag_name(name), "Hidden": "0"}
                if of_field.get("FlatName"):
                    result["FlatName"] = name
            result["Flat"] = "0"
            if result.get("List") is None and (of_field.get("List") or info.get("List")):
                result["List"] = of_field.get("List") or "1"
            groups = {**_dictionary(table.get("GROUPS")), **_dictionary(result.get("Groups"))}
            kind = (
                _dictionary(of_field.get("Groups")).get("2")
                or _dictionary(structure_groups).get("2")
                or _dictionary(info.get("Groups")).get("2")
                or _dictionary(table.get("GROUPS")).get("2")
            )
            result["Groups"] = {**groups, **({"2": kind} if kind else {})}
            result["RootTagID"], result["ParentTagID"] = root or tag_id, tag_id
            entries[flat_id] = result
            if self._structure(result) is not None and len(flat_id) <= _MAX_ID_LENGTH:
                self._flatten(entries, flat_id, result, table, root or tag_id)

    def _structure_json(self, structure: _Info) -> JsonObject:
        """Return a structure as export_tag_tables.pl writes it."""
        name = str(structure.get("STRUCT_NAME") or "Struct")
        fields: JsonObject = {}
        result: JsonObject = {"fields": fields}
        for key, value in structure.items():
            if key in {"NAMESPACE", "STRUCT_NAME", "TYPE"}:
                result[key] = _plain(value)
            elif isinstance(value, dict) and key != "GROUPS":
                info, place = _expanded(value), f"XMP/{name}/{key}"
                fields[key] = {**self._entry(info, place), **self._rule(info, place)}
        return result

    # --- lists of ExifTool ------------------------------------------------------------------------

    def _shared(self, module: str, name: str, known: JsonValue) -> JsonValue:
        if module != _SUPPORT:
            module_of, _, number = name.partition("#")
            if module_of == "UserDefined" and number:
                return self._structure_json(self._structures[int(number)])
            return known
        if name in (variables := self._variables()):
            return variables[name]
        if name == f"{_PREFIX}XMP::nsURI":
            return _with_entries(known, {**self._all_namespaces()})
        if name == f"{_PREFIX}Shortcuts::Main":
            return _with_entries(known, self._shortcuts())
        if name == "file_types" and isinstance(known, dict):
            return self._file_types(known)
        return known

    def _all_namespaces(self) -> dict[str, JsonValue]:
        found: dict[str, JsonValue] = {}
        for table in self._own.values():
            found |= _namespaces(table.get("NAMESPACE"))
        return found

    def _shortcuts(self) -> dict[str, JsonValue]:
        found: dict[str, JsonValue] = {}
        for name in (f"{_PREFIX}Shortcuts::UserDefined", f"{_USER}::Shortcuts"):
            for shortcut, tags in self._found.hashes.get(name, {}).items():
                found[shortcut] = _plain(tags if isinstance(tags, list) else [tags])
        return found

    def _file_types(self, known: JsonObject) -> JsonObject:
        """Add types of files. Source: ExifTool.pm, after the configuration is loaded."""
        types = {key: _copy(value) for key, value in known.items()}
        lookup, magic, modules, mime, order = (
            types[key] for key in ("lookup", "magic", "modules", "mime_types", "order")
        )
        assert isinstance(lookup, dict)
        assert isinstance(magic, dict)
        assert isinstance(modules, dict)
        assert isinstance(mime, dict)
        assert isinstance(order, list)
        for name, info in sorted(self._found.hashes.get(f"{_USER}::FileTypes", {}).items()):
            kind = name.upper()
            if not isinstance(info, dict):
                lookup[kind] = _plain(info)
                continue
            description = info.get("Description")
            if base := info.get("BaseType"):
                lookup[kind] = [str(base), str(description)] if description else str(base)
            else:
                lookup[kind] = [kind, str(description or kind)]
                modules[kind] = "0"
                if pattern := info.get("Magic"):
                    magic[kind] = str(pattern)
                    if kind not in order:
                        order.append(kind)
            if info.get("MIMEType") is not None:
                mime[kind] = str(info["MIMEType"])
        return types

    # --- code of the user -------------------------------------------------------------------------

    def _functions(self) -> dict[str, JsonValue]:
        """Return the subroutines of the file, by their name with and without a package."""
        found: dict[str, JsonValue] = {}
        for name, code in self._found.functions.items():
            source = self._source(code, is_conversion=False)
            found |= {name: source, name.rpartition("::")[2]: source}
        return found

    def _variables(self) -> dict[str, JsonValue]:
        """Return the variables of the file, and the lenses of the user, for expressions."""
        # a hash, a list and a scalar may have the same name
        variables: dict[str, dict[str, JsonValue]] = {}
        kinds = (
            ("hash", self._found.hashes), ("array", self._found.lists),
            ("scalar", self._found.scalars),
        )  # fmt: skip
        for kind, known in kinds:
            for name, value in known.items():
                if name.startswith("main::"):
                    full = _VARIABLES + name.removeprefix("main::")
                    variables.setdefault(full, {})[kind] = _plain(value)
        found: dict[str, JsonValue] = {**variables}
        lenses = self._found.lists.get(f"{_USER}::Lenses", [])
        if lenses:
            found[f"{_PREFIX}userLens"] = {"hash": {str(lens): "1" for lens in lenses}}
        return found

    def _source(self, code: Code, *, is_conversion: bool) -> str:
        """Return the source of a subroutine as the VM runs it, where the object is ``$self``."""
        source = code.source or f"return {code.name}(@_);"
        # without an array, it is that of the arguments. Files of ExifTool are always there
        source = re.sub(r"(?<![\w$@%>-])shift\b(?!\s*[(@])", "shift(@_)", source)
        if found := _ARGUMENTS_RE.match(source):
            names = [name.strip() for name in found[1].split(",")]
            for index, name in enumerate(names):
                is_object = name in _OBJECT_NAMES or (is_conversion and index == 1)
                if not is_object or not name.startswith("$"):
                    continue
                names[index] = "undef"
                if name != "$self":
                    source = re.sub(rf"\${name[1:]}\b", "$self", source)
            rest = source[_end_of_arguments(source) :]
            source = f"my ({', '.join(names)}) = @_;{rest}"
        return self._with_variables(_REFERENCE_RE.sub(r"$\1", source))

    def _with_variables(self, source: str) -> str:
        """Name the variables that the file has outside of its subroutines in full."""
        for name in self._found.scalars:
            short = name.removeprefix("main::")
            if re.search(rf"\bmy\b[^;=]*\${short}\b", source) is None:
                source = re.sub(rf"\${short}\b(?!\s*[\[{{])", f"${_VARIABLES}{short}", source)
        for name in self._found.hashes:
            if name.startswith("main::"):
                short = name.removeprefix("main::")
                source = re.sub(rf"(?<!\$)\${short}(?=\{{)", f"${_VARIABLES}{short}", source)
        for name in self._found.lists:
            if name.startswith("main::"):
                short = name.removeprefix("main::")
                source = re.sub(rf"(?<!\$)\${short}(?=\[)", f"${_VARIABLES}{short}", source)
                source = re.sub(rf"@{short}\b", f"@{_VARIABLES}{short}", source)
        return source


def _with_defaults(table: _Table) -> _Table:
    result: _Table = {}
    for key, value in table.items():
        result |= TABLE_DEFAULTS.get(key, {key: value})
    return result


def _end_of_arguments(source: str) -> int:
    found = _ARGUMENTS_RE.match(source)
    return found.end() if found else 0


def _expanded(item: PerlItem) -> _Info:
    """Return an entry as a hash of its own, with its flags. Source: sub ExpandFlags."""
    info: _Info = {**item} if isinstance(item, dict) else {}
    if isinstance(item, str):
        info["Name"] = item
    flags = info.pop("Flags", None)
    if isinstance(flags, str):
        flags = [flags]
    if isinstance(flags, list):
        info |= {str(flag): "1" for flag in flags}
    elif isinstance(flags, dict):
        info |= flags
    return info


def _plain_properties(info: _Info) -> JsonObject:
    result: JsonObject = {}
    for key, value in info.items():
        if key in _SPECIAL or value is None:
            continue
        result[key] = {"code": value.name or key} if isinstance(value, Code) else _plain(value)
    return result


def _inputs(info: _Info, key: str) -> dict[str, str]:
    """Return the tags that a Composite tag is made from, by their numbers."""
    value = info.get(key)
    if isinstance(value, dict):
        return {number: str(name) for number, name in value.items()}
    if not isinstance(value, str):
        return {}
    # names without a number get the ones that are free
    given = (_dictionary(info.get(other)) for other in _INPUTS)
    used = {number for numbers in given for number in numbers}
    number = 0
    for other in _INPUTS:
        if not isinstance(info.get(other), str):
            continue
        while str(number) in used:
            number += 1
        if other == key:
            break
        number += 1
    return {str(number): value}


def _namespaces(value: PerlItem) -> dict[str, JsonValue]:
    """Return the URIs of the namespaces that a table defines, by their prefixes."""
    if isinstance(value, dict):
        return {prefix: str(uri) for prefix, uri in sorted(value.items())}
    if isinstance(value, list) and len(value) > 1:
        return {str(value[0]): str(value[1])}
    return {}


def _dictionary(value: PerlItem) -> dict[str, PerlItem]:
    return value if isinstance(value, dict) else {}


def _with_entries(known: JsonValue, entries: dict[str, JsonValue]) -> JsonValue:
    """Add entries to an exported hash. Those with the same name in another case go."""
    hash_of = known.get("hash") if isinstance(known, dict) else None
    before = hash_of if isinstance(hash_of, dict) else {}
    replaced = {name.lower() for name in entries}
    kept = {name: value for name, value in before.items() if name.lower() not in replaced}
    return {"hash": {**kept, **entries}}


def _copy(value: JsonValue) -> JsonValue:
    if isinstance(value, dict):
        return {**value}
    return [*value] if isinstance(value, list) else value


def _plain(value: PerlItem) -> JsonValue:
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return None if isinstance(value, Code) else value
