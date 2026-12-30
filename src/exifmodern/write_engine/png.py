"""Write PNG, MNG and JNG images.

Source: lib/Image/ExifTool/PNG.pm, sub ProcessPNG, and WritePNG.pl.
"""

from __future__ import annotations

lazy import zlib
lazy from typing import BinaryIO

lazy from exifmodern.table_engine.png import DATA_CHUNKS, PNG_KINDS, STANDARD_CASE, TEXT_CHUNKS
lazy from exifmodern.table_engine.tables import tag_table
lazy from exifmodern.table_engine.values import FileData
lazy from exifmodern.write_engine.compression import deflate
lazy from exifmodern.write_engine.files import copy_data
lazy from exifmodern.write_engine.groups import CHUNK_EXIF_MAP, DirectoryMap
lazy from exifmodern.write_engine.png_chunks import (
    EXIF_TABLE,
    MAIN_TABLE,
    TEXT_TABLE,
    XMP_TABLE,
    ChunkEditor,
    profile_text,
    value_data,
)
lazy from exifmodern.write_engine.rules import WriteRule
lazy from exifmodern.write_engine.writer import TIFF_WRITER, OldDirectory, Writer
lazy from exifmodern.write_engine.xmp_values import valid_packet

_PREFIX = "Image::ExifTool::"
_MNG_TABLE = f"{_PREFIX}MNG::Main"
_ICC_TABLE = f"{_PREFIX}ICC_Profile::Main"
_PHOTOSHOP_TABLE = f"{_PREFIX}Photoshop::Main"
_RESOLUTION_TABLE = f"{_PREFIX}PNG::PhysicalPixel"
_PNG_MAP: DirectoryMap = {
    **CHUNK_EXIF_MAP,
    "EXIF": "IFD0",
    **dict.fromkeys(("IFD0", "XMP", "ICC_Profile", "Photoshop", "PNG-pHYs", "JUMBF"), "PNG"),
    "IPTC": "Photoshop",
}
# text is not moved from one side of these to the other
_BARRIERS = frozenset(
    [
        "SAVE",
        "SEEK",
        "IHDR",
        "JHDR",
        "IEND",
        "MEND",
        "DHDR",
        "BASI",
        "CLON",
        "PAST",
        "SHOW",
        "MAGN",
    ],
)
_LARGEST_CHUNK = 0x7FFFFFFF
# more image data than this is copied without a look at it
_LARGEST_IN_MEMORY = 10_000_000
# tags that have to come before the palette
_BEFORE_PALETTE = ("sRGB", "gAMA")
# 72 dots per inch
_DEFAULT_RESOLUTION = b"\0\0\x0b\x12\0\0\x0b\x12\x01"
_HEAD, _CHECKSUM = 8, 4


def write_png(writer: Writer, data: FileData, output: BinaryIO) -> bool:
    kind = PNG_KINDS.get(data[0:_HEAD])
    if kind is None:
        return False
    output.write(data[0:_HEAD])
    new_tags = {
        rule.info.tag_id: rule
        for name in (MAIN_TABLE, TEXT_TABLE)
        for rule in writer.rules_for(tag_table(name))
    }
    writer.choose_directories(_PNG_MAP, "PNG")
    writer.set_file_type(writer.session.text("TIFF_TYPE"), kind[0])
    writer.session.byte_order = "MM"
    if not _PngWriter(writer, data, output, kind, new_tags).write() and not writer.errors:
        writer.error("Error writing output file")
    return True


def _chunk(name: bytes, data: bytes) -> bytes:
    checksum = zlib.crc32(data, zlib.crc32(name))
    return len(data).to_bytes(4) + name + data + checksum.to_bytes(4)


