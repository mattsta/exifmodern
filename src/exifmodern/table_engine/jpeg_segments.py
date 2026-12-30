"""Directories with a layout of their own that cameras and programs write in JPEG segments.

The source of each reader is the sub of the same name in the ExifTool module that its table
belongs to.
"""

from __future__ import annotations

lazy import re
lazy import struct
lazy from bisect import bisect_right
lazy from collections.abc import Callable
lazy from dataclasses import replace

lazy from exifmodern.exiftool_compat.core import convert_unix_time
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
    VmScalar,
    VmValue,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.binary_data import process_binary_data
lazy from exifmodern.table_engine.directories import Directory, handle_tag, process_directory
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import (
    Lookup,
    TagInfo,
    TagTable,
    name_from_id,
    new_tag_info,
    tag_name,
    tag_table,
)
lazy from exifmodern.table_engine.values import (
    FORMAT_SIZES,
    ByteOrder,
    FileData,
    get_integer,
    read_value,
)

# a record with the image of a frame, and from which value of ExtractEmbedded on all are read
_FLIR_IMAGE, _WITH_ALL_IMAGES = 1, 2
_PRINTABLE_RE = re.compile(r"([\x20-\x7e]+)\0*")


def _content(directory: Directory) -> bytes:
    return directory.data[directory.start : directory.start + directory.length]


def found_named(
    session: Session,
    table: TagTable,
    tag_id: str,
    value: VmValue,
    *,
    is_silent: bool = False,
    prefix: str = "",
) -> None:
    """Store a tag by its ID, or under a name made from the ID if the table does not have it.

    Verbose output tells about such a name, unless this ``is_silent``.
    """
    if table.tags(tag_id):
        handle_tag(session, table, tag_id, value)
        return
    if session.verbose is not None and not is_silent:
        session.verbose.adding(table, tag_id)
    name = tag_name(re.sub(r"\s+(\w)", lambda match: match[1].upper(), tag_id, flags=re.ASCII))
    if not is_silent:
        name = name_from_id(tag_id)
    handle_tag(session, table, tag_id, value, info=new_tag_info(table, tag_id, prefix + name))


def process_ducky(session: Session, directory: Directory, table: TagTable) -> bool:
    """APP12.pm"""
    data, position = _content(directory), 0
    session.byte_order = "MM"
    if session.verbose is not None:
        session.verbose.directory("APP12 Ducky")
    place = directory.start + directory.data_position
    while position + 4 <= len(data):
        tag, length = struct.unpack_from(">HH", data, position)
        position += 4
        if position + length > len(data):
            session.warn("Invalid Ducky block length")
            break
        value = data[position : position + length].decode("latin-1")
        handle_tag(
            session,
            table,
            str(tag),
            value,
            data=data,
            start=position,
            size=length,
            data_position=place,
        )
        position += length
    return True


def process_jpeg_hdr(session: Session, directory: Directory, table: TagTable) -> bool:
    """JPEG.pm"""
    header, separator, image = _content(directory).partition(b"~\0")
    if not separator:
        session.warn("Unrecognized JPEG-HDR format")
        return False
    if session.verbose is not None:
        session.verbose.directory("APP11 JPEG-HDR", size=len(directory.data))
    for match in re.finditer(r"(\w+)=([^,\s]*)", header[7:].decode("latin-1"), re.ASCII):
        found_named(session, table, match[1], match[2], is_silent=True)
    handle_tag(session, table, "RatioImage", image.decode("latin-1"))
    return True


def process_ocad(session: Session, directory: Directory, table: TagTable) -> bool:
    """JPEG.pm"""
    text = _content(directory).decode("latin-1")
    if session.verbose is not None:
        session.verbose.directory("APP0 Ocad", size=len(directory.data))
    for match in re.finditer(r"\$(\w+):([^\0$]+)", text, re.ASCII):
        value = match[2].strip(" \t\n\r\f\v")
        found_named(session, table, match[1], value, is_silent=True, prefix="Ocad_")
    return True


