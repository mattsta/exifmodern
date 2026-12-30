"""Write the trailers of programs for news photos, which have IPTC or something like it.

Source: ExifTool's AFCP.pm, FotoStation.pm and PhotoMechanic.pm.
"""

from __future__ import annotations

lazy import re
lazy import struct

lazy from exifmodern.table_engine.directories import sub_table
lazy from exifmodern.table_engine.fixups import Fixup, PointerKind
lazy from exifmodern.table_engine.numbers import integer
lazy from exifmodern.table_engine.session import Choice
lazy from exifmodern.table_engine.tables import TagInfo, tag_table
lazy from exifmodern.table_engine.values import ByteOrder, FileData, get_integer
lazy from exifmodern.write_engine.rules import write_rule
lazy from exifmodern.write_engine.trailers import NewTrailer, copied_trailer
lazy from exifmodern.write_engine.writer import OldDirectory, Writer

_PREFIX = "Image::ExifTool::"
_AFCP_HEADER_SIZE = _AFCP_ENTRY_SIZE = _AFCP_FOOTER_SIZE = 12
_FOTO_STATION_FOOTER = struct.Struct(">HII")
_FOTO_STATION_SIGNATURE = 0xA1B2C3D4
_PHOTO_MECHANIC_SIGNATURE = b"cbipcbbl"
# Photo Mechanic makes its trailer at least this long
_PHOTO_MECHANIC_SIZE = 0x800
# words of the option Compact that say to leave this out
_WITHOUT_PADDING = frozenset({"nopadding", "nopad", "all", "allspace", *"12345"})


# --- AFCP ---------------------------------------------------------------------------------


def write_afcp(writer: Writer, file: FileData, end: int, image_end: int) -> NewTrailer | None:
    """Source: AFCP.pm, sub ProcessAFCP."""
    signature = file[end - _AFCP_FOOTER_SIZE : end - _AFCP_FOOTER_SIZE + 4]
    order: ByteOrder = "MM" if signature == b"AXS!" else "II"
    writer.session.byte_order = order
    declared = get_integer(file[end - 8 : end - 4], 0, 4, order)
    start = _afcp_start(file, signature, declared, image_end)
    if start is None:
        return copied_trailer(writer, file, "AFCP", None, end, image_end)
    if "AFCP" in writer.values.deleted_groups:
        writer.say(0, "  Deleting AFCP")
        writer.changes += 1
        return NewTrailer(start, b"")
    header = file[start : start + _AFCP_HEADER_SIZE]
    size = get_integer(header, 6, 2, order) * _AFCP_ENTRY_SIZE
    directory = file[start + _AFCP_HEADER_SIZE : start + _AFCP_HEADER_SIZE + size]
    if len(directory) < size:
        writer.error("Error reading AFCP directory", 1)
        return NewTrailer(start, b"")
    if start != declared:
        writer.warn(f"Adjusted AFCP offsets by {start - declared}", 1)
    entries, values = _afcp_values(writer, file, directory, start - declared)
    fixup = Fixup()
    if values:
        data = _afcp_data(header, entries, values, order, fixup)
    is_whole = len(values) * _AFCP_ENTRY_SIZE == size
    if is_whole:
        return NewTrailer(start, data if values else b"", fixup)
    copy = copied_trailer(writer, file, "AFCP", start, end, image_end)
    if copy is not None:
        # ExifTool moves what would be pointers in the trailer that was not finished
        copy.fixup = fixup
    return copy


def _afcp_start(file: FileData, signature: bytes, declared: int, image_end: int) -> int | None:
    """Return where the trailer begins, although its own offset may be wrong."""

    def is_start(position: int) -> bool:
        header = file[position : position + _AFCP_HEADER_SIZE]
        return len(header) == _AFCP_HEADER_SIZE and header.startswith(signature)

    if is_start(declared):
        return declared
    if not image_end:
        return None
    if is_start(image_end):
        return image_end
    found = file[image_end : len(file)].find(signature)
    return image_end + found if found >= 0 and is_start(image_end + found) else None


def _afcp_values(
    writer: Writer, file: FileData, directory: bytes, shift: int
) -> tuple[list[bytes], list[bytes]]:
    """Return the names and the new values of all entries up to one that is broken."""
    table, order = tag_table(f"{_PREFIX}AFCP::Main"), writer.byte_order
    names: list[bytes] = []
    values: list[bytes] = []
    for entry in range(0, len(directory), _AFCP_ENTRY_SIZE):
        name = directory[entry : entry + 4]
        size = get_integer(directory, entry + 4, 4, order)
        position = get_integer(directory, entry + 8, 4, order) + shift
        value = file[position : position + size] if position >= 0 and size < 1 << 31 else None
        if value is None or len(value) < size:
            writer.warn("Bad AFCP directory")
            break
        info = writer.session.choose(table, name.decode("latin-1"))
        if isinstance(info, TagInfo) and info.sub_directory is not None:
            inner = OldDirectory(value, 0, size, position, parent="AFCP", has_address=True)
            new = writer.write_directory(inner, sub_table(info, table))
            value = value if new is None else new
        names.append(name)
        values.append(value)
    return names, values


