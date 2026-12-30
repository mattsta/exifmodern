"""Read bitmap formats, and others whose metadata is one block at the start of the file.

Each reader names its source, a sub in a module of ../exiftool/lib/Image/ExifTool.
"""

from __future__ import annotations

lazy import re

lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
)
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import (
    Directory,
    handle_tag,
    process_directory,
    read_directory,
)
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.pict import read_commands
lazy from exifmodern.table_engine.seal import read_seal
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import tag_table
lazy from exifmodern.table_engine.values import FileData, Stream, get_integer, read_value

_PREFIX = "Image::ExifTool::"


def _read_block(
    session: Session, table_name: str, data: bytes, position: int = 0, name: str = ""
) -> None:
    directory = Directory(data=data, length=len(data), data_position=position, name=name)
    process_directory(session, directory, tag_table(f"{_PREFIX}{table_name}"))


def _read_header(session: Session, table_name: str, data: bytes, position: int = 0) -> bool:
    """Read a block that is not a directory to ExifTool."""
    directory = Directory(data=data, length=len(data), data_position=position)
    return read_directory(session, directory, tag_table(f"{_PREFIX}{table_name}"))


# --- BMP ----------------------------------------------------------------------------------------

_OLD_HEADERS, _NEWEST_HEADER = frozenset({12, 16, 64}), 124
_EMBEDDED_IMAGES = {4: "EmbeddedJPG", 5: "EmbeddedPNG"}


def read_bmp(session: Session, file: FileData, extension: str) -> bool:
    """Source: BMP.pm, sub ProcessBMP."""
    start = file[0:18]
    if len(start) < 18 or not start.startswith(b"BM"):
        return False
    session.byte_order = "II"
    length = get_integer(start, 14, 4, "II")
    header = file[14 : 14 + length] if length < 1000000 else b""
    if len(header) < length or not (length in {12, 16} or length >= 40):
        return False
    set_file_type(session, extension)
    _read_block(session, "BMP::OS2" if length in _OLD_HEADERS else "BMP::Main", header)
    extra = tag_table(f"{_PREFIX}BMP::Extra")
    end = 14 + length
    image_size = int(session.text("BMPImageLength") or 0)
    tag = _EMBEDDED_IMAGES.get(int(session.text("BMPCompression") or 0))
    if tag and image_size and (image := session.binary_data(tag, end, image_size)) is not None:
        handle_tag(session, extra, tag, image)
    offset = int(session.text("BMPProfileOffset") or 0)
    if length == _NEWEST_HEADER and offset:
        # it counts from the header, not from the start of the file
        position, size = offset + 14, int(session.text("BMPProfileSize") or 0)
        profile = file[position : position + size]
        if len(profile) < size:
            session.warn("Error loading profile data", 1)
        elif session.text("BMPColorSpace") == "LINK":
            name = decode_text(profile.rstrip(b"\0").decode("latin-1"), "Latin", "II")
            handle_tag(session, extra, "LinkedProfileName", name, size=size, data_position=position)
        else:
            text = profile.decode("latin-1")
            handle_tag(session, extra, "ICC_Profile", text, size=size, data_position=position)
    return True


# --- PPM ----------------------------------------------------------------------------------------

_PPM_TYPES = ("PPM", "PBM", "PGM")
_COMMENT_RE = rb" ?((?:.*[\n\r]+)(?:#.*[\n\r]+)*)\s*"


def read_ppm(session: Session, file: FileData, extension: str) -> bool:
    """Source: PPM.pm, sub ProcessPPM."""
    data = file[0:0x10000]
    match = re.match(rb"P([1-6])\s+", data)
    if match is None:
        return False
    kind = _PPM_TYPES[int(match[1]) % 3]
    position, comment = match.end(), b""
    comment, position = _ppm_comment(data, position)
    size = re.compile(rb"(\d+)\s+(\d+)\s+").match(data, position)
    if size is None:
        return False
    values, end = {"ImageWidth": int(size[1]), "ImageHeight": int(size[2])}, size.end()
    if kind != "PBM":
        more, position = _ppm_comment(data, size.end())
        comment += more
        largest = re.compile(rb"(\d+)\s").match(data, position)
        if largest is None:
            return False
        values["MaxVal"], end = int(largest[1]), largest.end()
    set_file_type(session, extension, kind)
    if session.verbose is not None:
        session.verbose.say(f"{kind} header ({end} bytes):", above=2)
        session.verbose.dump(data, 0, end)
    if comment:
        text = re.sub(rb"^# ?", b"", comment, flags=re.MULTILINE).rstrip(b"\n\r")
        if text.startswith(b"<seal seal="):
            read_seal(session, text)
        else:
            session.add_extra_tag("Comment", text.decode("latin-1"))
    for name, value in values.items():
        session.add_extra_tag(name, value)
    return True


