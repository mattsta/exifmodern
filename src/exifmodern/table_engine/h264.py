"""Read what cameras write in H.264 video: its size, and the data of the camera.

Source: ../exiftool/lib/Image/ExifTool/H264.pm.
"""

from __future__ import annotations

lazy import re
lazy from dataclasses import replace

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.directories import handle_tag
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagInfo, tag_table

_PREFIX = "Image::ExifTool::H264::"
_UNIT_START = re.compile(rb"\0{2,3}\x01")
_CAMERA_DATA, _SIZE_DATA = 0x06, 0x07
_USER_DATA, _END_OF_DATA = 5, 0x80
_USER_DATA_ID = b"\x17\xee\x8c\x60\xf8\x4d\x11\xd9\x8c\xd6\x08\0\x20\x0c\x9a\x66MDPM"
# the profiles from this one on tell more about colors
_HIGH_PROFILE = 100


@dataclass(slots=True)
class H264State:
    """What was found in the video of a file so far."""

    # how many frames had camera data
    frames: int = 0
    has_size: bool = False
    read_more: bool = False


def read_h264(session: Session, data: bytes) -> bool:
    """Read the start of a video stream, and return whether more of it is of use.

    Source: sub ParseH264Video.
    """
    state = session.h264
    wanted = {_CAMERA_DATA, _SIZE_DATA}
    found = False
    starts = [*_UNIT_START.finditer(data)]
    for index, start in enumerate(starts):
        position = start.end()
        end = starts[index + 1].start() if index + 1 < len(starts) else len(data)
        if position >= len(data):
            break
        kind = data[position]
        if kind & 0x80:
            session.warn("H264 forbidden bit error")
            break
        kind &= 0x1F
        verbose = session.verbose
        if kind not in wanted and verbose is None:
            continue
        # a 3 after two zeros is there so that the data have no start of a unit in them
        unit = data[position + 1 : end].replace(b"\0\0\x03", b"\0\0")
        if verbose is not None:
            verbose.say(f"  NAL Unit Type: 0x{kind:x} ({len(unit)} bytes)", above=1)
            verbose.dump(unit)
        if kind == _CAMERA_DATA:
            if state.frames:
                if not session.option("ExtractEmbedded"):
                    continue
                session.fields["DOC_NUM"] = str(state.frames)
            found = _read_camera_data(session, unit)
            session.fields.pop("DOC_NUM", None)
            if not found:
                continue
            state.frames += 1
        elif kind == _SIZE_DATA:
            if state.has_size:
                continue
            state.has_size = True
            _read_size(session, unit)
        wanted.discard(kind)
    if found or state.read_more:
        return False
    # the first frame of some cameras has no data
    state.read_more = True
    return True


