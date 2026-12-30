"""Read audio files: AAC, AIFF, APE, DSF, FLAC, MP3, MPC, Ogg, WavPack.

Each reader names its source, a sub in a module of ../exiftool/lib/Image/ExifTool.
"""

from __future__ import annotations

lazy import re
lazy import struct
lazy from collections.abc import Callable

lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
    VmValue,
)
lazy from exifmodern.table_engine.binary_data import process_binary_data
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import (
    Directory,
    handle_tag,
    new_tag,
    process_directory,
)
lazy from exifmodern.table_engine.file_types import override_file_type, set_file_type
lazy from exifmodern.table_engine.id3 import find_id3, read_id3_blocks
lazy from exifmodern.table_engine.mpeg import read_audio_and_video, read_audio_frame
lazy from exifmodern.table_engine.riff import read_riff
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import SPECIAL_TAGS, TagInfo, TagTable, tag_name, tag_table
lazy from exifmodern.table_engine.values import FileData, Stream, get_integer

# reads what follows ID3 tags, from a position on; the last argument is the file's extension
type AudioReader = Callable[[Session, FileData, int, str], bool]

_PREFIX = "Image::ExifTool::"
_MAX_CHUNK = 100_000_000
# of a chunk that verbose output shows
_MAX_SHOWN = 1_024_000


def read_audio(session: Session, file: FileData, extension: str) -> bool:
    """Read a file of a type that may have ID3 tags. Source: ID3.pm, sub ProcessID3."""
    file_type = session.text("FILE_TYPE")
    reader = _READERS[file_type]
    if session.fields.get("DoneID3"):
        return reader(session, file, 0, extension)
    session.fields["DoneID3"] = "1"
    blocks = find_id3(session, file)
    if blocks.trailer_size:
        session.fields["DoneID3"] = str(blocks.trailer_size)
    if not blocks.is_present:
        return reader(session, file, 0, extension)
    for name in dict.fromkeys((file_type, *_READERS)):
        session.fields["FILE_TYPE"] = name
        if _READERS[name](session, file, blocks.header_end, extension):
            break
    session.fields["FILE_TYPE"] = file_type
    set_file_type(session, extension, "MP3")
    read_id3_blocks(session, blocks)
    if file_type == "MP3" and not session.fields.get("DoneAPE"):
        _read_ape(session, file, 0, extension)
    return True


def _name_in_words(tag: str) -> str:
    """Make a name from words between other characters."""
    name = tag.lower()
    name = upper_first(name)
    name = re.sub(r"[^-\w]+(.?)", lambda m: m[1].upper(), name, flags=re.ASCII | re.DOTALL)
    return re.sub(r"([a-z0-9])_([a-z])", lambda match: match[1] + match[2].upper(), name)


# --- MP3 --------------------------------------------------------------------------------------


def _read_mp3(session: Session, file: FileData, start: int, extension: str) -> bool:
    """Source: ID3.pm, sub ProcessMP3."""
    size = 8192 if extension == "MP3" else 256
    data = file[start : start + size]
    if re.search(rb"\0\0\x01[\xb3\xc0]", data):
        success = read_audio_and_video(session, file[start : start + 0x10000], extension)
    else:
        # MUS files are of layer 2
        success = read_audio_frame(session, data, extension, only_layer_3=extension != "MUS")
    if success and not session.fields.get("DoneAPE"):
        _read_ape(session, file, start, extension)
    return success


# --- APE and MPC ------------------------------------------------------------------------------


