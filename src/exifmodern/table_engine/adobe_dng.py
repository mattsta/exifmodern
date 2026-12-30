"""Read what Adobe's DNG converter keeps of the original file: maker notes, tags and images.

Source: ../exiftool/lib/Image/ExifTool/DNG.pm.
"""

from __future__ import annotations

lazy import zlib
lazy from contextlib import suppress
lazy from dataclasses import replace
lazy from itertools import pairwise

lazy from exifmodern.table_engine.canon_files import CRW_FORMATS
lazy from exifmodern.table_engine.canon_raw_notes import CanonRawNotes
lazy from exifmodern.table_engine.directories import (
    Directory,
    handle_tag,
    process_directory,
    sub_table,
)
lazy from exifmodern.table_engine.exif_directory import FORMAT_NAMES
lazy from exifmodern.table_engine.maker_notes import locate_ifd
lazy from exifmodern.table_engine.raw_files import read_mrw, read_raf_directory
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, tag_table
lazy from exifmodern.table_engine.values import FORMAT_SIZES, ByteOrder, get_integer, read_value
lazy from exifmodern.write_engine.rebuilt_notes import rebuild_maker_notes

_ORDERS: dict[bytes, ByteOrder] = {b"II": "II", b"MM": "MM"}
_MAKER_NOTES = "MakN"
_LAST_FORMAT = 13
_CRW_DESCRIPTION = 0x0805
# in OriginalRawFileData: how many parts there are, and the size of a block before compression
_ORIGINAL_PARTS = 8
_ORIGINAL_BLOCK = 65536


