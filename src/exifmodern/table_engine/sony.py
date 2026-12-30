"""Read enciphered and encrypted Sony maker notes and raw file directories.

Source: ../exiftool/lib/Image/ExifTool/Sony.pm.
"""

from __future__ import annotations

lazy import re
lazy import struct
lazy from dataclasses import replace
lazy from itertools import pairwise
lazy from typing import NamedTuple

lazy from exifmodern.safe_expression.vm import perl_string, perl_truthy
lazy from exifmodern.table_engine.binary_data import process_binary_data
lazy from exifmodern.table_engine.directories import Directory, handle_tag, process_directory
lazy from exifmodern.table_engine.exif_directory import process_exif
lazy from exifmodern.table_engine.raw_files import read_mrw
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable, new_tag_info, tag_table
lazy from exifmodern.table_engine.values import get_integer
lazy from exifmodern.table_engine.vendor_functions import SONY_DECIPHER

_WORD = 0xFFFFFFFF
_MAX_BLOCKS = 50
# of maker notes that begin with "SONY PIC"
_PIC_DIRECTORY, _SMALLEST_DIRECTORY = 12, 14
_MAX_PIC_ENTRIES, _LAST_PIC_FORMAT = 256, 10
_PIC_TEXT = re.compile(r"\w[\t\n\r -~]{32,}", re.ASCII)


def decrypt(data: bytes, start: int, length: int, key: int) -> bytes:
    """Source: sub Decrypt."""
    pad: list[int] = []
    for _ in range(4):
        low = (key & 0xFFFF) * 0x0EDD + 1
        high = (key >> 16) * 0x0EDD + (key & 0xFFFF) * 0x02E9 + (low >> 16)
        key = ((high & 0xFFFF) << 16) + (low & 0xFFFF)
        pad.append(key)
    pad[3] = (pad[3] << 1 | (pad[0] ^ pad[2]) >> 31) & _WORD
    for i in range(4, 0x7F):
        pad.append(((pad[i - 4] ^ pad[i - 2]) << 1 | (pad[i - 3] ^ pad[i - 1]) >> 31) & _WORD)
    pad.append(0)
    count = min(length, len(data) - start) // 4
    words = list(struct.unpack_from(f">{count}I", data, start))
    for index in range(count):
        i = index + 0x7F
        pad[i & 0x7F] = pad[(i + 1) & 0x7F] ^ pad[(i + 65) & 0x7F]
        words[index] ^= pad[i & 0x7F]
    end = start + 4 * count
    return data[:start] + struct.pack(f">{count}I", *words) + data[end:]


def process_enciphered(session: Session, directory: Directory, table: TagTable) -> bool:
    data = directory.data[directory.start : directory.start + directory.length]
    data = data.translate(SONY_DECIPHER)
    if perl_truthy(session.field(("DoubleCipher",))):
        data = data.translate(SONY_DECIPHER)
        session.warn("Some Sony metadata is double-enciphered. Write any tag to fix", 1)
    if session.verbose is not None and session.verbose.level > 2:
        is_double = perl_truthy(session.field(("DoubleCipher",)))
        name = "data" if directory.tag_info is None else directory.tag_info.name
        session.verbose.directory(f"D{'ouble-d' if is_double else ''}eciphered {name}")
        session.verbose.dump(data, position=directory.address, prefix="  ")
    inner = replace(
        directory,
        data=data,
        start=0,
        length=len(data),
        data_position=directory.data_position + directory.start,
    )
    return process_binary_data(session, inner, table)


class MoreInfoBlock(NamedTuple):
    """A block of MoreInfo data. ``number`` is that of its entry."""

    number: int
    tag_id: int
    offset: int
    size: int


