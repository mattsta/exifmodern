"""The tags of one file, found by name and group as with ExifTool's API.

Names and values are text as Perl has it, with a character for each byte.

Source: lib/Image/ExifTool.pm, subs ExtractInfo, GetInfo, SetFoundTags, GetValue, GetGroup and
GroupMatches.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Callable, Iterable, Mapping, Sequence
lazy from dataclasses import field
lazy from io import BytesIO
lazy from typing import Literal

lazy from exifmodern.given_path import GivenPath
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import system_name
lazy from exifmodern.read_graph_runtime.exif_tags import directory_session, whole_file_session
lazy from exifmodern.read_graph_runtime.file_system import file_system_tags
lazy from exifmodern.read_graph_runtime.models import (
    ReadGraphRuntimeOptions,
    StructuredData,
    reset_dispatch_read_graph_runtime_options,
    set_dispatch_read_graph_runtime_options,
)
lazy from exifmodern.read_graph_runtime.value_text import serialized
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ArrayReferenceValue,
    HashReferenceValue,
    ScalarReferenceValue,
    VmValue,
)
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.session import OptionValue, Session
lazy from exifmodern.table_engine.tables import TagInfo, is_same_id
lazy from exifmodern.table_engine.values import FileContent, StructureItem

type ValueForm = Literal["PrintConv", "ValueConv"]
# text, a structure with its fields, or a list of these. Binary data is bytes.
type FoundValue = str | bytes | list[FoundValue] | dict[str, FoundValue]

_COPY = re.compile(r" \((\d+)\)$")
_REQUEST = re.compile(r"(.*:)?([-\w?*]*)#?", re.ASCII | re.DOTALL)
_MIE_GROUP = re.compile(r"MIE(\d*)-(.+?)(\d*)", re.ASCII)
_FAMILY = re.compile(r"(\d*)(id-)?", re.IGNORECASE | re.ASCII)
_ALTERNATE = re.compile(r"\bfile(\d+):", re.IGNORECASE | re.ASCII)
_ALL_GROUPS = frozenset({"*", "all"})
_NO_FILE = 999_999_999


class SourceFileError(Exception):
    """A file cannot be opened."""


def requested_tags(names: Iterable[str]) -> str:
    """Return the value of the option RequestTags. Groups end with a colon."""
    found: list[str] = []
    for name in names:
        match = _REQUEST.fullmatch(name)
        if match is None:
            continue
        if match[2]:
            found.append(match[2].lower())
        found.extend(f"{group.lower()}:" for group in (match[1] or "").split(":") if group)
    return " ".join(found)


@dataclass(slots=True)
class FileTags:
    """What was found in a file. A tag is known by its key: ``Name``, or ``Name (1)`` for others."""

    session: Session
    # the tags of other files, by names such as File1
    alternates: dict[str, FileTags] = field(default_factory=dict)
    user_values: dict[str, str] = field(default_factory=dict)
    # tags from other files that were asked for, by a key that tells the file
    borrowed: dict[str, tuple[FileTags, str]] = field(default_factory=dict)
    # values that are not from a file
    given: dict[str, FoundValue] = field(default_factory=dict)
    # escapes all texts
    escape: Callable[[str], str] | None = None
    # changes the texts of printed values after that
    change_printed: Callable[[str], str] | None = None

    @property
    def keys(self) -> list[str]:
        """The keys in the order in which the tags are in the file."""
        tags = self.session.tags
        return sorted(tags, key=lambda key: tags[key].order)

    def error(self) -> str:
        return self._message("Error")

    def messages(self, *, with_all: bool) -> list[str]:
        """Return the warnings and errors, or the first of each. Source: exiftool, PrintErrors."""
        found: list[str] = []
        for name in ("Warning", "Error"):
            others = sorted(key for key in self.session.tags if key.startswith(f"{name} "))
            keys = [name, *(others if with_all else [])]
            found += [f"{name}: {text}" for key in keys if (text := self._message(key))]
        return found

    def _message(self, key: str) -> str:
        tag = self.session.tags.get(key)
        if tag is None:
            return ""
        text = self._changed(perl_string(tag.raw), "PrintConv")
        return text if isinstance(text, str) else ""

    def order(self, key: str) -> float:
        if key in self.borrowed:
            other, own_key = self.borrowed[key]
            return other.order(own_key)
        tag = self.session.tags.get(key)
        return _NO_FILE if tag is None else tag.order

    def key_for(self, name: str) -> str:
        """Return the key that a name has here, whatever its case, or an empty string."""
        tags = self.session.tags
        if name in tags:
            return name
        lower = name.lower()
        return next((key for key in tags if key.lower() == lower), "")

    def value(self, key: str, form: ValueForm = "PrintConv") -> FoundValue | None:
        """Return the value of a tag, or ``None`` if there is none. Source: sub GetValue."""
        return self._changed(self._own_value(key, form), form)

    def _changed(self, value: FoundValue | None, form: ValueForm) -> FoundValue | None:
        if self.escape is not None:
            value = _with_each_text(value, self.escape)
        if self.change_printed is not None and form == "PrintConv":
            value = _with_each_text(value, self.change_printed)
        return value

    def _own_value(self, key: str, form: ValueForm) -> FoundValue | None:
        if key in self.given:
            return self.given[key]
        if key in self.borrowed:
            other, own_key = self.borrowed[key]
            return other.value(own_key, form)
        tag = self.session.tags.get(key)
        if tag is None:
            return None
        value: FoundValue | None
        if tag.structure is None:
            pair = self.session.value_and_print(tag)
            value = _found_value(pair[form == "PrintConv"])
        else:
            fields = self.session.structure_and_print(tag)
            value = _found_structure(fields[form == "PrintConv"])
        item = self.session.option("ListItem")
        if isinstance(value, list) and item is not None:
            index = int(item)
            return value[index] if -len(value) <= index < len(value) else None
        return value

    def info(self, key: str) -> TagInfo | None:
        """Return the entry of a tag in ExifTool's tables."""
        if key in self.borrowed:
            other, own_key = self.borrowed[key]
            return other.info(own_key)
        tag = self.session.tags.get(key)
        return None if tag is None else tag.info

    def tag_id(self, key: str) -> str:
        info = self.info(key)
        return "" if info is None else info.text("KeysID") or info.tag_id

    # --- groups ------------------------------------------------------------------------

    def groups(self, key: str) -> list[str]:
        """Return the groups of a tag in all families, and more names for those of MIE files."""
        if key in self.borrowed:
            other, own_key = self.borrowed[key]
            groups = other.groups(own_key)[:8]
            return [*groups, *[""] * (8 - len(groups)), key.partition("[")[2].partition("]")[0]]
        tag = self.session.tags.get(key)
        if tag is None:
            return [""] * 3
        copy = _COPY.search(key)
        has_path = self.session.has_option("SavePath")
        tag_id = self.tag_id(key)
        if tag_id.isdecimal():
            shown_id = f"0x{int(tag_id):x}" if self.session.has_option("HexTagIDs") else tag_id
        else:
            shown_id = re.sub(r"[^-\w]", lambda found: f"{ord(found[0]):02x}", tag_id)
        groups = [
            tag.group0,
            tag.group1,
            tag.group2,
            f"Doc{tag.document}" if tag.document else "Main",
            f"Copy{copy[1]}" if copy and copy[1] != "0" else "",
            (tag.path or tag.group1) if has_path else "",
            tag.format,
            f"ID-{shown_id}",
        ]
        if mie := _MIE_GROUP.fullmatch(tag.group1):
            number, name, last = mie[1], mie[2], mie[3]
            other_number, other_last = "" if number else "1", "" if last else "1"
            groups += [
                "",
                f"MIE{number or '1'}",
                f"MIE{other_number}-{name}{last}",
                f"MIE{number}-{name}{other_last}",
                f"MIE{other_number}-{name}{other_last}",
            ]
        return groups

    def group(self, key: str, family: int) -> str:
        groups = self.groups(key)
        return groups[family] if family < len(groups) else ""

    def in_groups(self, wanted: str, keys: Iterable[str]) -> list[str]:
        """Return the keys of the tags in all of some groups, such as ``1IFD0:Main``."""
        parts: list[tuple[int | None, str]] = []
        for part in wanted.split(":"):
            match = _FAMILY.match(part)
            assert match is not None
            name = part[match.end() :]
            family = int(match[1]) if match[1] else None
            if match[2]:
                parts.append((7, name))
                continue
            name = "" if name.lower() == "copy0" else name.lower()
            parts.append((family, name))
        return [key for key in keys if self._is_in(key, parts)]

    def _is_in(self, key: str, parts: Sequence[tuple[int | None, str]]) -> bool:
        groups: list[str] | None = None
        for family, name in parts:
            if name in _ALL_GROUPS:
                continue
            groups = groups or [group.lower() for group in self.groups(key)]
            if family == 7:
                if not is_same_id(self.tag_id(key), name):
                    return False
            elif family is not None:
                if family >= len(groups) or groups[family] != name:
                    return False
            elif name not in groups:
                return False
        return True

    # --- requests ----------------------------------------------------------------------

    def find(self, requests: Sequence[str], *, with_duplicates: bool = True) -> list[str]:
        """Return the keys of the tags that names stand for. Source: sub SetFoundTags."""
        found: list[str] = []
        for request in requests:
            groups, _, name = request.rpartition(":")
            source = self
            alternate = ""
            if match := _ALTERNATE.search(request):
                alternate = f"File{match[1]}"
                source = self.alternates.get(alternate, self)
            matching = source._matching(groups, name.removesuffix("#"), with_duplicates)
            if source is not self:
                matching = [self._borrow(source, alternate, key) for key in matching]
            found.extend(matching)
        return found

    def _matching(self, groups: str, name: str, with_duplicates: bool) -> list[str]:
        is_any_group = groups.lower() in _ALL_GROUPS
        includes_copies = with_duplicates or is_any_group
        is_wildcard = "*" in name or "?" in name or name.lower() == "all"
        pattern = name_pattern("*" if name.lower() == "all" else name)
        keys = [
            key
            for key in self.keys
            if pattern.fullmatch(key.partition(" ")[0])
            and (includes_copies or (groups and not is_wildcard) or " " not in key)
        ]
        if groups and not is_any_group:
            # the group of the file itself was looked up already
            others = ":".join(part for part in groups.split(":") if not is_alternate(part))
            keys = self.in_groups(others, keys) if others else keys
        if len(keys) > 1 and not (with_duplicates or is_wildcard or is_any_group):
            best = max(enumerate(keys), key=lambda item: (self.session.priority_of(item[1]), item))
            keys = [best[1]]
        return keys

    def _borrow(self, source: FileTags, name: str, key: str) -> str:
        own, space, copy = key.partition(" ")
        shown = f"{own} #[{name}]{space}{copy}"
        self.borrowed[shown] = source, key
        return shown