def _afcp_data(
    header: bytes, names: list[bytes], values: list[bytes], order: ByteOrder, fixup: Fixup
) -> bytes:
    """Return a trailer that starts at 0, and add its pointers to ``fixup``."""
    pointer = PointerKind(order)
    directory = b""
    position = _AFCP_HEADER_SIZE + len(names) * _AFCP_ENTRY_SIZE
    for name, value in zip(names, values, strict=True):
        fixup.add(_AFCP_HEADER_SIZE + len(directory) + 8, pointer)
        directory += name + integer(len(value), 4, order) + integer(position, 4, order)
        position += len(value)
    fixup.add(position + 4, pointer)
    # the header has the signature, the version, the number of entries and a checksum
    start = header[:6] + integer(len(names), 2, order) + bytes(4) + directory
    return b"".join([start, *values, header[:4], bytes(8)])


# --- FotoStation --------------------------------------------------------------------------


def write_foto_station(
    writer: Writer, file: FileData, end: int, image_end: int
) -> NewTrailer | None:
    """Source: FotoStation.pm, sub ProcessFotoStation."""
    writer.session.byte_order = "MM"
    is_deleted = "FotoStation" in writer.values.deleted_groups
    start, new = end, b""
    # from the last record to the first
    while start >= _FOTO_STATION_FOOTER.size:
        footer = file[start - _FOTO_STATION_FOOTER.size : start]
        tag, size, signature = _FOTO_STATION_FOOTER.unpack(footer)
        if signature != _FOTO_STATION_SIGNATURE or not len(footer) <= size <= start:
            break
        previous, start = start, start - size
        if is_deleted:
            if previous == end:
                writer.say(0, "  Deleting FotoStation trailer")
            writer.changes += 1
            continue
        old = file[start : previous - len(footer)]
        value = _foto_station_value(writer, tag, old, start)
        if value is not None:
            footer = _FOTO_STATION_FOOTER.pack(tag, len(value) + len(footer), signature)
        new = (old if value is None else value) + footer + new
    return NewTrailer(start, new) if start < end else None


def _foto_station_value(writer: Writer, tag: int, old: bytes, position: int) -> bytes | None:
    """Return the new value of a record, or ``None`` if it does not change."""
    table = tag_table(f"{_PREFIX}FotoStation::Main")
    info = writer.session.choose(table, str(tag))
    if isinstance(info, Choice):
        return None
    if info.sub_directory is not None:
        directory = OldDirectory(
            old, 0, len(old), position, name=info.name, parent="FotoStation", has_address=True
        )
        return writer.write_directory(directory, sub_table(info, table))
    entry = writer.values.find(write_rule(info))
    if writer.is_overwriting(entry) <= 0:
        return None
    # a record that is deleted stays, but without a value
    value = writer.new_data(entry) or b""
    for sign, data in (("-", old), ("+", value)):
        if data:
            writer.say(1, f"    {sign} FotoStation:{info.name} ({len(data)} bytes)")
    writer.changes += 1
    return value


# --- Photo Mechanic -----------------------------------------------------------------------


def write_photo_mechanic(
    writer: Writer, file: FileData, end: int, image_end: int
) -> NewTrailer | None:
    """Source: PhotoMechanic.pm, sub ProcessPhotoMechanic."""
    footer = file[end - len(_PHOTO_MECHANIC_SIGNATURE) - 4 : end]
    start = end - len(footer) - int.from_bytes(footer[:4])
    if start < 0:
        writer.warn("Bad PhotoMechanic trailer")
        return None
    if "PhotoMechanic" in writer.values.deleted_groups:
        writer.say(0, "  Deleting PhotoMechanic trailer")
        writer.changes += 1
        return NewTrailer(start, b"")
    old = file[start : end - len(footer)]
    directory = OldDirectory(old, 0, len(old), start, parent="PhotoMechanic", has_address=True)
    new = writer.write_directory(directory, tag_table(f"{_PREFIX}PhotoMechanic::Main"))
    if new is None:
        return NewTrailer(start, old + footer)
    words = re.findall(r"\w+", str(writer.session.option("Compact") or "").lower())
    if not _WITHOUT_PADDING.intersection(words):
        new = new.ljust(_PHOTO_MECHANIC_SIZE, b"\0")
    return NewTrailer(start, new + len(new).to_bytes(4) + _PHOTO_MECHANIC_SIGNATURE)
