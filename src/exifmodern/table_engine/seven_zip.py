"""Read what 7z archives tell about the files in them.

Source: ../exiftool/lib/Image/ExifTool/7Z.pm.
"""

from __future__ import annotations

lazy import lzma
lazy from contextlib import suppress
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import handle_tag
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import tag_table
lazy from exifmodern.table_engine.values import FileData, Stream

_START = b"7z\xbc\xaf\x27\x1c"
_HEADER_SIZE = 32
_END, _HEADER, _STREAMS, _FILES = 0x00, 0x01, 0x04, 0x05
_PACKED, _FOLDERS, _PARTS, _SIZES, _DIGESTS = 0x06, 0x07, 0x08, 0x09, 0x0A
_FOLDER, _UNPACKED_SIZES, _COUNTS = 0x0B, 0x0C, 0x0D
_PACKED_HEADER, _FILLER = 0x17, 0x19
_LZMA, _ENCRYPTION = b"\x03\x01\x01", b"\x06\xf1\x07\x01"
# damaged files can claim any number of files
_MAX_COUNT = 1 << 20
_MAX_FILES = 100_000
# ExifTool reads as much of a packed list at once
_BLOCK_SIZE = 32768
# a list may be longer than the archive says
_MAX_LIST = 1 << 28


class _DamagedError(ValueError):
    """The header is not what it should be."""


@dataclass(slots=True)
class _Coder:
    method: bytes
    properties: bytes
    outputs: int


@dataclass(slots=True)
class _Folder:
    coders: list[_Coder] = field(default_factory=list)
    sizes: list[int] = field(default_factory=list)
    has_digest: bool = False


@dataclass(slots=True)
class _File:
    name: str | None = None
    time: float | None = None


def read_7z(session: Session, file: FileData, extension: str) -> bool:
    """Source: sub Process7Z."""
    head = file[0:_HEADER_SIZE]
    if not head.startswith(_START):
        return False
    set_file_type(session, extension)
    head = head.ljust(_HEADER_SIZE, b"\0")
    major, minor = (int.from_bytes(head[at : at + 1], signed=True) for at in (6, 7))
    table = tag_table("Image::ExifTool::ZIP::RAR5")
    handle_tag(session, table, "FileVersion", f"7z v{major}.{minor:02d}")
    position = _HEADER_SIZE + int.from_bytes(head[12:20], "little")
    header = _Reader(file, position)
    size = int.from_bytes(head[20:28], "little")
    _say(session, f"NextHeaderOffset: {position - _HEADER_SIZE}, NextHeaderSize: {size}")
    try:
        kind = header.byte()
        if kind == _HEADER:
            _say(session, "Normal header detected. trying to decode")
        elif kind == _PACKED_HEADER:
            _say(session, "Encoded Header detected. trying to decode")
            header = _unpacked_header(session, file, header)
            kind = header.byte()
        if kind != _HEADER:
            return False
        files = _files_of_header(session, header)
    except _DamagedError, lzma.LZMAError, EOFError:
        session.warn("Invalid or corrupted file.")
        return True
    for number, found in enumerate(files, 1):
        session.set_document(number)
        for tag, value in (("ModifyDate", found.time), ("ArchivedFileName", found.name)):
            if value is None:
                session.warn(f"Error extracting value for {tag}")
            else:
                handle_tag(session, table, tag, value)
    session.fields.pop("DOC_NUM", None)
    if len(files) > 1 and not session.has_option("Duplicates"):
        message = f"Use the Duplicates option to extract tags for all {len(files)} files"
        session.warn(message, 1)
    return True


def _say(session: Session, text: str) -> None:
    if session.verbose is not None:
        session.verbose.say(text)


