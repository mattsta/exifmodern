"""Write TIFF files, raw files of the same structure, and the EXIF of other files.

Source: lib/Image/ExifTool.pm, sub DoProcessTIFF; WriteCanonRaw.pl, sub WriteCR2; Sony.pm, sub
FinishARW.
"""

from __future__ import annotations

lazy from io import BytesIO
lazy from typing import BinaryIO

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer
lazy from exifmodern.table_engine.file_types import (
    types_of_extension,
)
lazy from exifmodern.table_engine.numbers import integer
lazy from exifmodern.table_engine.tables import TagTable, tag_table
lazy from exifmodern.table_engine.tiff import PANASONIC_MAGIC, RW2_SIGNATURE, kind_of_tiff
lazy from exifmodern.table_engine.values import ByteOrder, FileData, get_integer
lazy from exifmodern.write_engine.exif import EXIF_TABLE
lazy from exifmodern.write_engine.files import copy_data
lazy from exifmodern.write_engine.old_ifd import ENTRY_SIZE
lazy from exifmodern.write_engine.trailers import new_trailers, rewrite_trailers, write_trailers
lazy from exifmodern.write_engine.writer import ImageBlock, OldDirectory, Writer

_PANASONIC_TABLE = "Image::ExifTool::PanasonicRaw::Main"
_ORDERS: dict[bytes, ByteOrder] = {b"II": "II", b"MM": "MM"}
_TIFF_MAGIC = 0x2A
_HEADER_SIZE = 8
_EXIF_SIGNATURE = b"ExifMeta"
_CANON_KINDS = frozenset({"CR2", "Canon 1D RAW"})
_CR2_HEADER_SIZE = 16
_LONGEST_HEADER = 24
_LARGEST_EXIF_FILE = 65536 * 8
_BLOCK = 1 << 16
# the highest version of DNG that ExifTool knows
_DNG_VERSION = 1.7
_DNG_PRIVATE_DATA, _SUB_IFD, _PREVIEW_START, _PREVIEW_SIZE = 0xC634, 0x14A, 0x201, 0x202


