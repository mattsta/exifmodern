"""Read image formats whose metadata is a header, or a simple list of blocks.

Each reader names its source, a sub in a module of ../exiftool/lib/Image/ExifTool.
"""

from __future__ import annotations

lazy import re
lazy import struct
lazy import zlib
lazy from collections.abc import Callable
lazy from itertools import count as numbers_from

lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
    VmScalar,
    VmValue,
)
lazy from exifmodern.table_engine.binary_data import read_ue7
lazy from exifmodern.table_engine.directories import (
    Directory,
    handle_tag,
    new_tag,
    process_directory,
    read_directory,
)
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import (
    SPECIAL_TAGS,
    TagInfo,
    TagTable,
    new_tag_info,
    tag_name,
    tag_table,
)
lazy from exifmodern.table_engine.tiff import process_tiff
lazy from exifmodern.table_engine.values import FileData, Stream, get_integer, read_value
lazy from exifmodern.table_engine.verbose import VerboseOutput
lazy from exifmodern.table_engine.xmp import Attributes, XmlReader, decode_packet

_PREFIX = "Image::ExifTool::"
# IO::Uncompress looks at this much before it decides what the data is
_INFLATE_BLOCK = 16384
_MAX_INFLATED = 0x4000000
_EXIF_HEADER, _XMP_HEADER = b"Exif\0\0", b"http://ns.adobe.com/xap/1.0/\0"


def _entry(session: Session, table: TagTable, tag: str, name: str) -> TagInfo | None:
    """Return the entry of a tag. The table gets one if it has none."""
    choice = session.choose(table, tag)
    if isinstance(choice, TagInfo):
        return choice
    if table.tags(tag):
        return None
    if session.verbose is not None:
        session.verbose.note(f"[adding {tag}]")
    return new_tag(table, tag, tag_name(name))


# --- headers of text --------------------------------------------------------------------------

FITS_CARD = 80
_FITS_NUMBER = re.compile(r"[+-]?(?=\d|\.\d)\d*(\.\d*)?([ED]([+-]?\d+))?", re.ASCII)


def read_fits(session: Session, file: FileData) -> bool:
    """Source: FITS.pm, sub ProcessFITS."""
    table = tag_table(f"{_PREFIX}FITS::Main")
    tag, unfinished = "", None
    for position in numbers_from(FITS_CARD, FITS_CARD):
        card = file[position : position + FITS_CARD].decode("latin-1")
        if len(card) < FITS_CARD:
            session.warn("Truncated FITS header")
            break
        key = card[:8].rstrip(" ")
        if key == "CONTINUE":
            if unfinished is None:
                session.warn("Unexpected FITS CONTINUE keyword")
                continue
        else:
            if unfinished is not None:
                handle_tag(session, table, tag, f"{unfinished}&")
                unfinished = None
            if key == "END":
                break
            if not re.fullmatch(r"[-_A-Z0-9]*", key):
                session.warn("Format error in FITS header")
                break
            if key in {"COMMENT", "HISTORY"}:
                handle_tag(session, table, key, card[8:].rstrip(" "))
                continue
            if card[8:10] != "= ":
                continue
            tag = f"_{key}" if key in SPECIAL_TAGS else key
            if not table.tags(tag):
                name = re.sub(r"_(.)", lambda match: match[1].upper(), tag.lower().capitalize())
                new_tag(table, tag, tag_name(name))
        value = card[10:]
        if match := re.match(r"'(.*?)'(.*)", value):
            value, rest = match[1], match[2]
            # a quote inside the text is written twice
            while match := re.match(r"('.*?)'(.*)", rest):
                value, rest = value + match[1], match[2]
            value = (unfinished or "") + value.rstrip(" ")
            unfinished = None
            if value.endswith("&"):
                unfinished = value[:-1]
                continue
        elif unfinished is not None:
            session.warn("Invalid FITS CONTINUE value")
            continue
        else:
            value = re.sub(r" *(/.*)?$", "", value, count=1)
            if not value:
                continue
            value = value.lstrip(" ")
            if _FITS_NUMBER.fullmatch(value):
                value = value.replace("D", "e").replace("E", "e")
        handle_tag(session, table, tag, value)
    return True