def is_alternate(group: str) -> bool:
    return re.fullmatch(r"8?file\d+", group, re.IGNORECASE | re.ASCII) is not None


def name_pattern(name: str) -> re.Pattern[str]:
    """Return a pattern for names of tags, with ``*`` and ``?`` for letters."""
    kept = re.sub(r"[^-\w*?]", "", name, flags=re.ASCII)
    source = kept.replace("*", r"[-\w]*").replace("?", r"[-\w]")
    return re.compile(source, re.IGNORECASE | re.ASCII)


def _with_each_text(value: FoundValue | None, change: Callable[[str], str]) -> FoundValue | None:
    """Return a value with its texts changed, but not binary data."""
    if isinstance(value, str):
        return change(value)
    if isinstance(value, list):
        return [item for part in value if (item := _with_each_text(part, change)) is not None]
    if isinstance(value, dict):
        changed = ((name, _with_each_text(part, change)) for name, part in value.items())
        return {name: part for name, part in changed if part is not None}
    return value


def _found_value(value: VmValue) -> FoundValue | None:
    if isinstance(value, ArrayReferenceValue):
        value = [*value.values]
    if isinstance(value, list):
        items = (_found_value(item) for item in value)
        return [item for item in items if item is not None]
    if isinstance(value, ScalarReferenceValue):
        return perl_string(value.value).encode("latin-1", "replace")
    if isinstance(value, HashReferenceValue):
        # a structure that a Composite tag of the user has made
        fields = {entry.key: _found_value(entry.value) for entry in value.entries}
        return {name: item for name, item in fields.items() if item is not None}
    return None if value is None else perl_string(value)


