"""Read a TIFF structure: a TIFF file, or the EXIF block of another file.

Source: ../exiftool/lib/Image/ExifTool.pm, sub ProcessTIFF.
"""

from __future__ import annotations

lazy from exifmodern.table_engine.bigtiff import add_page_count, read_bigtiff
lazy from exifmodern.table_engine.directories import Directory, process_directory
lazy from exifmodern.table_engine.exif_page import show_tiff_header
lazy from exifmodern.table_engine.file_types import (
    override_file_type,
    set_file_type,
    types_of_extension,
)
lazy from exifmodern.table_engine.geotiff import read_geotiff
lazy from exifmodern.table_engine.jpeg import read_jpeg_data
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable, tag_table
lazy from exifmodern.table_engine.trailers import read_other_trailers
lazy from exifmodern.table_engine.values import ByteOrder, FileData, get_integer

_MARKERS = {b"II": "II", b"MM": "MM"}
PANASONIC_MAGIC = 0x55
_HEADER_SIZE = 8
_PANASONIC_TABLE = "Image::ExifTool::PanasonicRaw::Main"
_EXIF_TABLE = "Image::ExifTool::Exif::Main"
_EXIF_READER = "Image::ExifTool::Exif::ProcessExif"


def read_tiff(session: Session, data: bytes, base: int = 0, file: FileData | None = None) -> bool:
    """Read all directories. ``data`` is at ``base`` in the file.

    ``file`` is given when values may lie outside ``data``.
    """
    order = data[:2]
    if order not in _MARKERS or len(data) < 8:
        return False
    if session.page is None:
        return _read_tiff(session, data, base, file)
    with session.page.exif_at(base):
        show_tiff_header(session.page, data, base, "IFD0")
        return _read_tiff(session, data, base, file)


def _read_tiff(session: Session, data: bytes, base: int, file: FileData | None) -> bool:
    session.byte_order = "II" if data.startswith(b"II") else "MM"
    session.fields["ExifByteOrder"] = session.byte_order
    is_panasonic = get_integer(data, 2, 2, session.byte_order) == PANASONIC_MAGIC
    table = _PANASONIC_TABLE if is_panasonic else _EXIF_TABLE
    file_type = session.text("FileType")
    if session.exif_block is None:
        # of a file, ExifTool keeps just the header, unless there is only EXIF in it
        session.exif_block = data if file_type == "EXIF" else data[:_HEADER_SIZE]
        session.exif_position = base
    start = get_integer(data, 4, 4, session.byte_order)
    available = len(data) if file is None else len(file) - base
    directory = Directory(
        data=data,
        start=start,
        length=max(0, available - start),
        base=base,
        name="IFD0",
        file=file,
        # right after the header of a file, ExifTool does not notice when it is read again
        may_repeat=file is not None and start == _HEADER_SIZE and file_type != "EXIF",
    )
    success = process_directory(session, directory, tag_table(table))
    read_geotiff(session)
    return success


# ExifTool can store a file that has nothing but EXIF as a tag
_MAX_EXIF_SIZE = 64 * 1024 * 1024
_TIFF, _BIG_TIFF, _DCP = 0x2A, 0x2B, 0x4352
_ORF = frozenset({0x4F52, 0x5352})
_HD_PHOTO = 0xBC
RW2_SIGNATURE = bytes.fromhex("88e774d8f8251d4d947a6e77822b5d6a")
_CANON_1D_SIGNATURE = b"\xba\xb0\xac\xbb"


