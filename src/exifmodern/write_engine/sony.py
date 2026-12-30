"""Write enciphered and encrypted Sony data. Source: lib/Image/ExifTool/Sony.pm."""

from __future__ import annotations

lazy import re

lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer
lazy from exifmodern.safe_expression.vm import perl_truthy
lazy from exifmodern.table_engine.directories import sub_table
lazy from exifmodern.table_engine.exif_directory import FORMAT_NUMBERS
lazy from exifmodern.table_engine.fixups import Fixup, PointerKind
lazy from exifmodern.table_engine.numbers import integer
lazy from exifmodern.table_engine.sony import decrypt, more_info_blocks
lazy from exifmodern.table_engine.tables import TagTable, tag_table
lazy from exifmodern.table_engine.values import FileData, get_integer
lazy from exifmodern.table_engine.vendor_functions import SONY_DECIPHER
lazy from exifmodern.write_engine.binary_data import write_binary_data
lazy from exifmodern.write_engine.directory_writers import find_writer
lazy from exifmodern.write_engine.exif import write_exif
lazy from exifmodern.write_engine.writer import OldDirectory, Writer

_ENCIPHER = bytes(SONY_DECIPHER.index(byte) for byte in range(0x100))
_SUB_IFD_TABLE = "Image::ExifTool::Sony::SR2SubIFD"
_OFFSET_TAG, _LENGTH_TAG = 0x7200, 0x7201
_ENTRY_SIZE = 12
_MINOLTA_STARTS = frozenset({b"\0MRI", b"\0MRM"})
_MINOLTA_WRITER = "Image::ExifTool::MinoltaRaw::WriteMRW"
HIDDEN_DATA_START = b"\x55\x26\x11\x05\0"
# how far after the image to look for it
HIDDEN_DATA_SCANNED = 4096