def _found_structure(value: StructureItem) -> FoundValue | None:
    if isinstance(value, dict):
        fields = {name: _found_structure(item) for name, item in value.items()}
        return {name: item for name, item in fields.items() if item is not None}
    if isinstance(value, list):
        return [found for item in value if (found := _found_structure(item)) is not None]
    return _found_value(value)


def structure_text(value: FoundValue) -> str:
    """Return a structure or a list as text. Source: XMPStruct.pl, sub SerializeStruct."""
    return serialized(_shown(value))


def _shown(value: FoundValue) -> StructuredData:
    if isinstance(value, dict):
        return {name: _shown(item) for name, item in value.items()}
    if isinstance(value, list):
        return [_shown(item) for item in value]
    return f"(Binary data {len(value)} bytes)" if isinstance(value, bytes) else value


# --- reading --------------------------------------------------------------------------------


def read_file_tags(source: str | bytes, options: Mapping[str, OptionValue]) -> FileTags:
    """Read a file by its name, or data. Raises ``SourceFileError`` if it cannot be opened."""
    settings = {name: str(value) for name, value in options.items() if value is not None}
    unknown = int(settings.pop("Unknown", "0") or 0)
    runtime = ReadGraphRuntimeOptions(
        unknown_tag_level=0 if unknown < 1 else 1 if unknown == 1 else 2,
        request_all_level=int(settings.pop("RequestAll", "0") or 0),
        extract_embedded_level=int(settings.pop("ExtractEmbedded", "0") or 0),
        exiftool_options=tuple(settings.items()),
    )
    token = set_dispatch_read_graph_runtime_options(runtime)
    try:
        if isinstance(source, bytes):
            return FileTags(whole_file_session([], FileContent(BytesIO(source)), "", runtime))
        shown = system_name(source)
        path = GivenPath(shown)
        if path.is_dir():
            return FileTags(directory_session(file_system_tags(path, shown), runtime))
        try:
            with path.open("rb") as opened:
                tags = file_system_tags(path, shown)
                session = whole_file_session(tags, FileContent(opened), path.name, runtime)
        except OSError as error:
            raise SourceFileError(source) from error
    finally:
        reset_dispatch_read_graph_runtime_options(token)
    return FileTags(session)


def tags_from_values(values: Mapping[str, FoundValue]) -> FileTags:
    """Return tags with values that are given by names such as ``EXIF:IFD0:Make``."""
    tags = FileTags(Session("", ""))
    for name, value in values.items():
        *groups, tag = name.split(":")
        while len(groups) < 2:
            groups.insert(0, "All")
        found = tags.session.adopt(tag, "", "", (groups[0], groups[1], "Other"))
        key = next((key for key, own in tags.session.tags.items() if own is found), "")
        tags.given[key] = value
    return tags
