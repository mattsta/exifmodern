"""Read the maker notes of Google's HDR+ software, which are encrypted and compressed.

Source: ../exiftool/lib/Image/ExifTool/Google.pm, subs ProcessHDRP and ProcessHDRPMakerNote.
"""

from __future__ import annotations

lazy import re
lazy import struct
lazy import zlib

lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
)
lazy from exifmodern.table_engine.directories import Directory, handle_tag
lazy from exifmodern.table_engine.protobuf import process_protobuf
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable, new_tag_info, tag_name, tag_table
lazy from exifmodern.table_engine.xmp import decode_base64

_KEY = 0x2515606B4A7791CD
_MULTIPLIER = 0x2545F4914F6CDD1D
_MASK = (1 << 64) - 1
_GZIP = 16 + zlib.MAX_WBITS
_MAX_SIZE = 0x10000000
# without a name or other fields, which the cameras do not write
_GZIP_HEADER_RE = re.compile(rb"\x1f\x8b\x08\0.{6}", re.DOTALL)


def _unpacked(packed: bytes) -> bytes | None:
    """Return the content of a gzip stream, or ``None`` if it has no end.

    Perl does not mind a wrong checksum at the end. Raises ``zlib.error``.
    """
    try:
        inflater = zlib.decompressobj(_GZIP)
        content = inflater.decompress(packed, _MAX_SIZE)
    except zlib.error:
        header = _GZIP_HEADER_RE.match(packed)
        if header is None:
            raise
        # without the header, nothing is checked
        inflater = zlib.decompressobj(-zlib.MAX_WBITS)
        content = inflater.decompress(packed[header.end() :], _MAX_SIZE)
    return content if inflater.eof or len(content) >= _MAX_SIZE else None


def process_hdrp(session: Session, directory: Directory, table: TagTable) -> bool:
    if session.fast_level > 1:
        return False
    data = directory.data[directory.start : directory.start + directory.length]
    info = directory.tag_info
    name = "" if info is None else info.name
    if not data.startswith((b"HDRP\2", b"HDRP\3")):
        if session.verbose is not None:
            session.verbose.directory(name, size=len(data))
            session.verbose.dump(data)
        data = decode_base64(data.decode("latin-1")).encode("latin-1", "replace")
        _show(session, f"Base64-decoded {name}", data)
    if not data.startswith((b"HDRP\2", b"HDRP\3")):
        session.warn("Unrecognized HDRP format")
        return False
    version, packed = data[4], _decrypt(data[5:])
    _show(session, f"Decrypted {name}", packed)
    try:
        content = _unpacked(packed)
        if content is None:
            session.warn("Error inflating stream: unexpected end of file")
            return True
    except zlib.error:
        session.warn("Error inflating stream: Inflation Error: data error")
        return False
    _show(session, f"Gunzipped {name}", content)
    if version == 3 or (info is not None and info.has("IsProtobuf")):
        inner = Directory(data=content, length=len(content), name=name)
        process_protobuf(session, inner, table)
    else:
        _read_text(session, content.decode("latin-1"))
    return True


def _show(session: Session, name: str, data: bytes) -> None:
    if session.verbose is not None and session.verbose.level > 2:
        session.verbose.directory(name, size=len(data))
        session.verbose.dump(data)


def _decrypt(data: bytes) -> bytes:
    padded = data.ljust(-(-len(data) // 8) * 8, b"\0")
    words = struct.unpack(f"<{len(padded) // 8}Q", padded)
    key = _KEY
    result = []
    for word in words:
        key ^= key >> 12
        key ^= key << 25 & _MASK
        key ^= key >> 27
        key = key * _MULTIPLIER & _MASK
        result.append(word ^ key)
    return struct.pack(f"<{len(words)}Q", *result)[: len(data)]


def _read_text(session: Session, text: str) -> None:
    """Read titles, each with the lines after it or with what follows the colon."""
    table = tag_table("Image::ExifTool::Google::HDRPMakerNote")
    title, position = "", 0
    for match in re.finditer(r"^ ?([A-Z].*)$", text, re.MULTILINE):
        if title:
            if match.start(1) <= position + 1:
                return
            _store(session, table, title, text[position + 1 : match.start(1)])
        title = match[1]
        if ":" not in title and not re.fullmatch(r"\w+", title, re.ASCII):
            handle_tag(session, table, "ProcessingNotes", title)
            title = ""
            continue
        position = match.end()
        if parts := re.search(r"( \(base64\))?: ?(.*)", title):
            title = title[: parts.start()]
            if parts[2] not in {"", "0"}:
                # what was in Base64 is binary data
                value = ScalarReferenceValue(decode_base64(parts[2])) if parts[1] else parts[2]
                _store(session, table, title, value)
                title = ""
    if title and position + 1 < len(text):
        _store(session, table, title, text[position + 1 :])


def _store(
    session: Session, table: TagTable, title: str, value: str | ScalarReferenceValue
) -> None:
    info = None
    if not table.tags(title):
        name = re.sub(r"([A-Z]) ([A-Z][ A-Z])", r"\1_\2", title)
        name = re.sub(r"([^A-Za-z])([a-z])", lambda match: match[1] + match[2].upper(), name)
        info = new_tag_info(table, title, tag_name(name))
        if session.verbose is not None:
            session.verbose.adding(table, title)
    handle_tag(session, table, title, value, info=info)
