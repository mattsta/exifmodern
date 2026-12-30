"""Put the structures of XMP together again, for ExifTool's option Struct.

XMP is read as one flat tag for each value. With the option, each tag keeps its place in the
structures around it, and here they are rebuilt from these places.

Source: ../exiftool/lib/Image/ExifTool/XMPStruct.pl, subs RestoreStruct and ConvertStruct.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Callable

lazy from exifmodern.json_types import JsonObject
lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ArrayReferenceValue,
    HashReferenceEntry,
    HashReferenceValue,
    VmScalar,
    VmValue,
)
lazy from exifmodern.table_engine.session import FoundTag, Session
lazy from exifmodern.table_engine.tables import (
    TagInfo,
    TagTable,
    new_tag_info,
    package_hash,
    tag_name,
)
lazy from exifmodern.table_engine.values import PathPart, StructureItem

# finds the entry for a tag ID in a table, also one that was made while reading
type FindEntry = Callable[[TagTable, str], TagInfo | None]


class _PlacingError(ValueError):
    """A value does not fit in with the others. The argument is ExifTool's number for it."""


# --- rebuilding ---------------------------------------------------------------------------


class _Restorer:
    def __init__(self, session: Session, made: dict[tuple[str, str], TagInfo]) -> None:
        self._session = session
        self._made = made
        # the outermost structures and lists, by the identity of their entries
        self._roots: dict[str, StructureItem] = {}
        self._structures: dict[str, tuple[TagInfo, float]] = {}
        self._list_keys: dict[str, str] = {}
        self._lists: list[list[StructureItem]] = []

    def restore(self) -> None:
        session = self._session
        # of values that claim the same place, the first one in the file gets it
        for key, tag in sorted(session.tags.items(), key=lambda item: item[1].order):
            if tag.places and session.tags.get(key) is tag:
                places, tag.places = tag.places, []
                self._restore_tag(key, tag, places)
        for items in self._lists:
            items[:] = ["" if item is None else item for item in items]
        for root, key in self._list_keys.items():
            session.tags[key].set_structure(self._roots[root])
        for root, (info, order) in sorted(self._structures.items(), key=lambda item: item[1][1]):
            if root in self._roots:
                self._add_structure(info, self._roots[root], order)

    def _restore_tag(self, key: str, tag: FoundTag, places: list[PathPart]) -> None:
        outer = self._outer_entry(tag.info, places)
        if outer is None:
            return
        root = str(id(outer))
        old = self._roots.get(root)
        try:
            self._place(root, tag, places)
        except _PlacingError as error:
            info = tag.info
            prefix = info.text("Namespace") or info.table.text("NAMESPACE")
            self._warn(f"Error {error} placing {prefix}:{info.tag_id} in structure or list", 1)
            if old is None:
                self._roots.pop(root, None)
            return
        if outer is tag.info:
            self._keep_list(key, tag, root, is_new=old is None)
            return
        order = tag.order - 0.5
        if root in self._structures:
            order = min(order, self._structures[root][1])
        self._structures[root] = (outer, order)
        if not self._session.keeps_flat_tags or id(tag) in self._session.flat_items:
            self._session.remove(key)
        elif (items := self._session.flat_lists.pop(id(tag), None)) is not None:
            tag.raw = [*items]

    def _warn(self, message: str, minor: int = 0) -> None:
        """Tell about a problem, unless this is no XMP, but XML in another file."""
        if not self._session.fields.get("NO_STRUCT_WARN"):
            self._session.warn(message, minor)

    def _outer_entry(self, info: TagInfo, places: list[PathPart]) -> TagInfo | None:
        """Return the entry of the outermost structure, or of the list itself."""
        if len(places) == 1:
            return info
        table, name = info.table, places[0].name
        entries = (
            [self._made[table.name, name]] if (table.name, name) in self._made else table.tags(name)
        )
        if len(entries) > 1:
            return None
        if entries:
            if entries[0].properties.get("Struct"):
                return entries[0]
            self._warn(f"{entries[0].name} is not a structure!")
            return None
        group, title = table.group(0) or "XMP", name
        if match := re.fullmatch(r"(.+):(.+)", name, re.DOTALL):
            prefix, title = match[1].removeprefix("XMP-"), match[2]
            group += f"-{_usual_prefix(prefix)}"
        entry = new_tag_info(table, name, tag_name(title))
        groups: JsonObject = {"1": group}
        entry.properties["Groups"] = groups
        entry.properties["Struct"] = {"STRUCT_NAME": "XMP Unknown"}
        self._made[table.name, name] = entry
        return entry

    def _place(self, root: str, tag: FoundTag, places: list[PathPart]) -> None:
        """Put a value into the structures and lists around it, making those that are new."""
        info, value = tag.info, _item(tag.raw)
        language = info.name.partition("-")[2] if "-" in info.tag_id else ""
        fields: dict[str, StructureItem] = self._roots
        name = root
        for depth, part in enumerate(places):
            is_last = depth == len(places) - 1
            indices = part.places
            if depth:
                name = _field_name(part.name)
            if is_last and indices:
                if info.text("Writable") == "lang-alt":
                    indices = indices[:-1]
                if language and depth:
                    name += f"-{language}"
            known = fields.get(name)
            if not indices:
                if known is not None:
                    # ExifTool forgets a value if there is a structure in its place. The data of
                    # an image are no loss, because only their size is told
                    is_lost = is_last and value and not info.has("Binary")
                    if not isinstance(known, dict) or is_lost:
                        raise _PlacingError(3)
                    fields = known
                elif is_last:
                    fields[name] = value
                    return
                else:
                    fields = _new_fields(fields, name)
                continue
            if known is None:
                known = fields[name] = []
            if not isinstance(known, list):
                raise _PlacingError(2)
            items, index = self._innermost_list(known, indices)
            inner = items[index] if index < len(items) else None
            if isinstance(inner, dict):
                fields = inner
                continue
            _make_room(items, index)
            self._lists.append(items)
            if is_last:
                items[index] = value
                return
            fields = {}
            items[index] = fields

    def _innermost_list(
        self, items: list[StructureItem], indices: list[str]
    ) -> tuple[list[StructureItem], int]:
        """Go down into lists of lists."""
        index = int(indices[0][1:] or 0)
        for place in indices[1:]:
            inner = items[index] if index < len(items) else None
            if inner is not None and not isinstance(inner, list):
                break
            if inner is None:
                self._lists.append(items)
                _make_room(items, index)
                inner = items[index] = []
            items, index = inner, int(place[1:] or 0)
        return items, index

    def _keep_list(self, key: str, tag: FoundTag, root: str, *, is_new: bool) -> None:
        """Store a list, or a value of its own, as the tag with the first key for it."""
        session = self._session
        other_key = self._list_keys.get(root)
        if not is_new and other_key is not None:
            other = session.tags[other_key]
            order = min(tag.order, other.order)
            if other_key < key:
                other.order = order
                session.remove(key)
                return
            tag.order = order
            session.remove(other_key)
        self._list_keys[root] = key

    def _add_structure(self, info: TagInfo, content: StructureItem, order: float) -> None:
        for tag in self._session.tags.values():
            if tag.structure is content:
                tag.order = order
                return
        key = self._session.found(info, "")
        if key is not None:
            tag = self._session.tags[key]
            tag.set_structure(content)
            tag.order = order


