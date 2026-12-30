"""Read MIE data, a format of ExifTool's own, in files and in trailers.

Source: ../exiftool/lib/Image/ExifTool/MIE.pm, subs ProcessMIE, ProcessMIEGroup and
ReadMIEValue.
"""

from __future__ import annotations

lazy import re
lazy import zlib
lazy from collections import Counter
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    VmValue,
)
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import Directory, process_directory, sub_table
lazy from exifmodern.table_engine.file_types import modify_mime_type
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import (
    PerlCode,
    TagInfo,
    TagTable,
    new_tag_info,
    tag_name,
    tag_table,
)
lazy from exifmodern.table_engine.values import FORMAT_SIZES, FileData, get_integer, read_value

_PREFIX = "Image::ExifTool::MIE::"
FORMATS: dict[int, str] = {
    0x00: "undef",
    0x10: "MIE",
    0x18: "MIE",
    0x20: "string",
    0x28: "utf8",
    0x29: "utf16",
    0x2A: "utf32",
    0x30: "string_list",
    0x38: "utf8_list",
    0x39: "utf16_list",
    0x3A: "utf32_list",
    0x40: "int8u",
    0x41: "int16u",
    0x42: "int32u",
    0x43: "int64u",
    0x48: "int8s",
    0x49: "int16s",
    0x4A: "int32s",
    0x4B: "int64s",
    0x52: "rational32u",
    0x53: "rational64u",
    0x5A: "rational32s",
    0x5B: "rational64s",
    0x61: "fixed16u",
    0x62: "fixed32u",
    0x69: "fixed16s",
    0x6A: "fixed32s",
    0x72: "float",
    0x73: "double",
    0x80: "free",
}
COMPRESSED, LITTLE_ENDIAN = 0x04, 0x08
_MAX_DEPTH = 30


@dataclass(slots=True)
class MieStream:
    """A place in a file, or in a value that was compressed."""

    data: FileData
    position: int
    is_file: bool = True

    def read(self, size: int) -> bytes:
        piece = self.data[self.position : self.position + size]
        self.position += len(piece)
        return piece


@dataclass(slots=True)
class _State:
    groups: Counter[str] = field(default_factory=Counter)
    mime_type: str = ""
    # the group of the tags at the top
    first_group: str = ""


def read_mie(session: Session, data: FileData, start: int = 0, end: int | None = None) -> bool:
    """Read all documents of a file, or of a trailer up to ``end``."""
    stream, state, documents = MieStream(data, start), _State(), 0
    limit = len(data) if end is None else end

    def tell(problem: str) -> None:
        # the group has not ended for ExifTool
        session.set_group1(state.first_group)
        session.warn(problem)
        session.set_group1("")

    while stream.position < limit:
        header = stream.read(8)
        if len(header) < 8:
            if documents and header:
                tell("Truncated MIE element header")
            break
        match = re.match(rb"~([\x10\x18])\x04(.)0MIE", header, re.DOTALL)
        if match is None:
            if documents:
                kind = "Non-standard file-level MIE element" if header[:1] == b"~" else None
                tell(kind or "Invalid MIE file-level data")
            break
        session.byte_order = "MM" if match[1] == b"\x10" else "II"
        if match[2][0] > 252:
            stream.position += 1 << (256 - match[2][0])
        documents += 1
        # a group is no directory to ExifTool, and so it has no name
        with session.directory("", in_path=False):
            problem = _read_group(session, stream, tag_table(f"{_PREFIX}Main"), state, 0)
        if state.mime_type:
            modify_mime_type(session, state.mime_type)
        if problem:
            tell(problem)
            break
    return documents > 0


def _group_name(state: _State, table: TagTable) -> str:
    name, number = table.group(1), state.groups["MIE-Main"]
    if name == "MIE-Main":
        state.groups[name] += 1
        number += 1
        return f"MIE{number}-Main" if number > 1 else name
    if number > 1:
        name = name.replace("MIE-", f"MIE{number}-", 1)
    state.groups[name] += 1
    return f"{name}{state.groups[name]}" if state.groups[name] > 1 else name


