"""Write what is after the metadata of a JPEG file: the image, a preview and the trailers."""

from __future__ import annotations

lazy import re
lazy from io import BytesIO
lazy from typing import BinaryIO

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.leica import LeicaTrailer
lazy from exifmodern.table_engine.trailers import trailer_name
lazy from exifmodern.table_engine.values import FileData
lazy from exifmodern.write_engine.binary_data import HiddenData, PreviewData
lazy from exifmodern.write_engine.files import copy_data
lazy from exifmodern.write_engine.leica import write_leica_notes
lazy from exifmodern.write_engine.sony import HIDDEN_DATA_SCANNED, read_hidden_data
lazy from exifmodern.write_engine.tag_names import extra_rule
lazy from exifmodern.write_engine.trailers import rewrite_trailers, write_trailers
lazy from exifmodern.write_engine.writer import Writer

_BLOCK = 0x10000
_END = b"\xff\xd9"
_EMBEDDED_IMAGE = re.compile(rb"(\xff\xd8\xff.|.\xd8\xff\xdb)(..)", re.DOTALL)
# ExifTool looks this far for the image that a pointer led to
_SCANNED, _SCANNED_SONY = 1024, _BLOCK
_SONY_HEADER = 32
# before the TIFF header, where EXIF counts from: the marker, a length and "Exif\0\0"
_BEFORE_TIFF = 10