def _ppm_comment(data: bytes, position: int) -> tuple[bytes, int]:
    """Return the lines of a comment, and where the header goes on."""
    if data[position : position + 1] != b"#":
        return b"", position
    match = re.compile(_COMMENT_RE).match(data, position + 1)
    return (b"", position) if match is None else (match[1], match.end())


# --- icons, PCX and Photo CD ----------------------------------------------------------------------


def read_icon(session: Session, file: FileData, extension: str) -> bool:
    """Source: ICO.pm, sub ProcessICO."""
    head = file[0:6]
    if not re.match(rb"\0\0[\x01\x02]\0[^0]\0", head, re.DOTALL):
        return False
    set_file_type(session, extension, "ICO" if head[2] == 1 else "CUR")
    session.byte_order = "II"
    table, count = tag_table(f"{_PREFIX}ICO::Main"), get_integer(head, 4, 2, "II")
    handle_tag(session, table, "4", count)
    for index in range(count):
        entry = file[6 + index * 16 : 22 + index * 16]
        if len(entry) < 16:
            session.warn("Truncated file")
            break
        session.fields["DOC_NUM"] = session.next_document()
        handle_tag(session, table, "6", entry.decode("latin-1"))
    session.fields.pop("DOC_NUM", None)
    return True


_PCX_START = re.compile(rb"\x0a[\0-\x05]\x01[\x01\x02\x04\x08].{64}[\0-\x02]", re.DOTALL)


def read_pcx(session: Session, file: FileData, extension: str) -> bool:
    """Source: PCX.pm, sub ProcessPCX."""
    header = file[0:0x50]
    if len(header) < 0x50 or not _PCX_START.match(header):
        return False
    session.byte_order = "II"
    set_file_type(session, extension)
    _read_header(session, "PCX::Main", header)
    return True


def read_photo_cd(session: Session, file: FileData, extension: str) -> bool:
    """Source: PhotoCD.pm, sub ProcessPCD."""
    block = file[2048:4096]
    if len(block) < 2048 or not block.startswith(b"PCD_IPI"):
        return False
    session.byte_order = "MM"
    set_file_type(session, extension)
    _read_header(session, "PhotoCD::Main", block, 4096)
    return True


# --- PICT ---------------------------------------------------------------------------------------


def read_pict(session: Session, file: FileData, extension: str) -> bool:
    """Source: PICT.pm, sub ProcessPICT."""
    resolution, version, first_command = None, 2, 40
    for start in (0, 512):
        head = file[start : start + 40]
        if len(head) < 12:
            return False
        code = get_integer(head, 10, 2, "MM")
        if code == 0x1101:
            version, first_command = 1, 12
            break
        if code == 0x11 and head[12:18] == b"\x02\xff\x0c\0\xff\xff" and len(head) == 40:
            break
        if code == 0x11 and head[12:18] == b"\x02\xff\x0c\0\xff\xfe" and len(head) == 40:
            resolution = [read_value(head, at, "fixed32s", 1, 4, "MM")[0] for at in (20, 24)]
            break
    else:
        return False
    top, left, bottom, right = (
        int.from_bytes(head[at : at + 2], signed=True) for at in range(2, 10, 2)
    )
    width, height = right - left, bottom - top
    if width <= 0 or height <= 0:
        return False
    session.byte_order = "MM"
    if resolution is not None:
        across, down = (float(value) if value else 0 for value in resolution)
        if not across or not down:
            return False
        width = int(width * across / 72 + 0.5)
        height = int(height * down / 72 + 0.5)
    set_file_type(session, extension)
    session.add_extra_tag("ImageWidth", width)
    session.add_extra_tag("ImageHeight", height)
    if resolution is not None:
        session.add_extra_tag("XResolution", resolution[0])
        session.add_extra_tag("YResolution", resolution[1])
    if session.shows_unknown:
        is_extended = resolution is not None
        read_commands(session, file, start + first_command, version, is_extended=is_extended)
    return True


# --- one block of data --------------------------------------------------------------------------


def read_moi(session: Session, file: FileData, extension: str) -> bool:
    """Source: MOI.pm, sub ProcessMOI."""
    header = file[0:256]
    if len(header) < 256 or not header.startswith(b"V6"):
        return False
    if get_integer(header, 2, 4, "MM") != len(file):
        return False
    set_file_type(session, extension)
    session.byte_order = "MM"
    _read_header(session, "MOI::Main", header)
    return True