def write_tiff(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Write EXIF as a part of a file, with its own header. Source: Writer.pl, sub WriteTIFF."""
    output = BytesIO()
    data = b""
    if directory.exists and directory.data:
        # without a length, it is all the rest
        data = directory.old_data or directory.data[directory.start :]
    source = _Source(data, directory.parent, directory.base, directory.name)
    if directory.parent == "EXIF" and directory.file:
        # this is a file of its own, whose data is read at once if there is not much
        head = directory.file[0:_LARGEST_EXIF_FILE]
        if len(head) == _LARGEST_EXIF_FILE:
            writer.warn("EXIF too large to extract as a block")
            head = head[:_HEADER_SIZE]
        source = _Source(head, "EXIF", 0, "", directory.file)
    tiff = _TiffWriter(writer, source, table if table.name != EXIF_TABLE else None, output)
    if not tiff.write():
        return None
    return output.getvalue()


def write_tiff_file(writer: Writer, data: FileData, output: BinaryIO) -> bool:
    """Write a TIFF file, or a file that has only EXIF."""
    session = writer.session
    extension = session.text("TIFF_TYPE")
    if writer.file_type == "EXIF":
        directory = OldDirectory(b"", parent="EXIF", file=data)
        new = writer.write_directory(directory, tag_table(EXIF_TABLE), "Image::ExifTool::WriteTIFF")
        if new is None:
            return bool(writer.errors)
        output.write(new)
        return True
    if extension == "FFF":
        writer.error("Phocus may not properly update previews of edited FFF images", 1)
    head = data[0:_LONGEST_HEADER]
    named = writer.file_type
    if named == "TIFF" and types_of_extension(extension):
        named = extension
    source = _Source(head, named, 0, "", data)
    if not source.is_valid:
        return False
    tiff = _TiffWriter(writer, source, None, output)
    return tiff.write() or bool(writer.errors)


def write_embedded_tiff(writer: Writer, file: FileData, position: int, parent: str) -> bytes | None:
    """Write a TIFF image that starts somewhere in a file, or return ``None`` if it is broken."""
    source = _Source(
        file[position : position + _LONGEST_HEADER], parent, position, "", file, is_embedded=True
    )
    output = BytesIO()
    if not source.is_valid or not _TiffWriter(writer, source, None, output).write():
        return None
    return output.getvalue()


@dataclass(slots=True)
class _Source:
    """The old data, or only its start if it is a file."""

    data: bytes
    # the type of the file, or the segment that has the EXIF
    kind: str
    base: int
    # the first directory, if that is not IFD0
    name: str
    file: FileData | None = None
    # whether there are other things in the file after it
    is_embedded: bool = False

    @property
    def order(self) -> ByteOrder | None:
        return _ORDERS.get(self.data[:2])

    @property
    def magic(self) -> int:
        return get_integer(self.data, 2, 2, self.order or "MM")

    @property
    def start(self) -> int:
        """The offset of the first directory."""
        return get_integer(self.data, 4, 4, self.order or "MM")

    @property
    def is_valid(self) -> bool:
        has_header = self.order is not None and len(self.data) >= _HEADER_SIZE
        return has_header and self.start >= _HEADER_SIZE


class _TiffWriter:
    def __init__(
        self, writer: Writer, source: _Source, table: TagTable | None, output: BinaryIO
    ) -> None:
        self._writer = writer
        self._session = writer.session
        self._source = source
        self._output = output
        self._given_table = table
        self._table = table if table is not None else tag_table(EXIF_TABLE)
        # what follows the first eight bytes of some files
        self._signature = b""

    def write(self) -> bool:
        """Write everything. Return ``False`` if there is nothing valid, or after an error."""
        source, writer = self._source, self._writer
        if not source.data:
            order = self._preferred_order()
            magic = integer(_TIFF_MAGIC, 2, order) + integer(_HEADER_SIZE, 4, order)
            source.data = order.encode() + magic
        if not source.is_valid:
            return False
        assert source.order is not None
        self._session.byte_order = source.order
        if source.kind == "APP1" and source.magic != _TIFF_MAGIC:
            writer.warn("Invalid magic number in EXIF TIFF header")
        if source.file is not None and not self._identify():
            return False
        self._session.fields["TIFF_TYPE"] = source.kind
        directory = self._directory()
        writer.tiff_end = None if source.is_embedded else 0
        if source.kind in _CANON_KINDS:
            is_written = self._write_cr2(directory)
        else:
            is_written = self._write_directories(directory)
        end, writer.tiff_end = writer.tiff_end, None
        if not is_written:
            return False
        if source.file is not None and end:
            self._write_trailers(source.file, end)
        self._check_dng_version()
        # errors do not end the writing of the rest, which may have more to say
        return True

    def _preferred_order(self) -> ByteOrder:
        """Return the byte order for new EXIF. GPS has that of the EXIF that it belongs to."""
        saved = self._session.text("SaveExifByteOrder") if self._source.name == "GPS" else ""
        return self._writer.use_preferred_byte_order(saved)

    def _identify(self) -> bool:
        """Find out the kind of a file, and take note of it."""
        source, writer, session = self._source, self._writer, self._session
        assert source.file is not None and source.order is not None
        head = source.data
        kind = kind_of_tiff(head, source.magic, source.order, source.kind)
        if kind == "BTF":
            # there is no writer for these
            writer.error("ExifTool does not support writing of BigTIFF images")
            return False
        if kind == "HDP" and head[3] > 1:
            writer.error(f"Windows HD Photo version {head[3]} files not yet supported")
            return False
        if source.magic == PANASONIC_MAGIC:
            self._table = tag_table(_PANASONIC_TABLE)
            if kind in {"RW2", "RWL"}:
                self._signature = RW2_SIGNATURE
        elif kind == "EXIF":
            self._signature = _EXIF_SIGNATURE
        extension = session.text("FILE_EXT")
        is_raw = "RAW" in kind or types_of_extension(kind)[:1] == ("TIFF",)
        writer.set_file_type(extension, kind if is_raw or kind in {"EXIF", "ORF"} else "")
        keeps = _CR2_HEADER_SIZE if kind in _CANON_KINDS else _HEADER_SIZE
        if source.kind != "EXIF":
            # only the data of files with this name were read at once
            source.data = head[:keeps]
        source.kind = kind
        return True

    def _directory(self) -> OldDirectory:
        source, table = self._source, self._table
        name = source.name if source.name in {"ExifIFD", "GPS"} else "IFD0"
        if table.group(0) == "MakerNotes":
            name = "MakerNotes"
        elif table.group(0) != "EXIF":
            name = table.group(1)
        else:
            self._session.fields["ExifByteOrder"] = self._session.byte_order
        return OldDirectory(
            source.data,
            source.start,
            max(0, len(source.data) - source.start),
            base=source.base,
            name=name,
            parent=source.kind,
            file=source.file,
            image_data="Main",
            has_address=True,
        )

    def _write_directories(self, directory: OldDirectory) -> bool:
        writer, source, output = self._writer, self._source, self._output
        signature = self._signature
        if source.kind == "EXIF":
            signature = _EXIF_SIGNATURE
        order = self._session.byte_order
        start = integer(_HEADER_SIZE + len(signature), 4, order)
        header = bytearray(source.data[:4] + start + signature)
        directory.header = header
        # some programs expect the blocks of these at fixed distances
        directory.keeps_image_padding = source.kind == "ORF" or source.magic != _TIFF_MAGIC
        data = writer.write_directory(directory, self._table)
        if data is None:
            return False
        blocks = directory.image_blocks or []
        if data:
            if len(header) != _HEADER_SIZE:
                header[4:8] = integer(len(header), 4, order)
                if writer.preview is not None:
                    writer.preview.fixup.start += len(header) - _HEADER_SIZE
            if writer.tiff_type == "ARW":
                return self._finish_arw(bytearray(data), blocks)
            output.write(header + data)
        return self._copy_blocks(blocks)

    def _copy_blocks(self, blocks: list[ImageBlock]) -> bool:
        """Copy image data that was left in the file. Source: sub CopyImageData."""
        file = self._source.file or self._session.file
        if blocks:
            self._writer.say(0, f"  Copying {len(blocks)} image data blocks")
        for block in blocks:
            size = 0
            if file is not None:
                size = copy_data(file, block.position, block.size, self._output)
            if size != block.size:
                self._writer.error("Error reading image data")
                self._writer.lost_place = True
                return False
            self._output.write(bytes(block.padding))
        return True

    # --- raw files ---------------------------------------------------------------------

    def _write_cr2(self, directory: OldDirectory) -> bool:
        writer, data = self._writer, self._source.data
        if data[8:12] != b"CR\2\0":
            minor, problem = 0, "Unrecognized Canon RAW file"
            if data[8:10] == b"CR":
                minor, problem = 1, "Unsupported Canon RAW file. May cause problems if rewritten"
            elif self._source.kind == "Canon 1D RAW":
                problem = "Can not currently write Canon 1D RAW images"
            if writer.error(problem, minor):
                return False
        directory.new_position = _CR2_HEADER_SIZE
        new = writer.write_directory(directory, self._table)
        if new is None:
            return False
        if directory.last_ifd is None:
            writer.error("CR2 image IFD may not be deleted")
            return False
        if new:
            order = self._session.byte_order
            header = bytearray(data[:_CR2_HEADER_SIZE])
            header[4:8] = integer(_CR2_HEADER_SIZE, 4, order)
            header[12:16] = integer(directory.last_ifd, 4, order)
            self._output.write(header + new)
            return self._copy_blocks(directory.image_blocks or [])
        return True

    def _finish_arw(self, data: bytearray, blocks: list[ImageBlock]) -> bool:
        """Write what the A100 of Sony has beside its directories."""
        writer, order, fields = self._writer, self._session.byte_order, self._session.fields
        count = get_integer(data, 0, 2, order)
        if len(data) < 2 + ENTRY_SIZE * count:
            writer.error("Truncated IFD0")
            return False
        # where the values of the entries are
        places = {
            get_integer(data, 2 + index * ENTRY_SIZE, 2, order): 10 + index * ENTRY_SIZE
            for index in range(count)
        }
        private = self._session.text("MRWDirData").encode("latin-1")
        data_offset = to_integer(self._session.field(("A100DataOffset",)))
        padding = 0

        def point(tag_id: int, value: int) -> None:
            data[places[tag_id] : places[tag_id] + 4] = integer(value, 4, order)

        if private and _DNG_PRIVATE_DATA in places:
            if self._session.text("Model") != "DSLR-A100":
                writer.error("Unexpected MRW block")
                return False
            if _SUB_IFD not in places or not data_offset:
                writer.error("Missing A100DataOffset")
                return False
            size = _HEADER_SIZE + len(data)
            size += sum(block.size + block.padding for block in blocks)
            padding = -size & 3
            point(_DNG_PRIVATE_DATA, size + padding)
            private += bytes(-len(private) & 3)
            point(_SUB_IFD, size + padding + len(private))
        if writer.a100_preview_start and writer.a100_preview_length:
            if _PREVIEW_START in places and _PREVIEW_SIZE in places:
                point(_PREVIEW_START, writer.a100_preview_start)
                point(_PREVIEW_SIZE, writer.a100_preview_length)
        magic = integer(_TIFF_MAGIC, 2, order) + integer(_HEADER_SIZE, 4, order)
        self._output.write(order.encode() + magic + data)
        if not self._copy_blocks(blocks):
            # ExifTool tells of it twice
            writer.error("Error copying image data")
            return False
        if private:
            self._output.write(bytes(padding) + private)
            fields["MRWDirData"] = None
            if data_offset:
                # the image follows
                writer.tiff_end = data_offset
        return True

    # --- the end -----------------------------------------------------------------------

    def _write_trailers(self, file: FileData, end: int) -> None:
        """Write what follows the parts that the directories lead to."""
        writer, output = self._writer, self._output
        size = len(file)
        trailers = rewrite_trailers(writer, file, end) if size - end > 12 else None
        extra = (size if trailers is None else trailers.start) - end
        if extra > 0 and end & 1 and file[end : end + 1] == b"\0":
            extra, end = extra - 1, end + 1
        if extra > 0:
            known = self._session.text("KnownTrailer")
            if "Trailer" in writer.values.deleted_groups and not known:
                writer.say(0, f"  Deleting unknown trailer ({extra} bytes)")
                writer.changes += 1
            elif known:
                writer.say(0, f"  Copying {known} ({extra} bytes)")
                copy_data(file, end, extra, output)
            elif _has_content(file, end, extra):
                writer.say(0, f"  Preserving unknown trailer ({extra} bytes)")
                copy_data(file, end, extra, output)
            else:
                writer.say(0, f"  Deleting blank trailer ({extra} bytes)")
        if trailers is not None:
            write_trailers(writer, trailers, output)
        output.write(new_trailers(writer))

    def _check_dng_version(self) -> None:
        version = self._session.text("DNGVersion")
        if not version:
            return
        parts = version.split()
        known = len(parts) > 1 and float(f"{parts[0]}.{parts[1]}") <= _DNG_VERSION
        if not known:
            text = version.replace(" ", ".")
            self._writer.error(f"DNG Version {text} not yet tested", 1)


def _has_content(file: FileData, start: int, size: int) -> bool:
    """Whether there is anything but zeros."""
    return any(
        file[position : min(start + size, position + _BLOCK)].strip(b"\0")
        for position in range(start, start + size, _BLOCK)
    )
