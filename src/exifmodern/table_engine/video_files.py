"""Read Redcode, Windows recorded TV and DV files.

Each reader names its source, a sub in a module of ../exiftool/lib/Image/ExifTool.
"""

from __future__ import annotations

lazy import re

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import Directory, handle_tag, new_tag
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable, tag_name, tag_table
lazy from exifmodern.table_engine.values import FileData, get_integer

_PREFIX = "Image::ExifTool::"


# --- Redcode --------------------------------------------------------------------------------------

_TRUNCATED = "Truncated R3D file"
_RED_START = re.compile(rb"\0\0..RED([12])", re.DOTALL)
_MAX_RED_DIRECTORY = 10000
# by the top four bits of a tag's number
_RED_FORMATS = (
    *("int8u", "string", "float", "int8u", "int16u"),
    *("int8s", "int32s", "undef", "int32u", "undef"),
)


def read_red(session: Session, file: FileData, extension: str) -> bool:
    """Source: Red.pm, sub ProcessR3D."""
    match = _RED_START.match(file[0:8])
    size = get_integer(file[0:4].rjust(4, b"\0"), 0, 4, "MM")
    if match is None or size < 8:
        return False
    set_file_type(session, extension)
    session.byte_order = "MM"
    table, data = tag_table(f"{_PREFIX}Red::Main"), file[0:size]
    if len(data) < size:
        session.warn(_TRUNCATED)
        return True
    handle_tag(session, table, f"RED{match[1].decode()}", data=data)
    if match[1] == b"1":
        data, offset, position = file[size : size + 0x10000], size, 0x22
    else:
        offset = 0
        records = zip(data[0x40:0x43], (0x18, 0x14, 0x10), strict=False)
        position = 0x44 + sum(count * width for count, width in records)
    if not data or (match[1] == b"2" and len(data) < 0x44):
        session.warn(_TRUNCATED)
        return True
    _read_red_directory(session, table, data, position, offset)
    return True


def _read_red_directory(
    session: Session, table: TagTable, data: bytes, position: int, offset: int
) -> None:
    length = 0
    if position + 8 <= len(data):
        length = get_integer(data, position, 2, "MM")
        position += 2
    is_usual = 300 <= length < _MAX_RED_DIRECTORY and position + length <= len(data)
    end = position + length
    if not is_usual:
        match = re.search(rb"\0\x0f\x10[\0\x06\xad]", data)
        if match is None:
            session.warn("Can't find Red directory. Please submit sample for testing")
            return
        position, end = match.start(), len(data)
        session.warn("This R3D file is different. Please submit a sample for testing")
    with session.indented():
        if session.verbose is not None:
            session.verbose.directory("Red", size=length if is_usual else 0)
        while position + 4 <= end:
            size, tag = (
                get_integer(data, position, 2, "MM"),
                get_integer(data, position + 2, 2, "MM"),
            )
            if size < 4 or position + size > end:
                break
            if tag >> 12 >= len(_RED_FORMATS):
                if is_usual:
                    session.warn("Unknown format code")
                break
            handle_tag(
                session,
                table,
                str(tag),
                data=data,
                start=position + 4,
                size=size - 4,
                data_position=offset,
                format_name=_RED_FORMATS[tag >> 12],
            )
            position += size


# --- Windows recorded TV --------------------------------------------------------------------------

_WTV_START = bytes.fromhex("b7d800203749da11a64e0007e95ead8d")
_WTV_ENTRY = bytes.fromhex("92b774915970704488df063b82cc213d")
_WTV_METADATA = bytes.fromhex("5afed76dc81d8f4a9922fab11c381453")
_INTEGERS, _STRING, _LONG, _GUID = frozenset({0, 3}), 1, 4, 6


def read_wtv(session: Session, file: FileData, extension: str) -> bool:
    """Source: WTV.pm, sub ProcessWTV."""
    head = file[0:0x60]
    if len(head) < 0x60 or not head.startswith(_WTV_START):
        return False
    set_file_type(session, extension)
    session.byte_order = "II"
    sector = get_integer(head, 0x28, 4, "II")
    sector = sector if sector in {0x100, 0x1000} else 0x1000
    entries = _sectors(file, head[0x38:], sector)
    if entries is None:
        return False
    table, position = tag_table(f"{_PREFIX}WTV::Main"), 0
    if session.verbose is not None:
        session.verbose.directory("WTV")
    while position < len(entries) - 0x28:
        if entries[position : position + 16] != _WTV_ENTRY:
            if not position:
                session.warn("WTV directory wasn't at expected location")
            break
        length = get_integer(entries, position + 0x10, 4, "II")
        size = get_integer(entries, position + 0x20, 4, "II") * 2
        if position + length > len(entries):
            break
        if 0x28 + size + 8 > length:
            session.warn("WTV directory error")
            break
        name = entries[position + 0x28 : position + 0x28 + size]
        pointer, position = position + 0x28 + size, position + length
        tag, depth = _name(name), get_integer(entries, pointer + 4, 4, "II")
        if session.verbose is not None:
            number = int.from_bytes(entries[pointer : pointer + 4], "little", signed=True)
            shown = number if number < 0 else f"0x{number:x}"
            session.verbose.say(f"- Tag '{tag}' (sector={shown}, flag={depth})", above=1)
        if not table.tags(tag) or depth not in {0, 1}:
            continue
        data = _sectors(file, entries[pointer : pointer + 4], sector)
        if data is None:
            break
        if depth:
            data = _sectors(file, data, sector)
        if data is None:
            session.warn(f"Error fetching data for {tag}")
            continue
        handle_tag(session, table, tag, data.decode("latin-1"))
    return True


