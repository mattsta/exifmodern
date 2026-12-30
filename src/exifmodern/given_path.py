"""Paths that keep the name of a file as somebody wrote it."""

from __future__ import annotations

lazy import os
lazy from pathlib import Path


class GivenPath(Path):
    """A path with the text that it was made of.

    ``Path`` makes ``./a.jpg`` and ``a.jpg/`` to ``a.jpg``, and no name to the present folder. The
    system finds nothing by the last two, and ExifTool shows all of them as they are. This gives
    the system the same text, and shows it. Those that are made from it have the usual text.
    """

    __slots__ = ("_given",)

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self._given = name

    def __str__(self) -> str:
        return self._given

    # what the system gets. ``Path`` has these names for its own method
    __fspath__ = __str__
    __vfspath__ = __str__

    def as_posix(self) -> str:
        return self._given.replace(os.sep, "/")

    def with_segments(self, *segments: str | os.PathLike[str]) -> GivenPath:
        return GivenPath(str(Path(*segments)))

    def __reduce__(self) -> tuple[type[GivenPath], tuple[str]]:
        return GivenPath, (self._given,)


def split_name(name: str) -> tuple[str, str]:
    """Return the folder and the name of a file, as ``dirname`` and ``basename`` of Perl.

    A name alone is in the folder ``.``. Source: ../exiftool/lib/Image/ExifTool.pm, SplitFileName.
    """
    text = name.rstrip("/") or name[:1]
    folder, slash, last = text.rpartition("/")
    return folder.rstrip("/") or slash or ".", last or text
