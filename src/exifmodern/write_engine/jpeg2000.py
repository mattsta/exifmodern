"""Write JPEG 2000 and JPEG XL images, which are lists of boxes.

Source: lib/Image/ExifTool/Jpeg2000.pm, sub ProcessJP2 and those that it calls, and JXL.pm, sub
ProcessJXL.
"""

from __future__ import annotations

lazy from dataclasses import field
lazy from io import BytesIO
lazy from typing import BinaryIO

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
)
lazy from exifmodern.table_engine.boxes import (
    BROTLI_KINDS,
    compressed_kind,
    ends_reconstruction,
    exif_start,
    warn_of_place,
)
lazy from exifmodern.table_engine.brotli_data import compressed
lazy from exifmodern.table_engine.directories import sub_table
lazy from exifmodern.table_engine.jxl import (
    COMPRESSED_BOX,
    METADATA_BOXES,
    MetadataBox,
    Reconstruction,
    is_reconstructed,
    uncompressed,
)
lazy from exifmodern.table_engine.session import Choice
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, tag_table
lazy from exifmodern.table_engine.values import FileData
lazy from exifmodern.write_engine.files import copy_data
lazy from exifmodern.write_engine.groups import CHUNK_EXIF_MAP, DirectoryMap
lazy from exifmodern.write_engine.jxl import read_old_reconstruction, write_reconstructed
lazy from exifmodern.write_engine.rules import WriteRule, table_rule, write_rule
lazy from exifmodern.write_engine.writer import TIFF_WRITER, OldDirectory, Writer

_MAIN_TABLE = "Image::ExifTool::Jpeg2000::Main"
_JP2_MAP: DirectoryMap = {
    **CHUNK_EXIF_MAP,
    "EXIF": "IFD0",
    "IPTC": "UUID-IPTC",
    "IFD0": "UUID-EXIF",
    "XMP": "UUID-XMP",
    **dict.fromkeys(("UUID-IPTC", "UUID-EXIF", "UUID-XMP", "jp2h"), "JP2"),
    "colr": "jp2h",
    "ICC_Profile": "colr",
}
_JXL_MAP: DirectoryMap = {
    **CHUNK_EXIF_MAP,
    "EXIF": "IFD0",
    "IFD0": "Exif",
    "XMP": "xml ",
    "Exif": "JP2",
}
_JP2_STARTS = (b"\0\0\0\x0cjP  \r\n\x87\n", b"\0\0\0\x0cjP\x1a\x1a\r\n\x87\n")
_JXL_START = b"\0\0\0\x0cJXL \r\n\x87\n"
_JP2_CODESTREAM, _JXL_CODESTREAM = b"\xff\x4f\xff\x51\0", b"\xff\x0a"
_EMPTY_JXL = _JXL_START + b"\0\0\0\x14ftypjxl \0\0\0\0jxl "
# the start of UUID boxes that can be written, by their names. Those without one get a warning.
_UUIDS = {
    "UUID-EXIF": b"JpgTiffExif->JP2",
    "UUID-EXIF2": b"",
    "UUID-EXIF_bad": b"",
    "UUID-IPTC": bytes.fromhex("33c7a4d2b81d4723a0baf1a3e097ad38"),
    "UUID-XMP": bytes.fromhex("be7acfcb97a942e89c71999491e3afac"),
}
_COLOUR_TAGS = (
    *("ColorSpecMethod", "ColorSpecPrecedence", "ColorSpace"),
    *("ColorSpecApproximation", "ColorSpecData"),
)
_COLOUR_DETAILS = ("Precedence", "Approximation")
# new colours are written after the header of the image, and replace old ones after that
_NO_COLOURS, _NEW_COLOURS, _WRITTEN_COLOURS = range(3)
_MAX_CONDITION_BYTES = 128
_HEADER, _LONG_HEADER = 8, 16
_START = 12


def write_jp2(writer: Writer, data: FileData, output: BinaryIO) -> bool:
    """Source: sub ProcessJP2."""
    start = data[0:_START]
    if start not in _JP2_STARTS:
        if start.startswith(_JP2_CODESTREAM):
            writer.error("Writing of J2C files is not yet supported")
        return False
    _write_file(writer, data, output, _JP2_MAP, writer.rules_for(tag_table(_MAIN_TABLE)))
    return True


