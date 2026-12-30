"""Read what macOS keeps beside a file: resource forks, and "._" files with attributes.

Each reader names its source, a sub in a module of ../exiftool/lib/Image/ExifTool.
"""

from __future__ import annotations

lazy import re

lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
    VmScalar,
    VmValue,
)
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import Directory, handle_tag, new_tag
lazy from exifmodern.table_engine.file_types import override_file_type, set_file_type
lazy from exifmodern.table_engine.fonts import read_outline_font
lazy from exifmodern.table_engine.plist import plist_value, read_binary_plist
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable, tag_table
lazy from exifmodern.table_engine.values import FileData, get_integer

_PREFIX = "Image::ExifTool::"
_MAX_SIZE = 100000000


# --- resource forks -------------------------------------------------------------------------------


def read_resources(session: Session, file: FileData, extension: str) -> bool:
    """Source: RSRC.pm, sub ProcessRSRC."""
    resources = _resource_map(file)
    if resources is None:
        return False
    if "IN_RESOURCE" not in session.fields:
        set_file_type(session, extension, "RSRC")
    _read_types(session, file, *resources)
    return True


def process_resources(session: Session, directory: Directory, _table: TagTable) -> bool:
    """Read a resource fork inside another file. Source: RSRC.pm, sub ProcessRSRC."""
    data = directory.data[directory.start : directory.start + directory.length]
    resources = _resource_map(data)
    if resources is None:
        return False
    _read_types(session, data, *resources)
    return True


def _resource_map(file: FileData) -> tuple[bytes, int] | None:
    """Return the map of the resources, and where their data starts."""
    head = file[0:30]
    if len(head) < 30:
        return None
    data_at, map_at, data_size, map_size = (get_integer(head, at, 4, "MM") for at in (0, 4, 8, 12))
    if min(data_at, map_at) < 0x10 or map_size < 30:
        return None
    if max(data_at + data_size, map_at + map_size) > len(file):
        return None
    if data_at < map_at < data_at + data_size or map_at < data_at < map_at + map_size:
        return None
    entries = file[map_at : map_at + map_size]
    types_at, names_at = get_integer(entries, 24, 2, "MM"), get_integer(entries, 26, 2, "MM")
    return None if types_at < 28 or names_at < 30 else (entries, data_at)


def _read_types(session: Session, file: FileData, entries: bytes, data_at: int) -> None:
    session.byte_order = "MM"
    types_at, map_size = get_integer(entries, 24, 2, "MM"), len(entries)
    types = (get_integer(entries, 28, 2, "MM") + 1) & 0xFFFF
    # names follow the map in the file, so ExifTool looks for them there
    names_at = get_integer(entries, 26, 2, "MM") + int.from_bytes(file[4:8])
    if session.verbose is not None:
        session.verbose.directory("RSRC", types)
    for index in range(types):
        entry = types_at + 2 + 8 * index
        if entry + 8 > map_size:
            break
        kind = entries[entry : entry + 4].decode("latin-1")
        first = types_at + get_integer(entries, entry + 6, 2, "MM")
        for number in range(get_integer(entries, entry + 4, 2, "MM") + 1):
            reference = first + 12 * number
            if reference + 12 > map_size:
                break
            resource = get_integer(entries, reference, 2, "MM")
            position = get_integer(entries, reference + 5, 3, "MM") + data_at
            name_at = names_at + get_integer(entries, reference + 2, 2, "MM")
            _read_resource(session, file, kind, resource, position, name_at)


def _read_resource(
    session: Session, file: FileData, kind: str, resource: int, position: int, name_at: int
) -> None:
    table = tag_table(f"{_PREFIX}RSRC::Main")
    tag = kind if table.tags(kind) else f"{kind}_0x{resource:04x}"
    verbose = session.verbose
    if not table.tags(tag) and verbose is None:
        return
    size = file[position : position + 4]
    length = int.from_bytes(size)
    data = file[position + 4 : position + 4 + length] if length < _MAX_SIZE else b""
    if len(size) < 4 or len(data) < length:
        session.warn(f"Error reading {kind} resource")
        return
    if verbose is not None:
        name = file[name_at + 1 : name_at + 1 + (file[name_at : name_at + 1] or b"\0")[0]]
        place = f"offset 0x{position:04x}, {length} bytes, name='{name.decode('latin-1')}'"
        verbose.say(f"{kind} resource ID 0x{resource:04x} ({place}):")
        verbose.dump(data)
    if not table.tags(tag):
        return
    if kind == "sfnt":
        if not read_outline_font(session, data, "", 0):
            session.warn("Unrecognized sfnt resource format")
        _call_it_a_font(session)
    elif kind == "8BIM":
        photoshop = tag_table(f"{_PREFIX}Photoshop::Main")
        handle_tag(
            session,
            photoshop,
            str(resource),
            data=data,
            start=0,
            size=length,
            data_position=position + 4,
        )
    else:
        if kind == "POST":
            _call_it_a_font(session)
        value = _resource_value(kind, data)
        if value is not None:
            handle_tag(session, table, tag, value)


def _call_it_a_font(session: Session) -> None:
    if not session.text("DOC_NUM"):
        override_file_type(session, "DFONT")


