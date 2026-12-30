"""Write raw files that keep their metadata in a JPEG image or in blocks of their own.

Source: subs WriteJpgFromRaw (PanasonicRaw.pm), ProcessMRW (MinoltaRaw.pm), WriteRAF (FujiFilm.pm)
and WriteX3F (SigmaRaw.pm).
"""

from __future__ import annotations

lazy import struct
lazy from collections.abc import Iterator
lazy from contextlib import contextmanager
lazy from io import BytesIO
lazy from typing import BinaryIO

lazy from exifmodern.table_engine.directories import sub_table
lazy from exifmodern.table_engine.numbers import integer
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, tag_table
lazy from exifmodern.table_engine.values import ByteOrder, FileData, get_integer
lazy from exifmodern.write_engine.files import copy_data
lazy from exifmodern.write_engine.groups import DirectoryMap
lazy from exifmodern.write_engine.jpeg import write_jpeg
lazy from exifmodern.write_engine.rules import write_rule
lazy from exifmodern.write_engine.writer import OldDirectory, Writer, printable

_MRW_TABLE = "Image::ExifTool::MinoltaRaw::Main"
# where the image of Panasonic raw files gets its tags. XMP and IPTC do not belong there.
_JPEG_IN_RAW: DirectoryMap = {
    **dict.fromkeys(
        ("IFD1", "EXIF", "ExifIFD", "GPS", "SubIFD", "GlobParamIFD", "PrintIM"), "IFD0"
    ),
    "InteropIFD": "ExifIFD",
    "MakerNotes": "ExifIFD",
    "IFD0": "APP1",
    "Comment": "COM",
}


@contextmanager
def _as_jpeg(writer: Writer, *, in_tiff: bool = False) -> Iterator[None]:
    """Write an image inside a raw file as if it were the file, and then go on.

    Metadata has its usual places in it, too, except in a TIFF file.
    """
    session, fields = writer.session, writer.session.fields
    saved = {name: fields.get(name) for name in ("FILE_TYPE", "TIFF_TYPE", "BASE")}
    edited, added, order = writer.edited, writer.added, session.byte_order
    fields["FILE_TYPE"] = "JPEG"
    path = session.path[0]
    if in_tiff:
        fields["TIFF_TYPE"] = "JPEG"
    else:
        session.path[0] = "JPEG"
    try:
        yield
    finally:
        fields.update(saved)
        session.path[0] = path
        writer.edited, writer.added = edited, added
        session.byte_order = order


def _write_image(writer: Writer, data: bytes) -> bytes:
    """Return a JPEG image with new tags, or nothing if it is none."""
    output = BytesIO()
    outer, writer.session.file = writer.session.file, data
    try:
        is_written = write_jpeg(writer, data, output)
    finally:
        writer.session.file = outer
    return output.getvalue() if is_written else b""


