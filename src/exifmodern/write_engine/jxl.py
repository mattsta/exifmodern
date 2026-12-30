"""Write JPEG XL files that a JPEG image can be restored from.

The metadata of such a file go into a JPEG image without a picture, as when it is read. That is
written like any other JPEG file, and what comes out goes back into the boxes. The parts of the
"jbrd" box about the picture stay as they are.

Source: lib/Image/ExifTool/JXL.pm, subs Finish_jbrd, Write_jbrd and WriteMetaBoxes.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Iterator
lazy from contextlib import contextmanager
lazy from io import BytesIO
lazy from typing import BinaryIO

lazy from exifmodern.table_engine import brotli_data
lazy from exifmodern.table_engine.jxl import (
    APPLICATION_KINDS,
    COMPRESSED_BOX,
    ICC_SEGMENT,
    METADATA_BOXES,
    OTHER_SEGMENT,
    TAIL_SIZES,
    XMP_HEADER,
    BitReader,
    JpegBuilder,
    MetadataBox,
    NoRoomError,
    Reconstruction,
    extended_segments,
    keep_payload,
    parse_reconstruction,
    uncompressed,
    wrong_size,
)
lazy from exifmodern.table_engine.tables import tag_table
lazy from exifmodern.write_engine.jpeg import write_jpeg
lazy from exifmodern.write_engine.rules import write_rule
lazy from exifmodern.write_engine.writer import TIFF_WRITER, OldDirectory, Writer
lazy from exifmodern.write_engine.xmp_text import compact_settings

_HEADER = 8
_EXIF_KIND, _XMP_KIND = 2, 3
# the segment for a scan without content that the reader adds, after its marker
_SCAN_SIZE = 15
_SOI, _EOI, _SOS, _COMMENT, _APP14 = 0xD8, 0xD9, 0xDA, 0xFE, 0xEE
_FIRST_MARKER = 0xC0
_EXIF = re.compile(rb"..Exif\0\0", re.DOTALL)
_XMP = re.compile(rb"..http://ns.adobe.com/xap/1.0/\0", re.DOTALL)
# what comes before the data in a segment for more EXIF, and for more XMP
_EXTENDED_HEADERS = {"Exif": 10, "xml ": 79}
# numbers of 32 bits are copied at once
_COPIED_BITS = 32

# a Brotli stream that ends at once


class _TooLargeError(Exception):
    """A number does not fit into its bits."""


class _BitWriter:
    """Writes numbers that begin with their lowest bit."""

    def __init__(self) -> None:
        self._data = bytearray()
        self._rest = 0
        # how many bits of the last byte are used
        self._used = 0

    def add(self, size: int, number: int) -> None:
        """Source: sub SetBits."""
        if number >> size:
            raise _TooLargeError
        self._rest |= number << self._used
        self._used += size
        full, self._used = divmod(self._used, 8)
        self._data += (self._rest & (1 << 8 * full) - 1).to_bytes(full, "little")
        self._rest >>= 8 * full

    def choose(self, choices: tuple[tuple[int, int], ...], number: int) -> None:
        """Write a number with the first size that has room for it. Source: sub SetSel4."""
        for index, (size, added) in enumerate(choices):
            if added <= number < added + (1 << size):
                self.add(2, index)
                self.add(size, number - added)
                return
        raise _TooLargeError

    def copy(self, data: bytes, start: int, end: int) -> None:
        """Copy bits from ``start`` to ``end``. Source: sub CopyBits."""
        source = BitReader(data, start)
        while (left := end - source.position) > 0:
            size = min(left, _COPIED_BITS)
            self.add(size, source.number(size))
        if source.is_past_end:
            raise _TooLargeError

    @property
    def data(self) -> bytes:
        return bytes(self._data) + (bytes((self._rest,)) if self._used else b"")

    @property
    def bits(self) -> int:
        return 8 * len(self._data) + self._used


def read_old_reconstruction(writer: Writer, data: bytes) -> None:
    """Take what is needed out of a "jbrd" box, which is written later.

    Source: sub Process_jbrd.
    """
    found = writer.session.reconstruction
    if found is None:
        return
    payload = parse_reconstruction(found, data)
    if payload.is_damaged:
        writer.error("Error parsing jbrd bitstream")
    if not payload.size or ("*" in writer.values.deleted_groups and not payload.between):
        return
    content = uncompressed(data[payload.start :], writer.error, payload.size)
    if content is None:
        writer.session.end_reconstruction()
    elif len(content) != payload.size:
        writer.error(wrong_size(content, payload))
    else:
        keep_payload(found, payload, content)


def write_reconstructed(writer: Writer, output: BinaryIO) -> None:
    """Write the metadata of the JPEG image, right before the box with the picture.

    Source: sub Finish_jbrd.
    """
    found = writer.session.reconstruction
    assert found is not None
    # it cannot be written, but there is a rule to delete it
    [info] = tag_table("Image::ExifTool::JXL::jbrd").tags("JPEGReconstructionData")
    rule = write_rule(info)
    job = _ReconstructionWriter(writer, found, output)
    if writer.values.find(rule) is not None:
        job.remove()
    else:
        job.write()
    writer.session.end_reconstruction()


class _ReconstructionWriter:
    def __init__(self, writer: Writer, found: Reconstruction, output: BinaryIO) -> None:
        self._writer = writer
        self._found = found
        self._output = output
        self._deleted = writer.values.deleted_groups
        self._builder = JpegBuilder(writer.session, found, writer.error)

    # --- without the "jbrd" box -----------------------------------------------------------

    def remove(self) -> None:
        """Leave out the "jbrd" box, and write all EXIF and XMP as other files have them."""
        writer, boxes = self._writer, self._found.boxes
        try:
            for tag in METADATA_BOXES:
                if tag in boxes and not self._is_deleted(tag):
                    self._join(tag)
        except NoRoomError:
            pass
        writer.say(0, "  Deleting JPEGReconstructionData")
        for tag, name in METADATA_BOXES.items():
            box = boxes.get(tag)
            if box is None or box.data is None:
                continue
            directory = OldDirectory(box.data, length=len(box.data), name=name)
            table = tag_table(f"Image::ExifTool::{'Exif' if tag == 'Exif' else name}::Main")
            new = writer.write_directory(directory, table, TIFF_WRITER if tag == "Exif" else "")
            box.data = box.data if new is None else new
            if not box.data:
                del boxes[tag]
        self._write_metadata()
        writer.changes += 1

    def _join(self, tag: str) -> None:
        """Put all parts of EXIF or XMP into one."""
        data = self._builder.metadata(tag, is_limited=False)
        if data is None:
            return
        if tag == "xml ":
            # ExifTool does this too late for this file, and it counts for all files after it
            values = self._writer.values
            told = len(values.messages)
            values.set("ForceWrite", "XMP")
            for text in values.messages[told:]:
                self._writer.say(0, text)
            del values.messages[told:]
        for segment in extended_segments(self._found, tag):
            data += segment.data[_EXTENDED_HEADERS[tag] :]
            segment.is_used = True
        self._found.boxes[tag].data = data

    # --- deleted metadata -----------------------------------------------------------------

    def _is_deleted(self, tag: str) -> bool:
        """Delete EXIF or XMP if that is wanted."""
        name = METADATA_BOXES[tag]
        if "*" not in self._deleted and name not in self._deleted:
            return False
        self._delete(name)
        del self._found.boxes[tag]
        if "*" not in self._deleted:
            for segment in extended_segments(self._found, tag):
                self._delete(f"extended {name}")
                segment.is_used = True
        return True

    def _delete(self, name: str) -> None:
        self._writer.say(0, f"  Deleting {name}")
        self._writer.changes += 1

    def _delete_others(self) -> None:
        """Delete comments and other segments, and the trailer."""
        found, all_groups = self._found, "*" in self._deleted
        kinds = []
        for name, kind, is_deleted in (
            ("COM", None, all_groups or "File" in self._deleted),
            ("APP", OTHER_SEGMENT, all_groups),
        ):
            segments = [one for one in found.segments if one.kind == kind and not one.is_used]
            if segments and is_deleted:
                kinds.append(name)
                for segment in segments:
                    segment.is_used = True
        if kinds:
            self._delete(f"{' and '.join(kinds)} segments")

    def _delete_trailer(self) -> None:
        if self._found.trailer is not None and ("*" in self._deleted or "Trailer" in self._deleted):
            self._delete("Trailer")
            self._found.trailer = None

    # --- with the "jbrd" box --------------------------------------------------------------

    def write(self) -> None:
        writer, found, builder = self._writer, self._found, self._builder
        changes = writer.changes
        old = [("jbrd", found.data)]
        try:
            for tag in METADATA_BOXES:
                if (box := found.boxes.get(tag)) is not None and not self._is_deleted(tag):
                    old.append((box.tag, box.data or b""))
                    builder.add_metadata(tag)
        except NoRoomError:
            pass
        self._delete_others()
        self._delete_trailer()
        builder.add_others()
        output = BytesIO()
        with self._as_jpeg():
            writer.say(0, "---- Reconstructed JPEG ----")
            is_written = write_jpeg(writer, builder.data, output)
            writer.say(0, "-" * 28)
            if writer.changes == changes:
                # ExifTool has the tag and the length the wrong way round here, and the length is
                # that of the data alone. Only a file with changes elsewhere is written with it.
                for tag, data in old:
                    self._output.write(tag.encode("latin-1") + len(data).to_bytes(4) + data)
            elif not self._write_boxes(output.getvalue()):
                writer.error("Error writing jbrd box")
            if not is_written:
                writer.error("Write error")

    @contextmanager
    def _as_jpeg(self) -> Iterator[None]:
        """Write the image as if it was a file of its own."""
        writer, session, xmp = self._writer, self._writer.session, self._found.boxes.get("xml ")
        file_type, indent = session.text("FILE_TYPE"), writer.indent
        path, options = [*session.path], session.options
        session.fields["FILE_TYPE"], session.path[:] = "JPEG", ["JPEG"]
        writer.indent = "  "
        if session.has_option("Compress") or (xmp is not None and xmp.tag == COMPRESSED_BOX):
            # there is no use in room for changes if it is compressed
            settings = compact_settings(session) | {"NoPadding"}
            session.options = {**options, "Compact": " ".join(sorted(settings))}
        try:
            with writer.own_positions():
                yield
        finally:
            session.options = options
            session.fields["FILE_TYPE"], session.path[:] = file_type, path
            writer.indent = indent

    def _write_boxes(self, jpeg: bytes) -> bool:
        """Write the metadata of a JPEG image into boxes. Source: sub Write_jbrd."""
        try:
            data = self._new_reconstruction(jpeg)
        except _TooLargeError:
            data = None
        if data is None:
            return False
        self._output.write((len(data) + _HEADER).to_bytes(4) + b"jbrd" + data)
        self._writer.say(0, f"{self._writer.indent}Rewriting JPEGReconstructionData")
        self._write_metadata()
        return True

    def _new_reconstruction(self, jpeg: bytes) -> bytes | None:
        """Return the new content of the "jbrd" box, or ``None`` if the image is no good."""
        found = self._found
        bits, segments, comments = _BitWriter(), _BitWriter(), _BitWriter()
        bits.add(1, found.is_grey)
        payload, texts, position, size = b"", b"", 2, len(jpeg)
        while position + 1 < size:
            if jpeg[position] != 0xFF:
                return None
            marker = jpeg[position + 1]
            position += 2
            if marker == _EOI:
                break
            if marker == _SOS:
                position += _SCAN_SIZE
                continue
            bits.add(6, marker - _FIRST_MARKER)
            start = jpeg[position : position + 32]
            length = int.from_bytes(start[:2])
            if len(start) < 2 or position + length > size:
                return None
            # with the marker, but without 0xff before that
            data = jpeg[position - 1 : position + length]
            if marker == _COMMENT:
                texts += data
                comments.add(16, length)
            elif _EXIF.match(start) and not self._has_new("Exif"):
                self._keep_new(segments, "Exif", _EXIF_KIND, data[9:], 9)
            elif _XMP.match(start):
                self._keep_new(segments, "xml ", _XMP_KIND, data[3 + len(XMP_HEADER) :], 32)
            else:
                payload += data
                segments.choose(APPLICATION_KINDS, OTHER_SEGMENT)
                segments.add(16, length)
            position += length
            if position + 2 > size:
                return None
        for segment in found.segments:
            # their content is with the picture. The order makes no difference
            if segment.kind == ICC_SEGMENT:
                bits.add(6, _APP14 - _FIRST_MARKER)
                segments.choose(APPLICATION_KINDS, ICC_SEGMENT)
                segments.add(16, segment.length - 1)
        for marker in found.markers:
            if marker not in {_SOI, _COMMENT} and marker & 0xF0 != 0xE0:
                bits.add(6, marker - _FIRST_MARKER)
        trailer = jpeg[position:]
        content = brotli_data.compressed(payload + texts + found.between + trailer)
        for part in (segments, comments):
            bits.copy(part.data, 0, part.bits)
        comments_end, trailer_start, trailer_end, end = found.bit_positions
        bits.copy(found.data, comments_end, trailer_start)
        bits.choose(TAIL_SIZES, len(trailer))
        bits.copy(found.data, trailer_end, end)
        return bits.data + content

    def _has_new(self, tag: str) -> bool:
        box = self._found.boxes.get(tag)
        return box is not None and box.data is not None

    def _keep_new(self, bits: _BitWriter, tag: str, kind: int, data: bytes, header: int) -> None:
        """Keep the main EXIF or XMP for its box. Its length counts as if it was in a segment."""
        box = self._found.boxes.setdefault(tag, MetadataBox("", None))
        box.data = data
        bits.choose(APPLICATION_KINDS, kind)
        bits.add(16, len(data) + header - 1)

    def _write_metadata(self) -> None:
        """Write the boxes for EXIF and XMP. Source: sub WriteMetaBoxes."""
        writer = self._writer
        for tag, name in METADATA_BOXES.items():
            box = self._found.boxes.get(tag)
            if box is None or box.data is None:
                continue
            data = bytes(4) + box.data if tag == "Exif" else box.data
            # what was compressed stays that way
            compresses = box.tag == COMPRESSED_BOX
            if writer.session.option("Compress") is not None:
                compresses = writer.session.has_option("Compress")
            kind, data = (f"brob{tag}", brotli_data.compressed(data)) if compresses else (tag, data)
            size = len(data) + len(kind) + 4
            self._output.write(size.to_bytes(4) + kind.encode("latin-1") + data)
            how = "Brotli-compressed " if compresses else ""
            writer.say(0, f"  Writing {how}{name}")