def _read_ape(session: Session, file: FileData, start: int, extension: str) -> bool:
    """Source: APE.pm, sub ProcessAPE."""
    session.fields["DoneAPE"] = "1"
    head = b""
    end = start + 32
    if session.tags.get("FileType") is None:
        head = file[start:end]
        if len(head) < 32 or not head.startswith((b"MAC ", b"APETAGEX")):
            return False
        set_file_type(session, extension)
        session.byte_order = "II"
        if head.startswith(b"MAC "):
            _read_ape_header(session, file, head)
            head = b""
    if not head:
        trailer_size = int(session.text("DoneID3") or 0)
        end = len(file) - (trailer_size if trailer_size > 1 else 0)
        head = file[end - 32 : end] if end >= 32 else b""
        if not head.startswith(b"APETAGEX"):
            return True
        session.byte_order = "II"
        end -= get_integer(head, 12, 4, "II")
    size, count = get_integer(head, 12, 4, "II") - 32, get_integer(head, 16, 4, "II")
    data = file[end : end + size] if 0 <= size < 0x80000000 and end >= 0 else b""
    verbose = session.verbose if len(data) == size else None
    if verbose is not None:
        verbose.enter()
        verbose.directory(f"APEv{get_integer(head, 8, 4, 'II') / 1000:.15g}", count, size)
        verbose.dump(data, position=end)
    if len(data) != size or not _read_ape_items(session, data, count, end):
        session.warn("Bad APE trailer")
    if verbose is not None:
        verbose.leave()
    return True


def _read_ape_header(session: Session, file: FileData, head: bytes) -> None:
    if get_integer(head, 4, 2, "II") <= 3970:
        data, name = head[4:], "OldHeader"
    else:
        position, size = get_integer(head, 8, 4, "II"), get_integer(head, 12, 4, "II")
        data, name = file[position : position + size], "NewHeader"
        if (position | size) & 0x80000000 or len(data) < size:
            return
    directory = Directory(data=data, length=len(data))
    process_directory(session, directory, tag_table(f"{_PREFIX}APE::{name}"))


def _read_ape_items(session: Session, data: bytes, count: int, data_position: int) -> bool:
    table = tag_table(f"{_PREFIX}APE::Main")
    position = 0
    for index in range(count):
        end = data.find(b"\0", position + 8)
        if position + 8 > len(data) or end < 0:
            return False
        size, flags = get_integer(data, position, 4, "II"), get_integer(data, position + 4, 4, "II")
        tag = data[position + 8 : end].decode("latin-1")
        tag += "." if tag in SPECIAL_TAGS else ""
        position = end + 1
        if position + size > len(data):
            return False
        content = data[position : position + size]
        value: VmValue = content.decode("latin-1")
        if flags & 0x06 == 0x02:
            if tag.startswith("Cover Art") and (match := re.match(rb"([\x20-\x7e]*)\0", content)):
                content = content[match.end() :]
                if match[1]:
                    description = match[1].decode()
                    handle_tag(session, table, _ape_tag(session, table, f"{tag} Desc"), description)
            value = ScalarReferenceValue(content.decode("latin-1"))
        handle_tag(
            session,
            table,
            _ape_tag(session, table, tag),
            value,
            data=data,
            start=position,
            size=size,
            data_position=data_position,
            index=index,
        )
        position += size
    return True


def _ape_tag(session: Session, table: TagTable, tag: str) -> str:
    if not table.tags(tag):
        info = new_tag(table, tag, tag_name(_name_in_words(tag)))
        if tag.startswith("Cover Art") and not tag.endswith("Desc"):
            info.properties["Groups"] = {"2": "Preview"}
    return tag


def _read_mpc(session: Session, file: FileData, start: int, extension: str) -> bool:
    """Source: MPC.pm, sub ProcessMPC."""
    head = file[start : start + 32]
    if len(head) < 32 or not head.startswith(b"MP+"):
        return False
    set_file_type(session, extension)
    if head[3] & 0x0F == 7:
        session.byte_order = "II"
        if session.verbose is not None:
            session.verbose.say("MPC Header (32 bytes):")
            session.verbose.dump(head, position=start)
        directory = Directory(data=head, length=len(head), data_position=start)
        process_directory(session, directory, tag_table(f"{_PREFIX}MPC::Main"))
    else:
        session.warn("Audio info currently not extracted from this version MPC file")
    return _read_ape(session, file, start, extension)