def read_dpx(session: Session, file: FileData, extension: str) -> bool:
    """Source: DPX.pm, sub ProcessDPX."""
    header = file[0:2080]
    if len(header) < 2080 or header[:4] not in {b"SDPX", b"XPDS"}:
        return False
    order = session.byte_order = "MM" if header.startswith(b"SDPX") else "II"
    set_file_type(session, extension)
    length = get_integer(header, 24, 4, order) + get_integer(header, 28, 4, order)
    if length != 2048:
        session.warn(f"Unexpected DPX header length ({length})")
    _read_block(session, "DPX::Main", header)
    return True


_ICC_CLASSES = frozenset(
    {b"scnr", b"mntr", b"prtr", b"link", b"spac", b"abst", b"nmcl", b"nkpf", b"cenc", b"mid "}
    | {b"mlnk", b"mvis"}
)


_COLOUR_SPACE = re.compile(
    rb"XYZ |Lab |Luv |YCbr|Yxy |RGB |GRAY|HSV |HLS |CMYK|CMY |[2-9A-F]CLR|nc..|\0{4}"
)


def read_icc_file(session: Session, file: FileData, extension: str) -> bool:
    """Source: ICC_Profile.pm, sub ProcessICC."""
    head = file[0:24]
    if not is_icc_profile(head):
        return False
    set_file_type(session, extension)
    size = get_integer(head, 0, 4, "MM")
    if size < 128 or size & 0x80000000:
        session.add_extra_tag("Error", f"Bad ICC Profile length ({size})")
        return True
    data = file[0:size]
    if len(data) < size:
        session.add_extra_tag("Error", "Truncated ICC profile")
        return True
    return _read_header(session, "ICC_Profile::Main", data)


def is_icc_profile(head: bytes) -> bool:
    """Source: ICC_Profile.pm, sub ValidateICC."""
    has_spaces = all(_COLOUR_SPACE.search(head[start : start + 4]) for start in (16, 20))
    return len(head) >= 24 and head[12:16] in _ICC_CLASSES and has_spaces


# --- iTunes cover flow ---------------------------------------------------------------------------


def read_itc(session: Session, file: FileData, extension: str) -> bool:
    """Source: ITC.pm, sub ProcessITC."""
    stream, is_known = Stream(file), False
    while len(head := stream.read(8)) == 8:
        size, tag = get_integer(head, 0, 4, "MM"), head[4:]
        if not is_known:
            if tag != b"itch" or not 0x1C <= size < 0x10000:
                return False
            set_file_type(session, extension)
            session.byte_order = "MM"
            is_known = True
        elif not 8 <= size < 0x80000000:
            break
        if tag == b"itch":
            position = stream.position
            data = stream.read(size - 8)
            if len(data) < size - 8:
                break
            _read_block(session, "ITC::Header", data, position, "ITC Header")
        elif tag == b"item":
            if not _read_cover(session, stream, size):
                break
        else:
            if session.verbose is not None:
                session.verbose.say(f"Unknown {tag.decode('latin-1')} block ({size} bytes)")
            stream.position += size - 8
            if stream.position > len(file):
                return True
    else:
        if is_known and not head:
            return True
    if is_known:
        session.warn("ITC file format error")
    return is_known


def _read_cover(session: Session, stream: Stream, size: int) -> bool:
    length = get_integer(stream.read(4).ljust(4, b"\0"), 0, 4, "MM")
    if size <= 12 or not 0xD0 <= length <= size:
        return False
    size, length = size - length, length - 12
    while length >= 4:
        word = stream.read(4)
        if len(word) < 4:
            return False
        length -= 4
        if word == b"\0\0\0\0":
            break
    if length < 4:
        return False
    position = stream.position
    data = stream.read(length)
    if len(data) < length:
        return False
    if data[0xB0:0xB4] != b"data":
        session.warn("Parsing error. Please submit this ITC file for testing")
        return False
    _read_block(session, "ITC::Item", data, position, "ITC Item")
    if size:
        image = stream.read(size).decode("latin-1")
        info = tag_table(f"{_PREFIX}ITC::Main").tags("data")[0]
        if len(image) < size:
            if (
                session.verbose is not None
                or session.validation is not None
                or session.wants_data(info.name)
            ):
                session.warn(f"Error reading {info.name} from file")
                return True
            # nobody looks at the image, so ExifTool does not read it
            image = f"Binary data {size} bytes"
        session.found(info, ScalarReferenceValue(image))
    return True