def write_jxl(writer: Writer, data: FileData, output: BinaryIO) -> bool:
    """Write a JPEG XL file, and put a bare image in a container. Source: sub ProcessJXL."""
    start = data[0:_START]
    writer.session.fields["IsJXL"] = 1
    if start == _JXL_START:
        if is_reconstructed(writer.session, data):
            writer.session.reconstruction = Reconstruction()
        _write_file(writer, data, output, _JXL_MAP, [])
        return True
    if len(start) < _START or not start.startswith(_JXL_CODESTREAM):
        return False
    if not writer.session.has_option("IgnoreMinorErrors"):
        writer.error("Will wrap JXL codestream in ISO BMFF container for writing", 1)
        return False
    writer.warn("Wrapped JXL codestream in ISO BMFF container")
    _write_file(writer, _EMPTY_JXL, output, _JXL_MAP, [])
    if not writer.errors:
        output.write(_header(len(data), "jxlc"))
        copy_data(data, 0, len(data), output)
    return True


def _write_file(
    writer: Writer, data: FileData, output: BinaryIO, places: DirectoryMap, rules: list[WriteRule]
) -> None:
    output.write(data[0:_START])
    if writer.session.reconstruction is None:
        writer.choose_directories(places)
    else:
        # the metadata of the JPEG image that the file was made from are written
        writer.choose_directories("JPEG")
        writer.added.pop("ICC_Profile", None)
    writer.new_boxes = NewBoxes({rule.info.tag_id: rule for rule in rules}, {*writer.added})
    writer.session.byte_order = "MM"
    with writer.inside("JP2"):
        boxes = _BoxWriter(writer, tag_table(_MAIN_TABLE), data, output, _START, len(data))
        boxes.write()


