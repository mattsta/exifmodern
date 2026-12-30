"""Write the segments of a JPEG file. Source: lib/Image/ExifTool/Writer.pl, sub WriteJPEG."""

from __future__ import annotations

lazy import re
lazy from collections import Counter
lazy from collections.abc import Iterator, Sequence
lazy from dataclasses import field
lazy from io import BytesIO
lazy from typing import BinaryIO

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.jpeg import (
    Segment,
    jpeg_segments,
    loose_segments,
    marker_name,
)
lazy from exifmodern.table_engine.tables import TagTable, tag_table
lazy from exifmodern.table_engine.values import FileData
lazy from exifmodern.write_engine.files import find_file_writer
lazy from exifmodern.write_engine.jpeg_end import write_end
lazy from exifmodern.write_engine.tag_names import extra_rule
lazy from exifmodern.write_engine.trailers import new_trailers
lazy from exifmodern.write_engine.writer import TIFF_WRITER, OldDirectory, Writer

LARGEST_SEGMENT = 0xFFFD
_EXIF_TABLE = "Image::ExifTool::Exif::Main"
_XMP_TABLE = "Image::ExifTool::XMP::Main"
_ICC_TABLE = "Image::ExifTool::ICC_Profile::Main"
_PHOTOSHOP_TABLE = "Image::ExifTool::Photoshop::Main"
_DUCKY_TABLE = "Image::ExifTool::APP12::Ducky"
_JFIF_TABLE = "Image::ExifTool::JFIF::Main"
_KODAK_META_TABLE = "Image::ExifTool::Kodak::Meta"

EXIF_HEADER = b"Exif\0\0"
XMP_HEADER = b"http://ns.adobe.com/xap/1.0/\0"
EXTENDED_XMP_HEADER = b"http://ns.adobe.com/xmp/extension/\0"
PHOTOSHOP_HEADER = b"Photoshop 3.0\0"
# ExifTool takes the header for a pattern, so that any character is right for the point
_PHOTOSHOP_START = re.compile(PHOTOSHOP_HEADER)
ICC_HEADER = b"ICC_PROFILE\0"
_DEFAULT_JFIF = b"\x01\x02\x01\0\x48\0\x48\0\0"
_TIFF_START = re.compile(rb"MM\0\x2a|II\x2a\0")
_ANY_EXIF = re.compile(rb"(.{0,4})Exif\0.", re.DOTALL | re.IGNORECASE)
_CIFF = re.compile(rb"(II|MM).{4}HEAPJPGM", re.DOTALL)
_EXTENDED_GUID = re.compile(rb""":HasExtendedXMP\s*(?:=\s*['"]|>)(\w{32})""", re.ASCII)
# signature, GUID, size and offset
_EXTENDED_XMP_HEADER_SIZE = 75
_EXIF_AND_TIFF_HEADERS = 18

_SOS, _EOI = 0xDA, 0xD9
# before the first loose segment: the length of its marker, its own length and "Exif\0\0"
_LOOSE_START = 4
# the marker and the length, and as much data as it takes to tell what a segment has
_LONGEST_START = 3 + 64
_APP0, _APP1, _APP2, _APP3, _APP12, _APP13, _APP14 = 0xE0, 0xE1, 0xE2, 0xE3, 0xEC, 0xED, 0xEE
_COMMENT = 0xFE
_APP_SEGMENTS = range(0xE0, 0xF0)
# segments that are only copied or deleted: the marker, how they begin, and their group
_KEPT_SEGMENTS = {
    0xE5: ((b"RMETA\0", "RMETA"),),
    0xE8: ((b"SEAL\0", "SEAL"),),
    0xE9: ((b"SEAL\0", "SEAL"),),
    0xEA: ((b"AROT\0\0", "AROT"),),
    0xEB: ((b"JP", "JUMBF"),),
}