def _read_group(
    session: Session,
    stream: MieStream,
    table: TagTable,
    state: _State,
    depth: int,
    *,
    was_compressed: bool = False,
) -> str:
    """Read a group, and return what is wrong with it."""
    if depth > _MAX_DEPTH:
        return "MIE groups are nested too deeply"
    outer, verbose = session.group1, session.verbose
    session.set_group1(_group_name(state, table))
    if verbose is not None:
        verbose.enter()
        verbose.directory(session.group1)
    if not depth:
        state.first_group = session.group1
    last_tag = ""
    try:
        while True:
            header = stream.read(4)
            if len(header) < 4:
                return "Unexpected end of file"
            if header[:1] != b"~":
                return "Invalid sync byte"
            code, tag_length, length = header[1], header[2], header[3]
            tag, units = stream.read(tag_length).decode("latin-1"), None
            if len(tag) < tag_length:
                return "Unexpected end of file"
            if tag:
                if tag < last_tag:
                    session.warn(f"MIE tag '{tag}' out of sequence")
                last_tag = tag
                if match := re.search(r"\((.*)\)$", tag):
                    tag, units = tag[: match.start()], match[1]
            if length > 252:
                size = 1 << (256 - length)
                data = stream.read(size)
                if len(data) < size:
                    return "Unexpected end of file"
                length = get_integer(data, 0, size, session.byte_order)
                if length > 0x7FFFFFFF:
                    return f"Can't read {tag} (DataLength > 2GB not yet supported)"
            if not tag_length:
                stream.position += length
                return ""
            if code == 0x80:
                stream.position += length
                if verbose is not None:
                    verbose.tag(tag, None, size=length)
                continue
            problem = _read_element(
                session,
                stream,
                table,
                state,
                depth,
                tag=tag,
                units=units,
                code=code,
                length=length,
                was_compressed=was_compressed,
            )
            if problem:
                return problem
    finally:
        session.set_group1(outer)
        if verbose is not None:
            verbose.leave()


def _read_element(
    session: Session,
    stream: MieStream,
    table: TagTable,
    state: _State,
    depth: int,
    *,
    tag: str,
    units: str | None,
    code: int,
    length: int,
    was_compressed: bool,
) -> str:
    info = _entry(session, table, tag)
    name = FORMATS.get(code & ~COMPRESSED, "undef")
    position = stream.position
    data = stream.read(length)
    if len(data) < length:
        return "Unexpected end of file"
    verbose = session.verbose
    # what has no tag is skipped, not uncompressed
    if code & COMPRESSED and (info is not None or name == "MIE"):
        if verbose is not None:
            verbose.note(f"[Tag '{tag}' {length} bytes compressed]")
        inflater = zlib.decompressobj()
        try:
            data = inflater.decompress(data)
        except zlib.error:
            data = b""
        if not inflater.eof:
            session.warn(f"Error inflating {tag}")
            return ""
        was_compressed = True
    if name == "MIE":
        details = None if info is None else info.sub_directory
        inner_table = tag_table(f"{_PREFIX}Unknown")
        if info is not None and details is not None:
            inner_table = sub_table(info, table)
        inner = MieStream(data, 0, is_file=False) if data else stream
        order = session.byte_order
        session.byte_order = "II" if code & LITTLE_ENDIAN else "MM"
        if verbose is not None:
            verbose.tag(tag, info, size=len(data), extra=f", byte order {order}")
        with session.directory("", in_path=False):
            session.byte_order = "II" if code & LITTLE_ENDIAN else "MM"
            problem = _read_group(
                session, inner, inner_table, state, depth + 1, was_compressed=was_compressed
            )
        session.byte_order = order
        return problem
    if info is None:
        if verbose is not None:
            verbose.tag(tag, None, size=length)
        return ""
    if info.sub_directory is not None:
        if verbose is not None:
            place = 0 if was_compressed else position
            verbose.tag(tag, info, data=data, position=place, format_name=name)
        _read_directory(
            session, info, table, data, None if was_compressed or not stream.is_file else position
        )
        return ""
    value, rational = _value(session, data, name)
    if value is None:
        session.warn(f"Error reading {tag} value")
        value = "<err>"
    if verbose is not None:
        is_text = name.startswith(("utf", "string", "undef"))
        shown, width = value, 0 if is_text else FORMAT_SIZES.get(name, 1)
        is_cut = width and len(data) % width
        if isinstance(value, list):
            shown = "\0".join(map(perl_string, value))
        verbose.tag(
            tag if units is None else f"{tag}({units})",
            info,
            shown,
            data=data,
            position=0 if was_compressed else position,
            format_name=f"{name}[{perl_string(len(data) / width)}]" if is_cut else name,
            count=0 if is_cut or not width else len(data) // width,
        )
    if tag in {"0Type", "2MIME"}:
        state.mime_type = perl_string(value) if not isinstance(value, list) else ""
    if units is not None:
        joined = " ".join(map(perl_string, value)) if isinstance(value, list) else value
        value = f"{perl_string(joined)}({units})"
    session.end_lists()
    key = session.found(info, value, rational=rational, format_name=name)
    session.keep_stored(key, data, 0, len(data))
    return ""