def read_radiance(session: Session, file: FileData) -> bool:
    """Source: Radiance.pm, sub ProcessHDR."""
    table = tag_table(f"{_PREFIX}Radiance::Main")
    stream = Stream(file)
    stream.read_line(b"\n")
    while 0 < len(line := stream.read_line(b"\n").removesuffix(b"\n").decode("latin-1")) < 4096:
        if line.startswith("#"):
            if comment := re.sub(r"^#\s*", "", line, flags=re.ASCII):
                handle_tag(session, table, "_comment", comment)
            continue
        match = re.match(r"(.*)=\s*(.*)", line, re.ASCII)
        if match is None:
            handle_tag(session, table, "_command", line)
            continue
        tag = match[1].lower()
        if not table.tags(tag):
            if len(re.sub(r"[^-\w]", "", tag, flags=re.ASCII)) < 2:
                continue
            new_tag(table, tag, tag_name(tag))
        info = session.choose(table, tag)
        if isinstance(info, TagInfo):
            session.found(info, match[2])
    size = stream.read_line(b"\n").decode("latin-1")
    if match := re.search(r"([-+][XY])\s*(\d+)\s*([-+][XY])\s*(\d+)", size, re.ASCII):
        handle_tag(session, table, "_orient", f"{match[1]} {match[3]}")
        session.add_extra_tag("ImageHeight", match[2])
        session.add_extra_tag("ImageWidth", match[4])
    return True


def read_miff(session: Session, file: FileData) -> bool:
    """Source: MIFF.pm, sub ProcessMIFF."""
    if file[0:14] != b"id=ImageMagick":
        return False
    stream = Stream(file)
    header = stream.read_line(b":\x1a").removesuffix(b":\x1a").decode("latin-1")
    table = tag_table(f"{_PREFIX}MIFF::Main")
    profiles: list[tuple[str, str]] = []
    tag, value, mode = "", "", ""
    # what follows the first 14 characters is a new item, also without a space
    for item in (header[:14], *header[14:].split()):
        if mode == "comment" or (not mode and item.startswith("{")):
            mode = "" if mode and item.endswith("}") else "comment"
            continue
        if mode == "value":
            value += f" {item}"
            if not item.endswith("}"):
                continue
            mode, value = "", value.removeprefix("{").removesuffix("}")
        elif match := re.match(r"(.+)=(.+)", item):
            tag, value = match[1], match[2]
            if value.startswith("{"):
                mode = "value"
                continue
        else:
            if not item.startswith(":"):
                session.warn("Unrecognized MIFF data")
            break
        choice = session.choose(table, tag)
        info = choice if isinstance(choice, TagInfo) else None
        if info is None and not table.tags(tag):
            info = new_tag(table, tag, tag_name(tag))
        if session.verbose is not None:
            session.verbose.tag(tag, info, table=table, data=value.encode("latin-1"))
        if tag.startswith("profile-"):
            profiles.append((tag.removeprefix("profile-"), value))
        elif info is not None:
            session.found(info, value)
    for kind, length in profiles:
        if not (length.isascii() and length.isdigit()):
            session.warn(f"Invalid length for {kind} profile")
            break
        position, size = stream.position, int(length)
        data = stream.read(size)
        if len(data) < size:
            session.warn(f"Error reading {kind} profile ({size} bytes)")
        elif not _read_miff_profile(session, kind, data, position):
            session.warn(f"Unknown MIFF {kind} profile data")
            if session.verbose is not None:
                session.verbose.directory(kind, 0, size)
                session.verbose.dump(data)
    return True


def _read_miff_profile(session: Session, kind: str, data: bytes, position: int) -> bool:
    directory = Directory(data=data, length=len(data), data_position=position, parent="PNG")
    if kind == "icc":
        return process_directory(session, directory, tag_table(f"{_PREFIX}ICC_Profile::Main"))
    if kind == "iptc" and data.startswith(b"8BIM"):
        return process_directory(session, directory, tag_table(f"{_PREFIX}Photoshop::Main"))
    if kind not in {"APP1", "exif", "xmp"}:
        return False
    if data.startswith(_EXIF_HEADER):
        directory.start = len(_EXIF_HEADER)
        directory.length -= directory.start
        directory.base = 12
        return process_tiff(session, directory, tag_table(f"{_PREFIX}Exif::Main"))
    if data.startswith(_XMP_HEADER):
        directory.start = len(_XMP_HEADER)
        directory.length -= directory.start
        return process_directory(session, directory, tag_table(f"{_PREFIX}XMP::Main"))
    return False


# --- binary headers ---------------------------------------------------------------------------


def read_bpg(session: Session, file: FileData) -> bool:
    """Source: BPG.pm, sub ProcessBPG."""
    header = file[0:21]
    if len(header) < 21:
        return False
    session.byte_order = "MM"
    directory = Directory(data=header, length=len(header))
    process_directory(session, directory, tag_table(f"{_PREFIX}BPG::Main"))
    has_extension = header[5] & 0x08
    position = 6
    for _field in ("width", "height", "length"):
        number = read_ue7(header, position)
        position += number[1] if number is not None else 0
    if not has_extension:
        return True
    size = read_ue7(file[position : position + 5], 0)
    if position + 5 > len(file):
        session.warn("Missing BPG extension data")
    elif size is None:
        session.warn("Corrupted BPG extension length")
    elif size[0] > 10000000:
        session.warn("BPG extension is too large")
    else:
        position += size[1]
        data = file[position : position + size[0]]
        if len(data) < size[0]:
            session.warn("Truncated BPG extension")
        else:
            _read_bpg_extensions(session, data, position)
    return True


