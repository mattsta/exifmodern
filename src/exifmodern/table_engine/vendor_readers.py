"""Read the smaller maker note formats of many makes.

Each function is a port of the ExifTool subroutine that its docstring names, relative to
../exiftool/lib/Image/ExifTool.
"""

from __future__ import annotations

lazy import re
lazy from dataclasses import replace

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
    VmValue,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.binary_data import process_binary_data
lazy from exifmodern.table_engine.directories import (
    Directory,
    handle_tag,
    new_tag,
    process_directory,
)
lazy from exifmodern.table_engine.exif_directory import process_exif
lazy from exifmodern.table_engine.exif_page import shown_text
lazy from exifmodern.table_engine.file_page import FilePage
lazy from exifmodern.table_engine.html_dump import SAME_TIP, DumpFlag
lazy from exifmodern.table_engine.session import Choice, Session
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, new_tag_info, tag_table
lazy from exifmodern.table_engine.values import (
    FORMAT_SIZES,
    ByteOrder,
    RawValue,
    get_integer,
    read_value,
)

_ORDERS: dict[bytes, ByteOrder] = {b"II": "II", b"MM": "MM"}
_QUALCOMM_FORMATS = (
    *("int8u", "int8s", "int16u", "int16s", "int32u", "int32s", "float", "double"),
)
_MAX_PHASE_ONE_COUNT = 100_000
_DISTORTION_SIZE = 32
_SAMSUNG_META_VERSION = 3
PHASE_ONE_FORMATS = {1: "string", 2: "int16s", 4: "int32s"}


def _content(directory: Directory) -> bytes:
    return directory.data[directory.start : directory.start + directory.length]


def _with_integer(data: bytes, offset: int, value: int, order: ByteOrder) -> bytes:
    """Return ``data`` with a 2-byte integer replaced."""
    changed = value.to_bytes(2, "little" if order == "II" else "big")
    return data[:offset] + changed + data[offset + 2 :]


# --- directories in the format of EXIF, with a twist ------------------------------