def _resource_value(kind: str, data: bytes) -> VmValue:
    """Return the value of a resource, or ``None`` for one that has none."""
    text = data.decode("latin-1")
    if kind == "vers":
        start = 7 + data[6] if len(data) > 8 else len(data)
        if start >= len(data) or start + 1 + data[start] > len(data):
            return None
        return decode_text(text[start + 1 : start + 1 + data[start]], "MacRoman", "MM")
    if kind == "STR " and len(data) > 1:
        return text[1 : data[0] + 1] if len(data) > data[0] else None
    if kind == "usro" and len(data) > 4:
        length = int.from_bytes(data[:4])
        return text[4 : 4 + length].partition("\0")[0] if len(data) >= length + 4 else None
    if kind == "STR#" and len(data) > 2:
        count, position = int.from_bytes(data[:2]), 2
        if count & 0xF000:
            return None
        items: list[VmScalar] = []
        while len(items) < count and position < len(data):
            end = position + 1 + data[position]
            if end > len(data):
                break
            items.append(text[position + 1 : end])
            position = end
        return items
    if kind == "POST":
        return text[2:]
    return text if kind == "TEXT" else None


# --- attributes in "._" files ---------------------------------------------------------------------

_SIDECAR = re.compile(rb"\0\x05\x16\x07\0(.)\0\0Mac OS X        ", re.DOTALL)


def read_sidecar(session: Session, file: FileData, extension: str) -> bool:
    """Source: MacOS.pm, sub ProcessMacOS."""
    head = file[0:26]
    match = _SIDECAR.match(head)
    if match is None or len(head) < 26:
        return False
    set_file_type(session, extension, usual=extension or None)
    if match[1] != b"\2":
        session.warn(f"Unsupported file version {match[1][0]}")
        return True
    session.byte_order = "MM"
    table, count = tag_table(f"{_PREFIX}MacOS::Main"), get_integer(head, 0x18, 2, "MM")
    if session.verbose is not None:
        session.verbose.directory("MacOS", count)
    entries = file[26 : 26 + count * 12]
    if len(entries) < count * 12:
        session.warn("Truncated header")
        return True
    for start in range(0, len(entries), 12):
        tag, position, size = (get_integer(entries, start + at, 4, "MM") for at in (0, 4, 8))
        if size > _MAX_SIZE:
            session.warn("Record size too large")
            break
        data = file[position : position + size]
        if len(data) < size:
            session.warn("Truncated record")
            break
        handle_tag(session, table, str(tag), data=data, data_position=position, index=start // 12)
    return True


def process_attributes(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: MacOS.pm, sub ProcessATTR."""
    data = directory.data
    if len(data) < 70 or data[34:38] != b"ATTR":
        session.warn("Invalid ATTR header")
        return False
    position, count = 70, get_integer(data, 66, 4, "MM")
    if session.verbose is not None:
        session.verbose.directory("ATTR", count)
    for _entry in range(count):
        if position + 12 > len(data):
            session.warn("Truncated ATTR entry")
            break
        start = get_integer(data, position, 4, "MM") - directory.data_position
        size, length = get_integer(data, position + 4, 4, "MM"), data[position + 10]
        if position + 11 + length > len(data):
            session.warn("Truncated ATTR name")
            break
        # by a mistake, ExifTool takes a negative position from the end of the data
        if not -len(data) <= start <= len(data):
            session.warn("Invalid ATTR offset")
            break
        name = data[position + 11 : position + 11 + length].rstrip(b"\0").decode("latin-1")
        if name.startswith("com.apple.metadata:kMDLabel_"):
            name = "com.apple.metadata:kMDLabel"
        if start + size > len(data):
            session.warn("Truncated ATTR value")
            break
        value = _attribute_value(session, table, name, data[start:][:size])
        if value is not None:
            handle_tag(
                session,
                table,
                name,
                value,
                data=data,
                start=start,
                size=size,
                data_position=directory.data_position,
            )
        position += (11 + length + 3) & ~3
    return True


def store_attribute(session: Session, name: str, data: bytes) -> None:
    """Store an attribute that the file system gives. Source: MacOS.pm, sub ExtractXAttrTags."""
    table = tag_table(f"{_PREFIX}MacOS::XAttr")
    if name.startswith("com.apple.metadata:kMDLabel_"):
        name = "com.apple.metadata:kMDLabel"
    value = _attribute_value(session, table, name, data)
    if value is not None:
        handle_tag(session, table, name, value)


def _attribute_value(session: Session, table: TagTable, tag: str, data: bytes) -> VmValue:
    """Source: MacOS.pm, sub ReadXAttrValue."""
    if not table.tags(tag):
        name = re.sub(r"^com\.apple\.(metadata:_?k|metadata:(com_)?)?", "", tag)
        name = re.sub(r"[.:_]([a-z])", lambda match: match[1].upper(), name)
        if session.verbose is not None:
            session.verbose.say(f"  [adding {tag}]")
        # the first character can be one that is not allowed in names
        name = re.sub(r"[^-\w]", "", upper_first(name), flags=re.ASCII)
        info = new_tag(table, tag, f"XAttr{name}")
        if tag.endswith("Date"):
            info.properties["Groups"] = {"2": "Time"}
    value: VmValue = data.decode("latin-1")
    if data.startswith(b"bplist0"):
        content = read_binary_plist(session, data, table)
        if content is None:
            session.warn(f"Error decoding {table.tags(tag)[0].name}")
        if content is None or isinstance(content, dict):
            return None
        value = plist_value(content)
    if isinstance(value, str) and ("\0" in value or len(value) > 200):
        return ScalarReferenceValue(value)
    return value
