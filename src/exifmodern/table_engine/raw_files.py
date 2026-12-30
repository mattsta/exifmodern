"""Read raw image files with a structure of their own: FujiFilm RAF, Minolta MRW, Kyocera RAW.

Source: ../exiftool/lib/Image/ExifTool/FujiFilm.pm, subs ProcessRAF, ProcessFujiDir and
ProcessMRAW; MinoltaRaw.pm, sub ProcessMRW; KyoceraRaw.pm; Sony.pm, sub ProcessPMP.
"""

from __future__ import annotations

lazy import struct

lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
    VmValue,
)
lazy from exifmodern.table_engine.directories import (
    Directory,
    handle_tag,
    process_directory,
    read_directory,
    sub_table,
)
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.jpeg import read_embedded_jpeg
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, tag_table
lazy from exifmodern.table_engine.tiff import process_tiff
lazy from exifmodern.table_engine.values import FileData, get_integer, read_value

_PREFIX = "Image::ExifTool::"
_MAX_DIRECTORY = 0x1000000


# --- FujiFilm ---------------------------------------------------------------------------------


def is_raf(file: FileData) -> bool:
    header = file[0:0x70]
    start, size = int.from_bytes(header[84:88]), int.from_bytes(header[88:92])
    # the image has to be there
    is_whole = not start or len(file[start : start + size]) == size
    return len(header) == 0x70 and not start & 0x8000 and is_whole


def read_raf(session: Session, file: FileData, base: int = 0) -> bool:
    """Read a RAF file: a JPEG image, a list of tags, and one or two TIFF structures."""
    header = file[base : base + 0x70]
    if len(header) < 0x70 or not header.startswith(b"FUJIFILM"):
        return False
    jpeg_start, jpeg_size = struct.unpack_from(">II", header, 84)
    if jpeg_start & 0x8000:
        return False
    image = file[jpeg_start + base : jpeg_start + base + jpeg_size] if jpeg_start else b""
    if jpeg_start and len(image) < jpeg_size:
        return False
    session.byte_order = "MM"
    first = Directory(data=header, length=len(header), name="RAFHeader", base=base)
    process_directory(session, first, tag_table(f"{_PREFIX}FujiFilm::RAFHeader"))
    if jpeg_start:
        read_embedded_jpeg(session, image, jpeg_start + base)
        session.add_extra_tag("PreviewImage", ScalarReferenceValue(image.decode("latin-1")))
    raf_number = ifd_number = 0
    is_damaged = False
    for offset in (0x48, 0x5C, 0x64, 0x78, 0x80):
        if jpeg_start and offset >= jpeg_start:
            break
        pointer = file[offset + base : offset + base + 8]
        if not pointer:
            is_damaged = True
            break
        start, size = struct.unpack(">II", pointer.ljust(8, b"\0"))
        if not start:
            continue
        start += base
        if offset in {0x64, 0x80}:
            session.set_group1(f"FujiIFD{ifd_number or ''}")
            if not _read_fuji_ifd(session, file, start) and session.wants_image_hash:
                session.hash_image(file[start : start + size], "raw", size)
            session.set_group1("")
            ifd_number = (ifd_number or 1) + 1
        elif offset == 0x48:
            _read_m_raw(session, file, start, int.from_bytes(header[76:80]))
        else:
            session.set_group1(f"RAF{raf_number or ''}")
            if read_raf_directory(session, file, start):
                raf_number = (raf_number or 1) + 1
            else:
                is_damaged = True
            session.set_group1("")
    if is_damaged:
        session.warn("Possibly corrupt RAF information")
    return True


def _read_fuji_ifd(session: Session, file: FileData, start: int) -> bool:
    head = file[start : start + 8]
    if head[:4] not in {b"II*\0", b"MM\0*"}:
        return False
    data = file[start : min(len(file), start + _MAX_DIRECTORY)]
    directory = Directory(data=data, length=len(data), base=start, file=file, name="")
    order = session.byte_order
    was_read = process_tiff(session, directory, tag_table(f"{_PREFIX}FujiFilm::IFD"))
    session.byte_order = order
    return was_read


def read_raf_directory(session: Session, file: FileData, start: int) -> bool:
    """Source: FujiFilm.pm, sub ProcessFujiDir."""
    table = tag_table(f"{_PREFIX}FujiFilm::RAF")
    count = int.from_bytes(file[start : start + 4])
    if count >= 256 or start + 4 > len(file):
        return False
    session.byte_order = "MM"
    position, verbose = start + 4, session.verbose
    with session.directory("RAF"):
        if verbose is not None:
            verbose.directory("Fuji", count)
        for index in range(count):
            header = file[position : position + 4]
            if len(header) < 4:
                return False
            tag, size = struct.unpack(">HH", header)
            position += 4
            data = file[position : position + size]
            if not data:
                return False
            choice = session.choose(table, str(tag))
            info = choice if isinstance(choice, TagInfo) else None
            value: VmValue = ScalarReferenceValue(data.decode("latin-1"))
            if info is not None and (name := info.text("Format")):
                count_wanted = info.number("Count") or None
                value, _rational = read_value(data, 0, name, count_wanted, len(data), "MM")
            elif size == 4 and len(data) == 4:
                value = int.from_bytes(data)
            if value is not None:
                handle_tag(
                    session,
                    table,
                    str(tag),
                    value,
                    data=data,
                    size=size,
                    info=info,
                    index=index,
                    data_position=position,
                )
            position += size
    return True


