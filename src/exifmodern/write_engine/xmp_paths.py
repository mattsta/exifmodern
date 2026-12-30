"""Where a tag is in XMP: the elements around its value, such as ``dc:subject/rdf:Bag/rdf:li 10``.

Source: lib/Image/ExifTool/WriteXMP.pl, subs SetPropertyPath and ConformPathToNamespace.
"""

from __future__ import annotations

lazy import re
lazy from functools import cache

lazy from exifmodern.write_engine.rules import WriteRule
lazy from exifmodern.write_engine.structures import Structure, namespace_uri, structure_of

# the first item of a list: the number of digits in its index, and the index
FIRST_ITEM = "rdf:li 10"
_INDEX = re.compile(r" \d+", re.ASCII)
_LAST_INDEX = re.compile(r".* (\d+)", re.ASCII)
_LIST_OF_LANGUAGES = re.compile(r".* (\d+).*? \d+", re.ASCII)


@cache
def property_path(rule: WriteRule) -> str:
    """Return the path of a tag, or an empty string if its namespace is unknown."""
    if rule.source is not None:
        return property_path(rule.source)
    parent_id = rule.text("ParentTagID")
    if not parent_id:
        return _own_path(rule, rule.text("Namespace") or rule.info.table.text("NAMESPACE"))
    parent = rule.table.rules(parent_id)[0]
    definition = structure_of(parent)
    name = rule.info.tag_id.removeprefix(parent_id)
    field_rule = definition.flattened_field(name) if definition is not None else None
    if definition is None or field_rule is None:
        return ""
    return f"{property_path(parent)}/{field_path(definition, field_rule)}"


def field_path(definition: Structure, rule: WriteRule) -> str:
    """Return the path of a field from the structure that it is in."""
    if not definition.owns(rule):
        return property_path(rule)
    return _own_path(rule, rule.text("Namespace") or definition.namespace or "")


def _own_path(rule: WriteRule, namespace: str) -> str:
    if not namespace:
        return ""
    path, list_type = f"{namespace}:{rule.info.tag_id}", rule.info.text("List")
    if list_type not in {"", "0", "1"}:
        path += f"/rdf:{list_type}/{FIRST_ITEM}"
    if rule.text("Writable") == "lang-alt":
        path += f"/rdf:Alt/{FIRST_ITEM}"
    return path


def with_known_prefixes(path: str, namespaces: dict[str, str]) -> str:
    """Use the prefixes that a file has for the same namespaces."""
    names = path.split("/")
    for index, name in enumerate(names):
        prefix, colon, rest = name.partition(":")
        if not colon or not prefix or prefix in namespaces:
            continue
        uri = namespace_uri(prefix)
        for other, used in namespaces.items():
            if uri and used == uri:
                names[index] = f"{other}:{rest}"
                break
    return "/".join(names)


# --- indices ---------------------------------------------------------------------------------


def any_index(path: str) -> str:
    """Return a pattern for a path with any indices in it."""
    return _INDEX.sub(r" \\d+", path)


def numbered(number: int) -> str:
    """Return an index with the number of its digits in front, which gives the right order."""
    return f"{len(str(number))}{number}"


def next_index(index: str) -> str:
    return numbered(int(index[1:] or 0) + 1)


def index_place(path: str, *, is_list_of_languages: bool = False) -> tuple[int, int] | None:
    """Return where the last index is in a path, or the one of a list whose items are lists."""
    found = (_LIST_OF_LANGUAGES if is_list_of_languages else _LAST_INDEX).match(path)
    return found.span(1) if found else None


def with_index(path: str, place: tuple[int, int], index: str) -> str:
    return path[: place[0]] + index + path[place[1] :]