def write_jpeg(writer: Writer, data: FileData, output: BinaryIO) -> bool:
    """Write a JPEG file, or the segments without an image that Exiv2 makes (EXV)."""
    is_new = len(data) == 0
    is_exv = is_new or data[0:7] == b"\xff\x01Exiv2"
    if is_new and writer.file_type != "EXV":
        return False
    if not is_exv and data[0:2] != b"\xff\xd8":
        return False
    output.write(b"\xff\x01Exiv2" if is_exv else b"\xff\xd8")
    segments = [*jpeg_segments(data, 7 if is_exv else 2, cuts_frames=True)]
    if is_new:
        segments = [Segment(_EOI, 7, b"", b"")]
    if not segments or segments[-1].marker not in {_SOS, _EOI}:
        writer.error("Corrupted EXV file" if is_exv else "Corrupted JPEG image")
        return True
    if segments[-1].marker == _EOI and not is_exv:
        writer.error("Corrupted JPEG image")
        return True
    writer.preview, writer.deletes_preview = None, False
    changes = writer.changes
    if not _JpegWriter(writer, data, output, segments).write():
        return False
    output.write(new_trailers(writer))
    if is_new and writer.changes == changes:
        writer.error("Nothing written")
    return True


def write_loose_segments(writer: Writer, directory: OldDirectory, _table: TagTable) -> bytes | None:
    """Write segments without an image, which HEIC images of Xiaomi have instead of EXIF.

    Return ``None`` if the last one is cut off. Source: sub WriteJPEG with XiaomiMess.
    """
    data, output = directory.data, BytesIO()
    output.write(data[:_LOOSE_START])
    segments, rest = loose_segments(data, _LOOSE_START, cuts_frames=True)
    garbage, _marker, cut_off = rest.partition(b"\xff")
    cut_off = cut_off.lstrip(b"\xff")
    writer.preview, writer.deletes_preview = None, False
    # one that is cut off is not written, but nothing is added that it seems to have
    ahead = [Segment(cut_off[0], 0, cut_off[3:])] if len(cut_off) >= _LONGEST_START else []
    job = _JpegWriter(writer, data, output, segments, is_loose=True, ahead=ahead)
    if not job.write() or cut_off or job.waits:
        return None
    output.write(garbage + new_trailers(writer))
    return output.getvalue()


@dataclass(slots=True)
class _ExtendedXmp:
    """XMP that is spread over segments."""

    main: list[bytes] = field(default_factory=list)
    # by GUID: the size of all, and the pieces by their offsets
    pieces: dict[str, tuple[int, dict[int, bytes]]] = field(default_factory=dict)
    problem: str = ""


