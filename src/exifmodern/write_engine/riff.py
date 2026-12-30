"""Write WebP images. Other files of the RIFF format cannot be written.

Source: lib/Image/ExifTool/WriteRIFF.pl, sub WriteRIFF.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Callable
lazy from functools import partial
lazy from typing import BinaryIO

lazy from exifmodern.table_engine.tables import tag_table
lazy from exifmodern.table_engine.values import FileData
lazy from exifmodern.write_engine.files import copy_data
lazy from exifmodern.write_engine.groups import CHUNK_EXIF_MAP, DirectoryMap
lazy from exifmodern.write_engine.rules import table_rule
lazy from exifmodern.write_engine.writer import TIFF_WRITER, OldDirectory, Writer

_TABLE = "Image::ExifTool::RIFF::Main"
_MAP: DirectoryMap = {
    **CHUNK_EXIF_MAP,
    **dict.fromkeys(("XMP ", "EXIF", "ICCP", "C2PA"), "RIFF"),
    "JUMBF": "C2PA",
    "XMP": "XMP ",
    "IFD0": "EXIF",
    "ICC_Profile": "ICCP",
}
_START = re.compile(rb"(RIFF|RF64)....(.{4})", re.DOTALL)
_START_SIZE, _HEAD = 12, 8
_NULL = "\0\0\0\0"
_EXIF_HEADER = b"Exif\0\0"
# the chunks with metadata in the order in which they are added: names of directories and tables
_DIRECTORIES = {
    "EXIF": ("IFD0", "Exif"),
    "XMP ": ("XMP", "XMP"),
    "ICCP": ("ICC_Profile", "ICC_Profile"),
    "C2PA": ("JUMBF", "Jpeg2000"),
}
# other chunks that go when a group is deleted. Software of Google made the first of them.
_DELETED_WITH_GROUP = {"XMP\0": "XMP", "SEAL": "SEAL"}
# a file with any of these has to have a chunk VP8X, where a flag stands for each
_FLAGS = {"ANIM": 0x02, "XMP ": 0x04, "EXIF": 0x08, "ALPH": 0x10, "ICCP": 0x20}
# those that are set again
_WRITTEN = ("XMP ", "EXIF", "ICCP")
_VP8X_SIZE = 10
_VP8_HEADER, _VP8L_HEADER = 16, 6
_HAS_ALPHA = 0x100000


def write_riff(writer: Writer, data: FileData, output: BinaryIO) -> bool:
    start = data[0:_START_SIZE]
    found = _START.fullmatch(start)
    if found is None:
        return False
    if found[1] != b"RIFF" or found[2] != b"WEBP":
        kind = re.sub(rb"[^-_a-zA-Z]", b"", found[2]).decode()
        writer.error(f"Can't currently write {found[1].decode()} {kind} files")
        return True
    writer.session.byte_order = "II"
    writer.choose_directories(_MAP)
    if "EXIF" in writer.added:
        writer.added["IFD0"] = "EXIF"
    webp = _WebpWriter(writer, data, output)
    if webp.read():
        webp.write()
    return True


def _number(value: int, size: int = 4) -> bytes:
    return value.to_bytes(size, "little")


class _WebpWriter:
    """Goes through the file twice, because the header has the size of all that follows it."""

    def __init__(self, writer: Writer, file: FileData, output: BinaryIO) -> None:
        self._writer = writer
        self._file = file
        self._output = output
        self._position = _START_SIZE
        # the size of the new file, and the chunks that are in it
        self._size = _START_SIZE
        self._names: set[str] = set()
        # new chunks, or none for those that are deleted
        self._new: dict[str, bytes] = {}
        self._image_size: tuple[int, int] | None = None
        self._steps: list[Callable[[], None]] = []
        self._drops_vp8x = False

    # --- the first time ----------------------------------------------------------------

    def read(self) -> bool:
        """Find out what is written. Return ``False`` if the file is damaged."""
        writer, seen = self._writer, set[str]()
        while True:
            head = self._file[self._position : self._position + _HEAD]
            if not head:
                if not any(name in writer.added for name in _WRITTEN):
                    return True
                self._edit("", b"", 0)
                continue
            if len(head) < _HEAD:
                writer.error("RIFF format error")
                return False
            self._position += _HEAD
            tag, size = head[:4].decode("latin-1"), int.from_bytes(head[4:], "little")
            if not size:
                if tag == _NULL:
                    writer.error("Encountered empty null chunk. Processing aborted")
                    return False
                self._size += _HEAD
                self._steps.append(partial(self._write, head))
                continue
            # each chunk has an even number of bytes
            padded = size + (size & 1)
            if self._is_deleted(tag):
                self._position += padded
            elif tag in writer.edited or (tag == "XMP " and "EXIF" in writer.added):
                if tag in seen:
                    writer.warn(f"Duplicate '{tag}' chunk")
                seen.add(tag)
                content = self._file[self._position : self._position + padded]
                if len(content) < padded:
                    problem = f"Truncated '{tag}' chunk"
                    writer.error(problem)
                    # ExifTool notices it again the second time
                    self._steps.append(partial(self._tell_error, problem))
                    return True
                self._position += padded
                self._edit(tag, content, size)
                self._position = writer.place_after_directory(self._position, len(self._file))
            elif tag == "VP8X":
                if not self._read_vp8x(head, padded):
                    return False
            elif not self._keep(tag, head, padded):
                return False

    def _is_deleted(self, tag: str) -> bool:
        writer, group = self._writer, _DELETED_WITH_GROUP.get(tag)
        if group is None:
            return False
        if group in writer.values.deleted_groups:
            writer.changes += 1
            self._steps.append(partial(writer.say, 0, f"  Deleting {group}"))
            return True
        if tag == "XMP\0":
            self._steps.append(partial(self._warn_of_tag, "Incorrect XMP tag ID"))
        return False

    def _warn_of_tag(self, message: str) -> None:
        self._writer.warn(message, 1)

    def _tell_error(self, message: str) -> None:
        self._writer.error(message)

    def _edit(self, tag: str, content: bytes, size: int) -> None:
        """Edit a chunk with metadata, and add those that come before it. EXIF is before XMP."""
        writer, original = self._writer, content
        is_kept, names = bool(content), []
        for name in _DIRECTORIES:
            is_added = name in writer.added and (not tag or (tag == "XMP " and name == "EXIF"))
            if name != tag and not is_added:
                continue
            names.append(name)
            header: bytes | None = b"" if tag == "EXIF" else None
            if tag == "EXIF" and content.startswith(_EXIF_HEADER):
                if "EXIF" in writer.values.deleted_groups:
                    content, header = content.removeprefix(_EXIF_HEADER), None
                else:
                    writer.warn("Improper EXIF header", 1)
                    header = _EXIF_HEADER
            base = self._position - len(content)
            new = self._new_directory(name, content if name == tag else b"", header, base)
            writer.added.pop(name, None)
            if new is None:
                self._new.pop(name, None)
                continue
            if name == tag:
                is_kept = False
                writer.changes += not new
            chunk = b""
            if new:
                new = (header or b"") + new
                chunk = name.encode() + _number(len(new)) + new + bytes(len(new) & 1)
                self._names.add(name)
            self._new[name] = chunk
            self._size += len(chunk)
        if is_kept:
            self._size += _HEAD + len(content)
            self._names.add(tag)
        old = tag.encode("latin-1") + _number(size) + original if original else b""
        self._steps.append(partial(self._write_edited, tag, names, old))

    def _new_directory(
        self, name: str, data: bytes, header: bytes | None, base: int
    ) -> bytes | None:
        directory_name, module = _DIRECTORIES[name]
        start = len(header or b"")
        directory = OldDirectory(data, start, len(data) - start, name=directory_name, parent=name)
        directory.base = base
        # ExifTool says only for EXIF where it starts
        directory.has_address = header is not None
        rules = table_rule(tag_table(_TABLE)).rules(name)
        if len(rules) == 1:
            directory.tag_info = rules[0].info
        table = tag_table(f"Image::ExifTool::{module}::Main")
        writer_name = TIFF_WRITER if name == "EXIF" else ""
        return self._writer.write_directory(directory, table, writer_name)

    def _read_vp8x(self, head: bytes, size: int) -> bool:
        data = self._file[self._position : self._position + size]
        if size < _VP8X_SIZE or len(data) < size:
            self._writer.error("Truncated VP8X chunk")
            return False
        self._position += size
        width, height = (int.from_bytes(data[at : at + 3], "little") + 1 for at in (4, 7))
        self._image_size = width, height
        self._size += _HEAD + size
        self._names.add("VP8X")
        self._steps.append(partial(self._write_vp8x, head, data))
        # this is too early if it was before, but ExifTool does it too
        self._write(self._new.get("ICCP", b""))
        return True

    def _keep(self, tag: str, head: bytes, size: int) -> bool:
        """Note a chunk that is copied, and learn the size of the image from it."""
        self._size += _HEAD + size
        self._names.add(tag)
        self._steps.append(partial(self._write, head))
        self._steps.append(partial(self._copy, self._position, size))
        needed = {"VP8 ": _VP8_HEADER, "VP8L": _VP8L_HEADER}.get(tag, 0)
        if self._image_size is None and needed and size >= needed:
            start = self._file[self._position : self._position + needed]
            if len(start) < needed:
                self._writer.error(f"Truncated {tag.rstrip()} chunk")
                return False
            self._read_image_size(tag, start)
        self._position += size
        return True

    def _read_image_size(self, tag: str, start: bytes) -> None:
        if tag == "VP8 " and start[3:6] == b"\x9d\x01\x2a":
            width, height = (int.from_bytes(start[at : at + 2], "little") for at in (6, 8))
            self._image_size = width & 0x3FFF, height & 0x3FFF
        elif tag == "VP8L" and start[0] == ord("/"):
            bits = int.from_bytes(start[2:6], "little")
            width = int.from_bytes(start[1:3], "little") & 0x3FFF
            self._image_size = width + 1, (bits >> 6 & 0x3FFF) + 1
            if bits & _HAS_ALPHA:
                self._names.add("ALPH")

    # --- the second time ---------------------------------------------------------------

    def write(self) -> None:
        writer = self._writer
        needs_vp8x = not self._names.isdisjoint(_FLAGS)
        adds_vp8x = False
        if "VP8X" in self._names:
            self._drops_vp8x = not needs_vp8x and writer.changes > 0
            self._size -= (_HEAD + _VP8X_SIZE) * self._drops_vp8x
        elif needs_vp8x and self._image_size is None:
            writer.warn("Error getting image size for required VP8X chunk")
        elif needs_vp8x:
            writer.changes += 1
            adds_vp8x = True
            self._size += _HEAD + _VP8X_SIZE
        self._write(b"RIFF" + _number(self._size - _HEAD) + b"WEBP")
        if adds_vp8x:
            self._add_vp8x()
        for step in self._steps:
            step()

    def _write(self, data: bytes) -> None:
        self._output.write(data)

    def _copy(self, position: int, size: int) -> None:
        if copy_data(self._file, position, size, self._output) < size:
            self._writer.error("Truncated RIFF chunk")

    def _write_edited(self, tag: str, names: list[str], old: bytes) -> None:
        """Write new chunks, or the old one if it was not edited."""
        for name in names:
            # the colour profile was written after the chunk VP8X
            if name in self._new and name != "ICCP":
                self._write(self._new[name])
        if tag not in names or tag not in self._new:
            self._write(old)

    def _flags(self, names: tuple[str, ...]) -> int:
        return sum(_FLAGS[name] for name in names if name in self._names)

    def _add_vp8x(self) -> None:
        self._writer.say(0, "  Adding required VP8X chunk (Extended WEBP)")
        assert self._image_size is not None
        width, height = (side - 1 & 0xFFFFFFFF for side in self._image_size)
        sizes = _number(width | (height & 0xFF) << 24) + _number(height >> 8 & 0xFFFF, 2)
        flags = self._flags(tuple(_FLAGS))
        self._write(b"VP8X" + _number(_VP8X_SIZE) + _number(flags) + sizes)
        self._write(self._new.get("ICCP", b""))

    def _write_vp8x(self, head: bytes, data: bytes) -> None:
        if self._drops_vp8x:
            self._writer.say(0, "  Deleting unnecessary VP8X chunk (Standard WEBP)")
            return
        kept = int.from_bytes(data[:4], "little") & ~sum(_FLAGS[name] for name in _WRITTEN)
        self._write(head + _number(kept | self._flags(_WRITTEN)) + data[4:])
        self._write(self._new.get("ICCP", b""))
