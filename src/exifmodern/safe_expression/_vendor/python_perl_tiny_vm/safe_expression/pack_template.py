"""Parser for the supported subset of Perl ``pack`` / ``unpack`` templates."""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from functools import lru_cache
from typing import Literal

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.records import dataclass

STRING_CODES = frozenset("aAZHhBb")
SKIP_CODES = frozenset("xX")
_NUMBER_CODES = frozenset("cCWUnNvVsSlLqQfd")
_ORDERED_CODES = frozenset("sSlLqQfd")
_REPEAT = r"(\*|\d+|\[\d+\])?"
_ITEM_RE = re.compile(rf"([A-Za-z])([<>!]?){_REPEAT}")
_GROUP_END_RE = re.compile(rf"\)([<>!]?){_REPEAT}")
_MAX_NESTED_GROUPS = 50


@dataclass(frozen=True, slots=True)
class TemplateItem:
    code: str
    count: int | None
    """Explicit repeat count, or ``None`` for the implicit count of one."""
    repeat_all: bool
    byte_order: Literal["little", "big"]


@dataclass(frozen=True, slots=True)
class TemplateGroup:
    """Items in parentheses, which repeat together: ``(H2)6``."""

    items: tuple[TemplatePart, ...]
    count: int | None
    repeat_all: bool


type TemplatePart = TemplateItem | TemplateGroup


@lru_cache(maxsize=512)
def parse_pack_template(template: str) -> tuple[TemplatePart, ...]:
    """Parse ``template``; raises :class:`ValueError` for anything unsupported."""
    parts, end = _parse(re.sub(r"\s+", "", template), 0, template, 0)
    if end is not None:
        raise ValueError(f"Mismatched brackets in pack template {template!r}.")
    return parts


def _parse(
    text: str, index: int, template: str, depth: int
) -> tuple[tuple[TemplatePart, ...], int | None]:
    """Return the parts up to a closing bracket, and where that is if there is one."""
    parts: list[TemplatePart] = []
    while index < len(text):
        if text[index] == ")":
            return tuple(parts), index
        if text[index] == "(":
            if depth == _MAX_NESTED_GROUPS:
                raise ValueError(f"Too deeply nested groups in {template!r}.")
            items, end = _parse(text, index + 1, template, depth + 1)
            match = None if end is None else _GROUP_END_RE.match(text, end)
            if match is None:
                raise ValueError(f"No group ending character ')' in {template!r}.")
            if match[1]:
                raise ValueError(f"Unsupported pack modifier in {template!r}.")
            parts.append(TemplateGroup(items, *_repetition(match[2])))
            index = match.end()
            continue
        match = _ITEM_RE.match(text, index)
        code = match[1] if match is not None else text[index]
        if match is None or code not in STRING_CODES | SKIP_CODES | _NUMBER_CODES:
            raise ValueError(f"Unsupported pack template {template!r} at {code!r}.")
        modifier = match[2]
        if modifier == "!" or (modifier and code not in _ORDERED_CODES):
            raise ValueError(f"Unsupported pack modifier in {template!r}.")
        big = code in "nN" or modifier == ">"
        parts.append(
            TemplateItem(code, *_repetition(match[3]), "big" if big else "little")
        )
        index = match.end()
    return tuple(parts), None


def _repetition(text: str | None) -> tuple[int | None, bool]:
    """Return the count, and whether it is ``*``."""
    if text is None or text == "*":
        return None, text == "*"
    return int(text.strip("[]")), False


def template_codes(parts: Sequence[TemplatePart]) -> Iterator[str]:
    """Yield the letters of a template, including those in groups."""
    for part in parts:
        if isinstance(part, TemplateGroup):
            yield from template_codes(part.items)
        else:
            yield part.code


def produces_single_value(parts: Sequence[TemplatePart]) -> bool:
    """Whether unpacking always yields at most one value."""
    producing = [
        part
        for part in parts
        if isinstance(part, TemplateGroup) or part.code not in SKIP_CODES
    ]
    if len(producing) != 1:
        return False
    part = producing[0]
    if isinstance(part, TemplateGroup):
        return False
    return part.code in STRING_CODES or (
        part.count in {None, 1} and not part.repeat_all
    )