def _read_m_raw(session: Session, file: FileData, start: int, size: int) -> None:
    if (shown := session.tags.get("FileType")) is not None:
        shown.raw = f"{session.text('FileType')} (M-RAW)"
    data = file[start : start + size]
    if len(data) != size:
        session.warn("Error reading M-RAW header")
        return
    directory = Directory(data=data, length=size, data_position=start, name="M-RAW")
    process_directory(session, directory, tag_table(f"{_PREFIX}FujiFilm::MRAW"))


def process_m_raw(session: Session, directory: Directory, table: TagTable) -> bool:
    data = directory.data
    if session.text("DOC_NUM"):
        return True
    if len(data) < 44:
        session.warn("Short M-RAW header")
        return False
    if not data.startswith(b"FUJIFILMM-RAW  "):
        session.warn("Bad M-RAW header")
        return False
    verbose = session.verbose
    if verbose is not None:
        verbose.directory(f"M-RAW {data[16:20].decode('latin-1')}", size=len(data))
    session.byte_order = "MM"
    size, count = struct.unpack_from(">HH", data, 40)
    position, number = 44, 0
    while (end := position + 16 + size) <= len(data):
        raf_start, raf_length = struct.unpack_from(">QQ", data, position)
        position += 16
        if number:
            session.fields["DOC_NUM"] = session.next_document()
        if verbose is not None:
            verbose.note(f"(Raw image {number} parameters: {size} bytes, {count} entries)")
        for _tag in range(count):
            if position + 4 > end:
                break
            tag, length = struct.unpack_from(">HH", data, position)
            position += 4
            if position + length > end:
                break
            handle_tag(
                session,
                table,
                str(tag),
                data=data,
                start=position,
                size=length,
                data_position=directory.data_position,
            )
            position += length
        if raf_start and session.option("ExtractEmbedded") and session.file:
            if verbose is not None:
                place = f"Start=0x{raf_start:x}, Length=0x{raf_length:x}"
                verbose.note(f"(RAW image {number} data: {place})")
            read_raf(session, session.file, raf_start)
            session.byte_order = "MM"
        if not size:
            break
        number += 1
    session.fields.pop("DOC_NUM", None)
    return True


# --- Minolta ----------------------------------------------------------------------------------


def process_mrw(session: Session, directory: Directory, _table: TagTable) -> bool:
    """Read an MRW structure, which other files may contain."""
    return read_mrw(session, directory.data, directory.start)


def read_mrw(session: Session, file: FileData, start: int = 0) -> bool:
    header = file[start : start + 8]
    if len(header) < 8 or header[:4] not in {b"\0MRM", b"\0MRI"}:
        return False
    order = session.byte_order = "MM" if header[3:4] == b"M" else "II"
    table = tag_table(f"{_PREFIX}MinoltaRaw::Main")
    position = start + 8
    end = position + get_integer(header, 4, 4, order)
    verbose = session.verbose
    if verbose is not None:
        verbose.say(f"  [MRW Data Offset: 0x{end - start:x}]")
    while position < end:
        entry = file[position : position + 8]
        if len(entry) < 8:
            break
        position += 8
        tag, size = entry[:4].decode("latin-1"), get_integer(entry, 4, 4, order)
        if verbose is not None:
            verbose.say(f"MRW {verbose.printable(tag)} segment ({size} bytes):")
            shown = file[position : position + size]
            if verbose.level > 2 and len(shown) < size:
                break
            verbose.dump(shown)
        choice = session.choose(table, tag)
        if isinstance(choice, TagInfo) and choice.sub_directory is not None:
            session.fields["MRW_WrongBase"] = -position
            data = file[position : position + size]
            if len(data) < size:
                break
            segment = Directory(
                data=data,
                length=size,
                data_position=position,
                name=choice.name,
                tag_name=choice.name,
                tag_info=choice,
                parent="MRW",
            )
            reader = choice.sub_directory.get("ProcessProc", "")
            process_directory(session, segment, sub_table(choice, table), reader)
            session.byte_order = order
        position += size
    if position != end:
        session.warn("MRW format error")
    if session.wants_image_hash and not session.text("A100DataOffset"):
        session.hash_image(file[position : len(file)], "raw")
    return True


# --- others -----------------------------------------------------------------------------------


def read_kyocera_raw(session: Session, file: FileData, extension: str) -> bool:
    header = file[0:156]
    if len(header) < 156 or header[0x19:0x20] != b"ARECOYK":
        return False
    set_file_type(session, extension)
    session.byte_order = "MM"
    directory = Directory(data=header, length=len(header))
    return process_directory(session, directory, tag_table(f"{_PREFIX}KyoceraRaw::Main"))


def read_pmp(session: Session, file: FileData) -> bool:
    """Read an image of the Sony DSC-F1: a header, and a JPEG image."""
    header = file[0:128]
    if len(header) < 128 or header[8:12] != b"\0\0\0\x7c" or header[124:] != b"\xff\xd8\xff\xdb":
        return False
    session.byte_order = "MM"
    session.add_extra_tag("Make", "Sony")
    session.add_extra_tag("Model", "DSC-F1")
    directory = Directory(data=header, length=len(header), name="PMP")
    process_directory(session, directory, tag_table(f"{_PREFIX}Sony::PMP"))
    read_embedded_jpeg(session, file[124 : len(file)], 124, shown_from=124)
    return True


def is_dss(file: FileData) -> bool:
    return len(file) > 68 and file[0:4] in {b"\x02dss", b"\x03ds2"}


def read_dss(session: Session, file: FileData) -> bool:
    data = file[0:898]
    directory = Directory(data=data, length=len(data), name="DSS", may_repeat=True)
    return read_directory(session, directory, tag_table(f"{_PREFIX}Olympus::DSS"))