class _Bits:
    """Reads numbers of any width. After the end it gives zeros."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._position = 0
        self._end = len(data) * 8

    @property
    def is_at_end(self) -> bool:
        return self._position >= self._end

    def take(self, count: int) -> int:
        count = min(count, self._end - self._position)
        first, last = self._position, self._position + count
        self._position = last
        number = int.from_bytes(self._data[first // 8 : (last + 7) // 8])
        return number >> -last % 8 & (1 << count) - 1

    def take_coded(self) -> int:
        """Read an Exp-Golomb number, whose zeros at the start tell its width."""
        zeros = 0
        while not self.is_at_end and not self.take(1):
            zeros += 1
        if self.is_at_end:
            return 0
        return (1 << zeros | self.take(zeros)) - 1

    def take_signed(self) -> int:
        value = self.take_coded() + 1
        return -(value >> 1) if value & 1 else value >> 1


def _read_size(session: Session, data: bytes) -> None:
    """Source: sub ParseSeqParamSet."""
    bits = _Bits(data)
    profile = bits.take(8)
    bits.take(16)
    bits.take_coded()
    if profile >= _HIGH_PROFILE:
        if bits.take_coded() == 3:
            bits.take(1)
        bits.take_coded()
        bits.take_coded()
        bits.take(1)
        _skip_scaling_matrices(bits)
    bits.take_coded()
    order = bits.take_coded()
    if order == 0:
        bits.take_coded()
    elif order == 1:
        bits.take(1)
        bits.take_coded()
        bits.take_coded()
        frames = bits.take_coded()
        while frames and not bits.is_at_end:
            bits.take_coded()
            frames -= 1
    bits.take_coded()
    bits.take(1)
    width, height = bits.take_coded(), bits.take_coded()
    has_only_frames = bits.take(1)
    if not has_only_frames:
        bits.take(1)
    bits.take(1)
    width = (width + 1) * 16
    height = (2 - has_only_frames) * (height + 1) * 16
    if bits.take(1):
        step = 4 - has_only_frames * 2
        width -= 4 * bits.take_coded()
        width -= 4 * bits.take_coded()
        height -= step * bits.take_coded()
        height -= step * bits.take_coded()
    if not bits.is_at_end and 160 <= width <= 4096 and 120 <= height <= 3072:
        table = tag_table(f"{_PREFIX}Main")
        handle_tag(session, table, "ImageWidth", width)
        handle_tag(session, table, "ImageHeight", height)


def _skip_scaling_matrices(bits: _Bits) -> None:
    """Source: sub DecodeScalingMatrices."""
    if not bits.take(1):
        return
    for index in range(8):
        if not bits.take(1):
            continue
        last = following = 8
        for item in range(16 if index < 6 else 64):
            if following:
                following = (last + bits.take_signed()) & 0xFF
            if not item and not following:
                break


def _read_camera_data(session: Session, data: bytes) -> bool:
    """Source: sub ProcessSEI."""
    position = 0
    while True:
        numbers: list[int] = []
        for _number in ("type", "size"):
            total = 0
            while True:
                if position >= len(data):
                    return False
                byte = data[position]
                position += 1
                total += byte
                if byte != 0xFF:
                    break
            if not numbers and total == _END_OF_DATA:
                return False
            numbers.append(total)
        kind, size = numbers
        if position + size > len(data):
            return False
        if session.verbose is not None:
            session.verbose.say(f"    (SEI type {kind})", above=1)
        if kind == _USER_DATA:
            break
        position += size
    if size <= 20 or not data.startswith(_USER_DATA_ID, position):
        return False
    with session.indented():
        _read_records(session, data[position + 20 :], size - 20)
    return True


def _read_records(session: Session, data: bytes, size: int) -> None:
    """Read records with a number and four bytes, some of which continue the one before.

    The last one may be cut. Then ExifTool takes what follows the ``size`` bytes for its rest.
    """
    table = tag_table(f"{_PREFIX}MDPM")
    records = [data[start : start + 5] for start in range(1, size, 5)][: data[0]]
    if session.verbose is not None:
        session.verbose.directory("MDPM", data[0])
    last = index = 0
    while index < len(records):
        first, tag, content = index, records[index][0], records[index][1:]
        index += 1
        if tag <= last:
            session.warn("Entries in MDPM directory are out of sequence")
            return
        last = tag
        info = session.choose(table, str(tag))
        if not isinstance(info, TagInfo):
            continue
        if info.unknown and not info.has("SetPrintConv"):
            info = replace(info, print_conv='sprintf("0x%.8x", unpack("N", $val))')
        # that is so as well if the entry is not for this camera
        entries = table.tags(str(tag))
        for _more in range(entries[0].number("Combine") if entries else 0):
            if index >= len(records) or records[index][0] != last + 1:
                break
            content += records[index][1:]
            last += 1
            index += 1
        place = f"{first}-{index - 1}" if index - 1 > first else first
        size = len(content)
        handle_tag(session, table, str(tag), data=content, size=size, info=info, index=place)
