"""Choose which tags to show, in which order, and under which group names.

Source: ../exiftool/lib/Image/ExifTool.pm, subs SetFoundTags, GroupMatches, GetGroup and
GetTagList, and the loop over found tags in ../exiftool/exiftool. All work on one list of
tags in the order in which they were found. Of several tags with one name, one is preferred,
and the others have a copy number.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
lazy from contextvars import ContextVar
lazy from dataclasses import replace

lazy from exifmodern.light_dataclasses import dataclass, record
lazy from exifmodern.read_graph_runtime.exif_tags import TAG_TABLE_SOURCE
lazy from exifmodern.read_graph_runtime.models import ReadTag, TagValue
lazy from exifmodern.read_graph_runtime.wanted_tags import TagPattern
lazy from exifmodern.table_engine.tables import is_same_id, value_before_printing

_GROUP_PART_RE = re.compile(r"(\d*)(id-)?(.*)", re.IGNORECASE | re.DOTALL)
_HEX_ID = re.compile(r"0x[0-9a-f]+")
_COPY_FAMILY, _ID_FAMILY = 4, 7
_FILE = re.compile(r"8?(file\d+)", re.IGNORECASE | re.ASCII)
_ALL = frozenset({"*", "all"})


@record
class SelectedTag:
    """A tag to show. ``tag`` is ``None`` for a requested tag that the file does not have."""

    request: str
    tag: ReadTag | None
    # "-Tag#" asks for the value before it is converted to text
    is_unconverted: bool = False


@record
class OutputTag:
    """A line of output."""

    group: str | None
    name: str
    value: TagValue
    tag: ReadTag | None
    # where the tag was found, counted from the first one
    position: int = 0
    # asked for with "#", as the value before it is converted to text
    is_unconverted: bool = False
    # the file has no such value, and this is what -f shows for it
    is_forced: bool = False

    @property
    def key(self) -> str:
        return self.name if self.group is None else f"{self.group}:{self.name}"

    @property
    def table_name(self) -> str:
        return "" if self.tag is None else self.tag.provenance.table_name

    @property
    def description(self) -> str | None:
        """What the tag's own entry says about it. See ``ReadTag``."""
        return None if self.tag is None else self.tag.description


@dataclass(frozen=True, slots=True)
class TagRequest:
    """A request such as ``EXIF:1IFD0:Image*#``."""

    text: str
    groups: tuple[str, ...]
    name: str
    is_unconverted: bool

    @property
    def has_any_group(self) -> bool:
        return len(self.groups) == 1 and self.groups[0].lower() in _ALL

    @property
    def other_file(self) -> str | None:
        """The group of another file that the tag is in, such as ``File1``."""
        files = (
            match[1].capitalize() for group in self.groups if (match := _FILE.fullmatch(group))
        )
        return next(files, None)

    @property
    def is_wildcard(self) -> bool:
        return self.name.lower() in _ALL or any(character in self.name for character in "*?")

    def name_pattern(self) -> re.Pattern[str]:
        if self.name.lower() in _ALL:
            return re.compile(r".*", re.DOTALL)
        parts = re.split(r"([*?])", re.sub(r"[^-\w*?]", "", self.name, flags=re.ASCII))
        wildcards = {"*": r"[-\w]*", "?": r"[-\w]"}
        source = "".join(wildcards.get(part, re.escape(part)) for part in parts)
        return re.compile(source, re.IGNORECASE)

    def wanted(self) -> TagPattern:
        """Return what can be known of this before the values of tags are."""
        name = None if self.name.lower() in _ALL else self.name_pattern()
        groups = () if self.has_any_group else tuple(group.lower() for group in self.groups)
        return TagPattern(name, groups, finds_copies=bool(self.groups))


def parse_request(text: str) -> TagRequest:
    groups, name = _group_and_name(text)
    names = tuple(filter(None, (groups or "").split(":")))
    return TagRequest(text, names, name.removesuffix("#"), name.endswith("#"))


