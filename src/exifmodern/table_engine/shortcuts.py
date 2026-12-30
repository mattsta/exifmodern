"""Read Windows shortcuts and Internet shortcuts.

Source: ../exiftool/lib/Image/ExifTool/LNK.pm.
"""

from __future__ import annotations

lazy import re
lazy from dataclasses import replace

lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import (
    Directory,
    handle_tag,
    new_tag,
    process_directory,
)
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import (
    TagInfo,
    TagTable,
    name_from_id,
    new_tag_info,
    tag_table,
)
lazy from exifmodern.table_engine.values import FileData, Stream, get_integer

_PREFIX = "Image::ExifTool::LNK::"
_HEADER_SIZE = 0x4C
_HEADER = re.compile(rb".{4}\x01\x14\x02\0{5}\xc0\0{6}\x46", re.DOTALL)
_HAS_TARGET, _HAS_LINK_INFO, _FIRST_STRING, _IS_UNICODE = 0x01, 0x02, 0x04, 0x80
_STRINGS = (
    "Description",
    "RelativePath",
    "WorkingDirectory",
    "CommandLineArguments",
    "IconFileName",
)
_ARGUMENTS, _MAX_STRING = 3, 260
_UNKNOWN_BLOCK = str(0xA0000000)
# items whose ID says that they are like another one
_SIMILAR_ITEMS = {0x20: 0x2E, 0x21: 0x2F, 0x30: 0x31, 0x40: 0x40}


def read_lnk(session: Session, file: FileData, extension: str) -> bool:
    """Source: sub ProcessLNK."""
    head = file[0:_HEADER_SIZE]
    if len(head) < _HEADER_SIZE:
        return False
    if not _HEADER.match(head):
        # ExifTool takes any of these letters after the bracket
        if not re.match(rb"\[[InternetShortcut\][\r\n]", head):
            return False
        set_file_type(session, extension, "URL", "application/x-mswinurl")
        _read_url_file(session, file)
        return True
    size = get_integer(head, 0, 4, "II")
    head = file[0:size]
    if size < _HEADER_SIZE or len(head) < size:
        return False
    set_file_type(session, extension)
    session.byte_order = "II"
    table = tag_table(f"{_PREFIX}Main")
    process_directory(session, Directory(data=head, length=size, may_repeat=True), table)
    stream = Stream(file, size)
    flags = get_integer(head, 0x14, 4, "II")
    if _read_parts(session, table, stream, flags):
        _read_overlay(session, file, stream.position)
    return True


def _read_parts(session: Session, table: TagTable, stream: Stream, flags: int) -> bool:
    if flags & _HAS_TARGET:
        size = stream.read(2)
        if len(size) < 2:
            session.warn("Missing target ID list")
            return False
        data = stream.read(int.from_bytes(size, "little"))
        if len(data) < int.from_bytes(size, "little"):
            session.warn("Truncated target ID list")
        position = stream.position - len(data)
        handle_tag(session, table, str(0x10000), data=data, size=len(data), data_position=position)
    if flags & _HAS_LINK_INFO:
        head = stream.read(4)
        size_of_info = int.from_bytes(head, "little")
        if len(head) < 4 or size_of_info < 4:
            session.warn(f"{'Missing' if len(head) < 4 else 'Invalid'} link information")
            return False
        data = head + stream.read(size_of_info - 4)
        if len(data) < size_of_info:
            session.warn("Truncated link information")
            # ExifTool forgets the size field here
            size_of_info = len(data) - 4
        position = stream.position - size_of_info
        handle_tag(
            session, table, str(0x20000), data=data, size=size_of_info, data_position=position
        )
    for index, name in enumerate(_STRINGS):
        mask = _FIRST_STRING << index
        if flags & mask and not _read_string(session, table, stream, flags, index, name):
            return False
    _read_extra_blocks(session, table, stream)
    return True


def _read_string(
    session: Session, table: TagTable, stream: Stream, flags: int, index: int, name: str
) -> bool:
    is_unicode = bool(flags & _IS_UNICODE)
    head = stream.read(2)
    if len(head) < 2:
        session.warn(f"Invalid {name} string")
        return False
    size = int.from_bytes(head, "little")
    if not size:
        return True
    is_limited = index != _ARGUMENTS and size >= _MAX_STRING
    if is_limited and size > _MAX_STRING:
        size = _MAX_STRING
        session.warn("LNK string data overrun! Possible security issue")
    size = size * 2 if is_unicode else size
    position, data = stream.position, stream.read(size)
    if not data:
        session.warn(f"Truncated {name} string")
        return False
    if is_limited:
        size -= 2 if is_unicode else 1
        data = data[:size]
    text = data.decode("latin-1")
    value = decode_text(text, "UTF16", "II") if is_unicode else text
    tag = str(0x30000 | _FIRST_STRING << index)
    handle_tag(session, table, tag, value, data=data, size=size, data_position=position)
    return True


