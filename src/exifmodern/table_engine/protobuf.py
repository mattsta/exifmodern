"""Read protocol buffers, whose tags are numbers such as 9-36-1.

Source: ../exiftool/lib/Image/ExifTool/Protobuf.pm.
"""

from __future__ import annotations

lazy import re
lazy import struct

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    VmValue,
)
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.directories import Directory, handle_tag
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, new_tag_info, tag_name
lazy from exifmodern.table_engine.values import read_value

_LARGEST = (1 << 64) - 1
# a number from here on stands for a negative one
_SMALLEST_NEGATIVE = 0xFFFFFFFF00000000
_INTEGER_FORMATS = frozenset({"signed", "unsigned"})
_MAX_DIGITS = 34
_MAX_DEPTH = 50
_INTEGER, _DOUBLE, _BYTES, _GROUP_START, _GROUP_END, _FLOAT = range(6)


@dataclass(slots=True)
class _Records:
    data: bytes
    position: int = 0

    def integer(self) -> int | None:
        value = 0
        for digit in range(_MAX_DIGITS):
            if self.position >= len(self.data):
                return None
            byte = self.data[self.position]
            self.position += 1
            value |= (byte & 0x7F) << 7 * digit
            if not byte & 0x80:
                return value
        return None

    def _bytes(self, size: int) -> bytes | None:
        if self.position + size > len(self.data):
            return None
        self.position += size
        return self.data[self.position - size : self.position]

    def next(self) -> tuple[int, int, int | bytes] | None:
        """Return the number, the type and the contents of the next record."""
        head = self.integer()
        if head is None:
            return None
        number, kind = head >> 3, head & 7
        content: int | bytes | None = None
        match kind:
            case 0:
                content = self.integer()
            case 1:
                content = self._bytes(8)
            case 2:
                content = self._bytes(self.integer() or 0)
            case 3 | 4:
                content = b""
            case 5:
                content = self._bytes(4)
        return None if content is None else (number, kind, content)


def _is_protobuf(data: bytes) -> bool:
    records = _Records(data)
    while records.next() is not None:
        if records.position == len(data):
            return True
    return False


def process_protobuf(session: Session, directory: Directory, table: TagTable) -> bool:
    end = directory.start + directory.length
    session.protobuf_prefixes.setdefault(directory.name, "")
    session.byte_order = "II"
    position = _read_records(
        session,
        table,
        directory.name,
        directory.data,
        directory.start,
        end,
        directory.address - directory.start,
    )
    if position != end:
        session.warn("Truncated protobuf data")
    return True


def _read_records(
    session: Session,
    table: TagTable,
    name: str,
    data: bytes,
    start: int,
    end: int,
    data_position: int,
    prefix: str = "",
    depth: int = 0,
) -> int:
    """Read records, and return where they end. ``data`` is at ``data_position`` in the file."""
    records, verbose = _Records(data, start), session.verbose
    if verbose is not None:
        verbose.directory("Protobuf", size=end - start)
    while records.position < end:
        record_start = records.position
        record = records.next()
        if record is None:
            session.warn("Protobuf format error")
            break
        number, kind, content = record
        if isinstance(content, bytes) and kind == _BYTES and content.endswith(b".proto"):
            protocol = content.decode("latin-1")
            session.protobuf_prefixes[name] = f"{protocol[:-6]}_"
            handle_tag(session, table, "Protocol", protocol)
        tag = f"{session.protobuf_prefixes[name]}{prefix}{number}"
        entries = table.tags(tag)
        info = entries[0] if entries else _unknown_tag(table, tag)
        if kind != _BYTES and info.unknown and not session.shows_unknown:
            continue
        if isinstance(content, bytes) and kind == _BYTES and info.unknown:
            key = (table.name, tag)
            if session.protobuf_tags.get(key):
                session.protobuf_tags[key] = _is_protobuf(content)
            elif (
                key not in session.protobuf_tags
                and re.search(rb"[^\x20-\x7e]", content)
                and _is_protobuf(content)
            ):
                session.protobuf_tags[key] = True
            if session.protobuf_tags.get(key):
                place = data_position + records.position - len(content)
                if verbose is not None:
                    shown = f"{table.text('TAG_PREFIX')}_" if table.text("TAG_PREFIX") else ""
                    size = f"({len(content)} bytes)"
                    verbose.note(f"{shown or 'Protobuf '}{tag} {size} -->", above=1)
                    verbose.dump(content, position=place)
                    verbose.enter()
                if depth < _MAX_DEPTH:
                    _read_records(
                        session,
                        table,
                        name,
                        content,
                        0,
                        len(content),
                        place,
                        f"{prefix}{number}-",
                        depth + 1,
                    )
                if verbose is not None:
                    verbose.leave()
                continue
            if not session.shows_unknown:
                continue
        # a number starts after its tag, which ExifTool takes for one byte
        content_start = record_start + 1
        if isinstance(content, bytes):
            content_start = records.position - len(content)
        source = _Source(data, content_start, records.position - content_start, data_position)
        _store(session, table, info, kind, content, source)
    return records.position