def _group_and_name(text: str) -> tuple[str | None, str]:
    """Split a request. A colon at the end is a part of the name, which then is a wrong one."""
    text = text.removeprefix("-")
    found = re.fullmatch(r"(.*):(.+)", text, re.DOTALL)
    return (None, text) if found is None else (found[1], found[2])


# --- groups -----------------------------------------------------------------------------


# whether names of tag IDs, as groups of family 7, have hexadecimal numbers
uses_hex_ids: ContextVar[bool] = ContextVar("uses_hex_ids", default=False)
keeps_empty_groups: ContextVar[bool] = ContextVar("keeps_empty_groups", default=False)


def tag_groups(tag: ReadTag) -> tuple[str, ...]:
    """Return the groups of a tag in families 0 to 8."""
    provenance = tag.provenance
    location = provenance.family_1_group or provenance.group
    document = (provenance.family_3_group or "").removeprefix("Doc").replace("Main", "")
    tag_id = provenance.tag_id or tag.name
    if re.fullmatch(r"0x[0-9a-f]+", tag_id):
        tag_id = str(int(tag_id, 16))
    if tag_id.isdigit() and uses_hex_ids.get():
        tag_id = f"0x{int(tag_id):x}"
    tag_id = re.sub(r"[^-\w]", lambda match: f"{ord(match[0]):02x}", tag_id)
    return (
        provenance.family_0_group or location,
        location,
        provenance.family_2_group or location,
        f"Doc{document}" if document else "Main",
        provenance.family_4_instance_group or "",
        provenance.family_5_group or location,
        provenance.family_6_group or "",
        f"ID-{tag_id}",
        provenance.family_8_group or "",
    )


def group_label(tag: ReadTag, families: Sequence[int]) -> str:
    """Return the name of a tag's group in one family, or in several, joined by colons."""
    groups = tag_groups(tag)
    if len(families) == 1:
        # ExifTool has no name for others either
        return groups[families[0]] if families[0] < len(groups) else ""
    names = [groups[family] if family < len(groups) else "" for family in families]
    if keeps_empty_groups.get():
        return ":".join(names)
    label: list[str] = []
    for name in names:
        # a name that the one before it repeats, and one without content, say nothing
        if name and name not in label[-1:]:
            label.append(name)
    if len(label) > 1 and label[0] == "Main":
        del label[0]
    return ":".join(label)


def matches_groups(tag: ReadTag, wanted: Iterable[str]) -> bool:
    """Whether a tag is in all of the groups. ``1IFD0`` is a group of family 1 only."""
    groups = tag_groups(tag)
    names = {name.lower() for name in groups}
    # some readers have a name of their own for a group
    names.add(tag.provenance.group.lower())
    for part in wanted:
        match = _GROUP_PART_RE.fullmatch(part)
        assert match is not None
        family, is_id, name = match[1], match[2], match[3].lower()
        if name in _ALL:
            continue
        if is_id or family == str(_ID_FAMILY):
            tag_id = tag.provenance.tag_id or tag.name
            if not is_same_id(
                str(int(tag_id, 16)) if _HEX_ID.fullmatch(tag_id) else tag_id, match[3]
            ):
                return False
            continue
        name = "" if name == "copy0" else name
        if family:
            if int(family) >= len(groups) or groups[int(family)].lower() != name:
                return False
        elif name not in names or (not name and groups[_COPY_FAMILY]):
            return False
    return True


# --- selection --------------------------------------------------------------------------


