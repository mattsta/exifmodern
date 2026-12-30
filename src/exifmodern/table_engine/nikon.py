"""Read Nikon maker notes, parts of which are encrypted.

Source: ../exiftool/lib/Image/ExifTool/Nikon.pm, NikonCapture.pm and NikonSettings.pm.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Iterable
lazy from dataclasses import replace
lazy from itertools import pairwise

lazy from exifmodern.json_types import JsonObject
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.binary_data import process_binary_data
lazy from exifmodern.table_engine.directories import (
    Directory,
    handle_tag,
    process_directory,
    sub_directory_order,
)
lazy from exifmodern.table_engine.exif_directory import FORMAT_NAMES, process_exif
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import (
    TagInfo,
    TagTable,
    make_table,
    new_tag_info,
    tag_table,
)
lazy from exifmodern.table_engine.values import FORMAT_SIZES, get_integer, read_value

# The two halves of @xlat: by serial number, and by shutter count.
_SERIAL_KEYS = bytes.fromhex(
    "c1bf6d0d59c5139d83616b4fc77f3d3d5359e3c7e92f95a7951fdf7f2b29c70d"
    "df07ef71893d133d3b13fb0d89c1651fb30d6b29e3fbefa36b477f9535a7474f"
    "c7f1599535112961f13db32b0d4389c19d9d8965f1e9dfbf3d7f5397e5e99517"
    "1d3d8bfbc7e367a707f171a753b52989e52ba71729e94fc5656d6bef0d89492f"
    "b34353651d49a3138959ef6bef651d0b5913e34f9db329432b071d95595947fb"
    "e5e961472f357f177fef7f959571d3a30b71a3ad0b3bb5fba3bf4f831dade92f"
    "7165a3e507353d0db5e9e5473b9def35a3bfb3df53d397534971073561712f43"
    "2f11df1797fb953b7f6bd325bfadc7c5c5b58bef2fd3076b25499525496d71c7"
)
_COUNT_KEYS = bytes.fromhex(
    "a7bcc9ad91df85e5d478d517467c294c4d03e925681186b3bdf76f6122a22634"
    "2abe1e4614689d4418c240f47e5f1bad0b94b667b40be1ea959c66dce75d6c05"
    "dad5df7aeff6db1f824cc06847a1bdee3950564adddfa5f8c6daca90ca01429d"
    "8b0c7343750594de24b38034e52cdc9b3fca3345d0db5ff552c321dae222726b"
    "3ed05ba8878c065d0fdd091993d0b9fc8b0f8460331c9b45f1f0a3943a127733"
    "4d4478283c9efd655716946bfb59d0c82236dbd2639843a1048786f7a626bbd6"
    "594dbf6a2eaa2befe678b64ee02fdc7cbe5719327e2ad0b8ba29003c527da849"
    "3b2deb2549faa3aa39a7c5a7501136fbc6674af5a512657eb0dfaf4eb3617f2f"
)
SERIAL_NUMBER, SHUTTER_COUNT = 0x1D, 0xA7
# the fields with the key of the maker notes that are open
SERIAL_KEY, COUNT_KEY = "NikonSerialKey", "NikonCountKey"
_MAX_KEY_SIZE = 0x1000000
_COUNTED_FORMAT_RE = re.compile(r"\[(\d+)\]$", re.ASCII)


def decrypt(data: bytes, start: int, serial: int, count: int, length: int | None = None) -> bytes:
    """Decrypt ``length`` bytes from ``start``, or all. The same encrypts. Source: sub Decrypt."""
    key = (count ^ count >> 8 ^ count >> 16 ^ count >> 24) & 0xFF
    step, value, multiplier = _SERIAL_KEYS[serial & 0xFF], _COUNT_KEYS[key], 0x60
    result = bytearray(data)
    end = len(data) if length is None else min(len(data), start + length)
    for index in range(start, end):
        value = (value + step * multiplier) & 0xFF
        multiplier = (multiplier + 1) & 0xFF
        result[index] ^= value
    return bytes(result)


def process_nikon(session: Session, directory: Directory, table: TagTable) -> bool:
    """Find the serial number and shutter count first, because they are the key."""
    find_keys(session, directory)
    try:
        return process_exif(session, directory, table)
    finally:
        session.fields.pop(SERIAL_KEY, None)
        session.fields.pop(COUNT_KEY, None)


def find_keys(session: Session, directory: Directory) -> None:
    found = _prescan(session, directory, {SERIAL_NUMBER, SHUTTER_COUNT})
    session.fields[SERIAL_KEY] = serial_key(session, found.get(SERIAL_NUMBER, "0"))
    session.fields[COUNT_KEY] = found.get(SHUTTER_COUNT)


def serial_key(session: Session, serial: str) -> str:
    if re.fullmatch(r"\d+", serial, re.ASCII):
        return serial
    return str(0x22 if re.search(r"\bD50$", session.text("Model")) else 0x60)


def _prescan(session: Session, directory: Directory, wanted: set[int]) -> dict[int, str]:
    data, start, position = directory.data, directory.start, directory.data_position
    order = session.byte_order
    count = get_integer(data, start, 2, order)
    if not count or start + 2 + 12 * count > len(data):
        if directory.file is None:
            return {}
        position += start
        begin = position + directory.base
        count = get_integer(directory.file[begin : begin + 2], 0, 2, order)
        data, start = directory.file[begin : begin + 2 + 12 * count], 0
    values: dict[int, str] = {}
    for index in range(count):
        entry = start + 2 + 12 * index
        tag_id = get_integer(data, entry, 2, order)
        format_number = get_integer(data, entry + 2, 2, order)
        if tag_id not in wanted or not 1 <= format_number <= 13:
            continue
        name = FORMAT_NAMES[format_number]
        length = get_integer(data, entry + 4, 4, order)
        size = length * FORMAT_SIZES[name]
        block, offset = data, entry + 8
        if size > 4:
            if size > _MAX_KEY_SIZE:
                continue
            offset = get_integer(data, entry + 8, 4, order) - position
            if offset < 0 or offset + size > len(data):
                if directory.file is None:
                    continue
                begin = directory.base + position + offset
                block, offset = directory.file[max(begin, 0) : max(begin, 0) + size], 0
        value, _ = read_value(block, offset, name, length, size, order)
        if value is not None:
            values[tag_id] = perl_string(value)
    return values


def process_nikon_encrypted(session: Session, directory: Directory, table: TagTable) -> bool:
    serial, count = session.fields.get(SERIAL_KEY), session.fields.get(COUNT_KEY)
    if not isinstance(serial, str) or not isinstance(count, str) or not count.isdigit():
        if isinstance(serial, str):
            reason = "no ShutterCount" if count is None else "invalid ShutterCount"
            session.warn(f"Can't decrypt Nikon information ({reason} key)")
        session.fields.pop(SERIAL_KEY, None)
        session.fields.pop(COUNT_KEY, None)
        return False
    data = directory.data[directory.start : directory.start + directory.length]
    start = offset = 0
    order = session.byte_order
    details = directory.tag_info.sub_directory if directory.tag_info is not None else None
    if details is not None:
        start = int(details.get("DecryptStart") or 0)
        offset = int(details["DirOffset"]) + start if "DirOffset" in details else 0
        session.byte_order = sub_directory_order(details.get("ByteOrder", ""), data, 0, order)
    whole, lengths = decrypt(data, start, int(serial), int(count)), {}
    if "NIKON_OFFSETS" in table.variables:
        lengths = directory_lengths(session, whole, table)
        whole = _decrypted_blocks(session, data, whole, table, start)
        if session.unknown_level > 1:
            _add_unknown_blocks(table, lengths)
    data = whole
    if (verbose := session.verbose) is not None and verbose.level > 2:
        name = directory.tag_info.name if directory.tag_info is not None else ""
        verbose.directory(f"Decrypted {name}")
        verbose.indent += "  "
        verbose.dump(data)
        verbose.indent = verbose.indent[:-2]
    inner = replace(
        directory,
        data=data,
        start=offset,
        length=len(data) - offset,
        data_position=directory.data_position + directory.start,
        sub_lengths=lengths,
    )
    success = process_binary_data(session, inner, table)
    session.byte_order = order
    return success


def _add_unknown_blocks(table: TagTable, entries: Iterable[str]) -> None:
    """Give blocks a definition that have none. Source: sub PrepareNikonOffsets."""
    for entry in entries:
        if table.tags(entry):
            continue
        name = f"UnknownInfo{int(entry):02x}"
        properties: JsonObject = {
            "PROCESS_PROC": "Image::ExifTool::ProcessBinaryData",
            "FIRST_ENTRY": "0",
            "GROUPS": {"0": "MakerNotes", "1": "Nikon", "2": "Unknown"},
            "TAG_PREFIX": f"Nikon_{name}",
        }
        make_table(f"Image::ExifTool::Nikon::{name}", properties)
        info = new_tag_info(table, entry, f"UnknownOffset{int(entry):02x}", unknown=2)
        info.properties |= {"Format": "int32u", "Hidden": "1"}
        info.sub_directory = {
            "TagTable": f"Image::ExifTool::Nikon::{name}",
            "Start": "$dirStart + $val",
        }
        table.add(info)


def _decrypted_blocks(
    session: Session, data: bytes, whole: bytes, table: TagTable, start: int
) -> bytes:
    """Return the data with those parts decrypted that have known tags, or with all.

    ExifTool saves time with this. It shows in a file whose blocks are shorter than they should
    be, or if the tags of a block reach into the next one. ``whole`` is all of it, decrypted.
    Source: sub PrepareNikonOffsets.
    """
    position = int(str(table.variables["NIKON_OFFSETS"]))
    if position + 4 > len(data) or position < start:
        return data
    blocks = _offsets(session, whole, position)
    if blocks is None:
        return whole[: position + 4] + data[position + 4 :]
    if session.unknown_level > 1 or (session.verbose is not None and session.verbose.level > 2):
        # someone wants to see everything
        return whole
    end = position + 4 + 4 * get_integer(whole, position, 4, session.byte_order)
    result = bytearray(whole[:end] + data[end:])
    blocks.append((len(data), 0))
    for (begin, entry), following in pairwise(blocks):
        infos = table.tags(str(entry))
        if not infos or infos[0].unknown:
            continue
        length = following[0] - begin
        if len(infos) == 1 and (details := infos[0].sub_directory) is not None:
            inner = tag_table(details["TagTable"])
            last = max(filter(_is_number, inner.tag_ids), key=float)
            known = tag_end(inner, last) if inner.tags(last)[0].sub_directory is None else None
            if known and known > length:
                session.warn(f"Data too short for {infos[0].name}", 1)
            length = min(length, known or length)
        result[begin : begin + length] = whole[begin : begin + length]
    return bytes(result)


def _is_number(tag_id: str) -> bool:
    return re.fullmatch(r"\d+(\.\d+)?", tag_id, re.ASCII) is not None


def tag_end(table: TagTable, tag_id: str) -> int | None:
    """Return where a tag ends in a block, if that is known. Source: sub GetTagEnd."""
    name = table.tags(tag_id)[0].text("Format") or table.text("FORMAT") or "int8u"
    counted = _COUNTED_FORMAT_RE.search(name)
    size = FORMAT_SIZES.get(_COUNTED_FORMAT_RE.sub("", name))
    if not size:
        return None
    return int(float(tag_id)) + size * (int(counted[1]) if counted else 1)


def directory_lengths(session: Session, data: bytes, table: TagTable) -> dict[str, int]:
    """Return how long each block is, from a table of offsets in the data.

    Source: sub PrepareNikonOffsets.
    """
    position = int(str(table.variables.get("NIKON_OFFSETS") or 0))
    blocks = _offsets(session, data, position) if position else None
    if blocks is None:
        return {}
    blocks.append((len(data), 0))
    return {str(entry): following[0] - start for (start, entry), following in pairwise(blocks)}


def _offsets(session: Session, data: bytes, position: int) -> list[tuple[int, int]] | None:
    """Return the blocks in their order: where each starts, and the entry that says so.

    There are none if the table of offsets is longer than the data.
    """
    order = session.byte_order
    count = get_integer(data, position, 4, order)
    if position + 4 + 4 * count > len(data):
        return None
    entries = [position + 4 + 4 * index for index in range(count)]
    blocks = [(get_integer(data, entry, 4, order), entry) for entry in entries]
    return sorted(block for block in blocks if block[0])


def process_nikon_avi(session: Session, directory: Directory, table: TagTable) -> bool:
    if session.verbose is not None:
        session.verbose.directory(directory.name, size=directory.length)
    session.byte_order = "II"
    position, end = directory.start, directory.start + directory.length
    while position + 4 <= end:
        tag_id = get_integer(directory.data, position, 2, "II")
        size = get_integer(directory.data, position + 2, 2, "II")
        position += 4
        if position + size > end:
            break
        handle_tag(
            session,
            table,
            str(tag_id),
            data=directory.data,
            start=position,
            size=size,
        )
        position += size
    return True


def process_nikon_mov(session: Session, directory: Directory, table: TagTable) -> bool:
    if session.verbose is not None:
        session.verbose.directory(directory.name, 0, directory.length)
    entries, problem = _mov_entries(session, directory)
    order = session.byte_order
    values = {
        tag_id: perl_string(read_value(directory.data, start, name, count, size, order)[0])
        for tag_id, name, count, start, size in entries
        if tag_id in {0x110A431, 0x20000A7}
    }
    if values:
        session.fields[SERIAL_KEY] = serial_key(session, values.get(0x110A431, "0"))
        session.fields[COUNT_KEY] = values.get(0x20000A7)
    for tag_id, name, count, start, size in entries:
        value, rational = read_value(directory.data, start, name, count, size, session.byte_order)
        key = handle_tag(
            session,
            table,
            str(tag_id),
            value,
            data=directory.data,
            start=start,
            size=size,
            format_name=name,
            data_position=directory.data_position,
            base=directory.base,
        )
        if key is not None and rational:
            session.tags[key].rational = rational
        session.keep_stored(key, directory.data, start, size)
    if problem:
        session.warn(problem)
    return True


type _MovEntry = tuple[int, str, int, int, int]


def _mov_entries(session: Session, directory: Directory) -> tuple[list[_MovEntry], str]:
    """Return the tags, formats, counts, places and sizes, and what is wrong with the next one."""
    data, order = directory.data, session.byte_order
    position, end = directory.start, directory.start + directory.length
    entries: list[_MovEntry] = []
    while position + 8 < end:
        tag_id = get_integer(data, position, 4, order)
        number, count = (get_integer(data, position + at, 2, order) for at in (4, 6))
        name = FORMAT_NAMES.get(number)
        position += 8
        if name is None:
            return entries, f"Unknown format ({number}) for {directory.name} tag 0x{tag_id:x}"
        size = count * FORMAT_SIZES[name]
        if position + size > end:
            return entries, f"Truncated data for {directory.name} tag 0x{tag_id:x}"
        entries.append((tag_id, name, count, position, size))
        position += size
    return entries, ""


def process_capture_offsets(session: Session, directory: Directory, table: TagTable) -> bool:
    data, start, order = directory.data, directory.start, session.byte_order
    count = get_integer(data, start, 2, order)
    if directory.length <= 2 or not count or count * 12 + 2 > directory.length:
        return False
    if session.verbose is not None:
        session.verbose.directory("NikonCaptureOffsets", count)
    for index in range(count):
        entry = start + 2 + 12 * index
        tag_id, value = (get_integer(data, entry + part, 4, order) for part in (0, 4))
        handle_tag(session, table, str(tag_id), value, data=data, start=entry, size=12, index=index)
    return True


def process_nikon_capture(session: Session, directory: Directory, table: TagTable) -> bool:
    data = directory.data
    session.byte_order = "II"
    if session.verbose is not None:
        session.verbose.directory("NikonCapture", 0, directory.length)
    position, end = directory.start + 22, directory.start + directory.length
    while position + 22 < end:
        tag_id = get_integer(data, position, 4, "II")
        size = get_integer(data, position + 18, 4, "II") - 4
        position += 22
        if size < 0 or position + size > end:
            break
        info = session.choose(table, str(tag_id), "")
        if isinstance(info, TagInfo):
            size = _capture_tag(session, directory, info, position, size)
        position += size
    return True


def _capture_tag(
    session: Session, directory: Directory, info: TagInfo, position: int, size: int
) -> int:
    """Return how much was read, which is more than ``size`` for some text."""
    writable = info.text("Writable")
    name = info.text("Format") or (writable if writable in FORMAT_SIZES else "")
    if not name and size in {1, 2, 4}:
        name = f"int{size * 8}u"
    value = None
    if name:
        is_text = name in {"string", "undef"}
        size += info.number("AdjustSize") if is_text else 0
        count = size if is_text else 1
        value, _ = read_value(directory.data, position, name, count, size, "II")
    handle_tag(
        session,
        info.table,
        info.tag_id,
        value,
        info=info,
        data=directory.data,
        start=position,
        size=size,
        data_position=directory.data_position,
        base=directory.base,
    )
    return size


def process_capture_versions(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read each saved version of the edits as a document of its own."""
    data = directory.data
    session.byte_order = "II"
    if directory.length <= 4:
        return False
    position, end = directory.start + 4, directory.start + directory.length
    count = get_integer(data, directory.start, 4, "II")
    if session.verbose is not None:
        session.verbose.directory("NikonCaptureEditVersions", count)
    for _ in range(count):
        size = get_integer(data, position, 4, "II")
        if position + 4 + size > end:
            break
        with session.new_document():
            inner = Directory(data=data, start=position + 4, length=size, name="NikonCapture")
            process_directory(session, inner, table)
        position += size + 4
    return True


def process_nikon_settings(session: Session, directory: Directory, table: TagTable) -> bool:
    if directory.length < 24:
        return False
    data, start, order = directory.data, directory.start, session.byte_order
    count, available = get_integer(data, start + 0x14, 4, order), (directory.length - 0x18) // 8
    if session.verbose is not None:
        session.verbose.directory("NikonSettings", count)
    if available < count:
        session.warn(f"Missing {count - available} NikonSettings entries", 1)
    elif available > count:
        session.warn("Unused space in NikonSettings directory", 1)
    for index in range(min(count, available)):
        entry = start + 0x18 + 8 * index
        tag_id = get_integer(data, entry, 2, order)
        if data[entry + 3] != 4:
            session.warn(f"Unknown format $fmt for NikonSettings tag 0x{tag_id:04x}")
            break
        value = get_integer(data, entry + 4, 4, order)
        handle_tag(
            session,
            table,
            str(tag_id),
            value,
            data=data,
            start=entry + 4,
            size=4,
            data_position=directory.data_position,
            base=directory.base,
            format_name="int32u",
            index=index,
        )
    return True
