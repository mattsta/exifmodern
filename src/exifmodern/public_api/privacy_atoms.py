"""The atoms of movies and HEIC files, as far as removing private data needs them."""

from __future__ import annotations

lazy import os
lazy from collections.abc import Iterator, Sequence
lazy from typing import BinaryIO

lazy from exifmodern.light_dataclasses import dataclass

_FIRST_ATOMS = frozenset({b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip", b"pnot"})
_BLOCK = 1 << 20
FREE = b"free"

# where something starts and ends in a file
type Part = tuple[int, int]


class UnknownStructureError(Exception):
    """Something is not as the format has it, so nothing is changed."""


@dataclass(frozen=True)
class Atom:
    """Where an atom is in a file or in some data."""

    kind: bytes
    start: int
    content: int
    end: int


def atoms_of_file(file: BinaryIO) -> list[Atom]:
    """Return the outer atoms of a file, or none if it is of another type."""
    size, position, atoms = file.seek(0, os.SEEK_END), 0, []
    while position + 8 <= size:
        file.seek(position)
        head = file.read(16)
        if not position and head[4:8] not in _FIRST_ATOMS:
            return []
        atoms.append(_atom(head, position, size))
        position = atoms[-1].end
    return atoms


def atoms_in(data: Sequence[int], start: int, end: int) -> Iterator[Atom]:
    """Yield the atoms in a part of some data."""
    while start + 8 <= end:
        atom = _atom(bytes(data[start : start + 16]), start, end)
        yield atom
        start = atom.end


def _atom(head: bytes, start: int, end: int) -> Atom:
    size, content = int.from_bytes(head[:4]), start + 8
    if size == 1:
        size, content = int.from_bytes(head[8:16]), start + 16
    elif not size:
        size = end - start
    if start + size > end or start + size < content:
        raise UnknownStructureError
    return Atom(head[4:8], start, content, start + size)


def atom_inside(data: Sequence[int], atom: Atom, *names: bytes) -> Atom:
    """Return the atom at a path in another one."""
    for name in names:
        found = [each for each in atoms_in(data, atom.content, atom.end) if each.kind == name]
        if not found:
            raise UnknownStructureError
        atom = found[0]
    return atom


def make_free(data: bytearray, atom: Atom) -> None:
    """Make an atom free space, with zeros in it."""
    data[atom.start + 4 : atom.start + 8] = FREE
    data[atom.content : atom.end] = bytes(atom.end - atom.content)


def free_in_file(file: BinaryIO, atom: Atom) -> None:
    """Make an atom of a file free space, with zeros in it."""
    file.seek(atom.start + 4)
    file.write(FREE)
    clear(file, atom.content, atom.end)


def joined_parts(parts: Sequence[Part]) -> list[Part]:
    """Return starts and ends in order, without overlaps."""
    joined: list[Part] = []
    for start, end in sorted(parts):
        if joined and start <= joined[-1][1]:
            joined[-1] = (joined[-1][0], max(end, joined[-1][1]))
        else:
            joined.append((start, end))
    return joined


def clear_unused(file: BinaryIO, atoms: Sequence[Atom], used: Sequence[Part]) -> None:
    """Overwrite media data outside of the used parts, and all free space, with zeros."""
    used = joined_parts(used)
    for atom in atoms:
        if atom.kind in {FREE, b"skip"}:
            clear(file, atom.content, atom.end)
        if atom.kind != b"mdat":
            continue
        position = atom.content
        for start, end in used:
            if end <= position:
                continue
            if start >= atom.end:
                break
            clear(file, position, start)
            position = end
        clear(file, position, atom.end)


def clear(file: BinaryIO, start: int, end: int) -> None:
    """Overwrite a part of a file with zeros."""
    if start < end:
        file.seek(start)
    while start < end:
        start += file.write(bytes(min(_BLOCK, end - start)))
