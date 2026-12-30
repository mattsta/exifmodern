"""Read the tags of Leaf camera backs, which are packets with names inside a TIFF tag.

Source: ../exiftool/lib/Image/ExifTool/Leaf.pm.
"""

from __future__ import annotations

lazy import re

lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    VmValue,
)
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.directories import Directory, process_directory, sub_table
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import (
    PerlCode,
    TagInfo,
    TagTable,
    new_tag_info,
    tag_name,
)
lazy from exifmodern.table_engine.values import get_integer, read_value

_PREFIX = "Image::ExifTool::"
_HEADER_SIZE = 52
_PACKET = b"PKTS"
_PACKETS_INSIDE = b"PKTS\0\0\0\1"
_LETTER_AFTER_LINE = re.compile(r"_(.)")


def process_leaf(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read packets one after the other. Source: sub ProcessLeaf."""
    data, position = directory.data, directory.start
    end = position + directory.length
    if session.verbose is not None:
        session.verbose.directory("Leaf")
    is_leaf = False
    while position + _HEADER_SIZE <= end and data[position : position + 4] == _PACKET:
        is_leaf = True
        name = data[position + 8 : position + 48].partition(b"\0")[0].decode("latin-1")
        size = get_integer(data, position + 48, 4, session.byte_order)
        position += _HEADER_SIZE
        if position + size > end:
            session.warn("Truncated Leaf data")
            break
        if name not in {"", "0"}:
            _read_packet(session, directory, table, name, (position, size))
            position += size
        # one without a name is not skipped, so what it has is read as a packet, too
    if not is_leaf:
        session.warn("Bad format Leaf data")
    return is_leaf


def _read_packet(
    session: Session, directory: Directory, table: TagTable, tag: str, place: tuple[int, int]
) -> None:
    start, size = place
    data = directory.data[start : start + size]
    choice = session.choose(table, tag)
    info = choice if isinstance(choice, TagInfo) else None
    value: VmValue = data.decode("latin-1")
    if info is not None and (format_name := info.text("Format")):
        value, _rational = read_value(data, 0, format_name, None, size, session.byte_order)
    if info is None:
        info = _new_entry(session, table, tag, data)
    if session.verbose is not None:
        session.verbose.tag(
            tag,
            info,
            value,
            table=table,
            data=directory.data,
            start=start,
            size=size,
            position=directory.data_position,
        )
    if info is None:
        return
    if info.sub_directory is None:
        text = perl_string(value).replace("\n", " ").rstrip("\0")
        session.found(info, text)
        return
    inner = Directory(
        data=directory.data,
        start=start,
        length=size,
        data_position=directory.data_position,
        name="Leaf PKTS",
    )
    process_directory(session, inner, sub_table(info, table))


def _new_entry(session: Session, table: TagTable, tag: str, data: bytes) -> TagInfo | None:
    """Make an entry for a tag that the table does not have, unless it is of no interest."""
    is_main = table.name == f"{_PREFIX}Leaf::Main"
    name = tag_name(_LETTER_AFTER_LINE.sub(lambda match: match[1].upper(), tag))
    if data.startswith(_PACKETS_INSIDE):
        info = new_tag_info(table, tag, name)
        info.sub_directory = {"TagTable": f"{_PREFIX}Leaf::Unknown"}
    elif not is_main or session.unknown_level:
        limit = PerlCode("Image::ExifTool::LimitLongValues", "")
        # those in the main table tend to be binary
        info = new_tag_info(table, tag, name, unknown=int(is_main), print_conv=limit)
    else:
        return None
    if not table.tags(tag):
        table.add(info)
    return info