def process_scalado(session: Session, directory: Directory, table: TagTable) -> bool:
    """Scalado.pm"""
    data, position = _content(directory), 0
    end = len(data)
    if session.verbose is not None:
        session.verbose.directory("APP4 SCALADO", size=end)
    session.byte_order = "MM"
    while position + 12 <= end and position < len(data):
        entry = data[position : position + 12].ljust(12, b"\0")
        tag, version, value = struct.unpack(">4sII", entry)
        name = tag.decode("latin-1")
        info = None
        if not table.tags(name) and session.unknown_level:
            plain = re.sub(r"[^-\w]", "", name, flags=re.ASCII)
            if not plain:
                break
            info = new_tag_info(table, name, f"Scalado_{plain}", unknown=1)
        handle_tag(
            session,
            table,
            name,
            data=data,
            start=position + 8,
            size=4,
            info=info,
            extra=f", ver {version}",
        )
        if tag == b"SPMO":
            end = end - value if version < 5 else value + 12
        position += 12
    return True


def process_mp_image_list(session: Session, directory: Directory, table: TagTable) -> bool:
    """MPF.pm"""
    suffix = session.group1_suffix
    for index in range(directory.length // 16):
        session.group1_suffix = str(index + 1)
        entry = replace(directory, start=directory.start + index * 16, length=16)
        process_binary_data(session, entry, table)
    session.group1_suffix = suffix
    return True


def process_dual_camera(session: Session, directory: Directory, table: TagTable) -> bool:
    """Qualcomm.pm"""
    if session.verbose is not None:
        session.verbose.directory("Qualcomm Dual Camera", size=directory.length)
    for line in _content(directory).decode("latin-1").split("\n")[:-1]:
        if match := re.match(r"(.*?)\s*=\s*(.*)", line):
            found_named(session, table, match[1], match[2])
    return True


def process_dji_info(session: Session, directory: Directory, table: TagTable) -> bool:
    """DJI.pm"""
    text, position = _content(directory).decode("latin-1"), 0
    if session.verbose is not None:
        session.verbose.directory("DJIInfo", size=len(text))
    pattern = re.compile(r"\[(.*?)\](?=(\[|$))", re.DOTALL)
    while match := pattern.match(text, position):
        position = match.end()
        tag, separator, value = match[1].partition(":")
        if separator:
            plain = _PRINTABLE_RE.fullmatch(value)
            found_named(session, table, tag, plain[1] if plain else ScalarReferenceValue(value))
    return True


def process_dji_settings(session: Session, directory: Directory, table: TagTable) -> bool:
    """DJI.pm"""
    if session.verbose is not None:
        session.verbose.directory(directory.name, size=len(directory.data))
    for item in directory.data.decode("latin-1").split(";"):
        parts = item.split("=")
        if len(parts) > 1:
            found_named(session, table, parts[0], parts[1])
    return True


# --- Ricoh ---------------------------------------------------------------------------------


def process_ricoh_rmeta(session: Session, directory: Directory, table: TagTable) -> bool:
    """Ricoh.pm"""
    data, verbose = directory.data[directory.start :], session.verbose
    if verbose is not None:
        verbose.directory("Ricoh RMETA")
    if len(data) < 20:
        session.warn("Truncated Ricoh RMETA data", 1)
        return False
    if data[:2] in {b"II", b"MM"}:
        session.byte_order = "II" if data.startswith(b"II") else "MM"
    elif data[:2] != b"\0\0":
        session.warn("Bad Ricoh RMETA data", 1)
        return False
    order = session.byte_order
    if get_integer(data, 4, 2, order):
        return _read_ricoh_extra(session, directory.data, data, table)
    position = get_integer(data, 8, 2, order)
    count = get_integer(data, position, 2, order)
    if count > 100:
        session.warn("Bad RMETA entry count")
        return False
    # where the sections are, for verbose output
    place = directory.start + directory.data_position
    text_position = number_position = 0
    names: list[str] = []
    texts: list[str] = []
    numbers: list[int] = []
    position += 10
    while position <= len(data) - 4:
        kind = get_integer(data, position, 2, order)
        size = get_integer(data, position + 2, 2, order)
        if not size:
            break
        position += 4
        size -= 2
        if size < 0 or position + size > len(data):
            session.warn("Corrupted Ricoh RMETA data", 1)
            break
        section = data[position : position + size]
        if verbose is not None:
            verbose.note(f"RMETA section type={kind} size={size}", above=2)
            verbose.dump(section, position=place + position)
        if kind == 1:
            names = section.decode("latin-1").split("\0", count)
        elif kind in {2, 18}:
            texts = section.decode("latin-1").split("\0", count)
            text_position = position
        elif kind == 3:
            if size < count * 2:
                session.warn("Truncated RMETA section 3")
            else:
                numbers = [get_integer(section, i * 2, 2, order) for i in range(count)]
                number_position = position
        elif kind != 16:
            session.warn(f"Unrecognized RMETA section (type {kind}, len {size})")
        position += size
    if names or texts:
        for index in range(count):
            name = names[index] if index < len(names) else ""
            text = texts[index] if index < len(texts) else ""
            if name or text:
                number: str | int = numbers[index] if index < len(numbers) else text
                info = _ricoh_entry(session, table, name, text, number)
                if verbose is not None:
                    source: bytes | None = data if text or number_position else None
                    verbose.tag(
                        name,
                        info,
                        number,
                        table=table,
                        data=source,
                        start=text_position if text else number_position + 2 * index,
                        size=None if source is None else len(text) or 2,
                        position=place,
                        format_name="" if source is None else "string" if text else "int16u",
                    )
                session.found(info, number)
            text_position += len(text) + 1
    return True


def _ricoh_entry(
    session: Session, table: TagTable, tag: str, text: str, number: str | int
) -> TagInfo:
    """Return the entry of a tag whose text the file gives next to its number."""
    choice = session.choose(table, tag)
    if isinstance(choice, TagInfo):
        info = choice
    else:
        name = re.sub(r"\b([a-z])", lambda match: match[1].upper(), tag, flags=re.ASCII)
        name = re.sub(r" (\w)", lambda match: match[1].upper(), name, flags=re.ASCII)
        info = new_tag_info(table, tag, tag_name(name or "RMETA_Unknown"))
    known = info.print_conv.entries if isinstance(info.print_conv, Lookup) else {}
    entries = {**known, perl_string(number): text or perl_string(number)}
    return replace(info, print_conv=Lookup(entries, None, None))


def _read_ricoh_extra(session: Session, whole: bytes, data: bytes, table: TagTable) -> bool:
    """Read a segment after the first one: bar codes or sound."""
    if re.match(rb".{20}BARCODE", whole, re.DOTALL):
        text = whole[20:].partition(b"\0")[0].decode("latin-1")
        text = re.sub(r"^BARCODE\w+,\d{2},", "", text, flags=re.ASCII)
        codes: list[VmScalar] = []
        while match := re.search(r"(\d+),", text):
            text = text[: match.start()] + text[match.end() :]
            length = int(match[1])
            if len(text) < length:
                break
            codes.append(text[:length])
            if len(text) <= length:
                break
            text = text[length + 1 :]
        if codes:
            handle_tag(session, table, "_barcode", codes)
        return True
    if re.match(rb".{18}ASCII", whole, re.DOTALL):
        return True
    length = get_integer(data, 12, 2, session.byte_order)
    if length + 14 > len(data):
        session.warn("Truncated Ricoh RMETA audio data", 1)
        return False
    sound = data[14 : 14 + length].decode("latin-1")
    previous = session.tags.get("SoundFile")
    if sound.startswith("RIFF"):
        handle_tag(session, table, "_audio", ScalarReferenceValue(sound))
    elif previous is not None and isinstance(previous.raw, ScalarReferenceValue):
        previous.raw = ScalarReferenceValue(perl_string(previous.raw.value) + sound)
    else:
        session.warn("Unknown Ricoh RMETA type", 1)
        return False
    return True


# --- GoPro ---------------------------------------------------------------------------------

_ROW_SEPARATOR = "\n"
_GOPRO_FORMATS = {
    "b": "int8s",
    "B": "int8u",
    "c": "string",
    "s": "int16s",
    "S": "int16u",
    "l": "int32s",
    "L": "int32u",
    "f": "float",
    "d": "double",
    "F": "undef",
    "G": "undef",
    "j": "int64s",
    "J": "int64u",
    "q": "fixed32s",
    "Q": "fixed64s",
    "U": "undef",
    "?": "undef",
}
_GOPRO_SIZES = {"F": 4, "G": 16, "U": 16}


def process_gopro(session: Session, directory: Directory, table: TagTable) -> bool:
    """GoPro.pm"""
    data, position, verbose = directory.data, directory.start, session.verbose
    end = position + directory.length
    # whatever order EXIF has
    session.byte_order = "MM"
    if verbose is not None:
        verbose.directory(directory.name or "GPMF", size=directory.length)
    group = session.group0
    if position:
        if directory.parent == "APP6":
            session.group0 = "APP6"
    elif not session.group1:
        session.group0 = "QuickTime"
    types = units = scale = None
    while position + 8 <= end:
        tag, code, length, count = struct.unpack_from(">4sBBH", data, position)
        name = tag.decode("latin-1")
        if re.search(r"[^-\w ]", name, re.ASCII):
            if tag != b"\0\0\0\0":
                session.warn("Unrecognized GoPro record")
            break
        size = length * count
        position += 8
        if position + size > end:
            session.warn("Truncated GoPro record")
            break
        start, position = position, position + ((size + 3) & ~3)
        if not size and verbose is None:
            continue
        value = _gopro_value(data, start, chr(code), length, count, types, session.byte_order)
        match name:
            case "TYPE":
                types = perl_string(value) if not isinstance(value, list) else None
            case "UNIT" | "SIUN":
                units = value
            case "SCAL":
                scale = value
            case _:
                pass
        if scale is not None and name != "SCAL" and position >= end:
            value = _scaled(value, scale)
        info = session.choose(table, name)
        if not table.tags(name) and session.shows_unknown:
            shown_name = _printable(name)
            info = new_tag_info(table, name, f"GoPro_{shown_name}", unknown=1)
            info.properties["Description"] = f"GoPro {shown_name}"
            if not code:
                info = replace(info, sub_directory={"TagTable": "Image::ExifTool::GoPro::GPMF"})
        if not isinstance(info, TagInfo):
            continue
        format_name = _GOPRO_FORMATS.get(chr(code), "undef")
        shown = chr(code) if code else "\\0"
        extra = f", type='{shown}' size={length} count={count}"
        if info.sub_directory is not None:
            handle_tag(
                session,
                table,
                name,
                _joined_rows(value) if info.raw_conv is not None else None,
                data=data,
                start=start,
                size=size,
                data_position=directory.data_position,
                base=directory.base,
                info=info,
                format_name=format_name,
                extra=extra,
            )
            continue
        if verbose is not None:
            verbose.tag(
                name,
                info,
                value,
                table=table,
                data=data,
                start=start,
                size=size,
                position=directory.address - directory.start,
                format_name=format_name,
                extra=extra,
            )
        key = session.found(info, value)
        if key is not None and info.has("AddUnits"):
            session.tags[key].units = units
    session.group0 = group
    return True


def system_time(session: Session, value: str) -> str:
    """Convert a time of the camera's clock. Source: sub ConvertSystemTime."""
    times = sorted(session.system_times, key=lambda pair: pair[0])
    if not times:
        return "<uncalibrated>"
    number = float(value)
    after = min(max(bisect_right(times, number, key=lambda pair: pair[0]), 1), len(times) - 1)
    (start, low), (end, high) = times[max(after - 1, 0)], times[after]
    if start != end:
        low += (high - low) * (number - start) / (end - start)
    whole, point, fraction = perl_string(low).partition(".")
    keeps_utc = session.has_option("KeepUTCTime")
    is_local = int(session.has_option("QuickTimeUTC"))
    return f"{convert_unix_time([int(whole), is_local], keeps_utc=keeps_utc)}{point}{fraction}"


def process_gopro_string(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read rows of numbers, whose tags are their positions.

    Each row after the first is a document inside the current one.
    """
    data = directory.data[directory.start : directory.start + directory.length]
    if session.verbose is not None:
        session.verbose.directory("GoPro structure")
    outer, rows = session.text("DOC_NUM"), 0
    for line in data.decode("latin-1").split(_ROW_SEPARATOR):
        index = 0
        for number in line.split():
            handle_tag(session, table, str(index), number)
            index += 1
            if not table.tags(str(index)):
                index, rows = 0, rows + 1
                session.fields["DOC_NUM"] = f"{outer}-{rows}"
        if index:
            rows += 1
            session.fields["DOC_NUM"] = f"{outer}-{rows}"
    if outer:
        session.fields["DOC_NUM"] = outer
    else:
        session.fields.pop("DOC_NUM", None)
    return True


def _printable(name: str) -> str:
    return re.sub(r"[^-\w]", lambda match: f"x{ord(match[0]):02x}", name, flags=re.ASCII)


def _joined_rows(value: VmValue) -> VmValue:
    if not isinstance(value, list):
        return value
    return _ROW_SEPARATOR.join(perl_string(item) for item in value)


def _gopro_value(
    data: bytes,
    start: int,
    code: str,
    length: int,
    count: int,
    types: str | None,
    order: ByteOrder,
) -> VmValue:
    name = _GOPRO_FORMATS.get(code, "undef")
    if code == "?" and types is not None:
        rows: list[VmScalar] = []
        for index in range(count):
            position, end = start + index * length, start + (index + 1) * length
            fields = []
            for part in types:
                inner = _GOPRO_FORMATS.get(part)
                size = _GOPRO_SIZES.get(part) or FORMAT_SIZES.get(inner or "", 0)
                if inner is None or not size or position + size > end:
                    break
                fields.append(perl_string(read_value(data, position, inner, None, size, order)[0]))
                position += size
            if fields:
                rows.append(" ".join(fields))
        return rows if len(rows) > 1 else rows[0] if rows else None
    if name in {"undef", "string"} and count > 1 and length > 1:
        pieces = [
            data[start + index * length : start + (index + 1) * length].decode("latin-1")
            for index in range(count)
        ]
        # Perl's "A" takes off spaces and nulls at the end, and "a" does not
        return [piece.rstrip(" \0\n\t\r") if name == "string" else piece for piece in pieces]
    return read_value(data, start, name, None, length * count, order)[0]


def _scaled(value: VmValue, scale: VmValue) -> VmValue:
    factors = [float(part) for part in perl_string(_one(scale)).split()]
    if not factors or not all(factors):
        return value
    rows: list[VmScalar] = []
    for item in value if isinstance(value, list) else [value]:
        try:
            numbers = [float(part) for part in perl_string(item).split()]
        except ValueError:
            return value
        rows.append(
            " ".join(perl_string(n / factors[i % len(factors)]) for i, n in enumerate(numbers))
        )
    return rows if len(rows) > 1 else rows[0] if rows else None


def _one(value: VmValue) -> VmScalar:
    return " ".join(map(perl_string, value)) if isinstance(value, list) else value


# --- FLIR ----------------------------------------------------------------------------------


def process_flir(session: Session, directory: Directory, table: TagTable) -> bool:
    """FLIR.pm"""
    data = directory.data[directory.start :]
    return _read_flir_frame(session, data, 0, table) is not None


def _read_flir_frame(
    session: Session, data: FileData, base: int, table: TagTable, group: str = ""
) -> int | None:
    """Read one frame, and return where the next one may be, or ``None`` if this one is bad.

    ``group`` is for the tags in it. ExifTool sets that when it starts with the records.
    """
    header = data[base : base + 0x40]
    if len(header) < 0x40 or not re.match(rb"[AF]FF\0", header):
        return None
    is_first = not session.text("DOC_NUM")
    for order in (session.byte_order, "MM" if session.byte_order == "II" else "II"):
        session.byte_order = order
        if 100 <= get_integer(header, 0x14, 4, order) < 200:
            break
    else:
        if is_first:
            session.warn(f"Unsupported FLIR {header[:3].decode()} version")
        return base + len(header) if is_first else None
    order = session.byte_order
    position, count = get_integer(header, 0x18, 4, order), get_integer(header, 0x1C, 4, order)
    end = base + position + count * 0x20
    entries = data[base + position : end]
    if len(entries) < count * 0x20:
        session.warn("Truncated FLIR FFF directory")
        return len(data) if is_first else None
    if group:
        session.group0 = group
    handle_tag(session, table, "_header", header.decode("latin-1"))
    if session.verbose is not None:
        session.verbose.enter()
        session.verbose.directory(header[:3].decode(), count)
    last = _read_flir_records(session, table, _FlirFrame(data, base, entries, order))
    if session.verbose is not None:
        session.verbose.leave()
    if group:
        session.group0 = ""
    # what comes next is after the last record that was read, if there was any
    return end if last == 0 else last


@dataclass(frozen=True, slots=True)
class _FlirFrame:
    data: FileData
    # where it starts in the data
    base: int
    entries: bytes
    order: ByteOrder


def _read_flir_records(session: Session, table: TagTable, frame: _FlirFrame) -> int | None:
    """Return where the last record ends, 0 without any, or ``None`` if one is cut off."""
    verbose, last, is_first = session.verbose, 0, not session.text("DOC_NUM")
    entries, order = frame.entries, frame.order
    embedded = to_integer(session.option("ExtractEmbedded") or 0)
    for start in range(0, len(entries), 0x20):
        session.byte_order = order
        kind = get_integer(entries, start, 2, order)
        if not kind:
            if verbose is not None:
                verbose.note(f"{start // 0x20}) FLIR Record 0x00 (empty)")
            continue
        offset = get_integer(entries, start + 0x0C, 4, order)
        size = get_integer(entries, start + 0x10, 4, order)
        if verbose is not None:
            place = f"offset 0x{offset:04x}, length 0x{size:04x}"
            verbose.note(f"{start // 0x20}) FLIR Record 0x{kind:02x}, {place}")
        begin = frame.base + offset
        last = begin + size
        if kind == _FLIR_IMAGE and not is_first and embedded < _WITH_ALL_IMAGES:
            continue
        record = frame.data[begin:last]
        if len(record) < size:
            if not is_first:
                return None
            session.warn("Invalid FLIR record")
            return len(frame.data)
        if table.tags(str(kind)):
            handle_tag(
                session,
                table,
                str(kind),
                data=record,
                start=0,
                size=size,
                data_position=offset,
                base=frame.base,
            )
        elif verbose is not None:
            verbose.dump(record, position=offset)
    return last


def read_flir_file(session: Session, file: FileData, extension: str) -> bool:
    """FLIR.pm, sub ProcessFLIR, for a file of its own, which may have many frames"""
    head = file[0:0x40]
    if len(head) < 0x40 or not re.match(rb"[AF]FF\0", head):
        return False
    kind = head[:3].decode()
    set_file_type(session, extension, "FLIR" if kind == "FFF" else "SEQ")
    table = tag_table(f"Image::ExifTool::FLIR::{kind}")
    position = _read_flir_frame(session, file, 0, table, "FLIR")
    if session.has_option("ExtractEmbedded"):
        begin = 0
        while position is not None and position > begin:
            begin = position
            with session.document_if_used():
                position = _read_flir_frame(session, file, position, table)
    return True


def read_flir_public_image(session: Session, file: FileData, extension: str) -> bool:
    """FLIR.pm, sub ProcessFPF"""
    head = file[0:892]
    if len(head) < 892 or not head.startswith(b"FPF Public Image Format\0"):
        return False
    session.byte_order = "II" if get_integer(head, 0x20, 4, "II") & 0xFFFF else "MM"
    set_file_type(session, extension)
    directory = Directory(data=head, length=len(head), parent="FPF")
    process_directory(session, directory, tag_table("Image::ExifTool::FLIR::FPF"))
    return True


def process_flir_measurements(session: Session, directory: Directory, table: TagTable) -> bool:
    """FLIR.pm"""
    data, end = directory.data, directory.start + directory.length
    position = directory.start + 12
    if position > end:
        return False
    if get_integer(data, directory.start, 2, session.byte_order) >= 0x100:
        session.byte_order = "MM" if session.byte_order == "II" else "II"
    order, number = session.byte_order, 1
    while position + 2 <= end:
        length = get_integer(data, position, 2, order)
        if length < 0x28 or position + length > end:
            break
        size = get_integer(data, position + 4, 2, order)
        if position + 0x24 + size > end:
            break
        if (verbose := session.verbose) is not None:
            verbose.directory(f"MeasInfo {number}", size=length)
            verbose.dump(data, position, length, position=directory.data_position)
        parts = {
            "Type": (10, 2, read_value(data, position + 10, "int16u", None, 2, order)[0]),
            "Params": (
                0x24,
                size,
                read_value(data, position + 0x24, "int16u", None, size, order)[0],
            ),
        }
        label = ""
        for offset in range(0x24 + size, length - 1, 2):
            character = get_integer(data, position + offset, 2, order)
            if not 0x20 <= character <= 0x7F:
                break
            label += chr(character)
        parts["Label"] = 0x24 + size, 2 * len(label), label
        for part, (offset, used, value) in parts.items():
            first = table.tags(f"Meas1{part}")
            name = f"Meas{number}{part}"
            entry = table.tags(name)
            info = entry[0] if entry else new_tag_info(table, name, name)
            if first and not entry:
                info = replace(info, print_conv=first[0].print_conv)
            count = "" if part == "Label" else f"int16u[{used // 2}]"
            handle_tag(
                session,
                table,
                name,
                value,
                info=info,
                data=data,
                start=position + offset,
                size=used,
                data_position=directory.data_position,
                format_name=count,
            )
        position += length
        number += 1
    return True


def process_flir_text(session: Session, directory: Directory, table: TagTable) -> bool:
    """FLIR.pm"""
    data = _content(directory)
    if len(data) < 12:
        return False
    if session.verbose is not None:
        session.verbose.directory("FLIR Text")
    text = data[12:].partition(b"\0")[0].decode("latin-1")
    if table.name.endswith("::ParamInfo"):
        if match := re.search(r"# (Generated) at (.*?)[\n\r]", text, re.DOTALL):
            handle_tag(session, table, match[1], match[2])
    pattern = r'.(\d+).(label|value|param) (unicode|text) "(.*)"'
    for match in re.finditer(pattern, text, re.ASCII):
        number, kind, encoding, value = match.groups()
        if encoding == "unicode":
            value = re.sub(r"\\([0-9a-fA-F]{4}|.)", _unescaped, value)
        found_named(session, table, f"{kind.capitalize()}{number}", value, is_silent=True)
    return True


def _unescaped(match: re.Match[str]) -> str:
    """FLIR.pm, sub UnescapeFLIR"""
    text = match[1]
    if len(text) == 4:
        return chr(int(text, 16)).encode("utf-8", "surrogatepass").decode("latin-1")
    return text


type SegmentReader = Callable[[Session, Directory, TagTable], bool]

# by the name of ExifTool's sub
SEGMENT_READERS: dict[str, SegmentReader] = {
    "APP12::ProcessDucky": process_ducky,
    "DJI::ProcessDJIInfo": process_dji_info,
    "DJI::ProcessSettings": process_dji_settings,
    "FLIR::ProcessFLIR": process_flir,
    "FLIR::ProcessFLIRText": process_flir_text,
    "FLIR::ProcessMeasInfo": process_flir_measurements,
    "GoPro::ProcessGoPro": process_gopro,
    "GoPro::ProcessString": process_gopro_string,
    "JPEG::ProcessJPEG_HDR": process_jpeg_hdr,
    "JPEG::ProcessOcad": process_ocad,
    "MPF::ProcessMPImageList": process_mp_image_list,
    "Qualcomm::ProcessDualCamera": process_dual_camera,
    "Ricoh::ProcessRicohRMETA": process_ricoh_rmeta,
    "Scalado::ProcessScalado": process_scalado,
}