def write_jpg_from_raw(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Write the tags in the image of a Panasonic raw file."""
    data = directory.old_data
    with _as_jpeg(writer, in_tiff=True):
        writer.session.fields["BASE"] = directory.data_position
        writer.choose_directories(_JPEG_IN_RAW)
        writer.added.pop("XMP", None)
        new = _write_image(writer, data)
    writer.session.fields["BASE"] = 0
    return new or data


# --- Minolta -------------------------------------------------------------------------------


def write_mrw(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Write such data as a part of another file. Source: sub WriteMRW."""
    output = BytesIO()
    is_written = write_mrw_file(writer, directory.data[directory.start :], output)
    return output.getvalue() if is_written else None


def write_mrw_file(writer: Writer, data: FileData, output: BinaryIO) -> bool:
    head = data[0:8]
    if len(head) < 8 or head[:3] != b"\0MR" or head[3:4] not in {b"M", b"I"}:
        return False
    session = writer.session
    order: ByteOrder = "MM" if head[3:4] == b"M" else "II"
    session.byte_order = order
    writer.set_file_type()
    # it is a TIFF file in pieces
    writer.choose_directories("TIFF")
    table = tag_table(_MRW_TABLE)
    end = get_integer(head, 4, 4, order) + len(head)
    position = len(head)
    writer.say(0, f"  [MRW Data Offset: 0x{end:x}]")
    blocks = bytearray()
    is_bad = False
    while position < end:
        start = data[position : position + 8]
        if len(start) < 8:
            is_bad = True
            break
        name = start[:4].decode("latin-1")
        size = get_integer(start, 4, 4, order)
        writer.say(0, f"MRW {printable(name)} segment ({size} bytes):")
        block = data[position + 8 : position + 8 + size]
        if len(block) < size:
            is_bad = True
            break
        blocks += _mrw_block(writer, table, name, start, block, position + 8)
        position += 8 + size
        if writer.lost_place:
            is_bad = True
            break
    session.byte_order = order
    output.write(head[:4] + integer(len(blocks), 4, order) + blocks)
    copy_data(data, position, len(data) - position, output)
    if is_bad or position != end:
        # a program of Sony writes these wrongly in its raw files
        writer.error("MRW format error", int(writer.tiff_type == "ARW"))
    return True


def _mrw_block(
    writer: Writer, table: TagTable, name: str, start: bytes, block: bytes, position: int
) -> bytes:
    session = writer.session
    info = session.choose(table, name)
    if not isinstance(info, TagInfo) or info.sub_directory is None:
        return start + block
    session.fields["MRW_WrongBase"] = -position
    order = session.byte_order
    directory = OldDirectory(
        block,
        0,
        len(block),
        data_position=position,
        name=info.name,
        parent="MRW",
        has_address=True,
    )
    writer_name = write_rule(info).text("WriteProc")
    new = writer.write_directory(directory, sub_table(info, table), writer_name)
    session.byte_order = order
    if new is None:
        return start + block
    if not new:
        return b""
    new += bytes(-len(new) & 3)
    return start[:4] + integer(len(new), 4, order) + new


# --- Fujifilm ------------------------------------------------------------------------------

_RAF_HEADER_SIZE, _M_RAW_SIZE = 0x94, 0x11C
_RAF_JPEG_SIZE, _RAF_NEXT = 0x58, 0x5C
# offsets in the header to what follows the image. The last ones have 8 bytes.
_RAF_OFFSETS = (0x5C, 0x64, 0x78, 0x80, 0xCC, 0x114, 0x164)
_FIRST_LONG_OFFSET = 0xCC
_LARGEST_PADDING = 1_000_000


def write_raf_file(writer: Writer, data: FileData, output: BinaryIO) -> bool:
    header = bytearray(data[0:_RAF_HEADER_SIZE])
    if len(header) < _RAF_HEADER_SIZE or not header.startswith(b"FUJIFILM"):
        return False
    version = header[0x3C:0x40].decode("latin-1")
    if not (version.isascii() and version.isdigit()):
        return False
    m_raw, m_raw_size, start, size = struct.unpack_from(">72x2I4x2I", header)
    is_known = m_raw <= _RAF_HEADER_SIZE and start <= _RAF_HEADER_SIZE + m_raw_size
    if not is_known or start < 0x68 or start & 3:
        writer.error(f"Unsupported or corrupted RAF image (version {version})")
        return True
    image = data[start : start + size]
    if len(image) != size:
        writer.error("Error reading RAF meta information")
        return True
    if m_raw:
        block = data[m_raw : m_raw + m_raw_size]
        header += block
        if problem := _m_raw_problem(block, m_raw_size, header):
            writer.error(problem)
            return True
    with _as_jpeg(writer):
        writer.choose_directories("JPEG")
        new = _write_image(writer, image)
    if not new:
        writer.error("Invalid RAF format")
        return True
    following = get_integer(header, _RAF_NEXT, 4, "MM")
    old_padding = following - start - size
    if old_padding:
        padding = data[start + size : following] if old_padding > 0 else b""
        if old_padding > _LARGEST_PADDING or len(padding) != old_padding:
            writer.error("Bad RAF pointer at 0x5c")
            return True
        if padding.strip(b"\0") and writer.error("Non-null bytes found in padding", 2):
            return True
    header[_RAF_JPEG_SIZE : _RAF_JPEG_SIZE + 4] = len(new).to_bytes(4)
    # there is always some
    padding = bytes(4 - len(new) % 4)
    if problem := _move_raf_offsets(header, start, len(new) + len(padding) - size - old_padding):
        writer.error(problem)
        return True
    output.write(header[:start] + new + padding)
    copy_data(data, following, len(data) - following, output)
    return True


def _m_raw_problem(block: bytes, size: int, header: bytearray) -> str:
    if size != _M_RAW_SIZE:
        return "Unsupported M-RAW header (please submit sample for testing)"
    if len(block) != size:
        return "Error reading M-RAW header"
    if any(header[0xC0:0xC8]) or header[0xC8:0xD0] != header[0x110:0x118]:
        return "Unexpected layout of M-RAW header"
    return ""


def _move_raf_offsets(header: bytearray, end: int, change: int) -> str:
    """Correct the offsets before ``end``. Return what is wrong with them, if anything."""
    for position in _RAF_OFFSETS:
        if position >= end:
            # some versions have a short header
            break
        old = get_integer(header, position, 4, "MM")
        if not old:
            continue
        new = old + change
        if not 0 <= new <= 0xFFFFFFFF:
            if position < _FIRST_LONG_OFFSET:
                return "Invalid offset in RAF header"
            high = get_integer(header, position - 4, 4, "MM") + (1 if new > 0 else -1)
            if high < 0:
                return "RAF header offset error"
            header[position - 4 : position] = high.to_bytes(4)
        header[position : position + 4] = (new & 0xFFFFFFFF).to_bytes(4)
    return ""


# --- Sigma ---------------------------------------------------------------------------------

_X3F_IMAGE_HEADER = 28
# version 2.0, type 2, format 18: a JPEG image of full size
_X3F_JPEG = b"SECi\0\0\x02\0\x02\0\0\0\x12\0\0\0"
_KNOWN_X3F_VERSION = 5


def write_x3f_file(writer: Writer, data: FileData, output: BinaryIO) -> bool:
    header = data[0:40]
    if len(header) < 40 or not header.startswith(b"FOVb"):
        return False
    writer.session.byte_order = "II"
    writer.set_file_type()
    minor, major = struct.unpack_from("<4x2H", header)
    version = float(f"{major}.{minor}")
    if version > _KNOWN_X3F_VERSION:
        text = f"Untested X3F version ({major}.{minor}). Please submit sample for testing"
        writer.error(text, 1)
    if version > 2:
        size = 0x300 if version >= 4 else (104 if version > 2.2 else 72) + 160
        if len(data) < size:
            writer.error("Error reading X3F header")
            return True
    pointer = data[len(data) - 4 : len(data)]
    problem = _X3fWriter(writer, data, output).write(int.from_bytes(pointer, "little"))
    if problem:
        writer.error(problem)
    return True


class _X3fWriter:
    def __init__(self, writer: Writer, data: FileData, output: BinaryIO) -> None:
        self._writer = writer
        self._data = data
        self._output = output
        self._has_metadata = False

    def write(self, start: int) -> str:
        """Write the file again, whose directory is at ``start``. Return what is wrong."""
        head = self._data[start : start + 12]
        if len(head) < 12:
            return "Truncated X3F image"
        if not head.startswith(b"SECd"):
            return "Bad section header"
        count = int.from_bytes(head[8:12], "little")
        if not 2 < count < 20:
            return "Invalid X3F directory count"
        directory = bytearray(self._data[start + 12 : start + 12 + 12 * count])
        if len(directory) < 12 * count:
            return "Truncated X3F directory"
        entries = [*struct.iter_unpack("<2I4s", directory)]
        position = min(offset for offset, _, _ in entries)
        beginning = self._data[0:position]
        if len(beginning) < position:
            return "Error reading X3F header"
        self._output.write(beginning)
        # a program of Sigma wants the sections to stay in their order
        order = sorted(range(count), key=lambda index: entries[index][0])
        if len({offset for offset, _, _ in entries}) < count:
            self._writer.error("Double-referenced data in footer directory!", 1)
            order = [*range(count)]
        for index in order:
            offset, size, tag = entries[index]
            new_size, problem = self._write_section(offset, size, tag)
            if problem:
                return problem
            padding = -new_size & 3
            self._output.write(bytes(padding))
            new_size += padding
            struct.pack_into("<2I", directory, index * 12, position, new_size)
            position += new_size
        if not self._has_metadata:
            self._writer.warn("Can't yet write SD9 or SD10 X3F images")
        self._output.write(head + directory + position.to_bytes(4, "little"))
        return ""

    def _write_section(self, offset: int, size: int, tag: bytes) -> tuple[int, str]:
        """Write a section. Return its new size, and what is wrong."""
        if tag != b"IMA2" or size <= _X3F_IMAGE_HEADER:
            copied = copy_data(self._data, offset, size, self._output)
            return size, "" if copied == size else "Corrupted X3F directory"
        header = self._data[offset : offset + _X3F_IMAGE_HEADER]
        if len(header) < _X3F_IMAGE_HEADER:
            return 0, "Error reading PreviewImage header"
        self._output.write(header)
        offset, size = offset + len(header), size - len(header)
        if not header.startswith(_X3F_JPEG):
            copied = copy_data(self._data, offset, size, self._output)
            return size + len(header), "" if copied == size else "Corrupted X3F image"
        image = self._data[offset : offset + size]
        if len(image) < size:
            return 0, "Error reading JpgFromRaw"
        if image.startswith(b"\xff\xd8\xff\xe1"):
            image, problem = self._new_image(image)
            if problem:
                return 0, problem
        self._output.write(image)
        return len(image) + len(header), ""

    def _new_image(self, image: bytes) -> tuple[bytes, str]:
        writer = self._writer
        with _as_jpeg(writer):
            writer.choose_directories("JPEG")
            # EXIF has to come first
            writer.added.pop("APP0", None)
            writer.added.pop("JFIF", None)
            new = _write_image(writer, image)
        if not new:
            return b"", "Error writing X3F JpgFromRaw"
        if not new.startswith(b"\xff\xd8\xff\xe1"):
            return b"", "EXIF segment must come first in X3F JpgFromRaw"
        self._has_metadata = True
        # the size of the section has its padding in it
        return new.rstrip(b"\0") if writer.changes else image, ""
