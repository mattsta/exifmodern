"""Make the text of XMP from its properties.

Source: lib/Image/ExifTool/WriteXMP.pl, the end of sub WriteXMP, and subs CloseProperty and
LimitXMPSize. Text has a character for each byte of UTF-8.
"""

from __future__ import annotations

lazy import hashlib
lazy import re
lazy from collections.abc import Callable
lazy from functools import cmp_to_key
lazy from io import StringIO

lazy from exifmodern.compatibility import EXIFTOOL_COMPATIBILITY_VERSION
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.write_engine.structures import namespace_uri
lazy from exifmodern.write_engine.xmp_source import Properties, Property
lazy from exifmodern.write_engine.xmp_structures import EMPTY_FIELD

TOOLKIT = f"Image::ExifTool {EXIFTOOL_COMPATIBILITY_VERSION}"
RDF_OPEN = "<rdf:RDF xmlns:rdf='http://www.w3.org/1999/02/22-rdf-syntax-ns#'>\n"
RDF_CLOSE = "</rdf:RDF>\n"
META_CLOSE = "</x:xmpmeta>\n"

_DESCRIPTION = "rdf:Description"
_TYPE = "rdf:type"
_NOTE_URI = "http://ns.adobe.com/xmp/note/"
_NO_GUID = "0" * 32
_EXIFTOOL_URI = re.compile(r"http://ns.exiftool.(?:ca|org)/")
_PREFIXES = re.compile(r"(?:^|/)([^/]+?):")
_ROOT = re.compile(r"((\w*)[^/]*)", re.ASCII)

# properties and namespaces that go into extended XMP if they do not fit, and the size from which
# others do
_LARGE_PROPERTIES = frozenset({"photoshop:History", "xap:Thumbnails", "xmp:Thumbnails"})
_LARGE_NAMESPACES = frozenset({"crs", "crss"})
_LARGE = 10240


# --- options ---------------------------------------------------------------------------------

_NO_SPACE = ("NoPadding", "NoIndent", "NoNewline")
_COMPACT_SETTINGS: dict[str, tuple[str, ...]] = {
    "nopadding": ("NoPadding",),
    "nopad": ("NoPadding",),
    "noindent": ("NoIndent",),
    "nospace": ("NoIndent",),
    "nospaces": ("NoIndent",),
    "nonewline": ("NoNewline",),
    "nonewlines": ("NoNewline",),
    "shorthand": ("Shorthand",),
    "onedesc": ("OneDesc",),
    "onedescr": ("OneDesc",),
    "all": (*_NO_SPACE, "Shorthand", "OneDesc"),
    "allspace": _NO_SPACE,
    "allformat": ("Shorthand", "OneDesc"),
    "0": (),
    "1": ("NoPadding",),
    "2": ("NoPadding", "NoIndent"),
    "3": ("NoPadding", "NoIndent", "OneDesc"),
    "4": (*_NO_SPACE, "OneDesc"),
    "5": (*_NO_SPACE, "OneDesc", "Shorthand"),
}
_SHORTHAND_SETTINGS: dict[str, tuple[str, ...]] = {
    "0": (),
    "1": ("Shorthand",),
    "2": ("Shorthand", "OneDesc"),
}


def compact_settings(session: Session) -> frozenset[str]:
    """Return what the options Compact and XMPShorthand leave out of the text."""
    found: set[str] = set()
    for option, settings in (
        ("Compact", _COMPACT_SETTINGS),
        ("XMPShorthand", _SHORTHAND_SETTINGS),
    ):
        value = session.option(option)
        names = re.findall(r"\w+", "" if value is None else str(value), re.ASCII)
        # ExifTool does not take over a value that has something else in it
        if all(name.lower() in settings for name in names):
            found.update(*(settings[name.lower()] for name in names))
    return frozenset(found)


# --- order -----------------------------------------------------------------------------------


def _sorted_paths(properties: Properties) -> list[str]:
    """Return the paths in order, but with the type of a structure as its first field."""
    if not any(path.endswith(_TYPE) for path in properties):
        return sorted(properties)
    return sorted(properties, key=cmp_to_key(_compare))


def _compare(first: str, second: str) -> int:
    """Source: sub TypeFirst."""
    if first.endswith(_TYPE) != second.endswith(_TYPE):
        first, second = first.removesuffix(_TYPE), second.removesuffix(_TYPE)
    return (first > second) - (first < second)


def _with_large_last(paths: list[str], properties: Properties) -> tuple[list[str], list[str]]:
    """Return the paths of properties that may be moved to extended XMP apart from the others."""
    small: list[str] = []
    large: list[str] = []
    group: list[str] = []
    name = prefix = ""
    size = 0
    for path in [*paths, ""]:
        found = _ROOT.match(path)
        assert found is not None
        if found[1] != name:
            is_large = name in _LARGE_PROPERTIES or prefix in _LARGE_NAMESPACES or size > _LARGE
            (large if is_large else small).extend(group)
            group, size = [], 0
            name, prefix = found[1], found[2]
        group.append(path)
        size += len(properties[path].value) if path else 0
    return small, large