def _name(data: bytes) -> str:
    text = data.decode("utf-16-le", "replace").partition("\0")[0]
    return text.encode("utf-8", "replace").decode("latin-1")


def _sectors(file: FileData, numbers: bytes, size: int) -> bytes | None:
    """Join the sectors of a list, which ends with zero. Source: sub ReadSectors."""
    parts: list[bytes] = []
    for position in range(0, len(numbers) - 3, 4):
        number = get_integer(numbers, position, 4, "II")
        if not number:
            break
        data = file[number * size : (number + 1) * size]
        # no more sectors than the file has: a damaged list may name some of them again
        if number == 0xFFFF or len(data) < size or len(parts) * size > len(file):
            return None
        parts.append(data)
    return b"".join(parts) if parts else None


def process_wtv_metadata(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: WTV.pm, sub ProcessMetadata."""
    data, position = directory.data[directory.start :], 0
    verbose = session.verbose
    if verbose is not None:
        verbose.directory("WTV Metadata", size=len(data))
    while data[position : position + 16] == _WTV_METADATA and position + 0x18 < len(data):
        kind = get_integer(data, position + 0x10, 4, "II")
        size = get_integer(data, position + 0x14, 4, "II")
        start = position = position + 0x18
        while data[position : position + 2] not in {b"\0\0", b""} and position + 2 <= len(data):
            position += 2
        if position + 2 > len(data):
            session.warn("Corrupt metadata directory")
        tag = _name(data[start:position])
        position += 2
        value = data[position : position + size]
        if len(value) < size:
            break
        position += size
        if not table.tags(tag):
            name = re.sub(r"^(WTV_Metadata_)?WM/(WMRV)?", "", tag)
            new_tag(table, tag, tag_name(name))
            if verbose is not None:
                verbose.note(f"[adding WTV:{name}]")
        is_known = kind in {*_INTEGERS, _LONG, _GUID, _STRING}
        handle_tag(
            session,
            table,
            tag,
            _metadata_value(value, kind),
            size=size,
            format_name=f"format {kind}" if is_known else f"format Unknown({kind})",
        )
        if verbose is not None:
            verbose.dump(value)
    return True


def _metadata_value(data: bytes, kind: int) -> str | int:
    if kind in _INTEGERS:
        return int.from_bytes(data[:4], "little", signed=True)
    if kind == _LONG:
        return int.from_bytes(data[:8], "little")
    if kind == _GUID:
        return data.hex()
    text = data.decode("latin-1")
    return decode_text(text, "UTF16", "II") if kind == _STRING else text


# --- DV -------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Profile:
    """One of the kinds of DV, by a flag and a type in the header."""

    flag: int
    kind: int
    frame_size: int
    name: str
    colorimetry: str
    frame_rate: float
    height: int
    width: int


_NTSC, _PAL = 30000 / 1001, 25
_PROFILES = (
    _Profile(0, 0x00, 120000, "IEC 61834, SMPTE-314M - 525/60 (NTSC)", "4:1:1", _NTSC, 480, 720),
    _Profile(1, 0x00, 144000, "IEC 61834 - 625/50 (PAL)", "4:2:0", _PAL, 576, 720),
    _Profile(1, 0x00, 144000, "SMPTE-314M - 625/50 (PAL)", "4:1:1", _PAL, 576, 720),
    _Profile(
        *(0, 0x04, 240000, "DVCPRO50: SMPTE-314M - 525/60 (NTSC) 50 Mbps", "4:2:2"),
        *(_NTSC, 480, 720),
    ),
    _Profile(
        *(1, 0x04, 288000, "DVCPRO50: SMPTE-314M - 625/50 (PAL) 50 Mbps", "4:2:2"),
        *(_PAL, 576, 720),
    ),
    _Profile(
        *(0, 0x14, 480000, "DVCPRO HD: SMPTE-370M - 1080i60 100 Mbps", "4:2:2"),
        *(_NTSC, 1080, 1280),
    ),
    _Profile(
        *(1, 0x14, 576000, "DVCPRO HD: SMPTE-370M - 1080i50 100 Mbps", "4:2:2"),
        *(_PAL, 1080, 1440),
    ),
    _Profile(
        *(0, 0x18, 240000, "DVCPRO HD: SMPTE-370M - 720p60 100 Mbps", "4:2:2"),
        *(60000 / 1001, 720, 960),
    ),
    _Profile(
        *(1, 0x18, 288000, "DVCPRO HD: SMPTE-370M - 720p50 100 Mbps", "4:2:2"),
        *(50, 720, 960),
    ),
    _Profile(1, 0x01, 144000, "IEC 61883-5 - 625/50 (PAL)", "4:2:0", _PAL, 576, 720),
)
_DV_START = re.compile(rb"\x1f\x07\0[\x3f\xbf]")
_DV_OTHER_START = re.compile(rb"[\0\xff]\x3f\x07\0.{76}\xff\x3f\x07\x01", re.DOTALL)
_BLOCK = 80
_CONTROL, _DATE, _TIME = 0x61, 0x62, 0x63
_SAMPLE_RATES, _CHANNELS = (48000, 44100, 32000), (2, 0, 4)


def read_dv(session: Session, file: FileData, extension: str) -> bool:
    """Source: DV.pm, sub ProcessDV."""
    data = file[0:12000]
    start = _dv_start(data)
    if start is None or start + _BLOCK * 6 > len(data):
        return False
    set_file_type(session, extension)
    flag, kind = data[start + 3] >> 7, data[start + _BLOCK * 5 + 51] & 0x1F
    matching = (item for item in _PROFILES if (item.flag, item.kind) == (flag, kind))
    profile = next(matching, None)
    if flag == 1 and kind == 0 and data[4] & 7:
        profile = _PROFILES[2]
    if profile is None:
        session.warn("Unrecognized DV profile")
        return True
    byte_rate = profile.frame_size * profile.frame_rate
    values: dict[str, str | float] = {
        "ImageWidth": profile.width,
        "ImageHeight": profile.height,
        "Duration": len(file) / byte_rate,
        "TotalBitrate": 8 * byte_rate,
        "VideoFormat": profile.name,
        "FrameRate": profile.frame_rate,
        "Colorimetry": profile.colorimetry,
        **_dv_video(data, start),
        **_dv_audio(data, start + _BLOCK * 54 + 3),
    }
    table = tag_table(f"{_PREFIX}DV::Main")
    for tag in _DV_ORDER:
        if tag in values:
            handle_tag(session, table, tag, values[tag])
    return True


_DV_ORDER = (
    *("DateTimeOriginal", "ImageWidth", "ImageHeight", "Duration", "TotalBitrate"),
    *("VideoFormat", "VideoScanType", "FrameRate", "AspectRatio", "Colorimetry"),
    *("AudioChannels", "AudioSampleRate", "AudioBitsPerSample"),
)


def _dv_start(data: bytes) -> int | None:
    if match := _DV_START.search(data):
        return match.start()
    ends = (match.end() - 163 for match in _DV_OTHER_START.finditer(data))
    return next((start for start in ends if start >= 0), None)


def _dv_video(data: bytes, start: int) -> dict[str, str]:
    """Return the date, and what goes with it. They are in packs of five bytes."""
    date = time = ""
    is_wide = is_interlaced = None
    for block in range(start + _BLOCK, start + _BLOCK * 6, _BLOCK):
        if data[block] & 0xF0 != 0x50:
            continue
        for pack in range(block + 3, block + 78, 5):
            kind, *values = data[pack : pack + 5]
            if kind == _CONTROL:
                shape = values[1] & 7
                is_wide = shape == 2 or (not data[start + 4] & 7 and shape == 7)
                is_interlaced = values[2] & 0x10
            elif kind == _DATE:
                date = f"{values[3]:02x}:{values[2] & 0x1F:02x}:{values[1] & 0x3F:02x}"
                is_valid = date.replace(":", "").isdigit()
                date = ("20" if date < "9" else "19") + date if is_valid else ""
                time = ""
            elif kind == _TIME and date:
                time = f"{values[3] & 0x3F:02x}:{values[2] & 0x7F:02x}:{values[1] & 0x7F:02x}"
                break
            else:
                time = ""
    if not date or not time:
        return {}
    result = {"DateTimeOriginal": f"{date} {time}"}
    if is_wide is not None:
        result["AspectRatio"] = "16:9" if is_wide else "4:3"
        result["VideoScanType"] = "Interlaced" if is_interlaced else "Progressive"
    return result


def _dv_audio(data: bytes, position: int) -> dict[str, int]:
    if position + 4 >= len(data) or data[position] != 0x50:
        return {}
    kind, rate = data[position + 3] & 0x1F, data[position + 4] >> 3 & 7
    quantization = data[position + 4] & 7
    result = {"AudioBitsPerSample": 12 if quantization else 16}
    if rate < len(_SAMPLE_RATES):
        result["AudioSampleRate"] = _SAMPLE_RATES[rate]
    if kind < len(_CHANNELS):
        is_double = kind == 0 and quantization and rate == 2
        result["AudioChannels"] = 4 if is_double else _CHANNELS[kind]
    return result