def _unknown_tag(table: TagTable, tag: str) -> TagInfo:
    prefix = table.text("TAG_PREFIX")
    return new_tag_info(table, tag, tag_name(f"{prefix}_{tag}" if prefix else tag), unknown=1)


@dataclass(frozen=True, slots=True)
class _Source:
    """Where a value is in the data around it, and where these are in the file."""

    data: bytes
    start: int
    size: int
    data_position: int


def _store(
    session: Session,
    table: TagTable,
    info: TagInfo,
    kind: int,
    content: int | bytes,
    source: _Source,
) -> None:
    name = info.text("Format")
    extra = f", type={kind}"
    if info.sub_directory is not None and isinstance(content, bytes):
        handle_tag(
            session,
            table,
            info.tag_id,
            data=content,
            start=0,
            size=len(content),
            info=info,
            format_name=name,
            extra=extra,
            data_position=source.start + source.data_position,
        )
        return
    value: VmValue
    if isinstance(content, int):
        value = _integer(content, name) if name else _described_integer(content)
    elif name == "rational" and kind == _BYTES:
        parts = _Records(content)
        numerator, denominator = parts.integer(), parts.integer()
        value = numerator / denominator if numerator is not None and denominator else "err"
    elif name:
        # the format of an integer does not suit the other types
        name = "undef" if name in _INTEGER_FORMATS else name
        value, _rational = read_value(content, 0, name, None, len(content), "II")
    elif kind == _DOUBLE:
        value = f"0x{content.hex()} (double {perl_string(struct.unpack('<d', content)[0])})"
    elif kind == _FLOAT:
        value = _described_float(content)
    elif kind == _BYTES:
        value = _described_bytes(content)
    else:
        value = content.decode("latin-1")
    if value is not None:
        handle_tag(
            session,
            table,
            info.tag_id,
            value,
            info=info,
            data=source.data,
            start=source.start,
            size=source.size,
            data_position=source.data_position,
            format_name=name,
            extra=extra,
        )


def _signed(value: int) -> int | float:
    if value > _LARGEST:
        return float(-(value // 2) - 1 if value & 1 else value // 2)
    return -(value >> 1) - 1 if value & 1 else value >> 1


def _integer(value: int, name: str) -> int | float:
    if name == "signed":
        return _signed(value)
    if name == "int64s" and value >= _SMALLEST_NEGATIVE:
        return value - _SMALLEST_NEGATIVE - 0x100000000
    return value


def _described_integer(value: int) -> str:
    if value >= _SMALLEST_NEGATIVE:
        # Perl has fewer digits for those above 64 bits
        number = value if value <= _LARGEST else float(value)
        signed = perl_string(number - _SMALLEST_NEGATIVE - 0x100000000)
        return f"{perl_string(number)} (0x{min(value, _LARGEST):x}, int64s {signed})"
    return f"{value} (0x{value:x}, signed {perl_string(_signed(value))})"


def _described_float(content: bytes) -> str:
    unsigned, signed, number = (struct.unpack(code, content)[0] for code in ("<I", "<i", "<f"))
    shown = f", int32s {signed}" if content[3] & 0x80 else ""
    return f"0x{content.hex()} (int32u {unsigned}{shown}, float {perl_string(number)})"


def _described_bytes(content: bytes) -> str:
    if not re.search(rb"[^\r\n\t\x20-\x7e]", content):
        text = content.decode("latin-1")
    elif len(content) % 4:
        text = f"0x{content.hex()}"
    else:
        text = f"0x{content.hex(' ', -4)}"
    # it can also be two numbers
    parts = _Records(content)
    numerator = parts.integer()
    denominator = None if numerator is None else parts.integer()
    if denominator and parts.position == len(content):
        text += f" (rational {numerator}/{denominator})"
    return text
