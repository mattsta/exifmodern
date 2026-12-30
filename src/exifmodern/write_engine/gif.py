"""Write the comments of GIF images, and the blocks that programs add to them.

Source: ExifTool's GIF.pm, sub ProcessGIF.
"""

from __future__ import annotations

lazy import re
lazy import struct
lazy from typing import BinaryIO

lazy from exifmodern.table_engine.directories import sub_table
lazy from exifmodern.table_engine.tables import TagInfo, tag_table
lazy from exifmodern.table_engine.values import FileData, Stream
lazy from exifmodern.write_engine.files import copy_data
lazy from exifmodern.write_engine.groups import DirectoryMap
lazy from exifmodern.write_engine.rules import WriteRule, table_rule, write_rule
lazy from exifmodern.write_engine.tag_names import extra_rule
lazy from exifmodern.write_engine.writer import OldDirectory, Writer, printable

_EXTENSIONS_TABLE = "Image::ExifTool::GIF::Extensions"
_GIF_MAP: DirectoryMap = {"XMP": "GIF", "ICC_Profile": "GIF"}
# the extensions that can be added, in the order in which they are written
_ADDED_EXTENSIONS = ("XMP Data/XMP", "ICCRGBG1/012")
_EXTENSION, _IMAGE = b"\x21", b"\x2c"
_COMMENT = b"\xfe"
# with the size of the name that comes first
_APPLICATION = b"\xff\x0b"
_CONTROL = b"\xf9\x04"
_TEXT = b"\x01\x0c"
_TEXT_HEADER_SIZE = 12
_HAS_COLOURS = 0x80
_LONGEST_BLOCK = 255
# Data that has the lengths of blocks in it, such as XMP, is not cut into blocks. Whatever length
# a program takes a byte of it for leads into these, and from there to the end.
_LANDING_ZONE = bytes((1, *range(255, -1, -1)))


def write_gif(writer: Writer, data: FileData, output: BinaryIO) -> bool:
    start = data[0:13]
    if len(start) < 13 or not start.startswith((b"GIF87a", b"GIF89a")):
        return False
    return _GifWriter(writer, data, output).write()


class _CutError(Exception):
    """The file ends too early."""