def restore_structures(session: Session, made: dict[tuple[str, str], TagInfo]) -> None:
    """Replace the flat tags by structures. ``made`` has entries that no table has."""
    _Restorer(session, made).restore()


def _usual_prefix(prefix: str) -> str:
    return str(package_hash("Image::ExifTool::XMP::stdXlatNS").get(prefix, prefix))


def _field_name(name: str) -> str:
    if match := re.fullmatch(r"(.+):(.+)", name, re.DOTALL):
        return f"XMP-{_usual_prefix(match[1])}:{upper_first(match[2])}"
    return upper_first(name)


def _new_fields(fields: dict[str, StructureItem], name: str) -> dict[str, StructureItem]:
    inner: dict[str, StructureItem] = {}
    fields[name] = inner
    return inner


def _make_room(items: list[StructureItem], index: int) -> None:
    items += [None] * (index + 1 - len(items))


def _item(value: VmValue) -> StructureItem:
    if isinstance(value, list):
        return [*value]
    if isinstance(value, ArrayReferenceValue):
        return [*value.values]
    return None if isinstance(value, HashReferenceValue) else value


def as_vm_value(content: StructureItem) -> VmScalar:
    """Return a structure as expressions see it."""
    if isinstance(content, dict):
        return HashReferenceValue(
            tuple(HashReferenceEntry(name, as_vm_value(item)) for name, item in content.items())
        )
    if isinstance(content, list):
        return ArrayReferenceValue([as_vm_value(item) for item in content])
    return content


def from_vm_value(value: VmScalar) -> StructureItem:
    """Return the structure that a conversion made. ExifTool sorts its fields by name."""
    if isinstance(value, HashReferenceValue):
        fields = sorted(value.entries, key=lambda entry: entry.key)
        return {entry.key: from_vm_value(entry.value) for entry in fields}
    if isinstance(value, ArrayReferenceValue):
        return [from_vm_value(item) for item in value.values]
    return value


# --- conversion ---------------------------------------------------------------------------


def convert_structure(
    session: Session,
    info: TagInfo,
    value: StructureItem,
    find: FindEntry,
    *,
    is_print: bool,
    keeps_order: bool = False,
    parent_id: str = "",
) -> StructureItem:
    """Convert all values in a structure. Each field has the conversions of its flat tag."""
    if isinstance(value, dict):
        parent_id = parent_id or info.tag_id
        result: dict[str, StructureItem] = {}
        for name in value if keeps_order else sorted(value):
            tag_id = parent_id + upper_first(name)
            entry = find(info.table, tag_id)
            if entry is None and (match := re.match(r"XMP-(.*?:)(.*)", name, re.DOTALL)):
                tag_id = match[1] + parent_id + upper_first(match[2])
                entry = find(info.table, tag_id)
            converted = convert_structure(
                session,
                entry or info,
                value[name],
                find,
                is_print=is_print,
                keeps_order=keeps_order,
                parent_id=tag_id if isinstance(value[name], (dict, list)) else "",
            )
            if converted is not None:
                result[name] = converted
        return result
    if isinstance(value, list):
        items = (
            convert_structure(
                session,
                info,
                item,
                find,
                is_print=is_print,
                keeps_order=keeps_order,
                parent_id=parent_id,
            )
            for item in value
        )
        return [item for item in items if item is not None]
    before_printing, printed = session.convert_value(info, value)
    return _item(printed if is_print else before_printing)
