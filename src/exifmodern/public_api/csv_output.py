"""Print the tags of files as one table, with a row for each file.

Source: ../exiftool/exiftool, subs GetImageInfo and PrintCSV.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Callable, Sequence
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.public_api.tag_selection import OutputTag
lazy from exifmodern.read_graph_runtime.models import TagValue

_UNKNOWN = "Unknown"

# gives the text of a value
type ValueText = Callable[[TagValue], str]


@dataclass(slots=True)
class _Columns:
    """The columns so far, by their labels in lower case.

    The label itself is empty for a tag that was asked for but that no file had yet.
    """

    labels: dict[str, str] = field(default_factory=dict)
    # that of the first file. If another file has more columns, they are sorted instead
    order: list[str] | None = field(default_factory=list)

    def ordered(self) -> list[str]:
        keys = self.order or sorted(self.labels)
        return [key for key in keys if self.labels[key]]

    def add(self, key: str, tag: OutputTag, label: str, index: int, *, is_first: bool) -> None:
        shown = label if tag.value is not None else ""
        if key in self.labels:
            if tag.tag is not None:
                self.labels[key] = label
            return
        order = self.order or []
        if tag.group is not None and index < len(order):
            group, _, name = order[index].rpartition(":")
            if group and name == tag.name.lower():
                if tag.group == _UNKNOWN:
                    return
                if group == _UNKNOWN.lower():
                    del self.labels[order[index]]
                    self.labels[key] = shown
                    order[index] = key
                    return
        self.labels[key] = shown
        if is_first:
            order.append(key)
            self.order = order
        elif order:
            self.order = None


def render_table(
    files: Sequence[tuple[str, Sequence[OutputTag]]],
    delimiter: str,
    missing: str,
    value_text: ValueText,
) -> str:
    """Return the table for files and their tags. ``missing`` stands for tags they do not have."""
    columns = _Columns()
    rows: list[tuple[str, dict[str, str]]] = []
    for path, tags in files:
        values: dict[str, str] = {}
        for index, tag in enumerate(tags):
            label = _label(tag)
            key = label.lower()
            is_copy = tag.tag is not None and tag.tag.is_duplicate
            if key in values and is_copy:
                continue
            if tag.value is not None:
                values[key] = value_text(tag.value)
            columns.add(key, tag, label, index, is_first=not rows)
        rows.append((path, values))
    keys = columns.ordered()
    header = ["SourceFile", *(columns.labels[key] for key in keys)]
    body = [[path, *(values.get(key, missing) for key in keys)] for path, values in rows]
    return "".join(
        f"{delimiter.join(quoted(cell, delimiter) for cell in line)}\n" for line in [header, *body]
    )


def _label(tag: OutputTag) -> str:
    name = f"{tag.name}#" if tag.is_unconverted else tag.name
    return f"{tag.group}:{name}" if tag.group else name


def quoted(text: str, delimiter: str) -> str:
    """Quote a value where that is needed. Source: sub FormatCSV."""
    needs_quotes = '"' in text or re.search(r"^\s|\s$|[\n\r]", text) or delimiter in text
    return f'"{text.replace('"', '""')}"' if needs_quotes else text
