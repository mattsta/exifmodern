"""Read the blocks that many formats contain: ICC profiles, IPTC and Photoshop resources.

Source: ../exiftool/lib/Image/ExifTool/ICC_Profile.pm, IPTC.pm and Photoshop.pm.
"""

from __future__ import annotations

lazy import hashlib
lazy import re
lazy import struct
lazy from dataclasses import replace

lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.binary_data import process_binary_data
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import (
    Directory,
    handle_tag,
    process_directory,
    sub_table,
)
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import (
    TagInfo,
    TagTable,
    make_description,
    new_tag_info,
    tag_name,
    tag_table,
)
lazy from exifmodern.table_engine.values import get_integer, read_value

_PREFIX = "Image::ExifTool::"

# --- ICC profiles -------------------------------------------------------------------------

_ICC_HEADER_LENGTH = 128
_ICC_FORMATS = {
    b"sf32": "fixed32s",
    b"uf32": "fixed32u",
    b"ui32": "int32u",
    b"ui64": "int64u",
    b"ui08": "int8u",
}


def process_icc_profile(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessICC_Profile."""
    data = directory.data[directory.start : directory.start + directory.length]
    if len(data) < 4:
        return False
    if directory.tag_info is None or directory.tag_info.name == "ICC_Profile":
        session.add_block("ICC_Profile", data)
    session.byte_order = "MM"
    declared = int.from_bytes(data[:4])
    if declared != len(data) or declared < _ICC_HEADER_LENGTH:
        session.warn(f"Bad length ICC_Profile (length {declared})")
        if declared < _ICC_HEADER_LENGTH or len(data) < declared:
            return False
    count = get_integer(data, _ICC_HEADER_LENGTH, 4, "MM")
    if not 1 <= count < 0x100 or count * 12 + 132 > len(data):
        session.warn(f"Bad ICC_Profile table ({count} entries)")
        return False
    if session.verbose is not None:
        session.verbose.directory("ICC_Profile", count, len(data))
        session.verbose.note("ProfileHeader (SubDirectory) -->")
    # ExifTool shows some positions from the start of the data that it has in memory
    shown_start = directory.start
    with session.numbered_groups("ICC", first=1):
        inside = replace(
            directory,
            data=data,
            start=0,
            data_position=directory.data_position + directory.start,
            fix_base=0,
            may_repeat=False,
        )
        header = replace(
            inside,
            length=_ICC_HEADER_LENGTH,
            data_position=shown_start,
            base=0,
            name="Header",
            may_repeat=True,
        )
        process_directory(session, header, tag_table(f"{_PREFIX}ICC_Profile::Header"))
        for index in range(count):
            tag, offset, size = struct.unpack_from(">4sII", data, 132 + index * 12)
            info = session.choose(table, tag.decode("latin-1"))
            if not isinstance(info, TagInfo):
                if not session.shows_unknown:
                    continue
                info = _unknown_icc_tag(table, tag)
            if offset + size > len(data):
                session.warn("Bad ICC_Profile table (truncated)")
                break
            _read_icc_tag(session, table, info, inside, offset, size, index, shown_start)
    return True


def _unknown_icc_tag(table: TagTable, tag: bytes) -> TagInfo:
    text = tag.decode("latin-1")
    printable = re.sub(r"[^-\w]", "", text, flags=re.ASCII)
    prefix = table.text("TAG_PREFIX") or "ICC_Profile"
    name = upper_first(printable)
    info = new_tag_info(table, text, f"{prefix}_{name}", unknown=1)
    info.properties["Description"] = f"{make_description(prefix)} {name}"
    return info


def _read_icc_tag(
    session: Session,
    table: TagTable,
    info: TagInfo,
    inside: Directory,
    offset: int,
    size: int,
    index: int,
    position: int,
) -> None:
    """Read an entry. Verbose output shows positions from ``position`` on, not in the file."""
    data = inside.data
    kind = data[offset : offset + 4] if size > 4 else b"err "
    is_text = kind == b"mluc" and info.sub_directory is None
    value = None
    if info.sub_directory is None and not is_text:
        value = _icc_value(data[offset : offset + size], kind)
    if session.verbose is not None and not is_text:
        session.verbose.tag(
            info.tag_id,
            info,
            value,
            table=table,
            data=data,
            start=offset,
            size=size,
            position=position,
            index=index,
            format_name=f"type '{kind.decode('latin-1')}'",
        )
    if info.sub_directory is not None:
        inner = replace(inside, start=offset, length=size, name=info.name, tag_info=info)
        wanted = re.fullmatch(r'\$type eq "(.+)"', info.sub_directory.get("Validate", ""))
        if wanted and wanted[1] != kind.decode("latin-1"):
            session.warn(f"Invalid ICC {info.name} data")
        else:
            reader = info.sub_directory.get("ProcessProc", "")
            process_directory(session, inner, sub_table(info, table), reader)
        return
    if is_text:
        _read_icc_text(session, table, info, data, offset, size, index, position)
        return
    if value is not None:
        session.found(info, value)
        return
    if info.value_conv is None:
        info = replace(info, value_conv=r"\$val")
    session.found(info, data[offset : offset + size].decode("latin-1"))


def _read_icc_text(
    session: Session,
    table: TagTable,
    info: TagInfo,
    profile: bytes,
    offset: int,
    size: int,
    index_of_tag: int,
    data_position: int,
) -> None:
    """Read text in several languages."""
    data = profile[offset : offset + size]
    if len(data) < 28:
        return
    count, record_length = struct.unpack_from(">II", data, 8)
    if record_length < 12:
        return
    for index in range(count):
        position = 16 + index * record_length
        if position + record_length > len(data):
            session.warn(f"Corrupted {info.name} data")
            return
        language, length, start = struct.unpack_from(">4sII", data, position)
        if start + length > len(data):
            session.warn(f"Corrupted {info.name} data")
            return
        text = decode_text(data[start : start + length].decode("latin-1"), "UTF16", "MM")
        entry = info
        if re.fullmatch(rb"[a-zA-Z]{4}", language):
            code = f"{language[:2].decode().lower()}-{language[2:].decode().upper()}"
            if code != "en-US":
                entry = info.in_language(code)
        handle_tag(
            session,
            table,
            info.tag_id,
            text,
            info=entry,
            data=profile,
            start=offset + start,
            size=length,
            data_position=data_position,
            index=index_of_tag,
            format_name="type 'mluc'",
        )


def _icc_value(data: bytes, kind: bytes) -> str | int | float | None:
    """Source: sub FormatICCTag."""
    size = len(data)
    if size < 8:
        return None
    if name := _ICC_FORMATS.get(kind):
        value, _rational = read_value(data, 8, name, None, size - 8, "MM")
        return value
    match kind:
        case b"clro" if size >= 12:
            count = get_integer(data, 8, 4, "MM")
            if size >= count + 12:
                return " ".join(map(str, struct.unpack_from(f"{count}b", data, 12)))
        case b"data" if size >= 12 and not get_integer(data, 8, 4, "MM"):
            return data[12:].decode("latin-1")
        case b"dtim" if size >= 20:
            year, month, day, hour, minute, second = struct.unpack_from(">6H", data, 8)
            return f"{year:04}:{month:02}:{day:02} {hour:02}:{minute:02}:{second:02}"
        case b"sig " if size >= 12:
            return data[8:12].decode("latin-1")
        case b"text":
            return data[8:].decode("latin-1")
        case b"desc" if size >= 12:
            length = get_integer(data, 8, 4, "MM")
            if size >= length + 12:
                return data[12 : 12 + length].partition(b"\0")[0].decode("latin-1")
        case b"XYZ ":
            parts = [
                perl_string(read_value(data, position, "fixed32s", 3, size - position, "MM")[0])
                for position in range(8, size - 11, 12)
            ]
            return ", ".join(parts)
        case _:
            pass
    return None


def process_icc_metadata(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read a dictionary of names and values. Source: sub ProcessMetadata."""
    data = directory.data[directory.start : directory.start + directory.length]
    if len(data) < 16 or not data.startswith(b"dict"):
        session.warn("Invalid ICC meta dictionary")
        return False
    count, size = struct.unpack_from(">II", data, 8)
    if session.verbose is not None:
        session.verbose.directory("Metadata", count)
    if size < 16:
        session.warn("Invalid ICC meta record size")
        return False
    first = 16 + size * count
    for index in range(count):
        entry = 16 + size * index
        if entry + size > len(data):
            session.warn("Truncated ICC meta dictionary")
            break
        name_start, name_length, start, length = struct.unpack_from(">4I", data, entry)
        if not name_start or not start:
            continue
        if min(name_start, start) < first or (
            max(name_start + name_length, start + length) > len(data)
        ):
            session.warn("Corrupted ICC meta dictionary")
            break
        tag, value = (
            decode_text(data[at : at + size_of].decode("latin-1"), "UTF16", "MM")
            for at, size_of in ((name_start, name_length), (start, length))
        )
        if table.tags(tag):
            handle_tag(session, table, tag, value)
            continue
        name = re.sub(r"\s+(.)", lambda match: match[1].upper(), upper_first(tag))
        name = re.sub(r"[^-\w]", "", name, flags=re.ASCII)
        if name:
            if session.verbose is not None:
                session.verbose.adding(table, tag)
            info = new_tag_info(table, tag, tag_name(name))
            table.add(info)
            handle_tag(session, table, tag, value, info=info)
    return True


# --- IPTC ---------------------------------------------------------------------------------

# those for which the Metadata Working Group says where metadata belong
_TYPES_WITH_RULES = frozenset({"JPEG", "TIFF", "PSD"})
_STANDARD_PHOTOSHOP_PATHS = frozenset({"JPEG-APP13-Photoshop", "TIFF-IFD0-Photoshop", "PSD"})
STANDARD_IPTC_PATHS = frozenset(
    {
        "JPEG-APP13-Photoshop-IPTC",
        "TIFF-IFD0-IPTC",
        "PSD-IPTC",
        "MIE-IPTC",
        "EPS-Photoshop-IPTC",
        "PS-Photoshop-IPTC",
        "EXV-APP13-Photoshop-IPTC",
    }
)
_TYPES_WITH_STANDARD_IPTC = frozenset(path.partition("-")[0] for path in STANDARD_IPTC_PATHS)


def process_iptc(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessIPTC."""
    data = directory.data[directory.start : directory.start + directory.length]
    if session.verbose is not None:
        session.verbose.directory("IPTC", 0, directory.length)
    if not table.name.endswith("IPTC::Main"):
        return _read_iptc(session, data, table, directory)
    is_standard = "-".join(session.path) in STANDARD_IPTC_PATHS
    # other types of files have no place where IPTC belongs
    is_allowed = is_standard or session.path[0] not in _TYPES_WITH_STANDARD_IPTC
    if is_allowed and not session.has_standard_iptc:
        session.has_standard_iptc = True
        if is_standard:
            digest = hashlib.md5(data, usedforsecurity=False).digest().decode("latin-1")
            session.add_extra_tag("CurrentIPTCDigest", digest)
        return _read_iptc(session, data, table, directory)
    if session.checks_places and session.text("FILE_TYPE") in _TYPES_WITH_RULES:
        if not session.is_in_place("IPTC", ()) and session.uses_mwg:
            return True
    with session.numbered_groups("IPTC", first=0), session.low_priority("IPTC"):
        return _read_iptc(session, data, table, directory)


def _read_iptc(session: Session, data: bytes, table: TagTable, directory: Directory) -> bool:
    """Read the records in the ``data`` of a directory."""
    data_position = directory.start + directory.data_position
    if len(data) >= 4 and data[0] != 0x1C and data[3] == 0x1C:
        session.warn("IPTC data was improperly byte-swapped")
        padded = data + bytes(-len(data) % 4)
        data = b"".join(padded[i : i + 4][::-1] for i in range(0, len(padded), 4))[: len(data)]
        # ExifTool counts from the start of the corrected data then
        data_position = directory.data_position
    session.add_block("IPTC", data)
    fallback = str(session.option("CharsetIPTC"))
    charset, position, found = fallback, 0, False
    record_table: TagTable | None = None
    last_record, record_name = -1, ""
    validation = session.validation
    seen: set[int] = set()
    while position + 5 <= len(data):
        marker, record, tag, length = struct.unpack_from(">BBBH", data, position)
        if marker != 0x1C:
            if marker or data[position:].strip(b"\0"):
                session.warn(f"Bad IPTC data tag (marker 0x{marker:x})")
            break
        position += 5
        if length & 0x8000:
            size = length & 0x7FFF
            if position + size > len(data) or size > 8:
                if session.verbose is not None:
                    entry = f"dataset {record}:{tag}, len {length}"
                    session.verbose.say(f"Invalid extended IPTC entry ({entry})")
                return False
            length = int.from_bytes(data[position : position + size])
            position += size
        if position + length > len(data):
            if session.verbose is not None:
                session.verbose.say(f"Invalid IPTC entry (dataset {record}:{tag}, len {length})")
            return False
        if record != last_record:
            if record < last_record:
                session.warn_if_validating(
                    "IPTC doesn't conform to spec: Records out of sequence", 1
                )
            entries = table.tags(str(record))
            if not entries:
                session.warn(f"Unrecognized IPTC record {record} (ignored)")
                position += length
                continue
            record_table = sub_table(entries[0], table)
            last_record, record_name = record, entries[0].name
            if session.verbose is not None:
                session.verbose.note(f"-- {record_name} record --")
        assert record_table is not None
        value = data[position : position + length]
        position += length
        info = _iptc_entry(session, record_table, tag)
        found = True
        if info is None:
            continue
        if validation is not None and not info.has("List") and not info.unknown:
            if id(info) in seen:
                session.warn(f"Multiple IPTC {info.name} tags")
            seen.add(id(info))
        if validation is not None and info.has("Format"):
            validation.check_iptc_length(info, length)
        shown, charset = _iptc_value(session, info, value, record, tag, charset)
        if session.verbose is not None:
            session.verbose.tag(
                str(tag),
                info,
                shown,
                data=data,
                start=position - length,
                size=length,
                position=data_position,
                extra=f", {record_name} record",
                format_name=_iptc_format(info, value),
            )
        session.found(info, shown)
    return found


def _iptc_entry(session: Session, table: TagTable, tag: int) -> TagInfo | None:
    if not table.tags(str(tag)):
        if not session.names_unknown:
            return None
        return new_tag_info(table, str(tag), f"{table.text('TAG_PREFIX')}_{tag}", unknown=1)
    choice = session.choose(table, str(tag))
    return choice if isinstance(choice, TagInfo) else None


def _iptc_format(info: TagInfo, data: bytes) -> str:
    """Return the format of a value. Without one, a few bytes that are no text are a number."""
    is_number = len(data) in {0, 1, 2, 4} and re.search(rb"[\0-\x08]", data) is not None
    return info.text("Format") or ("int" if is_number else "")


def _iptc_value(
    session: Session, info: TagInfo, data: bytes, record: int, tag: int, charset: str
) -> tuple[str | int, str]:
    """Return a value, and the character set of the text that follows."""
    name = _iptc_format(info, data)
    if name.startswith("int"):
        return (int.from_bytes(data) if len(data) <= 8 else data.decode("latin-1")), charset
    text = data.decode("latin-1")
    if name.startswith(("string", "digits")):
        if text.endswith("\0"):
            text = text.rstrip("\0")
            session.warn_if_validating(f"IPTC {info.name} improperly terminated", 1)
    if not name.startswith("string"):
        return text, charset
    if record == 1:
        if tag == 90:
            is_other = text.startswith("\x1b%")
            fallback = "bad" if is_other else str(session.option("CharsetIPTC"))
            charset = "UTF8" if text == "\x1b%G" else fallback
    elif charset != "UTF8" and record < 7 and not text.isascii():
        if charset == "bad":
            session.warn("Some IPTC characters not converted (unsupported CodedCharacterSet)")
            charset = "UTF8"
        elif re.search(r"[\x14\x15\x1b]", text):
            session.warn("Some IPTC characters not converted (ISO 2022 shifting not supported)")
        else:
            text = decode_text(text, charset, "MM")
    return text, charset


# --- Photoshop ----------------------------------------------------------------------------


def process_photoshop(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read image resource blocks. Source: sub ProcessPhotoshop."""
    if session.checks_places and session.text("FILE_TYPE") in _TYPES_WITH_RULES:
        if not session.is_in_place("Photoshop", _STANDARD_PHOTOSHOP_PATHS) and session.uses_mwg:
            return True
    is_main = session.file_type != "JPEG" or directory.parent == "APP13"
    if is_main:
        return _read_photoshop(session, directory, table)
    with session.low_priority("*"):
        return _read_photoshop(session, directory, table)


def _read_photoshop(session: Session, directory: Directory, table: TagTable) -> bool:
    data, position = directory.data, directory.start
    end = position + directory.length
    session.byte_order = "MM"
    found = False
    if session.verbose is not None:
        session.verbose.directory("Photoshop", 0, directory.length)
    while position + 8 < end:
        kind = data[position : position + 4]
        if kind == b"8BIM":
            entries = table
        elif kind in {b"PHUT", b"DCSR", b"AgHg", b"MeSa"}:
            entries = tag_table(f"{_PREFIX}Photoshop::Unknown")
        else:
            shown = re.sub(
                r"\W", lambda m: f"\\x{ord(m[0]):02x}", kind.decode("latin-1"), flags=re.ASCII
            )
            session.warn(f'Bad Photoshop IRB resource "{shown}"')
            break
        tag = str(get_integer(data, position + 4, 2, "MM"))
        name_length = data[position + 6]
        name = data[position + 7 : position + 7 + name_length].decode("latin-1")
        position += 7 + name_length + (not name_length & 1)
        if position + 4 > end:
            session.warn("Bad Photoshop resource block")
            break
        size = get_integer(data, position, 4, "MM")
        position += 4
        if size + position > end:
            session.warn(f"Bad Photoshop resource data size {size}")
            break
        found = True
        value: str | None = None
        info = session.choose(entries, tag)
        if isinstance(info, TagInfo) and info.text("SetResourceName") == "1" and "/#" not in name:
            value = f"{data[position : position + size].decode('latin-1')}/#{name}#/"
        handle_tag(
            session,
            entries,
            tag,
            value,
            data=data,
            start=position,
            size=size,
            base=directory.base,
            data_position=directory.data_position,
            extra=f', Name="{name}"' if name else "",
        )
        position += size + (size & 1)
    stored, current = (session.tags.get(name) for name in ("IPTCDigest", "CurrentIPTCDigest"))
    if stored is not None and current is not None and stored.raw != current.raw:
        session.warn("IPTCDigest is not current. XMP may be out of sync")
    return found


def process_channel_options(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessChannelOptions."""
    group = session.group1
    for index in range(directory.length // 13):
        session.set_group1(f"Channel{index}")
        channel = replace(directory, start=directory.start + index * 13, length=13)
        process_binary_data(session, channel, table)
    session.set_group1(group)
    return True