class _JpegWriter:
    def __init__(
        self,
        writer: Writer,
        data: FileData,
        output: BinaryIO,
        segments: list[Segment],
        *,
        is_loose: bool = False,
        ahead: Sequence[Segment] = (),
    ) -> None:
        self._writer = writer
        self._data = data
        # whether the segments go on after the end of the image
        self._is_loose = is_loose
        self._file = output
        # what is written after EXIF waits here until pointers to the end can be set
        self._waiting: BytesIO | None = None
        self._segments = segments
        self._names = _segment_names([*segments, *ahead])
        self._left = Counter(self._names)
        deleted = writer.values.deleted_groups
        self._deleted = deleted
        # directories that were written, or that are there and not deleted
        self._done = {
            name: False
            for name, segment in zip(self._names, [*segments, *ahead], strict=True)
            if segment.marker in _APP_SEGMENTS and name not in deleted
        }
        self._combined: bytes | None = None
        self._combined_position = 0
        self._xmp = _ExtendedXmp()
        self._is_stopped = False
        self._icc_pieces: dict[int, bytes] = {}
        self._icc_total: int | None = None
        self._icc_count: int | None = None

    @property
    def waits(self) -> bool:
        """Whether no image came to write a preview after."""
        return self._waiting is not None

    @property
    def _output(self) -> BinaryIO:
        return self._waiting if self._waiting is not None else self._file

    def write(self) -> bool:
        """Write all segments. Return ``False`` if that is given up."""
        for index, segment in enumerate(self._segments):
            self._output.write(segment.skipped)
            name = self._names[index]
            self._add_missing(segment)
            self._left[name] -= 1
            following = self._names[index + 1] if index + 1 < len(self._names) else ""
            with self._writer.in_place(segment.name):
                self._write_segment(segment, name, following)
            if self._is_stopped:
                break
        if self._icc_count is not None:
            self._writer.error("Incomplete ICC_Profile record", 1)
        return not self._is_stopped

    # --- new segments ------------------------------------------------------------------

    def _add_missing(self, following: Segment) -> None:
        """Add the segments that have to come before ``following``."""
        for name, marker, add in (
            ("JFIF", _APP0, self._add_jfif),
            ("IFD0", _APP1, self._add_exif),
            ("Photoshop", _APP13, self._add_photoshop),
            ("XMP", _APP1, self._add_xmp),
            ("ICC_Profile", _APP2, self._add_icc_profile),
            ("Ducky", _APP12, self._add_ducky),
            ("Adobe", _APP14, self._add_adobe),
            ("COM", _COMMENT, self._add_comment),
        ):
            if name != "JFIF" and self._is_ahead(name, following):
                return
            if name in self._writer.added and name not in self._done:
                self._done[name] = True
                with self._writer.in_place(marker_name(marker)):
                    add()

    def _is_ahead(self, name: str, following: Segment) -> bool:
        """Whether a segment is still to come before which nothing is added."""
        if name == "IFD0":
            is_first = following.name == "APP0"
            return is_first or bool(self._left["IFD0"] or self._left["ExtendedEXIF"])
        return bool(self._left[name])

    def _add_jfif(self) -> None:
        writer = self._writer
        if "Adobe" in self._done:
            # it would change the meaning of Adobe's colour components
            writer.warn("Not creating JFIF in JPEG with Adobe APP14")
            return
        writer.say(0, "Creating APP0:")
        writer.say(0, "  Creating JFIF with default values")
        # it may be deleted and added again
        level = self._deleted.pop("JFIF", None)
        directory = OldDirectory(_DEFAULT_JFIF, length=len(_DEFAULT_JFIF), parent="JFIF")
        writer.session.byte_order = "MM"
        new = writer.write_directory(directory, tag_table(_JFIF_TABLE))
        if level is not None:
            self._deleted["JFIF"] = level
        if new:
            self._write(_APP0, b"JFIF\0" + new)

    def _add_exif(self) -> None:
        writer = self._writer
        writer.say(0, "Creating APP1:")
        writer.session.fields["TIFF_TYPE"] = "APP1"
        directory = OldDirectory(b"", name="IFD0", parent="APP1", exists=False)
        if new := writer.write_directory(directory, tag_table(_EXIF_TABLE), TIFF_WRITER):
            self._write_exif(new, "Creating multi-segment EXIF")
            writer.changes += 1

    def _add_photoshop(self) -> None:
        self._writer.say(0, "Creating APP13:")
        if new := self._new_directory("APP13", _PHOTOSHOP_TABLE):
            self._write_pieces(_APP13, PHOTOSHOP_HEADER, new)
            self._writer.changes += 1

    def _add_xmp(self) -> None:
        self._writer.say(0, "Creating APP1:")
        directory = OldDirectory(b"", parent="APP1", exists=False)
        directory.max_length = LARGEST_SEGMENT - len(XMP_HEADER)
        if new := self._writer.write_directory(directory, tag_table(_XMP_TABLE)):
            self._write_xmp(new, directory)

    def _add_icc_profile(self) -> None:
        if self._deleted.get("ICC_Profile") == 1:
            return
        self._writer.say(0, "Creating APP2:")
        if new := self._new_directory("APP2", _ICC_TABLE):
            self._write_icc_profile(new)
            self._writer.changes += 1

    def _add_ducky(self) -> None:
        self._writer.say(0, "Creating APP12 Ducky:")
        if new := self._new_directory("APP12", _DUCKY_TABLE):
            size = len(new) + 5
            if size <= LARGEST_SEGMENT:
                self._write(_APP12, b"Ducky" + new)
            else:
                self._writer.warn(f"APP12 Ducky segment too large! ({size} bytes)")

    def _add_adobe(self) -> None:
        value = self._writer.value_by_name("Adobe")
        if not isinstance(value, str) or not value:
            return
        self._writer.say(0, "Creating APP14:")
        self._writer.say(0, "  Creating Adobe segment")
        if len(value) > LARGEST_SEGMENT:
            self._writer.warn(f"APP14 Adobe segment too large! ({len(value)} bytes)")
            return
        self._write(_APP14, value.encode("latin-1"))
        self._writer.changes += 1

    def _add_comment(self) -> None:
        value = self._writer.value_by_name("Comment")
        if self._deleted.get("File") == 1 or not isinstance(value, str):
            return
        self._writer.say(0, "Creating COM:")
        self._writer.say_value("+ Comment", value)
        self._write_pieces(_COMMENT, b"", value.encode("latin-1"))
        self._writer.changes += 1

    def _new_directory(self, parent: str, table: str) -> bytes | None:
        directory = OldDirectory(b"", parent=parent, exists=False)
        return self._writer.write_directory(directory, tag_table(table))

    # --- old segments ------------------------------------------------------------------

    def _write_segment(self, segment: Segment, name: str, following: str) -> None:
        writer, marker = self._writer, segment.marker
        if marker == _SOS:
            end = segment.position + int.from_bytes(
                self._data[segment.position : segment.position + 2]
            )
            if not segment.position + 2 <= end <= len(self._data):
                # its header is cut off
                self._is_stopped = True
                return
            writer.say(0, "JPEG SOS")
            self._output.write(b"\xff\xda")
            waiting, self._waiting = self._waiting, None
            done = write_end(writer, self._data, segment.position, waiting, self._file)
            self._is_stopped = not done
            return
        if marker == _EOI:
            # what follows it in an EXV file is lost
            self._output.write(b"\xff\xd9")
            return
        if not segment.has_length:
            if marker:
                writer.say(0, f"JPEG {segment.name}:")
            self._output.write(bytes((0xFF, marker)))
            return
        if segment.is_frame:
            writer.say(0, f"JPEG {segment.name}:")
            self._output.write(bytes((0xFF, marker)) + segment.data)
            return
        writer.say(0, f"JPEG {segment.name} ({len(segment.data)} bytes)")
        if name in self._deleted:
            writer.say(0, f"  Deleting {name} segment")
            if name == "ICC_Profile":
                writer.warn("ICC_Profile deleted. Image colors may be affected")
            writer.changes += 1
            return
        kind = ""
        if segment.name in writer.edited or "*" in self._deleted:
            kind, new = self._edited(segment, following)
            if new is None:
                return
            segment = Segment(marker, segment.position, new, b"")
        is_unknown = not kind and marker in _APP_SEGMENTS and "*" in self._deleted
        if is_unknown or (kind and not segment.data):
            writer.say(0, f"  Deleting {segment.name} {kind or 'unknown'} segment")
            writer.changes += 1
            return
        if len(segment.data) > LARGEST_SEGMENT:
            text = f"{kind or 'Unknown'} {segment.name} segment too large!"
            writer.error(f"{text} ({len(segment.data)} bytes)")
            return
        self._write(marker, segment.data)

    def _edited(self, segment: Segment, following: str) -> tuple[str, bytes | None]:
        """Return what a segment is and its new data: none to delete it.

        ``None`` instead of data means that all is done for this segment.
        """
        data, marker = segment.data, segment.marker
        if marker == _APP0:
            return self._edit_app0(segment)
        if marker == _APP1:
            if _ANY_EXIF.match(data):
                return "EXIF", self._edit_exif(segment, following)
            if data.startswith((XMP_HEADER, EXTENDED_XMP_HEADER)):
                return "XMP", self._edit_xmp(segment)
            if data.startswith(b"http") or b"<exif:" in data:
                self._writer.warn("Ignored APP1 XMP segment with non-standard header", 1)
        elif marker == _APP2:
            if data.startswith(ICC_HEADER) and len(data) >= len(ICC_HEADER) + 2:
                return "ICC_Profile", self._edit_icc_profile(segment)
            for start, kind, group in ((b"FPXR\0", "FPXR", "FlashPix"), (b"MPF\0", "MPF", "MPF")):
                if data.startswith(start):
                    return kind, b"" if group in self._deleted else data
        elif marker == _APP3 and re.match(rb"(Meta|META|Exif)\0\0", data):
            return "Kodak Meta", self._edit_kodak_meta(segment)
        elif marker == _APP12 and data.startswith(b"Ducky"):
            return "Ducky", self._edit_ducky(segment)
        elif marker == _APP13 and _PHOTOSHOP_START.match(data):
            return "Photoshop", self._edit_photoshop(segment, following)
        elif marker == _APP14 and data.startswith(b"Adobe"):
            if "Adobe" in self._deleted or "Adobe" in self._writer.edited:
                # a new one is added later
                self._done.pop("Adobe", None)
                return "Adobe", b""
            return "Adobe", data
        elif marker == _COMMENT:
            return "", self._edit_comment(segment)
        for start, group in _KEPT_SEGMENTS.get(marker, ()):
            if data.startswith(start):
                kind = "Ricoh RMETA" if group == "RMETA" else group
                return kind, b"" if group in self._deleted else data
        return "", data

    def _edit_app0(self, segment: Segment) -> tuple[str, bytes | None]:
        writer, data = self._writer, segment.data
        if data.startswith(b"JFIF\0"):
            if "JFIF" in self._deleted:
                return "JFIF", b""
            if "JFIF" in writer.edited:
                writer.session.byte_order = "MM"
                directory = OldDirectory(
                    data, 5, len(data) - 5, segment.position, parent=segment.name, has_address=True
                )
                if new := writer.write_directory(directory, tag_table(_JFIF_TABLE)):
                    data = b"JFIF\0" + new
            return "JFIF", data
        if data.startswith(b"JFXX\0\x10"):
            return "JFXX", b"" if "JFIF" in self._deleted else data
        if _CIFF.match(data):
            if "CIFF" in self._deleted:
                return "CIFF", b""
            if "CIFF" in writer.edited:
                new_data = BytesIO()
                write = find_file_writer("CRW")
                if write is not None and write(writer, data, new_data):
                    data = new_data.getvalue()
            return "CIFF", data
        return "", data

    def _edit_exif(self, segment: Segment, following: str) -> bytes | None:
        writer, data = self._writer, segment.data
        found = _ANY_EXIF.match(data)
        assert found is not None
        start = len(EXIF_HEADER) + len(found[1])
        if found[1]:
            writer.error("Unknown garbage at start of EXIF segment", 1)
        elif not data.startswith(b"Exif\0"):
            writer.error("Incorrect EXIF segment identifier", 1)
        if "IFD0" not in writer.edited:
            return data
        position = segment.position
        if self._combined is not None:
            data = self._combined + data[start:]
            position = self._combined_position
        if following == "ExtendedEXIF":
            if self._combined is None:
                self._combined_position = position
                writer.warn("File contains multi-segment EXIF", 1)
            self._combined = data
            return None
        self._combined = None
        if self._done.get("IFD0"):
            writer.warn("Multiple APP1 EXIF records")
        self._done["IFD0"] = True
        if "IFD0" in self._deleted or "EXIF" in self._deleted:
            # a new one may be added, with another byte order
            del self._done["IFD0"]
            return b""
        directory = OldDirectory(
            data,
            start,
            len(data) - start,
            data_position=-start,
            base=position + start,
            name="IFD0",
            parent=segment.name,
            has_address=True,
        )
        new = writer.write_directory(directory, tag_table(_EXIF_TABLE), TIFF_WRITER)
        if new is None:
            self._is_stopped = not writer.session.has_option("IgnoreMinorErrors")
            if writer.lost_place and not self._is_stopped:
                writer.error("Format error")
                self._is_stopped = True
            return data
        if new:
            self._write_exif(new, "Writing multi-segment EXIF")
            return None
        return b""

    def _edit_xmp(self, segment: Segment) -> bytes | None:
        writer, data = self._writer, segment.data
        if "XMP" in self._deleted:
            return b""
        is_first = not self._done.get("XMP")
        self._done["XMP"] = True
        if "XMP" not in writer.edited:
            return data
        is_split = not is_first or self._left["XMP"] > 0
        if is_split:
            self._collect_xmp(data)
            if self._left["XMP"]:
                return None
            data = XMP_HEADER + self._joined_xmp()
        start = len(XMP_HEADER)
        directory = OldDirectory(data, start, len(data) - start, parent=segment.name)
        directory.max_length = LARGEST_SEGMENT - start
        new = writer.write_directory(directory, tag_table(_XMP_TABLE))
        if new:
            self._write_xmp(new, directory)
            return None
        if new is None:
            writer.say(0, "    [XMP rewritten with no changes]")
            if is_split:
                self._write_old_xmp()
                return None
            return data
        return b""

    def _collect_xmp(self, data: bytes) -> None:
        xmp = self._xmp
        if not data.startswith(EXTENDED_XMP_HEADER):
            xmp.main.append(data[len(XMP_HEADER) :])
            return
        if len(data) < _EXTENDED_XMP_HEADER_SIZE:
            xmp.problem = "Truncated data"
            return
        guid = data[35:67].decode("latin-1")
        if not (guid.isascii() and guid.isalnum()):
            xmp.problem = "Invalid GUID"
            return
        size, offset = int.from_bytes(data[67:71]), int.from_bytes(data[71:75])
        known_size, pieces = xmp.pieces.get(guid, (size, {}))
        if known_size != size:
            xmp.problem = "Inconsistent size"
        pieces[offset] = data[_EXTENDED_XMP_HEADER_SIZE:]
        xmp.pieces[guid] = size, pieces

    def _joined_xmp(self) -> bytes:
        """Return all XMP: the main part, and the extended ones that belong to it."""
        writer, xmp = self._writer, self._xmp
        good = ""
        for text in xmp.main:
            if found := _EXTENDED_GUID.search(text):
                guid = found[1].decode()
                if good and good != guid:
                    writer.warn("Multiple XMP segments specifying different extended XMP GUID")
                good = guid
        joined = b"".join(xmp.main)
        wanted = writer.values.option("ExtendedXMP") or "0"
        wanted = good if wanted == "1" else wanted
        for guid, (size, pieces) in sorted(xmp.pieces.items()):
            if guid != wanted and wanted != "2":
                kind = "" if guid == good else "non-"
                writer.warn(f"Ignored {kind}standard extended XMP (GUID {guid})")
                continue
            if guid != good:
                writer.warn(f"Reading non-standard extended XMP (GUID {guid})")
            whole = b"".join(piece for _, piece in _in_sequence(pieces))
            if len(whole) == size:
                joined += whole
            else:
                writer.error(f"Incomplete extended XMP (GUID {guid})", 1)
        if xmp.problem:
            writer.error(f"{xmp.problem} in extended XMP", 1)
        return joined

    def _write_old_xmp(self) -> None:
        for text in self._xmp.main:
            if text:
                self._write(_APP1, XMP_HEADER + text)
        for guid, (size, pieces) in sorted(self._xmp.pieces.items()):
            for offset, piece in _in_sequence(pieces):
                self._write(_APP1, _extended_xmp_header(guid, size, offset) + piece)

    def _edit_icc_profile(self, segment: Segment) -> bytes | None:
        writer, data = self._writer, segment.data
        if "ICC_Profile" in self._deleted:
            return b""
        number: int | None = data[12]
        total = data[13]
        if self._icc_total is None:
            self._icc_count, self._icc_total = 0, total
            if not total:
                writer.warn("ICC_Profile chunk count is zero")
        elif total != self._icc_total and self._icc_count is not None:
            writer.error("Inconsistent ICC_Profile chunk count", 1)
            self._icc_count = number = None
            writer.changes += 1
        if self._icc_count is None:
            if number is not None:
                writer.warn("Invalid or extraneous ICC_Profile chunk(s)")
            return data
        assert number is not None
        if number in self._icc_pieces:
            writer.warn(f"Duplicate ICC_Profile chunk number {number}")
        self._icc_pieces[number] = self._icc_pieces.get(number, b"") + data[14:]
        self._icc_count += 1
        if self._icc_count < self._icc_total:
            return None
        self._icc_count = None
        self._done["ICC_Profile"] = True
        profile = b"".join(piece for _, piece in sorted(self._icc_pieces.items()))
        self._icc_pieces = {}
        directory = OldDirectory(
            profile,
            0,
            len(profile),
            data_position=segment.position + 14,
            parent=segment.name,
            has_address=True,
        )
        new = writer.write_directory(directory, tag_table(_ICC_TABLE))
        profile = profile if new is None else new
        if not profile:
            return b""
        self._write_icc_profile(profile)
        return None

    def _edit_kodak_meta(self, segment: Segment) -> bytes | None:
        writer, data = self._writer, segment.data
        if "Meta" in self._deleted:
            return b""
        if self._done.get("Meta"):
            writer.warn("Multiple APP3 Meta segments")
        self._done["Meta"] = True
        if "Meta" not in writer.edited:
            return data
        directory = OldDirectory(
            data,
            6,
            len(data) - 6,
            data_position=-6,
            base=segment.position + 6,
            name="Meta",
            parent=segment.name,
            has_address=True,
        )
        new = writer.write_directory(directory, tag_table(_KODAK_META_TABLE), TIFF_WRITER)
        if new is None:
            self._is_stopped = not writer.session.has_option("IgnoreMinorErrors")
            return data
        return data[:6] + new if new else b""

    def _edit_ducky(self, segment: Segment) -> bytes | None:
        writer, data = self._writer, segment.data
        if "Ducky" in self._deleted:
            return b""
        if self._done.get("Ducky"):
            writer.warn("Multiple APP12 Ducky segments")
        self._done["Ducky"] = True
        if "Ducky" not in writer.edited:
            return data
        directory = OldDirectory(
            data, 5, len(data) - 5, segment.position, parent=segment.name, has_address=True
        )
        new = writer.write_directory(directory, tag_table(_DUCKY_TABLE))
        if new is None:
            return data
        return b"Ducky" + new if new else b""

    def _edit_photoshop(self, segment: Segment, following: str) -> bytes | None:
        writer, data = self._writer, segment.data
        start = len(PHOTOSHOP_HEADER)
        if self._combined is not None:
            data = self._combined + data[start:]
        if following == "Photoshop":
            self._combined = data
            return None
        self._combined = None
        if self._done.get("Photoshop"):
            writer.warn("Multiple Photoshop records")
            # only the first one is written again when the group is deleted
            if "Photoshop" in self._deleted:
                return b""
        self._done["Photoshop"] = True
        directory = OldDirectory(
            data,
            start,
            len(data) - start,
            data_position=segment.position,
            parent=segment.name,
            has_address=True,
        )
        new = writer.write_directory(directory, tag_table(_PHOTOSHOP_TABLE))
        if new == b"":
            return b""
        # without changes, ExifTool puts the header before the old one as well
        self._write_pieces(_APP13, PHOTOSHOP_HEADER, data if new is None else new)
        return None

    def _edit_comment(self, segment: Segment) -> bytes | None:
        writer = self._writer
        new: bytes | None = None
        if not self._done.get("COM"):
            self._done["COM"] = True
            if self._deleted.get("File") != 1:
                rule = extra_rule("Comment")
                assert rule is not None
                entry = writer.values.find(rule)
                old = segment.data.rstrip(b"\0").decode("latin-1")
                if not writer.is_overwriting(entry, old) and "File" not in self._deleted:
                    writer.edited.pop("COM", None)
                    return segment.data
                value = writer.values.value(entry)
                new = value.encode("latin-1") if isinstance(value, str) else None
        writer.say_value("- Comment", segment.data)
        if new is None:
            writer.say(0, "  Deleting COM segment")
        else:
            writer.say_value("+ Comment", new)
            self._write_pieces(_COMMENT, b"", new)
        writer.changes += 1
        return None

    # --- output ------------------------------------------------------------------------

    def _write(self, marker: int, data: bytes) -> None:
        self._output.write(bytes((0xFF, marker)) + (len(data) + 2).to_bytes(2) + data)

    def _write_pieces(
        self, marker: int, header: bytes, data: bytes, *, is_exif: bool = False
    ) -> int:
        """Write data in as many segments as it needs. Source: sub WriteMultiSegment."""
        longest = LARGEST_SEGMENT - len(header)
        position = count = 0
        while position < len(data) or not count:
            size = min(longest, len(data) - position)
            # the next piece must not look like the start of other EXIF
            if is_exif and _TIFF_START.match(data, position + size):
                size -= 1
            self._write(marker, header + data[position : position + size])
            position += size
            count += 1
        return count

    def _write_exif(self, data: bytes, warning: str) -> None:
        writer = self._writer
        if len(data) + len(EXIF_HEADER) > LARGEST_SEGMENT:
            if writer.session.has_option("NoMultiExif"):
                writer.error("EXIF is too large for JPEG segment")
            else:
                writer.warn(warning, 1)
        outside = [
            item.fixup
            for item in (writer.preview, writer.leica_trailer, writer.hidden_data)
            if item is not None
        ]
        if outside and self._waiting is None:
            self._waiting = BytesIO()
            for fixup in outside:
                fixup.start += _EXIF_AND_TIFF_HEADERS
        count = self._write_pieces(_APP1, EXIF_HEADER, data, is_exif=True)
        if count > 1 and self._waiting is not None:
            writer.error("Can't write multi-segment EXIF with external pointers")

    def _write_xmp(self, data: bytes, directory: OldDirectory) -> None:
        """Write XMP, and the part that does not fit. Source: sub WriteMultiXMP."""
        size = len(data) + len(XMP_HEADER)
        if size > LARGEST_SEGMENT:
            self._writer.error(f"XMP block too large for JPEG segment! ({size} bytes)", 1)
            return
        self._write(_APP1, XMP_HEADER + data)
        rest, guid = directory.extended_data, directory.extended_guid
        longest = LARGEST_SEGMENT - _EXTENDED_XMP_HEADER_SIZE
        for offset in range(0, len(rest), longest):
            piece = rest[offset : offset + longest]
            self._writer.say(0, f"Writing extended XMP segment ({len(piece)} bytes)")
            self._write(_APP1, _extended_xmp_header(guid, len(rest), offset) + piece)

    def _write_icc_profile(self, data: bytes) -> None:
        longest = LARGEST_SEGMENT - len(ICC_HEADER) - 2
        total = (len(data) + longest - 1) // longest
        for number in range(total):
            piece = data[number * longest : (number + 1) * longest]
            counters = bytes(((number + 1) & 0xFF, total & 0xFF))
            self._write(_APP2, ICC_HEADER + counters + piece)