def process_adobe_data(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessAdobeData."""
    data = directory.data
    position, end = directory.start, directory.start + directory.length
    # ExifTool looks for this at the start of the data, and not of the directory
    if not data.startswith(b"Adobe\0"):
        return False
    verbose = session.verbose
    if verbose is not None:
        verbose.directory(directory.tag_name or directory.name, size=directory.length)
    if session.fast_level > 1:
        return True
    page, begin = session.page, directory.data_position
    if page is not None:
        # like ExifTool, this takes it that offsets count from the start of the file
        page.show(begin, 6, "Adobe DNGPrivateData header")
    position += 6
    while position + 8 <= end:
        session.byte_order = "MM"
        tag_id = data[position : position + 4].decode("latin-1")
        size = get_integer(data, position + 4, 4, "MM")
        position += 8
        if position + size > end:
            break
        if page is not None:
            name = f"Adobe{tag_id}".replace(" ", "")
            tip = f"Data Size: {size} bytes"
            page.show(begin + position - 8, 8, f"{name} header", tip)
            if tag_id not in {_MAKER_NOTES, "SR2 "}:
                page.show(begin + position, size, f"{name} data")
        inner = Directory(
            data=data,
            start=position,
            length=size,
            data_position=directory.data_position,
            base=directory.base,
            parent=directory.name,
        )
        entries = table.tags(tag_id)
        if verbose is not None:
            if not entries:
                verbose.note(f"Unsupported DNGAdobeData record: ({tag_id})")
            verbose.tag(
                tag_id,
                entries[0] if len(entries) == 1 else None,
                data=data,
                start=position,
                size=size,
                position=directory.data_position,
            )
        if tag_id == _MAKER_NOTES:
            with session.directory("AdobeMakN"):
                _process_maker_notes(session, inner, table)
        elif entries and (details := entries[0].sub_directory) is not None:
            inner.name = entries[0].name
            process_directory(
                session, inner, sub_table(entries[0], table), details.get("ProcessProc", "")
            )
        elif entries:
            block = data[position : position + size].decode("latin-1")
            handle_tag(session, table, tag_id, block)
        position += size + (size & 1)
    if position != end:
        session.warn(f"{position} {end} Adobe private data is corrupt")
    return True


def _process_maker_notes(session: Session, directory: Directory, table: TagTable) -> None:
    """Source: sub ProcessAdobeMakN."""
    data, start, length = directory.data, directory.start, directory.length
    order = _ORDERS.get(data[start : start + 2])
    if length < 6 or order is None:
        return
    original = get_integer(data, start + 2, 4, "MM")
    session.byte_order = order
    if session.verbose is not None:
        session.verbose.directory("AdobeMakN", size=length)
    # Hasselblad files have 12 more bytes here
    header = 18 if length >= 18 and data[start + 6 : start + 10] == b"\0\0\0\1" else 6
    begin = start + header
    prefix = data[begin : begin + min(length - header, 48)].decode("latin-1")
    info = session.choose(table, _MAKER_NOTES, prefix)
    if not isinstance(info, TagInfo) or info.sub_directory is None:
        return
    details = info.sub_directory
    inner = Directory(
        data=data,
        start=begin,
        length=length - header,
        data_position=directory.data_position,
        base=directory.base,
        name="MakerNotes",
        tag_name=info.name,
        parent=directory.name,
        tag_info=info,
        fix_base=int(details.get("FixBase") or 0),
        entry_based=details.get("EntryBased", "0") != "0",
        is_maker_note=info.has("MakerNotes"),
        # ExifTool does not look at the offsets of maker notes that Adobe moved
        no_fix_base=True,
    )
    if not locate_ifd(session, inner):
        session.warn("Maker notes could not be parsed")
        return
    if session.page is not None:
        place = directory.data_position
        session.page.show(place + start, header, "Adobe MakN data")
        if inner.start > begin:
            size = inner.start - begin
            session.page.show(place + begin, size, f"{info.name} header")
    if "Base" not in details:
        shift = directory.data_position + begin - original
        inner.base += shift
        inner.data_position -= shift
    block, own_table = replace(inner), tag_table(details["TagTable"])
    process_directory(session, inner, own_table, details.get("ProcessProc", ""))
    if session.wants_block(info.name) and info.has("MakerNotes"):
        _store_block(session, block, own_table, info)


def _store_block(session: Session, block: Directory, table: TagTable, info: TagInfo) -> None:
    """Store maker notes as a whole, with where the offsets in them are."""
    rebuilt = rebuild_maker_notes(session, block, table)
    if rebuilt is None and block.length > 4:
        session.warn("Error rebuilding maker notes (may be corrupt)")
    # ExifTool then takes all but what is before it in most files
    data, fixup = (block.data[20:], None) if rebuilt is None else rebuilt
    key = session.found(info, data.decode("latin-1"))
    if key is not None:
        session.tags[key].fixup = fixup


def process_adobe_ifd(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessAdobeIFD. Values follow their entries."""
    data, position = directory.data, directory.start
    order = _ORDERS.get(data[position : position + 2])
    if directory.length < 4 or order is None:
        return False
    count = get_integer(data, position + 2, 2, "MM")
    if session.verbose is not None:
        shown = directory.tag_name or directory.name
        session.verbose.directory(shown, count, directory.length)
    position += 4
    end = position + directory.length
    for index in range(count):
        if position + 8 > end:
            session.warn(f"Truncated {directory.name} directory")
            return False
        tag_id = get_integer(data, position, 2, "MM")
        number = get_integer(data, position + 2, 2, "MM")
        items = get_integer(data, position + 4, 4, "MM")
        if not 1 <= number <= _LAST_FORMAT:
            # the rest may just be padding
            if number:
                place = f"{directory.name} tag 0x{tag_id:x}"
                session.warn(f"Unknown format ({number}) for {place}")
            return False
        name = FORMAT_NAMES[number]
        size = FORMAT_SIZES[name] * items
        position += 8
        if position + size > end:
            session.warn(f"Truncated {directory.name} directory")
            return False
        session.byte_order = order
        value, _ = read_value(data, position, name, items, size, order)
        handle_tag(
            session,
            table,
            str(tag_id),
            value,
            data=data,
            start=position,
            size=size,
            data_position=directory.data_position,
            index=index,
        )
        position += size
    return True


def process_adobe_sr2(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessAdobeSR2."""
    data, start = directory.data, directory.start
    order = _ORDERS.get(data[start : start + 2])
    if directory.length < 6 or order is None:
        return False
    original = get_integer(data, start + 2, 4, "MM")
    session.byte_order = order
    if session.verbose is not None:
        shown = directory.tag_name or directory.name
        session.verbose.directory(shown, size=directory.length)
    if session.page is not None:
        session.page.show(directory.data_position + start, 6, "Adobe SR2 data")
    shift = directory.data_position + start + 6 - original
    inner = Directory(
        data=data,
        start=start + 6,
        length=directory.length - 6,
        data_position=directory.data_position - shift,
        base=directory.base + shift,
        name="AdobeSR2",
        parent=directory.name,
    )
    return process_directory(session, inner, table)


def process_adobe_crw(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read the tags of a CRW file, without its directories. Source: sub ProcessAdobeCRW."""
    data, position = directory.data, directory.start
    end = position + directory.length
    session.byte_order = "MM"
    order = _ORDERS.get(data[position : position + 2])
    if directory.length < 4 or order is None:
        return False
    notes = CanonRawNotes(session) if session.has_option("MakerNotes") else None
    count = get_integer(data, position + 2, 2, "MM")
    if session.verbose is not None:
        session.verbose.directory(directory.name, count, directory.length)
    position += 4
    for index in range(count):
        tag, size = get_integer(data, position, 2, "MM"), get_integer(data, position + 2, 4, "MM")
        if position + 6 > end or position + 6 + size > end:
            session.warn("Truncated CRW notes")
            break
        position += 6
        content, tag_id = data[position : position + size], tag & 0x3FFF
        choice = session.choose(table, str(tag_id), content.decode("latin-1"))
        info = choice if isinstance(choice, TagInfo) else None
        name, items = CRW_FORMATS.get(tag >> 8 & 0x38, ""), 0
        if info is not None:
            name, items = info.text("Format") or name, info.number("Count")
        if not items and tag & 0x4000 and name and name != "string":
            # a value that was inside the directory entry
            items = 1
        items = items or (size // FORMAT_SIZES[name] if name else 0)
        session.byte_order = order
        value, _ = read_value(content, 0, name or "undef", items or None, size, order)
        handle_tag(
            session,
            table,
            str(tag_id),
            value,
            data=data,
            start=position,
            size=size,
            data_position=directory.data_position,
            index=index,
            info=info,
        )
        if notes is not None:
            notes.add(tag_id, info, name or "undef", items, content)
        if tag_id == _CRW_DESCRIPTION:
            # the second one of these belongs to another directory, but those are lost
            session.fields["DIR_NAME"] = "ImageDescription"
        session.byte_order = "MM"
        position += size
    else:
        if position < end:
            session.warn(f"{end - position} extra bytes at end of CRW notes")
    if notes is not None:
        session.byte_order = order
        notes.store()
    return True


def process_adobe_mrw(session: Session, directory: Directory, _table: TagTable) -> bool:
    """Read the segments of an MRW file, with the header that they had. Source: ProcessAdobeMRW."""
    size = directory.length - 4
    start = directory.start + 4
    header = b"\0MRM" + (size & 0xFFFFFFFF).to_bytes(4)
    # for Perl, a size less than zero is how much there is after the end
    end = start + size if size >= 0 else size
    return read_mrw(session, header + directory.data[start:end])


def process_adobe_raf(session: Session, directory: Directory, _table: TagTable) -> bool:
    """Read the directories of a RAF file. Source: sub ProcessAdobeRAF."""
    data, position = directory.data, directory.start
    end = position + directory.length
    order = _ORDERS.get(data[position : position + 2]) if directory.length >= 2 else None
    if order is None:
        session.warn("Invalid DNG RAF data")
        return False
    session.byte_order = order
    position += 2
    if session.verbose is not None:
        session.verbose.directory(directory.name, size=directory.length)
    number, is_first, is_damaged = 0, True, False
    while position + 4 <= end:
        size = get_integer(data, position, 4, order)
        position += 4 + size
        if not size:
            break
        if is_first:
            # this is the table with the places in the file that was converted
            is_first = False
            continue
        session.set_group1(f"RAF{number or ''}")
        is_damaged |= not read_raf_directory(session, data, position - size)
        session.set_group1("")
        session.byte_order = order
        number = (number or 1) + 1
    if is_damaged:
        session.warn("Possibly corrupt RAF information")
    return True


def process_original_raw(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read the parts of the original file: images, resources, types. Source: ProcessOriginalRaw."""
    data = directory.data[directory.start : directory.start + directory.length]
    session.byte_order = "MM"
    position, problem = 0, ""
    for number in range(_ORIGINAL_PARTS):
        if position + 4 > len(data):
            break
        if not (length := get_integer(data, position, 4, "MM")):
            position += 4
            continue
        info = table.tags(str(number))[0]
        if number & 2:
            # the type of the file, or the program that made it
            value = data[position : position + 4].decode("latin-1")
            position += 4
        else:
            blocks = (length + _ORIGINAL_BLOCK - 1) // _ORIGINAL_BLOCK
            header = position + 4 * (blocks + 2)
            end = position + get_integer(data, header - 4, 4, "MM")
            is_wanted = session.wants_data(info.name)
            if header > len(data) or (end > len(data) and not is_wanted):
                problem = "Bad OriginalRawFileData"
                break
            value = f"Binary data {end - position} bytes"
            if is_wanted:
                value, position, bad_image = _original_image(data, position, blocks)
                problem = bad_image or problem
            else:
                position = end
        session.found(info, value)
    if problem:
        session.warn(problem)
    return True


def _original_image(data: bytes, start: int, blocks: int) -> tuple[str, int, str]:
    """Return an image, or the part before a damaged block, with where it ends and a problem."""
    places = [start + get_integer(data, start + 4 * n, 4, "MM") for n in range(1, blocks + 2)]
    image = b""
    for first, last in pairwise(places):
        if first >= last or last > len(data):
            return image.decode("latin-1"), last, "Bad compressed RAW image"
        inflater = zlib.decompressobj()
        with suppress(zlib.error):
            part = inflater.decompress(data[first:last])
        if not inflater.eof:
            return image.decode("latin-1"), last, "Error inflating compressed RAW image"
        image += part
    return image.decode("latin-1"), places[-1], ""
