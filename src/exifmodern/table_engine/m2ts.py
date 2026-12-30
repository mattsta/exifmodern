"""Read MPEG-2 transport streams: the M2TS and MTS files of video cameras.

Source: ../exiftool/lib/Image/ExifTool/M2TS.pm.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Iterator
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.dashcam_streams import (
    read_named_stream,
    read_unnamed_stream,
)
lazy from exifmodern.table_engine.directories import handle_tag
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.h264 import read_h264
lazy from exifmodern.table_engine.ligo_gps import read_ligo_gps
lazy from exifmodern.table_engine.misb import read_misb
lazy from exifmodern.table_engine.mpeg import read_audio_and_video, read_audio_frame
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import Lookup, tag_table
lazy from exifmodern.table_engine.values import FileData, get_integer

_PREFIX = "Image::ExifTool::M2TS::"
_SYNC = 0x47
_PACKET_SIZE, _TIMED_PACKET_SIZE = 188, 192
# enough for four packets, wherever the first one starts
_HEAD_SIZE = 768
_FOUR_PACKETS = bytes([_SYNC] * 4)
_PACKETS_AT_ONCE = 64
_AC3_START = re.compile(rb"\x0b\x77..(.)", re.DOTALL)
# the metadata may come after a header of their own
_MISB_START = re.compile(rb"(.{5})?\x06\x0e\x2b\x34", re.DOTALL)
_AC3_DESCRIPTOR = 0x81
# what a stream of MISB metadata has as a descriptor
_KLV_DESCRIPTOR = b"KLVA"
_H264 = 0x1B
_METADATA = 0x15
# the kind of streams that no table lists
_UNLISTED = -1
_NAMED_GPS_STREAM = 0x0300
_WITHOUT_HEADER = frozenset({0xBC, 0xBE, 0xBF, 0xF0, 0xF1, 0xF2, 0xF8, 0xFF})
_GPS_STREAMS = frozenset({0x0300, 0x01E4, 0x0E1B, 0x0E1A})
_FIXED_STREAMS = {
    0: "Program Association Table",
    1: "Conditional Access Table",
    2: "Transport Stream Description Table",
    0x1FFF: "Null Packet",
}
_TABLE_NAMES = {
    0x00: "Program Association",
    0x01: "Conditional Access",
    0x02: "Program Map",
    0x03: "Transport Stream Description",
    0x40: "Actual Network Information",
    0x41: "Other Network Information",
    0x42: "Actual Service Description",
    0x46: "Other Service Description",
    0x4A: "Bouquet Association",
    0x4E: "Actual Event Information - Present/Following",
    0x4F: "Other Event Information - Present/Following",
    0x50: "Actual Event Information - Schedule",
    0x60: "Other Event Information - Schedule",
    0x70: "Time/Date",
    0x71: "Running Status",
    0x72: "Stuffing",
    0x73: "Time Offset",
    0x7E: "Discontinuity Information",
    0x7F: "Selection Information",
}
# how far to look for the last time from the end of the file
_MAX_BACK = 512000
_CLOCK_WRAP = 0x80000000 * 1200


def read_transport_stream(session: Session, file: FileData, extension: str) -> bool:
    """Source: sub ProcessM2TS."""
    layout = _packet_layout(file)
    if layout is None:
        return False
    start, time_size = layout
    set_file_type(session, extension, "M2TS" if time_size else "M2T")
    if start:
        session.warn("File doesn't begin with the start of a packet")
    session.byte_order = "MM"
    reader = _StreamReader(session, file, start, time_size)
    reader.read()
    return True


def _packet_layout(file: FileData) -> tuple[int, int] | None:
    """Return where the first packet starts, and the size of the time before each."""
    head = file[0:_HEAD_SIZE]
    if len(head) < _HEAD_SIZE:
        return None
    layouts = (
        (position, time_size)
        for position in range(_TIMED_PACKET_SIZE)
        for time_size in (4, 0)
        if _is_start(head, position, _PACKET_SIZE + time_size)
    )
    first = next(layouts, None)
    if first is None:
        return None
    start, time_size = first
    if time_size:
        # all four times may have a byte that looks like the start of a packet
        later = (start + step for step in (4, 3, 2, 1))
        start = next((at for at in later if _is_start(head, at, _TIMED_PACKET_SIZE)), start)
    start -= time_size
    # part of the first time may be missing
    start += _TIMED_PACKET_SIZE if start < 0 else 0
    size = 4 * (_PACKET_SIZE + time_size)
    return (start, time_size) if len(file[start : start + size]) == size else None


def _is_start(head: bytes, position: int, size: int) -> bool:
    """Return whether four packets of a size start at a position."""
    return head[position : position + 3 * size + 1 : size] == _FOUR_PACKETS


@dataclass(slots=True)
class _Stream:
    """One of the streams in the file, which its packets call by number."""

    kind: int | None = None
    name: str = ""
    # the program whose map this is
    program: int | None = None
    data: bytes | None = None
    is_from_start: bool = False
    section_size: int = 0
    packet_size: int | None = None
    is_done: bool = False


@dataclass(slots=True)
class _Times:
    first: int | None = None
    last: int | None = None


@dataclass(slots=True)
class _StreamReader:
    session: Session
    file: FileData
    start: int
    time_size: int
    streams: dict[int, _Stream] = field(default_factory=dict)
    # streams that are still to be read, and whether nothing of them was found yet
    needed: dict[int, bool] = field(default_factory=lambda: {0: True})
    is_at_end: bool = False
    times: _Times = field(default_factory=_Times)

    @property
    def packet_size(self) -> int:
        return _PACKET_SIZE + self.time_size

    def read(self) -> None:
        session = self.session
        for number, name in _FIXED_STREAMS.items():
            self.streams[number] = _Stream(name=name, is_done=number > 0)
        if int(session.option("ExtractEmbedded") or 0) > 2:
            for number in _GPS_STREAMS:
                self.streams[number] = _Stream(kind=_UNLISTED, name="unregistered dashcam GPS")
                self.needed[number] = True
        position, is_complete = self._read_forward()
        last = self.times.last
        if is_complete and self.times.first is not None and not session.fast_level:
            last = self._last_time(position)
        first = self.times.first
        if first is not None and last is not None:
            last += _CLOCK_WRAP if first > last else 0
            handle_tag(session, tag_table(f"{_PREFIX}Main"), "Duration", last - first)
        if session.verbose is not None:
            missing = sorted(f"0x{number:02x}" for number, is_new in self.needed.items() if is_new)
            if missing:
                session.verbose.say(f"End of file.  Missing PID(s): {' '.join(missing)}")
            else:
                place = "of file" if self.is_at_end else "scan"
                session.verbose.say(f"End {place}.  All PID's parsed.")
        for number in sorted(self.streams, key=str):
            if (data := self.streams[number].data) is not None:
                self._parse(number, data)
        if session.has_option("ExtractEmbedded"):
            self._read_ligo_trailer()

    def _packets(self) -> Iterator[tuple[int, bytes]]:
        """Yield each packet with its position."""
        size, position = self.packet_size, self.start
        while len(block := self.file[position : position + size * _PACKETS_AT_ONCE]) >= size:
            for start in range(0, len(block) - size + 1, size):
                yield position + start, block[start : start + size]
            position += len(block)

    def _read_forward(self) -> tuple[int, bool]:
        """Read until nothing is needed, and return where that was and whether it happened."""
        position = self.start
        for position, packet in self._packets():
            if not self.needed:
                return position, True
            if not self._read_packet(position, packet):
                return position, False
        self.is_at_end = bool(self.needed)
        return position + self.packet_size, not self.needed

    def _show_packet(self, position: int, packet: bytes) -> None:
        verbose, start = self.session.verbose, self.time_size
        if verbose is None or verbose.level < 2:
            return
        verbose.say(f"Transport packet {perl_string(position / len(packet))}:")
        verbose.dump(packet, position=position)
        if start:
            verbose.say(f"  Timecode:   0x{get_integer(packet, 0, 4, 'MM'):04x}")
        number = int.from_bytes(packet[start + 1 : start + 3]) & 0x1FFF
        stream = self.streams.get(number)
        name = f"({stream.name})" if stream and stream.name else "<not in Program Map Table!>"
        verbose.say(f"  Packet ID:  0x{number:04x} {name}")
        verbose.say(f"  Start Flag: {'Yes' if packet[start + 1] & 0x40 else 'No'}")

    def _name_stream(self, number: int, name: str) -> _Stream:
        stream = self.streams.setdefault(number, _Stream())
        stream.name = name
        if self.session.verbose is not None:
            self.session.verbose.say(f"  PID(0x{number:04x}) --> {name}")
        return stream

    def _show_descriptor(self, name: str, kind: int, data: bytes) -> None:
        if self.session.verbose is not None:
            text = "".join(chr(c) if 0x1F < c < 0x7F else f"\\x{c:02x}" for c in data)
            self.session.verbose.say(f'    {name} Descriptor: Type=0x{kind:02x} "{text}"', above=1)

    def _payload_start(self, packet: bytes) -> int | None:
        """Take note of the time, and return where the data start."""
        position = self.time_size + 4
        if packet[self.time_size + 3] & 0x20:
            size = packet[position]
            position += 1
            if position + size > len(packet):
                self.session.warn("Invalid adaptation field length")
                return None
            if size > 6 and packet[position] & 0x10:
                base = get_integer(packet, position + 1, 4, "MM")
                rest = get_integer(packet, position + 5, 2, "MM")
                self.times.last = 300 * (2 * base + (rest >> 15)) + (rest & 0x1FF)
                if self.times.first is None:
                    self.times.first = self.times.last
            position += size
        return position

    def _read_packet(self, start: int, packet: bytes) -> bool:
        """Return whether to go on with the next packet."""
        head = packet[self.time_size : self.time_size + 4]
        if head[0] != _SYNC:
            self.session.warn("M2TS synchronization error")
            return False
        self._show_packet(start, packet)
        position = self._payload_start(packet)
        if position is None:
            return False
        if not head[3] & 0x10:
            return True
        number, is_start = int.from_bytes(head[1:3]) & 0x1FFF, bool(head[1] & 0x40)
        stream = self.streams.setdefault(number, _Stream())
        if number == 0 or stream.program is not None:
            return self._read_section(number, stream, packet, position, is_start=is_start)
        if not stream.is_done:
            self._read_elementary(number, stream, packet, position, is_start=is_start)
        else:
            self.needed.pop(number, None)
        return True

    def _finish(self, number: int, stream: _Stream) -> None:
        self.needed.pop(number, None)
        stream.is_done = True

    # --- tables of programs and streams -------------------------------------------------------

    def _read_section(
        self, number: int, stream: _Stream, packet: bytes, position: int, *, is_start: bool
    ) -> bool:
        warn, data = self.session.warn, packet
        if is_start:
            position += 1 + (packet[position] if position < len(packet) else 0)
            if position >= len(packet):
                warn("Bad pointer field")
                return False
        else:
            if not stream.section_size or stream.data is None:
                return True
            missing = stream.section_size - len(stream.data)
            stream.data += packet[position : position + missing]
            if len(stream.data) < stream.section_size:
                return True
            data, position = stream.data, 0
            stream.data, stream.section_size = None, 0
        if position + 8 > len(data):
            warn("Truncated payload")
            return False
        kind, expected = data[position], 2 if number else 0
        verbose = self.session.verbose
        name = f"{_table_name(kind)} Table"
        if kind != expected:
            if verbose is not None:
                verbose.say(f"  (skipping {name})", above=1)
            self._finish(number, stream)
            return True
        if data[position + 1] & 0xC0 != 0x80:
            warn(f"Bad {name}")
            return False
        length = get_integer(data, position + 1, 2, "MM") & 0xFFF
        if length > 1021:
            warn(f"Invalid {name} length")
            return False
        if len(data) < length + 3:
            stream.data, stream.section_size = data[position:], length + 3
            return True
        program = get_integer(data, position + 3, 2, "MM")
        if verbose is not None:
            verbose.say(f"  {name} length: {length}", above=1)
            verbose.say(
                f"  Program No: {program}" if number else f"  Stream ID:  0x{program:x}", above=1
            )
            verbose.say(f"  Section No: {data[position + 6]}", above=1)
            verbose.say(f"  Last Sect.: {data[position + 7]}", above=1)
        end = position + length - 1
        if number == 0:
            self._read_programs(data, position + 8, end)
        elif not self._read_streams(stream, program, data, position + 8, end):
            return False
        if number in self.needed:
            self._finish(number, stream)
        return True

    def _read_programs(self, data: bytes, position: int, end: int) -> None:
        for start in range(position, end - 3, 4):
            if start + 4 > len(data):
                break
            number = get_integer(data, start + 2, 2, "MM") & 0x1FFF
            program = get_integer(data, start, 2, "MM")
            stream = self._name_stream(number, f"Program {program} Map")
            stream.program = program
            if not stream.is_done:
                self.needed[number] = True

    def _read_streams(
        self, stream: _Stream, program: int, data: bytes, position: int, end: int
    ) -> bool:
        warn, table = self.session.warn, tag_table(f"{_PREFIX}Main")
        if position + 4 > len(data):
            warn("Truncated PMT")
            return False
        clock = get_integer(data, position, 2, "MM") & 0x1FFF
        self._name_stream(clock, f"Program {program} Clock Reference")
        size = get_integer(data, position + 2, 2, "MM") & 0xFFF
        position += 4 + size
        if position > len(data):
            warn("Truncated program info")
            return False
        for kind, content in _descriptors(data[position - size : position]):
            self._show_descriptor("Program", kind, content)
        while position <= end - 5 and position + 5 <= len(data):
            kind = data[position]
            number = get_integer(data, position + 1, 2, "MM") & 0x1FFF
            size = get_integer(data, position + 3, 2, "MM") & 0xFFF
            known = number in self.streams and bool(self.streams[number].name)
            name = _kind_name(kind)
            found = self._name_stream(number, f"Program {program} {name} (0x{kind:02x})")
            if match := re.search(r"Audio|Video", name):
                if not known:
                    handle_tag(self.session, table, f"{match[0]}StreamType", kind)
                if not found.is_done:
                    self.needed[number] = True
            found.kind = kind
            position += 5
            if position + size > len(data):
                warn("Truncated ES info")
                break
            for kind, content in _descriptors(data[position : position + size]):
                if content == _KLV_DESCRIPTOR and not found.is_done:
                    self.needed[number] = True
                self._show_descriptor("ES", kind, content)
                if kind == _AC3_DESCRIPTOR and len(content) >= 3 and not stream.is_done:
                    self._read_ac3_descriptor(content)
            position += size
        return True

    def _read_ac3_descriptor(self, data: bytes) -> None:
        table = tag_table(f"{_PREFIX}AC3")
        rate, channels = data[1], data[2]
        handle_tag(self.session, table, "AudioBitrate", rate >> 2)
        handle_tag(self.session, table, "SurroundMode", rate & 3)
        handle_tag(self.session, table, "AudioChannels", channels >> 1 & 0xF)

    # --- the streams themselves ---------------------------------------------------------------

    def _read_elementary(
        self, number: int, stream: _Stream, packet: bytes, position: int, *, is_start: bool
    ) -> None:
        if is_start:
            if stream.data is not None:
                more = self._parse(number, stream.data)
                stream.data, stream.is_from_start = None, False
                # there is no result if the table with its kind comes later
                if more is False:
                    self._finish(number, stream)
                    return
                self.needed[number] = False
            if position + 6 > len(packet) or packet[position : position + 3] != b"\0\0\x01":
                return
            kind = packet[position + 3]
            size = get_integer(packet, position + 4, 2, "MM")
            if self.session.verbose is not None:
                self.session.verbose.say(f"  Stream ID:  0x{kind:02x}", above=1)
                self.session.verbose.say(f"  Packet Len: {size}", above=1)
            position += 6
            if kind not in _WITHOUT_HEADER:
                if position + 3 > len(packet):
                    return
                if packet[position] & 0xC0 != 0x80:
                    self.session.warn("Bad PES syntax")
                    return
                position += 3 + packet[position + 2]
                if position >= len(packet):
                    return
            stream.data, stream.is_from_start = packet[position:], True
            stream.packet_size = size - 8 if size > 8 else None
        else:
            if stream.data is None:
                if number not in _GPS_STREAMS:
                    return
                stream.data = b""
            stream.data += packet[position:]
        if len(stream.data) < _wanted_size(stream):
            return
        found = self._parse(number, stream.data)
        if found is None:
            return
        more = found or not stream.is_from_start
        stream.data, stream.is_from_start = None, False
        if more:
            self.needed[number] = False
        else:
            self._finish(number, stream)

    def _parse(self, number: int, data: bytes) -> bool | None:
        """Read the start of a stream, and return whether more of it is of use.

        Returns ``None`` for a stream whose kind is not known yet. Source: sub ParsePID.
        """
        session, stream = self.session, self.streams[number]
        if session.verbose is not None and session.verbose.level > 1 and stream.kind is not None:
            place = f"0x{number:04x} ({stream.name})"
            session.verbose.say(f"Parsing stream {place} {len(data)} bytes")
            session.verbose.dump(data)
        match stream.kind:
            case None:
                return None
            case 0x01 | 0x02:
                return not read_audio_and_video(session, data, "")
            case 0x03 | 0x04:
                return not read_audio_frame(session, data, "")
            case 0x1B:
                more = read_h264(session, data)
                if session.option("ExtractEmbedded"):
                    return True
                message = "The ExtractEmbedded option may find more tags in the video data"
                session.warn(message, 7)
                return more
            case 0x06 if number == _NAMED_GPS_STREAM:
                found = read_named_stream(session, data)
                session.timed.has_good_gps |= found
                return found
            case 0x06 | 0x15 if match := _MISB_START.match(data):
                found = read_misb(session, data, 5 if match[1] else 0)
                level = int(session.option("ExtractEmbedded") or 0)
                if not level:
                    # the first packet is enough
                    message = "Use the ExtractEmbedded option to extract all timed metadata"
                    session.warn(message, 7)
                    return False
                return found or level > 2
            case -1:
                return read_unnamed_stream(session, number, data)
            case 0x81 | 0x87 | 0x91:
                if match := _AC3_START.search(data):
                    table = tag_table(f"{_PREFIX}AC3")
                    handle_tag(session, table, "AudioSampleRate", match[1][0] >> 6)
        return False

    def _read_ligo_trailer(self) -> None:
        end = len(self.file)
        footer = self.file[max(0, end - 8) : end]
        length = int.from_bytes(footer[4:])
        if len(footer) == 8 and footer.startswith((b"&&&&", b"####")) and length < end:
            read_ligo_gps(self.session, self.file[end - length : end], "LigoTrailer", 8)

    # --- the last time ------------------------------------------------------------------------

    def _last_time(self, position: int) -> int | None:
        """Look for the last time from the end of the file on."""
        if self.session.verbose is not None:
            self.session.verbose.say("[Starting backscan for last PCR]")
        size, length = self.packet_size, len(self.file)
        end = length // size * size
        limit = position
        if _MAX_BACK // size < (length - position) // size:
            limit = end - _MAX_BACK // size * size
            forward = None
        else:
            forward = self.times.last
        self.times.last = None
        while end - size >= limit:
            end -= size
            packet = self.file[end : end + size]
            if packet[self.time_size] != _SYNC:
                break
            self._show_packet(end, packet)
            if self._payload_start(packet) is None:
                break
            if self.times.last is not None:
                return self.times.last
        return forward


def _kind_name(kind: int) -> str:
    names = tag_table(f"{_PREFIX}Main").tags("VideoStreamType")[0].print_conv
    text = names.entries.get(str(kind)) if isinstance(names, Lookup) else None
    return text or ("Reserved" if kind < 0x7F else "Private")


def _table_name(kind: int) -> str:
    return _TABLE_NAMES.get(kind) or f"Unknown (0x{kind:x})"


def _descriptors(data: bytes) -> Iterator[tuple[int, bytes]]:
    position = 0
    while position < len(data) - 2:
        kind, size = data[position], data[position + 1]
        position += 2
        if position + size > len(data):
            return
        yield kind, data[position : position + size]
        position += size


def _wanted_size(stream: _Stream) -> int:
    """Return how much of a stream to read before looking at it."""
    if not stream.kind or stream.kind == _H264:
        return 1024
    if stream.kind == _METADATA:
        return min(1024, 1024 if stream.packet_size is None else stream.packet_size)
    return 256