def _read_extra_blocks(session: Session, table: TagTable, stream: Stream) -> None:
    while len(head := stream.read(4)) == 4:
        size = int.from_bytes(head, "little")
        if size < 4:
            break
        data = head + stream.read(size - 4)
        if len(data) < size:
            session.warn("Truncated extra data")
            break
        if size <= 8:
            continue
        tag = str(get_integer(data, 4, 4, "II"))
        entries = table.tags(tag)
        if not entries or entries[0].sub_directory is None:
            entries = table.tags(_UNKNOWN_BLOCK)
        position = stream.position - size
        handle_tag(session, table, tag, data=data, data_position=position, info=entries[0])


def _read_overlay(session: Session, file: FileData, position: int) -> None:
    """Tell about data after the end, which malware may add."""
    size = len(file) - position
    if size <= 0:
        return
    if any(
        file[start : start + 0x10000].strip(b"\0") for start in range(position, len(file), 0x10000)
    ):
        session.warn(f"Unknown {size}-byte overlay at offset 0x{position:x}")
    else:
        session.warn(f"{size} bytes of null padding at end of file")


def _read_url_file(session: Session, file: FileData) -> None:
    """Source: sub ProcessINI, which only knows lines that end as on Windows, also the last one."""
    table = tag_table(f"{_PREFIX}INI")
    for line in re.split(r"\r?\n", file[0 : len(file)].decode("latin-1")):
        match = re.match(r"\s*(\w+)=([^\n]*)$", line, re.ASCII)
        if session.verbose is not None and (section := re.match(r"\[(.*?)\]", line)):
            session.verbose.say(f"{section[1]} section:")
        if line.startswith("[") or match is None:
            continue
        if not table.tags(match[1]):
            if session.verbose is not None:
                session.verbose.note(f"[adding {match[1]}]")
            new_tag(table, match[1], name_from_id(match[1]))
        handle_tag(session, table, match[1], match[2])


