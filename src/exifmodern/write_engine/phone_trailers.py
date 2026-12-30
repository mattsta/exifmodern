"""Copy the trailers of phones and small cameras, which can only be kept or deleted.

Source: ExifTool's Samsung.pm, Nikon.pm, QuickTimeStream.pl and Trailer.pm.
"""

from __future__ import annotations

lazy import re

lazy from exifmodern.table_engine.fixups import Fixup, PointerKind
lazy from exifmodern.table_engine.values import FileData, get_integer
lazy from exifmodern.write_engine.trailers import NewTrailer, copied_trailer
lazy from exifmodern.write_engine.writer import Writer

_NIKON_APP_FOOTER_SIZE = 20
_INSTA360_FOOTER_SIZE, _INSTA360_LENGTH = 78, 38
_LARGEST_VIVO = 10_000_000
_VIVO_START = re.compile(rb'streamdata|vivo\{"')
_SAMSUNG_END, _SAMSUNG_OTHER_END = b"\0\0SEFT", b"QDIOBS"
_LARGEST_SAMSUNG_BLOCK = 0x10000
_SAMSUNG_AUDIO = 0x0100
# in a block with places in the file: how long it is, and where they are
_AUDIO_BLOCK_SIZE, _AUDIO_START, _AUDIO_END = 20, 12, 16


def write_nikon_app(writer: Writer, file: FileData, end: int, image_end: int) -> NewTrailer | None:
    """Source: Nikon.pm, sub ProcessNikonApp."""
    size = int.from_bytes(file[end - _NIKON_APP_FOOTER_SIZE : end - _NIKON_APP_FOOTER_SIZE + 4])
    if size > end:
        writer.warn("Bad NikonApp trailer size")
        return None
    if "NikonApp" in writer.values.deleted_groups:
        writer.say(0, f"  Deleting NikonApp trailer ({size} bytes)")
        writer.changes += 1
        return NewTrailer(end - size, b"")
    return NewTrailer(end - size, file[end - size : end])


def write_insta360(writer: Writer, file: FileData, end: int, image_end: int) -> NewTrailer | None:
    """Source: QuickTimeStream.pl, sub ProcessInsta360."""
    if end < _INSTA360_FOOTER_SIZE:
        return None
    footer = file[end - _INSTA360_FOOTER_SIZE : end]
    size = get_integer(footer, _INSTA360_LENGTH, 4, "II")
    if size > end:
        writer.warn("Bad Insta360 trailer size")
        return None
    if "Insta360" in writer.values.deleted_groups:
        writer.changes += 1
        return NewTrailer(end - size, b"")
    return NewTrailer(end - size, file[end - size : end])


def write_vivo(writer: Writer, file: FileData, end: int, image_end: int) -> NewTrailer | None:
    """Source: Trailer.pm, sub ProcessVivo."""
    start = None
    if image_end:
        if not image_end < end < image_end + _LARGEST_VIVO:
            return None
        found = _VIVO_START.search(file[image_end:end])
        if found is None:
            return None
        start = image_end + found.start()
    return copied_trailer(writer, file, "Vivo", start, end, image_end)


def write_one_plus(writer: Writer, file: FileData, end: int, image_end: int) -> NewTrailer | None:
    """Source: Trailer.pm, sub ProcessOnePlus. Only a reader finds out where it starts."""
    return copied_trailer(writer, file, "OnePlus", None, end, image_end)


# --- Samsung ------------------------------------------------------------------------------


def write_samsung(writer: Writer, file: FileData, end: int, image_end: int) -> NewTrailer | None:
    """Source: Samsung.pm, sub ProcessSamsung."""
    footer = file[end - 6 : end]
    # the last letters of the other one are not part of a block
    block_end = end - 2 if footer == _SAMSUNG_OTHER_END else end
    audio_block: int | None = None
    start: int | None = None
    while block := _samsung_block(file, block_end):
        kind, position, data = block
        block_end = position
        if kind == b"QDIO":
            if len(data) == _AUDIO_BLOCK_SIZE:
                audio_block = position
            else:
                writer.error("Unsupported Samsung trailer QDIO block", 1)
        if kind != b"SEFT":
            continue
        if not data.startswith(b"SEFH") or len(data) < 12:
            other = data.find(_SAMSUNG_END)
            if other < 0:
                break
            writer.warn("Trailer likely corrupted by Samsung Gallery")
            block_end += other + len(_SAMSUNG_END)
            continue
        count = get_integer(data, 8, 4, "II")
        if 12 + 12 * count > len(data):
            break
        entries = [
            (
                get_integer(data, entry + 2, 2, "II"),
                get_integer(data, entry + 4, 4, "II"),
                get_integer(data, entry + 8, 4, "II"),
            )
            for entry in range(12, 12 + 12 * count, 12)
        ]
        # entries say how far before the directory they are
        start = position - max((offset for _, offset, _ in entries), default=0)
        if any(offset > position or not 8 <= size <= offset for _, offset, size in entries):
            break
        new = NewTrailer(start, file[start:end])
        if audio_block is not None:
            _move_audio(new, file, entries, position, audio_block)
        writer.say(0, f"  Writing Samsung trailer ({end - start} bytes)")
        return new
    writer.warn("Error processing Samsung trailer", 1)
    return None if start is None else NewTrailer(start, None)


def _samsung_block(file: FileData, end: int) -> tuple[bytes, int, bytes] | None:
    """Return the type of the block that ends at ``end``, its place and its data."""
    footer = file[end - 8 : end] if end >= 8 else b""
    kind, size = footer[4:], get_integer(footer, 0, 4, "II")
    if not re.match(rb"\w+$", kind) or not 4 <= size < _LARGEST_SAMSUNG_BLOCK or size + 8 >= end:
        return None
    start = end - 8 - size
    return kind, start, file[start : start + size]


def _move_audio(
    new: NewTrailer,
    file: FileData,
    entries: list[tuple[int, int, int]],
    directory: int,
    audio_block: int,
) -> None:
    """Set where the first sound is in the file. ``audio_block`` is the block that says so."""
    assert new.data is not None
    for kind, offset, size in entries:
        if kind != _SAMSUNG_AUDIO:
            continue
        name_size = get_integer(file[directory - offset : directory - offset + 8], 4, 4, "II")
        start = directory - offset + 8 + name_size - new.start
        data, pointer, fixup = bytearray(new.data), PointerKind("II"), Fixup()
        for place, value in ((_AUDIO_START, start), (_AUDIO_END, start + size - 8 - name_size)):
            pointer.set(data, audio_block + place - new.start, value)
            fixup.add(audio_block + place - new.start, pointer)
        new.data, new.fixup = bytes(data), fixup
        return
