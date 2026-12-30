"""Read files that are XMP, or other XML: SVG, INX, KML, GPX and Apple property lists.

Source: ../exiftool/lib/Image/ExifTool/XMP.pm, sub ProcessXMP, for a whole file, and PLIST.pm,
subs ProcessPLIST and FoundTag.
"""

from __future__ import annotations

lazy import re

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.directories import Directory
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.plist import found_xml_property, read_binary_plist
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.structured_data import store_json
lazy from exifmodern.table_engine.tables import TagTable, modules_loaded_with, tag_table
lazy from exifmodern.table_engine.validation import start_xmp_check
lazy from exifmodern.table_engine.values import FileData
lazy from exifmodern.table_engine.xmp import (
    AdjustElement,
    FoundProperty,
    XmlReader,
    decode_packet,
    without_extra_encoding,
)

_MAX_SIZE = 0x10000000
_PACKET_RE = re.compile(rb"<\?xpacket begin=|<x(mp)?:x[ma]pmeta")
_START_RE = re.compile(
    rb"(\xfe\xff|\xff\xfe|\xef\xbb\xbf)?(<\?xml|<rdf:RDF|<x(?:mp)?:x[ma]pmeta|<svg\b)"
)
_DOUBLE_ENCODED_RE = re.compile(rb"(\xfe\xff|\xff\xfe|\xef\xbb\xbf)<\?xpacket begin=")
_COMMENT_RE = re.compile(rb"\s*<!--.*?-->\s+", re.DOTALL)
_INX_PACKET_RE = re.compile(
    rb'<!\[CDATA\[(<\?xpacket begin.*?<\?xpacket end="[rw]"\?>)\]\]>', re.DOTALL
)


@dataclass(frozen=True, slots=True)
class _Kind:
    # of the file, or empty for XMP
    file_type: str = ""
    mime_type: str = ""
    is_svg: bool = False
    # whether the option Validate checks it, which it does not for other XML
    is_checked: bool = True


def _kind_of(start: bytes) -> _Kind | None:
    """Tell what the beginning of a file is, or return ``None`` if it is no XML."""
    text = start.replace(b"\0", b"")
    while comment := _COMMENT_RE.match(text):
        text = text[comment.end() :]
    if _PACKET_RE.match(text.lstrip()) or _DOUBLE_ENCODED_RE.match(text):
        return _Kind()
    match = _START_RE.match(text)
    if match is None:
        return None
    if match[2] == b"<svg":
        return _Kind("SVG", is_svg=True)
    if match[2] != b"<?xml":
        return _Kind()
    if match[1] in {None, b"\xef\xbb\xbf"} and re.match(rb"[^\n\r]*[\n\r]+<\?aid ", text):
        return _Kind("INX", is_checked=False)
    text = text[:256]
    if re.search(rb"<x(mp)?:x[ma]pmeta", text):
        return _Kind()
    if doctype := re.search(rb"<!DOCTYPE\s+(\w+)", text):
        return {
            b"svg": _Kind("SVG", is_svg=True, is_checked=False),
            b"plist": _Kind("PLIST", is_checked=False),
            b"REDXIF": _Kind("RMD", "application/xml", is_checked=False),
            b"fcpxml": _Kind("XML", is_checked=False),
        }.get(doctype[1])
    if re.search(rb"<svg[\s>]", text):
        return _Kind("SVG", is_svg=True, is_checked=False)
    if b"<rdf:RDF" in text:
        return _Kind(is_checked=False)
    return _Kind("PLIST" if re.search(rb"<plist[\s>]", text) else "XML", is_checked=False)


def read_xmp_file(session: Session, file: FileData, extension: str) -> bool:
    return read_xml_file(session, file, extension)


def read_xml_file(
    session: Session,
    file: FileData,
    extension: str,
    *,
    table: TagTable | None = None,
    found: FoundProperty | None = None,
    adjust: AdjustElement | None = None,
) -> bool:
    """Read XML with its usual table, or with the table and functions of a format of its own."""
    kind = _kind_of(file[0:4096])
    if kind is None:
        return False
    file_type = kind.file_type
    if (file_type, extension) in {("PLIST", "MODD"), ("XML", "COS")}:
        file_type = extension
    set_file_type(session, extension, file_type, kind.mime_type)
    data = file[0 : min(len(file), _MAX_SIZE)]
    if kind.file_type == "INX":
        packet = _INX_PACKET_RE.search(data)
        if packet is None:
            if b"<![CDATA[<?xpacket begin" in data:
                session.warn("Missing xpacket end")
            return True
        data = packet[1]
    is_plist = kind.file_type == "PLIST"
    if table is None:
        table = tag_table(f"Image::ExifTool::{'PLIST' if is_plist else 'XMP'}::Main")
    data = without_extra_encoding(session, data, is_file=True)
    if session.text("FileType") == "XMP" and session.extract_block("XMP", data):
        return True
    text = decode_packet(session, data, table, is_svg=kind.is_svg, is_file=True)
    if found is None and is_plist:
        found = found_xml_property
    session.modules |= modules_loaded_with(table.name)
    # a file has no name for its only directory
    with session.directory("", in_path=False):
        reader = XmlReader(session, table, is_svg=kind.is_svg, found=found, adjust=adjust)
        if session.validation is not None and kind.is_checked:
            reader.check = start_xmp_check(session)
        return bool(reader.read(text))


def read_plist_file(session: Session, file: FileData, extension: str) -> bool:
    """Read a property list in its binary form, or in JSON. ``read_xmp_file`` reads XML."""
    start = file[0:64]
    size = min(len(file), _MAX_SIZE)
    if start.startswith(b"bplist0"):
        set_file_type(session, extension, "PLIST", "application/x-plist")
        table = tag_table("Image::ExifTool::PLIST::Main")
        session.set_group1("PLIST")
        session.byte_order = "MM"
        if read_binary_plist(session, file[0:size], table) is None:
            session.add_extra_tag("Error", "Error reading binary PLIST file")
        session.set_group1("")
        return True
    if start.startswith(b'{"'):
        return read_json_file(session, file, extension)
    if start.startswith(b"<") or b"<\0?" in start:
        return read_xml_file(session, file, extension, found=found_xml_property)
    if extension == "PLIST" and start.startswith(b"\xfe\xff\0"):
        session.add_extra_tag("Error", "Old PLIST format currently not supported")
        return True
    return False


def read_json_file(session: Session, file: FileData, extension: str) -> bool:
    size = min(len(file), _MAX_SIZE)
    directory = Directory(data=file[0:size], length=size, name="JSON")
    # the type comes first among the tags, but only valid data has one
    probe = Session(file_type="JSON", tiff_type="", file=b"")
    table = tag_table("Image::ExifTool::JSON::Main")
    if not store_json(probe, directory, table):
        return False
    set_file_type(session, extension, "JSON")
    with session.directory("JSON", in_path=False):
        store_json(session, directory, table)
    return True
