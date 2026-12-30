"""Write what programs add after the end of an image.

Source: subs ProcessTrailers in ExifTool.pm, AddNewTrailers and WriteTrailerBuffer in Writer.pl.
"""

from __future__ import annotations

lazy from collections.abc import Callable
lazy from dataclasses import field
lazy from typing import BinaryIO

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.canon_files import VRD_SIGNATURE
lazy from exifmodern.table_engine.fixups import Fixup
lazy from exifmodern.table_engine.trailers import trailer_name, trailer_start
lazy from exifmodern.table_engine.values import FileData
lazy from exifmodern.write_engine.canon_vrd import write_vrd_trailer
lazy from exifmodern.write_engine.iptc_trailers import (
    write_afcp,
    write_foto_station,
    write_photo_mechanic,
)
lazy from exifmodern.write_engine.mie import write_mie_trailer
lazy from exifmodern.write_engine.phone_trailers import (
    write_insta360,
    write_nikon_app,
    write_one_plus,
    write_samsung,
    write_vivo,
)
lazy from exifmodern.write_engine.tag_names import extra_rule
lazy from exifmodern.write_engine.writer import Writer


@dataclass(slots=True)
class NewTrailer:
    """A trailer as it is written again. ``start`` is where the old one is in the file.

    It is 0 if ExifTool does not know. There is no data if the trailer turned out to be broken.
    """

    start: int
    data: bytes | None
    fixup: Fixup | None = None


@dataclass(slots=True)
class Trailers:
    """All trailers from ``start`` to the end of a file. It is 0 if that is not known."""

    start: int = 0
    # the length of the old ones
    size: int = 0
    data: bytearray = field(default_factory=bytearray)
    fixup: Fixup | None = None


# gets the end of the trailer in the file and the end of the image, which is 0 if it is not known,
# and returns None if the trailer is broken
type TrailerWriter = Callable[[Writer, FileData, int, int], NewTrailer | None]


def find_trailer_writer(name: str) -> TrailerWriter | None:
    """Return the writer of a trailer. Those without one are copied."""
    match name:
        case "CanonVRD":
            return write_vrd_trailer
        case "MIE":
            return write_mie_trailer
        case "AFCP":
            return write_afcp
        case "FotoStation":
            return write_foto_station
        case "PhotoMechanic":
            return write_photo_mechanic
        case "Insta360":
            return write_insta360
        case "NikonApp":
            return write_nikon_app
        case "OnePlus":
            return write_one_plus
        case "Samsung":
            return write_samsung
        case "Vivo":
            return write_vivo
    return None


def rewrite_trailers(writer: Writer, file: FileData, image_end: int) -> Trailers | None:
    """Write all known trailers again, from the last one to the first.

    Without ``image_end``, those whose start has to be searched for are broken. Returns ``None``
    if one is, because ExifTool then copies all, or if there is none.
    """
    end = len(file)
    if not trailer_name(file, end):
        return None
    found = Trailers()
    path = writer.session.path
    # a trailer is behind the image data, and not in them
    writer.session.path = [name for name in path if name != "SOS"]
    try:
        return _rewrite_all(writer, file, image_end, found)
    finally:
        writer.session.path = path


def _rewrite_all(
    writer: Writer, file: FileData, image_end: int, found: Trailers
) -> Trailers | None:
    end = len(file)
    while name := trailer_name(file, end):
        order = writer.session.byte_order
        writer.session.path += ["Trailer", name]
        new = _rewrite(writer, file, name, end, image_end)
        del writer.session.path[-2:]
        writer.session.byte_order = order
        if new is not None:
            found.start = new.start
        if new is None or new.data is None:
            if writer.error(f"Error rewriting {name} trailer", 2):
                return None
            break
        found.data[:0] = new.data
        if found.fixup is not None:
            found.fixup.start += len(new.data)
        if new.fixup is not None:
            if found.fixup is not None:
                found.fixup.shift += new.fixup.start
                found.fixup.start -= new.fixup.start
                new.fixup.include(found.fixup)
            found.fixup = new.fixup
        found.size = len(file) - new.start if new.start else found.size
        if not 0 < new.start < end or new.start <= image_end:
            break
        end = new.start
    return found


def _rewrite(
    writer: Writer, file: FileData, name: str, end: int, image_end: int
) -> NewTrailer | None:
    if write := find_trailer_writer(name):
        return write(writer, file, end, image_end)
    start = trailer_start(writer.session, file, name, end)
    return copied_trailer(writer, file, name, start, end, image_end)


def copied_trailer(
    writer: Writer, file: FileData, name: str, start: int | None, end: int, image_end: int
) -> NewTrailer | None:
    """Copy or delete a trailer as it is, from the end of the image if it has no known start."""
    if start is None:
        # ExifTool takes the start of the trailer behind it for its own, if there is one
        start = image_end if end == len(file) else end
    size = end - start if start else 0
    deleted = writer.values.deleted_groups
    if name in deleted or "Trailer" in deleted:
        writer.say(0, f"Deleting {name} trailer" + (f" ({size} bytes)" if size else ""))
        writer.changes += 1
        return NewTrailer(start, b"")
    if size <= 0:
        return None
    writer.say(0, f"Copying {name} trailer ({size} bytes)")
    return NewTrailer(start, file[start:end])


def write_trailers(writer: Writer, trailers: Trailers, output: BinaryIO) -> None:
    """Write trailers at the end of the output, whose place is known by now."""
    if "Trailer" in writer.values.deleted_groups:
        writer.say(0, f"  Deleting trailer ({trailers.size} bytes)")
        writer.changes += 1
        return
    if trailers.fixup is not None:
        trailers.fixup.shift += output.tell()
        trailers.fixup.apply(trailers.data)
    output.write(trailers.data)


def new_trailers(
    writer: Writer, kinds: tuple[str, ...] = ("CanonVRD", "CanonDR4"), old: bytes = b""
) -> bytes:
    """Return the old trailers, with those that are written as a whole if they are still to be."""
    trailers = old
    for kind in kinds:
        rule = extra_rule(kind)
        if rule is None or not writer.values.for_rule(rule) or kind in writer.added_trailers:
            continue
        value = writer.new_value(rule)
        if not isinstance(value, str) or not value:
            continue
        data = value.encode("latin-1")
        if kind == "CanonDR4":
            # there may be only one trailer of this program, and it has to be in the usual wrapping
            if "CanonVRD" in writer.added_trailers:
                continue
            data = wrap_dr4(data)
            writer.added_trailers.add("CanonVRD")
        writer.say(0, f"  {'Writing' if trailers else 'Adding'} {kind} as a block")
        writer.added_trailers.add(kind)
        writer.changes += 1
        trailers += data
    return trailers


def wrap_dr4(data: bytes) -> bytes:
    """Put a DR4 file into a trailer. Source: CanonVRD.pm, sub WrapDR4."""
    size = len(data)
    record = b"\xff\xff\0\xf7" + (size + 8).to_bytes(4) + size.to_bytes(4) + data + bytes(4)
    length = (size + 16).to_bytes(4)
    start = VRD_SIGNATURE + b"\0\x01\0\0" + length
    return start + record + VRD_SIGNATURE + length + bytes(38) + b"\xff\xd9"