def more_info_blocks(session: Session, directory: Directory) -> list[MoreInfoBlock] | None:
    """Return the blocks of MoreInfo data that are inside the directory."""
    data, start, order = directory.data, directory.start, session.byte_order
    if directory.length < 4:
        return None
    count, length = (get_integer(data, start + part, 2, order) for part in (0, 2))
    if directory.length < 4 + count * 4:
        session.warn("Truncated MoreInfo data", 1)
        return None
    if count > _MAX_BLOCKS:
        session.warn("Possibly corrupted MoreInfo data", 1)
        return None
    if session.verbose is not None:
        session.verbose.directory("MoreInfo", count, length)
    if length > directory.length:
        session.warn("MoreInfo data length too large", 1)
        length = directory.length
    entries = [
        (get_integer(data, entry, 2, order), get_integer(data, entry + 2, 2, order))
        for entry in range(start + 4, start + 4 + 4 * count, 4)
    ]
    if any(length < offset <= directory.length for _, offset in entries):
        session.warn("MoreInfo data length too small", 1)
        length = directory.length
    # of two blocks at the same place, one is empty, and there is no telling which
    sizes: dict[int, int] = {}
    for offset, following in pairwise([*sorted(offset for _, offset in entries), 0xFFFF]):
        sizes.setdefault(offset, min(following - offset, length - offset))
    return [
        MoreInfoBlock(index, tag_id, offset, sizes[offset])
        for index, (tag_id, offset) in enumerate(entries)
        if offset <= directory.length
    ]


def process_more_info(session: Session, directory: Directory, table: TagTable) -> bool:
    blocks = more_info_blocks(session, directory)
    if blocks is None:
        return False
    data, start = directory.data, directory.start
    for number, tag_id, offset, size in blocks:
        if session.unknown_level > 1 and not table.tags(str(tag_id)):
            block = replace(directory, start=start + offset, length=size)
            block.name = f"MoreInfo{tag_id:04x}"
            if session.verbose is not None:
                info = new_tag_info(table, str(tag_id), block.name)
                info.sub_directory = {}
                session.verbose.tag(
                    str(tag_id),
                    info,
                    data=data,
                    start=block.start,
                    size=size,
                    position=directory.data_position,
                    index=number,
                )
            process_directory(session, block, _unknown_block_table(block.name))
        else:
            handle_tag(
                session,
                table,
                str(tag_id),
                data=data,
                start=start + offset,
                size=size,
                data_position=directory.data_position,
                index=number,
            )
    return True


def _unknown_block_table(name: str) -> TagTable:
    """Return an empty table, whose tags are all made up while reading."""
    return TagTable(
        f"Image::ExifTool::Sony::{name}",
        {
            "FIRST_ENTRY": "0",
            "GROUPS": {"0": "MakerNotes", "1": "Sony", "2": "Image"},
            "PROCESS_PROC": "Image::ExifTool::ProcessBinaryData",
            "TAGS": {},
            "TAG_PREFIX": f"Sony_{name}",
        },
    )


