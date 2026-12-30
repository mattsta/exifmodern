"""Find maker note directories, and repair offsets that editing software broke.

Source: ../exiftool/lib/Image/ExifTool/MakerNotes.pm.
"""

from __future__ import annotations

lazy import re

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.convert import EvaluateInputs
lazy from exifmodern.table_engine.directories import Directory
lazy from exifmodern.table_engine.exif_directory import FORMAT_NAMES, process_exif
lazy from exifmodern.table_engine.expressions import with_result
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable
lazy from exifmodern.table_engine.values import FORMAT_SIZES, ByteOrder, get_integer

_MINIMUM_IFD = 14
_LAST_TRY = 32
_FIX_LEICA_BASE = "Image::ExifTool::MakerNotes::FixLeicaBase"
_UNKNOWN_READERS = {
    "Image::ExifTool::MakerNotes::ProcessUnknown",
    "Image::ExifTool::MakerNotes::ProcessUnknownOrPreview",
}
_OLYMPUS_WITHOUT_OFFSET_RE = re.compile(
    r"(C2500L|C-1Z?|C-5000Z|X-2|C720UZ|C725UZ|C150|C2Z|E-10|E-20|FerrariMODEL2003|u20D|u10D)\b"
)


def process_unknown(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessUnknown."""
    if not locate_ifd(session, directory):
        # it was tried, but not found
        session.fields["UnknownByteOrder"] = ""
        session.warn(f"Unrecognized {directory.name}", 1)
        return False
    session.fields["UnknownByteOrder"] = session.byte_order
    if (verbose := session.verbose) is not None:
        place = f"0x{directory.address:04x} in maker notes"
        verbose.say(f"{verbose.outer_indent}  Found IFD at offset {place}:", above=1)
    return process_exif(session, directory, table)


def process_canon(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessCanon, which also shows the end of the maker notes."""
    page, order = session.page, session.byte_order
    if page is not None and directory.length > 8:
        position = directory.start + directory.length - 8
        footer = directory.data[position : position + 8]
        header = b"II*\0" if order == "II" else b"MM\0*"
        if footer.startswith(header) and len(footer) == 8:
            old, new = get_integer(footer, 4, 4, order), directory.start + directory.data_position
            tip = f"Original maker note offset: 0x{old:04x}"
            if old != new:
                tip += f"\nCurrent maker note offset: 0x{new:04x}"
            place = directory.address + directory.length - 8
            page.show(place, 8, "[Canon MakerNotes footer]", tip)
    return process_exif(session, directory, table)


def process_unknown_or_preview(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessUnknownOrPreview."""
    block = directory.data[directory.start : directory.start + directory.length]
    if directory.length > 6 and block.startswith(b"\xff\xd8\xff"):
        if session.verbose is not None:
            session.verbose.directory("PreviewImage")
        if session.page is not None:
            tip = f"Size: {directory.length} bytes"
            meaning = "(MakerNotes:PreviewImage data)"
            session.page.show(directory.address, directory.length, meaning, tip)
        session.add_extra_tag("PreviewImage", block.decode("latin-1"))
        return True
    return process_unknown(session, directory, table)


def fix_leica_base(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub FixLeicaBase."""
    _shift_leica_base(session, directory)
    return process_exif(session, directory, table)


def _shift_leica_base(session: Session, directory: Directory) -> None:
    order = session.byte_order
    blocks = _value_blocks(directory.data, directory.start, order)
    if blocks:
        count = get_integer(directory.data, directory.start, 2, order)
        if min(blocks) - (count * 12 + 4) > 8:
            directory.base -= 8
            directory.data_position += 8


def locate_ifd(session: Session, directory: Directory) -> bool:
    """Move ``directory`` to the first valid IFD near its start.

    Source: sub LocateIFD.
    """
    offset_position: int | None = None
    first, last = 0, _LAST_TRY
    details = directory.tag_info.sub_directory if directory.tag_info is not None else None
    if details is not None and details.get("ProcessProc") not in _UNKNOWN_READERS:
        start = directory.start
        new_start = start
        if "Start" in details:
            new_start = session.number(details["Start"], {"$valuePtr": start}) or 0
        if expression := details.get("Base"):
            origin = new_start + directory.data_position
            shift = session.number(expression, {"$start": origin, "$base": directory.base}) or 0
            directory.base += shift
            directory.data_position -= shift
            if "$start" in expression:
                directory.relative = True
                if details.get("ProcessProc") == _FIX_LEICA_BASE:
                    directory.start = new_start
                    _shift_leica_base(session, directory)
                    directory.start = start
        if expression := details.get("OffsetPt"):
            session.byte_order = "II" if details["ByteOrder"].lower().startswith("li") else "MM"
            found = session.number(expression, {"$valuePtr": start})
            offset_position = None if found is None else found - start
        first = last = new_start - start
    if directory.length < _MINIMUM_IFD + first:
        return False
    for offset in range(first, last + 1, 2):
        if offset + _MINIMUM_IFD > directory.length:
            break
        position = directory.start + offset
        marker = directory.data[position : position + 2]
        if marker in {b"II", b"MM"}:
            session.byte_order = "II" if marker == b"II" else "MM"
            if get_integer(directory.data, position + 2, 2, session.byte_order) == 0x2A:
                offset_position = 4
        if offset_position is not None:
            pointer = get_integer(directory.data, position + offset_position, 4, session.byte_order)
            if (
                pointer >= offset_position + 4
                and pointer + offset + _MINIMUM_IFD <= directory.length
            ):
                shift = directory.data_position + directory.start + offset
                directory.start += pointer + offset
                directory.length -= pointer + offset
                directory.base += shift
                directory.data_position -= shift
                directory.relative = True
                return True
            offset_position = None
        if _looks_like_ifd(session, directory, offset):
            directory.start += offset
            directory.length -= offset
            return True
    return False


def _looks_like_ifd(session: Session, directory: Directory, offset: int) -> bool:
    """Check the entries at ``offset``, and set the byte order that makes them valid."""
    data, position = directory.data, directory.start + offset
    count = get_integer(data, position, 2, session.byte_order)
    if not count:
        return False
    if not count & 0xFF:
        session.byte_order = _other_order(session.byte_order)
        count >>= 8
    elif count & 0xFF00:
        return False
    available = len(data) - directory.start
    left = available - (offset + 2 + 12 * count)
    if left < 4 and left not in {0, 2}:
        return False
    make = session.text("Make")
    for index in range(count):
        entry = position + 2 + 12 * index
        format_number = get_integer(data, entry + 2, 2, session.byte_order)
        length = get_integer(data, entry + 4, 4, session.byte_order)
        if not format_number:
            if count == 23 and index == 21 and make == "SAMSUNG":
                # there are really 21 entries
                fixed = (21).to_bytes(2, "little" if session.byte_order == "II" else "big")
                directory.data = data[:position] + fixed + data[position + 2 :]
                session.warn("Fixed incorrect Makernote entry count", 1)
                return True
            if not length and index:
                continue
            if index == count - 1 and "EOS 40D" in session.text("Model"):
                continue
        if count == 12 and make == "SONY" and index >= 8:
            continue
        if format_number == 16 and make == "Apple":
            continue
        if not 1 <= format_number <= 13 or length & 0xFF000000:
            return False
        if count == 1:
            size = length * FORMAT_SIZES[FORMAT_NAMES[format_number]]
            pointer = get_integer(data, entry + 8, 4, session.byte_order)
            if size > 4 and (size > available or pointer > 0x10000):
                return False
    return True


def _other_order(order: ByteOrder) -> ByteOrder:
    return "MM" if order == "II" else "II"


def _value_blocks(data: bytes, start: int, order: ByteOrder) -> dict[int, int]:
    """Return the size of each value that is stored by offset."""
    return _scan_values(data, start, order)[0]


def _scan_values(
    data: bytes, start: int, order: ByteOrder
) -> tuple[dict[int, int], dict[int, int], dict[int, int]]:
    """Return sizes by offset, sizes by entry-based offset, and offsets by tag.

    Source: sub GetValueBlocks.
    """
    blocks: dict[int, int] = {}
    entry_based: dict[int, int] = {}
    tags: dict[int, int] = {}
    for index in range(get_integer(data, start, 2, order)):
        entry = start + 2 + 12 * index
        format_number = get_integer(data, entry + 2, 2, order)
        if not 1 <= format_number <= 13:
            break
        size = get_integer(data, entry + 4, 4, order) * FORMAT_SIZES[FORMAT_NAMES[format_number]]
        if size <= 4:
            continue
        pointer = get_integer(data, entry + 8, 4, order)
        tags[get_integer(data, entry, 2, order)] = pointer
        blocks[pointer] = max(size, blocks.get(pointer, 0))
        pointer += 12 * index
        entry_based[pointer] = max(size, entry_based.get(pointer, 0))
    return blocks, entry_based, tags


def _entry_based_range(blocks: dict[int, int]) -> tuple[int, int]:
    """Return the first offset and the end, with the quirks of GetValueBlocks."""
    first = end = -1
    for pointer, size in blocks.items():
        if first == -1:
            first, end = pointer, pointer + size
            continue
        if first < 12 or first > pointer:
            first = pointer
        end = min(end, pointer + size)
    return first, end


def expected_offsets(session: Session) -> tuple[bool | None, list[int]]:
    """Return how far each make puts the first value after the directory.

    Source: sub GetMakerNoteOffset.
    """
    make, model = session.text("Make"), session.text("Model")
    file_type = session.text("FILE_TYPE")
    if make.startswith("Canon"):
        is_old = re.search(r"\b(20D|350D|REBEL XT|Kiss Digital N)\b", model)
        offsets = [6 if is_old else 4]
        if re.search(r"\b(FV\b|OPTURA)", model):
            offsets.append(28)
        if re.search("(PowerShot|IXUS|IXY)", model):
            offsets.append(16)
        return None, offsets
    if make.startswith("CASIO"):
        return None, [0] if file_type in {"RIFF", "MOV"} else [4, 16, 2]
    if re.match(r"(General Imaging Co.|GEDSC IMAGING CORP.)", make, re.IGNORECASE):
        return None, [0]
    if make.startswith("KYOCERA"):
        return None, [12]
    if make.startswith("Leica Camera AG"):
        return None, _leica_offsets(model, file_type)
    if make.startswith("OLYMPUS"):
        if re.match(r"E-(1|300|330)\b", model):
            return None, [16]
        return None, [] if _OLYMPUS_WITHOUT_OFFSET_RE.match(model) else [4]
    if re.match(r"(Panasonic|JVC)\b", make):
        return None, [0]
    if make.startswith("SONY"):
        is_alpha = re.search(r"^(DSLR-.*|SLT-A(33|35|55V)|NEX-(3|5|C3|VG10E))$", model)
        return None, [4 if is_alpha or session.fields.get("OlympusCAMER") else 0]
    if session.text("TIFF_TYPE") == "SRW" and make == "SAMSUNG" and model == "EK-GN120":
        return None, [40]
    if make == "FUJIFILM":
        return None, [4, 6]
    if make.startswith("TOSHIBA"):
        return None, [0, 24]
    if make.startswith("PENTAX"):
        return False, [4]
    if make.lower().startswith("konica minolta"):
        return None, [4, -16]
    if make.startswith("Minolta"):
        return None, [4, -8, -12]
    return None, [4]


def _leica_offsets(model: str, file_type: str) -> list[int]:
    if model == "S2":
        return [4, 286 if file_type == "JPEG" else 274]
    if model == "LEICA M MONOCHROM (Typ 246)":
        return [4, 130]
    if model == "LEICA M (Typ 240)":
        return [4, 118]
    return [6] if re.match(r"(R8|R9|M8)\b", model) else [4]


def value_pointers(data: bytes, start: int, order: ByteOrder) -> dict[int, int]:
    """Return the offset of each value that is stored by offset, by its tag."""
    return _scan_values(data, start, order)[2]


def fix_base(session: Session, directory: Directory) -> None:
    """Correct the base of a maker note whose offsets no longer fit.

    Source: sub FixBase.
    """
    if directory.fix_offsets or directory.no_fix_base:
        return
    data, start, order = directory.data, directory.start, session.byte_order
    blocks, entry_blocks, tags = _scan_values(data, start, order)
    if not blocks:
        return
    if session.text("Make").startswith("Canon") and directory.length > 8:
        handled = _fix_canon_base(session, directory, blocks)
        if handled:
            return
    option = session.option("FixBase")
    # the correction that was asked for; without a number ExifTool decides how much
    wanted = None if option in {None, ""} else to_integer(option)
    count = get_integer(data, start, 2, order)
    size = 2 + 12 * count
    end = start + size
    relative, offsets = expected_offsets(session)
    make_offset = offsets[0] if offsets else None
    expected = directory.data_position + end + (4 if make_offset is None else make_offset)
    first = directory.min_offset = min(blocks)
    adjacent = overlaps_by_entry = overlaps = 0
    previous: int | None = None
    for pointer in sorted(blocks):
        if previous is not None:
            gap = pointer - previous
            if gap in {0, 1}:
                adjacent += 1
            elif gap == -12 and not directory.entry_based:
                overlaps_by_entry += 1
            elif gap < 0:
                overlaps += bool(pointer)
            elif gap >= size and abs(pointer - expected) <= 4:
                first = pointer
            if first < 12:
                first = pointer
        previous = pointer + blocks[pointer]
    entry_first, entry_end = _entry_based_range(entry_blocks)
    is_entry_based = (
        (overlaps_by_entry > adjacent and entry_first >= size - 2)
        or entry_first in {size - 2, size + 2}
    ) and entry_end <= directory.length - 2
    shift = 0
    if is_entry_based:
        if session.verbose is not None:
            session.warn(f"{directory.name} offsets are entry-based", 1)
        make_offset = 0
        offsets.append(4)
        difference = entry_first - 12 * count
        shift = directory.data_position + start + 2
        directory.base += shift
        directory.data_position -= shift
        directory.entry_based = directory.relative = True
        directory.fix_base = 0
        option = None if wanted is None else option
    else:
        difference = first - directory.data_position - end
        if overlaps:
            session.warn(f"Overlapping {directory.name} values", 1)
        if directory.entry_based:
            session.warn(f"{directory.name} offsets do NOT look entry-based", 1)
            directory.entry_based = False
            relative = None
        if 0xE00 in tags:
            # PrintIM data in the right place shows that the base is right
            pointer = tags[0xE00] - directory.data_position
            if 0 < pointer <= len(data) - 8 and data[pointer : pointer + 8] == b"PrintIM\0":
                return
        if directory.fix_base == 2 and 0 <= difference <= 24:
            return
    if wanted is None and (make_offset is None or difference in {0, 4, *offsets}):
        return
    fix = (4 if make_offset is None else make_offset) - difference
    fixed_by: int | None = None
    if directory.fix_base:
        if directory.data_position - fix + start <= 0:
            directory.relative = True if relative is None else relative
        if wanted is not None:
            fixed_by = wanted
            fix += wanted
    elif option is not None:
        fix = fixed_by = fix if wanted is None else wanted
    else:
        if difference < 0 or difference > 16 or difference & 1:
            session.warn(f"Possibly incorrect maker notes offsets (fix by {fix}?)", 1)
        return
    if fixed_by is not None:
        session.warn(f"Adjusted {directory.name} base by {fixed_by}", 1)
        directory.fixed_by = fixed_by
    directory.base += fix
    directory.data_position -= fix


def _fix_canon_base(session: Session, directory: Directory, blocks: dict[int, int]) -> bool:
    """Canon notes end with a TIFF header that has their original offset."""
    position = directory.start + directory.length - 8
    footer = directory.data[position : position + 8]
    order = session.byte_order
    if footer[:4] != (b"II\x2a\0" if order == "II" else b"MM\0\x2a") or len(footer) < 8:
        return False
    fix = directory.start + directory.data_position - get_integer(footer, 4, 4, order)
    option = session.option("FixBase")
    is_wanted = option not in {None, ""}
    if is_wanted:
        fix = to_integer(option)
    elif not fix:
        return True
    last = max(blocks)
    used = last + blocks[last] - directory.data_position
    if not is_wanted and directory.start + directory.length - used - 8 in {0, 1}:
        session.warn("Canon maker note footer may be invalid (ignored)", 1)
        return True
    session.warn(f"Adjusted {directory.name} base by {fix}", 1)
    directory.fixed_by = fix
    directory.base += fix
    directory.data_position -= fix
    return True


@dataclass(slots=True)
class OffsetCorrection:
    """Corrects wrong offsets of a directory, one entry after the other.

    ``code`` is FixOffsets of its table, which changes ``$valuePtr``.
    """

    session: Session
    code: str
    # where the values begin, or after the last one
    end: int

    def corrected(self, offset: int, size: int, tag_id: int, *, is_writing: bool) -> int | None:
        """Return the right offset, or ``None`` if the entry is of no use."""
        if self.code.startswith("Image::ExifTool::Sanyo::FixOffsets("):
            return self._after_the_last(offset, size, tag_id, is_writing=is_writing)
        variables: EvaluateInputs = {
            "$valuePtr": offset,
            "$size": size,
            "$tagID": tag_id,
            "$valEnd": self.end,
            "$wFlag": 1 if is_writing else None,
        }
        changed = self.session.evaluate(with_result(self.code, "$valuePtr"), variables)
        return to_integer(changed) if changed is not None else None

    def _after_the_last(
        self, offset: int, size: int, tag_id: int, *, is_writing: bool
    ) -> int | None:
        """Ignore the offsets, as the values follow each other. Source: Sanyo.pm, sub FixOffsets."""
        if tag_id == _SANYO_THUMBNAIL:
            return None if is_writing else offset
        start = self.end
        self.end += size + size % 2
        return start


_SANYO_THUMBNAIL = 0x100