def _extended_xmp_header(guid: str, size: int, offset: int) -> bytes:
    numbers = size.to_bytes(4) + offset.to_bytes(4)
    return EXTENDED_XMP_HEADER + guid.encode("latin-1") + numbers


def _in_sequence(pieces: dict[int, bytes]) -> Iterator[tuple[int, bytes]]:
    """Yield the pieces that follow each other from the start."""
    offset = 0
    while piece := pieces.get(offset):
        yield offset, piece
        offset += len(piece)


def _segment_names(segments: list[Segment]) -> list[str]:
    """Return the directory that each segment has, or the name of its marker."""
    names: list[str] = []
    for segment in segments:
        names.append(_directory_in(segment, names[-1] if names else ""))
    return names


def _directory_in(segment: Segment, previous: str) -> str:
    start = segment.data[:64]
    match segment.marker:
        case 0xE0:
            if start.startswith((b"JFIF\0", b"JFXX\0\x10")):
                return start[:4].decode()
            if _CIFF.match(start):
                return "CIFF"
        case 0xE1:
            if found := re.match(rb"(.{0,4})Exif\0.(.{1,4})", start, re.DOTALL | re.IGNORECASE):
                continues = previous in {"IFD0", "ExtendedEXIF"} and not found[1]
                is_new = _TIFF_START.match(found[2])
                return "ExtendedEXIF" if continues and not is_new else "IFD0"
            if start.startswith((XMP_HEADER, EXTENDED_XMP_HEADER)):
                return "XMP"
        case 0xE3 if re.match(rb"(Meta|META|Exif)\0\0", start):
            return "Meta"
        case 0xED if _PHOTOSHOP_START.match(start):
            return "Photoshop"
    for marker, beginning, name in (
        (0xE2, ICC_HEADER, "ICC_Profile"),
        (0xE2, b"FPXR\0", "FlashPix"),
        (0xE2, b"MPF\0", "MPF"),
        (0xE5, b"RMETA\0", "RMETA"),
        (0xEA, b"AROT\0\0", "AROT"),
        (0xEB, b"JP", "JUMBF"),
        (0xEC, b"Ducky", "Ducky"),
        (0xEE, b"Adobe", "Adobe"),
    ):
        if segment.marker == marker and start.startswith(beginning):
            return name
    return segment.name
