"""Read ID3 tags, versions 1 and 2, and Lyrics3 blocks.

Source: ../exiftool/lib/Image/ExifTool/ID3.pm.
"""

from __future__ import annotations

lazy import re
lazy import struct
lazy import zlib

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
    VmValue,
)
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import (
    Directory,
    handle_tag,
    new_tag,
    process_directory,
)
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, tag_name, tag_table
lazy from exifmodern.table_engine.values import FileData, get_integer

_PREFIX = "Image::ExifTool::ID3::"
_ID3V1_SIZE, _ENHANCED_SIZE, _LYRICS_FOOTER = 128, 227, 15
_MAX_LYRICS = 5100
_MAX_INFLATED = 0x10000000
_FULL_NAMES = {"ALBUMARTISTSORT": "AlbumArtistSort", "ASIN": "ASIN"}
_WIDE = frozenset({1, 2})
_LANGUAGE = re.compile(r"[a-z]{3}")


@dataclass(slots=True)
class Id3Blocks:
    """What a file has at its start and end, before anything is read from it."""

    size: int = 0
    header_end: int = 0
    trailer_size: int = 0
    version: int = 0
    header: Directory | None = None
    old_tag: Directory | None = None
    enhanced_tag: Directory | None = None

    @property
    def is_present(self) -> bool:
        return self.header_end > 0 or self.old_tag is not None


def find_id3(session: Session, file: FileData, data_position: int = 0) -> Id3Blocks:
    """Find the tags, and read a Lyrics3 block. Source: first half of sub ProcessID3."""
    blocks = Id3Blocks()
    if file[0:3] == b"ID3":
        blocks.header_end = 3
        _find_header(session, file, data_position, blocks)
    end = len(file)
    start = end - _ID3V1_SIZE
    old = file[start:end] if start >= 0 else b""
    if old.startswith(b"TAG"):
        blocks.trailer_size = _ID3V1_SIZE
        blocks.size += _ID3V1_SIZE
        blocks.old_tag = Directory(
            data=old, length=len(old), data_position=data_position + start, name="ID3"
        )
        start -= _ENHANCED_SIZE
        enhanced = file[start : start + _ENHANCED_SIZE] if start >= 0 else b""
        if enhanced.startswith(b"TAG"):
            blocks.trailer_size += _ENHANCED_SIZE
            position = data_position + start
            blocks.enhanced_tag = Directory(
                data=enhanced, length=len(enhanced), data_position=position, name="ID3"
            )
    _read_lyrics(session, file, blocks)
    return blocks


def _find_header(session: Session, file: FileData, data_position: int, blocks: Id3Blocks) -> None:
    head = file[3:10]
    if len(head) < 7:
        session.warn("Short ID3 header")
        return
    version, flags, packed = struct.unpack(">HBI", head)
    size = _unsynchronized(packed)
    if size is None:
        session.warn("Invalid ID3 header")
        return
    shown = f"2.{version >> 8}.{version & 0xFF}"
    if version >= 0x0500:
        session.warn(f"Unsupported ID3 version: {shown}")
        return
    data = file[10 : 10 + size]
    if len(data) < size:
        session.warn("Truncated ID3 data")
        return
    if flags & 0x80 and version < 0x0400:
        data = data.replace(b"\xff\0", b"\xff")
    position = 10
    if flags & 0x40:
        extra = _unsynchronized(get_integer(data, 0, 4, "MM")) or 0
        if size < 4:
            session.warn("Bad ID3 extended header")
            return
        if extra > len(data):
            session.warn("Truncated ID3 extended header")
            return
        data = data[extra:]
        position += extra
    blocks.size += len(data) + 10
    blocks.version = version
    blocks.header_end = 10 + size + (10 if flags & 0x10 else 0)
    blocks.header = Directory(
        data=data, length=len(data), data_position=data_position + position, name=f"ID3v{shown}"
    )


def _unsynchronized(value: int) -> int | None:
    """Join the 7 bits that each byte has. Source: sub UnSyncSafe."""
    if value & 0x80808080:
        return None
    return value & 0x7F | value >> 1 & 0x3F80 | value >> 2 & 0x1FC000 | value >> 3 & 0xFE00000