def process_srf(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read the linked directories of an SRF file, two of which are encrypted."""
    first, number = directory.start, 0
    while True:
        if number == 2:
            table = tag_table("Image::ExifTool::Sony::SRF2")
        elif number == 6:
            table = tag_table("Image::ExifTool::Exif::Main")
        directory.name = session.group1 = f"SRF{number}"
        session.fields["DIR_NAME"] = directory.name
        success = process_exif(session, directory, table)
        # only the first one can have a header before it
        directory.maker_notes_at = None
        session.group1 = ""
        if not success:
            return False
        order = session.byte_order
        end = directory.start + 2 + 12 * get_integer(directory.data, directory.start, 2, order)
        following = get_integer(directory.data, end, 4, order)
        if not following:
            return True
        start = following - directory.data_position
        directory.start = start
        number += 1
        key, length = None, 0
        if number == 1:
            pointer = first + 0x8DDC
            if pointer + 1 > len(directory.data):
                return True
            position = pointer + 4 * directory.data[pointer]
            key, length = get_integer(directory.data, position, 4, "MM"), pointer + start
        elif number == 2:
            text = session.text("SRF2Key")
            key = int(text) if text.isdigit() else None
            length = len(directory.data) - start
        if key is not None:
            directory.data = decrypt(directory.data, start, length, key)
        if number < 3 and session.verbose is not None and session.verbose.level > 2:
            session.verbose.directory(f"Decrypted SRF{number}", size=start + length)
            place = directory.data_position
            session.verbose.dump(directory.data, start, position=place, prefix="  ")


def _read_a100_data(session: Session, directory: Directory) -> bool:
    """Read the directory of Minolta that original files of the A100 have before the image."""
    start, end, problem = directory.address, int(session.text("A100DataOffset") or 0), ""
    data = b""
    if not end:
        problem = "A100DataOffset tag is missing from A100 ARW image"
    elif session.page is not None:
        session.page.known_trailer = "A100 RAW Data", end
    if directory.file is None:
        problem = "Unrecognized SR2 structure"
    elif not problem:
        data = directory.file[start:end] if start < end else b""
        if not data or len(data) != end - start:
            problem = "Error reading MRW directory"
    if problem:
        session.warn(problem)
        return False
    if session.page is not None:
        session.page.show(start, end - start, "[A100 SRF Data]")
    return read_mrw(session, data)


def process_sr2(session: Session, directory: Directory, table: TagTable) -> bool:
    for name in ("SR2SubIFDOffset", "SR2SubIFDLength", "SR2SubIFDKey"):
        session.fields.pop(name, None)
    data = directory.data
    if len(data) < 4 and directory.file is not None:
        position = directory.address
        data = directory.file[position : position + 4]
    if data[directory.start : directory.start + 3] == b"\0MR" or data[:3] == b"\0MR":
        return _read_a100_data(session, directory)
    if session.fields.get("A100DataOffset"):
        session.warn("Unexpected A100DataOffset tag")
        return False
    if not process_exif(session, directory, table):
        return False
    offsets = [int(item) for item in session.text("SR2SubIFDOffset").split()]
    length, key = session.text("SR2SubIFDLength"), session.text("SR2SubIFDKey")
    if not offsets or not length or not key:
        return True
    origin, size = offsets[0], int(length)
    if directory.file is not None:
        begin = origin + directory.base
        block = directory.file[begin : begin + size]
    else:
        begin = origin - directory.data_position
        block = directory.data[begin : begin + size] if begin >= 0 else b""
    if len(block) != size:
        session.warn("Error reading SR2 data")
        return True
    block = decrypt(block, 0, size, int(perl_string(key)))
    if session.verbose is not None and session.verbose.level > 2:
        session.verbose.directory("Decrypted SR2SubIFD", size=size)
        session.verbose.dump(block, position=origin + directory.base)
    for index, offset in enumerate(offsets):
        inner = Directory(
            data=block,
            start=offset - origin,
            length=size - (offset - origin),
            data_position=origin,
            base=directory.base,
            name=f"SR2SubIFD{index + 1 if index else ''}",
        )
        process_directory(session, inner, tag_table("Image::ExifTool::Sony::SR2SubIFD"))
    return True


def process_sony_pic(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read maker notes with a directory in some models, and the log of the camera as text.

    Source: sub ProcessSonyPIC.
    """
    data, start = directory.data, directory.start
    if directory.length >= _PIC_DIRECTORY + _SMALLEST_DIRECTORY:
        _read_pic_directory(session, directory)
    text = data[start : start + directory.length].decode("latin-1")
    # the names of what is of interest in the texts end with a colon
    labels = sorted((tag for tag in table.tag_ids if tag.endswith(":")), key=str.lower)
    for number, match in enumerate(_PIC_TEXT.finditer(text), 1):
        tag, value = f"TextInfo{number}", match[0]
        if not table.tags(tag):
            info = new_tag_info(table, tag, tag)
            info.properties["Binary"] = "1"
            table.add(info)
        handle_tag(session, table, tag, value)
        for label in labels:
            if found := re.search(rf"\b{label}\s*([^\s;,:]+)", value, re.ASCII):
                handle_tag(session, table, label, found[1])
    return True


def _read_pic_directory(session: Session, directory: Directory) -> None:
    """Read the directory that panoramas have where others have zeros."""
    data, start = directory.data, directory.start + _PIC_DIRECTORY
    count = get_integer(data, start, 2, session.byte_order)
    if count > _MAX_PIC_ENTRIES:
        session.byte_order = "MM" if session.byte_order == "II" else "II"
        count = get_integer(data, start, 2, session.byte_order)
    kind = get_integer(data, start + 4, 2, session.byte_order)
    if 0 < count < _MAX_PIC_ENTRIES and 1 <= kind <= _LAST_PIC_FORMAT:
        inner = replace(directory, start=start, length=directory.length - _PIC_DIRECTORY)
        process_exif(session, inner, tag_table("Image::ExifTool::Sony::Main"))
