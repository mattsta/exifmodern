"""Tell which tags of a file an output can show, before their values are converted.

ExifTool reads all tags of a file, and then converts those that it returns. Source:
../exiftool/lib/Image/ExifTool.pm, subs SetFoundTags and GetInfo. The conversions are Perl code, and
take about as long as reading the file.
"""

from __future__ import annotations

lazy import re

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.session import FoundTag

# messages about a file, and the names for -o %o, which no request has to name
_ALWAYS = frozenset({"Warning", "Error", "OriginalRawFileName", "OriginalFileName"})
# groups that only the finished tag has: with the number of a family, IDs, copies, documents, and
# other files
_LATE_GROUP_RE = re.compile(r"\d.*|id-.*|copy\d*|doc.*|main|file\d+|all|\*", re.ASCII)


@dataclass(frozen=True, slots=True)
class TagPattern:
    """The tags that a request such as ``EXIF:Image*`` is for."""

    # none for any name
    name: re.Pattern[str] | None
    # in small letters. A tag has to be in all of them
    groups: tuple[str, ...] = ()
    # whether any group is named, also "all": the tag may then be the second one with its name
    finds_copies: bool = False

    def may_have_name(self, name: str) -> bool:
        return self.name is None or self.name.fullmatch(name) is not None

    def may_have_groups(self, tag: FoundTag) -> bool:
        """Whether a tag is in the groups, as far as one can tell before it is finished."""
        if not self.groups:
            return True
        known = {
            text.lower() for text in (tag.group0, tag.group1, tag.group2, tag.path, tag.format)
        }
        return all(group in known or _LATE_GROUP_RE.fullmatch(group) for group in self.groups)


@dataclass(frozen=True, slots=True)
class WantedTags:
    """The tags that an output can show. In doubt, it says that a tag is wanted."""

    # none if all tags are asked for. An empty list is for output without tags.
    requests: tuple[TagPattern, ...] | None = None
    # only those that are for any group
    exclusions: tuple[TagPattern, ...] = ()
    # whether to have the tags that another one of the same name takes precedence over
    keeps_copies: bool = True
    # whether to have the text of values. An output of numbers does not need PrintConv
    has_text: bool = True
    # In JSON, a name occurs once in each group. The families of these groups, or none if copies are
    # shown
    unique_in: tuple[int, ...] | None = None

    def includes(self, key: str, tag: FoundTag) -> bool:
        """Whether a tag can be shown. ``key`` is its name, with a number for a copy."""
        name = tag.info.name
        if name in _ALWAYS:
            return True
        is_copy = " (" in key
        if self.requests is None:
            is_asked_for = self.keeps_copies or not is_copy
        else:
            is_asked_for = any(
                pattern.may_have_name(name)
                and (self.keeps_copies or not is_copy or pattern.finds_copies)
                and pattern.may_have_groups(tag)
                for pattern in self.requests
            )
        return is_asked_for and not any(pattern.may_have_name(name) for pattern in self.exclusions)

    def repeats(self, tag: FoundTag, first: FoundTag) -> bool:
        """Whether a copy is not shown, because the main tag of its name is in the same group."""
        # a copy before the main tag can be what decides where its group is
        if self.unique_in is None or tag.order < first.order:
            return False
        groups = (
            (tag.group0, first.group0),
            (tag.group1, first.group1),
            (tag.group2, first.group2),
            (tag.document, first.document),
        )
        return all(groups[family][0] == groups[family][1] for family in self.unique_in)


ALL_TAGS = WantedTags()
NO_TAGS = WantedTags(requests=())
