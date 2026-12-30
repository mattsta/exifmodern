"""Read RIFF files: AVI, WAV, WebP, and the audio formats that use its chunks.

Source: ../exiftool/lib/Image/ExifTool/RIFF.pm.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Iterator

lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    VmValue,
)
lazy from exifmodern.table_engine.charsets import character_set_name, decode_text
lazy from exifmodern.table_engine.directories import (
    Directory,
    handle_tag,
    process_directory,
    sub_table,
)
lazy from exifmodern.table_engine.file_types import override_file_type, set_file_type
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, new_tag_info, tag_name, tag_table
lazy from exifmodern.table_engine.values import FileData, get_integer

_TABLE = "Image::ExifTool::RIFF::Main"
_TYPES = {
    b"WAVE": ("WAV", "audio/x-wav"),
    b"AVI ": ("AVI", "video/x-msvideo"),
    b"WEBP": ("WEBP", "image/webp"),
    b"LA02": ("LA", "audio/x-nspaudio"),
    b"LA03": ("LA", "audio/x-nspaudio"),
    b"LA04": ("LA", "audio/x-nspaudio"),
    b"OFR ": ("OFR", "audio/x-ofr"),
    b"LPAC": ("PAC", "audio/x-lpac"),
    b"wvpk": ("WV", "audio/x-wavpack"),
}
_IMAGE_CHUNKS = frozenset({"LIST_movi", "data", "VP8 ", "VP8L", "ANIM", "ANMF", "ALPH"})
_IMAGE_DATA_RE = re.compile(r"data|idx1|LIST_movi|RIFF|\d\d(db|dc|wb)")
_TEXT_STREAM_RE = re.compile(r"(\d\d)tx")
_MAX_CHUNK = 0x10000000
_LARGE_CHUNK = 0x7FFFFFFF
_HASH_BLOCK = 0x10000


def read_riff(session: Session, file: FileData, extension: str) -> bool:
    head = file[0:12]
    base = 0
    if head[:4] in {b"RIFF", b"RF64"} and len(head) == 12:
        kind = _TYPES.get(head[8:12])
    else:
        # other audio formats keep the beginning of a WAV file after a header
        data = file[0:1036]
        wave = re.search(rb"WAVE(.{4})?(junk|fmt )", data, re.DOTALL)
        kind = _TYPES.get(head[:4])
        if kind is None or wave is None:
            return False
        base = wave.end() - 16
    file_type, mime_type = kind or ("", "")
    set_file_type(session, extension, file_type, mime_type)
    if head.startswith(b"RF64"):
        override = session.tags.get("FileType")
        if override is not None and isinstance(override.raw, str):
            override.raw += " (RF64)"
    session.fields["RIFFStreamType"] = ""
    session.byte_order = "II"
    _ChunkReader(session, file, base, file_type).read()
    session.fields.pop("DOC_NUM", None)
    return True


class _ChunkError(ValueError):
    """The file ends too early, or has something else where a chunk should be."""


class _EndOfChunks(Exception):
    """Nothing after this place is of interest."""


class _ChunkReader:
    """Goes over the chunks at the top of a file."""

    def __init__(self, session: Session, file: FileData, base: int, file_type: str) -> None:
        self._session = session
        self._file = file
        self._base = base
        self._type = file_type
        self._table = tag_table(_TABLE)
        self._is_embedded = bool(session.option("ExtractEmbedded"))
        self._position = 12 + base
        # where the movie data end that are read as chunks, or 0
        self._movie_end = 0
        self._file_end = 8 + int.from_bytes(file[base + 4 : base + 8], "little")
        self._file_end += self._file_end & 1

    def read(self) -> None:
        """Read all chunks. After a problem inside of the movie data, go on behind them."""
        while True:
            try:
                while True:
                    self._read_next()
            except _EndOfChunks:
                return
            except _ChunkError:
                if not self._skip_movie():
                    return

    def _skip_movie(self) -> bool:
        """Go to the end of the movie data, and return whether there can be something."""
        session, end = self._session, self._movie_end
        message = "Possibly corrupt LIST_movi data"
        if end > _LARGE_CHUNK:
            if not session.has_option("LargeFileSupport"):
                session.warn(message)
                session.warn("Stopped parsing at large LIST_movi chunk (LargeFileSupport not set)")
                return False
            if str(session.option("LargeFileSupport")) == "2":
                session.warn("Processing large chunk (LargeFileSupport is 2)")
        if not end or (session.validation is not None and end > len(self._file)):
            session.warn("Error reading RIFF file (corrupted?)")
            return False
        session.warn(message)
        self._position, self._movie_end = end, 0
        return True

    def _read_next(self) -> None:
        session, file = self._session, self._file
        if self._movie_end and self._position >= self._movie_end:
            if self._position > self._movie_end:
                raise _ChunkError
            self._movie_end = 0
        head = file[self._position : self._position + 8]
        if len(head) < 8:
            self._end_file(is_cut=bool(head))
        self._position += 8
        tag, size = head[:4].decode("latin-1"), int.from_bytes(head[4:], "little")
        if tag == "VP8X" and self._type == "WEBP":
            override_file_type(session, "Extended WEBP", usual="webp")
        if tag == "LIST":
            tag += f"_{self._data(4).decode('latin-1')}"
            self._position, size = self._position + 4, size - 4
        elif tag == "data":
            size = self._data_size(size)
        if session.verbose is not None:
            session.verbose.say(f"RIFF '{tag}' chunk ({size} bytes of data):")
        if size <= 0:
            if self._movie_end:
                raise _ChunkError
            if size < 0:
                session.warn("Invalid chunk length")
                raise _EndOfChunks
            if tag == "\0\0\0\0":
                session.warn("Encountered empty null chunk. Processing aborted")
                raise _EndOfChunks
            return
        if session.fast_level and (
            tag in {"data", "idx1"} or (tag == "LIST_movi" and not self._is_embedded)
        ):
            if session.verbose is not None:
                session.verbose.say("(end of parsing)")
            raise _EndOfChunks
        self._read_content(tag, size)

    def _data(self, size: int, needed: int | None = None) -> bytes:
        """Return the next bytes, of which so many have to be there."""
        data = self._file[self._position : self._position + size]
        if len(data) < (size if needed is None else needed):
            raise _ChunkError
        return data

    def _end_file(self, *, is_cut: bool) -> None:
        if self._movie_end:
            raise _ChunkError
        session, place = self._session, self._position - self._base
        if session.validation is not None and place != self._file_end:
            session.warn(f"Incorrect RIFF chunk size {place} vs. {self._file_end}")
        if is_cut:
            session.warn("Error reading RIFF file (corrupted?)")
        raise _EndOfChunks

    def _read_content(self, tag: str, size: int) -> None:
        session, table = self._session, self._table
        padded = size + (size & 1)
        if self._is_embedded and (match := _TEXT_STREAM_RE.fullmatch(tag)) is not None:
            tag = self._text_stream_tag(int(match[1]))
            session.fields["DOC_NUM"] = session.next_document()
        is_hashed = tag in _IMAGE_CHUNKS and session.wants_image_hash
        if table.tags(tag) or (session.shows_unknown and not _IMAGE_DATA_RE.fullmatch(tag)):
            data = self._data(min(padded, _MAX_CHUNK), min(size, _MAX_CHUNK))
            if len(data) != padded:
                session.warn(f"No padding on odd-sized {tag} chunk")
            if is_hashed:
                session.hash_image(data)
                if session.verbose is not None:
                    place = f"ImageDataHash: '{tag}' chunk, {padded} bytes"
                    session.verbose.note(f"({place})")
            self._read_chunk(tag, data, size, self._position)
            if self._is_embedded:
                session.fields.pop("DOC_NUM", None)
        elif tag == "RIFF":
            # another file follows
            if session.validation is not None:
                if self._position - 8 - self._base != self._file_end:
                    session.warn("Incorrect RIFF chunk size")
            self._file_end += padded + 8
            self._data(4)
            self._position += 4
            session.fields["DOC_NUM"] = session.next_document()
            return
        else:
            if is_hashed:
                self._hash(tag, padded)
            if tag == "LIST_movi" and self._is_embedded:
                self._movie_end = self._position + padded
                return
            if not is_hashed:
                self._pass_over(tag, size, padded)
        self._position += padded

    def _hash(self, tag: str, size: int) -> None:
        data = self._file[self._position : self._position + size]
        self._session.hash_image(data)
        # ExifTool reads blocks, and only notices one that has nothing
        if -(-len(data) // _HASH_BLOCK) * _HASH_BLOCK < size:
            self._session.warn(f"Error reading '{tag}' chunk data")
        if self._session.verbose is not None:
            self._session.verbose.note(f"(ImageDataHash: {len(data)} bytes of '{tag}' chunk data)")

    def _pass_over(self, tag: str, size: int, padded: int) -> None:
        session = self._session
        if size > _LARGE_CHUNK:
            if not session.has_option("LargeFileSupport"):
                shown = re.sub(r"[\0-\x1f\x7f-\xff]", lambda c: f"\\x{ord(c[0]):02x}", tag)
                session.warn(f"Stopped parsing at large {shown} chunk (LargeFileSupport not set)")
                raise _EndOfChunks
            if str(session.option("LargeFileSupport")) == "2":
                session.warn("Processing large chunk (LargeFileSupport is 2)")
        if session.validation is not None and self._position + padded > len(self._file):
            raise _ChunkError

    def _data_size(self, size: int) -> int:
        long_size = self._session.fields.get("DataSize64")
        if size == 0xFFFFFFFF and isinstance(long_size, int):
            size = long_size
        total = self._session.fields.get("RIFFDataLen")
        self._session.fields["RIFFDataLen"] = size + (total if isinstance(total, int) else 0)
        return size

    def _text_stream_tag(self, number: int) -> str:
        codecs = self._session.riff_codecs
        tag = f"tx_{codecs[number] if number < len(codecs) else 'Unknown'}"
        return tag if self._table.tags(tag) else "tx_Unknown"

    def _read_chunk(self, tag: str, data: bytes, size: int, position: int) -> None:
        session, table = self._session, self._table
        info = None
        if not table.tags(tag):
            info = _unknown_chunk(table, tag)
        elif groups := table.tags(tag)[0].text("SetGroups"):
            session.group0 = groups
            session.set_group1(groups)
        handle_tag(
            session,
            table,
            tag,
            # the value has the byte that makes an odd size even
            data.decode("latin-1"),
            data=data,
            start=0,
            size=size,
            data_position=0,
            base=position,
            info=info,
        )
        if table.tags(tag) and table.tags(tag)[0].text("SetGroups"):
            session.group0 = ""
            session.set_group1("")


def _unknown_chunk(table: TagTable, tag: str) -> TagInfo:
    name, count = re.subn(
        r"[\x00-\x1f\x7f-\xff]", lambda match: f"x{ord(match[0]):02x}", tag, flags=re.ASCII
    )
    if count > 2:
        name = f"0x{int.from_bytes(tag.encode('latin-1')):04x}"
    info = new_tag_info(table, tag, tag_name(f"Unknown_{name}"), unknown=1)
    info.properties |= {"Binary": "1", "Description": f"Unknown {name}"}
    return info


def _chunks(session: Session, directory: Directory) -> Iterator[tuple[str, int, int]]:
    """Yield the name, position and size of each chunk in a list."""
    data, position = directory.data, directory.start
    end = position + directory.length
    while position + 8 < end:
        tag = data[position : position + 4].decode("latin-1")
        size = get_integer(data, position + 4, 4, session.byte_order)
        if not size and tag == "\0\0\0\0":
            # the rest of a list of 70mai cameras is empty
            return
        position += 8
        if position + size > end:
            session.warn(f"Bad {tag} chunk")
            return
        if tag == "LIST" and size >= 4:
            tag += f"_{data[position : position + 4].decode('latin-1')}"
            position, size = position + 4, size - 4
        yield tag, position, size
        position += size + (size & 1)


def process_chunks(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read the chunks in a list."""
    charset = str(session.option("CharsetRIFF") or "")
    if charset in {"", "0"}:
        if (page := session.text("CodePage")) not in {"", "0"}:
            charset = character_set_name(f"cp{page}") or "Latin"
        elif charset == "0":
            charset = "Latin"
    if session.verbose is not None:
        session.verbose.directory(directory.name, 0, directory.length)
    for tag, position, size in _chunks(session, directory):
        choice = session.choose(table, tag)
        info = choice if isinstance(choice, TagInfo) else None
        value: VmValue = None
        base = directory.base
        if info is None and not table.tags(tag):
            if not session.shows_unknown:
                continue
            info = _unknown_chunk(table, tag)
        if info is not None and info.sub_directory is not None:
            if wanted := info.sub_directory.get("Base"):
                new_base = session.number(
                    wanted, {"$start": position + base, "$base": base, "$size": size}
                )
                base = base if new_base is None else new_base
        elif info is not None and not info.has("Binary"):
            if (info.text("Format") or table.text("FORMAT")) == "string":
                text = directory.data[position : position + size].rstrip(b"\0").decode("latin-1")
                value = decode_text(text, charset, "II") if charset else text
        handle_tag(
            session,
            table,
            tag,
            value,
            data=directory.data,
            start=position,
            size=size,
            data_position=directory.data_position - (base - directory.base),
            base=base,
            info=info,
            address=base + position,
        )
    return True


def process_stream_data(session: Session, directory: Directory, table: TagTable) -> bool:
    if directory.length < 4:
        return False
    if session.verbose is not None:
        session.verbose.directory(directory.name, 0, directory.length)
    data, start = directory.data, directory.start
    tag = data[start : start + 4].decode("latin-1")
    choice = session.choose(table, tag)
    if not isinstance(choice, TagInfo):
        choice = session.choose(table, "unknown")
    if not isinstance(choice, TagInfo):
        return True
    details = choice.sub_directory
    if details is None:
        handle_tag(
            session,
            table,
            tag,
            data=data,
            start=start,
            size=directory.length,
            data_position=directory.data_position,
            info=choice,
        )
        return True
    offset = int(details.get("Start") or 0)
    shift = directory.data_position + start + offset
    inner = Directory(
        data=data,
        start=start + offset,
        length=directory.length - offset,
        data_position=directory.data_position - shift,
        base=directory.base + shift,
        name=details.get("DirName", ""),
        parent=directory.name,
        may_repeat=not offset,
    )
    process_directory(session, inner, sub_table(choice, table), details.get("ProcessProc", ""))
    return True