def process_kodak_ifd(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: Kodak.pm, sub ProcessKodakIFD."""
    start = directory.start
    if start <= 0 or start + 2 > len(directory.data):
        return True
    order = _ORDERS.get(directory.data[start : start + 2])
    if order is None:
        session.warn(f"Invalid Kodak {directory.tag_name} directory")
        return True
    session.byte_order = order
    if session.page is not None:
        session.page.show(directory.address, 2, "Byte Order Mark")
    directory.start += 2
    directory.length -= 2
    return process_exif(session, directory, table)


def process_kodak_patch(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: MakerNotes.pm, sub ProcessKodakPatch. The entry count has four bytes."""
    if directory.length < 4:
        return False
    data, start, order = directory.data, directory.start, session.byte_order
    count = get_integer(data, start, 2, order) or get_integer(data, start + 2, 2, order)
    directory.data = _with_integer(data, start + 2, count, order)
    directory.start += 2
    return process_exif(session, directory, table)


def process_ge2(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: MakerNotes.pm, sub ProcessGE2. The entry count is missing."""
    directory.data = _with_integer(directory.data, directory.start, 25, session.byte_order)
    return process_exif(session, directory, table)


def process_leica_leic(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: Panasonic.pm, sub ProcessLeicaLEIC."""
    if directory.length < 6:
        return False
    session.byte_order = "II"
    data, start = directory.data, directory.start
    count, size = get_integer(data, start, 2, "II"), get_integer(data, start + 2, 4, "II")
    if not 1 <= count <= 255 or size < count * 12 or size + 6 > directory.length:
        return False
    inner = replace(
        directory,
        data=_with_integer(data, start + 4, count, "II"),
        start=start + 4,
        length=size - 4,
        data_position=directory.data_position - start,
        base=directory.base + start,
    )
    return process_exif(session, inner, table)


def process_samsung_ifd(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: Samsung.pm, sub ProcessSamsungIFD. The entry count has four bytes."""
    data, start = directory.data, directory.start
    head = data[start : start + 4]
    if start + 4 >= len(data) or not head[0] or head[1:] != b"\0\0\0":
        return False
    shift = start + 4 + head[0] * 12 + 4
    inner = replace(
        directory,
        data=data[:start] + bytes([head[0], 0, head[0], 0]) + data[start + 4 :],
        start=start + 2,
        base=directory.base + shift,
        data_position=directory.data_position - shift,
        zero_offset_is_valid=True,
        counts_elsewhere=True,
    )
    if session.page is not None:
        address = directory.address
        session.page.show(address - 44, 44, "MakerNotes header", "Samsung")
        tip = f"Format: int32u\nEntry count: {head[0]}"
        session.page.show(address, 4, "MakerNotes entries", tip)
    hidden, session.hide_unknown = session.hide_unknown, False
    success = process_exif(session, inner, table)
    session.hide_unknown = hidden
    return success


def process_samsung_meta(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read the settings of a picture with a blurred background.

    Source: Samsung.pm, sub ProcessSamsungMeta.
    """
    data, position, order = directory.data, directory.start, session.byte_order
    end = position + directory.length
    if directory.length < 8 or data[position : position + 4] != b"DOFS":
        session.warn(f"Unrecognized {directory.name} data", 1)
        return False
    version = get_integer(data, position + 4, 4, order)
    if version != _SAMSUNG_META_VERSION:
        return True
    name = f"{directory.name} version {version}"
    if directory.length < 18 or get_integer(data, position + 12, 4, order) != directory.length:
        session.warn(f"Unrecognized {name} data")
        return False
    count = get_integer(data, position + 16, 2, order)
    if session.verbose is not None:
        session.verbose.directory(name, count)
    position += 18
    number, without_value = 0, []
    while number < count and position + 2 <= end:
        size = data[position + 1]
        position += 2
        if position + size + 2 > end:
            break
        tag_id = data[position : position + size].decode("latin-1")
        length = get_integer(data, position + size, 2, order)
        position += size + 2
        if position + length > end:
            break
        value: VmValue = ScalarReferenceValue(str(position))
        if length == 4:
            value = get_integer(data, position, 4, order)
        key = handle_tag(session, table, tag_id, value)
        if key is not None and length != 4:
            without_value.append(session.tags[key])
        position += length
        number += 1
    # ExifTool has a slip here: instead of the data, these tags have where it stops reading
    for tag in without_value:
        tag.raw = ScalarReferenceValue(str(position))
    if number < count:
        session.warn(f"Unexpected end of {name} {number} {count} data")
    return True


# --- lists of numbered records -------------------------------------------------------


def process_print_im(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: PrintIM.pm, sub ProcessPrintIM."""
    data, start, size = directory.data, directory.start, directory.length
    if not size:
        session.warn("Empty PrintIM data", 1)
        return False
    if size <= 15 or data[start : start + 7] != b"PrintIM":
        session.warn("Bad PrintIM data" if size <= 15 else "Invalid PrintIM header")
        return False
    count = get_integer(data, start + 14, 2, session.byte_order)
    if size < 16 + count * 6:
        session.byte_order = "MM" if session.byte_order == "II" else "II"
        count = get_integer(data, start + 14, 2, session.byte_order)
        if size < 16 + count * 6:
            session.warn("Bad PrintIM size")
            return False
    if session.verbose is not None:
        session.verbose.directory("PrintIM", count)
    version = data[start + 8 : start + 12].decode("latin-1")
    handle_tag(session, table, "PrintIMVersion", version, data=data, start=start + 8, size=4)
    for index, entry in enumerate(range(start + 16, start + 16 + 6 * count, 6)):
        tag_id = get_integer(data, entry, 2, session.byte_order)
        value = get_integer(data, entry + 2, 4, session.byte_order)
        handle_tag(
            session, table, str(tag_id), value, data=data, start=entry + 2, size=4, index=index
        )
    return True


def process_canon_serial_data(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: Canon.pm, sub ProcessSerialData. Values follow each other without gaps."""
    data, size = directory.data, directory.length
    default = table.text("FORMAT") or "int8u"
    values: dict[str, RawValue] = {}
    if session.verbose is not None:
        session.verbose.directory("SerialData", size=size)
    position = index = 0
    while position <= size and table.tags(str(index)):
        with session.without_unknown_tags():
            info = _choose_with_unknown(session, table, str(index))
        if info is None:
            break
        name, count = info.text("Format") or default, 1
        if match := re.fullmatch(r"(.*)\[(.*)\]", name):
            number = session.number(match[2], {"%val": values, "$size": size})
            if number is None:
                break
            name, count = match[1], number
        elif name == "string":
            count = max(size - position, 0)
        length = FORMAT_SIZES.get(name, 1) * count
        if position + length > size:
            break
        value, _ = read_value(
            data, directory.start + position, name, count, size - position, session.byte_order
        )
        if value is None:
            break
        values[str(index)] = value
        if session.verbose is not None:
            session.verbose.tag(
                str(index),
                info,
                value,
                table=table,
                data=data,
                start=directory.start + position,
                size=length,
                position=directory.data_position + directory.base,
                index=index,
                format_name=name,
                count=count,
            )
        if info.sub_directory is not None:
            start = directory.start + position
            inner = Directory(
                data=data[start : start + length],
                length=length,
                data_position=directory.data_position + start,
            )
            process_directory(session, inner, tag_table(info.sub_directory["TagTable"]))
        elif count and (not info.unknown or session.unknown_level):
            key = session.found(info, value, format_name=name)
            session.keep_stored(key, data, directory.start + position, length)
        position += length
        index += 1
    return True


def _choose_with_unknown(session: Session, table: TagTable, tag_id: str) -> TagInfo | None:
    """Choose a tag even if it is unknown, because its size is needed."""
    level = session.options.get("Unknown")
    session.options["Unknown"] = 1
    choice = session.choose(table, tag_id)
    session.options["Unknown"] = level
    return choice if isinstance(choice, TagInfo) else None


def process_canon_custom(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: CanonCustom.pm, sub ProcessCanonCustom."""
    data, start, size = directory.data, directory.start, directory.length
    length = get_integer(data, start, 2, session.byte_order)
    is_d60 = re.search(r"\bD60\b", session.text("Model")) and length + 2 == size
    if length != size and not is_d60:
        session.warn("Invalid CanonCustom data")
        return False
    if session.verbose is not None:
        session.verbose.directory("CanonCustom", size // 2 - 1)
    for index in range(size // 2 - 1):
        value = get_integer(data, start + 2 + 2 * index, 2, session.byte_order)
        handle_tag(
            session,
            table,
            str(value >> 8),
            value & 0xFF,
            format_name="int8u",
            count=1,
            size=1,
            index=index,
        )
    return True


def process_canon_custom2(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: CanonCustom.pm, sub ProcessCanonCustom2."""
    data, start, size, order = (
        directory.data,
        directory.start,
        directory.length,
        session.byte_order,
    )
    if size < 8 or get_integer(data, start, 2, order) != size:
        session.warn("Invalid CanonCustom2 data")
        return False
    verbose = session.verbose
    if verbose is not None:
        verbose.directory("CanonCustom2", get_integer(data, start + 4, 4, order), size)
    position, end = start + 8, start + size
    while position + 12 <= end:
        group = get_integer(data, position, 4, order)
        length = get_integer(data, position + 4, 4, order)
        if length < 8:
            break
        expected = get_integer(data, position + 8, 4, order)
        position += 12
        group_end = position + length - 8
        if group_end > end:
            session.warn(f"Corrupted CanonCustom2 group {group}")
            return False
        if verbose is not None:
            verbose.directory(f"CanonCustom2 group {group}", expected, length)
        found = _read_custom_group(session, table, data, position, group_end)
        if found != expected:
            missing = f"Missing {expected - found} entries"
            session.warn(f"{missing} in CanonCustom2 group {group} directory", 1)
        position = group_end
    if position != end:
        session.warn("Possibly corrupted CanonCustom2 data")
        return False
    return True


def _read_custom_group(
    session: Session, table: TagTable, data: bytes, position: int, end: int
) -> int:
    """Read one group, and return how many entries it has."""
    order, index = session.byte_order, 0
    while position + 8 < end:
        tag_id = get_integer(data, position, 4, order)
        count = get_integer(data, position + 4, 4, order)
        following = position + 8 + count * 4
        if following > end:
            break
        if tag_id == 0x70C and count == 0x66 and following + 8 < end:
            if get_integer(data, following + 4, 4, order) == 0x70F:
                session.warn("Fixed incorrect CanonCustom tag 0x70c size", 1)
                count += 1  # the count of this tag is one too low
        position += 8
        value, _ = read_value(data, position, "int32s", count, count * 4, order)
        handle_tag(
            session,
            table,
            str(tag_id),
            value,
            format_name="int32u",
            count=count,
            size=4 * count,
            index=index,
        )
        position += 4 * count
        index += 1
    return index


def process_canon_filters(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: Canon.pm, sub ProcessFilters."""
    data, order = directory.data, session.byte_order
    position, end = directory.start, directory.start + directory.length
    if directory.length < 8:
        return False
    count, verbose = get_integer(data, position + 4, 4, order), session.verbose
    if verbose is not None:
        verbose.directory("Creative Filter", count)
    position += 8
    # of several problems, only the last one is told
    problem = ""
    for number in range(count):
        if position + 12 > end:
            problem = f"Truncated data for filter {number}"
            break
        size, parameters = (get_integer(data, position + at, 4, order) for at in (4, 8))
        following = position + 4 + size
        if following > end:
            problem = f"Invalid size ({size}) for filter {number}"
            break
        if verbose is not None:
            shown_number = get_integer(data, position, 4, order)
            verbose.directory(f"Filter {shown_number}", parameters, size)
        position += 12
        for index in range(parameters):
            if position + 12 > end:
                problem = f"Truncated data for filter {number} param {index}"
                break
            tag_id, items = (get_integer(data, position + at, 4, order) for at in (0, 4))
            position += 8
            if position + 4 * items > end:
                problem = f"Truncated value for filter {number} param {index}"
                break
            value, _ = read_value(data, position, "int32s", items, 4 * items, order)
            handle_tag(
                session,
                table,
                str(tag_id),
                value,
                data=data,
                start=position,
                size=4 * items,
                data_position=directory.data_position,
            )
            position += 4 * items
        position = following
    if problem:
        session.warn(problem, 1)
    return True


def process_face_rec(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: FujiFilm.pm, sub ProcessFaceRec."""
    data, start, order = directory.data, directory.start, session.byte_order
    position, end, number = start, start + directory.length, 0
    if session.verbose is not None:
        session.verbose.directory("FaceRecInfo")
    while position + 8 <= end:
        number += 1
        offset = get_integer(data, position, 4, order) + start
        length = get_integer(data, position + 4, 4, order)
        if offset + length > end or length < 62:
            break
        place = {"Name": 30, "Birthday": 54}
        for name, at in place.items():
            size = get_integer(data, offset + at, 4, order)
            text_start = get_integer(data, offset + at + 4, 4, order) + start
            if text_start + size > end:
                return True
            text = data[text_start : text_start + size].decode("latin-1")
            if name == "Birthday":
                # ExifTool repeats the month here in place of the day
                text = re.sub(r"(\d{4})(\d{2})(\d{2})", r"\1:\2:\2", text, count=1)
            _store_face(session, directory, table, f"Face{number}{name}", text, text_start, size)
        _store_face(session, directory, table, f"Face{number}Category", None, offset + 46, 1)
        position += 8
    return True


def _store_face(
    session: Session,
    directory: Directory,
    table: TagTable,
    tag: str,
    value: str | None,
    start: int,
    size: int,
) -> None:
    handle_tag(
        session,
        table,
        tag,
        value,
        data=directory.data,
        start=start,
        size=size,
        data_position=directory.data_position,
        base=directory.base,
    )


def process_samsung_info(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: Samsung.pm, sub ProcessINFO."""
    if session.verbose is not None:
        session.verbose.directory("INFO", size=directory.length)
    content = _content(directory)
    for position in range(0, len(content) - 7, 8):
        tag_id = content[position : position + 4].decode("latin-1")
        if not table.tags(tag_id):
            new_tag(table, tag_id, "Samsung_INFO_" + re.sub(r"[^-_0-9a-zA-Z]", "", tag_id))
        value = get_integer(content, position + 4, 4, session.byte_order)
        handle_tag(session, table, tag_id, value)
    return True


def process_phase_one(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: PhaseOne.pm, sub ProcessPhaseOne."""
    data, start, length = directory.data, directory.start, directory.length
    entry_size = int(str(table.variables.get("ENTRY_SIZE") or 0))
    head = data[start : start + 12]
    kind = table.text("TAG_PREFIX") or "PhaseOne"
    pattern = rb"(IIII.waR|MMMMRaw.)" if entry_size == 16 else rb"(IIII\x01\x00{3}|MMMM\x00{3}\x01)"
    if length < 12:
        return False
    if not re.match(pattern, head, re.DOTALL):
        if entry_size != 16:
            session.warn(f"Unrecognized {kind} directory version")
        return False
    order = session.byte_order = _ORDERS[head[:2]]
    first = get_integer(head, 8, 4, order)
    if first + 8 > length:
        return False
    count = get_integer(data, start + first, 4, order)
    if not 2 <= count <= 300 or first + 8 + entry_size * count > length:
        return False
    if session.verbose is not None:
        session.verbose.directory(kind, count)
    if session.page is not None:
        address = directory.address
        session.page.show(address, 8, f"{kind} header")
        session.page.show(address + 8, 4, f"{kind} IFD offset")
        session.page.show(address + first, 4, f"{kind} entries", f"Entry count: {count}")
        session.page.show(address + first + 4, 4, "[unused]")
    for index in range(count):
        entry = start + first + 8 + entry_size * index
        if problem := _read_phase_one_entry(session, directory, table, entry, entry_size, index):
            session.warn(f"{problem} for {kind} IFD entry {index}")
            return False
    return True


def _read_phase_one_entry(
    session: Session,
    directory: Directory,
    table: TagTable,
    entry: int,
    entry_size: int,
    index: int,
) -> str:
    """Read one entry, and return what is wrong with its place, if anything."""
    data, order = directory.data, session.byte_order
    tag_id = str(get_integer(data, entry, 4, order))
    size = get_integer(data, entry + entry_size - 8, 4, order)
    position = entry + entry_size - 4
    if entry_size == 16:
        format_size = get_integer(data, entry + 4, 4, order)
        name = PHASE_ONE_FORMATS.get(format_size, "undef")
        if format_size not in PHASE_ONE_FORMATS:
            kind = table.text("TAG_PREFIX") or "PhaseOne"
            session.warn(f"Unrecognized {kind} format size {format_size}", 1)
    else:
        name = "undef" if size % 4 else "int32s"
    if size > 4:
        if size > 0x7FFFFFFF:
            return "Invalid size"
        offset = get_integer(data, position, 4, order)
        if offset + size > directory.length:
            return f"Invalid offset 0x{offset:04x}"
        position = directory.start + offset
    choice = session.choose(table, tag_id)
    if choice is Choice.NONE and session.verbose is None and session.page is None:
        return ""
    if isinstance(choice, TagInfo) and (wanted := choice.text("Format")):
        name = wanted
    count = size // FORMAT_SIZES.get(name, 1)
    value: RawValue | ScalarReferenceValue | None
    if count > _MAX_PHASE_ONE_COUNT and not session.has_option("Binary"):
        value = ScalarReferenceValue(f"Binary data {size} bytes")
    else:
        value, _ = read_value(data, position, name, count, size, order)
        if name == "int32s" and value is not None and _looks_like_float(value):
            name = "float"
            value, _ = read_value(data, position, name, count, size, order)
    if isinstance(choice, TagInfo) and choice.has("IsImageData") and session.wants_image_hash:
        session.hash_image(data[position : position + size])
        if session.verbose is not None:
            session.verbose.note(f"(ImageDataHash: {size} bytes of PhaseOne:{choice.name})")
    if session.page is not None:
        info = choice if isinstance(choice, TagInfo) else None
        shown = _PhaseOneEntry(entry, entry_size, index, tag_id, position, size, name)
        _show_phase_one_entry(
            session.page,
            directory,
            table,
            shown,
            info,
            None if isinstance(value, ScalarReferenceValue) else value,
        )
    handle_tag(
        session,
        table,
        tag_id,
        value,
        data=data,
        start=position,
        size=size,
        format_name=name,
        count=count,
        data_position=directory.data_position,
        base=directory.base,
        index=index,
    )
    return ""


@dataclass(frozen=True, slots=True)
class _PhaseOneEntry:
    """Where an entry and its value are in the data, for the page of -htmlDump."""

    entry: int
    entry_size: int
    index: int
    tag_id: str
    position: int
    size: int
    format_name: str


def _show_phase_one_entry(
    page: FilePage,
    directory: Directory,
    table: TagTable,
    entry: _PhaseOneEntry,
    info: TagInfo | None,
    value: RawValue | None,
) -> None:
    """Source: PhaseOne.pm, sub HtmlDump. ``value`` is ``None`` for one that is too long."""
    begin, size = directory.data_position + directory.base, entry.size
    number = int(entry.tag_id)
    name = info.name if info is not None else f"Tag 0x{number:04x}"
    format_name = (info.text("Format") if info is not None else "") or entry.format_name
    count = perl_string(size / FORMAT_SIZES.get(format_name, 1))
    tip = f"Tag ID: 0x{number:04x}\nFormat: {format_name}[{count}]\nSize: {size} bytes\n"
    shown_name = name
    if size > 4:
        tip += (
            f"Value offset: 0x{entry.position - directory.start:04x}\n"
            f"Actual offset: 0x{entry.position + begin:04x}\n"
            f"Offset base: 0x{begin + directory.start:04x}\n"
        )
        shown_name = f"<span class=F>{name}</span>"
    if value is not None:
        tip += f"Value: {shown_text(perl_string(value))}"
    kind = table.text("TAG_PREFIX") or "PhaseOne"
    title = f"{kind}-{entry.index:02d} {shown_name}"
    page.show(entry.entry + begin, entry.entry_size, title, tip, DumpFlag.NEW_LINE)
    if size > 4:
        has_parts = info is not None and info.sub_directory is not None
        flags = DumpFlag.MAKER_NOTES if has_parts else DumpFlag.NONE
        page.show(entry.position + begin, size, f"{name} value", SAME_TIP, flags)


def _looks_like_float(value: RawValue) -> bool:
    first = int(str(value).split()[0]) if str(value) else 0
    return 120 < (first & 0x7F800000) >> 23 < 140


def process_distortion(session: Session, directory: Directory, table: TagTable) -> bool:
    """Check the lens correction data of Panasonic. Source: PanasonicRaw.pm."""
    data = directory.data[directory.start : directory.start + directory.length]
    if len(data) != _DISTORTION_SIZE:
        session.warn("Invalid DistortionInfo", 1)
    else:
        wrong = 0
        for start, stop, step, place in (
            (4, 16, 1, 2),
            (16, 28, 1, 28),
            (2, 30, 2, 0),
            (3, 31, 2, 30),
        ):
            checksum = 0
            for byte in data[start:stop:step]:
                checksum = (73 * checksum + byte) % 0xFFEF
            wrong ^= checksum ^ get_integer(data, place, 2, session.byte_order)
        if wrong:
            session.warn("Invalid DistortionInfo checksum", 1)
    return process_binary_data(session, directory, table)


def process_qualcomm(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: Qualcomm.pm, sub ProcessQualcomm."""
    data = directory.data
    if session.verbose is not None:
        session.verbose.directory("Qualcomm", size=directory.length)
    session.byte_order = "II"
    position, end = directory.start, directory.start + directory.length
    while position + 3 < end:
        size, name_length = get_integer(data, position, 2, "II"), data[position + 2]
        if position + 8 + name_length + size > end:
            break
        tag_id = data[position + 3 : position + 3 + name_length].decode("latin-1")
        position += 3 + name_length
        format_number = data[position]
        position += 5
        value: VmValue
        if format_number < len(_QUALCOMM_FORMATS):
            format_name = _QUALCOMM_FORMATS[format_number]
            value, _ = read_value(data, position, format_name, None, size, "II")
        else:
            format_name = f"format {format_number}"
            value = ScalarReferenceValue(data[position : position + size].decode("latin-1"))
        if not table.tags(tag_id) and (names := _qualcomm_names(tag_id)):
            name, description = names
            if session.verbose is not None:
                session.verbose.note(f"[adding Qualcomm:{name}]")
            new_tag(table, tag_id, name).properties["Description"] = description
        handle_tag(
            session,
            table,
            tag_id,
            value,
            data=data,
            start=position,
            size=size,
            data_position=directory.data_position,
            format_name=format_name,
        )
        position += size
    return True


def _qualcomm_names(tag_id: str) -> tuple[str, str] | None:
    """Return a name and a description. Source: Qualcomm.pm, sub MakeNameAndDesc."""
    name, count = re.subn(
        r"^(asf|awb|aec|afr|af_|la_|r2_tl|tl)", lambda match: match[1].upper(), tag_id
    )
    name = name if count else upper_first(name)
    name = re.sub(r"_([a-z])", lambda match: f"_{match[1].upper()}", name)
    name = re.sub(r"\[(\d+)\]$", lambda match: f"_{int(match[1]):02d}", name, flags=re.ASCII)
    name = re.sub(r"[^-\w]", "", name, flags=re.ASCII)
    description = name.replace("_", " ")
    if "_" in name:
        name = re.sub(r"_([A-Z][a-z])", r"\1", name)
        name = re.sub(r"([a-z0-9])_([A-Z])", r"\1\2", name)
        name = re.sub(r"([A-Za-z])_(\d)", r"\1\2", name)
    return (name, description) if name else None


def process_tdhd(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: HP.pm, sub ProcessTDHD."""
    data = directory.data
    if session.verbose is not None:
        session.verbose.directory("TDHD", size=directory.length)
    session.byte_order = "II"
    position, end = directory.start, directory.start + directory.length
    while position + 12 < end:
        tag_id = data[position : position + 4].decode("latin-1")
        kind, size = (get_integer(data, position + part, 4, "II") for part in (4, 8))
        position += 12
        if position + size > end:
            break
        if kind == 0x10001:
            with session.indented():
                process_tdhd(session, replace(directory, start=position, length=size), table)
            position += size
            continue
        if not table.tags(tag_id) and session.shows_unknown:
            name = re.sub(r"[^-_A-Za-z0-9]", "", tag_id)
            info = new_tag_info(table, tag_id, f"HP_TDHD_{name}", unknown=1)
            if size in _TDHD_FORMATS:
                info.properties["Format"] = _TDHD_FORMATS[size]
            elif size > _TDHD_TEXT:
                info.properties["Binary"] = "1"
            table.add(info)
        if table.tags(tag_id):
            place = directory.data_position
            handle_tag(
                *(session, table, tag_id),
                data=data,
                start=position,
                size=size,
                data_position=place,
            )
        position += size
    return True


# formats of unknown values by their size, and the size of the longest that may be text
_TDHD_FORMATS = {1: "int8u", 2: "int16u", 4: "int32s"}
_TDHD_TEXT = 80


# --- text ---------------------------------------------------------------------------


def process_kodak_text(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: Kodak.pm, sub ProcessKodakText."""
    text = _content(directory).partition(b"\0")[0].decode("latin-1")
    others, success = [], False
    if session.verbose is not None:
        session.verbose.directory("Kodak Text")
    for line in filter(None, re.split(r"[\n\r]+", text)):
        match = re.search(r"(.*?):\s*(.*)", line)
        if match is None:
            if line.strip():
                others.append(line.strip())
            continue
        tag_id, value = match.groups()
        if not table.tags(tag_id):
            name = re.sub(r"([A-Z])\s+([A-Za-z])", lambda m: f"{m[1]}_{m[2].upper()}", tag_id)
            name = re.sub(r"([a-z])\s+([A-Za-z0-9])", lambda m: m[1] + m[2].upper(), name)
            new_tag(table, tag_id, re.sub(r"[^-\w]+", "", name, flags=re.ASCII) or "NoName")
        handle_tag(session, table, tag_id, value)
        success = True
    if success and others:
        session.found(table.tags("_other_info")[0], [*others])
    if not success:
        session.warn("Can't parse Kodak TextualInfo data", 1)
    return success


def process_jvc_text(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: JVC.pm, sub ProcessJVCText."""
    text = _content(directory).decode("latin-1")
    if not text.startswith("VER:"):
        session.warn("Bad JVC text maker notes")
        return False
    for tag_id, value in re.findall(r"([A-Z]+):(.{3,4})", text, re.DOTALL):
        _text_tag(session, table, tag_id, value, "JVC_Text")
    return True


def process_ricoh_text(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: Ricoh.pm, sub ProcessRicohText."""
    text = _content(directory).decode("latin-1")
    if text.startswith("\0"):
        return True
    if session.verbose is not None:
        session.verbose.directory("RicohText", size=directory.length)
    if not text.startswith(("Rev", "Rv")):
        session.warn("Bad Ricoh maker notes")
        return False
    for tag_id, value in re.findall(r"([A-Z][a-z]{1,2})([0-9A-F]+);", text):
        _text_tag(session, table, tag_id, value, "Ricoh_Text")
    return True


def _text_tag(session: Session, table: TagTable, tag_id: str, value: str, prefix: str) -> None:
    if not table.tags(tag_id):
        if not session.unknown_level:
            if session.verbose is not None:
                session.verbose.tag(tag_id, None, value, table=table)
            return
        new_tag(table, tag_id, f"{prefix}_{tag_id}", unknown=1)
    handle_tag(session, table, tag_id, value)


def process_app12(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: APP12.pm, sub ProcessAPP12."""
    text = _content(directory).decode("latin-1")
    tokens = re.findall(
        r"\[.*?\]|[\w#-]+=[\x20-\x7e]+?(?=\s*(?:[\n\r\0]|[\w#-]+=|\[|$))", text, re.ASCII
    )
    verbose, section = session.verbose, ""
    if verbose is not None and tokens and not tokens[0].startswith("["):
        verbose.directory(directory.name)
    for token in tokens:
        if token.startswith("["):
            if verbose is not None:
                verbose.directory(token[1:-1])
            name = re.search(r"\[(\S+) ?Info\]", token, re.IGNORECASE)
            section = name[1].lower() if name is not None else ""
            continue
        tag_id, _, value = token.partition("=")
        choice = session.choose(table, tag_id)
        if verbose is not None:
            verbose.tag(tag_id, choice if isinstance(choice, TagInfo) else None, value)
        if not isinstance(choice, TagInfo):
            choice = new_tag(table, tag_id, tag_id)
            if "camera" in section:
                choice.properties["Groups"] = {"2": "Camera"}
            if verbose is not None:
                verbose.note(f"[adding APP12:{upper_first(tag_id)}]")
        session.found(choice, value)
    return bool(tokens)


def process_hp(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: HP.pm, sub ProcessHP."""
    text = _content(directory).decode("latin-1")
    if table.tags("PreviewImage"):
        match = re.search("\xff\xd8\xff\xdb.*\xff\xd9", text, re.DOTALL)
        if match is not None:
            handle_tag(session, table, "PreviewImage", match[0])
            text = text[: match.start()]
    for tag_id in sorted(table.tag_ids):
        match = re.search(rf"{tag_id}:\s*([\x20-\x7e]+)", text, re.IGNORECASE)
        if match is not None and tag_id != "PreviewImage":
            handle_tag(session, table, tag_id, match[1])
    return True


def process_ricoh_rdt(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: Ricoh.pm, sub ProcessRicohRDT."""
    if directory.length < 16:
        return False
    level = to_integer(session.option("ExtractEmbedded"))
    has_frames = directory.name == "RicohRDTG"
    if not level:
        session.warn("Use ExtractEmbedded option to read Ricoh real-time metadata", 3)
        return True
    if has_frames and level < 2:
        hint = "Set ExtractEmbedded option to 2 or higher to extract frame timestamps"
        session.warn(hint, 3)
        return True
    data, start = directory.data, directory.start
    order = session.byte_order = "II" if data[start + 8 : start + 10] == b"\x23\x01" else "MM"
    count, length = get_integer(data, start, 4, order), get_integer(data, start + 6, 2, order)
    if has_frames and length > 8:
        session.warn("Unexpected RDTG record length")
    if count * length + 16 > directory.length:
        session.warn(f"Truncated {directory.name} data")
        count = (directory.length - 16) // length
    if session.verbose is not None:
        session.verbose.directory(directory.name)
    for index in range(count if length else 0):
        with session.new_document():
            if has_frames:
                handle_tag(session, table, "100", index)
            inner = replace(directory, start=start + 16 + index * length, length=length)
            process_binary_data(session, inner, table)
    return True