def process_item_ids(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read the parts of the target's path. Source: sub ProcessItemID."""
    data, position = directory.data[directory.start :], 0
    if session.verbose is not None:
        session.verbose.directory("ItemID", size=len(data))
    while True:
        if position + 2 > len(data):
            session.warn("Missing item ID list terminator")
            break
        size = get_integer(data, position, 2, "II")
        if not size:
            if more := len(data) - position - 2:
                session.warn(f"Unknown {more} bytes after item ID list")
            break
        if size < 4:
            session.warn("Invalid item ID entry size")
            break
        kind = get_integer(data, position + 2, 1, "II")
        if position + size > len(data):
            session.warn(f"Truncated item with ID 0x{kind:02x}")
            size = len(data) - position
        _read_item(session, directory, table, kind, data, position, size)
        position += size
    return True


def _read_item(
    session: Session,
    directory: Directory,
    table: TagTable,
    kind: int,
    data: bytes,
    position: int,
    size: int,
) -> None:
    if not table.tags(str(kind)):
        table.add(_item_entry(table, kind))
    end = position + size
    extension: int | None = None
    if found := re.search(rb".{5}\0\xef\xbe", data[position:end], re.DOTALL):
        if found.start() == get_integer(data, end - 2, 2, "II"):
            extension = position + found.start()
        else:
            session.warn("Unexpected 0xbeef extension offset")
    handle_tag(
        session,
        table,
        str(kind),
        data=data,
        start=position,
        size=(extension or end) - position,
        data_position=directory.address,
    )
    if session.verbose is not None and extension:
        length = end - extension
        session.verbose.note(f"- Tag 0x{kind:04x} Extension ({length} bytes)", above=1)
        session.verbose.dump(data, extension, length, position=directory.address)
    while extension and extension != end:
        if extension + 8 > end:
            session.warn("Garbage data in 0xbeef extension")
            return
        length = get_integer(data, extension, 2, "II")
        number = get_integer(data, extension + 4, 4, "II")
        if length < 8:
            session.warn("Bad 0xbeef extension length)")
            return
        if number >> 16 != 0xBEEF:
            session.warn("Invalid 0xbeef extension")
            return
        if extension + length > end:
            session.warn("Truncated 0xbeef extension")
            return
        if not table.tags(str(number)):
            info = new_tag(table, str(number), f"Unknown_beef{number & 0xFFFF:04x}")
            info.properties["Binary"] = "1"
        handle_tag(
            session,
            table,
            str(number),
            data=data,
            start=extension,
            size=length,
            data_position=directory.address,
        )
        extension += length + (length & 1)


def _item_entry(table: TagTable, kind: int) -> TagInfo:
    similar = _SIMILAR_ITEMS.get(kind & 0x71) or _SIMILAR_ITEMS.get(kind & 0x70)
    if similar is not None and (entries := table.tags(str(similar))):
        return replace(entries[0], tag_id=str(kind))
    info = new_tag_info(table, str(kind), f"Item_{kind:02x}")
    return replace(info, sub_directory={"TagTable": f"{_PREFIX}UnknownData"})


def _string_at(data: bytes, position: int, *, is_unicode: bool = False) -> str | None:
    """Return the bytes of a text, without the zero after it. Source: sub GetString."""
    if position >= len(data):
        return None
    if not is_unicode:
        return data[position:].partition(b"\0")[0].decode("latin-1")
    end = next(
        (at for at in range(position, len(data) - 1, 2) if data[at : at + 2] == b"\0\0"), len(data)
    )
    return data[position:end].decode("latin-1")


_TAGS_WITHOUT_BASE = frozenset({"NetName", "DeviceName"})


def process_link_info(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read where the target was. Source: sub ProcessLinkInfo."""
    data = directory.data[directory.start :]
    if len(data) < 0x24:
        return False
    place = directory.address
    if session.verbose is not None:
        session.verbose.directory("LinkInfo", size=len(data))

    def number(at: int) -> int:
        return get_integer(data, at, 4, "II")

    def store(tag: str, offset: int, base: int = 0, *, is_unicode: bool, extra: int = 0) -> None:
        text = _string_at(data, base + offset, is_unicode=is_unicode)
        if text is not None:
            value = decode_text(text, "UTF16", "II") if is_unicode else text
            # ExifTool does not add the base here, which only verbose output shows
            handle_tag(
                session,
                table,
                tag,
                value,
                data=data,
                start=offset if tag in _TAGS_WITHOUT_BASE else base + offset,
                size=len(value if extra else text) + extra,
                data_position=place,
            )

    def store_number(tag: str, start: int) -> None:
        handle_tag(session, table, tag, data=data, start=start, size=4, data_position=place)

    header_size, flags = number(4), number(8)
    has_unicode = header_size >= 0x24
    if flags & 0x01:
        volume = number(0x0C)
        if volume and volume + 0x20 <= len(data):
            store_number("DriveType", volume + 4)
            store_number("DriveSerialNumber", volume + 8)
            label = number(volume + 0x0C)
            is_wide = label == 0x14
            label = number(volume + 0x10) if is_wide else label
            store("VolumeLabel", label, volume, is_unicode=is_wide)
        store("LocalBasePath", number(0x1C if has_unicode else 0x10), is_unicode=has_unicode)
    if flags & 0x02:
        network = number(0x14)
        if network and network + 0x14 <= len(data):
            size = number(network)
            if network + size > len(data):
                return False
            name = number(network + 8)
            has_wide = name > 0x14
            is_wide = has_wide and size >= 0x18
            name = number(network + 0x14) if is_wide else name
            store("NetName", name, network, is_unicode=is_wide)
            network_flags = number(network + 4)
            if network_flags & 0x01:
                name = number(network + 0x0C)
                is_wide = has_wide and size >= 0x1C
                name = number(network + 0x18) if is_wide else name
                store("DeviceName", name, network, is_unicode=is_wide)
            if network_flags & 0x02:
                handle_tag(
                    session,
                    table,
                    "NetProviderType",
                    number(network + 0x10),
                    data=data,
                    start=network + 0x10,
                    size=4,
                    data_position=place,
                )
    if 0 < number(0x18) < len(data):
        store("CommonPathSuffix", number(0x18), is_unicode=False, extra=1)
    if has_unicode and 0 < number(0x20) < len(data):
        store("CommonPathSuffixUnicode", number(0x20), is_unicode=True, extra=1)
    return True


def process_link_target(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessURI."""
    data = directory.data[directory.start : directory.start + directory.length]
    if len(data) < 56:
        return False
    if session.verbose is not None:
        session.verbose.directory("URI", size=len(data))
    position = 56
    for _item in range(get_integer(data, 52, 4, "II")):
        if position + 8 > len(data):
            session.warn("Truncated URI extension")
            break
        tag, size = get_integer(data, position, 4, "II"), get_integer(data, position + 4, 4, "II")
        position += 8
        if position + size > len(data):
            session.warn("Truncated URI string")
            break
        if size:
            text = data[position : position + size].decode("latin-1")
            handle_tag(
                session,
                table,
                str(tag),
                decode_text(text, "UTF16", "II"),
                data=data,
                start=position,
                size=size,
                data_position=directory.address,
            )
        position += size
    return True
