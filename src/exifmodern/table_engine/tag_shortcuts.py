"""Names that stand for several tags, such as AllDates.

Source: lib/Image/ExifTool.pm, sub ExpandShortcuts.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Iterable, Iterator
lazy from functools import cache

lazy from exifmodern.table_engine.tables import package_variable

_COPY = re.compile(r"(.+?)([-+]?[<>].+)", re.DOTALL)
_DESTINATION = re.compile(r"([-+]?[<>])(.+:)?(.+)", re.DOTALL)
_TO_TAG = re.compile(r"[-+]?>")


@cache
def _shortcuts() -> dict[str, list[str]]:
    """Return the tags for each name in lower case."""
    known = package_variable("Image::ExifTool::Shortcuts::Main")
    assert isinstance(known, dict)
    return {
        name.lower(): [str(tag) for tag in tags]
        for name, tags in known.items()
        if isinstance(tags, list)
    }


def expand_shortcuts(names: Iterable[str], *, keeps_suffix: bool = True) -> list[str]:
    """Replace shortcuts in names of tags, in exclusions, and in copies such as ``a<b``.

    Without ``keeps_suffix``, a ``#`` at the end is removed.
    """
    found: list[str] = []
    for name in names:
        expand = _exclusions if name.startswith("-") else _copies
        found.extend(expand(name, keeps_suffix))
    return found


def _split(name: str, keeps_suffix: bool) -> tuple[str, str, str]:
    """Return the groups with their colon, the name, and the suffix to keep."""
    groups, colon, tag = name.rpartition(":")
    if not (groups and tag):
        groups, colon, tag = "", "", name
    suffix = "#" if keeps_suffix and tag.endswith("#") else ""
    return groups + colon, tag.removesuffix("#"), suffix


def _exclusions(name: str, keeps_suffix: bool) -> Iterator[str]:
    groups, tag, suffix = _split(name[1:], keeps_suffix)
    tags = _shortcuts().get(tag.lower())
    if tags is None:
        yield f"-{groups}{tag}{suffix}"
        return
    for own in tags:
        if not own.startswith("-"):
            yield f"-{own}" if groups and ":" in own else f"-{groups}{own}"


def _copies(name: str, keeps_suffix: bool) -> Iterator[str]:
    copy = _COPY.fullmatch(name)
    others = [""]
    if copy:
        name = copy[1]
        others = [*_destinations(copy[2], keeps_suffix)]
    groups, tag, suffix = _split(name, keeps_suffix)
    tags = _shortcuts().get(tag.lower())
    for other in others:
        if tags is None:
            yield f"{groups}{tag}{suffix}{other}"
            continue
        for own in tags:
            if not (groups or other or suffix):
                yield own
            elif ":" in own:
                yield f"{own}{suffix}{other}"
            else:
                sign = "-" if own.startswith("-") else ""
                yield f"{sign}{groups}{own.removeprefix('-')}{suffix}{other}"


def _destinations(text: str, keeps_suffix: bool) -> Iterator[str]:
    """Yield what follows a tag that is copied, for each tag that a shortcut stands for."""
    found = _DESTINATION.fullmatch(text)
    if found is None or not (_TO_TAG.match(text) or "$" not in text):
        yield text
        return
    operator, groups = found[1], found[2] or ""
    suffix = "#" if keeps_suffix and found[3].endswith("#") else ""
    tags = _shortcuts().get(found[3].removesuffix("#").lower())
    if tags is None:
        yield text
        return
    for own in tags:
        if not own.startswith("-"):
            has_group = groups and ":" in own
            yield f"{operator}{'' if has_group else groups}{own}{suffix}"
