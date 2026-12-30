"""Write the recipes of Canon's Digital Photo Professional: VRD and DR4 files, and trailers.

Source: lib/Image/ExifTool/CanonVRD.pm, subs ProcessVRD, ProcessCanonVRD, ProcessEditData,
ProcessDR4, WriteCanonVRD and WriteCanonDR4.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Iterator
lazy from typing import BinaryIO

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    VmValue,
)
lazy from exifmodern.table_engine.canon_files import VRD_FORMATS, VRD_SIGNATURE, vrd_start
lazy from exifmodern.table_engine.directories import sub_table
lazy from exifmodern.table_engine.numbers import integer, write_value
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, tag_table
lazy from exifmodern.table_engine.values import (
    FORMAT_SIZES,
    ByteOrder,
    FileData,
    get_integer,
    read_value,
)
lazy from exifmodern.write_engine.groups import DirectoryMap
lazy from exifmodern.write_engine.new_values import NewValue
lazy from exifmodern.write_engine.rules import WriteRule, write_rule
lazy from exifmodern.write_engine.tag_names import extra_rule
lazy from exifmodern.write_engine.trailers import NewTrailer, wrap_dr4
lazy from exifmodern.write_engine.writer import OldDirectory, Writer

_PREFIX = "Image::ExifTool::CanonVRD::"
_VRD_MAP: DirectoryMap = {"XMP": "CanonVRD", "CanonVRD": "VRD"}
_HEADER_SIZE, _FOOTER_SIZE = 0x1C, 0x40
_EMPTY = VRD_SIGNATURE + b"\0\1\0\0\0\0\0\0" + VRD_SIGNATURE + bytes(42) + b"\xff\xd9"
# blocks: the one of version 4, and XMP
_DR4_BLOCK, _XMP_BLOCK = b"\xff\xff\0\xf7", 0xFFFF00F6
_DR4_SIGNATURE = re.compile(rb"IIII[\x04|\x05]\0\x04\0")
_DR4_HEADER, _DR4_ENTRIES, _DR4_ENTRY = 32, 36, 28
_TINY = 1e-100


# --- files and trailers ---------------------------------------------------------------------


def write_vrd_file(writer: Writer, data: FileData, output: BinaryIO) -> bool:
    writer.choose_directories(_VRD_MAP, "XMP")
    header = data[0:_HEADER_SIZE]
    if not header:
        output.write(_new_vrd_file(writer))
        return True
    if len(header) < _HEADER_SIZE or not header.startswith(VRD_SIGNATURE):
        return False
    writer.set_file_type(writer.session.text("FILE_EXT"))
    start = vrd_start(writer.session, data, len(data))
    if start is None:
        writer.warn("Format error in VRD file")
    else:
        output.write(rewrite_vrd(writer, data[start : len(data)], start))
    return True


def _new_vrd_file(writer: Writer) -> bytes:
    if block := _block(writer, "CanonVRD"):
        return _written_as_block(writer, "CanonVRD", block)
    if writer.added.get("CanonVRD"):
        writer.changes += 1
        return rewrite_vrd(writer, None, 0)
    writer.error("No CanonVRD information to write")
    return b""


def write_vrd_trailer(
    writer: Writer, file: FileData, end: int, image_end: int
) -> NewTrailer | None:
    start = vrd_start(writer.session, file, end)
    if start is None:
        return None
    return NewTrailer(start, rewrite_vrd(writer, file[start:end], start))


def write_canon_vrd(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Return the new block for a directory that can only be set as a whole."""
    entry = _new_entry(writer, "CanonVRD")
    block = _block(writer, "CanonVRD")
    if not writer.is_overwriting(entry, block.decode("latin-1")):
        return None
    writer.changes += 1
    return block


