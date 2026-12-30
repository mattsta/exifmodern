"""Write Nikon maker notes, parts of which are encrypted, and the edits of Nikon Capture.

Source: lib/Image/ExifTool/Nikon.pm and NikonCapture.pm.
"""

from __future__ import annotations

lazy import re
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer
lazy from exifmodern.table_engine.directories import sub_table
lazy from exifmodern.table_engine.nikon import (
    COUNT_KEY,
    SERIAL_KEY,
    SERIAL_NUMBER,
    SHUTTER_COUNT,
    decrypt,
    directory_lengths,
    find_keys,
    serial_key,
    tag_end,
)
lazy from exifmodern.table_engine.numbers import integer, write_value
lazy from exifmodern.table_engine.session import FieldValue, Session
lazy from exifmodern.table_engine.tables import TagInfo, TagTable
lazy from exifmodern.table_engine.values import get_integer, read_value
lazy from exifmodern.write_engine.binary_data import write_binary_data
lazy from exifmodern.write_engine.exif import write_exif
lazy from exifmodern.write_engine.maker_notes import named_order
lazy from exifmodern.write_engine.rules import WriteRule, table_rule, write_rule
lazy from exifmodern.write_engine.writer import OldDirectory, Writer

_NEW_SERIAL_KEY, _NEW_COUNT_KEY = "NewNikonSerialKey", "NewNikonCountKey"
_CAPTURE_ID = 0x7A86A940
# before the size of a block of Nikon Capture, and with it
_CAPTURE_PREFIX, _CAPTURE_HEADER = 18, 22


