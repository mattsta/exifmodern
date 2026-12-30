"""Remove what a movie has besides picture, sound and subtitles, without moving anything.

Deleting tags is not enough for movies. Cameras add tracks with metadata for each moment, such as
positions. And iPhones first write the metadata into the media data, and later write them again at
their place, so an old copy stays where no track and no tag refers to it.

Tracks of other kinds become free space here, and all media data that no other track uses becomes
zeros. The size of the file and all positions in it stay the same.
"""

from __future__ import annotations

lazy import struct
lazy from collections.abc import Iterator, Sequence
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
    make_free,
)
lazy from exifmodern.table_engine.quicktime_samples import sample_sizes, table_numbers

# pictures, sound, and text to read along
KEPT_TRACKS = frozenset({b"vide", b"soun", b"auxv", b"text", b"sbtl", b"subt", b"clcp"})


@dataclass(frozen=True)
class Track:
    atom: Atom
    number: int
    handler: bytes
    # where its data are, as start and end
    chunks: tuple[Part, ...]
    # where the data to decrypt it are
    keys: tuple[Part, ...]
    # whether a chunk may be larger than its samples: some sound has other sizes than it tells
    has_unknown_ends: bool


def clean_movie(path: Path) -> None:
    """Overwrite all of a MOV or MP4 file that is no picture, sound or subtitle.

    Other files stay as they are, and movies with a structure that is not understood too.
    """
    with path.open("r+b") as file:
        try:
            _clean(file)
        except UnknownStructureError, struct.error, IndexError:
            return


def _clean(file: BinaryIO) -> None:
    atoms = atoms_of_file(file)
    size = atoms[-1].end if atoms else 0
    movies = [atom for atom in atoms if atom.kind == b"moov"]
    # with "meta", items of a picture are in the media data
    if len(movies) != 1 or any(atom.kind in {b"meta", b"moof"} for atom in atoms):
        return
    movie = movies[0]
    file.seek(movie.content)
    data = bytearray(file.read(movie.end - movie.content))
    tracks = [track_of(data, atom) for atom in atoms_in(data, 0, len(data)) if atom.kind == b"trak"]
    kept = [track for track in tracks if track.handler in KEPT_TRACKS]
    if not kept:
        return
    removed = {track.number for track in tracks if track.handler not in KEPT_TRACKS}
    for track in tracks:
        if track.number in removed:
            make_free(data, track.atom)
        else:
            forget_links(data, track.atom, removed)
    file.seek(movie.content)
    file.write(data)
    clear_unused(file, atoms, used_parts(kept, size))


def track_of(data: bytearray, atom: Atom) -> Track:
    header = atom_inside(data, atom, b"tkhd")
    # the times before the number have 8 bytes in version 1
    number = header.content + (20 if data[header.content] else 12)
    handler = atom_inside(data, atom, b"mdia", b"hdlr").content + 8
    table = atom_inside(data, atom, b"mdia", b"minf", b"stbl")
    parts = {each.kind: each for each in atoms_in(data, table.content, table.end)}
    contents = {kind: bytes(data[part.content : part.end]) for kind, part in parts.items()}
    kind = bytes(data[handler : handler + 4])
    sizes = contents.get(b"stsz", b"")
    return Track(
        atom=atom,
        number=int.from_bytes(data[number : number + 4]),
        handler=kind,
        chunks=tuple(_chunks(contents)) if kind in KEPT_TRACKS else (),
        keys=tuple(_keys(contents)) if kind in KEPT_TRACKS else (),
        has_unknown_ends=kind == b"soun" and any(sizes[4:8]),
    )