def read_wavpack(session: Session, file: FileData, extension: str) -> bool:
    """Source: WavPack.pm, sub ProcessWV."""
    head = file[0:32]
    if len(head) < 32 or not re.match(rb"wvpk.{4}[\x02\x10]\x04", head, re.DOTALL):
        return False
    set_file_type(session, extension)
    directory = Directory(data=head, length=len(head))
    process_binary_data(session, directory, tag_table(f"{_PREFIX}WavPack::Main"))
    read_riff(session, file, extension)
    if not session.fields.get("DoneID3"):
        session.fields["DoneID3"] = "1"
        blocks = find_id3(session, file)
        if blocks.trailer_size:
            session.fields["DoneID3"] = str(blocks.trailer_size)
        if blocks.is_present:
            _read_ape(session, file, 0, extension)
            read_id3_blocks(session, blocks)
            return True
    return _read_ape(session, file, 0, extension)


# --- FLAC and Ogg -----------------------------------------------------------------------------


def _read_flac(session: Session, file: FileData, start: int, extension: str) -> bool:
    """Source: FLAC.pm, sub ProcessFLAC."""
    stream = Stream(file, start)
    if stream.read(4) != b"fLaC":
        return False
    set_file_type(session, extension)
    session.byte_order = "MM"
    table, verbose = tag_table(f"{_PREFIX}FLAC::Main"), session.verbose
    while len(head := stream.read(4)) == 4:
        position, size = stream.position, int.from_bytes(head[1:])
        data = stream.read(size)
        if len(data) < size:
            session.warn("Format error in FLAC file")
            break
        tag = str(head[0] & 0x7F)
        if verbose is not None:
            verbose.say(f"FLAC metadata block, type {tag}:")
            verbose.dump(data, position=position)
        handle_tag(
            session,
            table,
            tag,
            data.decode("latin-1"),
            data=data,
            start=0,
            size=size,
            data_position=position,
        )
        if head[0] & 0x80:
            break
    return True


_BITS = re.compile(r"Bit(\d+)-?(\d+)?")


