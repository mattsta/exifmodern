"""Read RealMedia and RealAudio files, and the text files that point to them.

Source: ../exiftool/lib/Image/ExifTool/Real.pm.
"""

from __future__ import annotations

lazy import re
lazy import struct
lazy from collections import Counter

lazy from exifmodern.table_engine.directories import (
    Directory,
    handle_tag,
    new_tag,
    process_directory,
)
lazy from exifmodern.table_engine.document_files import line_separator
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, tag_name, tag_table
lazy from exifmodern.table_engine.values import FORMAT_SIZES, FileData, Stream, read_value
lazy from exifmodern.table_engine.vendor_functions import bit_names

_PREFIX = "Image::ExifTool::Real::"
_PROPERTY_FORMATS = {0: "int32u", 2: "string"}
_METADATA_FORMATS = {
    1: "string",
    2: "string",
    3: "flag",
    4: "int32u",
    5: "undef",
    6: "string",
    7: "string",
    8: "string",
}
_METADATA_FLAGS = {"0": "Read Only", "1": "Private", "2": "Type Descriptor"}
_DATE = 7
_DATE_VALUE = r"""
    $val =~ /^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})/ ?
    sprintf("%.4d:%.2d:%.2d %.2d:%.2d:%.2d",$1,$2,$3,$4,$5,$6) :
    $val;
"""


def read_real(session: Session, file: FileData, extension: str) -> bool:
    """Source: sub ProcessReal."""
    head = file[0:8]
    if len(head) < 8:
        return False
    if head.startswith(b".RMF"):
        set_file_type(session, extension, "RM")
        session.byte_order = "MM"
        _read_media(session, file, int.from_bytes(head[4:]))
        return True
    if head.startswith(b".ra\xfd"):
        set_file_type(session, extension, "RA")
        session.byte_order = "MM"
        _read_audio(session, file, int.from_bytes(head[4:6]))
        return True
    if re.match(rb"pnm://|rtsp://|http://", head):
        return _read_links(session, file, extension)
    return False


def _read_links(session: Session, file: FileData, extension: str) -> bool:
    table = tag_table(f"{_PREFIX}Metafile")
    stream, separator = Stream(file), line_separator(file[0:256]) or b"\n"
    is_first = True
    while (line := stream.read_line(separator)) and len(line) <= 256:
        text = line.removesuffix(separator).decode("latin-1")
        if is_first:
            is_media = re.search(r"\.(ra|rm|rv|rmvb|smil)$", text, re.IGNORECASE)
            if text.startswith("http") and not is_media:
                return False
            set_file_type(session, extension, "RPM" if extension == "RPM" else "RAM")
            is_first = False
        handle_tag(session, table, "url" if re.match(r"[a-z]{3,4}://", text) else "txt", text)
    return True


def _read_audio(session: Session, file: FileData, version: int) -> None:
    data = file[8:520]
    info = session.choose(tag_table(f"{_PREFIX}Audio"), f".ra{version}")
    if session.verbose is not None and session.verbose.level > 2 and data:
        shown = info if isinstance(info, TagInfo) else None
        session.verbose.tag(f".ra{version}", shown, data=data, position=8)
    if not data:
        session.warn("Error reading audio header")
    elif isinstance(info, TagInfo) and info.sub_directory is not None:
        directory = Directory(data=data, length=len(data), data_position=8)
        process_directory(session, directory, tag_table(info.sub_directory["TagTable"]))
    else:
        session.warn("Unsupported RealAudio version")


def _read_media(session: Session, file: FileData, header_size: int) -> None:
    table = tag_table(f"{_PREFIX}Media")
    stream = Stream(file, header_size)
    counts: Counter[str] = Counter()
    mime_types: list[str] = []
    verbose = session.verbose
    while len(head := stream.read(10)) == 10:
        kind, size = head[:4], int.from_bytes(head[4:8])
        if kind == b"\0\0\0\0" or (kind == b"DATA" and verbose is None):
            break
        if verbose is not None:
            verbose.say(f"{kind.decode('latin-1')} chunk ({size} bytes):")
        if not 10 <= size < 0x80000000:
            session.warn("Bad chunk header")
            break
        tag = kind.decode("latin-1")
        info = session.choose(table, tag) if table.tags(tag) else None
        if not isinstance(info, TagInfo) or info.sub_directory is None:
            stream.position += size - 10
            continue
        position = stream.position
        data = stream.read(size - 10)
        if len(data) < size - 10:
            session.warn(f"Error reading {tag} chunk")
            break
        if verbose is not None and verbose.level > 2:
            verbose.tag(tag, info, data=data, position=position)
        counts[tag] += 1
        if counts[tag] > 1:
            session.set_group1(f"+{counts[tag]}")
        directory = Directory(data=data, length=len(data), data_position=position)
        process_directory(session, directory, tag_table(info.sub_directory["TagTable"]))
        session.set_group1("")
        if mime_type := session.text("RealStreamMime").partition("\0")[0]:
            session.fields.pop("RealStreamMime")
            if not mime_type.startswith("logical-"):
                mime_types.append(mime_type)
    if len(mime_types) == 1 and (tag_of_type := session.tags.get("MIMEType")) is not None:
        tag_of_type.raw = mime_types[0]
        if verbose is not None:
            verbose.say(f"  MIMEType = {mime_types[0]}")
    _read_footer(session, file)