def write_end(
    writer: Writer, file: FileData, position: int, waiting: BytesIO | None, output: BinaryIO
) -> bool:
    """Copy the image that starts at ``position``, and write what follows it.

    Return ``False`` if the image has no end. Its header must be complete.

    ``waiting`` has the segments since the EXIF one, if that has pointers to data after the image.
    """
    start = position + int.from_bytes(file[position : position + 2])
    deleted = writer.values.deleted_groups
    rule = extra_rule("Trailer")
    entry = writer.values.find(rule) if rule is not None else None
    target = output if waiting is None else waiting
    size = len(file)
    has_trailers = "Trailer" not in deleted and bool(trailer_name(file, size))
    is_simple = waiting is None and not writer.deletes_preview and writer.hidden_data is None
    if is_simple and not has_trailers and "Trailer" not in deleted and entry is None:
        copy_data(file, position, size - position, target)
        return True
    end = _find_end(file, start)
    if end is None:
        writer.error("JPEG EOI marker not found")
        return False
    copy_data(file, position, end - position, target)
    if entry is not None:
        if waiting is not None:
            # this does not go together with a preview
            return False
        if entry.values and entry.values[0] not in {"", "0"}:
            writer.say(0, "  Writing new trailer")
            output.write(str(entry.values[0]).encode("latin-1"))
            writer.changes += 1
        elif size != end:
            writer.say(0, f"  Deleting trailer ({size - end} bytes)")
            writer.changes += 1
        return True
    trailers = rewrite_trailers(writer, file, end) if has_trailers else None
    copied = end
    deletes_preview = writer.deletes_preview
    if waiting is not None:
        # what ExifTool has read of the end by now, in blocks, and where it reads on
        read = min(size, start + ((end - 1 - start) // _BLOCK + 1) * _BLOCK)
        rest = _Rest(end, read, end if has_trailers else read)
        data = bytearray(waiting.getvalue())
        if writer.hidden_data is not None:
            copied = _add_hidden_data(writer, writer.hidden_data, data, file, rest)
        if (trailer := writer.leica_trailer) is not None:
            place = copied, (size if trailers is None else trailers.start) - copied
            if trailers is None:
                rest.next = size
            position = output.tell() + len(data)
            if _add_leica_notes(writer, trailer, data, file, place, position):
                deletes_preview = True
        preview, writer.preview = writer.preview, None
        tail = b""
        if preview is not None:
            tail = _place_preview(writer, preview, data, output.tell(), rest.scan(writer, file))
            deletes_preview = deletes_preview or preview.data is not None
        output.write(data)
        output.write(tail)
    if not deletes_preview:
        extra = (trailers.start if trailers is not None else size) - copied
        if extra > 0 and "Trailer" in deleted:
            writer.say(0, f"  Deleting unknown trailer ({extra} bytes)")
            writer.changes += 1
        elif extra > 0:
            writer.say(0, f"  Preserving unknown trailer ({extra} bytes)")
            copy_data(file, copied, extra, output)
    if trailers is not None:
        write_trailers(writer, trailers, output)
    return True


def _find_end(file: FileData, start: int) -> int | None:
    position = start
    while block := file[position : position + _BLOCK + 1]:
        if (found := block.find(_END)) >= 0:
            return position + found + len(_END)
        position += _BLOCK
    return None


@dataclass(slots=True)
class _Rest:
    """What ExifTool looks at to find the image that a pointer led to.

    It has all to ``read`` in memory. More comes from ``next``, which is another place if it
    looked at other parts of the file in between.
    """

    start: int
    read: int
    next: int

    def scan(self, writer: Writer, file: FileData) -> bytes:
        scanned = _SCANNED_SONY if _is_sony(writer) else _SCANNED
        data = file[self.start : self.read]
        missing = max(0, scanned - len(data))
        return data + file[self.next : self.next + missing]


def _is_sony(writer: Writer) -> bool:
    return writer.session.text("Make").upper().startswith("SONY")


def _add_hidden_data(
    writer: Writer, hidden: HiddenData, data: bytearray, file: FileData, rest: _Rest
) -> int:
    """Copy the data of Sony, and set the pointer to it. Return where the copied part ends."""
    end = rest.start
    found = read_hidden_data(writer, file, hidden.position + hidden.base, hidden.size, end)
    padding = content = b""
    if found is None:
        rest.next = min(len(file), end + HIDDEN_DATA_SCANNED)
    else:
        position, content = found
        rest.next = position if position >= end else position + hidden.size
        # other pointers to the end of the file stay right if nothing moves
        padding = file[end:position] if position >= end else b""
        if position < end:
            writer.error("Error reading HiddenData padding", 1)
    place = len(data) + len(padding) - _BEFORE_TIFF
    hidden.fixup.set_pointers(data, "HiddenData", place)
    data += padding + content
    return end + len(padding) + len(content)


def _add_leica_notes(
    writer: Writer,
    trailer: LeicaTrailer,
    data: bytearray,
    file: FileData,
    place: tuple[int, int],
    position: int,
) -> bool:
    """Add the maker notes of Leica, and set their pointer and size. Return whether that worked."""
    writer.leica_trailer = None
    new, garbage = write_leica_notes(writer, file, trailer, place, position)
    fixup = trailer.fixup
    fixup.set_pointers(data, "LeicaTrailer", len(data) - _BEFORE_TIFF + garbage)
    if new is None:
        return False
    # the size is right before the pointer
    fixup.start -= 4
    fixup.set_pointers(data, "LeicaTrailer", len(new) - garbage)
    fixup.start += 4
    data += new
    return True


def _place_preview(
    writer: Writer, preview: PreviewData, data: bytearray, output_position: int, rest: bytes
) -> bytes:
    """Let the pointers in ``data`` lead to the preview, and return what is written of it.

    That is nothing if the old one after the image stays.
    """
    is_sony = _is_sony(writer)
    place, junk = len(data) - _BEFORE_TIFF, 0
    if found := _EMBEDDED_IMAGE.search(rest):
        junk = found.start()
        if is_sony and junk > _SONY_HEADER:
            junk = _sony_preview(rest, junk, found) - _SONY_HEADER
        place += junk
    place += preview.base_shift
    if preview.is_absolute:
        place += output_position + _BEFORE_TIFF
    fixup = preview.fixup
    if preview.is_relative:
        # see how far the pointer was moved with its directory
        place -= next(iter(fixup.pointers(data, "PreviewImage")), 0)
    elif preview.changes_base:
        place -= next(iter(fixup.pointers(data, "LeicaTrailer")), 0)
    fixup.set_pointers(data, "PreviewImage", place)
    return b"" if preview.data is None else rest[:junk] + preview.data


def _sony_preview(rest: bytes, position: int, found: re.Match[bytes]) -> int:
    """Return where the preview is if there is an image with EXIF before it.

    It starts in the last two bytes of that image's EXIF segment.
    """
    if found[1] == b"\xff\xd8\xff\xe1":
        after = position + int.from_bytes(found[2])
        if len(rest) > after + 6 and rest[after + 3 : after + 6] == b"\xd8\xff\xdb":
            return after + 2
    return position