def select_tags(
    tags: Sequence[ReadTag],
    requests: Sequence[str] = (),
    exclusions: Sequence[str] = (),
    *,
    keeps_duplicates: bool = False,
    group_options: Mapping[str, str] | None = None,
) -> list[SelectedTag]:
    """Return the tags to show, in the order of the requests, and then of the file.

    ``group_options`` are ExifTool's options such as ``Group1``, whose value is the name of a
    group in this family to show, or of one to leave out after a minus sign.
    """
    wanted = _wanted_groups(group_options or {})
    considers_duplicates = keeps_duplicates or bool(exclusions or wanted)
    if requests:
        selected = [
            item
            for text in requests
            for item in _requested_tags(tags, parse_request(text), considers_duplicates)
        ]
    else:
        selected = [
            SelectedTag(tag.name, tag)
            for tag in tags
            if (considers_duplicates or not tag.is_duplicate)
            and tag.provenance.family_8_group is None
        ]
    if exclusions:
        patterns = [parse_request(text) for text in exclusions]
        selected = [item for item in selected if not _is_excluded(item, patterns)]
    ranks = [_group_rank(item, wanted) for item in selected]
    kept = [(item, rank) for item, rank in zip(selected, ranks, strict=True) if rank]
    if keeps_duplicates or not (exclusions or wanted):
        return [item for item, _rank in kept]
    return _without_duplicates(
        [(item, rank) for item, rank in kept if item.tag is None or not item.tag.lacks_original]
    )


def request_problems(requests: Iterable[str], *, considers_duplicates: bool) -> Iterator[str]:
    """Tell which requests cannot be for a tag. Source: sub SetFoundTags."""
    for text in requests:
        group, name = _group_and_name(text)
        name = name.removesuffix("#")
        if group is not None and not re.fullmatch(r"[-\w:]*|\*", group, re.ASCII):
            yield f"Invalid group name '{group}'"
        if group is not None or considers_duplicates or re.search(r"[*?]", name):
            continue
        if not re.fullmatch(r"[-\w]+", name, re.ASCII):
            yield f"Invalid tag name '{name}'"


def _wanted_groups(options: Mapping[str, str]) -> dict[tuple[int, ...], dict[str, int]]:
    """Return the names of groups by their families, with their priority, or 0 to leave them out."""
    wanted: dict[tuple[int, ...], dict[str, int]] = {}
    given = sorted(item for item in options.items() if item[1] not in {"", "0"})
    for order, (option, name) in enumerate(given, 1):
        families = tuple(int(number) for number in re.findall(r"\d+", option)) or (0,)
        is_excluded = name.startswith("-")
        names = wanted.setdefault(families, {})
        names[name.removeprefix("-")] = 0 if is_excluded else order
    return wanted


def _group_rank(item: SelectedTag, wanted: Mapping[tuple[int, ...], Mapping[str, int]]) -> int:
    """Return which wish a tag fulfils, starting with 1, or 0 if it is not wanted."""
    ranks = [
        names[name]
        for families, names in wanted.items()
        if (name := "" if item.tag is None else group_label(item.tag, families)) in names
    ]
    if 0 in ranks:
        return 0
    has_wishes = any(rank for names in wanted.values() for rank in names.values())
    return min(ranks, default=0 if has_wishes else 1)


def _requested_tags(
    tags: Sequence[ReadTag], request: TagRequest, considers_duplicates: bool
) -> list[SelectedTag]:
    pattern = request.name_pattern()
    is_plain = not (considers_duplicates or request.groups or request.is_wildcard)
    if is_plain and not re.fullmatch(r"[-\w]+", request.name, re.ASCII):
        return [SelectedTag(request.text, None)]
    # "EXIF:all" means the preferred tags that are in this group, and "all:Make" any copy
    includes_all = considers_duplicates or (
        bool(request.groups) and (request.has_any_group or not request.is_wildcard)
    )
    matches = [
        tag
        for tag in tags
        if pattern.fullmatch(tag.name)
        and tag.provenance.family_8_group == request.other_file
        and (includes_all or not tag.is_duplicate)
        and (request.has_any_group or matches_groups(tag, request.groups))
    ]
    if not matches:
        return [] if request.is_wildcard else [SelectedTag(request.text, None)]
    if len(matches) > 1 and not (
        considers_duplicates or request.is_wildcard or request.has_any_group
    ):
        # the last one with the highest priority
        matches = [max(enumerate(matches), key=lambda item: (item[1].priority or 1, item[0]))[1]]
    return [SelectedTag(request.text, tag, request.is_unconverted) for tag in matches]