def _read_footer(session: Session, file: FileData) -> None:
    end = len(file) - 140
    footer = file[end : end + 12] if end >= 0 else b""
    if not footer.startswith(b"RMJE"):
        return
    size = int.from_bytes(footer[8:])
    data = file[end - size : end] if size <= end else b""
    if data.startswith(b"RJMD"):
        directory = Directory(data=data, start=8, length=len(data) - 8, data_position=end - size)
        process_directory(session, directory, tag_table(f"{_PREFIX}Metadata"))
    else:
        session.warn("Bad metadata footer")
    old_tag = file[len(file) - 128 : len(file)]
    if old_tag.startswith(b"TAG"):
        if session.verbose is not None:
            session.verbose.say("ID3v1:")
        directory = Directory(data=old_tag, length=128, may_repeat=True)
        process_directory(session, directory, tag_table("Image::ExifTool::ID3::v1"))


def process_properties(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessRealProperties."""
    data, position = directory.data, directory.start
    end = position + directory.length
    verbose = session.verbose
    if verbose is not None:
        verbose.directory("RealProperties", size=directory.length)
    while position + 6 <= end:
        size, version = struct.unpack_from(">IH", data, position)
        if size < 6:
            break
        if version:
            position += size
            continue
        position += 7
        length = data[position - 1] if position <= end else 0
        tag = data[position : position + length].decode("latin-1")
        position += length
        if position + 6 > end:
            break
        kind, size = struct.unpack_from(">IH", data, position)
        position += 6
        if position + size > end:
            break
        format_name = _PROPERTY_FORMATS.get(kind, "undef")
        count = size // FORMAT_SIZES[format_name]
        value, _rational = read_value(data, position, format_name, count, end - position, "MM")
        if not table.tags(tag):
            name = re.sub(r"\s+", "", tag, flags=re.ASCII)
            if not re.fullmatch(r"\w+", name, re.ASCII):
                # ExifTool goes on at the value here
                continue
            new_tag(table, tag, tag_name(name))
        info = session.choose(table, tag)
        if isinstance(info, TagInfo):
            if verbose is not None:
                verbose.tag(
                    tag,
                    info,
                    value,
                    table=table,
                    data=data,
                    start=position,
                    size=size,
                    position=directory.data_position,
                    format_name=format_name,
                    count=count,
                )
            session.found(info, "" if value is None else value)
        position += size
    return True


def process_metadata(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessRealMeta."""
    end = directory.start + directory.length
    return _read_metadata(session, table, directory, directory.start, end, "", 0)


def _read_metadata(
    session: Session,
    table: TagTable,
    directory: Directory,
    position: int,
    end: int,
    prefix: str,
    depth: int,
) -> bool:
    if depth > 50:
        return False
    data, verbose = directory.data, session.verbose
    if verbose is not None:
        verbose.directory("RealMetadata", size=end - position)
    while position + 28 <= end:
        size, kind, flags, value_at, _properties_at, count, name_size = struct.unpack_from(
            ">7I", data, position
        )
        value_at += position
        names_end = position + 28 + name_size
        if size < 28 or position + size > end or names_end > end:
            break
        if value_at < names_end or value_at + 4 > end:
            break
        name = data[position + 28 : names_end].partition(b"\0")[0].decode("latin-1")
        tag = prefix + name
        length = int.from_bytes(data[value_at : value_at + 4])
        value_at += 4
        if value_at + length > end:
            break
        if not table.tags(tag):
            info = new_tag(table, tag, tag_name(re.sub(r"[^A-Za-z0-9]", "", tag)))
            if kind == _DATE:
                info.value_conv = _DATE_VALUE
                info.print_conv = "$self->ConvertDateTime($val)"
        format_name = _METADATA_FORMATS.get(kind) or ("undef" if verbose is not None else None)
        if length and format_name:
            if format_name == "flag":
                format_name = "int32u" if length == 4 else "int8u"
            number = length // FORMAT_SIZES[format_name]
            value, _rational = read_value(data, value_at, format_name, number, end - value_at, "MM")
            shown = f"type={kind}, flags={bit_names(str(flags), _METADATA_FLAGS, 32)}"
            handle_tag(
                session,
                table,
                tag,
                "" if value is None else value,
                data=data,
                start=value_at,
                size=length,
                data_position=directory.data_position,
                format_name=shown,
            )
        if count:
            start = value_at + length + count * 8
            inner = f"{tag}/" if tag else ""
            with session.directory(table.group(0)):
                _read_metadata(session, table, directory, start, position + size, inner, depth + 1)
        position += size
    if position != end:
        session.warn("Format error in Real Metadata")
    return position == end
