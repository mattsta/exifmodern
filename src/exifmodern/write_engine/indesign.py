"""Write the XMP in InDesign files. Source: lib/Image/ExifTool/InDesign.pm, sub ProcessIND."""

from __future__ import annotations

lazy from typing import BinaryIO

lazy from exifmodern.table_engine.indesign import (
    MASTER_PAGE,
    MAX_XMP,
    OBJECT_HEADER,
    OBJECT_TRAILER,
    PAGE,
    XMP_START,
    IndesignError,
    first_object,
)
lazy from exifmodern.table_engine.numbers import integer
lazy from exifmodern.table_engine.tables import tag_table
lazy from exifmodern.table_engine.values import ByteOrder, FileData, Stream, get_integer
lazy from exifmodern.write_engine.files import copy_data
lazy from exifmodern.write_engine.groups import DirectoryMap
lazy from exifmodern.write_engine.writer import OldDirectory, Writer

_IND_MAP: DirectoryMap = {"XMP": "IND"}
_HEADER_SIZE, _BEGINNING_SIZE, _LENGTH_SIZE = 32, 56, 4
# in the class of an object, whether it may be changed
_IS_WRITABLE = 0x40000000
_LARGEST_SMALL_FILE = 0x7FFFFFFF


def write_indesign(writer: Writer, data: FileData, output: BinaryIO) -> bool:
    head = data[0:24]
    if len(head) < 24 or not head.startswith(MASTER_PAGE):
        return False
    kind = "INDD" if head[16:] == b"DOCUMENT" else "IND"
    writer.set_file_type(writer.session.text("FILE_EXT"), kind)
    writer.session.byte_order = "II"
    try:
        start, order = first_object(data)
        if start > _LARGEST_SMALL_FILE:
            _check_large_file(writer)
        writer.choose_directories(_IND_MAP, "XMP")
        if copy_data(data, 0, start, output) < start:
            raise IndesignError("Error reading InDesign database")
        objects = _ObjectWriter(writer, Stream(data, start), output, order)
        objects.write()
    except IndesignError as problem:
        writer.error(str(problem))
        return True
    if not objects.has_xmp:
        writer.warn("No XMP stream to edit")
    return True


def _check_large_file(writer: Writer) -> None:
    support = str(writer.session.option("LargeFileSupport") or "")
    if support in {"", "0"}:
        limit = "2 GB not supported (LargeFileSupport not set)"
        raise IndesignError(f"InDesign files larger than {limit}")
    if support == "2":
        writer.warn("Processing large file (LargeFileSupport is 2)")


class _ObjectWriter:
    """Writes the objects after the database, one of which has the XMP."""

    def __init__(self, writer: Writer, stream: Stream, output: BinaryIO, order: ByteOrder) -> None:
        self._writer = writer
        self._stream = stream
        self._output = output
        # of the lengths in the contents of objects
        self._order = order
        self._size = 0
        self.has_xmp = False

    def _write(self, data: bytes) -> None:
        self._output.write(data)
        self._size += len(data)

    def write(self) -> None:
        while header := self._stream.read(_HEADER_SIZE):
            if len(header) < _HEADER_SIZE or not header.startswith(OBJECT_HEADER):
                self._write_padding(header)
                break
            self._write_object(header)
        self._write(bytes(-self._size % PAGE))

    def _write_padding(self, start: bytes) -> None:
        if not start.strip(b"\0"):
            return
        rest = start + self._stream.read(2 * PAGE)
        garbage = rest.rstrip(b"\0")
        if len(rest) > 2 * PAGE - 2 or len(garbage) > PAGE - 1:
            raise IndesignError("Corrupt file or unsupported InDesign version")
        if not self._writer.error("Non-null padding at end of file", 1):
            self._write(garbage)

    def _write_object(self, header: bytes) -> None:
        stream = self._stream
        size = get_integer(header, 24, 4, "II")
        place = f"at offset 0x{stream.position:x}"
        self._writer.say(0, f"Contiguous object {place} ({size} bytes):")
        end = stream.position + size
        beginning = b""
        if size > _BEGINNING_SIZE:
            beginning = stream.read(_BEGINNING_SIZE)
            if len(beginning) < _BEGINNING_SIZE:
                raise IndesignError("Unexpected end of file")
        if XMP_START.match(beginning):
            header, beginning = self._rewrite_xmp(header, beginning[:_LENGTH_SIZE], size)
        self._write(header + beginning)
        rest = end - stream.position
        if copy_data(stream.data, stream.position, rest, self._output) < rest:
            raise IndesignError("Truncated stream data")
        self._size += rest
        stream.position = end
        trailer = stream.read(_HEADER_SIZE)
        if len(trailer) < _HEADER_SIZE:
            raise IndesignError("Unexpected end of file")
        if not trailer.startswith(OBJECT_TRAILER):
            raise IndesignError("Invalid object trailer")
        if trailer[16:24] != header[16:24]:
            raise IndesignError("Non-matching object trailer")
        self._write(OBJECT_TRAILER + header[16:])

    def _rewrite_xmp(self, header: bytes, length: bytes, size: int) -> tuple[bytes, bytes]:
        """Return the new header of an object with XMP, and the XMP after its length."""
        writer, stream = self._writer, self._stream
        self.has_xmp = True
        size -= _LENGTH_SIZE
        if size > MAX_XMP:
            message = f"Insanely large XMP ({size / 1024 / 1024:.0f} MiB)"
            if not writer.session.has_option("IgnoreMinorErrors"):
                raise IndesignError(f"[minor] {message}")
            writer.warn(message)
        stream.position += _LENGTH_SIZE - _BEGINNING_SIZE
        data = stream.read(size)
        if len(data) < size:
            raise IndesignError("Error reading XMP stream")
        stated = get_integer(length, 0, _LENGTH_SIZE, self._order)
        if stated > size:
            raise IndesignError(f"Truncated XMP stream (missing {stated - size} bytes)")
        if not get_integer(header, 20, 4, "II") & _IS_WRITABLE:
            raise IndesignError("XMP stream is not writable")
        directory = OldDirectory(data, 0, stated, parent="IND", no_delete=True)
        new = writer.write_directory(directory, tag_table("Image::ExifTool::XMP::Main"))
        if not new:
            # it may count something that is not written
            writer.changes = 0
            if new is not None:
                writer.warn("Can't delete XMP as a block from InDesign file")
            return header, length + data
        new = integer(len(new), _LENGTH_SIZE, self._order) + new
        # with a checksum that is not valid
        return header[:24] + integer(len(new), 4, "II") + b"\xff\xff\xff\xff", new