def _entry(session: Session, table: TagTable, tag: str) -> TagInfo | None:
    choice = session.choose(table, tag)
    if isinstance(choice, TagInfo):
        return choice
    if table.tags(tag):
        return None
    if match := re.fullmatch(r"(\w+)-([a-z]{2})_([A-Z]{2})", tag, re.ASCII):
        base = session.choose(table, match[1])
        if isinstance(base, TagInfo) and base.text("Writable") in {"", "string"}:
            code = f"{match[2]}_{match[3]}"
            return base.in_language(code)
    elif re.search(r"\W", tag, re.ASCII):
        session.warn("Invalid MIE tag name")
        return None
    limit = PerlCode("Image::ExifTool::LimitLongValues", "")
    return new_tag_info(table, tag, tag_name(tag), print_conv=limit)


def _read_directory(
    session: Session, info: TagInfo, table: TagTable, data: bytes, position: int | None
) -> None:
    group = session.group1
    session.set_group1("")
    session.forget_directories()
    details = info.sub_directory or {}
    directory = Directory(
        data=data,
        length=len(data),
        base=position or 0,
        name=info.name,
        parent="MIE",
        tag_name=info.name,
        tag_info=info,
        may_repeat=position is None,
    )
    order = session.byte_order
    process_directory(session, directory, sub_table(info, table), details.get("ProcessProc", ""))
    session.byte_order = order
    session.set_group1(group)


def _value(session: Session, data: bytes, name: str) -> tuple[VmValue, str | None]:
    """Source: sub ReadMIEValue."""
    if not name.startswith(("utf", "string")):
        return read_value(data, 0, name, None, len(data), session.byte_order)
    kind, separator, _list = name.partition("_")
    text = data.decode("latin-1")
    if kind in {"utf16", "utf32"}:
        charset = "UTF16" if kind == "utf16" else "UCS4"
        parts = _split_wide(data, 2 if kind == "utf16" else 4)
        order = session.byte_order
        items = [decode_text(part.decode("latin-1"), charset, order) for part in parts]
    else:
        items = text.split("\0")
        if kind == "utf8":
            items = [decode_text(item, "UTF8", "MM") for item in items]
    if not separator:
        return items[0], None
    while items and not items[-1]:
        items.pop()
    return list(items), None


def _split_wide(data: bytes, width: int) -> list[bytes]:
    parts, start = [], 0
    for position in range(0, len(data) - width + 1, width):
        if data[position : position + width] == bytes(width):
            parts.append(data[start:position])
            start = position + width
    return [*parts, data[start:]]