def _chunks(tables: dict[bytes, bytes]) -> Iterator[Part]:
    """Yield where each chunk of samples starts and ends."""
    if b"stco" in tables:
        data, width = tables[b"stco"], 4
    elif b"co64" in tables:
        data, width = tables[b"co64"], 8
    else:
        raise UnknownStructureError
    offsets = table_numbers(data, 8, width, int.from_bytes(data[4:8]))
    name = "stsz" if b"stsz" in tables else "stz2"
    table, runs = tables.get(name.encode()), tables.get(b"stsc")
    if table is None or runs is None or len(offsets) != int.from_bytes(data[4:8]):
        raise UnknownStructureError
    fixed = int.from_bytes(table[4:8]) if name == "stsz" else 0
    count = int.from_bytes(table[8:12])
    sizes = [] if fixed else sample_sizes(name, table)
    if not fixed and len(sizes) < count:
        raise UnknownStructureError
    sample = 0
    for offset, per_chunk in zip(offsets, _samples_per_chunk(runs, len(offsets)), strict=True):
        after = min(sample + per_chunk, count)
        yield offset, offset + (fixed * (after - sample) if fixed else sum(sizes[sample:after]))
        sample = after
    if sample != count:
        raise UnknownStructureError


def _keys(tables: dict[bytes, bytes]) -> Iterator[Part]:
    if b"saio" not in tables:
        return
    if b"saiz" not in tables or b"stsc" not in tables:
        raise UnknownStructureError
    chunks = int.from_bytes((tables.get(b"stco") or tables[b"co64"])[4:8])
    runs = [*_samples_per_chunk(tables[b"stsc"], chunks)]
    yield from key_parts(tables[b"saiz"], tables[b"saio"], runs, 0)


def key_parts(sizes: bytes, places: bytes, runs: Sequence[int], base: int) -> Iterator[Part]:
    """Yield where the data are that a player needs to decrypt samples.

    ``sizes`` and ``places`` are the contents of saiz and saio, and ``runs`` the numbers of samples
    in each chunk or run. There is one place for all of them, or one for each.
    """
    at = 12 if sizes[3] & 1 else 4
    fixed, count = sizes[at], int.from_bytes(sizes[at + 1 : at + 5])
    lengths = [fixed] * count if fixed else [*sizes[at + 5 : at + 5 + count]]
    at = 12 if places[3] & 1 else 4
    entries, width = int.from_bytes(places[at : at + 4]), 8 if places[0] else 4
    starts = table_numbers(places, at + 4, width, entries)
    counts = [count] if entries == 1 else [*runs]
    if len(lengths) != count or not entries == len(starts) == len(counts):
        raise UnknownStructureError
    sample = 0
    for start, length in zip(starts, counts, strict=True):
        yield base + start, base + start + sum(lengths[sample : sample + length])
        sample += length


def _samples_per_chunk(table: bytes, chunks: int) -> Iterator[int]:
    runs = list(struct.iter_unpack(">3I", table[8 : 8 + 12 * int.from_bytes(table[4:8])]))
    if chunks and (not runs or runs[0][0] != 1):
        raise UnknownStructureError
    for index, (first, per_chunk, _description) in enumerate(runs):
        after = runs[index + 1][0] if index + 1 < len(runs) else chunks + 1
        for _chunk in range(first, min(after, chunks + 1)):
            yield per_chunk


def forget_links(data: bytearray, track: Atom, removed: set[int]) -> None:
    """Remove the references of a track, if all of them lead to tracks that are gone."""
    for links in atoms_in(data, track.content, track.end):
        if links.kind != b"tref":
            continue
        numbers = {
            number
            for link in atoms_in(data, links.content, links.end)
            for number in table_numbers(
                bytes(data[link.content : link.end]), 0, 4, (link.end - link.content) // 4
            )
        }
        if numbers <= removed:
            make_free(data, links)


def used_parts(tracks: Sequence[Track], size: int) -> list[Part]:
    """Return what the tracks use of a file."""
    starts = sorted({start for track in tracks for start, _end in track.chunks})
    next_start = dict(zip(starts, [*starts[1:], size], strict=False))
    chunks = [
        (start, max(end, next_start[start]) if track.has_unknown_ends else end)
        for track in tracks
        for start, end in track.chunks
    ]
    return chunks + [part for track in tracks for part in track.keys]