def _is_excluded(item: SelectedTag, patterns: Sequence[TagRequest]) -> bool:
    tag = item.tag
    return tag is not None and any(
        pattern.name_pattern().fullmatch(tag.name)
        and (pattern.has_any_group or matches_groups(tag, pattern.groups))
        for pattern in patterns
    )


def _without_duplicates(selected: list[tuple[SelectedTag, int]]) -> list[SelectedTag]:
    """Keep the tag of each name in the first group that is wanted.

    Of several in one group, it is the preferred one or that with the highest copy number. One that
    was asked for more than once stays each time.
    """
    best: dict[str, tuple[float, float, int | str]] = {}
    for item, rank in selected:
        name = item.request if item.tag is None else item.tag.name
        value = (-rank, _copy_rank(item), _identity(item))
        if name not in best or value[:2] > best[name][:2]:
            best[name] = value
    kept = {identity for _rank, _copy, identity in best.values()}
    return [item for item, _rank in selected if _identity(item) in kept]


def _identity(item: SelectedTag) -> int | str:
    return item.request if item.tag is None else id(item.tag)


def _copy_rank(item: SelectedTag) -> float:
    tag = item.tag
    if tag is None or not tag.is_duplicate:
        return float("inf")
    return tag.provenance.duplicate_instance_ordinal or 0


# --- output -----------------------------------------------------------------------------


def output_tags(
    selected: Iterable[SelectedTag],
    families: Sequence[int] | None,
    *,
    is_numeric: bool,
    positions: Mapping[int, int] | None = None,
) -> list[OutputTag]:
    """Return the lines to show for the tags that were found.

    ``families`` names their groups, and ``positions`` has their places by their identity.
    """
    result = []
    for item in selected:
        if item.tag is None:
            continue
        tag = with_numeric_value(item.tag) if is_numeric or item.is_unconverted else item.tag
        group = None if families is None else group_label(tag, families)
        position = (positions or {}).get(id(item.tag), 0)
        result.append(OutputTag(group, tag.name, tag.value, tag, position, item.is_unconverted))
    return result


def in_file_order(tags: Iterable[OutputTag]) -> list[OutputTag]:
    return sorted(tags, key=lambda tag: tag.position)


def in_group_order(
    tags: Iterable[OutputTag],
    *,
    first: Iterable[OutputTag],
    name: Callable[[OutputTag], str | None] = lambda tag: tag.group,
) -> list[OutputTag]:
    """Put the tags of each group together.

    ``first`` has the same tags in the order that tells which group comes first.
    """
    groups: dict[str | None, list[OutputTag]] = {name(tag): [] for tag in first}
    for tag in tags:
        groups[name(tag)].append(tag)
    return [tag for group in groups.values() for tag in group]


def without_repeated_keys(tags: Sequence[OutputTag]) -> list[OutputTag]:
    """Keep one tag for each key, for formats that do not allow more, such as JSON.

    It is the preferred tag if that has the same key, and the first one otherwise.
    """
    preferred = {tag.key for tag in tags if tag.tag is not None and not tag.tag.is_duplicate}
    result: dict[str, OutputTag] = {}
    for tag in tags:
        is_copy = tag.tag is not None and tag.tag.is_duplicate
        if tag.key not in result and not (is_copy and tag.key in preferred):
            result[tag.key] = tag
    return list(result.values())


def with_numeric_value(tag: ReadTag) -> ReadTag:
    """Replace a tag's text by the value it stands for."""
    number = tag.numeric_value
    # the table engine always gives the value if it differs
    is_complete = tag.provenance.source == TAG_TABLE_SOURCE
    if number is None and isinstance(tag.value, str) and not is_complete:
        if tag.name == "FileTypeExtension":
            number = tag.value.upper()
        else:
            table_name = tag.provenance.table_name
            number = value_before_printing(table_name, tag.name, tag.value)
    return tag if number is None else replace(tag, value=number, numeric_value=number)
