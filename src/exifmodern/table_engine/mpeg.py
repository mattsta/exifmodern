"""Read the headers of MPEG audio and video streams.

Source: ../exiftool/lib/Image/ExifTool/MPEG.pm.
"""

from __future__ import annotations

lazy import re

lazy from exifmodern.table_engine.directories import Directory, handle_tag, process_directory
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable, tag_table
lazy from exifmodern.table_engine.values import FileData, Stream, get_integer

_PREFIX = "Image::ExifTool::MPEG::"
_BITS = re.compile(r"Bit(\d{2})-?(\d{2})?")
_HAS_FRAMES, _HAS_BYTES, _HAS_CONTENTS, _HAS_SCALE, _HAS_LAME = 0x01, 0x02, 0x04, 0x08, 0x10


def read_mpeg(session: Session, file: FileData, extension: str) -> bool:
    """Source: sub ProcessMPEG."""
    if not re.match(rb"\0\0\x01[\xb0-\xbf]", file[0:4]):
        return False
    set_file_type(session, extension)
    return read_audio_and_video(session, file[0:0x40000], extension)


def read_audio_and_video(session: Session, data: bytes, extension: str) -> bool:
    """Read the first frame of each kind. Source: sub ParseMPEGAudioVideo."""
    session.fields.pop("AudioBitrate", None)
    session.fields.pop("VideoBitrate", None)
    found: set[bool] = set()
    success = False
    for index, match in enumerate(re.finditer(rb"\0\0\x01([\xb3\xc0])", data)):
        if not index and read_audio_frame(session, data[: match.end() - 3], extension):
            found.add(False)
        is_video = match[1] == b"\xb3"
        if is_video in found:
            continue
        block = data[match.end() : match.end() + 256]
        if len(block) < 4:
            break
        if (
            _read_video(session, block, extension)
            if is_video
            else read_audio_frame(session, block, extension)
        ):
            success = True
            found.add(is_video)
            if len(found) == 2:
                break
    return success


def _read_video(session: Session, data: bytes, extension: str) -> bool:
    """Source: sub ProcessMPEGVideo."""
    first, second = get_integer(data, 0, 4, "MM"), get_integer(data, 4, 4, "MM")
    # some aspect ratios and frame rates are not allowed
    if first & 0xF0 in {0x00, 0xF0} or not 1 <= first & 0x0F <= 8:
        return False
    set_file_type(session, extension, "MPEG")
    _read_bits(session, tag_table(f"{_PREFIX}Video"), first, second)
    return True


def _read_bits(session: Session, table: TagTable, *words: int) -> None:
    """Source: sub ProcessFrameHeader."""
    for tag in sorted(table.tag_ids):
        if match := _BITS.match(tag):
            first, last = int(match[1]), int(match[2] or match[1])
            word = words[first // 32]
            shift = 31 + 32 * (first // 32) - last
            handle_tag(session, table, tag, word >> shift & (1 << last - first + 1) - 1)


def read_audio_frame(
    session: Session, data: bytes, extension: str, *, only_layer_3: bool = False
) -> bool:
    """Source: sub ParseMPEGAudio."""
    position = 0
    while True:
        position = data.find(b"\xff", position)
        if position < 0 or position + 4 > len(data):
            return False
        word = get_integer(data, position, 4, "MM")
        if word & 0xFFE00000 != 0xFFE00000:
            position += 2
            continue
        if _is_audio_frame(word, only_layer_3=only_layer_3):
            break
        if extension != "MP3":
            return False
        position += 3
    set_file_type(session, extension)
    _read_bits(session, tag_table(f"{_PREFIX}Audio"), word)
    _read_variable_rate(session, data, position + 4)
    return True


def _is_audio_frame(word: int, *, only_layer_3: bool) -> bool:
    """Whether a header has none of the values that are reserved."""
    return not (
        word & 0x180000 == 0x080000
        or word & 0x060000 == 0
        or word & 0x00F000 in {0, 0x00F000}
        or word & 0x000C00 == 0x000C00
        or word & 0x000003 == 0x000002
        or (only_layer_3 and word & 0x060000 != 0x020000)
    )


def _read_variable_rate(session: Session, data: bytes, position: int) -> None:
    """Read what encoders add to the first frame."""
    version, mode = session.text("MPEG_Vers"), session.text("MPEG_Mode")
    if not version or not mode:
        return
    is_mono = mode == "3"
    position += (17 if is_mono else 32) if version == "3" else (9 if is_mono else 17)
    stream = Stream(data, position)
    head = stream.read(8)
    if len(head) < 8 or not head.startswith((b"Xing", b"Info")):
        return
    table = tag_table(f"{_PREFIX}Xing")
    is_variable, flags = head.startswith(b"Xing"), get_integer(head, 4, 4, "MM")
    scale = 0
    for flag, tag, size in (
        (_HAS_FRAMES, "1", 4),
        (_HAS_BYTES, "2", 4),
        (_HAS_CONTENTS, "", 100),
        (_HAS_SCALE, "3", 4),
    ):
        if not flags & flag:
            continue
        field = stream.read(size)
        if len(field) < size:
            return
        if tag == "3":
            scale = int.from_bytes(field)
        if tag and is_variable:
            handle_tag(session, table, tag, int.from_bytes(field))
    position = stream.position
    if flags & _HAS_LAME:
        if position + 348 > len(data):
            return
    elif position + 4 <= len(data) and data[position : position + 4] not in {b"LAME", b"GOGO"}:
        if encoder := _other_encoder(data):
            handle_tag(session, table, "4", encoder)
        return
    if len(data) - position < 9:
        return
    encoder = data[position : position + 9].decode("latin-1")
    if encoder < "LAME3.90":
        handle_tag(session, table, "4", data[position : position + 20].decode("latin-1"))
        return
    handle_tag(session, table, "4", encoder)
    if scale <= 100:
        handle_tag(session, table, "5", (100 - scale) // 10)
        handle_tag(session, table, "6", (100 - scale) % 10)
    directory = Directory(data=data, start=position, length=len(data) - position)
    process_directory(session, directory, tag_table(f"{_PREFIX}Lame"))


def _other_encoder(data: bytes) -> str:
    if b"RCA mp3PRO Encoder" in data:
        return "RCA mp3PRO"
    name = b"THOMSON mp3PRO Encoder"
    if (found := data.find(name)) >= 0:
        version = data[found + len(name) : found + len(name) + 6].decode("latin-1")
        return f"Thomson mp3PRO {version}" if len(version) == 6 else "Thomson mp3PRO"
    return "Gogo (<3.0)" if b"MPGE" in data else ""