def _read_bpg_extensions(session: Session, data: bytes, data_position: int) -> None:
    table = tag_table(f"{_PREFIX}BPG::Extensions")
    position = 0
    while position < len(data):
        kind = data[position]
        number = read_ue7(data, position + 1)
        if number is None:
            session.warn("Corrupted BPG extension")
            return
        length = number[0]
        position += 1 + number[1]
        if position + length > len(data):
            session.warn("Invalid BPG extension size")
            return
        end = position + length
        if not table.tags(str(kind)):
            session.warn(f"Unrecognized BPG extension {kind} ({length} bytes)", 1)
            position = end
            continue
        if kind == 1 and length > 3 and data[position + 1 : position + 3] in {b"II", b"MM"}:
            session.warn("Ignored extra byte at start of EXIF extension", 1)
            position += 1
        handle_tag(
            session,
            table,
            str(kind),
            data=data,
            start=position,
            size=end - position,
            data_position=data_position,
        )
        position = end


def read_mrc(session: Session, file: FileData) -> bool:
    """Source: MRC.pm, sub ProcessMRC."""
    header = file[0:1024]
    if len(header) < 1024:
        return False
    session.byte_order = "II"
    process_directory(
        session, Directory(data=header, length=len(header)), tag_table(f"{_PREFIX}MRC::Main")
    )
    extended = int(session.text("ExtendedHeaderSize") or 0)
    if not extended or not session.text("ExtendedHeaderType").startswith(("FEI1", "FEI2")):
        return True
    if len(file) < 1028:
        session.warn("Error reading extended header")
        return True
    size = get_integer(file[1024:1028], 0, 4, "II")
    depth = int(session.text("ImageDepth") or 0)
    if size * depth > extended:
        session.warn("Corrupted extended header")
        return True
    table = tag_table(f"{_PREFIX}MRC::FEI12")
    # without a size, all frames would be the same one
    reads_all = size > 0 and session.has_option("ExtractEmbedded")
    for index in range(max(depth, 1) if reads_all else min(max(depth, 1), 2)):
        if index and not session.option("ExtractEmbedded"):
            message = "Use the ExtractEmbedded option to read metadata for all frames"
            session.warn(message, 3)
            break
        if index:
            session.fields["DOC_NUM"] = session.next_document()
        position = 1024 + index * size
        data = file[position : position + size]
        if len(data) < size:
            session.warn(f"Error reading extended header {index}")
            break
        directory = Directory(data=data, length=size, data_position=position)
        process_directory(session, directory, table)
    session.fields.pop("DOC_NUM", None)
    return True


# --- lists of blocks --------------------------------------------------------------------------


def read_flif(session: Session, file: FileData) -> bool:
    """Source: FLIF.pm, sub ProcessFLIF."""
    stream = Stream(file)
    values = flif_header(stream)
    if values is None:
        return False
    table, verbose = tag_table(f"{_PREFIX}FLIF::Main"), session.verbose
    if verbose is not None:
        verbose.say("FLIF header:")
    for index, value in enumerate(values):
        if value is None:
            break
        handle_tag(session, table, str(index), value)
    while True:
        kind = stream.read(4)
        if len(kind) < 4:
            session.warn("Unexpected EOF")
            break
        if kind[0] < 32:
            handle_tag(session, table, "5", kind[0])
            break
        tag, size = kind.decode("latin-1"), flif_number(stream) or 0
        if verbose is not None:
            verbose.say(f"FLIF {tag} ({size} bytes):")
        if not table.tags(tag):
            stream.position += size
            continue
        data = stream.read(size)
        if len(data) < size:
            session.warn(f"Truncated FLIF {tag} chunk")
            break
        if verbose is not None:
            verbose.dump(data, position=stream.position - size)
        content = inflate_flif(data)
        if content is None:
            session.warn(f"Error inflating FLIF {tag} chunk")
            continue
        text, size = content.decode("latin-1"), len(content)
        handle_tag(session, table, tag, text, data=content, size=size, extra=" inflated")
    return True


def flif_header(stream: Stream) -> list[VmScalar] | None:
    """Read the header, or return ``None`` if there is none. Source: sub ReadFLIFHeader."""
    header = re.match(rb"FLIF([0-\x6f])([0-2])", stream.read(6))
    if header is None:
        return None
    values: list[VmScalar] = [header[1].decode(), header[2].decode()]
    for added in (1, 1, 2) if header[1] > b"H" else (1, 1):
        number = flif_number(stream)
        values.append(None if number is None else number + added)
    # ExifTool looks only at the last one
    return None if values[-1] is None else values