def write_canon_dr4(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Return the trailer that a CR3 file has as a directory."""
    entry = _new_entry(writer, "CanonDR4")
    if entry is not None and entry.values:
        block = _block(writer, "CanonDR4")
        if not writer.is_overwriting(entry, block.decode("latin-1")):
            return None
        writer.say(0, "  Writing CanonDR4 as a block")
        writer.changes += 1
        return wrap_dr4(block)
    if not directory.exists:
        return rewrite_vrd(writer, None, 0)
    start = vrd_start(writer.session, directory.data, len(directory.data))
    return None if start is None else rewrite_vrd(writer, directory.data[start:], start)


def _new_entry(writer: Writer, name: str) -> NewValue | None:
    rule = extra_rule(name)
    return None if rule is None else writer.values.find(rule)


def _block(writer: Writer, name: str) -> bytes:
    value = writer.values.value(_new_entry(writer, name))
    return value.encode("latin-1") if isinstance(value, str) else b""


def _written_as_block(writer: Writer, name: str, block: bytes) -> bytes:
    writer.say(0, f"  Writing {name} as a block")
    # there may be only one trailer of this program
    writer.added_trailers.add("CanonVRD")
    writer.changes += 1
    return block


# --- VRD ------------------------------------------------------------------------------------


def rewrite_vrd(writer: Writer, old: bytes | None, position: int) -> bytes:
    """Return VRD data with its header and footer as it is written: none to delete it.

    Without old data, there is an empty one to begin with. ``position`` is that in the file.
    """
    writer.say(0, f"  {'Creating' if old is None else 'Rewriting'} CanonVRD trailer")
    data = _EMPTY if old is None else old
    if "CanonVRD" not in writer.edited:
        writer.say(0, "    [nothing changed in CanonVRD]")
        return data
    if _is_deleted(writer, data):
        if writer.file_type != "VRD":
            writer.say(0, "  Deleting CanonVRD trailer")
            writer.changes += 1
        elif block := _block(writer, "CanonVRD"):
            return _written_as_block(writer, "CanonVRD", block)
        else:
            writer.error("Can't delete all CanonVRD information from a VRD file")
        return b""
    if block := _block(writer, "CanonVRD"):
        return _written_as_block(writer, "CanonVRD", block)
    if block := _block(writer, "CanonDR4"):
        return _written_as_block(writer, "CanonDR4", wrap_dr4(block))
    order, writer.session.byte_order = writer.byte_order, "MM"
    new = _VrdWriter(writer, bytearray(data), position).write()
    writer.session.byte_order = order
    return new


def _is_deleted(writer: Writer, data: bytes) -> bool:
    """Whether old data goes. Blocks that are written as a whole are added again later."""
    deleted = writer.values.deleted_groups
    if "CanonVRD" in deleted or ("Trailer" in deleted and writer.file_type != "VRD"):
        return True
    is_dr4 = data[_HEADER_SIZE : _HEADER_SIZE + 4] == _DR4_BLOCK
    return _new_entry(writer, "CanonDR4" if is_dr4 else "CanonVRD") is not None


class _VrdWriter:
    def __init__(self, writer: Writer, data: bytearray, position: int) -> None:
        self._writer = writer
        self._data = data
        self._position = position
        self._table = tag_table(f"{_PREFIX}Main")

    def write(self) -> bytes:
        data, position = self._data, _HEADER_SIZE
        has_xmp = False
        while position != (end := len(data) - _FOOTER_SIZE):
            size = int.from_bytes(data[position + 4 : position + 8])
            if position + 8 > end or position + 8 + size > end:
                self._writer.warn("Possibly corrupt CanonVRD block")
                break
            entries = self._table.tags(str(int.from_bytes(data[position : position + 4])))
            if entries and entries[0].sub_directory is not None:
                has_xmp = has_xmp or entries[0].name == "XMP"
                new = self._rewrite_block(entries[0], position + 8, size)
                if new is not None:
                    position = self._replace(position, size, new)
                    continue
            position += 8 + size
        if self._writer.added.get("CanonVRD") and not has_xmp:
            self._add_xmp()
        return bytes(data)

    def _rewrite_block(self, info: TagInfo, start: int, size: int) -> bytes | None:
        writer = self._writer
        if entry := writer.values.find(write_rule(info)):
            writer.say(0, f"Writing {info.name} as a block")
            writer.changes += 1
            value = writer.values.value(entry)
            return value.encode("latin-1") if isinstance(value, str) else b""
        directory = OldDirectory(
            bytes(self._data),
            start,
            size,
            data_position=self._position,
            name=info.name,
            parent="CanonVRD",
            has_address=True,
        )
        return writer.write_directory(directory, sub_table(info, self._table))

    def _replace(self, start: int, size: int, new: bytes) -> int:
        """Put new data into the block at ``start``, and return where the next one is."""
        end = start + 8 + size
        if new or self._writer.file_type not in {"CRW", "VRD"}:
            self._data[start + 4 : end] = len(new).to_bytes(4) + new
            end = start + 8 + len(new)
        else:
            del self._data[start:end]
            end = start
        self._set_size()
        return end

    def _set_size(self) -> None:
        size = (len(self._data) - _HEADER_SIZE - _FOOTER_SIZE).to_bytes(4)
        self._data[_HEADER_SIZE - 4 : _HEADER_SIZE] = size
        at = len(self._data) - _FOOTER_SIZE + len(VRD_SIGNATURE)
        self._data[at : at + 4] = size

    def _add_xmp(self) -> None:
        directory = OldDirectory(b"", parent="CanonVRD", exists=False)
        new = self._writer.write_directory(directory, tag_table("Image::ExifTool::XMP::Main"))
        if new:
            block = _XMP_BLOCK.to_bytes(4) + len(new).to_bytes(4) + new
            self._data[-_FOOTER_SIZE:-_FOOTER_SIZE] = block
            self._set_size()


def write_edit_data(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Write the first record, which has the edits, or return ``None`` if nothing changed."""
    changes = writer.changes
    order = writer.byte_order
    data = bytearray(directory.old_data)
    position, is_first = 0, True
    while position != len(data):
        size = get_integer(bytes(data[position : position + 4]), 0, 4, order)
        if not size and position + 4 == len(data):
            break
        if position + 4 + size > len(data):
            writer.warn("Possibly corrupt CanonVRD Edit record")
            break
        if is_first:
            end = _write_edit_record(writer, directory, table, data, position + 4, size)
            size = end - position - 4
            data[position : position + 4] = integer(size, 4, order)
        is_first = False
        position += 4 + size
    return None if writer.changes == changes else bytes(data)


def _write_edit_record(
    writer: Writer,
    directory: OldDirectory,
    table: TagTable,
    data: bytearray,
    position: int,
    size: int,
) -> int:
    """Write the sections of a record in ``data``, and return where it ends now."""
    end = position + size
    index = 0
    while entries := table.tags(str(index)):
        info = entries[0]
        index += 1
        section = left = end - position
        if "Size" in info.properties and not (section := info.number("Size")):
            if left < 4:
                break
            section = get_integer(bytes(data), position, 4, writer.byte_order)
            position += 4
        section = min(section, left)
        if section:
            writer.say(0, f"  Rewriting Canon {info.name}")
            inner = OldDirectory(
                bytes(data),
                position,
                section,
                data_position=directory.data_position + directory.start,
                name=info.name,
                has_address=directory.has_address,
            )
            if new := writer.write_directory(inner, sub_table(info, table)):
                data[position : position + section] = new
                end += len(new) - section
                section = len(new)
        position += section
    return end


# --- DR4 ------------------------------------------------------------------------------------


def write_dr4_file(writer: Writer, data: FileData, output: BinaryIO) -> bool:
    if block := _block(writer, "CanonDR4"):
        output.write(_written_as_block(writer, "CanonDR4", block))
        return True
    is_deleted = "CanonVRD" in writer.values.deleted_groups
    if is_deleted or _new_entry(writer, "CanonDR4") is not None:
        writer.error("Can't delete all CanonDR4 information from a DR4 file")
        return True
    if not _DR4_SIGNATURE.match(data[0:8]):
        return False
    writer.set_file_type(writer.session.text("FILE_EXT"))
    new = _rewrite_dr4(writer, data[0 : len(data)], tag_table(f"{_PREFIX}DR4"))
    if new is None:
        # ExifTool does not know why
        kind = writer.session.text("FILE_EXT")
        writer.error(f"Writing of {kind} files is not yet supported")
    else:
        output.write(new)
    return True


def write_dr4(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    return _rewrite_dr4(writer, directory.old_data, table)


@dataclass(frozen=True, slots=True)
class _Dr4Entry:
    tag: int
    # where the entry is, and its value
    place: int
    start: int
    size: int
    kind: int


def _rewrite_dr4(writer: Writer, old: bytes, table: TagTable) -> bytes | None:
    data = bytearray(old)
    if len(data) < _DR4_HEADER or old[:2] not in {b"II", b"MM"}:
        writer.warn("Invalid DR4 directory")
        return None
    order: ByteOrder = "II" if data.startswith(b"II") else "MM"
    writer.session.byte_order = order
    header = OldDirectory(old, 0, _DR4_HEADER, name="DR4Header")
    new_header = writer.write_directory(header, tag_table(f"{_PREFIX}DR4Header"))
    if new_header is not None and len(new_header) == _DR4_HEADER:
        data[:_DR4_HEADER] = new_header
    count = get_integer(bytes(data), _DR4_HEADER - 4, 4, order)
    if len(data) < _DR4_ENTRIES + _DR4_ENTRY * count:
        writer.warn("Invalid DR4 directory")
        return None
    new_tags = {rule.info.tag_id: rule for rule in writer.rules_for(table)}
    for index in range(count):
        entry = _dr4_entry(bytes(data), index, order)
        if entry.start + entry.size >= len(data):
            continue
        info = writer.session.choose(table, str(entry.tag))
        if isinstance(info, TagInfo) and info.sub_directory is not None:
            _write_dr4_directory(writer, data, entry, info, table)
            continue
        for tag_id, start, size, name in _dr4_places(entry):
            if rule := new_tags.get(tag_id):
                _write_dr4_value(writer, data, rule, (start, size, name))
    return bytes(data)


def _dr4_entry(data: bytes, index: int, order: ByteOrder) -> _Dr4Entry:
    place = _DR4_ENTRIES + _DR4_ENTRY * index
    tag, kind, start, size = (get_integer(data, place + at, 4, order) for at in (0, 4, 20, 24))
    return _Dr4Entry(tag, place, start, size, kind)


def _dr4_places(entry: _Dr4Entry) -> Iterator[tuple[str, int, int, str]]:
    """Yield the tags of an entry, for its value and its first two flags, with their places."""
    yield str(entry.tag), entry.start, entry.size, VRD_FORMATS.get(entry.kind, "")
    for number in range(2):
        yield f"0x{entry.tag:x}.{number}", entry.place + 8 + 4 * number, 4, "int32u"


def _write_dr4_directory(
    writer: Writer, data: bytearray, entry: _Dr4Entry, info: TagInfo, table: TagTable
) -> None:
    changes = writer.changes
    directory = OldDirectory(bytes(data), entry.start, entry.size, name=info.name)
    new = writer.write_directory(directory, sub_table(info, table))
    if new is not None and len(new) == entry.size:
        data[entry.start : entry.start + entry.size] = new
    else:
        writer.changes = changes


def _write_dr4_value(
    writer: Writer, data: bytearray, rule: WriteRule, place: tuple[int, int, str]
) -> None:
    start, size, name = place
    order = writer.byte_order
    old: VmValue
    if name:
        old, _ = read_value(bytes(data), start, name, None, size, order)
        if name == "double" and size == 8 and isinstance(old, float) and abs(old) < _TINY:
            old = 0
    else:
        old, name = data[start : start + size].hex(), "undef"
    entry = writer.values.find(rule)
    overwrites = writer.is_overwriting(entry, old)
    new = writer.values.value(entry)
    if not overwrites or not isinstance(new, str):
        return
    value = write_value(new, name, size // FORMAT_SIZES.get(name, 1), order)
    if value is None:
        return
    data[start : start + len(value)] = value
    writer.say_value(f"- CanonVRD:{rule.info.name}", old)
    writer.say_value(f"+ CanonVRD:{rule.info.name}", new)
    writer.changes += 1