def _read_lyrics(session: Session, file: FileData, blocks: Id3Blocks) -> None:
    end = len(file) - blocks.trailer_size
    footer = file[end - _LYRICS_FOOTER : end] if end >= _LYRICS_FOOTER else b""
    match = re.fullmatch(rb"(.{6})LYRICS(END|200)", footer, re.DOTALL)
    if match is None:
        return
    is_old = match[2] == b"END"
    digits = re.match(rb"\d*", match[1])
    size = _MAX_LYRICS if is_old else int((digits and digits[0]) or 0) + _LYRICS_FOOTER
    data = file[max(0, end - size) : end]
    begin = data.find(b"LYRICSBEGIN")
    if begin < 0:
        session.warn("Error reading Lyrics3 trailer")
        return
    position = begin + 11
    blocks.trailer_size += len(data) - begin
    table, verbose = tag_table(f"{_PREFIX}Lyrics3"), session.verbose
    if verbose is not None:
        verbose.say("Lyrics3:")
        verbose.enter()
        verbose.directory("Lyrics3", size=len(data))
        verbose.dump(data[begin:])
    _read_lyrics_fields(session, table, data, position, is_old=is_old)
    if verbose is not None:
        verbose.leave()


def _read_lyrics_fields(
    session: Session, table: TagTable, data: bytes, position: int, *, is_old: bool
) -> None:
    if is_old:
        text = data[position : len(data) - 9].decode("latin-1")
        handle_tag(session, table, "LYR", decode_text(text, _charset(session), "MM"))
        return
    while field := re.compile(rb"([^\n]{3})(\d{5})").match(data, position):
        tag, length = field[1].decode("latin-1"), int(field[2])
        position += 8
        if position + length > len(data):
            break
        if not table.tags(tag):
            new_tag(table, tag, tag_name(f"Lyrics3_{tag}"))
        text = data[position : position + length].decode("latin-1")
        handle_tag(session, table, tag, decode_text(text, _charset(session), "MM"))
        position += length
    if position != len(data) - _LYRICS_FOOTER:
        session.warn("Malformed Lyrics3 v2.00 block")


def read_id3_blocks(session: Session, blocks: Id3Blocks) -> None:
    """Read the tags that were found. Source: second half of sub ProcessID3."""
    session.add_extra_tag("ID3Size", blocks.size)
    if blocks.header is not None:
        version = blocks.version
        name = "v2_4" if version >= 0x0400 else "v2_3" if version >= 0x0300 else "v2_2"
        if session.verbose is not None:
            session.verbose.say(f"{blocks.header.name}:")
        with session.directory(blocks.header.name):
            reader = _FrameReader(session, tag_table(f"{_PREFIX}{name}"), version)
            reader.read(blocks.header.data, blocks.header.data_position)
    session.byte_order = "MM" if blocks.old_tag is not None else session.byte_order
    if blocks.old_tag is not None:
        if session.verbose is not None:
            session.verbose.say("ID3v1:")
        process_directory(session, blocks.old_tag, tag_table(f"{_PREFIX}v1"))
    if blocks.enhanced_tag is not None:
        if session.verbose is not None:
            session.verbose.say("ID3v1 Enhanced TAG:")
        process_directory(session, blocks.enhanced_tag, tag_table(f"{_PREFIX}v1_Enh"))