class _Reader(Stream):
    """Reads the numbers of a header. After the end, they are zero."""

    __slots__ = ()

    def byte(self) -> int:
        return int.from_bytes(self.read(1))

    def fixed(self, size: int) -> int:
        return int.from_bytes(self.read(size), "little")

    def number(self) -> int:
        """Read a number whose first byte tells how many follow. Source: sub ReadUInt64."""
        first = self.byte()
        if first == 0xFF:
            return self.fixed(8)
        more = 0
        while first & 0x80 >> more:
            more += 1
        high = first & (0x80 >> more) - 1
        return self.fixed(more) + (high << 8 * more)

    def count(self) -> int:
        number = self.number()
        if number > _MAX_COUNT:
            raise _DamagedError
        return number

    def flags(self, count: int, *, may_be_all: bool = True) -> list[bool]:
        if may_be_all and self.byte():
            return [True] * count
        data = self.read((count + 7) // 8).ljust((count + 7) // 8, b"\0")
        return [bool(data[index // 8] & 0x80 >> index % 8) for index in range(count)]


@dataclass(slots=True)
class _Streams:
    """Where the packed data are, and how to unpack them."""

    position: int = 0
    sizes: list[int] = field(default_factory=list)
    folders: list[_Folder] = field(default_factory=list)


def _read_streams(session: Session, header: _Reader) -> _Streams:
    """Source: sub ReadStreamsInfo."""
    streams, kind = _Streams(), header.byte()
    if kind == _PACKED:
        streams.position = header.number()
        count = header.count()
        _say(session, f"Number Of Streams: {count}")
        kind = header.byte()
        if kind == _SIZES:
            streams.sizes = [header.number() for _stream in range(count)]
            kind = header.byte()
            if kind == _DIGESTS:
                header.read(4 * sum(header.flags(count)))
                kind = header.byte()
        _expect(kind, _END)
        kind = header.byte()
    if kind == _FOLDERS:
        _say(session, "Unpack info data detected.")
        streams.folders = _read_folders(session, header)
        kind = header.byte()
    if kind == _PARTS:
        _say(session, "Substreams info data detected.")
        _skip_parts(session, header, streams.folders)
        kind = header.byte()
    _expect_end(session, kind)
    return streams


def _expect(found: int, wanted: int) -> None:
    if found != wanted:
        raise _DamagedError


def _expect_end(session: Session, kind: int) -> None:
    if kind != _END:
        _say(session, f"Invalid PID: {kind}")
        raise _DamagedError


def _read_folders(session: Session, header: _Reader) -> list[_Folder]:
    """Source: subs ReadUnpackInfo and RetrieveCodersInfo."""
    _expect(header.byte(), _FOLDER)
    count = header.count()
    is_elsewhere = header.byte()
    folders = []
    for number in range(0 if is_elsewhere else count):
        _say(session, f"Reading folder {number}")
        folders.append(_read_folder(session, header))
    _expect(header.byte(), _UNPACKED_SIZES)
    for folder in folders:
        outputs = sum(coder.outputs for coder in folder.coders)
        folder.sizes = [header.number() for _output in range(outputs)]
    kind = header.byte()
    if kind == _DIGESTS:
        _say(session, f"Number of folders: {len(folders)}")
        for folder, has_digest in zip(folders, flags := header.flags(len(folders)), strict=True):
            folder.has_digest = has_digest
        header.read(4 * sum(flags))
        kind = header.byte()
    _expect_end(session, kind)
    return folders


def _read_folder(session: Session, header: _Reader) -> _Folder:
    folder, inputs, coders = _Folder(), 0, header.count()
    _say(session, f"Number of coders: {coders}")
    for number in range(coders):
        flags = header.byte()
        method, count, outputs = header.read(flags & 0xF) or b"\0", 1, 1
        if flags & 0x10:
            count, outputs = header.count(), header.count()
        properties = header.read(header.count()) if flags & 0x20 else b""
        inputs += count
        _say(session, f"Reading coder {number}")
        folder.coders.append(_Coder(method, properties, outputs))
    links = sum(coder.outputs for coder in folder.coders) - 1
    for _number in range(2 * max(0, links)):
        header.number()
    if inputs - links != 1:
        for _number in range(max(0, inputs - links)):
            header.number()
    return folder


def _skip_parts(session: Session, header: _Reader, folders: list[_Folder]) -> None:
    """Read past the sizes of the files in each folder. Source: sub ReadSubstreamsInfo."""
    counts, kind = [1] * len(folders), header.byte()
    if kind == _COUNTS:
        _say(session, "Num unpack stream detected.")
        counts = [header.count() for _folder in folders]
        kind = header.byte()
    if kind == _SIZES:
        _say(session, "Size property detected.")
        for count in counts:
            for _part in range(1, count):
                header.number()
        kind = header.byte()
    _say(session, f"Num Digests Total: {sum(counts)}")
    if kind == _DIGESTS:
        _say(session, "CRC property detected.")
        parts = sum(
            count
            for count, folder in zip(counts, folders, strict=True)
            if count != 1 or not folder.has_digest
        )
        # ExifTool reads a digest for each part, whether there is one or not
        header.flags(parts)
        header.read(4 * parts)
        kind = header.byte()
    _expect(kind, _END)


def _unpacked_header(session: Session, file: FileData, header: _Reader) -> _Reader:
    """Unpack the list of files, which has to have LZMA. Source: sub Process7Z.

    ExifTool waits for ever if it gets less than the archive says. Here, that is an error. It also
    gets less from a list of several blocks, and from one that is packed in several ways.
    """
    streams, data = _read_streams(session, header), b""
    if not streams.sizes or not streams.folders:
        raise _DamagedError
    position = _HEADER_SIZE + streams.position
    packed_size = streams.sizes[0]
    packed = file[position : position + packed_size]
    for folder in streams.folders:
        if any(coder.method.startswith(_ENCRYPTION) for coder in folder.coders):
            session.warn("File is encrypted.")
            raise _DamagedError
        size = folder.sizes[-1] if folder.sizes else 0
        if not size:
            data = b""
            continue
        if packed_size:
            _say(session, f"Compressed size: {min(packed_size, _BLOCK_SIZE)}")
        if len(folder.coders) != 1:
            raise _DamagedError
        unpacker = _unpacker(folder.coders[0])
        data = unpacker.decompress(packed, size)
        if len(data) < size:
            raise _DamagedError
        with suppress(lzma.LZMAError, EOFError):
            data += unpacker.decompress(b"", _MAX_LIST)
    return _Reader(data)


def _unpacker(coder: _Coder) -> lzma.LZMADecompressor:
    """Return what unpacks LZMA, with the usual settings if there are none that are valid.

    ExifTool always uses those, whatever the archive says.
    """
    usual = {"id": lzma.FILTER_LZMA1, "preset": lzma.PRESET_DEFAULT}
    if coder.method.startswith(_LZMA) and len(coder.properties) >= 5:
        rest, literals = divmod(coder.properties[0], 9)
        settings = {
            "id": lzma.FILTER_LZMA1,
            "lc": literals,
            "lp": rest % 5,
            "pb": rest // 5,
            "dict_size": int.from_bytes(coder.properties[1:5], "little"),
        }
        with suppress(lzma.LZMAError, ValueError):
            return lzma.LZMADecompressor(lzma.FORMAT_RAW, filters=[settings])
    return lzma.LZMADecompressor(lzma.FORMAT_RAW, filters=[usual])


def _files_of_header(session: Session, header: _Reader) -> list[_File]:
    """Source: sub ExtractHeaderInfo."""
    files: list[_File] = []
    kind = header.byte()
    if kind == _STREAMS:
        try:
            _read_streams(session, header)
        except _DamagedError:
            session.warn("Invalid or corrupted file. (ExtractHeaderInfo)")
            raise
        kind = header.byte()
    if kind == _FILES:
        _say(session, "File info pid reached.")
        files = _read_files(session, header)
        kind = header.byte()
    _expect_end(session, kind)
    return files


def _read_files(session: Session, header: _Reader) -> list[_File]:
    """Source: sub ReadFilesInfo."""
    count = header.number()
    _say(session, f"Number of files: {count}")
    if count > _MAX_FILES:
        session.warn("Too many files in archive")
        return []
    files = [_File() for _file in range(count)]
    while kind := header.byte():
        size = header.number()
        if kind == _FILLER:
            header.position += size
            continue
        content = _Reader(header.read(size))
        match kind:
            case 0x11:
                _say(session, "Name prop detected.")
                # names can be elsewhere, too
                for found in [] if content.byte() else files:
                    found.name = _read_name(content)
            case 0x14:
                _say(session, "Last write time detected.")
                flags = content.flags(len(files))
                if content.byte():
                    session.warn("Invalid or corrupted file. (ReadTimes)")
                    continue
                for found, has_time in zip(files, flags, strict=True):
                    if has_time:
                        found.time = content.fixed(8) / 10_000_000 - 11_644_473_600
            case 0x15:
                _say(session, "File attributes detected.")
                # ExifTool reads a byte after these, which is the one that ends the list
                header.byte()
    return files


def _read_name(content: _Reader) -> str:
    """Return a name that has two bytes for each character."""
    name = b""
    while (character := content.read(2)) not in {b"\0\0", b""}:
        name += character
    return decode_text(name.decode("latin-1"), "UTF16", "II")