def inflate_flif(data: bytes) -> bytes | None:
    """Return the content of a chunk, or ``None`` if it is damaged.

    If the damage is at the start already, Perl's rawinflate takes the data for content that is
    not compressed.
    """
    unpacker = zlib.decompressobj(-zlib.MAX_WBITS)
    is_short = len(data) <= _INFLATE_BLOCK
    try:
        content = unpacker.decompress(data[:_INFLATE_BLOCK], _MAX_INFLATED)
    except zlib.error:
        return data
    try:
        content += unpacker.decompress(data[_INFLATE_BLOCK:], _MAX_INFLATED)
    except zlib.error:
        return None
    if unpacker.eof:
        return content
    return data if is_short else None


def flif_number(stream: Stream) -> int | None:
    """Return a number with 7 bits in each byte. No number is longer than ten bytes."""
    value = 0
    for _byte in range(10):
        byte = stream.read(1)
        if not byte:
            break
        value = value << 7 | byte[0] & 0x7F
        if not byte[0] & 0x80:
            return value
    return None


def read_xcf(session: Session, file: FileData) -> bool:
    """Source: GIMP.pm, sub ProcessXCF."""
    header = file[0:26]
    if len(header) < 26:
        return False
    table = tag_table(f"{_PREFIX}GIMP::Main")
    session.byte_order = "MM"
    handle_tag(session, table, "header", header.decode("latin-1"))
    version = re.match(r"v0*(\d+)", session.text("XCFVersion"), re.ASCII)
    stream = Stream(file, 30 if version is not None and int(version[1]) >= 4 else 26)
    while len(head := stream.read(8)) == 8 and (tag := get_integer(head, 0, 4, "MM")):
        size = get_integer(head, 4, 4, "MM")
        if session.verbose is not None:
            session.verbose.say(f"XCF property {tag} ({size} bytes):")
        if not table.tags(str(tag)):
            stream.position += size
            continue
        position = stream.position
        data = stream.read(size)
        if len(data) < size:
            break
        handle_tag(session, table, str(tag), data=data, size=size, data_position=position)
    return True


