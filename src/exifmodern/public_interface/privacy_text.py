"""Tell in words what private data files have, and what came of removing it."""

from __future__ import annotations

lazy from collections import Counter
lazy from collections.abc import Sequence
lazy from pathlib import Path

lazy from exifmodern.public_api.privacy import PrivacyFileResult, PrivateItem

_LONGEST_VALUE = 60


def render_private_items(path: Path, items: Sequence[PrivateItem]) -> str:
    """Return a line for a file, and one for each of its private tags."""
    if not items:
        return f"{path}: nothing private found\n"
    return f"{path}: {_counted(items)}\n{_lines(items)}"


def render_cleaned_file(file: PrivacyFileResult) -> str:
    """Return what was removed from a file, or why there is no new one."""
    messages = "".join(f"  {message}\n" for message in file.messages)
    if file.status == "ok":
        removed = _counted(file.found) if file.found else "nothing private"
        return f"{file.path} -> {file.output_path}\n  removed: {removed}\n{messages}"
    if file.remaining:
        return (
            f"{file.path}: NOT written, because this cannot be removed:\n"
            f"{_lines(file.remaining)}{messages}"
        )
    return f"{file.path}: NOT written\n{messages}"


def _counted(items: Sequence[PrivateItem]) -> str:
    counts = Counter(item.kind for item in items)
    return ", ".join(f"{count} {kind}" for kind, count in counts.most_common())


def _lines(items: Sequence[PrivateItem]) -> str:
    # maker notes have hundreds of fields, of which only those with a clear meaning are listed
    shown = [item for item in items if item.kind != "maker notes"]
    lines = [f"  {item.kind:<15}{item.group}:{item.name} = {_short(item.value)}" for item in shown]
    if count := len(items) - len(shown):
        lines.append(f"  {'maker notes':<15}{count} more fields")
    return "".join(f"{line}\n" for line in lines)


def _short(value: str) -> str:
    text = " ".join(value.split())
    return text if len(text) <= _LONGEST_VALUE else f"{text[:_LONGEST_VALUE]}..."