def process_bit_stream(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read numbers that do not start or end with a byte. Source: FLAC.pm, ProcessBitStream."""
    data = directory.data[directory.start :]
    size = directory.length or len(data)
    is_big = session.byte_order == "MM"
    if session.verbose is not None:
        # with an indentation that does not depend on where this is
        text = f"BitStream directory, {size} bytes, '{session.byte_order}' order"
        session.verbose.say(f"  + [{text}]")
    for tag in sorted(table.tag_ids):
        match = _BITS.match(tag)
        if match is None:
            continue
        first, last = int(match[1]), int(match[2] or match[1])
        start, end = first // 8, last // 8 + 1
        if end > size:
            break
        value, extra = None, ""
        if not table.tags(tag)[0].text("Format"):
            number = int.from_bytes(data[start:end], "big" if is_big else "little")
            shift = (end * 8 - 1 - last) if is_big else first - start * 8
            mask = (1 << last - first + 1) - 1
            value = number >> shift & mask
            if first % 8 or last % 8 != 7:
                extra = f", Mask=0x{mask << shift:0{2 * (end - start)}x}"
        handle_tag(
            session,
            table,
            tag,
            value,
            data=data,
            start=start,
            size=end - start,
            data_position=directory.start + directory.data_position,
            extra=extra,
        )
    return True


def process_vorbis_comments(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: Vorbis.pm, sub ProcessComments."""
    data = directory.data
    position = directory.start
    end = position + directory.length if directory.length else len(data)
    session.byte_order = "II"
    remaining: int | None = None
    index: int | None = None
    verbose = session.verbose
    while position + 4 <= end:
        start = position + 4
        size = get_integer(data, position, 4, "II")
        if start + size > end:
            break
        position = start + size
        content = data[start:position].decode("latin-1")
        if remaining is None:
            tag, value = "vendor", content
            remaining = get_integer(data, position, 4, "II") if position + 4 < end else 0
            if verbose is not None:
                verbose.say(f"  + [Vorbis comments with {remaining} entries]")
            position += 4
        else:
            name, separator, value = content.partition("=")
            if not separator:
                break
            tag = name.upper()
            tag += "_" if tag in SPECIAL_TAGS else ""
        if not table.tags(tag):
            if verbose is not None:
                verbose.say(f"  | [adding {tag}]")
            new_tag(table, tag, tag_name(_name_in_words(tag)))
        handle_tag(
            session,
            table,
            tag,
            decode_text(value, "UTF8", "II"),
            data=data,
            start=start,
            size=size,
            data_position=directory.data_position,
            index=index,
        )
        if not remaining:
            return True
        remaining -= 1
        index = 0 if index is None else index + 1
    session.warn("Format error in Vorbis comments")
    return False


_MAX_PACKETS = 2
_OGG_PACKET = re.compile(rb".(?:vorbis|theora)|Opus(?:Head|Tags)", re.DOTALL)
_CONTINUED, _FIRST_PAGE, _LAST_PAGE = 0x01, 0x02, 0x04


def _read_ogg(session: Session, file: FileData, start: int, extension: str) -> bool:
    """Source: Ogg.pm, sub ProcessOGG."""
    stream = Stream(file, start)
    if file[start : start + 4] != b"OggS" or start + 28 > len(file):
        return False
    set_file_type(session, extension)
    session.byte_order = "II"
    pages: dict[int, int | None] = {}
    packets: dict[int, bytes] = {}
    packet_count = stream_count = 0
    flac_headers: int | None = None
    number = 0
    while len(head := stream.read(28)) == 28:
        if not head.startswith(b"OggS"):
            session.warn("Lost synchronization")
            break
        flags, number = head[5], get_integer(head, 14, 4, "II")
        if flags & _FIRST_PAGE:
            stream_count += 1
            pages[number] = 0
        packet_count += not flags & _CONTINUED
        if flac_headers is not None:
            flac_headers -= 1
        else:
            if number in packets and not flags & _CONTINUED:
                _read_ogg_packet(session, packets.pop(number))
            if packet_count > _MAX_PACKETS * stream_count and not packets:
                break
        segments = head[26]
        size = head[27]
        if segments:
            sizes = stream.read(segments - 1)
            if len(sizes) < segments - 1:
                break
            size += sum(sizes)
        page = pages.get(number)
        if page is not None:
            is_next = page == get_integer(head, 18, 4, "II")
            pages[number] = page + 1 if is_next else None
            if not is_next:
                session.warn("Missing page(s) in Ogg file")
        data = stream.read(size)
        if len(data) < size:
            break
        if session.verbose is not None:
            place = f"stream 0x{number:x}, flag 0x{flags:x} ({size} bytes)"
            session.verbose.say(f"Page {get_integer(head, 18, 4, 'II')}, {place}", above=1)
            session.verbose.dump(data, position=stream.position - size)
        if number in packets:
            packets[number] += data
        elif not flags & _CONTINUED:
            if _OGG_PACKET.match(data):
                packets[number] = data
            elif match := re.match(rb"\x7fFLAC..(..)", data, re.DOTALL):
                flac_headers = int.from_bytes(match[1])
                packets[number] = data[9:]
        if flac_headers is not None:
            if flac_headers <= 0:
                break
        elif number in packets and flags & _LAST_PAGE:
            _read_ogg_packet(session, packets.pop(number))
    else:
        # at the end of the file, ExifTool reads what it has of one more stream
        if packets:
            number = min(packets, key=str)
        if flac_headers is None and packets:
            _read_ogg_packet(session, packets[number])
    if flac_headers is not None and number in packets:
        _read_flac(session, packets[number], 0, extension)
    return True


def _read_ogg_packet(session: Session, data: bytes) -> None:
    """Source: Ogg.pm, sub ProcessPacket."""
    if data.startswith(b"Opus"):
        kind, tag, start = "Opus", data[:8].decode("latin-1"), 8
    else:
        kind, tag, start = data[1:7].decode("latin-1").capitalize(), str(data[0]), 7
    if session.text("FILE_TYPE") == "OGG" and kind != "Vorbis":
        override_file_type(session, "OGV" if kind == "Theora" else "OPUS")
    table = tag_table(f"{_PREFIX}{kind}::Main")
    info = session.choose(table, tag)
    if not isinstance(info, TagInfo) or info.sub_directory is None:
        return
    if kind == "Theora":
        session.set_group1(kind)
    if order := info.sub_directory.get("ByteOrder"):
        session.byte_order = "MM" if order.startswith(("M", "B")) else "II"
    directory = Directory(
        data=data, start=start, length=len(data) - start, name=info.name, may_repeat=True
    )
    process_directory(session, directory, tag_table(info.sub_directory["TagTable"]))
    session.byte_order = "II"
    session.set_group1("")


# --- AIFF, AAC and DSF ------------------------------------------------------------------------


def read_aiff(session: Session, file: FileData, extension: str) -> bool:
    """Read AIFF files, and DjVu documents, whose chunks are alike. Source: ProcessAIFF."""
    head = file[0:16]
    position, name = 12, "AIFF"
    if head.startswith(b"AT&TFORM"):
        kind = head[12:16]
        if kind not in {b"DJVU", b"DJVM"}:
            return False
        position, name = 16, "DjVu"
        set_file_type(session, extension, "DJVU")
        file_type = session.tags.get("FileType")
        if kind == b"DJVM" and file_type is not None and isinstance(file_type.raw, str):
            file_type.raw += " (multi-page)"
    elif head.startswith(b"FORM") and head[8:12] in {b"AIFF", b"AIFC"}:
        set_file_type(session, extension, head[8:12].decode())
    else:
        return False
    table = tag_table(f"{_PREFIX}{name}::Main")
    session.byte_order = "MM"
    stream, empty_chunks, page = Stream(file, position), 0, 0
    verbose = session.verbose
    while len(chunk := stream.read(8)) == 8:
        tag, size = chunk[:4].decode("latin-1"), int.from_bytes(chunk[4:])
        padded = size + (size & 1)
        info = session.choose(table, tag) if table.tags(tag) else None
        if verbose is not None:
            verbose.say(f"AIFF '{tag}' chunk ({size} bytes of data): {stream.position}")
        if padded >= 0x80000000:
            if not session.has_option("LargeFileSupport"):
                session.warn("End of processing at large chunk (LargeFileSupport not enabled)")
                break
            if str(session.option("LargeFileSupport")) == "2":
                session.warn("Skipping large chunk (LargeFileSupport is 2)")
        if isinstance(info, TagInfo) and padded <= _MAX_CHUNK:
            if info.has("TypeOnly"):
                size = padded = 4
                page += 1
                if verbose is not None:
                    verbose.note(f"Page {page}:")
            start = stream.position
            data = stream.read(padded)
            if len(data) < size:
                session.warn(f"Error reading {name} file (corrupted?)")
                break
            if info.sub_directory is None and not info.has("Binary"):
                data = data.rstrip(b"\0")
            text = data.decode("latin-1")
            handle_tag(
                session, table, tag, text, data=data, start=0, size=size, data_position=start
            )
        elif not size:
            # ExifTool counts each of them twice
            empty_chunks += 1
            if empty_chunks >= 100:
                session.warn("Aborting scan.  Too many empty chunks")
                break
            empty_chunks += 1
            continue
        else:
            if isinstance(info, TagInfo):
                session.warn(f"Skipping large {info.name} chunk (> 100 MB)")
            elif verbose is not None and verbose.level > 2 and padded < _MAX_SHOWN:
                shown = file[stream.position : stream.position + padded]
                if len(shown) < padded:
                    session.warn(f"Error reading {name} file (corrupted?)")
                    break
                verbose.dump(shown)
            stream.position += padded
        empty_chunks = 1
    return True


def process_aiff_comments(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: AIFF.pm, sub ProcessComment."""
    data = directory.data[directory.start : directory.start + directory.length]
    if len(data) <= 2:
        return False
    position, count = 2, int.from_bytes(data[:2])
    if session.verbose is not None:
        session.verbose.directory("Comment", count)
    for _comment in range(count):
        if position + 8 > len(data):
            break
        time, marker, size = struct.unpack_from(">IHH", data, position)
        handle_tag(session, table, "0", time)
        if marker:
            handle_tag(session, table, "1", marker)
        position += 8
        if position + size > len(data):
            break
        handle_tag(session, table, "2", data[position : position + size].decode("latin-1"))
        position += size + (size & 1)
    return True


def read_aac(session: Session, file: FileData, extension: str) -> bool:
    """Source: AAC.pm, sub ProcessAAC."""
    head = file[0:7]
    if len(head) < 7 or head[0] != 0xFF or head[1] not in {0xF0, 0xF1}:
        return False
    first, second, last = int.from_bytes(head[:4]), int.from_bytes(head[4:6]), head[6]
    size = first << 11 & 0x1800 | second >> 5 & 0x07FF
    if first >> 16 & 0x03 == 3 or first >> 12 & 0x0F > 12 or size < 7:
        return False
    set_file_type(session, extension)
    table = tag_table(f"{_PREFIX}AAC::Main")
    process_directory(session, Directory(data=head, length=len(head)), table)
    data = file[7:size]
    if size <= 8 or len(data) < size - 7:
        return True
    position = 0 if first & 0x00010000 else 2 + 2 * (last & 0x03)
    if position + 2 > len(data):
        return True
    word = get_integer(data, position, 2, "MM")
    # the encoder's name is in an element for filling
    if word >> 13 == 6:
        count = word >> 9 & 0x0F
        position += 1
        if count == 15:
            count += (word >> 1 & 0xFF) - 1
            position += 1
        text = data[position : position + count].strip(b"\0")
        if position + count <= len(data) and re.fullmatch(rb"[\x20-\x7e]+", text):
            handle_tag(session, table, "Encoder", text.decode())
    return True


def read_dsf(session: Session, file: FileData, extension: str) -> bool:
    """Source: DSF.pm, sub ProcessDSF."""
    head = file[0:40]
    if len(head) < 40 or not re.match(rb"DSD \x1c\0{7}.{16}fmt ", head, re.DOTALL):
        return False
    set_file_type(session, extension)
    session.byte_order = "II"
    size = get_integer(head, 32, 8, "II")
    data = file[28 : 28 + size]
    if not 12 < size < 1000 or len(data) < size:
        session.warn("Error reading DSF fmt chunk")
        return True
    directory = Directory(data=data, length=len(data))
    process_binary_data(session, directory, tag_table(f"{_PREFIX}DSF::Main"))
    start, end = get_integer(head, 20, 8, "II"), get_integer(head, 12, 8, "II")
    if start and 0 < end - start < 20000000 and end <= len(file):
        data = file[start:end]
        directory = Directory(data=data, length=len(data), data_position=start)
        process_directory(session, directory, tag_table(f"{_PREFIX}ID3::Main"))
    return True


# in ExifTool's order
_READERS: dict[str, AudioReader] = {
    "APE": _read_ape,
    "MPC": _read_mpc,
    "FLAC": _read_flac,
    "OGG": _read_ogg,
    "MP3": _read_mp3,
}