def read_tiff_file(session: Session, file: FileData, extension: str) -> bool:
    """Read a TIFF file, or a raw file of the same structure.

    Source: ExifTool.pm, sub DoProcessTIFF.
    """
    head = file[0:24]
    order = _MARKERS.get(head[:2])
    if order is None or len(head) < 8:
        return False
    session.byte_order = "II" if order == "II" else "MM"
    magic = get_integer(head, 2, 2, session.byte_order)
    start = get_integer(head, 4, 4, session.byte_order)
    # there may be a signature after the header, so that has to be there
    if start < 8 or (magic == _TIFF and start >= 16 and len(head) < 16):
        return False
    # the type that the extension tells comes first
    named = session.text("FILE_TYPE")
    if named == "TIFF" and types_of_extension(extension):
        named = extension
    kind = kind_of_tiff(head, magic, order, named)
    if kind == "HDP" and named == "TIFF" and head[3] > 1:
        problem = f"Windows HD Photo version {head[3]} files not yet supported"
        session.add_extra_tag("Error", problem)
        return True
    has_signature = kind in {"CR2", "Canon 1D RAW"} or head[8:16] == b"ExifMeta"
    if session.page is not None and has_signature and start >= 16:
        session.page.show(8, 8, f"[{kind} header]")
    elif session.page is not None and head[8:24] == RW2_SIGNATURE and magic == PANASONIC_MAGIC:
        session.page.show(8, 16, "[RW2/RWL header]")
    if kind == "BTF":
        if read_bigtiff(session, file, extension):
            return True
        kind = "TIFF"
    if kind == "ARW":
        low = session.fields["LOW_PRIORITY_DIR"]
        session.fields["LOW_PRIORITY_DIR"] = {**(low if isinstance(low, dict) else {}), "IFD1": 1}
    if kind in {"EXIF", "ORF"}:
        set_file_type(session, extension, kind)
    # one inside another file has the type of that
    if session.tags.get("FileType") is None:
        is_raw = "RAW" in kind or types_of_extension(kind)[:1] == ("TIFF",)
        set_file_type(session, extension, kind if is_raw else "")
    session.add_extra_tag("ExifByteOrder", order)
    session.fields["TIFF_TYPE"] = kind
    # each directory and each value comes from the file when it is needed. The rest is the image.
    size = _MAX_EXIF_SIZE if session.text("FileType") == "EXIF" else _HEADER_SIZE
    read_tiff(session, file[0:size], file=file)
    first = read_other_trailers(session, len(file))
    if session.page is not None and session.page.known_trailer is not None:
        # what is after the image, but before those with a signature
        name, start = session.page.known_trailer
        if first > start:
            session.page.show(start, first - start, f"[{name}]")
    if session.text("DNGVersion") and session.text("FileType") not in {"DNG", "GPR"}:
        session.fields["TIFF_TYPE"] = "DNG"
        override_file_type(session, "DNG")
    if session.text("TIFF_TYPE") == "TIFF":
        add_page_count(session)
    if session.text("TIFF_TYPE") == "NRW" and "NEFLinearizationTable" in session.tags:
        session.fields["TIFF_TYPE"] = "NEF"
        override_file_type(session, "NEF")
    data_start = session.text("A100DataOffset")
    if session.wants_image_hash and data_start:
        session.hash_image(file[int(data_start) : len(file)], "A100")
    return True


def kind_of_tiff(head: bytes, magic: int, order: str, named: str) -> str:
    """Return the type of a file from its start, and from the type that its name tells."""
    if magic == _TIFF and head[8:16] == b"ExifMeta":
        return "EXIF"
    if magic == _TIFF and head[8:12] == b"CR\2\0":
        return "CR2"
    if magic == _TIFF and head[8:12] == _CANON_1D_SIGNATURE:
        return "Canon 1D RAW"
    if magic == PANASONIC_MAGIC and named in {"RAW", "RW2", "RWL", "TIFF"}:
        if head[8:24] != RW2_SIGNATURE:
            return "RAW"
        return named if named == "RWL" else "RW2"
    if named != "TIFF":
        return named
    if magic == _BIG_TIFF:
        return "BTF"
    if magic in _ORF:
        return "ORF"
    if magic == _DCP:
        return "DCP"
    return "HDP" if order == "II" and magic & 0xFF == _HD_PHOTO else named


