"""What ExifTool's tag tables say about writing.

Reading does not need this, so it has files of its own: ``WriteExif.tables`` goes with
``Exif.tables``. See lib/Image/ExifTool/README of ExifTool for what the properties mean.
"""

from __future__ import annotations

lazy from dataclasses import field
lazy from functools import cache

lazy from exifmodern.json_types import JsonObject, JsonValue
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.tables import (
    Conversion,
    PerlCode,
    TagInfo,
    TagTable,
    conversion_from_json,
    has_module,
    module_name,
    module_table,
)

# ExifTool calls the writer of a table to see whether its tags can be written. This one says no,
# because it does not expect to be called without a directory.
_REFUSING_WRITERS = frozenset({"Image::ExifTool::Kodak::WriteKodakIFD"})


def is_true(value: JsonValue) -> bool:
    """Whether Perl takes a property for true."""
    return isinstance(value, (dict, list)) or value not in {None, "", "0"}


@dataclass(slots=True, eq=False)
class WriteRule:
    """What the entry of a tag says about writing it."""

    info: TagInfo
    properties: JsonObject
    raw_inverse: Conversion | None
    value_inverse: Conversion | None
    print_inverse: Conversion | None
    # of an entry for a language: its code, and the entry without one
    language: str = ""
    source: WriteRule | None = None

    @property
    def table(self) -> TableRule:
        return table_rule(self.info.table)

    def text(self, key: str) -> str:
        """Return a property, or an empty string if the tag does not have it."""
        value = self.properties.get(key)
        return value if isinstance(value, str) else ""

    def number(self, key: str) -> int:
        return int(self.text(key) or 0)

    def has(self, key: str) -> bool:
        """Whether a flag is set, by Perl's rules."""
        return is_true(self.properties.get(key))

    def defines(self, key: str) -> bool:
        """Whether the tag has a property at all, even if it is off."""
        return self.properties.get(key) is not None

    def says(self, key: str) -> bool:
        """Whether an entry mentions a property. An inverse conversion may be undefined there."""
        return key in self.properties

    def code(self, key: str) -> Conversion | None:
        """Return an expression or a subroutine, such as WriteCheck."""
        return conversion_from_json(self.properties.get(key))

    @property
    def write_also(self) -> dict[str, str]:
        """The other tags to write, with the expressions for their values."""
        value = self.properties.get("WriteAlso")
        return {name: str(code) for name, code in value.items()} if isinstance(value, dict) else {}

    @property
    def is_writable(self) -> bool:
        """Whether the tag can be written, by itself or because its table says so."""
        if self.table.text("WRITE_PROC") in _REFUSING_WRITERS:
            return False
        if self.has("Writable"):
            return True
        return (
            self.table.has("WRITABLE")
            and not self.defines("Writable")
            and self.info.sub_directory is None
        )

    @property
    def is_permanent(self) -> bool | None:
        """Whether the tag can only be changed. ``None`` if nothing says so."""
        for source, key in ((self.properties, "Permanent"), (self.table.properties, "PERMANENT")):
            if (value := source.get(key)) is not None:
                return value not in {"", "0"}
        return None

    @property
    def preference(self) -> int:
        return self.number("Preferred") if self.defines("Preferred") else self.table.preference

    @property
    def write_group(self) -> str:
        """The group that the tag is written to if nobody says otherwise, or an empty string."""
        return self.text("WriteGroup") or self.table.text("WRITE_GROUP")


@dataclass(slots=True, eq=False)
class TableRule:
    table: TagTable
    properties: JsonObject
    _rules: dict[str, list[WriteRule]] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return self.table.name

    def text(self, key: str) -> str:
        value = self.properties.get(key)
        return value if isinstance(value, str) else ""

    def has(self, key: str) -> bool:
        return is_true(self.properties.get(key))

    @property
    def preference(self) -> int:
        return int(self.text("PREFERRED") or 0)

    def rules(self, tag_id: str) -> list[WriteRule]:
        """Return the rules for the alternatives of a tag, in the order of the table."""
        infos = self.table.tags(tag_id)
        found = self._rules.setdefault(tag_id, [])
        if len(found) < len(infos):
            tags = self.properties.get("TAGS")
            entries = tags.get(tag_id) if isinstance(tags, dict) else None
            # entries that a reader made have no rules
            for index in range(len(found), len(infos)):
                known = entries[index : index + 1] if isinstance(entries, list) else []
                properties = known[0] if known else {}
                assert isinstance(properties, dict)
                found.append(rule_from_json(infos[index], properties))
        return found

    def add(self, rule: WriteRule) -> None:
        """Remember an entry that is not in the exported table, such as one for a language."""
        self.table.add(rule.info)
        self._rules.setdefault(rule.info.tag_id, []).append(rule)


@cache
def table_rule(table: TagTable) -> TableRule:
    module = "Write" + module_name(table.name)
    known = module_table(module, table.name) if has_module(module) else None
    return TableRule(table, known or {})


def write_rule(info: TagInfo) -> WriteRule:
    """Return the rule for an entry of a table."""
    for rule in table_rule(info.table).rules(info.tag_id):
        if rule.info is info:
            return rule
    return rule_from_json(info, {})


def code_name(rule: WriteRule, key: str, code: str | PerlCode) -> str:
    """Return the name of a subroutine, or one for an expression by where the table has it.

    Entries after the first one for an ID have their number, as in ``Main/8193[1]/ValueConvInv``.
    """
    if isinstance(code, PerlCode):
        return code.name
    info = rule.info
    entries = info.table.tags(info.tag_id)
    number = next((index for index, entry in enumerate(entries) if entry is info), 0)
    place = f"{info.tag_id}[{number}]" if number else info.tag_id
    return f"{rule.table.name}/{place}/{key}"


def rule_from_json(info: TagInfo, properties: JsonObject) -> WriteRule:
    def inverse(key: str) -> Conversion | None:
        value: JsonValue = properties.get(key)
        return conversion_from_json(value)

    return WriteRule(
        info=info,
        properties=properties,
        raw_inverse=inverse("RawConvInv"),
        value_inverse=inverse("ValueConvInv"),
        print_inverse=inverse("PrintConvInv"),
    )