def write_enciphered(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Source: sub WriteEnciphered."""
    old, changes = directory.old_data, writer.changes
    data = old.translate(SONY_DECIPHER)
    if perl_truthy(writer.session.field(("DoubleCipher",))):
        # some versions of ExifTool did this
        data = data.translate(SONY_DECIPHER)
        writer.changes += 1
        writer.warn("Fixed double-enciphered Sony metadata", 1)
    inner = OldDirectory(
        data,
        0,
        len(data),
        data_position=directory.data_position + directory.start,
        base=directory.base,
        name=directory.name,
        parent=directory.parent,
        fixup=directory.fixup,
        file=directory.file,
        tag_info=directory.tag_info,
    )
    new = write_binary_data(writer, inner, table)
    if changes == writer.changes:
        return old
    return None if new is None else new.translate(_ENCIPHER)


def write_more_info(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Source: sub ProcessMoreInfo."""
    blocks = more_info_blocks(writer.session, directory)
    if blocks is None:
        return None
    data = directory.old_data
    for _index, tag_id, offset, size in blocks:
        infos = table.tags(str(tag_id))
        if len(infos) != 1 or infos[0].sub_directory is None or not size:
            continue
        info = infos[0]
        inner = OldDirectory(data, offset, size, name=info.name, parent=directory.name)
        new = writer.write_directory(inner, sub_table(info, table))
        if new is not None:
            data = data[:offset] + new + data[offset + size :]
    return data


def write_sr2(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Write the private directory of a raw file, and the encrypted ones that it leads to.

    They are encrypted again when their place is known. Source: subs WriteSR2 and ProcessSR2.
    """
    fields = writer.session.fields
    for name in ("SR2SubIFDOffset", "SR2SubIFDLength", "SR2SubIFDKey"):
        fields.pop(name, None)
    has_a100_offset = perl_truthy(writer.session.field(("A100DataOffset",)))
    if _start_of(directory) in _MINOLTA_STARTS:
        return _write_a100_data(writer, directory, table, has_offset=has_a100_offset)
    if has_a100_offset:
        writer.error("Unexpected A100DataOffset tag")
        return None
    new = write_exif(writer, directory, table)
    if not new:
        return None
    offsets = [to_integer(item) for item in writer.session.text("SR2SubIFDOffset").split()]
    length, key = (writer.session.text(f"SR2SubIFD{name}") for name in ("Length", "Key"))
    if not offsets or not offsets[0] or length in {"", "0"} or not key:
        return new
    block = _encrypted_block(directory, offsets[0], to_integer(length))
    if block is None:
        writer.warn("Error reading SR2 data")
        return new
    block = decrypt(block, 0, len(block), to_integer(key))
    output, places = bytearray(new), []
    fixup = directory.fixup if directory.fixup is not None else Fixup()
    for index, offset in enumerate(offsets):
        inner = OldDirectory(
            block,
            offset - offsets[0],
            len(block) - (offset - offsets[0]),
            data_position=offsets[0],
            base=directory.base,
            name=f"SR2SubIFD{index + 1 if index else ''}",
            fixup=Fixup(),
        )
        data = writer.write_directory(inner, tag_table(_SUB_IFD_TABLE))
        if not data or inner.fixup is None:
            return None
        places.append(len(output))
        inner.fixup.start += len(output)
        fixup.include(inner.fixup)
        output += data
    # it is encrypted in groups of four bytes
    output += b" " * (-(len(output) - places[0]) & 3)
    size = len(output) - places[0]
    fields["SR2SubIFDLength"] = size
    return _set_places(writer, output, places, size, fixup)


def _start_of(directory: OldDirectory) -> bytes:
    data, file = directory.data, directory.file
    if len(data) < 4 and file is not None:
        data = file[directory.address : directory.address + 4] if directory.address >= 0 else b""
    return data[:4]


def _write_a100_data(
    writer: Writer, directory: OldDirectory, table: TagTable, *, has_offset: bool
) -> bytes | None:
    """The A100 has Minolta's directory instead. It is written after everything else."""
    fields, file = writer.session.fields, directory.file
    problem, data = "", b""
    if has_offset:
        fields["KnownTrailer"] = "A100 RAW Data"
    else:
        problem = "A100DataOffset tag is missing from A100 ARW image"
    if file is None:
        problem = "Unrecognized SR2 structure"
    elif not problem:
        end = to_integer(writer.session.field(("A100DataOffset",)))
        data = file[directory.address : end] if directory.address < end else b""
        if not data or len(data) != end - directory.address:
            problem = "Error reading MRW directory"
    if problem:
        writer.error(problem)
        return None
    write = find_writer(_MINOLTA_WRITER)
    if write is None:
        writer.error(f"{_MINOLTA_WRITER} is not there to write {directory.name}")
        return None
    new = write(writer, OldDirectory(data, length=len(data)), table)
    fields["MRWDirData"] = new.decode("latin-1") if new else None
    return bytes(6) if new else None


def _encrypted_block(directory: OldDirectory, offset: int, length: int) -> bytes | None:
    if directory.file is not None:
        start = offset + directory.base
        block = directory.file[start : start + length] if start >= 0 else b""
        if len(block) == length:
            return block
    start = offset - directory.data_position
    if start >= 0 and start + length < len(directory.data):
        return directory.data[start : start + length]
    return None


def _set_places(
    writer: Writer, output: bytearray, places: list[int], size: int, fixup: Fixup
) -> bytes | None:
    """Set the offsets and the length in the private directory."""
    order = writer.byte_order
    found: set[int] = set()
    for index in range(get_integer(output, 0, 2, order)):
        entry = 2 + _ENTRY_SIZE * index
        tag_id = get_integer(output, entry, 2, order)
        if tag_id not in {_OFFSET_TAG, _LENGTH_TAG}:
            continue
        found.add(tag_id)
        number = get_integer(output, entry + 2, 2, order)
        if number != FORMAT_NUMBERS["int32u"]:
            writer.error(f"Unexpected format ({number}) for SR2SubIFD tag")
            return None
        position = entry + 8
        if tag_id == _LENGTH_TAG:
            output[position : position + 4] = integer(size, 4, order)
            continue
        if len(places) > 1:
            position = get_integer(output, position, 4, order)
        for number, place in enumerate(places):
            output[position : position + 4] = integer(place, 4, order)
            # one of them is enough to find the encrypted data later
            fixup.add(position, PointerKind(order, "" if number else "SR2SubIFDOffset"))
            position += 4
    if len(found) < 2:
        writer.error("Missing SR2SubIFD tag")
        return None
    return bytes(output)


def read_hidden_data(
    writer: Writer, file: FileData, position: int, size: int, image_end: int
) -> tuple[int, bytes] | None:
    """Return the data that only maker notes know of, and where it really is.

    Source: sub ReadHiddenData.
    """
    data = file[position : position + size] if position >= 0 else b""
    if len(data) == size and data.startswith(HIDDEN_DATA_START):
        return position, data
    found = re.search(
        re.escape(HIDDEN_DATA_START), file[image_end : image_end + HIDDEN_DATA_SCANNED]
    )
    position = image_end + found.start() if found is not None else 0
    data = file[position : position + size]
    if found is None or len(data) != size:
        writer.warn("Error reading HiddenData", 1)
        return None
    writer.warn("Fixed incorrect HiddenDataOffset", 1)
    return position, data