class _GifWriter:
    def __init__(self, writer: Writer, data: FileData, output: BinaryIO) -> None:
        self._writer = writer
        self._stream = Stream(data)
        self._output = output
        self._table = tag_table(_EXTENSIONS_TABLE)
        writer.session.byte_order = "II"
        writer.choose_directories(_GIF_MAP, "XMP")
        rule = extra_rule("Comment")
        # None as soon as it has been written or used to change an old comment
        self._comment_entry = writer.values.find(rule) if rule is not None else None
        self._new_comment = writer.new_data(self._comment_entry)
        self._edits_comments = (
            self._comment_entry is not None or "File" in writer.values.deleted_groups
        )
        # extensions that are written as a whole
        self._blocks = {rule.info.tag_id: rule for rule in writer.rules_for(self._table)}
        # the directories that were written, and whether they were added
        self._done: dict[str, bool] = {}

    def write(self) -> bool:
        """Return whether the end of the image was found."""
        try:
            self._write_header()
            while not self._write_block():
                pass
        except _CutError:
            return False
        return True

    def _read(self, size: int) -> bytes:
        data = self._stream.read(size)
        if len(data) < size:
            raise _CutError
        return data

    def _write_header(self) -> None:
        version, screen = self._read(6), self._read(7)
        if self._writer.added or self._new_comment is not None:
            version = b"GIF89a"
        self._output.write(version + screen)
        self._copy_colours(screen[4])

    def _copy_colours(self, flags: int) -> None:
        if flags & _HAS_COLOURS:
            self._output.write(self._read(3 * (2 << (flags & 7))))

    def _write_block(self) -> bool:
        """Write the next block. Return whether it was the last one."""
        kind = self._read(1)
        if kind != _EXTENSION:
            self._add_comment()
            self._add_extensions()
            if kind == _IMAGE:
                self._copy_image()
                return False
            self._output.write(kind)
            data, position = self._stream.data, self._stream.position
            copy_data(data, position, len(data) - position, self._output)
            return True
        label = self._read(1)
        size = self._stream.data[self._stream.position : self._stream.position + 1]
        if label == _COMMENT:
            self._write_comment(self._read_blocks())
        elif label + size == _APPLICATION:
            self._write_application(self._read(1 + size[0])[1:])
        else:
            self._output.write(kind + label)
            self._say_what_is_in(label + size)
            self._copy_blocks()
        return False

    def _say_what_is_in(self, kind: bytes) -> None:
        """Tell of an extension that is only copied. ExifTool does so as if it read the file."""
        writer, start = self._writer, self._stream.position + 1
        if kind == _CONTROL:
            control = self._stream.data[start : start + 4]
            if len(control) < 4:
                return
            flags, delay, colour = struct.unpack("<BHB", control)
            writer.say(0, f"Graphic Control: delay={delay / 100:.2f}")
            if flags & 1:
                writer.say(0, f"  TransparentColor = {colour}")
        elif kind == _TEXT:
            stream, text = Stream(self._stream.data, start + _TEXT_HEADER_SIZE), b""
            while size := stream.read(1).rstrip(b"\0"):
                if len(block := stream.read(size[0])) < size[0]:
                    break
                text += block
            writer.say(0, f"  Text = {printable(text.decode('latin-1'), 83)}")

    # --- blocks ------------------------------------------------------------------------

    def _copy_image(self) -> None:
        head = self._read(9)
        self._output.write(_IMAGE + head)
        self._copy_colours(head[8])
        # how many bits a code has
        self._output.write(self._read(1))
        self._copy_blocks()

    def _copy_blocks(self) -> None:
        while size := self._read(1)[0]:
            self._output.write(bytes((size,)) + self._read(size))
        self._output.write(b"\0")

    def _read_blocks(self, *, with_lengths: bool = False) -> bytes:
        parts: list[bytes] = []
        while size := self._read(1)[0]:
            data = self._read(size)
            parts.append(bytes((size,)) + data if with_lengths else data)
        return b"".join(parts)

    def _write_blocks(self, data: bytes) -> None:
        for start in range(0, len(data), _LONGEST_BLOCK):
            piece = data[start : start + _LONGEST_BLOCK]
            self._output.write(bytes((len(piece),)) + piece)
        self._output.write(b"\0")

    # --- comments ----------------------------------------------------------------------

    def _write_comment(self, old: bytes) -> None:
        writer, entry = self._writer, self._comment_entry
        comment: bytes | None = old
        is_replaced = False
        if self._edits_comments:
            # others are deleted when the group is, or when one has been written
            is_replaced = entry is None or bool(writer.is_overwriting(entry, old.decode("latin-1")))
            if entry is not None and self._new_comment is not None:
                # it may be the old one, but shifted
                self._new_comment = writer.new_data(entry)
        if is_replaced:
            writer.changes += 1
            writer.say_value("- GIF:Comment", old)
            comment = self._new_comment
            if comment is not None:
                writer.say_value("+ GIF:Comment", comment)
            self._comment_entry = None
        else:
            # the others stay as well
            self._edits_comments = False
        if comment is not None:
            self._output.write(_EXTENSION + _COMMENT)
            self._write_blocks(comment)
        self._new_comment = None

    def _add_comment(self) -> None:
        comment, entry = self._new_comment, self._comment_entry
        if comment is None or entry is None or not entry.creates:
            return
        self._output.write(_EXTENSION + _COMMENT)
        self._writer.say(0, f"  + Comment = {comment.decode('latin-1')}")
        self._write_blocks(comment)
        self._new_comment = self._comment_entry = None
        self._writer.changes += 1

    # --- extensions --------------------------------------------------------------------

    def _add_extensions(self) -> None:
        writer = self._writer
        for tag in dict.fromkeys((*_ADDED_EXTENSIONS, *sorted(self._blocks))):
            info = self._table.tags(tag)[0]
            data: bytes | None
            if rule := self._blocks.pop(tag, None):
                data = writer.new_data(writer.values.find(rule))
                writer.say_value(f"+ GIF:{info.name}", data)
            elif info.name in writer.added and info.name not in self._done:
                writer.say(0, f"Creating {info.name} application extension block:")
                directory = OldDirectory(b"", parent="GIF", exists=False)
                data = writer.write_directory(directory, sub_table(info, self._table))
            else:
                continue
            self._done[info.name] = bool(data)
            if not data:
                writer.say(0, f"  -> no {info.name} to add")
                continue
            writer.changes += 1
            self._write_extension(info, (tag[:8] + tag[9:12]).encode("latin-1"), data)

    def _write_extension(self, info: TagInfo, name: bytes, data: bytes) -> None:
        self._output.write(_EXTENSION + _APPLICATION + name)
        match info.number("IncludeLengthBytes"):
            case 0:
                self._write_blocks(data)
            case 1:
                self._output.write(_padded(data) + b"\0")
            case _:
                self._output.write(data + _LANDING_ZONE + b"\0")

    def _write_application(self, name: bytes) -> None:
        """Write the data that a program added."""
        writer = self._writer
        tag = name[:8].decode("latin-1") + "/" + name[8:].decode("latin-1")
        tag = re.sub(r"[\0-\x1f]", "", tag)
        writer.say(0, f"Application Extension: {tag}")
        info = next(iter(self._table.tags(tag)), None)
        rule = None if info is None else table_rule(self._table).rules(tag)[0]
        if info is not None and rule is not None and rule.has("Deletable"):
            if info.name in writer.values.deleted_groups:
                self._read_blocks()
                writer.say(0, f"  Deleting {info.name}")
                writer.changes += 1
                return
        if info is None or rule is None or not rule.has("Writable"):
            self._blocks.pop(tag, None)
            self._output.write(_EXTENSION + _APPLICATION + name)
            self._copy_blocks()
            return
        has_lengths = bool(info.number("IncludeLengthBytes"))
        data = self._read_blocks(with_lengths=has_lengths)
        if has_lengths:
            data = _without_landing_zone(info, data)
        new = self._changed(info, tag, data)
        if new is None:
            return
        if has_lengths and b"\0" in new:
            writer.error(f"{info.name} contained NULL character")
        self._write_extension(info, name, new)

    def _changed(self, info: TagInfo, tag: str, data: bytes) -> bytes | None:
        """Return what is written instead of an extension, or ``None`` to delete it."""
        writer, name = self._writer, info.name
        if rule := self._blocks.pop(tag, None):
            return self._replaced(rule, data)
        if self._done.get(name):
            writer.warn(f"Duplicate {name} block created")
        directory = OldDirectory(data, length=len(data), name=name, parent="GIF")
        table, procedure = sub_table(info, self._table), write_rule(info).text("WriteProc")
        new = writer.write_directory(directory, table, procedure)
        if new == b"":
            return None
        self._done[name] = False
        return data if new is None else new

    def _replaced(self, rule: WriteRule, data: bytes) -> bytes | None:
        writer, name = self._writer, rule.info.name
        entry = writer.values.find(rule)
        if not writer.is_overwriting(entry, data.decode("latin-1")):
            return data
        writer.changes += 1
        new = writer.new_data(entry)
        writer.say_value(f"- GIF:{name}", data)
        if not new:
            return None
        writer.say_value(f"+ GIF:{name}", new)
        self._done[name] = False
        return new


def _padded(data: bytes) -> bytes:
    """Return data with zeros up to the end of its last block."""
    position = 0
    while position < len(data):
        position += data[position] + 1
    return data.ljust(position, b"\0")


def _without_landing_zone(info: TagInfo, data: bytes) -> bytes:
    if terminator := info.text("Terminator"):
        if found := re.search(terminator.encode("latin-1"), data):
            return data[: found.end()]
    return data.partition(b"\0")[0]