def write_nikon(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Find the old and the new serial number and shutter count first: they are the key.

    Source: sub ProcessNikon.
    """
    fields = writer.session.fields
    find_keys(writer.session, directory)
    serial = _new_text(writer, table, SERIAL_NUMBER)
    fields[_NEW_SERIAL_KEY] = None if serial is None else serial_key(writer.session, serial)
    fields[_NEW_COUNT_KEY] = _new_text(writer, table, SHUTTER_COUNT)
    try:
        return write_exif(writer, directory, table)
    finally:
        for name in (SERIAL_KEY, COUNT_KEY, _NEW_SERIAL_KEY, _NEW_COUNT_KEY):
            fields.pop(name, None)


def _new_text(writer: Writer, table: TagTable, tag_id: int) -> str | None:
    value = writer.new_value(table_rule(table).rules(str(tag_id))[0])
    return value if isinstance(value, str) else None


@dataclass(slots=True)
class _Decrypted:
    data: bytes
    # how much was encrypted
    length: int
    sub_lengths: dict[str, int] = field(default_factory=dict)


def write_nikon_encrypted(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Decrypt a block, write it, and encrypt it again. Source: sub ProcessNikonEncrypted."""
    session = writer.session
    serial, count = session.fields.get(SERIAL_KEY), session.fields.get(COUNT_KEY)
    if not _is_number(serial) or not _is_number(count):
        if serial is not None or count is not None:
            session.warn(f"Can't decrypt Nikon information ({_missing_key(serial, count)} key)")
        session.fields.pop(SERIAL_KEY, None)
        session.fields.pop(COUNT_KEY, None)
        # ExifTool means failure, but writes this number
        return b"0"
    old_keys = int(str(serial)), int(str(count))
    new_serial, new_count = (_new_key(session, name) for name in (_NEW_SERIAL_KEY, _NEW_COUNT_KEY))
    has_new_key = new_serial is not None or new_count is not None
    info = directory.tag_info
    details = (info.sub_directory if info is not None else None) or {}
    start = int(details.get("DecryptStart") or 0)
    offset = int(details["DirOffset"]) + start if "DirOffset" in details else 0
    session.byte_order = named_order(details.get("ByteOrder", ""), session.byte_order)
    decrypted = _decrypt(writer, directory, table, start, old_keys, needs_all=has_new_key)
    data, length = decrypted.data, decrypted.length
    changes = writer.changes
    inner = OldDirectory(
        data,
        offset,
        len(data) - offset,
        data_position=directory.data_position + directory.start,
        base=directory.base,
        name=directory.name,
        sub_lengths=decrypted.sub_lengths,
    )
    new = write_binary_data(writer, inner, table)
    if has_new_key:
        writer.changes += 1
    if changes == writer.changes:
        return None
    data = data[:offset] + (new or b"")
    new_keys = (
        old_keys[0] if new_serial is None else new_serial,
        old_keys[1] if new_count is None else new_count,
    )
    writer.say(2, f"    [recrypted {info.name if info is not None else ''}]", ends=False)
    return decrypt(data, start, *new_keys, length)


def _new_key(session: Session, name: str) -> int | None:
    """Return a key to encrypt with from now on. Perl takes 0 for none."""
    return to_integer(session.text(name)) or None


def _is_number(key: FieldValue) -> bool:
    return isinstance(key, str) and re.fullmatch(r"\d+", key, re.ASCII) is not None


def _missing_key(serial: FieldValue, count: FieldValue) -> str:
    if serial is None:
        return "no SerialNumber"
    if count is None:
        return "no ShutterCount"
    return "invalid ShutterCount" if _is_number(serial) else "invalid SerialNumber"


def _decrypt(
    writer: Writer,
    directory: OldDirectory,
    table: TagTable,
    start: int,
    keys: tuple[int, int],
    *,
    needs_all: bool,
) -> _Decrypted:
    """Decrypt what has known tags, or everything to encrypt it with another key.

    ExifTool saves time with this. It shows, because the end of some blocks is not encrypted.
    """
    data = directory.old_data
    longest = len(data) - start
    position = int(str(table.variables.get("NIKON_OFFSETS") or 0))
    if not position:
        end = None if needs_all else _known_end(directory.tag_info, table, start)
        length = 0 if end is None else end - start
        length = length if length and length < longest else longest
        return _Decrypted(decrypt(data, start, *keys, length), length)
    if position + 4 > len(data) or position < start:
        return _Decrypted(data, longest)
    # the number of offsets, then the offsets, and then the blocks that they lead to
    table_start = position + 4
    order = writer.byte_order
    whole = decrypt(data, start, *keys)
    table_end = table_start + 4 * get_integer(whole, position, 4, order)
    if table_end > len(data):
        return _Decrypted(whole[:table_start] + data[table_start:], longest)
    end = len(data) if needs_all else _end_of_known(writer, whole, table, table_start, table_end)
    lengths = directory_lengths(writer.session, whole, table)
    # ExifTool takes this end for a length when it encrypts
    length = end if end and end < longest else longest
    return _Decrypted(whole[:end] + data[end:], length, lengths)


def _end_of_known(
    writer: Writer, data: bytes, table: TagTable, table_start: int, table_end: int
) -> int:
    """Return where the last known block ends, in the order of the blocks."""
    order = writer.byte_order
    entries = range(table_start, table_end, 4)
    blocks = [(get_integer(data, entry, 4, order), entry) for entry in entries]
    blocks = sorted(block for block in blocks if block[0])
    end = 0
    for index, (_, entry) in enumerate(blocks):
        infos = table.tags(str(entry))
        if len(infos) > 1 or (infos and not infos[0].unknown):
            end = blocks[index + 1][0] if index + 1 < len(blocks) else len(data)
    return end if end >= table_end else len(data)


def _known_end(info: TagInfo | None, table: TagTable, start: int) -> int | None:
    """Return the end of the last known tag. Source: sub InitEncryptedSubdir."""
    details = (info.sub_directory if info is not None else None) or {}
    offset = 0
    ids = sorted(table.tag_ids, key=float)
    if "DirOffset" in details:
        offset = int(details["DirOffset"]) + start
    else:
        ids = [tag_id for tag_id in ids if float(tag_id) >= start]
    if not ids:
        return start
    end = tag_end(table, ids[-1])
    return None if end is None else end + offset


# --- Nikon Capture ---------------------------------------------------------------------------


def write_nikon_capture(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Write the edits of Nikon's own programs. Source: sub WriteNikonCapture."""
    if not writer.edited.keys() & {"MakerNotes", "IPTC"}:
        return None
    data, start, length = directory.data, directory.start, directory.length
    if length < _CAPTURE_HEADER:
        writer.warn("Short Nikon Capture Data", 1)
        return None
    writer.session.byte_order = "II"
    size = get_integer(data, start + _CAPTURE_PREFIX, 4, "II")
    # some programs count the header as well
    rest = length - size - _CAPTURE_PREFIX
    if get_integer(data, start, 4, "II") != _CAPTURE_ID or (rest < 0 and rest != -_CAPTURE_PREFIX):
        writer.warn("Unrecognized Nikon Capture Data header")
        return None
    padding = b""
    if rest > 0:
        length = size + _CAPTURE_PREFIX
        padding = data[start + length : start + length + rest]
    end = start + length
    position = start + _CAPTURE_HEADER
    output = bytearray()
    while position + _CAPTURE_HEADER < end:
        size = get_integer(data, position + _CAPTURE_PREFIX, 4, "II") - 4
        value = position + _CAPTURE_HEADER
        if size < 0 or value + size > end:
            break
        new = _capture_value(writer, table, data, position, size)
        if new is None:
            output += data[position : value + size]
        elif new:
            output += data[position : position + _CAPTURE_PREFIX]
            output += integer(len(new) + 4, 4, "II") + new
        position = value + size
    if position == end - 4:
        # some programs count four bytes too many
        output += data[position:end]
    elif position != end:
        writer.warn("Nikon Capture Data improperly terminated", 1)
        return None
    head = data[start : start + _CAPTURE_PREFIX]
    return head + integer(len(output) + 4, 4, "II") + output + padding


def _capture_value(
    writer: Writer, table: TagTable, data: bytes, position: int, size: int
) -> bytes | None:
    """Return the new value of a tag: none to leave it out, or ``None`` if it stays."""
    info = writer.session.choose(table, str(get_integer(data, position, 4, "II")))
    if not isinstance(info, TagInfo):
        return None
    start = position + _CAPTURE_HEADER
    if info.sub_directory is not None:
        return _write_capture_directory(writer, info, data, start, size)
    rule = write_rule(info)
    if not any(new.info.tag_id == info.tag_id for new in writer.rules_for(table)):
        return None
    name = info.text("Format") or rule.text("Writable")
    old, _ = read_value(data, start, name, 1, size, "II")
    if not writer.is_overwriting(writer.values.find(rule), old):
        return None
    value = _capture_bytes(writer, rule)
    if not value:
        writer.warn(f"Can't delete {info.name}")
        return None
    writer.changes += 1
    return value


def _capture_bytes(writer: Writer, rule: WriteRule) -> bytes | None:
    value = writer.new_value(rule)
    if not isinstance(value, str):
        return None
    return write_value(value, rule.text("Writable"), 0, "II")


def _write_capture_directory(
    writer: Writer, info: TagInfo, data: bytes, start: int, size: int
) -> bytes | None:
    options = writer.session.options
    known, lenient = "IgnoreMinorErrors" in options, options.get("IgnoreMinorErrors")
    if "IPTC" in info.name:
        # there is garbage after it
        options["IgnoreMinorErrors"] = 1
    try:
        return writer.write_directory(OldDirectory(data, start, size), sub_table(info, info.table))
    finally:
        if known:
            options["IgnoreMinorErrors"] = lenient
        else:
            options.pop("IgnoreMinorErrors", None)