# --- elements --------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class XmpText:
    """The elements inside ``rdf:RDF``, after ``start``, and what is moved to extended XMP."""

    text: str
    extended: str = ""
    guid: str = ""


class XmpSerializer:
    """Writes properties as elements, or as attributes with the option Shorthand."""

    def __init__(
        self,
        properties: Properties,
        namespaces: dict[str, str],
        settings: frozenset[str],
        *,
        about: str,
        has_meta: bool,
    ) -> None:
        self._properties = properties
        # URIs by the prefixes that the old XMP has
        self._namespaces = namespaces
        self._about = about
        self._has_meta = has_meta
        self._space = "" if "NoIndent" in settings else " "
        self._line = "" if "NoNewline" in settings else "\n"
        self._uses_attributes = "Shorthand" in settings
        self._is_one_description = "OneDesc" in settings
        self._open: list[str] = []
        # The finished text, and that of each open element which can have attributes: its content
        # and its attributes. The first one is the open description.
        self._done = StringIO()
        self._contents: list[StringIO] = [StringIO()]
        self._attributes: list[str] = [""]
        # whether an open element, by its depth, is a structure and not a description
        self._can_have_attributes: dict[int, bool] = {}
        self._used: dict[str, str] = {}
        # where descriptions begin in the finished text, and the first one that can be moved
        self._descriptions: list[int] = []
        self._large_start = 0
        self.unknown_prefixes: list[str] = []

    def write(self, start: str, max_length: int | None = None) -> str:
        """Return ``start`` and all elements. ``max_length`` puts the large ones last."""
        self._done.write(start)
        paths = _sorted_paths(self._properties)
        large: list[str] = []
        if max_length:
            paths, large = _with_large_last(paths, self._properties)
        for group in (paths, large):
            is_first_large = group is large
            for index, path in enumerate(group):
                self._write_property(path, group, index, is_first_large=is_first_large)
                is_first_large = False
        while self._open:
            self._close()
        return self._done.getvalue()

    def _write_property(
        self, path: str, group: list[str], index: int, *, is_first_large: bool
    ) -> None:
        names = [_DESCRIPTION, *path.split("/")]
        needed = self._needed_namespaces(names)
        is_new = any(prefix not in self._used for prefix in needed)
        shared = 0
        if is_new or is_first_large:
            self._add_following(needed, group, index)
        else:
            for old, new in zip(self._open, names, strict=False):
                if old != new:
                    break
                shared += 1
        while len(self._open) > shared:
            self._close()
        if is_new or is_first_large:
            if not is_new:
                self._large_start = self._done.tell()
            self._open_description(needed)
        if self._open_elements(names):
            self._write_value(names[-1], self._properties[path])

    # --- namespaces --------------------------------------------------------------------

    def _uri(self, prefix: str) -> str:
        return self._namespaces.get(prefix) or namespace_uri(prefix)

    def _needed_namespaces(self, names: list[str]) -> dict[str, str]:
        needed: dict[str, str] = {}
        for name in names:
            prefix, colon, _ = name.rpartition(":")
            if not colon or prefix == "rdf":
                continue
            if uri := self._uri(prefix):
                needed[prefix] = uri
            elif prefix and prefix not in self.unknown_prefixes:
                # an empty structure whose fields can be any tags has none
                self.unknown_prefixes.append(prefix)
        return needed

    def _add_following(self, needed: dict[str, str], group: list[str], index: int) -> None:
        """Add the namespaces that the next properties need, if they share one of these.

        So a new namespace inside a structure or list does not break it.
        """
        for position in range(index + 1, len(group)):
            is_shared = self._is_one_description
            for prefix in _PREFIXES.findall(group[position]):
                if prefix == "rdf":
                    continue
                if prefix in needed:
                    is_shared = True
                    continue
                uri = self._uri(prefix) if is_shared else ""
                if not uri:
                    break
                needed[prefix] = uri
            if not is_shared:
                break

    # --- opening and closing -----------------------------------------------------------

    def _open_description(self, namespaces: dict[str, str]) -> None:
        self._used = namespaces
        space, prefixes = self._space, sorted(namespaces)
        self._descriptions.append(self._done.tell())
        self._done.write(f"{self._line}{space}<{_DESCRIPTION} rdf:about='{self._about}'")
        if not self._has_meta and prefixes and _EXIFTOOL_URI.match(namespaces[prefixes[0]]):
            self._done.write(
                f"\n{space * 2}xmlns:et='http://ns.exiftool.org/1.0/' et:toolkit='{TOOLKIT}'"
            )
        for prefix in prefixes:
            self._done.write(f"\n{space * 2}xmlns:{prefix}='{namespaces[prefix]}'")
        self._open.append(_DESCRIPTION)
        if self._uses_attributes:
            self._can_have_attributes[0] = False

    def _open_elements(self, names: list[str]) -> bool:
        """Open the elements around a value. Return ``False`` if there is no value."""
        content = self._contents[-1]
        for index in range(len(self._open), len(names) - 1):
            name, following = names[index], names[index + 1]
            self._open.append(name)
            content.write(f"{self._space * len(self._open)}<{name.partition(' ')[0]}")
            is_type = following == _TYPE and index == len(names) - 2
            if name == _DESCRIPTION or (following.startswith("rdf:") and not is_type):
                content.write(f">{self._line}")
                continue
            if following.endswith(f":{EMPTY_FIELD}"):
                content.write(f" rdf:parseType='Resource'/>{self._line}")
                self._open.pop()
                return False
            if self._uses_attributes:
                self._can_have_attributes[len(self._open) - 1] = True
                content = StringIO()
                self._contents.append(content)
                self._attributes.append("")
            else:
                content.write(f" rdf:parseType='Resource'>{self._line}")
        return True

    def _write_value(self, name: str, old: Property) -> None:
        if not old.value and name.endswith(f":{EMPTY_FIELD}"):
            return
        name = name.partition(" ")[0]
        indent = self._space * (len(self._open) + 1)
        can_be_attribute = len(self._open) - 1 in self._can_have_attributes
        if can_be_attribute and not old.attributes and "<![CDATA[" not in old.value:
            self._attributes[-1] += f"\n{indent}{name}='{old.value}'"
            return
        content = self._contents[-1]
        content.write(f"{indent}<{name}")
        for attribute, value in sorted(old.attributes.items()):
            quote = '"' if "'" in value else "'"
            content.write(f" {attribute}={quote}{value}{quote}")
        content.write(f">{old.value}</{name}>" if old.value else "/>")
        content.write(self._line)

    def _close(self) -> None:
        """Close the innermost element. Source: sub CloseProperty."""
        name, line = self._open.pop().partition(" ")[0], self._line
        indent = self._space * (len(self._open) + 1)
        end = f"{indent}</{name}>{line}"
        is_structure = self._can_have_attributes.pop(len(self._open), None)
        if is_structure:
            self._close_structure(end, indent)
            return
        if self._open:
            self._contents[-1].write(end)
            return
        content, attributes = self._contents[0].getvalue(), self._attributes[0]
        self._contents[0], self._attributes[0] = StringIO(), ""
        if content or is_structure is None:
            self._done.write(f"{attributes}>{line}{content}{end}")
        else:
            self._done.write(f"{attributes}/>{line}")

    def _close_structure(self, end: str, indent: str) -> None:
        line, outer = self._line, self._contents[-2]
        content, attributes = self._contents.pop().getvalue(), self._attributes.pop()
        if attributes and content:
            # both need a description of their own
            outer.write(f">{line}{indent}<{_DESCRIPTION}{attributes}>{line}{content}")
            outer.write(f"{indent}</{_DESCRIPTION}>{line}{end}")
        elif attributes:
            outer.write(f"{attributes}/>{line}")
        elif content:
            outer.write(f' rdf:parseType="Resource">{line}{content}{end}')
        else:
            outer.write(f' rdf:parseType="Resource"/>{line}')

    # --- extended XMP ------------------------------------------------------------------

    def limited(self, text: str, max_length: int, open_tag: Callable[[], str]) -> XmpText:
        """Move large descriptions to extended XMP if the text is too long.

        ``open_tag`` returns the element around the extended XMP. Source: sub LimitXMPSize.
        """
        if len(text) < max_length:
            return XmpText(text)
        starts = self._descriptions
        # without properties that should be moved, those that do not fit are
        first_large = self._large_start or len(text)
        main = text[: starts[0]] if starts else text
        main += self._extension_note()
        extended = open_tag() + RDF_OPEN
        ends = [*starts[1:], len(text)] if starts else []
        parts = [(start, text[start:end]) for start, end in zip(starts, ends, strict=True)]
        parts.sort(key=lambda part: len(part[1]))
        # the smallest ones first, and what should be moved after all others
        for is_large in (False, True):
            for start, part in parts:
                if (start >= first_large) is not is_large:
                    continue
                if len(main) + len(part) > max_length:
                    extended += part
                else:
                    main += part
        extended += RDF_CLOSE + META_CLOSE
        digest = hashlib.md5(extended.encode("latin-1"), usedforsecurity=False)
        guid = digest.hexdigest().upper()
        return XmpText(main.replace(_NO_GUID, guid, 1), extended, guid)

    def _extension_note(self) -> str:
        line, space = self._line, self._space
        start = (
            f"{line}{space}<{_DESCRIPTION} rdf:about='{self._about}'\n"
            f"{space * 2}xmlns:xmpNote='{_NOTE_URI}'"
        )
        if self._uses_attributes:
            return f"{start}\n{space * 2}xmpNote:HasExtendedXMP='{_NO_GUID}'/>\n"
        note = f"<xmpNote:HasExtendedXMP>{_NO_GUID}</xmpNote:HasExtendedXMP>"
        return f"{start}>{line}{space * 2}{note}{line}{space}</{_DESCRIPTION}>\n"
