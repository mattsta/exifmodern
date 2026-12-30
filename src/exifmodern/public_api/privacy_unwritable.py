"""Clean movies in which no tags can be written: those made of fragments, and encrypted ones.

Streaming programs and some recorders write a short table of the tracks, and then many pieces with a
table of their own. In encrypted movies, tables tell where the data to decrypt the samples are. The
write engine does not write these, as ExifTool. So this works on a copy, in which nothing moves:
all that is no picture, sound or subtitle becomes free space, and the times become zero.
"""

from __future__ import annotations

lazy import struct
lazy from collections.abc import Iterable, Iterator, Sequence
lazy from pathlib import Path
lazy from typing import BinaryIO

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.public_api.privacy_atoms import (
    Atom,
    Part,
    UnknownStructureError,
    atom_inside,
    atoms_in,
    atoms_of_file,
    clear_unused,
    free_in_file,
    make_free,
)
lazy from exifmodern.public_api.privacy_movies import (
    KEPT_TRACKS,
    forget_links,
    key_parts,
    track_of,
    used_parts,
)

# what a player needs. All else is free space afterwards, such as events and the time of recording
_NEEDED_IN_FILE = frozenset(
    {b"ftyp", b"styp", b"moov", b"moof", b"mdat", b"sidx", b"ssix", b"mfra", b"pssh"}
)
_CONTAINERS = frozenset(
    {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts", b"mvex", b"moof", b"traf"}
)
_DESCRIPTIONS = frozenset({b"udta", b"meta", b"uuid", b"free", b"skip"})
# how to decrypt samples, from the time before there was an atom for it
_OLD_KEYS = bytes.fromhex("a2394f525a9b4f14a2446c427c648df4")
_WITH_TIMES = frozenset({b"mvhd", b"tkhd", b"mdhd"})
# flags of tfhd and trun: which fields there are
_BASE, _DESCRIPTION, _DURATION, _SIZE = 0x1, 0x2, 0x8, 0x10
_FROM_FRAGMENT = 0x20000
_OFFSET, _FIRST_FLAGS, _SAMPLE_SIZE = 0x1, 0x4, 0x200
_SAMPLE_FIELDS = (0x100, 0x200, 0x400, 0x800)


@dataclass(frozen=True)
class _Piece:
    """The samples of one track in a fragment."""

    atom: Atom
    track: int
    parts: tuple[Part, ...]


def is_unwritable(path: Path) -> bool:
    """Return whether a file is a movie that consists of fragments, or is encrypted."""
    with path.open("rb") as file:
        try:
            atoms = atoms_of_file(file)
            if any(atom.kind == b"moof" for atom in atoms):
                return True
            return any(
                _has_key_places(content, Atom(atom.kind, 0, 0, len(content)))
                for atom in atoms
                if atom.kind == b"moov"
                for content in [_content(file, atom)]
            )
        except UnknownStructureError:
            return False


def _has_key_places(data: bytearray, container: Atom) -> bool:
    return any(
        atom.kind == b"saio" or (atom.kind in _CONTAINERS and _has_key_places(data, atom))
        for atom in atoms_in(data, container.content, container.end)
    )


def clean_unwritable(path: Path) -> bool:
    """Overwrite all of a movie that is no picture, sound or subtitle.

    Returns whether its structure is understood. If not, the file must not be used.
    """
    with path.open("r+b") as file:
        try:
            _clean(file)
        except UnknownStructureError, struct.error, IndexError:
            return False
    return True


def _clean(file: BinaryIO) -> None:
    atoms = atoms_of_file(file)
    movies = [atom for atom in atoms if atom.kind == b"moov"]
    if len(movies) != 1:
        raise UnknownStructureError
    movie = _content(file, movies[0])
    outer = Atom(b"moov", 0, 0, len(movie))
    tracks = [
        track_of(movie, atom) for atom in atoms_in(movie, 0, len(movie)) if atom.kind == b"trak"
    ]
    kept = [track for track in tracks if track.handler in KEPT_TRACKS]
    if not kept:
        raise UnknownStructureError
    removed = {track.number for track in tracks} - {track.number for track in kept}
    defaults = _default_sizes(movie)
    _make_anonymous(movie, outer)
    for track in tracks:
        if track.number in removed:
            make_free(movie, track.atom)
        else:
            forget_links(movie, track.atom, removed)
    _free_tables(movie, _children(movie, outer, b"mvex"), b"trex", removed)
    _replace(file, movies[0], movie)

    used = used_parts(kept, atoms[-1].end)
    known = {track.number for track in kept}
    for atom in atoms:
        if atom.kind == b"moof":
            fragment = _content(file, atom)
            for piece in _pieces(fragment, atom.start, defaults):
                if piece.track in known:
                    used += piece.parts
                else:
                    make_free(fragment, piece.atom)
            _make_anonymous(fragment, Atom(b"moof", 0, 0, len(fragment)))
            _replace(file, atom, fragment)
        elif atom.kind == b"mfra":
            index = _content(file, atom)
            _free_tables(index, [Atom(b"mfra", 0, 0, len(index))], b"tfra", removed)
            _replace(file, atom, index)
        elif atom.kind not in _NEEDED_IN_FILE or (
            atom.kind == b"sidx" and int.from_bytes(_content(file, atom)[4:8]) in removed
        ):
            free_in_file(file, atom)
    clear_unused(file, atoms, used)


def _content(file: BinaryIO, atom: Atom) -> bytearray:
    file.seek(atom.content)
    return bytearray(file.read(atom.end - atom.content))


def _replace(file: BinaryIO, atom: Atom, content: bytearray) -> None:
    file.seek(atom.content)
    file.write(content)


def _children(data: bytearray, atom: Atom, kind: bytes) -> list[Atom]:
    return [each for each in atoms_in(data, atom.content, atom.end) if each.kind == kind]


def _free_tables(
    data: bytearray, containers: Iterable[Atom], kind: bytes, removed: set[int]
) -> None:
    """Remove the tables of tracks that are gone. The number of the track comes first in them."""
    for container in containers:
        for table in _children(data, container, kind):
            if int.from_bytes(data[table.content + 4 : table.content + 8]) in removed:
                make_free(data, table)


def _make_anonymous(data: bytearray, container: Atom) -> None:
    """Remove descriptions and times from an atom and those inside of it."""
    for atom in atoms_in(data, container.content, container.end):
        start = atom.content
        if atom.kind in _DESCRIPTIONS and data[start : start + 16] != _OLD_KEYS:
            make_free(data, atom)
        elif atom.kind in _WITH_TIMES:
            # when it was created and changed
            length = 16 if data[start] else 8
            data[start + 4 : start + 4 + length] = bytes(length)
        elif atom.kind in _CONTAINERS:
            _make_anonymous(data, atom)


def _default_sizes(movie: bytearray) -> dict[int, int]:
    """Return the size of a sample for each track, if a fragment does not tell another one."""
    outer = Atom(b"moov", 0, 0, len(movie))
    tables = [
        struct.unpack_from(">4x5I", movie, table.content)
        for extends in _children(movie, outer, b"mvex")
        for table in _children(movie, extends, b"trex")
    ]
    return {track: size for track, _description, _duration, size, _flags in tables}


def _pieces(fragment: bytearray, start: int, defaults: dict[int, int]) -> Iterator[_Piece]:
    """Yield the parts of a fragment that starts at a position of the file."""
    position = start
    for atom in _children(fragment, Atom(b"moof", 0, 0, len(fragment)), b"traf"):
        header = atom_inside(fragment, atom, b"tfhd")
        flags, track = struct.unpack_from(">2I", fragment, header.content)
        at = header.content + 8
        # without a position, the data follow those of the track before
        base = start if flags & _FROM_FRAGMENT else position
        if flags & _BASE:
            base = int.from_bytes(fragment[at : at + 8])
            at += 8
        at += 4 * (bool(flags & _DESCRIPTION) + bool(flags & _DURATION))
        size = int.from_bytes(fragment[at : at + 4]) if flags & _SIZE else defaults.get(track, 0)
        parts: list[Part] = []
        counts: list[int] = []
        position = base
        for run in _children(fragment, atom, b"trun"):
            first, lengths = _run(fragment, run, size)
            position = position if first is None else base + first
            parts.append((position, position + sum(lengths)))
            counts.append(len(lengths))
            position = parts[-1][1]
        yield _Piece(atom, track, (*parts, *_keys(fragment, atom, counts, base)))


def _keys(fragment: bytearray, atom: Atom, counts: Sequence[int], base: int) -> Iterator[Part]:
    sizes, places = (_children(fragment, atom, kind) for kind in (b"saiz", b"saio"))
    if len(sizes) != len(places):
        raise UnknownStructureError
    for one, other in zip(sizes, places, strict=True):
        yield from key_parts(
            bytes(fragment[one.content : one.end]),
            bytes(fragment[other.content : other.end]),
            counts,
            base,
        )


def _run(fragment: bytearray, run: Atom, default: int) -> tuple[int | None, list[int]]:
    """Return where the samples of a run begin, if it tells that, and their sizes."""
    flags, count = struct.unpack_from(">2I", fragment, run.content)
    at, first = run.content + 8, None
    if flags & _OFFSET:
        first = int.from_bytes(fragment[at : at + 4], signed=True)
        at += 4
    if flags & _FIRST_FLAGS:
        at += 4
    fields = [flag for flag in _SAMPLE_FIELDS if flags & flag]
    if at + 4 * count * len(fields) > run.end:
        raise UnknownStructureError
    if _SAMPLE_SIZE not in fields:
        return first, [default] * count
    numbers = struct.unpack_from(f">{count * len(fields)}I", fragment, at)
    return first, list(numbers[fields.index(_SAMPLE_SIZE) :: len(fields)])