def process_parasites(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: GIMP.pm, sub ProcessParasites."""
    data, position, end = directory.data, directory.start, len(directory.data)
    if session.verbose is not None:
        session.verbose.directory("Parasites", size=end)
    while position + 4 <= end:
        size = get_integer(data, position, 4, session.byte_order)
        position += 4
        if position + size + 8 > end:
            break
        tag = data[position : position + size].partition(b"\0")[0].decode("latin-1")
        position += size
        size = get_integer(data, position + 4, 4, session.byte_order)
        position += 8
        if position + size > end:
            break
        if not table.tags(tag) and session.shows_unknown:
            name = re.sub(r"[^-\w]", "", tag, flags=re.ASCII).removeprefix("gimp-")
            # without a usable name, ExifTool goes on right after the header
            if not name:
                continue
            name = upper_first(name)
            name = re.sub(r"([a-z])-([a-z])", lambda match: match[1] + match[2].upper(), name)
            name = name if len(name) > 1 else f"GIMP-{name}"
            table.add(new_tag_info(table, tag, name, unknown=1))
        handle_tag(session, table, tag, data=data, start=position, size=size)
        position += size
    return True


_EXR_FORMATS = {
    "box2f": ("float", 4),
    "box2i": ("int32s", 4),
    "chromaticities": ("float", 8),
    "compression": ("int8u", 1),
    "double": ("double", 1),
    "envmap": ("int8u", 1),
    "float": ("float", 1),
    "int": ("int32s", 1),
    "keycode": ("int32s", 7),
    "lineOrder": ("int8u", 1),
    "m33f": ("float", 9),
    "m44f": ("float", 16),
    "rational": ("rational64s", 1),
    "string": ("string", None),
    "timecode": ("int32u", 2),
    "v2f": ("float", 2),
    "v2i": ("int32s", 2),
    "v3f": ("float", 3),
    "v3i": ("int32s", 3),
}
_EXR_LONG_NAMES, _EXR_MULTIPART = 0x400, 0x1000
_EXR_CHANNEL = re.compile(rb"([^\0]{1,31})\0(.{16})", re.DOTALL)


def read_exr(session: Session, file: FileData) -> bool:
    """Source: OpenEXR.pm, sub ProcessEXR."""
    header = file[0:8]
    if len(header) < 8:
        return False
    session.byte_order = "II"
    table = tag_table(f"{_PREFIX}OpenEXR::Main")
    flags = get_integer(header, 4, 4, "II")
    handle_tag(session, table, "_ver", flags & 0xFF)
    handle_tag(session, table, "_flags", flags & 0xFFFFFF00)
    longest = 255 if flags & _EXR_LONG_NAMES else 31
    attribute = re.compile(rb"([^\0]{1,%d})\0([^\0]{1,%d})\0(.{4})" % (longest, longest), re.DOTALL)
    window: re.Match[str] | None = None
    has_data_window = False
    position = 8
    while head := file[position : position + (longest + 1) * 2 + 5]:
        if head.startswith(b"\0"):
            if not (flags & _EXR_MULTIPART and session.option("ExtractEmbedded")):
                break
            if head.startswith(b"\0\0"):
                break
            head = head[1:]
            position += 1
            session.fields["DOC_NUM"] = session.next_document()
        found = attribute.match(head)
        if found is None:
            session.warn("EXR format error")
            break
        tag, kind = found[1].decode("latin-1"), found[2].decode("latin-1")
        size = int.from_bytes(found[3], "little")
        position += found.end()
        info = _entry(session, table, tag, _exr_name(tag))
        is_directory = info is not None and info.sub_directory is not None
        is_known = kind in _EXR_FORMATS or kind in {"chlist", "stringvector", "tiledesc"}
        is_shown = session.verbose is not None or session.has_option("Binary")
        is_cut = position + size > len(file) and (is_known or is_directory or is_shown)
        if is_directory:
            data = file[position : position + size]
            handle_tag(session, table, tag, data=data, data_position=position)
        if is_cut:
            session.warn("Truncated or corrupted EXR file")
            break
        if not is_directory:
            value: VmValue = ScalarReferenceValue(f"Binary data {size} bytes")
            if is_known:
                value = _exr_value(kind, file[position : position + size])
            elif is_shown:
                value = ScalarReferenceValue(file[position : position + size].decode("latin-1"))
            is_window = tag == "dataWindow" or (tag == "displayWindow" and not has_data_window)
            if is_window and not session.text("DOC_NUM") and isinstance(value, str):
                window = re.fullmatch(r"(-?\d+) (-?\d+) (-?\d+) (-?\d+)", value) or window
                has_data_window = window is not None
            if session.verbose is not None:
                shown = file[position : position + size]
                session.verbose.tag(
                    tag,
                    info,
                    value,
                    table=table,
                    data=shown,
                    size=size,
                    position=position,
                    format_name=kind,
                )
            if info is not None:
                session.found(info, value)
        position += size
    session.fields.pop("DOC_NUM", None)
    if window is not None:
        left, top, right, bottom = map(int, window.groups())
        session.add_extra_tag("ImageWidth", right - left + 1)
        session.add_extra_tag("ImageHeight", bottom - top + 1)
    return True


def _exr_name(tag: str) -> str:
    name = upper_first(tag)
    name = re.sub(r"([^a-zA-Z])([a-z])", lambda match: match[1] + match[2].upper(), name)
    return re.sub(r"[^-\w]", "", name, flags=re.ASCII) or "Invalid"


def _exr_value(kind: str, data: bytes) -> VmValue:
    if kind == "tiledesc":
        if len(data) < 9:
            return "<bad>"
        width, height, mode = get_integer(data, 0, 4, "II"), get_integer(data, 4, 4, "II"), data[8]
        levels = ("One Level", "MIMAP Levels", "RIPMAP Levels")
        rounding = ("Round Down", "Round Up")
        level, rounds = mode & 0x0F, mode >> 4
        shown = levels[level] if level < 3 else f"Unknown Levels ({level})"
        rounded = rounding[rounds] if rounds < 2 else f"Unknown Rounding ({rounds})"
        return f"{width}x{height}; {shown}; {rounded}"
    items: list[VmScalar] = []
    if kind == "chlist":
        position = 0
        while match := _EXR_CHANNEL.match(data, position):
            position = match.end()
            pixel, linear = get_integer(match[2], 0, 4, "II"), match[2][4]
            x, y = get_integer(match[2], 8, 4, "II"), get_integer(match[2], 12, 4, "II")
            name = {0: "int8u", 1: "half", 2: "float"}.get(pixel, f"unknown({pixel})")
            shown = f"{match[1].decode('latin-1')} {name}{' linear' if linear else ''} {x} {y}"
            items.append(shown)
        return items
    if kind == "stringvector":
        position = 0
        while position + 4 <= len(data):
            length = get_integer(data, position, 4, "II")
            if position + 4 + length > len(data):
                break
            items.append(data[position + 4 : position + 4 + length].decode("latin-1"))
            position += 4 + length
        return items
    name, count = _EXR_FORMATS[kind]
    value, _rational = read_value(data, 0, name, count or len(data), len(data), "II")
    return "<bad>" if value is None else value


def read_psp(session: Session, file: FileData) -> bool:
    """Source: PSP.pm, sub ProcessPSP."""
    if file[0:32] != b"Paint Shop Pro Image File\x0a\x1a\0\0\0\0\0" or len(file) < 36:
        return False
    session.byte_order = "II"
    table = tag_table(f"{_PREFIX}PSP::Main")
    version = file[32:36]
    major, minor = get_integer(version, 0, 2, "II"), get_integer(version, 2, 2, "II")
    session.fields["PSPFileVersion"] = str(major)
    handle_tag(session, table, "FileVersion", f"{major} {minor}")
    header_length = 10 if major > 3 else 14
    stream = Stream(file, 36)
    while len(head := stream.read(header_length)) == header_length:
        if not head.startswith(b"~BK\0"):
            session.warn("Lost synchronization while reading main PSP blocks")
            break
        tag, size = get_integer(head, 4, 2, "II"), get_integer(head, header_length - 4, 4, "II")
        if not table.tags(str(tag)):
            stream.position += size
            continue
        position = stream.position
        data = stream.read(size)
        if len(data) < size:
            session.warn(f"Truncated main block ID={tag} len={size}")
            break
        handle_tag(
            session, table, str(tag), data.decode("latin-1"), data=data, data_position=position
        )
    return True


def process_psp_extension(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: PSP.pm, sub ProcessExtData."""
    data = directory.data[directory.start : directory.start + directory.length]
    offset = directory.address
    position = 0
    while position + 10 < len(data):
        if data[position : position + 4] != b"~FL\0":
            session.warn("Lost synchronization while reading sub blocks")
            break
        tag, size = (
            get_integer(data, position + 4, 2, "II"),
            get_integer(data, position + 6, 4, "II"),
        )
        start = position + 10
        position = start + size
        if position > len(data):
            session.warn(f"Truncated sub block ID={tag} len={size}")
            break
        info = session.choose(table, str(tag)) if table.tags(str(tag)) else None
        if not isinstance(info, TagInfo):
            continue
        if info.name != "EXIFInfo":
            handle_tag(
                session,
                table,
                str(tag),
                data=data,
                start=start,
                size=size,
                info=info,
                data_position=offset,
            )
            continue
        order = data[start + 6 : start + 8]
        if size <= 14 or data[start : start + 6] != _EXIF_HEADER or order not in {b"II", b"MM"}:
            continue
        session.byte_order = "II" if order == b"II" else "MM"
        # offsets count from the end of the header here
        block = data[start + 14 :]
        inner = Directory(
            data=block,
            length=len(block),
            base=offset + start + 14,
            name="EXIF",
            follows_links=False,
        )
        read_directory(session, inner, tag_table(f"{_PREFIX}Exif::Main"))
        session.byte_order = "II"
    return True


def read_wpg(session: Session, file: FileData) -> bool:
    """Source: WPG.pm, sub ProcessWPG."""
    header = file[0:16]
    if len(header) < 16:
        return False
    session.byte_order = "II"
    table = tag_table(f"{_PREFIX}WPG::Main")
    version = header[10]
    handle_tag(session, table, "WPGVersion", f"{version}.{header[11]}")
    if version not in {1, 2}:
        session.warn("Unsupported WPG version")
        return True
    stream = Stream(file, max(16, get_integer(header, 4, 4, "II")))
    last_kind = count = 0
    while True:
        kind = _next_wpg_record(session, stream, table, version)
        if last_kind and kind == last_kind:
            count += 1
            continue
        if last_kind:
            tag = "Records" if version == 1 else "RecordsV2"
            handle_tag(session, table, tag, f"{last_kind}x{count}" if count > 1 else last_kind)
        if not kind:
            return True
        last_kind, count = kind, 1


def _next_wpg_record(session: Session, stream: Stream, table: TagTable, version: int) -> int:
    """Go over a record, and return its type, or 0 at the end."""
    head = stream.read(version)
    if len(head) < version:
        return 0
    kind = head[-1]
    if version == 2:
        _wpg_number(stream)
    size = _wpg_number(stream)
    if kind == (0x0F if version == 1 else 0x01):
        data = stream.read(size)
        if len(data) < size:
            session.warn("File format error")
            return 0
        _read_wpg_size(session, table, data, version)
    else:
        stream.position += size
    return kind if version == 1 or kind <= 0x3F else 0


def _read_wpg_size(session: Session, table: TagTable, data: bytes, version: int) -> None:
    across = down = 1200
    if version == 1:
        if len(data) < 6:
            session.warn("Truncated start record")
            return
        width, height = get_integer(data, 2, 2, "II"), get_integer(data, 4, 2, "II")
    else:
        precision = data[4] if len(data) > 4 else 0
        name, needed = {0: ("int16s", 21), 1: ("int32s", 29)}.get(precision, ("", 0))
        if not name or len(data) < needed:
            session.warn("Invalid integer precision")
            return
        across = get_integer(data, 0, 2, "II") or 1200
        down = get_integer(data, 2, 2, "II") or 1200
        corners, _rational = read_value(data, 13, name, 4, len(data) - 13, "II")
        x1, y1, x2, y2 = map(int, str(corners).split())
        width, height = abs(x2 - x1), abs(y2 - y1)
    handle_tag(session, table, "ImageWidthInches", width / across)
    handle_tag(session, table, "ImageHeightInches", height / down)


def _wpg_number(stream: Stream) -> int:
    first = stream.read(1)
    if not first or first[0] != 0xFF:
        return first[0] if first else 0
    value = int.from_bytes(stream.read(2), "little")
    if value & 0x8000:
        value = (value & 0x7FFF) << 16 | int.from_bytes(stream.read(2), "little")
    return value


# --- GIF --------------------------------------------------------------------------------------

_IMAGE, _EXTENSION = 0x2C, 0x21
_COMMENT, _APPLICATION, _CONTROL, _PLAIN_TEXT = 0xFE, 0xFF, 0xF9, 0x01


def read_gif(session: Session, file: FileData) -> bool:
    """Source: GIF.pm, sub ProcessGIF."""
    header = file[0:13]
    if len(header) < 13 or header[:6] not in {b"GIF87a", b"GIF89a"}:
        return False
    table = tag_table(f"{_PREFIX}GIF::Main")
    session.byte_order = "II"
    handle_tag(session, table, "GIFVersion", header[3:6].decode())
    handle_tag(session, table, "ScreenDescriptor", header[6:].decode("latin-1"))
    stream = Stream(file, 13 + _color_table_size(header[10]))
    frames = delay = 0
    is_complete, verbose = False, session.verbose
    while kind := stream.read(1):
        if kind[0] == _IMAGE:
            frames += 1
            descriptor = stream.read(9)
            if len(descriptor) < 9:
                break
            if verbose is not None:
                left, top, width, height = struct.unpack_from("<4H", descriptor)
                verbose.say(f"Image: left={left} top={top} width={width} height={height}")
            stream.position += _color_table_size(descriptor[8]) + 1
            _read_gif_blocks(stream)
            continue
        if kind[0] != _EXTENSION:
            is_complete = True
            break
        head = stream.read(2)
        if len(head) < 2:
            break
        label, length = head
        stream.position -= 1
        if label == _COMMENT:
            comment = _read_gif_blocks(stream, verbose=verbose)
            if comment is None:
                break
            is_complete = True
            if comment:
                session.add_extra_tag("Comment", comment.decode("latin-1"))
            if session.fast_level:
                break
        elif label == _APPLICATION and length == 11:
            if not _read_gif_application(session, stream):
                break
        elif label == _PLAIN_TEXT and length == 12:
            grid = stream.read(13)
            if verbose is not None and len(grid) == 13:
                left, top, width, height = struct.unpack_from("<4H", grid, 1)
                verbose.say(f"Text: left={left} top={top} width={width} height={height}")
            text = _read_gif_blocks(stream) or b""
            handle_tag(session, table, "Text", text.decode("latin-1"))
        else:
            block = _read_gif_blocks(stream)
            if label == _CONTROL and length == 4 and block is not None and len(block) >= 4:
                delay += get_integer(block, 1, 2, "II")
                if verbose is not None:
                    seconds = get_integer(block, 1, 2, "II") / 100
                    verbose.say(f"Graphic Control: delay={seconds:.2f}")
                if block[0] & 0x01:
                    handle_tag(session, table, "TransparentColor", block[3])
    if frames > 1:
        handle_tag(session, table, "FrameCount", frames)
    if delay:
        handle_tag(session, table, "Duration", delay / 100)
    if not is_complete:
        session.add_extra_tag("Error", "File format error")
    return True


def _color_table_size(flags: int) -> int:
    return 3 * (2 << (flags & 0x07)) if flags & 0x80 else 0


def _read_gif_blocks(
    stream: Stream, *, keep_lengths: bool = False, verbose: VerboseOutput | None = None
) -> bytes | None:
    """Join blocks of up to 255 bytes. Return ``None`` if the file ends before they do."""
    pieces: list[bytes] = []
    while size := stream.read(1):
        if not size[0]:
            return b"".join(pieces)
        piece = stream.read(size[0])
        if len(piece) < size[0]:
            return None
        if verbose is not None:
            verbose.dump(piece)
        pieces.append(size + piece if keep_lengths else piece)
    return None


def _read_gif_application(session: Session, stream: Stream) -> bool:
    head = stream.read(12)
    if len(head) < 12:
        return False
    name = head[1:].decode("latin-1")
    table = tag_table(f"{_PREFIX}GIF::Extensions")
    tag = re.sub(r"[\0-\x1f]", "", f"{name[:8]}/{name[8:]}")
    if session.verbose is not None:
        session.verbose.say(f"Application Extension: {tag}")
    info = session.choose(table, tag) if table.tags(tag) else None
    keeps_lengths = isinstance(info, TagInfo) and info.has("IncludeLengthBytes")
    data = _read_gif_blocks(stream, keep_lengths=keeps_lengths)
    if data is None:
        return False
    if not isinstance(info, TagInfo):
        if session.verbose is not None:
            handle_tag(session, table, tag, data.decode("latin-1"))
        return True
    if keeps_lengths:
        # XMP is stored as it is, so that the lengths are among its characters
        end = info.text("Terminator") and re.search(info.text("Terminator").encode(), data)
        data = data[: end.end()] if end else data.partition(b"\0")[0]
    if info.sub_directory is None:
        handle_tag(session, table, tag, data.decode("latin-1"))
        return True
    directory = Directory(
        data=data,
        length=len(data),
        name=info.name,
        parent="GIF",
        tag_info=info,
        may_repeat=True,
    )
    process_directory(session, directory, tag_table(info.sub_directory["TagTable"]))
    return True


# --- other ------------------------------------------------------------------------------------


def read_xisf(session: Session, file: FileData) -> bool:
    """Source: XISF.pm, sub ProcessXISF."""
    header = file[0:16]
    if len(header) < 16 or not header.startswith(b"XISF0100"):
        return False
    session.byte_order = "II"
    size = get_integer(header, 8, 4, "II")
    data = file[16 : 16 + size]
    if len(data) < size:
        session.warn("Error reading XISF header")
        return True
    session.add_extra_tag("XML", data.decode("latin-1"))
    table = tag_table(f"{_PREFIX}XISF::Main")
    text = decode_packet(session, data, table)
    ignored = frozenset({"xisf", "Metadata", "Property"})
    with session.directory("XML", in_path=False):
        XmlReader(session, table, ignored=ignored, adjust=_adjust_xisf_element).read(text)
    geometry = session.tags.get("ImageGeometry")
    if geometry is not None and isinstance(geometry.raw, str):
        names = ("ImageWidth", "ImageHeight", "NumPlanes")
        for name, value in zip(names, geometry.raw.split(":"), strict=False):
            session.add_extra_tag(name, value)
    return True


def _adjust_xisf_element(
    name: str, names: list[str], attributes: Attributes, _text: str
) -> tuple[str, str | None]:
    """Take the name and value of an element from its attributes. Source: sub HandleXISFAttrs."""
    if "id" not in attributes:
        return name, None
    name = attributes["id"].removeprefix("XISF:")
    value = attributes.get("value")
    for unwanted in ("id", "value", "type"):
        if attributes.pop(unwanted, None) is not None:
            names.remove(unwanted)
    return name, value


_MAX_PGF_DEPTH = 10


def read_pgf(
    session: Session, file: FileData, read_embedded: Callable[[Session, bytes], None]
) -> bool:
    """Source: PGF.pm, sub ProcessPGF."""
    header = file[0:24]
    if len(header) < 24 or not header.startswith(b"PGF"):
        return False
    session.byte_order = "II"
    if header[3] != 0x36:
        session.add_extra_tag("Error", f"Unsupported PGF version 0x{header[3]:02x}")
        return True
    directory = Directory(data=header, length=len(header))
    process_directory(session, directory, tag_table(f"{_PREFIX}PGF::Main"))
    position, size = 24, get_integer(header, 4, 4, "II") - 16
    if session.text("PGFColorMode") == "2":
        position, size = position + 1024, size - 1024
    if 0 < size < 0x1000000 and position + size <= len(file):
        # the image inside can be such a file again
        depth = int(session.text("PGFReEntryDepth") or 0)
        if depth > _MAX_PGF_DEPTH:
            session.warn("PGF nesting too deep")
            return True
        session.fields["PGFReEntryDepth"] = depth + 1
        read_embedded(session, file[position : position + size])
        session.fields["PGFReEntryDepth"] = depth
    return True


def read_float_map(session: Session, file: FileData, extension: str) -> bool:
    """Source: Other.pm, sub ProcessPFM2."""
    match = re.match(rb"(P[Ff])\n(\d+) (\d+)\n([-+0-9.]+)\n", file[0:256])
    if match is None:
        return False
    set_file_type(session, extension, "PFM", "image/x-pfm")
    table = tag_table(f"{_PREFIX}Other::PFM")
    names = ("ColorSpace", "ImageWidth", "ImageHeight", "ByteOrder")
    for name, value in zip(names, match.groups(), strict=True):
        handle_tag(session, table, name, value.decode())
    return True