class _PngWriter:
    def __init__(
        self,
        writer: Writer,
        file: FileData,
        output: BinaryIO,
        kind: tuple[str, str, str],
        new_tags: dict[str, WriteRule],
    ) -> None:
        self._writer = writer
        self._file = file
        self._output = output
        self._type, self._first, self._last = kind
        self._editor = ChunkEditor(writer, new_tags)
        self._tables = [tag_table(MAIN_TABLE)]
        if self._type != "PNG":
            self._tables.append(tag_table(_MNG_TABLE))
        session = writer.session
        self._checks = not session.fast_level or bool(
            session.has_option("Verbose") or session.has_option("Validate")
        )
        self._has_header = False
        self._image_chunk = ""
        # text after the image does not belong to it if something else was between them
        self._is_past_barrier = False
        # image chunks of a kind that follow each other, and their size, for the option -v
        self._run = ("", 0, 0)

    def write(self) -> bool:
        """Write all chunks. Return whether the end of the image was there."""
        writer, file, position = self._writer, self._file, _HEAD
        moved = self._text_after_image()
        is_moving = False
        while True:
            if is_moving:
                position = moved.pop(0)
                is_moving = bool(moved)
            head = file[position : position + _HEAD]
            if len(head) < _HEAD:
                writer.warn(f"Truncated {self._type} image")
                return False
            size, name = int.from_bytes(head[:4]), head[4:].decode("latin-1")
            if size > _LARGEST_CHUNK:
                writer.warn(f"Invalid {self._type} chunk size")
                return False
            if is_moving:
                writer.say(0, f"  Moving {name} from after IDAT ({size} bytes)")
            self._end_run(name)
            self._check_first(name)
            is_image = name in DATA_CHUNKS
            if (is_image or name == self._last) and moved:
                # go on here after the text that comes later in the file
                moved.append(position)
                is_moving = True
                continue
            if name == self._last:
                return self._end_image(position + _HEAD, head)
            is_copied = (self._copy_image if is_image else self._edit)(position + _HEAD, head, name)
            if not is_copied:
                return False
            position = writer.place_after_directory(position + _HEAD + size + _CHECKSUM, len(file))

    def _text_after_image(self) -> list[int]:
        """Return the places of text after the image, which not all programs read there."""
        found: list[int] = []
        position, has_image = _HEAD, False
        while len(head := self._file[position : position + _HEAD]) == _HEAD:
            size, name = int.from_bytes(head[:4]), head[4:].decode("latin-1")
            if size > _LARGEST_CHUNK or (has_image and name in _BARRIERS):
                break
            if has_image and name in TEXT_CHUNKS:
                found.append(position)
            has_image = has_image or name in DATA_CHUNKS
            position += _HEAD + size + _CHECKSUM
        return found

    def _check_first(self, name: str) -> None:
        if self._has_header:
            return
        self._has_header = name == self._first
        if self._first == "IHDR" and name == "CgBI":
            self._writer.warn("Non-standard PNG image (Apple iPhone format)")
        elif not self._has_header:
            self._writer.warn(f"{self._type} image did not start with {self._first}")

    def _end_run(self, following: str) -> None:
        """Tell of the image chunks before another chunk."""
        name, count, size = self._run
        if count and following != name:
            chunks = f"{count} chunk{'s' if count > 1 else ''}"
            self._writer.say(0, f"{self._type} {name} ({chunks}, total {size} bytes)")
            self._run = (name, 0, 0)

    # --- old chunks --------------------------------------------------------------------

    def _copy_image(self, position: int, head: bytes, name: str) -> bool:
        writer, size = self._writer, int.from_bytes(head[:4])
        if (level := writer.session.fast_level) >= 2:
            writer.say(0, f"End processing at {name} chunk due to FastScan={level} setting")
            return False
        _, count, total = self._run
        self._run = (name, count + 1, total + size)
        self._image_chunk = name
        self._add_chunks()
        if size > _LARGEST_IN_MEMORY:
            self._output.write(head)
            wanted = size + _CHECKSUM
            if copy_data(self._file, position, wanted, self._output) < wanted:
                writer.error(f"Error copying {name}")
            return True
        data = self._read(position, head, name)
        if data is None:
            return False
        self._output.write(head + data)
        return True

    def _read(self, position: int, head: bytes, name: str) -> bytes | None:
        """Return the data of a chunk with its checksum, or ``None`` if some is not there."""
        size = int.from_bytes(head[:4])
        data = self._file[position : position + size + _CHECKSUM]
        if len(data) < size + _CHECKSUM:
            self._writer.warn(f"Corrupted {self._type} image")
            return None
        if self._checks and zlib.crc32(data[:size], zlib.crc32(head[4:])) != int.from_bytes(
            data[size:]
        ):
            self._writer.error(f"Bad CRC for {name} chunk", 1)
        return data

    def _edit(self, position: int, head: bytes, name: str) -> bool:
        writer = self._writer
        if name == "PLTE":
            self._add_before_palette()
        is_late_text = bool(self._image_chunk) and name in TEXT_CHUNKS
        if is_late_text:
            result = "can't be moved" if self._is_past_barrier else "fixed"
            place = f"{writer.kind} {self._image_chunk}"
            writer.warn(f"Text/EXIF chunk(s) found after {place} ({result})", 1)
        data = self._read(position, head, name)
        if data is None:
            return False
        size = len(data) - _CHECKSUM
        if self._checks:
            if is_late_text and not self._is_past_barrier:
                writer.changes += "PNG" in writer.forced
                writer.say(0, f"  Deleting {name} that was moved ({size} bytes)")
                return True
            if self._image_chunk and name in _BARRIERS:
                self._is_past_barrier = True
            writer.say(0, f"{self._type} {name} ({size} bytes):")
        name = self._standard_name(name)
        table = next((table for table in self._tables if table.tags(name)), None)
        new = None if table is None else self._editor.edit(table, name, data[:size])
        if new is None:
            self._output.write(head + data)
        elif new:
            name, self._editor.text_chunk = self._editor.text_chunk or name, ""
            self._output.write(_chunk(name.encode("latin-1"), new))
        return True

    def _standard_name(self, name: str) -> str:
        """Correct a name that had other capital letters before it became a standard."""
        standard = STANDARD_CASE.get(name.lower())
        if standard is None or self._tables[0].tags(name):
            return name
        writer = self._writer
        if "IFD0" in writer.edited:
            writer.warn(f"Changed {name} chunk to {standard}", 1)
            writer.changes += 1
        else:
            writer.warn(f"{name} chunk should be {standard}", 1)
        return standard

    def _end_image(self, position: int, head: bytes) -> bool:
        writer, file = self._writer, self._file
        self._add_chunks()
        checksum = file[position : position + _CHECKSUM]
        if len(checksum) < _CHECKSUM:
            writer.warn(f"Truncated {self._type} {self._last} chunk")
            return False
        writer.say(0, f"{self._type} {self._last} (end of image)")
        self._output.write(head + checksum)
        start = position + _CHECKSUM
        if "Trailer" not in writer.values.deleted_groups:
            if size := copy_data(file, start, len(file) - start, self._output):
                writer.say(0, f"  Copying PNG trailer ({size} bytes)")
        elif start < len(file):
            writer.say(0, "  Deleting PNG trailer")
            writer.changes += 1
        return True

    # --- new chunks --------------------------------------------------------------------

    def _add_chunks(self) -> None:
        """Add all that is new before the first image data. Source: sub AddChunks."""
        self._add_before_palette()
        new_tags, self._editor.new_tags = self._editor.new_tags, {}
        self._add_tags(new_tags)
        for name in sorted(self._writer.added):
            match name:
                case "XMP":
                    self._add_xmp()
                case "IPTC":
                    self._add_iptc()
                case "ICC_Profile":
                    self._writer.say(0, "Creating ICC profile:")
                    self._add_colour_profile()
                case "PNG-pHYs":
                    self._add_resolution()
                case _:
                    continue
            self._writer.added.pop(name, None)
        if self._writer.added.get("IFD0"):
            self._add_exif()
            self._writer.added.pop("IFD0", None)

    def _add_before_palette(self) -> None:
        """Source: sub Add_iCCP."""
        if self._writer.added.get("ICC_Profile") and self._add_colour_profile():
            del self._writer.added["ICC_Profile"]
        new_tags = self._editor.new_tags
        self._add_tags({tag: new_tags.pop(tag) for tag in _BEFORE_PALETTE if tag in new_tags})

    def _add_tags(self, tags: dict[str, WriteRule]) -> None:
        writer, editor = self._writer, self._editor
        for tag, rule in sorted(tags.items()):
            entry = writer.values.find(rule)
            if rule.has("FakeTag") or entry is None:
                continue
            if not entry.creates and writer.is_overwriting(entry) <= 0:
                continue
            value = writer.values.value(entry)
            if value is None or entry.only_edits:
                continue
            name, data = tag.encode("latin-1"), value_data(value)
            if rule.info.table.name == TEXT_TABLE:
                data = editor.text_data(tag, rule, data, rule.language)
                name, editor.text_chunk = editor.text_chunk.encode(), ""
            self._output.write(_chunk(name, data))
            writer.say_value(f"+ PNG:{rule.info.name}", value_data(value))
            writer.changes += 1

    def _new_directory(self, name: str, table: str, writer_name: str = "") -> bytes | None:
        directory = OldDirectory(b"", name=name, parent="PNG", exists=False)
        directory.is_read_only = name == "XMP"
        return self._writer.write_directory(directory, tag_table(table), writer_name)

    def _add_colour_profile(self) -> bool:
        new = self._new_directory("ICC_Profile", _ICC_TABLE)
        if not new:
            return False
        name = self._editor.profile_name()
        name = b"icm" if name is None else name
        self._output.write(_chunk(b"iCCP", name + b"\0\0" + deflate(new)))
        self._writer.say(0, f"Created ICC profile with name '{name.decode('latin-1')}'")
        return True

    def _add_exif(self) -> None:
        self._writer.say(0, "Creating eXIf chunk:")
        self._writer.session.fields["TIFF_TYPE"] = "APP1"
        if new := self._new_directory("IFD0", EXIF_TABLE, TIFF_WRITER):
            self._output.write(_chunk(b"eXIf", new))

    def _add_xmp(self) -> None:
        self._writer.say(0, "Creating XMP iTXt chunk:")
        if new := self._new_directory("XMP", XMP_TABLE):
            packet = valid_packet(new.decode("latin-1"), "r").encode("latin-1")
            if packet:
                self._output.write(_chunk(b"iTXt", b"XML:com.adobe.xmp\0\0\0\0\0" + packet))

    def _add_iptc(self) -> None:
        self._writer.warn("Creating non-standard IPTC in PNG", 1)
        self._writer.say(0, "Creating IPTC profile:")
        if new := self._new_directory("Photoshop", _PHOTOSHOP_TABLE):
            packed = deflate(profile_text(b"IPTC profile", new))
            self._output.write(_chunk(b"zTXt", b"Raw profile type iptc\0\0" + packed))

    def _add_resolution(self) -> None:
        self._writer.say(0, "Creating pHYs chunk (default 2834 pixels per meter):")
        data = _DEFAULT_RESOLUTION
        directory = OldDirectory(data, length=len(data), name="PNG-pHYs", parent="PNG")
        if new := self._writer.write_directory(directory, tag_table(_RESOLUTION_TABLE)):
            self._output.write(_chunk(b"pHYs", new))