def process_id3(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read tags inside a chunk of another format. Source: sub ProcessID3Dir."""
    if session.verbose is not None:
        session.verbose.directory("ID3", size=len(directory.data))
    return process_id3_quietly(session, directory, table)


def process_id3_quietly(session: Session, directory: Directory, _table: TagTable) -> bool:
    """Read tags without telling about them as a directory. Source: sub ProcessID3."""
    if session.fields.get("DoneID3"):
        return False
    session.fields["DoneID3"] = "1"
    data = directory.data[directory.start : directory.start + directory.length]
    blocks = find_id3(session, data, directory.data_position + directory.start)
    if blocks.trailer_size:
        session.fields["DoneID3"] = str(blocks.trailer_size)
    if blocks.is_present:
        read_id3_blocks(session, blocks)
    return blocks.is_present


# --- text -------------------------------------------------------------------------------------


def _charset(session: Session) -> str:
    return str(session.option("CharsetID3"))


def _strings(session: Session, data: bytes, encoding: int | None = None) -> list[str]:
    """Return the strings of a frame. Source: sub DecodeString."""
    if not data:
        return []
    if encoding is None:
        encoding, data = data[0], data[1:]
    if encoding in {0, 3}:
        charset = "UTF8" if encoding else _charset(session)
        items = data.rstrip(b"\0").split(b"\0") if data.rstrip(b"\0") else []
        while items and not items[-1]:
            items.pop()
        return [decode_text(item.decode("latin-1"), charset, "MM") for item in items]
    if encoding not in _WIDE:
        text = data.rstrip(b"\0").decode("latin-1")
        return [f"<Unknown encoding {encoding}> {text}"]
    result, is_big = [], True
    while data:
        end = next((i for i in range(0, len(data) - 1, 2) if data[i : i + 2] == b"\0\0"), -1)
        if end < 0 and len(data) < 2:
            break
        item, data = (data, b"") if end < 0 else (data[:end], data[end + 2 :])
        if item[:2] in {b"\xfe\xff", b"\xff\xfe"}:
            is_big, item = item[:2] == b"\xfe\xff", item[2:]
        result.append(decode_text(item.decode("latin-1"), "UTF16", "MM" if is_big else "II"))
    return result


def _string(session: Session, data: bytes, encoding: int | None = None) -> str:
    return "/".join(_strings(session, data, encoding))


def _two_strings(session: Session, data: bytes, encoding: int | None = None) -> tuple[str, str]:
    first, second, *_others = [*_strings(session, data, encoding), "", ""]
    return first, second


def _user_tag_name(text: str) -> str:
    """Source: sub MakeTagName."""
    if text in _FULL_NAMES:
        return _FULL_NAMES[text]
    if not re.search(r"[a-z]", text):
        text = text.lower()
        text = upper_first(text)
    # the second letter of one pair cannot start the next
    text = re.sub(r"([a-z])[_ ]([a-z])", lambda match: match[1] + match[2].upper(), text)
    return tag_name(text)


def _in_language(info: TagInfo, code: str) -> TagInfo:
    code = code.lower()
    if not _LANGUAGE.fullmatch(code) or code == "eng":
        return info
    return info.in_language(code)


# --- frames -----------------------------------------------------------------------------------

_CHANNELS = (
    "Other",
    "Master",
    "Front-right",
    "Front-left",
    "Back-right",
    "Back-left",
    "Front-centre",
    "Back-centre",
    "Subwoofer",
)
# name, places of the change and of the peak, flag for an increase
_VOLUMES = (
    ("Right", 0, 2, 0x01),
    ("Left", 1, 3, 0x02),
    ("Back-right", 4, 6, 0x04),
    ("Back-left", 5, 7, 0x08),
    ("Center", 8, 9, 0x10),
    ("Bass", 10, 11, 0x20),
)


class _FrameError(ValueError):
    """The frame is damaged. The message is ExifTool's, and may be empty."""


@dataclass(slots=True)
class _FrameSource:
    """Where a frame is in the data of all frames."""

    data: bytes = b""
    data_position: int = 0
    start: int = 0
    size: int = 0


_OLD_FLAGS = {0x80: "Compress", 0x40: "Encrypt", 0x20: "GroupID"}
_FLAGS = {0x40: "GroupID", 0x08: "Compress", 0x04: "Encrypt", 0x02: "Unsync", 0x01: "DataLen"}


class _FrameReader:
    """Source: sub ProcessID3v2."""

    def __init__(self, session: Session, table: TagTable, version: int) -> None:
        self._session = session
        self._table = table
        self._version = version
        # of the frame that is being read
        self._source = _FrameSource()
        # frames that belong to the other version are read too
        others = {"v2_4": "v2_3", "v2_3": "v2_4"}
        other = others.get(table.name.rpartition("::")[2])
        self._other = tag_table(f"{_PREFIX}{other}") if other else None

    def read(self, data: bytes, data_position: int) -> None:
        """Read all frames. ``data_position`` is where they start in the file."""
        if self._session.verbose is not None:
            self._session.verbose.directory(self._table.group(1), 0, len(data))
            self._session.verbose.dump(data)
        self._source.data, self._source.data_position = data, data_position
        position, is_old = 0, self._version < 0x0300
        while position + (6 if is_old else 10) <= len(data):
            flags = 0
            if is_old:
                tag = data[position : position + 3]
                size = get_integer(data, position + 3, 3, "MM")
                position += 6
            else:
                tag, size, flags = struct.unpack_from(">4sIH", data, position)
                position += 10
            if not any(tag):
                return
            if self._version >= 0x0400:
                size = self._frame_size(data, position, size)
            if position + size > len(data):
                return
            self._source.start, self._source.size = position, size
            try:
                self._read_frame(tag.decode("latin-1"), data[position : position + size], flags)
            except _FrameError as error:
                if message := str(error):
                    self._session.warn(message)
            position += size

    def _frame_size(self, data: bytes, position: int, size: int) -> int:
        """Return the size of a frame, which some programs write in the wrong way."""
        safe = _unsynchronized(size)
        if size <= 0x7F or safe is None:
            return size
        if position + safe + 10 > len(data):
            if position + safe == len(data):
                self._session.warn("Missing ID3 terminating frame", 1)
            else:
                self._session.warn("Invalid ID3 frame size")
            return safe
        following = data[position + safe : position + safe + 4].decode("latin-1")
        if self._table.tags(following) or position + size + 10 > len(data):
            return safe
        # iTunes writes a plain number
        following = data[position + size : position + size + 4].decode("latin-1")
        return size if self._table.tags(following) else safe

    def _entry(self, tag: str) -> tuple[str, TagInfo | None]:
        """Return the name of a frame and its entry. An unknown one loses strange letters.

        Raises an error without a message if nobody wants to know about it.
        """
        session = self._session
        info = session.choose(self._table, tag) if self._table.tags(tag) else None
        if isinstance(info, TagInfo):
            return tag, info
        if self._other is not None and self._other.tags(tag):
            info = session.choose(self._other, tag)
            if isinstance(info, TagInfo):
                session.warn(f"Frame '{tag}' is not valid for this ID3 version", 1)
                return tag, info
        if not session.shows_unknown:
            raise _FrameError
        tag = re.sub(r"[^-\w]", "", tag, flags=re.ASCII) or "unknown"
        if self._table.tags(tag):
            return tag, None
        info = new_tag(self._table, tag, f"ID3_{tag}")
        info.properties["Binary"] = "1"
        return tag, info

    def _read_frame(self, tag: str, data: bytes, flags: int) -> None:
        tag, info = self._entry(tag)
        data = self._content(tag, data, flags)
        source, extra = self._source, self._flag_names(flags)
        if info is None:
            if self._session.verbose is not None:
                self._session.verbose.tag(
                    tag,
                    None,
                    data.decode("latin-1"),
                    table=self._table,
                    data=source.data,
                    start=source.start,
                    size=source.size,
                    position=source.data_position,
                    extra=extra,
                )
            return
        session, table = self._session, self._table
        value: VmValue
        match tag:
            case "TXX" | "TXXX":
                name, value = _two_strings(self._session, data)
                if name:
                    tag = f"{tag}_{name}"
                    info = self._user_entry(tag, name)
            case "WXX" | "WXXX":
                tag, value, info = self._read_user_link(tag, data, info)
            case "IPL" | "IPLS" | "GP1" | "MVI" | "MVN":
                value = _string(self._session, data)
            case "COM" | "COMM" | "ULT" | "USLT":
                _require(len(data) > 4, f"Short {tag} frame")
                name, text = _two_strings(self._session, data[4:], data[0])
                value = f"({name}) {text}" if name else text
                info = _in_language(info, data[1:4].decode("latin-1"))
            case "USER":
                _require(len(data) > 4, f"Short {tag} frame")
                value = _string(self._session, data[4:], data[0])
                info = _in_language(info, data[1:4].decode("latin-1"))
            case "CNT" | "PCNT":
                _require(len(data) >= 4, f"Short {tag} frame")
                value = int.from_bytes(data)
            case "PIC" | "APIC":
                value = self._read_picture(tag, data)
            case "POP" | "POPM":
                email, _separator, rest = data.partition(b"\0")
                _require(bool(rest), f"Invalid {tag} frame")
                value = f"{email.decode('latin-1')} {rest[0]} {int.from_bytes(rest[1:])}"
            case "OWNE":
                strings = _strings(self._session, data)
                if len(strings) > 1:
                    strings[1] = re.sub(r"^(\d{4})(\d{2})(\d{2})", r"\1:\2:\3 ", strings[1])
                value = " ".join(strings)
            case "RVA" | "RVAD":
                value = _relative_volume(tag, data)
            case "RVA2":
                value = _relative_volume_2(data)
            case "PRIV":
                session.fields["ID3_Ver"] = table.group(1)
                handle_tag(session, table, tag, data.decode("latin-1"))
                return
            case "GRP1" | "MVNM" | "MVIN" if not (info.text("Format") or info.sub_directory):
                value = data.strip(b"\0").decode("latin-1")
            case _ if tag.startswith("T"):
                value = _string(self._session, data)
            case _ if tag.startswith("W"):
                value = data.partition(b"\0")[0].decode("latin-1")
            case _ if info.text("Format") or info.sub_directory:
                handle_tag(session, table, tag, data=data)
                return
            case _:
                _require(info.has("Binary"), f"Don't know how to handle {tag} frame")
                value = data.decode("latin-1")
        handle_tag(
            session,
            table,
            tag,
            value,
            info=info,
            data=source.data,
            start=source.start,
            size=source.size,
            data_position=source.data_position,
            extra=extra,
        )

    def _flag_names(self, flags: int) -> str:
        """Tell what the flags of a frame say, for verbose output."""
        known = _OLD_FLAGS if self._version < 0x0400 else _FLAGS
        names = sorted(name for bit, name in known.items() if flags & bit)
        return f", Flags={','.join(names)}" if names else ""

    def _content(self, tag: str, data: bytes, flags: int) -> bytes:
        """Undo what the flags of a frame say."""
        if not flags:
            return data
        if self._version < 0x0400:
            compressed, encrypted, grouped = flags & 0x80, flags & 0x40, flags & 0x20
            unsynchronized = has_length = 0
        else:
            grouped, compressed, encrypted = flags & 0x40, flags & 0x08, flags & 0x04
            unsynchronized, has_length = flags & 0x02, flags & 0x01
        _require(not encrypted, "Encrypted frames currently not supported")
        if unsynchronized:
            data = data.replace(b"\xff\0", b"\xff")
        if grouped:
            _require(bool(data), f"Short {tag} frame")
            data = data[1:]
        if not has_length and not compressed:
            return data
        _require(len(data) >= 4, f"Short {tag} frame")
        length, data = _unsynchronized(int.from_bytes(data[:4])), data[4:]
        if compressed:
            inflater = zlib.decompressobj()
            try:
                data = inflater.decompress(data, _MAX_INFLATED)
            except zlib.error:
                data = b""
            _require(inflater.eof, f"Error inflating {tag} frame")
        _require(length is not None, f"Invalid length for {tag} frame")
        _require(length == len(data), f"Wrong length for {tag} frame")
        return data

    def _user_entry(self, tag: str, name: str) -> TagInfo:
        entries = self._table.tags(tag)
        return entries[0] if entries else new_tag(self._table, tag, _user_tag_name(name))

    def _read_user_link(self, tag: str, data: bytes, info: TagInfo) -> tuple[str, str, TagInfo]:
        is_wide = data[:1] in {b"\1", b"\2"}
        pattern = rb"(.(?:..)*?)\0\0(.*)" if is_wide else rb"(..*?)\0(.*)"
        match = re.match(pattern, data, re.DOTALL)
        if match is None:
            raise _FrameError(f"Invalid {tag} frame value")
        if name := _string(self._session, match[1]):
            tag = f"{tag}_{name}"
            if "url" not in name.lower():
                name += "_URL"
            info = self._user_entry(tag, name)
        link = match[2].partition(b"\0")[0].decode("latin-1")
        return tag, decode_text(link, _charset(self._session), "MM"), info

    def _read_picture(self, tag: str, data: bytes) -> str:
        _require(len(data) >= 4, f"Short {tag} frame")
        kind = rb".(...)(.)" if tag == "PIC" else rb".(.*?)\0(.)"
        text = rb"((?:..)*?)\0\0" if data[0] in _WIDE else rb"(.*?)\0"
        match = re.match(kind + text, data, re.DOTALL)
        if match is None:
            raise _FrameError(f"Invalid {tag} frame")
        details = (
            match[1].decode("latin-1"),
            match[2][0],
            _string(self._session, match[3], data[0]),
        )
        for index, detail in enumerate(details, 1):
            handle_tag(self._session, self._table, f"{tag}-{index}", detail)
        return data[match.end() :].decode("latin-1")


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise _FrameError(message)


def _relative_volume(tag: str, data: bytes) -> str:
    _require(len(data) > 1 and data[1] > 0, f"Short {tag} frame")
    flag, bits, data = data[0], data[1], data[2:]
    size, shown = (bits + 7) // 8, []
    for name, change_at, peak_at, increases in _VOLUMES:
        if len(data) < (peak_at + 1) * size:
            break
        change = int.from_bytes(data[change_at * size : (change_at + 1) * size])
        change = change if flag & increases else -change
        shown.append(f"{100 * change / ((1 << bits) - 1):+.1f}% {name}")
    return ", ".join(shown)


def _relative_volume_2(data: bytes) -> str:
    name, separator, _rest = data.partition(b"\0")
    position = len(name) + 1 if separator else 1
    shown = []
    while position + 4 <= len(data):
        channel = data[position]
        label = _CHANNELS[channel] if channel < len(_CHANNELS) else f"Unknown({channel})"
        decibels = int.from_bytes(data[position + 1 : position + 3], signed=True) / 512
        shown.append(f"{10 ** (decibels / 20 + 2) - 100:+.1f}% {label}")
        position += 4 + (data[position + 3] + 7) // 8
    text = ", ".join(shown)
    return f"{text} ({name.decode('latin-1')})" if separator and name else text


# --- frames with a structure ------------------------------------------------------------------


def process_private(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessPrivate."""
    data = directory.data[directory.start : directory.start + directory.length]
    if session.verbose is not None:
        session.verbose.directory("PRIV", 0, len(data))
    name, separator, content = data.partition(b"\0")
    if not separator:
        name, content = b"", data
    tag = name.decode("latin-1")
    if not table.tags(tag):
        tag = tag.replace("/", "_").replace(" ", "")
        if not re.fullmatch(r"[-\w]{1,24}", tag, re.ASCII):
            tag = "private"
        if not table.tags(tag):
            new_tag(table, tag, tag).properties["Binary"] = "1"
    size = len(content)
    key = handle_tag(session, table, tag, data=data, start=len(data) - size, size=size)
    if key is not None:
        session.tags[key].group1 = session.text("ID3_Ver")
    return True


def process_timed_text(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessSynText."""
    data = directory.data[directory.start : directory.start + directory.length]
    if session.verbose is not None:
        session.verbose.directory("SynLyrics", 0, len(data))
    if len(data) <= 6:
        return False
    encoding, time_unit, kind = data[0], data[4], data[5]
    is_wide = encoding in _WIDE
    ending = re.compile(rb"(?:..)*?\0\0" if is_wide else rb"[^\0]*\0", re.DOTALL)
    width = 2 if is_wide else 1
    head = ending.match(data, 6)
    if head is None:
        return False
    description, text_entry = (
        _in_language(table.tags(name)[0], data[1:4].decode("latin-1")) for name in ("desc", "text")
    )
    handle_tag(session, table, "type", kind)
    text = _string(session, data[6 : head.end() - width], encoding)
    handle_tag(session, table, "desc", text, info=description)
    position = head.end()
    while (found := ending.match(data, position)) and found.end() + 4 <= len(data):
        time = get_integer(data, found.end(), 4, "MM")
        shown = f"{time / 1000:.3f}" if time_unit == 2 else f"{time:04d}"
        if time_unit not in {1, 2}:
            shown += "?"
        text = _string(session, data[position : found.end() - width], encoding)
        handle_tag(session, table, "text", f"[{shown}]{text}", info=text_entry)
        position = found.end() + 4
    return True


def process_object(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessGEOB."""
    data = directory.data[directory.start : directory.start + directory.length]
    if session.verbose is not None:
        session.verbose.directory("GEOB", size=len(data))
    if len(data) < 4:
        session.warn("Short GEOB frame")
        return False
    text = rb"((?:..)*?)\0\0" if data[0] in _WIDE else rb"(.*?)\0"
    match = re.match(rb".(.*?)\0" + text + text, data, re.DOTALL)
    if match is None:
        session.warn("Invalid GEOB frame")
        return False
    kind = match[1].decode("latin-1")
    details = {
        "GEOB-Mime": kind,
        "GEOB-File": _string(session, match[2], data[0]),
        "GEOB-Desc": _string(session, match[3], data[0]),
    }
    for tag, value in details.items():
        if value:
            handle_tag(session, table, tag, value)
    content = data[match.end() :]
    if table.tags(kind):
        handle_tag(session, table, kind, data=content, start=0, size=len(content))
    else:
        handle_tag(session, table, "GEOB-Data", ScalarReferenceValue(content.decode("latin-1")))
    return True