def write_boxes(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Write the boxes in another box. Source: sub ProcessJpeg2000Box."""
    output = BytesIO()
    end = directory.start + directory.length
    boxes = _BoxWriter(writer, table, directory.data, output, directory.start, end)
    boxes.is_file = False
    boxes.address = directory.base + directory.data_position
    if directory.name == "JP2Header":
        boxes.find_new_colours()
    return output.getvalue() if boxes.write() else None


def write_brotli(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Write EXIF or XMP that is in a compressed box. Source: sub ProcessBrotli.

    The result is the new content of the box, with the name of what is in it first. Without
    compression, it is that of a box for the metadata themselves.
    """
    if len(directory.data) <= len("Exif"):
        # what the sub returns is written
        return b"0"
    kind = directory.data[:4].decode("latin-1")
    standard = BROTLI_KINDS[kind.lower()]
    if kind != standard:
        writer.warn(f"Incorrect case for Brotli '{kind}' data (should be '{standard}')")
    content = uncompressed(directory.data[4:], writer.error)
    if content is None:
        return None
    is_exif = standard == "Exif"
    start = exif_start(content) if is_exif else 0
    compresses = writer.session.has_option("Compress")
    if start > len(content):
        # nothing changes, and so the box stays, but ExifTool says that it writes one
        writer.warn("Corrupted Brotli 'Exif' data")
        new = content
    else:
        inner = OldDirectory(content, start, len(content) - start, name=METADATA_BOXES[standard])
        inner.is_compact = compresses and not is_exif
        changes = writer.changes
        written = writer.write_directory(inner, table, TIFF_WRITER if is_exif else "")
        if written is None or writer.changes == changes:
            return None
        new = bytes(4) + written if is_exif and written else written
    if writer.session.option("Compress") is not None and not compresses:
        return new
    writer.say(0, f"  Writing Brotli-compressed {standard}")
    return standard.encode() + compressed(new)


def _header(size: int, tag: str) -> bytes:
    return (size + _HEADER).to_bytes(4) + tag.encode("latin-1")


@dataclass(slots=True)
class NewBoxes:
    """What is added at the end of the boxes, unless it is found before."""

    # by the names of their boxes
    tags: dict[str, WriteRule] = field(default_factory=dict)
    directories: set[str] = field(default_factory=set)


@dataclass(slots=True)
class _Box:
    tag: str
    header: bytes
    start: int
    size: int


class _BadBoxError(Exception):
    """The boxes are damaged."""


class _BoxWriter:
    def __init__(
        self,
        writer: Writer,
        table: TagTable,
        content: FileData,
        output: BinaryIO,
        start: int,
        end: int,
    ) -> None:
        self._writer = writer
        self._table = table
        self._content = content
        self._output = output
        self._position = start
        self._end = end
        self.is_file = True
        # where the content is in the file
        self.address = 0
        self._new = writer.new_boxes or NewBoxes()
        self._is_jxl = "IsJXL" in writer.session.fields
        self._colours = _NO_COLOURS

    def find_new_colours(self) -> None:
        value = self._writer.value_by_name
        if value("ICC_Profile") or any(value(name) is not None for name in _COLOUR_TAGS):
            self._colours = _NEW_COLOURS

    def write(self) -> bool:
        """Write all boxes. Return whether they were good."""
        problem = ""
        try:
            while self._write_next():
                pass
        except _BadBoxError as error:
            problem = str(error) or "Truncated JPEG 2000 box"
        if self._writer.session.reconstruction is not None:
            self._writer.error("JXL structural problem? jbrd not processed")
            self._writer.session.end_reconstruction()
        if problem:
            self._writer.error(problem)
        return not problem

    # --- old boxes ---------------------------------------------------------------------

    def _write_next(self) -> bool:
        """Write a box. Return ``False`` after the last one."""
        start = self._position
        header = self._content[start : min(start + _HEADER, self._end)]
        if start == self._end:
            if self.is_file:
                self._add_new_boxes()
            return False
        if len(header) < _HEADER or (not self.is_file and start + _HEADER == self._end):
            raise _BadBoxError
        size, tag = int.from_bytes(header[:4]), header[4:].decode("latin-1")
        if tag == "ftbl":
            raise _BadBoxError("Can't yet handle fragmented JPX files")
        if tag == "colr" and size and self._replaces_colours():
            self._position += size
            return True
        start += _HEADER
        if size == 1:
            header += self._content[start : min(start + _HEADER, self._end)]
            if len(header) < _LONG_HEADER:
                raise _BadBoxError
            if int.from_bytes(header[_HEADER:12]):
                raise _BadBoxError("Can't currently handle JPEG 2000 boxes > 4 GB")
            start += _HEADER
            size = int.from_bytes(header[12:]) - _LONG_HEADER
        elif size:
            size -= _HEADER
        elif self.is_file:
            # the box goes on to the end of the file
            self._add_new_boxes()
            self._output.write(header)
            copy_data(self._content, start, self._end - start, self._output)
            return False
        else:
            size = self._end - start
        if size < 0:
            raise _BadBoxError("Invalid JPEG 2000 box length")
        self._position = start + size
        self._write_box(_Box(tag, header, start, size))
        if self.is_file:
            self._position = self._writer.place_after_directory(self._position, self._end)
        return True

    def _replaces_colours(self) -> bool:
        """Whether an old specification of colours is left out."""
        writer = self._writer
        if self._colours == _WRITTEN_COLOURS:
            writer.say(1, "    - Jpeg2000:ColorSpec")
            writer.changes += 1
            return True
        if self._colours:
            writer.warn("Out-of-order colr box encountered")
            self._colours = _NO_COLOURS
        return False

    def _write_box(self, box: _Box) -> None:
        writer, session = self._writer, self._writer.session
        choice = session.choose(self._table, box.tag)
        if choice is Choice.NONE:
            self._copy(box, box.header)
            return
        if self.is_file and ends_reconstruction(session, box.tag, self._data(box, 1)):
            self._check_size(box)
            write_reconstructed(writer, self._output)
        if choice is Choice.NEEDS_VALUE:
            text = self._data(box, _MAX_CONDITION_BYTES).decode("latin-1")
            choice = session.choose(self._table, box.tag, text)
        if not isinstance(choice, TagInfo):
            self._copy(box, _header(box.size, box.tag))
            return
        rule = write_rule(choice)
        if box.tag == "uuid" and "*" in writer.values.deleted_groups:
            self._check_size(box)
            writer.say(0, f"  Deleting {rule.info.name}")
            writer.changes += 1
        elif rule.has("Writable") and self._is_replaced(rule):
            self._check_size(box)
            old = self._data(box)
            writer.say_value(f"- Jpeg2000:{rule.info.name}", old)
            writer.changes += 1
        elif rule.info.sub_directory is None:
            self._copy(box, _header(box.size, box.tag))
        else:
            self._write_directory(box, rule)

    def _is_replaced(self, rule: WriteRule) -> bool:
        writer = self._writer
        if "Jpeg2000" in writer.values.deleted_groups:
            return True
        if writer.is_overwriting(writer.values.find(rule)):
            return True
        if not rule.info.has("List"):
            self._new.tags.pop(rule.info.tag_id, None)
        return False

    def _check_size(self, box: _Box) -> None:
        if box.start + box.size > self._end:
            raise _BadBoxError

    def _data(self, box: _Box, limit: int | None = None) -> bytes:
        self._check_size(box)
        size = box.size if limit is None else min(limit, box.size)
        return self._content[box.start : box.start + size]

    def _copy(self, box: _Box, header: bytes) -> None:
        self._check_size(box)
        self._output.write(header)
        copy_data(self._content, box.start, box.size, self._output)

    def _write_directory(self, box: _Box, rule: WriteRule) -> None:
        writer, info, tag = self._writer, rule.info, box.tag
        data = self._data(box)
        start, size = self._place(info, data)
        kind = compressed_kind(data) if tag == COMPRESSED_BOX else tag
        if writer.session.reconstruction is not None and tag == "jbrd":
            read_old_reconstruction(writer, data)
            return
        if writer.session.reconstruction is not None and kind in METADATA_BOXES:
            # these are written with the JPEG image that they belong to
            writer.session.reconstruction.boxes[kind] = MetadataBox(tag, data)
            return
        if writer.session.is_reconstructed and kind in METADATA_BOXES:
            deleted = writer.values.deleted_groups
            if "*" not in deleted and METADATA_BOXES[kind] not in deleted:
                warn_of_place(writer.session, kind)
        is_metadata = kind == "Exif" or (kind == "xml " and self._is_jxl)
        new: bytes | None = None
        if _UUIDS.get(info.name) or is_metadata or (tag == "jp2h" and "jp2h" in writer.edited):
            address = self.address + box.start + start
            directory = OldDirectory(data, start, size, -start, address, _name(info))
            directory.parent = kind
            directory.has_address = True
            directory.is_compact = self._is_jxl and writer.session.has_option("Compress")
            table = sub_table(info, self._table)
            changes = writer.changes
            new = writer.write_directory(directory, table, rule.text("WriteProc"))
            if writer.changes == changes:
                new = None
            if new == b"":
                return
            if new is not None and self._is_jxl and is_metadata:
                tag, new = self._repacked(tag, kind, new)
        elif info.name in _UUIDS:
            writer.warn(f"Not editing {info.name} box", 1)
        is_brotli = tag == "brob"
        self._new.directories.discard(kind)
        self._new.directories.discard(METADATA_BOXES.get(kind, "") if is_brotli else info.name)
        # a header that is part of the box, unless the box became another one
        prefix = data[:start] if tag == box.tag else b""
        new = data[start : start + size] if new is None else new
        self._output.write(_header(len(prefix) + len(new), tag) + prefix + new)
        if tag == "ihdr" and self._colours:
            is_added = self._colours == _NEW_COLOURS and self._add_colours()
            self._colours = _WRITTEN_COLOURS if is_added else _NO_COLOURS

    def _place(self, info: TagInfo, data: bytes) -> tuple[int, int]:
        """Return where the directory is in a box, and its size."""
        source = (info.sub_directory or {}).get("Start")
        if source is None:
            return 0, len(data)
        content = ScalarReferenceValue(data.decode("latin-1"))
        start = self._writer.session.number(source, {"$valuePtr": 0, "$dataPt": content}) or 0
        return (start, len(data) - start) if start <= len(data) else (0, 0)

    def _repacked(self, tag: str, kind: str, data: bytes) -> tuple[str, bytes]:
        """Return the kind of box for metadata that was written again, and what goes into it."""
        writer = self._writer
        if writer.session.option("Compress") is None:
            return tag, data
        if writer.session.has_option("Compress"):
            if tag == COMPRESSED_BOX:
                return tag, data
            writer.say(0, f"  Writing Brotli-compressed {tag}")
            writer.changes += 1
            return COMPRESSED_BOX, _packed(tag, data)
        if tag != COMPRESSED_BOX:
            return tag, data
        # the directory was not compressed again
        writer.say(0, f"  Writing uncompressed {kind}")
        writer.changes += 1
        return kind, data

    # --- new boxes ---------------------------------------------------------------------

    def _add_new_boxes(self) -> None:
        """Source: sub CreateNewBoxes."""
        new = self._new
        tags, directories = sorted(new.tags.items()), sorted(new.directories)
        new.tags, new.directories = {}, set()
        for tag, rule in tags:
            self._add_tag(tag, rule)
        for name in directories:
            if name in METADATA_BOXES:
                self._add_metadata(name)
            elif _UUIDS.get(name):
                self._add_uuid(name)

    def _add_tag(self, tag: str, rule: WriteRule) -> None:
        writer, entry = self._writer, self._writer.values.find(rule)
        if entry is None or entry.only_edits:
            return
        if not rule.info.has("List") and writer.is_overwriting(entry) <= 0:
            return
        for value in writer.values.values(entry):
            data = value.encode("latin-1") if isinstance(value, str) else b""
            self._output.write(_header(len(data), tag) + data)
            writer.changes += 1
            writer.say_value(f"+ Jpeg2000:{rule.info.name}", data)

    def _add_metadata(self, tag: str) -> None:
        """Add EXIF or XMP to a JPEG XL file."""
        writer = self._writer
        # the first choice for XML is the one of JPEG 2000
        rule = table_rule(self._table).rules(tag)[-1]
        name = METADATA_BOXES[tag]
        compress = writer.session.has_option("Compress")
        directory = OldDirectory(b"", name=name, parent=tag, exists=False, is_compact=compress)
        table = sub_table(rule.info, self._table)
        if new := writer.write_directory(directory, table, rule.text("WriteProc")):
            if compress:
                writer.say(0, f"  Writing Brotli-compressed {name}")
                new, tag = _packed(tag, new), COMPRESSED_BOX
            elif tag == "Exif":
                # EXIF begins with the offset of its header
                new = bytes(4) + new
            self._output.write(_header(len(new), tag) + new)

    def _add_uuid(self, name: str) -> None:
        rules = table_rule(self._table).rules("uuid")
        rule = next(rule for rule in rules if rule.info.name == name)
        directory = OldDirectory(b"", name=_name(rule.info), parent="JP2", exists=False)
        table = sub_table(rule.info, self._table)
        if new := self._writer.write_directory(directory, table, rule.text("WriteProc")):
            new = _UUIDS[name] + new
            self._output.write(_header(len(new), "uuid") + new)

    def _add_colours(self) -> bool:
        """Add a specification of colours. Return whether that worked.

        Source: sub CreateColorSpec.
        """
        writer = self._writer
        profile, space = self._value("ICC_Profile"), self._value("Jpeg2000:ColorSpace")
        data = self._value("Jpeg2000:ColorSpecData")
        method = self._value("Jpeg2000:ColorSpecMethod")
        if method in {None, "", "0"}:
            choices = ((profile or None, "2"), (space, "1"), (data, "4"))
            method = next((number for value, number in choices if value is not None), None)
        match method:
            case None:
                writer.warn("Color space not defined")
                return False
            case "1":
                name = "ColorSpace"
                data = None if space is None else int(space).to_bytes(4).decode("latin-1")
            case "2" | "3":
                name, data = "ICC_Profile", profile
            case "4":
                name = "ColorSpecData"
            case _:
                writer.warn("Unknown ColorSpecMethod")
                return False
        if data is None:
            writer.warn(f"Must specify {name}")
            return False
        others = (self._value(f"Jpeg2000:ColorSpec{part}") for part in _COLOUR_DETAILS)
        head = bytes(int(value or 0) & 0xFF for value in (method, *others))
        content = head + data.encode("latin-1")
        self._output.write(_header(len(content), "colr") + content)
        writer.changes += 1
        writer.say(1, "    + Jpeg2000:ColorSpec")
        return True

    def _value(self, name: str) -> str | None:
        value = self._writer.value_by_name(name)
        return value if isinstance(value, str) else None


def _packed(kind: str, data: bytes) -> bytes:
    """Return the content of a compressed box for EXIF or XMP."""
    return kind.encode() + compressed(bytes(4) + data if kind == "Exif" else data)


def _name(info: TagInfo) -> str:
    """Return the name of a directory, by which it may be written as a block."""
    return ((info.sub_directory or {}).get("DirName") or info.name).removeprefix("UUID-")