def process_tiff(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read a TIFF structure inside another one. Source: ExifTool.pm, sub ProcessTIFF."""
    if session.page is None:
        return _read_inner_tiff(session, directory, table)
    with session.page.exif_at(directory.base):
        return _read_inner_tiff(session, directory, table)


def _read_inner_tiff(session: Session, directory: Directory, table: TagTable) -> bool:
    end = directory.start + directory.length
    data = directory.data[directory.start : end]
    is_in_memory = directory.file is None and bool(directory.data)
    if is_in_memory and session.verbose is not None and session.verbose.is_nested:
        session.verbose.directory("TIFF")
    if session.exif_block is None:
        # ExifTool keeps this before it looks whether it is EXIF
        session.exif_block = data
        session.exif_position = directory.base + session.base
    order = _MARKERS.get(data[:2])
    if order is None or len(data) < 8:
        return False
    byte_order: ByteOrder = "II" if order == "II" else "MM"
    file_type = directory.parent or session.text("TIFF_TYPE")
    if file_type == "APP1" and get_integer(data, 2, 2, byte_order) != _TIFF:
        session.warn("Invalid magic number in EXIF TIFF header")
    if get_integer(data, 4, 4, byte_order) < 8:
        return False
    if directory.parent:
        # where the structure was found decides about some tags of raw files
        session.fields["TIFF_TYPE"] = directory.parent
    outer_order = session.byte_order
    session.byte_order = "II" if order == "II" else "MM"
    if table.group(0) == "EXIF":
        session.add_extra_tag("ExifByteOrder", order)
        session.fields["ExifByteOrder"] = order
    start = get_integer(data, 4, 4, session.byte_order)
    name = _directory_name(directory.name, table)
    if session.page is not None:
        show_tiff_header(session.page, data, directory.base, name)
    inner = Directory(
        data=data,
        start=start,
        length=max(0, len(data) - start),
        # ExifTool does not add where the structure starts in the data around it
        base=directory.base,
        name=name,
        tag_info=directory.tag_info,
        follows_links=directory.follows_links,
    )
    process_directory(session, inner, table, _EXIF_READER)
    read_geotiff(session)
    session.byte_order = outer_order
    # ExifTool counts a structure with a valid header as read, whatever is in it
    return True


def _directory_name(name: str, table: TagTable) -> str:
    if table.group(0) == "MakerNotes":
        return "MakerNotes"
    if table.group(0) != "EXIF":
        return table.group(1)
    # CR3 files have these two at the top level
    return name if name in {"ExifIFD", "GPS"} else "IFD0"


def process_sub_tiff(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read a TIFF structure as a document of its own. Source: ExifTool.pm, sub ProcessSubTIFF."""
    with session.new_document():
        if directory.file is None:
            return process_tiff(session, directory, table)
        if session.page is None:
            return _read_tiff_in_file(session, directory, directory.file, table)
        with session.page.exif_at(directory.base):
            return _read_tiff_in_file(session, directory, directory.file, table)


def _read_tiff_in_file(
    session: Session, directory: Directory, file: FileData, table: TagTable
) -> bool:
    """Read a structure in a file, with values that can be behind its end."""
    head = file[directory.base : directory.base + _HEADER_SIZE]
    order = _MARKERS.get(head[:2])
    if len(head) < _HEADER_SIZE or order is None:
        return False
    session.byte_order = "II" if order == "II" else "MM"
    start = get_integer(head, 4, 4, session.byte_order)
    if start < _HEADER_SIZE:
        return False
    session.add_extra_tag("ExifByteOrder", order)
    session.fields |= {"ExifByteOrder": order, "TIFF_TYPE": directory.parent}
    if session.page is not None:
        show_tiff_header(session.page, head, directory.base, "IFD0")
    inner = Directory(
        data=head,
        start=start,
        length=len(head) - start,
        base=directory.base,
        name="IFD0",
        parent=directory.parent,
        file=file,
    )
    process_directory(session, inner, table, _EXIF_READER)
    read_geotiff(session)
    if session.file is not None:
        read_other_trailers(session, len(session.file))
    return True


def process_jpg_from_raw(session: Session, directory: Directory, _table: TagTable) -> bool:
    """Read the EXIF of the JPEG inside a Panasonic raw file, as a document of its own.

    Source: PanasonicRaw.pm, sub ProcessJpgFromRaw.
    """
    data = directory.data[directory.start : directory.start + directory.length]
    order = session.byte_order
    types = {name: session.fields[name] for name in ("FILE_TYPE", "TIFF_TYPE")}
    session.fields |= {"FILE_TYPE": "JPEG", "TIFF_TYPE": "APP1"}
    base = session.base
    session.fields["BASE"] = directory.address
    verbose = session.verbose
    with session.new_document():
        if verbose is not None:
            verbose.indent = "  "
            verbose.say(f"--- DOC1:JpgFromRaw {'-' * 56}")
        if session.page is not None:
            # its offsets are shown as those of an image alone
            session.page.base_fudge = session.base
        # without a proper start, ExifTool reads the segments all the same
        read_jpeg_data(session, data)
        if session.page is not None:
            session.page.base_fudge = 0
        if verbose is not None:
            verbose.say("-" * 76)
    session.fields["BASE"] = base
    session.fields |= types
    session.byte_order = order
    return True
