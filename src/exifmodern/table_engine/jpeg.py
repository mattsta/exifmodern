"""Read JPEG files, segment by segment.

Source: ../exiftool/lib/Image/ExifTool.pm, sub ProcessJPEG. Segments are read in the order of
the file, because that decides which of several tags with one name is preferred.
"""

from __future__ import annotations

lazy import re
lazy import struct
lazy from collections.abc import Iterator
lazy from dataclasses import field, replace

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
)
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.canon_files import read_crw
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import Directory, handle_tag, process_directory
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.flashpix import SegmentStreams
lazy from exifmodern.table_engine.html_dump import DumpFlag
lazy from exifmodern.table_engine.jpeg_digest import add_jpeg_digest
lazy from exifmodern.table_engine.jpeg_page import JpegPage
lazy from exifmodern.table_engine.leica import read_leica_trailer
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagInfo, tag_table
lazy from exifmodern.table_engine.tiff import process_tiff
lazy from exifmodern.table_engine.trailers import (
    read_other_trailers,
    read_trailers,
    show_unknown_trailer,
)
lazy from exifmodern.table_engine.values import ByteOrder, FileData
lazy from exifmodern.table_engine.verbose import VerboseOutput

_PREFIX = "Image::ExifTool::"
_SOS, _EOI, _COMMENT, _TABLES = 0xDA, 0xD9, 0xFE, 0xDB
_MARKER = re.compile(rb"\xff+([^\xff])", re.DOTALL)
# the end of image data: these other bytes after 0xff belong to it
_NEXT_SEGMENT = re.compile(rb"\xff+([^\0\xff\xd0-\xd7])", re.DOTALL)
_RESTART = re.compile(rb"\xff([\xd0-\xd7])")
_FIRST_RESTART = 0xD0
# what comes after these belongs to the image
_SCAN_MARKERS = frozenset({0x00, _SOS, *range(0xD0, 0xD8)})
_LAST_JUMBF_CHUNK = 10000
_CUT_FRAME = 7
# these have no length after them; some are only in JPEG 2000 codestreams
_STANDALONE = frozenset({0x00, 0x01, *range(0x30, 0x40), 0x4F, 0x92, *range(0xD0, 0xD9)})
# the start of the data in a codestream, where reading ends
_SOD = 0x93
_LONG_MARKERS = frozenset({0x74, 0x75, 0x77})
_WITHOUT_LENGTH = _STANDALONE | {_SOS, _EOI, _SOD}
_WITHOUT_SHOWN_DATA = _WITHOUT_LENGTH | _LONG_MARKERS
_CODESTREAM_SIZE, _CODESTREAM_COMMENT = 0x51, 0x64
_LATIN_COMMENT, _COMMENT_EXTENSION = 1, 0xFFFF
_XMP_HEADER = b"http://ns.adobe.com/xap/1.0/\0"
_EXTENDED_XMP_HEADER = b"http://ns.adobe.com/xmp/extension/\0"
_PHOTOSHOP_HEADER = b"Photoshop 3.0\0"
_OLD_PHOTOSHOP_HEADER = b"Adobe_Photoshop2.5:"
_FLAGS = re.DOTALL
_VIVO_DATA = re.compile(rb"(filter: .*?; \n)\0", re.DOTALL)
# how much of the trailer to search for a preview
_NEAR_PREVIEW, _FAR_PREVIEW = 1024, 65536
_PREVIEW_START = re.compile(rb"[^\n]\xd8\xff[\xc4\xdb\xe0-\xef]")

MARKER_NAMES = {
    0x00: "NULL",
    0x01: "TEM",
    0xC0: "SOF0",
    0xC4: "DHT",
    0xC8: "JPGA",
    0xCC: "DAC",
    0xD0: "RST0",
    0xD8: "SOI",
    0xD9: "EOI",
    0xDA: "SOS",
    0xDB: "DQT",
    0xDC: "DNL",
    0xDD: "DRI",
    0xDE: "DHP",
    0xDF: "EXP",
    0xE0: "APP0",
    0xF0: "JPG0",
    0xFE: "COM",
}
_CODESTREAM_MARKER_NAMES = {
    **dict(zip(range(0x51, 0x54), ("SIZ", "COD", "COC"), strict=True)),
    **dict(zip(range(0x5C, 0x62), ("QCD", "QCC", "RGN", "POD", "PPM", "PPT"), strict=True)),
    **{0x4F: "SOC", 0x55: "TLM", 0x57: "PLM", 0x58: "PLT", 0x63: "CRG", 0x64: "CME"},
    **{0x90: "SOT", 0x91: "SOP", 0x92: "EPH", 0x93: "SOD"},
    **dict(
        zip(
            range(0x70, 0x79),
            ["DCO", "VMS", "DFS", "ADS", "MCT", "MCC", "NLT", "MIC", "CBD"],
            strict=True,
        )
    ),
}


@dataclass(frozen=True, slots=True)
class Segment:
    marker: int
    # of the data, after the length
    position: int
    data: bytes
    # bytes between this segment and the one before it that belong to neither
    skipped: bytes = b""
    # the number of these, with the 0xff bytes that fill up the marker
    gap: int = 0
    is_codestream: bool = False

    @property
    def name(self) -> str:
        if self.is_codestream and self.marker not in MARKER_NAMES:
            return _CODESTREAM_MARKER_NAMES.get(self.marker) or marker_name(self.marker)
        return marker_name(self.marker)

    @property
    def is_frame(self) -> bool:
        """Whether this describes the image, such as SOF0."""
        return self.marker & 0xF0 == 0xC0 and (self.marker == 0xC0 or bool(self.marker & 3))

    @property
    def has_length(self) -> bool:
        return self.marker not in _STANDALONE


def marker_name(marker: int) -> str:
    """Source: sub JpegMarkerName."""
    if name := MARKER_NAMES.get(marker):
        return name
    kind = MARKER_NAMES.get(marker & 0xF0, "")
    if kind and kind[-1].isdigit():
        return f"{kind[:-1]}{marker & 0x0F}"
    return f"marker 0x{marker:02x}"


@dataclass(slots=True)
class _Pending:
    """Data that is spread over several segments."""

    exif: bytes = b""
    exif_position: int = 0
    # what is between its parts, from the start to the end
    exif_gaps: list[tuple[int, int]] = field(default_factory=list)
    photoshop: bytes = b""
    hdr: bytes = b""
    thermal: bytes = b""
    preview: bytes = b""
    # of Xiaomi: the parts of a preview so far, their size and number
    parts: list[bytes] = field(default_factory=list)
    parts_size: int = 0
    parts_total: int = 0
    scalado: bytes = b""
    icc_chunks: dict[int, bytes] = field(default_factory=dict)
    icc_total: int | None = None
    icc_count: int | None = None
    flir_chunks: dict[int, bytes] = field(default_factory=dict)
    flir_total: int | None = None
    flir_count: int | None = None
    # by GUID: total size, and data by offset
    jumbf: dict[bytes, dict[int, bytes]] = field(default_factory=dict)
    extended_xmp: dict[str, tuple[int, dict[int, bytes]]] = field(default_factory=dict)


def read_jpeg(session: Session) -> bool:
    """Read all segments of the session's file, and what follows the image."""
    assert session.file is not None
    read_jpeg_data(session, session.file, has_trailers=not session.fast_level)
    return True


def read_embedded_jpeg(
    session: Session, data: bytes, position: int, *, shown_from: int = 0
) -> None:
    """Read an image that starts at ``position`` in the file.

    Verbose output shows positions from ``shown_from`` on. For ExifTool, some images are files of
    their own. It reads the segments of an image without a proper start, too.
    """
    base = session.base
    low = session.fields["LOW_PRIORITY_DIR"]
    session.fields["BASE"] = base + position
    if isinstance(low, dict):
        session.fields["LOW_PRIORITY_DIR"] = {**low, "IFD1": 1}
    if session.verbose is None:
        read_jpeg_data(session, data, before=shown_from)
    else:
        with session.verbose.counting_from(shown_from):
            read_jpeg_data(session, data, before=shown_from)
    session.fields["BASE"] = base


def read_jpeg_data(
    session: Session, data: FileData, *, has_trailers: bool = False, before: int = 0
) -> None:
    """Read the segments of a JPEG image, or of a JPEG 2000 codestream.

    With ``has_trailers``, read what follows it in the session's file, too. ``before`` is how much
    of that file is in front of the image.
    """
    if session.text("DOC_NUM") and session.has_option("ExtractEmbedded"):
        set_file_type(session, "")
    reader = _JpegReader(session, has_trailers=has_trailers)
    if session.page is not None:
        reader.page = JpegPage(session.page, before, is_exiv2=data[0:2] == b"\xff\x01")
    segments = list(jpeg_segments(data))
    # ExifTool reads ahead: where that fails, it does not read the last segment either
    is_complete = bool(segments) and segments[-1].marker in {_SOS, _EOI, _SOD}
    for index, segment in enumerate(segments if is_complete else segments[:-1]):
        following = segments[index + 1] if index + 1 < len(segments) else None
        reader.read_segment(segment, following)
        if segment.marker in _SCAN_MARKERS - {_SOS} and following is not None:
            reader.hash_part(data, segment, following)
    if is_complete and segments[-1].marker == _EOI:
        session.warn("Missing JPEG SOS")
        _read_after_image(session, reader, data[0 : len(data)], segments[-1].position)
        is_complete = False
    elif is_complete and segments[-1].marker == _SOD:
        if session.wants_image_hash and not session.text("DOC_NUM"):
            session.hash_image(data[segments[-1].position : len(data)], "SOD")
        if _shows_image(session):
            _read_image_data(session, reader, data, segments[-1].position, is_codestream=True)
    elif is_complete:
        is_complete = _read_image_data(session, reader, data, segments[-1].position)
    reader.finish(is_complete=is_complete)


def read_loose_segments(session: Session, data: bytes, start: int) -> None:
    """Read segments that are where a HEIC image has EXIF, as cameras of Xiaomi write them.

    There is no image among them. They go on after an EOI marker, and there may be garbage in
    between. Source: sub ProcessJPEG with XiaomiMess.
    """
    if session.verbose is not None:
        session.verbose.directory("JPEG", size=len(data) - start)
    segments, rest = loose_segments(data, start)
    # garbage without a marker after it does no harm
    is_complete = not rest.partition(b"\xff")[2].lstrip(b"\xff")
    if not is_complete and segments and segments[-1].marker != _EOI:
        # ExifTool reads ahead, so it does not get to the segment before one that is cut off
        segments.pop()
    reader = _JpegReader(session)
    if session.page is not None:
        reader.page = JpegPage(session.page, start, is_exiv2=None)
    for index, segment in enumerate(segments):
        following = segments[index + 1] if index + 1 < len(segments) else None
        if segment.marker == _EOI:
            reader.show(segment)
            if not session.text("DOC_NUM"):
                session.fields["TrailerStart"] = segment.position
            if reader.page is not None:
                reader.page.show_end(segment.position)
            is_complete = True
        else:
            if following is not None and not (segment.marker and following.marker):
                # a marker of zeros is garbage, too
                following = replace(following, gap=0)
            reader.read_segment(segment, following)
    if segments and segments[-1].marker == _SOS:
        is_complete = _read_image_data(session, reader, data, segments[-1].position)
    reader.finish(is_complete=is_complete)


def loose_segments(
    data: bytes, position: int, *, cuts_frames: bool = False
) -> tuple[list[Segment], bytes]:
    """Return segments up to an image, if there is one, and what is after the last of them."""
    segments: list[Segment] = []
    while found := [*jpeg_segments(data, position, cuts_frames=cuts_frames)]:
        segments += found
        position = found[-1].position + len(found[-1].data)
        if found[-1].marker in {_SOS, _SOD}:
            return segments, b""
    return segments, data[position:]


def _shows_image(session: Session) -> bool:
    """Whether to show the segments between and after the image data, too."""
    is_shown = session.verbose is not None and session.verbose.level > 2
    return (is_shown or session.page is not None) and not session.fast_level


def _read_image_data(
    session: Session,
    reader: _JpegReader,
    file: FileData,
    start: int,
    *,
    is_codestream: bool = False,
) -> bool:
    """Read on after the first SOS, for what needs that. Return ``False`` if there is no end."""
    is_main = session.file_type == "JPEG" and not session.text("DOC_NUM")
    wants_hash = is_main and session.wants_image_hash
    if not session.fast_level and not is_codestream:
        reader.wants_trailer = _wants_trailer(session, file, wants=reader.wants_trailer)
    is_scanned = (
        wants_hash
        or reader.trailer_end is not None
        or (reader.wants_trailer and not session.fast_level)
        or session.validation is not None
        or session.wants_costly_tag("JPEGImageLength")
        or session.is_requested("Trailer")
        or _shows_image(session)
    )
    if not is_scanned:
        return True
    data = file[0 : len(file)]
    # begin with the marker before this
    position = start if is_codestream else start - 2
    while (match := _MARKER.search(data, position)) is not None:
        marker, position = match[1][0], match.end()
        if marker == _EOI:
            reader.show(Segment(marker, position, b""))
            if is_codestream:
                session.warn("Missing JPEG SOS")
            _read_after_image(session, reader, data, position)
            return True
        if marker in _WITHOUT_LENGTH:
            following = _NEXT_SEGMENT.search(data, position)
            end = len(data) if following is None else following.start(1) - 1
            if wants_hash:
                has_next = following is not None and following[1][0] in _WITHOUT_LENGTH
                start_of_part = match.start(1) - 1
                part = data[start_of_part:end]
                if marker not in _SCAN_MARKERS:
                    part = b""
                elif not has_next:
                    # ExifTool adds a part when it finds the marker after it, if that has no
                    # data. So it leaves out what comes before the tables of the next scan.
                    part = part[: _last_scan_marker(part)]
                session.hash_image(part)
                reader.hashed_size += len(part)
            if marker != _SOS:
                reader.show(Segment(marker, position, b"", is_codestream=is_codestream))
            elif position != start:
                reader.read_segment(Segment(marker, position, b""), None)
            if session.verbose is not None:
                for restart in _RESTART.finditer(data, position, end):
                    reader.show(Segment(restart[1][0], restart.end(), b""))
            position = end
            continue
        segment = _segment_at(data, marker, position)
        if segment is None:
            break
        reader.read_segment(replace(segment, is_codestream=is_codestream), None)
        position = segment.position + len(segment.data)
    return False


def _wants_trailer(session: Session, file: FileData, *, wants: bool) -> bool:
    """Return whether to read on to the end of the image, to look at what is after it."""
    start = session.fields.get("PreviewImageStart")
    if wants and isinstance(start, int) and start > 0:
        # not needed if the preview is where EXIF tells
        wants = _PREVIEW_START.match(file[start : start + 4]) is None
    if session.leica_trailer is not None:
        # first where EXIF says, and then right after the image
        read_leica_trailer(session, file, None)
        return wants or session.leica_trailer is not None
    is_hidden = all(session.value_of(f"HiddenData{part}") for part in ("Offset", "Length"))
    looks_for_hidden = session.validation is not None or session.is_requested("HiddenData")
    return wants or session.has_option("ExtractEmbedded") or (is_hidden and looks_for_hidden)


def _last_scan_marker(data: bytes) -> int:
    """Return where the last marker inside of image data is, or 0 if only the first is there."""
    position = len(data)
    while (position := data.rfind(b"\xff", 1, position)) > 0:
        if data[position + 1 : position + 2] and data[position + 1] in _SCAN_MARKERS:
            return position
    return 0


def _read_after_image(session: Session, reader: _JpegReader, data: bytes, position: int) -> None:
    """Add what follows the end of the image, and correct where the preview is."""
    if not session.text("DOC_NUM"):
        session.fields["TrailerStart"] = position
    if reader.page is not None:
        reader.page.show_end(position)
    trailer, end = data[position:], len(data)
    if trailer and session.is_requested("Trailer"):
        session.add_extra_tag("Trailer", ScalarReferenceValue(trailer.decode("latin-1")))
    has_place = session.has_option("ExtractEmbedded") or session.text("PreviewImageStart")
    if reader.wants_trailer and has_place:
        if trailer[4:8] == b"ftyp":
            is_wanted = session.wants_data("EmbeddedVideo")
            size = f"Binary data {len(trailer)} bytes"
            video = ScalarReferenceValue(trailer.decode("latin-1") if is_wanted else size)
            session.add_extra_tag("EmbeddedVideo", video)
        else:
            _correct_preview(session, trailer, position)
    if reader.trailer_end is not None:
        end = read_other_trailers(session, reader.trailer_end)
    if session.leica_trailer is not None:
        read_leica_trailer(session, data, (position, end - position))
    if session.verbose is not None or session.page is not None:
        notes = session.fields.get("LeicaTrailerPos")
        end = notes if isinstance(notes, int) else end
        if end > position:
            show_unknown_trailer(session, data, position, end)
    if session.wants_costly_tag("JPEGImageLength"):
        # only this type has its image read as a part of the file
        base = session.base if session.file_type == "PMP" else 0
        session.add_extra_tag("JPEGImageLength", base + position - reader.application_bytes)


def _correct_preview(session: Session, trailer: bytes, position: int) -> None:
    """The offset of a preview after the image may be wrong, but it is near."""
    make = session.text("Make")
    near = trailer[: _FAR_PREVIEW if "sony" in make.lower() else _NEAR_PREVIEW]
    match = re.search(rb"\xff\xd8\xff[^\n]", near)
    if match is None and re.search("Minolta|Sony", make, re.IGNORECASE):
        match = re.search(rb"[^\n]\xd8\xff\xdb", near)
    if match is None:
        return
    actual = position + match.start()
    if start := session.text("PreviewImageStart"):
        if session.verbose is not None and start != str(actual):
            place = f"(Fixed PreviewImage location: {start} -> {actual})"
            session.verbose.say(_segment_indent(session.verbose) + place, above=1)
        session.fields["PreviewImageStart"] = actual
        stored = session.tags.get("PreviewImageStart")
        if stored is not None and stored.raw:
            stored.raw, stored.converted = actual, None
    size = session.fields.get("PreviewImageLength")
    if session.text("PreviewError") and isinstance(size, int) and size:
        preview = trailer[match.start() : match.start() + size]
        session.add_extra_tag("PreviewImage", preview.decode("latin-1"))
        del session.fields["PreviewError"]


def _segment_at(file: FileData, marker: int, position: int) -> Segment | None:
    """Return the segment whose length is at ``position``, unless the file ends inside it."""
    length = int.from_bytes(file[position : position + 2])
    data = file[position + 2 : position + length]
    if length < 2 or len(data) < length - 2:
        return None
    return Segment(marker, position + 2, data)


def jpeg_segments(
    file: FileData, position: int = 2, *, cuts_frames: bool = False
) -> Iterator[Segment]:
    """Yield the segments up to the image, or fewer if the file is broken.

    ExifTool takes only seven bytes for a frame when it writes, whatever its length says. The
    rest is skipped then. ``cuts_frames`` does the same.
    """
    size, is_codestream = len(file), file[0:2] == b"\xff\x4f"
    while position < size:
        start = position
        while position < size and file[position : position + 1] != b"\xff":
            step = file[position : position + 4096].find(b"\xff")
            position += step if step >= 0 else len(file[position : position + 4096])
        while file[position : position + 1] == b"\xff":
            position += 1
        code = file[position : position + 1]
        if not code:
            return
        marker = code[0]
        # markers may be filled up with 0xff bytes
        skipped = file[start:position].rstrip(b"\xff")
        gap = position - start - 1
        position += 1
        bare = Segment(marker, position, b"", skipped, gap, is_codestream)
        if marker in _STANDALONE:
            yield bare
            continue
        if marker in {_SOS, _EOI, _SOD}:
            yield bare
            return
        if marker in _LONG_MARKERS:
            length = int.from_bytes(file[position : position + 4])
            if length < 4 or position + 4 > size:
                return
            yield replace(bare, position=position + 4)
            position += length
            continue
        if cuts_frames and bare.is_frame:
            data = file[position : position + _CUT_FRAME]
            if len(data) < _CUT_FRAME:
                return
            yield replace(bare, data=data)
            position += _CUT_FRAME
            continue
        segment = _segment_at(file, marker, position)
        if segment is None:
            return
        yield replace(bare, position=segment.position, data=segment.data)
        position = segment.position + len(segment.data)


def _show_marker(
    verbose: VerboseOutput, marker: int, name: str, data: bytes | None, position: int
) -> None:
    """Tell about a segment, or a marker without data, of JPEG and JPEG 2000 images."""
    name = f"{_segment_indent(verbose)}JPEG {name}"
    if data is not None:
        verbose.say(f"{name} ({len(data)} bytes):")
        is_frame = marker & 0xF0 == 0xC0 and (marker == 0xC0 or marker & 3)
        verbose.dump(data, position=position, limits=(128, None if is_frame else 128))
    elif marker:
        # those between parts of the image data are many
        verbose.say(name, above=3 if marker & 0xF8 == _FIRST_RESTART else 0)


def _segment_indent(verbose: VerboseOutput) -> str:
    """Segments start at the left, unless the image is inside of something else."""
    return verbose.indent.removesuffix("  ")


class _JpegReader:
    def __init__(self, session: Session, *, has_trailers: bool = False) -> None:
        self._session = session
        # shows the segments, for the option HtmlDump
        self.page: JpegPage | None = None
        self._has_trailers = has_trailers
        self._pending = _Pending()
        # the end of a trailer that can be read only after the end of the image
        self.trailer_end: int | None = None
        # whether to look for something after the image
        self.wants_trailer = False
        # the size of all segments with metadata
        self.application_bytes = 0
        self.hashed_size = 0
        # what a segment has: nothing that is known, or ``None`` if that shows itself on the page
        self._kind: str | None = ""
        self._tip: str | None = None
        self._has_size = False
        # what JPEGDigest is made of
        self._tables: dict[int, bytes] = {}
        self._sampling = ""
        self._is_infiray = False
        self._streams = SegmentStreams(session)

    def read_segment(self, segment: Segment, following: Segment | None) -> None:
        marker = segment.marker
        if following is not None and following.gap > 0 and marker != _SOS:
            # ExifTool has read on to the next segment before it reads this one
            extent = f"{following.gap} bytes after JPEG {segment.name} segment"
            self._session.warn(f"Skipped unknown {extent}", 1)
            if self.page is not None:
                for item in (segment, following):
                    if item.marker not in _WITHOUT_LENGTH:
                        self.page.last_position = item.position
                self.page.show_skipped(following.gap)
        self.show(segment)
        self._session.path.append(segment.name)
        try:
            if marker & 0xF0 == 0xC0 and (marker == 0xC0 or marker & 3):
                self._read_frame(segment)
            elif marker == _SOS:
                self._read_extended_xmp()
                if self._has_trailers:
                    self._read_trailers()
            elif marker == _TABLES and segment.data:
                self._keep_tables(segment.data)
            elif marker == _COMMENT:
                self._add("Comment", segment.data.rstrip(b"\0"))
            elif 0xE0 <= marker <= 0xEF:
                self.application_bytes += len(segment.data) + 4
                self._read_application_data(segment, following)
            elif marker == _CODESTREAM_SIZE:
                self._read_codestream_size(segment)
            elif marker == _CODESTREAM_COMMENT:
                self._read_codestream_comment(segment.data)
            if self.page is not None and marker not in _WITHOUT_LENGTH:
                self.page.last_position = segment.position
            if self.page is not None and marker not in _WITHOUT_SHOWN_DATA:
                self._show_on_page(self.page, segment)
        finally:
            self._session.path.pop()

    def hash_part(self, data: FileData, segment: Segment, following: Segment) -> None:
        """Count what is after a restart marker for the image, even before that begins."""
        session = self._session
        is_main = session.file_type == "JPEG" and not session.text("DOC_NUM")
        if is_main and session.wants_image_hash and following.marker in _WITHOUT_LENGTH:
            part = data[segment.position - 2 : following.position - 2]
            session.hash_image(part)
            self.hashed_size += len(part)

    def _show_on_page(self, page: JpegPage, segment: Segment) -> None:
        name = segment.name
        if segment.is_frame and self._session.verbose is not None:
            return  # ExifTool shows this only once
        if segment.marker in {_COMMENT, _CODESTREAM_COMMENT}:
            meaning = f"{name} Comment segment"
        elif 0xE0 <= segment.marker <= 0xEF:
            if self._kind is None:
                return
            meaning = f"{name} {self._kind} segment" if self._kind else f"{name} segment"
        elif segment.marker == _CODESTREAM_SIZE:
            meaning = f"{name} segment"
        else:
            meaning = f"[JPEG {name}]"
        page.show_segment(segment.position, len(segment.data), meaning, self._tip)
        self._tip = None

    def show(self, segment: Segment) -> None:
        if (verbose := self._session.verbose) is not None:
            has_data = segment.marker not in _WITHOUT_SHOWN_DATA
            data = segment.data if has_data else None
            _show_marker(verbose, segment.marker, segment.name, data, segment.position)

    def _show_chunk(self, name: str, number: int, total: int) -> None:
        if (verbose := self._session.verbose) is not None:
            verbose.say(f"{_segment_indent(verbose)}{name} chunk {number} of {total}")

    def _read_trailers(self) -> None:
        if _shows_image(self._session):
            # ExifTool reads all of them after the image then
            assert self._session.file is not None
            self.trailer_end = len(self._session.file)
            return
        name = self._session.path.pop()
        self.trailer_end = read_trailers(self._session, is_inside_image=True)
        # the path has the name of a segment again
        self._session.path.append(name)

    def _keep_tables(self, data: bytes) -> None:
        names = ("JPEGDigest", "JPEGQualityEstimate")
        if data[0] & 0xF < 4 and any(self._session.wants_costly_tag(name) for name in names):
            self._tables[data[0] & 0xF] = data

    def finish(self, *, is_complete: bool) -> None:
        if self._session.verbose is not None and self.hashed_size:
            size = f"{self.hashed_size} bytes of JPEG image data"
            indent = _segment_indent(self._session.verbose)
            self._session.verbose.say(f"{indent}(ImageDataHash: {size})")
        if self._pending.jumbf:
            self._session.warn("Invalid JUMBF size or missing JUMBF chunk")
        if self._tables:
            add_jpeg_digest(self._session, self._tables, self._sampling)
        if self._pending.icc_count is not None:
            self._session.warn("Incomplete ICC_Profile record", 1)
        if self._pending.flir_count is not None:
            self._session.warn("Incomplete FLIR record", 1)
        if self._session.fields.pop("PreviewError", None):
            self._session.warn("Error reading PreviewImage", 1)
        if not is_complete:
            self._session.warn("JPEG format error")

    # --- helpers --------------------------------------------------------------------

    def _add(self, name: str, data: bytes, *, is_binary: bool = False) -> None:
        text = data.decode("latin-1")
        self._session.add_extra_tag(name, ScalarReferenceValue(text) if is_binary else text)

    def _directory(
        self,
        segment: Segment,
        table_name: str,
        start: int = 0,
        *,
        name: str = "",
        order: ByteOrder | None = None,
        reader: str = "",
        data: bytes | None = None,
        base: int | None = None,
    ) -> bool:
        """Read a segment with a table. Offsets count from ``base`` in it, or from the file."""
        content = segment.data if data is None else data
        if order is not None:
            self._session.byte_order = order
        directory = Directory(
            data=content,
            start=start,
            length=len(content) - start,
            data_position=segment.position if base is None else -base,
            base=0 if base is None else segment.position + base,
            name=name,
            parent=segment.name,
        )
        return process_directory(self._session, directory, tag_table(_PREFIX + table_name), reader)

    def _tiff(
        self, segment: Segment, table_name: str, start: int, *, multiple: bool = False
    ) -> None:
        """Read a TIFF structure that starts at ``start``."""
        directory = Directory(
            data=segment.data,
            start=start,
            length=len(segment.data) - start,
            data_position=-start,
            base=segment.position + start,
            parent=segment.name,
            follows_links=True if multiple else None,
        )
        process_tiff(self._session, directory, tag_table(_PREFIX + table_name))
        self._keep_byte_order(segment.data[start : start + 2])

    def _keep_byte_order(self, mark: bytes) -> None:
        """Read the segments after a TIFF structure in its order, unless they have their own."""
        if mark in {b"II", b"MM"}:
            self._session.byte_order = "II" if mark == b"II" else "MM"

    def _segment_tag(self, segment: Segment, tag_id: str, data: bytes) -> None:
        """Read a segment by its entry in the table of JPEG segments."""
        handle_tag(
            self._session,
            tag_table(f"{_PREFIX}JPEG::Main"),
            tag_id,
            data.decode("latin-1"),
        )

    def _read_flashpix(self, segment: Segment, following: Segment | None) -> None:
        if self._session.fast_level > 1:
            self._kind = None
            return
        self._kind = "FPXR"
        is_last = following is None or not (
            following.marker == segment.marker and following.data.startswith(b"FPXR\0")
        )
        with self._session.directory("FlashPix"):
            self._streams.read(segment.data, is_last=is_last)

    def _read_codestream_size(self, segment: Segment) -> None:
        if not self._has_size:
            self._has_size = True
            for name, start in (("ImageWidth", 2), ("ImageHeight", 6)):
                number = segment.data[start : start + 4]
                if len(number) == 4:
                    self._session.add_extra_tag(name, int.from_bytes(number))
                elif self._session.verbose is not None:
                    # only its name is printed, as it has no value
                    self._session.verbose.value(name, None)
        if self._session.unknown_level or self._session.validation is not None:
            self._session.warn(f"Unknown {segment.name} segment", 1)

    def _read_codestream_comment(self, data: bytes) -> None:
        if len(data) <= 2:
            return
        text, kind = data[2:].decode("latin-1"), int.from_bytes(data[:2])
        if kind in {0, _COMMENT_EXTENSION}:
            self._add("Comment", data[2:], is_binary=True)
        else:
            comment = decode_text(text, "Latin", "MM") if kind == _LATIN_COMMENT else text
            self._session.add_extra_tag("Comment", comment)

    # --- segments -------------------------------------------------------------------

    def _read_frame(self, segment: Segment) -> None:
        data = segment.data
        if len(data) < 6 or self._has_size:
            return
        self._has_size = True
        precision, height, width, components = struct.unpack_from(">BHHB", data)
        table = tag_table(f"{_PREFIX}JPEG::SOF")
        values: list[tuple[str, int | str]] = [
            ("ImageWidth", width),
            ("ImageHeight", height),
            ("EncodingProcess", segment.marker - 0xC0),
            ("BitsPerSample", precision),
            ("ColorComponents", components),
        ]
        if components == 3 and len(data) >= 15:
            factors = [data[7 + 3 * index] for index in range(3)]
            self._sampling = bytes(factors).hex()
            horizontal, vertical = [f >> 4 for f in factors], [f & 0xF for f in factors]
            if min(horizontal) and min(vertical):
                ratios = (max(horizontal) / min(horizontal), max(vertical) / min(vertical))
                values.append(("YCbCrSubSampling", " ".join(f"{r:.15g}" for r in ratios)))
        for name, value in values:
            handle_tag(self._session, table, name, value)

    def _read_application_data(self, segment: Segment, following: Segment | None) -> None:
        data, same = segment.data, following is not None and following.marker == segment.marker
        next_data = following.data if following is not None and same else b""
        self._kind = ""
        match segment.marker - 0xE0:
            case 0:
                self._read_app0(segment)
            case 1:
                self._read_app1(segment, next_data)
            case 2:
                self._read_app2(segment, following)
            case 3:
                self._read_app3(segment, continues=same)
            case 4:
                self._read_app4(segment, following)
            case 5:
                self._read_app5(segment)
            case 6:
                self._read_app6(segment)
            case 7:
                self._read_app7(segment)
            case 8:
                self._read_app8(segment)
            case 9:
                self._read_app9(segment)
            case 10:
                if data.startswith(b"UNICODE\0"):
                    self._kind = "PhotoStudio"
                    text = decode_text(data[8:].decode("latin-1"), "UTF16", "MM")
                    self._session.add_extra_tag("Comment", text)
                elif re.match(rb"AROT\0\0.{4}", data, _FLAGS):
                    self._kind = "AROT"
                    self._segment_tag(segment, "APP10", data)
            case 11:
                self._read_app11(segment, next_data)
            case 12:
                if data.startswith(b"Ducky"):
                    self._kind = "Ducky"
                    self._directory(segment, "APP12::Ducky", 5)
                elif self._directory(segment, "APP12::PictureInfo"):
                    self._kind = "Picture Info"
            case 13:
                self._read_app13(segment, next_data)
            case 14:
                if data.startswith(b"Adobe"):
                    self._kind = "Adobe"
                    # it is only extracted if somebody asks for it, or copies tags
                    if self._session.is_requested("Adobe"):
                        self._add("Adobe", data, is_binary=True)
                    self._directory(segment, "JPEG::Adobe", 5, order="MM")
            case 15:
                if len(data) == 4 and (match := re.match(rb"Q\s*(\d+)", data)):
                    self._kind = "GraphicConverter"
                    table = tag_table(f"{_PREFIX}JPEG::GraphConv")
                    handle_tag(self._session, table, "Q", match[1].decode())
        # a preview goes on in APP2, or from APP3 to APP5
        next_marker = {0xE2: 0xE2, 0xE3: 0xE4, 0xE4: 0xE5}.get(segment.marker)
        continues = following is not None and following.marker == next_marker
        if self._pending.preview and not continues:
            self._add("PreviewImage", self._pending.preview)
            self._pending.preview = b""
        shows_unknown = self._session.unknown_level or self._session.validation is not None
        if self._kind == "" and shows_unknown:
            name = re.match(rb"([\x20-\x7e]{1,20})\0", data)
            shown = f" '{name[1].decode()}'" if name is not None else ""
            self._session.warn(f"Unknown {segment.name}{shown} segment", 1)

    def _read_app0(self, segment: Segment) -> None:
        data = segment.data
        if data.startswith(b"JFIF\0"):
            self._kind = "JFIF"
            self._directory(segment, "JFIF::Main", 5, order="MM")
        elif match := re.match(rb"JFXX\0([\x10\x11\x13])", data):
            self._kind = "JFXX"
            table = tag_table(f"{_PREFIX}JFIF::Extension")
            info = self._session.choose(table, str(match[1][0]))
            if isinstance(info, TagInfo):
                self._session.found(info, data[6:].decode("latin-1"))
        elif re.match(rb"(II|MM).{4}HEAPJPGM", data, _FLAGS):
            if self._session.fast_level > 1:
                self._kind = None
                return
            self._kind = "CIFF"
            group = self._session.group1
            self._session.set_group1("CIFF")
            self._session.path.append("CIFF")
            read_crw(self._session, data)
            self._session.path.pop()
            self._session.set_group1(group)
        elif data.startswith((b"AVI1", b"Ocad")):
            self._kind = data[:4].decode()
            self._directory(segment, f"JPEG::{data[:4].decode()}", 4, order="MM")

    def _read_app1(self, segment: Segment, next_data: bytes) -> None:
        session, data = self._session, segment.data
        if match := re.match(rb"(.{0,4})Exif\0.", data, _FLAGS | re.IGNORECASE):
            self._kind = None
            self._read_exif(segment, len(match[1]), next_data)
        elif data.startswith(_EXTENDED_XMP_HEADER):
            self._kind = "Extended XMP"
            self._keep_extended_xmp(data)
        elif data.startswith(b"QVCI\0"):
            self._kind = "QVCI"
            self._directory(segment, "Casio::QVCI")
        elif data.startswith(b"FLIR\0") and len(data) >= 8:
            self._kind = "FLIR"
            self._read_flir_chunk(segment)
        elif re.match(rb"PARROT\0(II\x2a\0|MM\0\x2a)", data):
            self._kind = "Parrot"
            self._segment_tag(segment, "APP1", data)
        elif data.startswith((b"http", b"XMP\0")) or re.search(rb"<(exif:|\?xpacket)", data):
            self._kind = "XMP"
            start = len(_XMP_HEADER) if data.startswith(_XMP_HEADER) else 0
            name = "XMP" if start else "XML"
            is_read = self._directory(segment, "XMP::Main", start, name=name)
            if is_read and not start:
                session.warn("Non-standard header for APP1 XMP segment")
            elif not is_read:
                self._warn_of_ignored(segment)
        else:
            self._warn_of_ignored(segment)

    def _warn_of_ignored(self, segment: Segment) -> None:
        if self._session.verbose is not None:
            size = f"segment length {len(segment.data)}"
            self._session.warn(f"Ignored APP1 {size} (unknown header)")

    def _read_exif(self, segment: Segment, garbage: int, next_data: bytes) -> None:
        session, pending, header = self._session, self._pending, 6 + garbage
        if garbage:
            session.warn("Unknown garbage at start of EXIF segment", 1)
        elif not segment.data.startswith(b"Exif\0"):
            session.warn("Incorrect EXIF segment identifier", 1)
        data, position = segment.data, segment.position
        if self.page is not None:
            self.page.show_headers(position, len(data), "APP1", "Exif", header)
            if pending.exif:
                pending.exif_gaps.append(self.page.gap_before(position + header, header))
        if pending.exif:
            pending.exif += data[header:]
            data, position = pending.exif, pending.exif_position
        if re.match(rb"Exif\0\0(?!(MM\0\x2a|II\x2a\0))", next_data):
            if not pending.exif:
                pending.exif, pending.exif_position = data, position
                session.warn("File contains multi-segment EXIF", 1)
                if session.page is not None:
                    session.page.has_split_exif = True
            return
        gaps, pending.exif, pending.exif_gaps = pending.exif_gaps, b"", []
        directory = Directory(
            data=data,
            start=header,
            length=len(data) - header,
            data_position=-header,
            base=position + header,
            parent=segment.name,
        )
        if session.page is None or not gaps:
            is_read = process_tiff(session, directory, tag_table(f"{_PREFIX}Exif::Main"))
        else:
            with session.page.without(gaps):
                is_read = process_tiff(session, directory, tag_table(f"{_PREFIX}Exif::Main"))
        if not is_read:
            session.warn("Malformed APP1 EXIF segment")
        if session.text("Make") == "vivo":
            self._read_vivo_data(data, position)
        self._look_for_preview()
        self._keep_byte_order(data[header : header + 2])

    def _look_for_preview(self) -> None:
        """Look after the image for a preview that was asked for, if EXIF tells that it is there."""
        session = self._session
        names = ("PreviewImageStart", "PreviewImageLength")
        values = [session.value_of(name) for name in names]
        texts = ["" if value is None else perl_string(value) for value in values]
        if texts[0] in {"", "0"} or (texts[1] in {"", "0"} and session.text("PreviewError")):
            texts = [session.text(name) for name in names]
        if not all(re.fullmatch(r"[+-]?\d+", text, re.ASCII) for text in texts):
            return
        start, length = map(int, texts)
        end_of_exif = session.exif_position + len(session.exif_block or b"")
        if start and length and start + length > end_of_exif and session.wants_data("PreviewImage"):
            session.fields |= {"PreviewImageStart": start, "PreviewImageLength": length}
            self.wants_trailer = True

    def _read_vivo_data(self, data: bytes, position: int) -> None:
        """Some cameras of vivo have a text somewhere in EXIF, and others in a tag."""
        session = self._session
        comment = session.tags.get("UserComment")
        if comment is not None and perl_string(comment.raw).startswith("filter:"):
            return
        if (match := _VIVO_DATA.search(data)) is None:
            return
        if session.page is not None:
            size, flags = len(match[0]), DumpFlag.SHORT
            session.page.show(position + match.start(), size, "[Vivo HiddenData]", flags=flags)
        table = tag_table(f"{_PREFIX}Trailer::Vivo")
        handle_tag(session, table, "HiddenData", match[1].decode("latin-1"))

    def _keep_extended_xmp(self, data: bytes) -> None:
        if len(data) <= 75:
            self._tip = "Invalid extended XMP segment"
            self._session.warn(self._tip)
            return
        guid = data[35:67].decode("latin-1")
        if not re.fullmatch(r"[A-Za-z0-9]{32}", guid):
            self._tip = "Invalid extended XMP GUID"
            self._session.warn(self._tip)
            return
        size, offset = struct.unpack_from(">II", data, 67)
        self._tip = (
            f"Full length: {size}\nChunk offset: {offset}\nChunk length: {len(data) - 75}\n"
            f"GUID: {guid}"
        )
        known_size, chunks = self._pending.extended_xmp.get(guid, (size, {}))
        if known_size != size:
            self._session.warn("Inconsistent extended XMP size")
        chunks[offset] = data[75:]
        # the last size counts
        self._pending.extended_xmp[guid] = size, chunks

    def _read_extended_xmp(self) -> None:
        session = self._session
        standard = session.tags.get("HasExtendedXMP")
        standard_guid = "" if standard is None else standard.raw
        choice = str(session.option("ExtendedXMP") or "")
        wanted = standard_guid if choice == "1" else choice
        for guid, (size, chunks) in sorted(self._pending.extended_xmp.items()):
            parts, offset = [], 0
            while offset < size and offset in chunks and chunks[offset]:
                parts.append(chunks[offset])
                offset += len(chunks[offset])
            if offset != size:
                session.warn(f"Incomplete extended XMP (GUID {guid})")
                continue
            kind = "" if guid == standard_guid else "non-"
            if wanted not in {guid, "2"}:
                session.warn(f"Ignored {kind}standard extended XMP (GUID {guid})")
            else:
                data = b"".join(parts)
                directory = Directory(
                    data=data,
                    length=len(data),
                    parent="APP1",
                    name="XMP",
                    may_repeat=True,
                    is_extended=True,
                )
                # ExifTool reads it with the segment before this one
                session.path[-1] = "APP1"
                process_directory(session, directory, tag_table(f"{_PREFIX}XMP::Main"))
                if kind:
                    session.warn(f"Reading {kind}standard extended XMP (GUID {guid})")

    def _read_app2(self, segment: Segment, following: Segment | None) -> None:
        session, data = self._session, segment.data
        if data.startswith(b"ICC_PROFILE\0") and len(data) >= 14:
            self._kind = "ICC_Profile"
            self._read_icc_chunk(segment)
        elif data.startswith(b"FPXR\0"):
            self._read_flashpix(segment, following)
        elif data.startswith(b"MPF\0"):
            self._kind = None
            if self.page is not None:
                self.page.show_headers(segment.position, len(data), "APP2", "MPF", 4)
            self._tiff(segment, "MPF::Main", 4, multiple=True)
        elif re.match(rb"....IJPEG\0", data, _FLAGS):
            self._kind, self._is_infiray = "InfiRay Version", True
            session.fields["HasIJPEG"] = 1
            self._directory(segment, "InfiRay::Version", order="II")
        elif match := re.match(rb"(|QVGA\0|BGTH)\xff\xd8\xff[\xdb\xe0\xe1]", data):
            self._kind = "Preview Image"
            self._pending.preview = data[len(match[1]) :]
        elif data.startswith(b"XMTH"):
            self._read_xiaomi_preview(data)
        elif data.startswith(b"urn:"):
            self._kind = "URN"
            self._segment_tag(segment, "APP2", data)
        elif self._pending.preview:
            self._kind = "Preview Image"
            self._pending.preview += data

    def _read_xiaomi_preview(self, data: bytes) -> None:
        """Collect the parts of a preview that is in segments of HEIC images."""
        pending, self._kind = self._pending, "Xiaomi Preview"
        if pending.parts:
            pending.parts.append(data[4:])
        elif re.match(rb"XMTH.{5}\xff\xd8\xff\xe1", data, _FLAGS):
            pending.parts = [data[9:]]
            pending.parts_size, pending.parts_total = struct.unpack_from(">IB", data, 4)
        else:
            self._kind = "Xiaomi Junk"
            return
        count = len(pending.parts)
        self._tip = f"Segment {count} of {pending.parts_total}\nTotal Size: {pending.parts_size}"
        if count == pending.parts_total:
            preview, pending.parts = b"".join(pending.parts), []
            if len(preview) == pending.parts_size:
                self._add("PreviewImage", preview)
            else:
                self._session.warn("Size error reding Xiaomi Preview")

    def _read_icc_chunk(self, segment: Segment) -> None:
        session, pending, data = self._session, self._pending, segment.data
        number, total = data[12], data[13]
        self._show_chunk("ICC_Profile", number, total)
        if pending.icc_total is None:
            pending.icc_total, pending.icc_count = total, 0
            if not total:
                session.warn("ICC_Profile chunk count is zero")
        elif total != pending.icc_total:
            pending.icc_count = None
        if pending.icc_count is None:
            session.warn("Invalid or extraneous ICC_Profile chunk(s)")
            return
        if number in pending.icc_chunks:
            session.warn("Duplicate ICC_Profile chunk number(s)")
        pending.icc_chunks[number] = pending.icc_chunks.get(number, b"") + data[14:]
        pending.icc_count += 1
        if pending.icc_count >= pending.icc_total:
            profile = b"".join(pending.icc_chunks[key] for key in sorted(pending.icc_chunks))
            directory = Directory(
                data=profile,
                length=len(profile),
                data_position=segment.position + 14,
                parent=segment.name,
            )
            process_directory(session, directory, tag_table(f"{_PREFIX}ICC_Profile::Main"))
            pending.icc_chunks, pending.icc_count = {}, None

    def _read_flir_chunk(self, segment: Segment) -> None:
        session, pending, data = self._session, self._pending, segment.data
        number, total = data[6], data[7] + 1
        self._show_chunk("FLIR", number + 1, total)
        if pending.flir_total is None:
            pending.flir_total, pending.flir_count = total, 0
        elif total != pending.flir_total:
            pending.flir_count = None
        if pending.flir_count is None:
            session.warn("Invalid or extraneous FLIR chunk(s)")
            return
        if number in pending.flir_chunks:
            session.warn("Duplicate FLIR chunk number(s)")
        pending.flir_chunks[number] = pending.flir_chunks.get(number, b"") + data[8:]
        pending.flir_count += 1
        if pending.flir_count >= pending.flir_total:
            block = b"".join(pending.flir_chunks[key] for key in sorted(pending.flir_chunks))
            directory = Directory(
                data=block, length=len(block), name="FLIR", parent=segment.name, may_repeat=True
            )
            process_directory(session, directory, tag_table(f"{_PREFIX}FLIR::FFF"))
            pending.flir_chunks, pending.flir_count = {}, None

    def _read_app3(self, segment: Segment, *, continues: bool) -> None:
        data, pending = segment.data, self._pending
        if re.match(rb"(Meta|META|Exif)\0\0", data):
            self._kind = None
            if self.page is not None:
                self.page.show_short_header(segment.position, len(data), "APP3 Meta header")
            self._tiff(segment, "Kodak::Meta", 6)
        elif data.startswith(b"Stim\0"):
            self._kind = None
            if self.page is not None:
                self.page.show_headers(segment.position, len(data), "APP3", "Stim", 5)
            self._tiff(segment, "Stim::Main", 6)
        elif data.startswith(b"_JPSJPS_"):
            self._kind = "JPS"
            self._session.override_file_type("JPS")
            self._directory(segment, "JPEG::JPS", order="MM")
        elif self._is_infiray or self._session.text("Make") == "DJI":
            self._kind = "InfiRay ImagingData" if self._is_infiray else "DJI ThermalData"
            pending.thermal += data
            if not continues:
                self._segment_tag(segment, "APP3", pending.thermal)
                pending.thermal = b""
        elif data.startswith(b"\xff\xd8\xff\xdb"):
            self._kind = "PreviewImage"
            pending.preview = data

    def _read_app4(self, segment: Segment, following: Segment | None) -> None:
        data, make = segment.data, self._session.text("Make")
        if data.startswith(b"SCALADO\0") and len(data) >= 16:
            self._kind = "SCALADO"
            number, index, length = struct.unpack_from(">HHI", data, 8)
            self._pending.scalado += data[16:]
            if index == number - 1:
                if length != len(self._pending.scalado):
                    self._session.warn("Possibly corrupted APP4 SCALADO data", 1)
                self._directory(segment, "Scalado::Main", data=self._pending.scalado)
                self._pending.scalado = b""
        elif data.startswith(b"Qualcomm Dual Camera Attributes"):
            self._kind = "Qualcomm Dual Camera"
            self._directory(segment, "Qualcomm::DualCamera", 31, name=self._kind)
        elif data.startswith(b"FPXR\0"):
            self._read_flashpix(segment, following)
        elif make == "DJI" and data.startswith(b"\xaa\x55\x12\x06"):
            self._kind = "DJI ThermalParams"
            self._directory(segment, "DJI::ThermalParams", base=0)
        elif make == "DJI" and (match := re.match(rb"(.{32})?.{32}\x2c\x01\x20\0", data, _FLAGS)):
            self._kind, start = "DJI ThermalParams2", 32 if match[1] else 0
            self._directory(segment, "DJI::ThermalParams2", start, base=0)
        elif make == "DJI" and re.match(rb".{32}\xaa\x55\x38\0", data, _FLAGS):
            self._kind = "DJI ThermalParams3"
            self._directory(segment, "DJI::ThermalParams3", 32, base=0)
        elif self._is_infiray and len(data) >= 120:
            self._kind = "InfiRay Factory"
            self._directory(segment, "InfiRay::Factory", order="II")
        elif self._pending.preview:
            self._kind = "PreviewImage"
            self._pending.preview += data

    def _read_app5(self, segment: Segment) -> None:
        data = segment.data
        if data.startswith(b"RMETA\0"):
            self._kind = "Ricoh RMETA"
            self._directory(segment, "Ricoh::RMETA", 6, base=6)
        elif data.startswith(b"ssuniqueid\0"):
            table = tag_table(f"{_PREFIX}Samsung::APP5")
            handle_tag(self._session, table, "ssuniqueid", data[11:].decode("latin-1"))
        elif self._session.text("Make") == "DJI":
            self._kind = "DJI ThermalCal"
            self._segment_tag(segment, "APP5", data)
        elif self._is_infiray and len(data) >= 38:
            self._kind = "InfiRay Picture"
            self._directory(segment, "InfiRay::Picture", order="II")
        elif self._pending.preview:
            self._kind = "PreviewImage"
            self._pending.preview += data

    def _read_app6(self, segment: Segment) -> None:
        data = segment.data
        if data.startswith(b"EPPIM\0"):
            self._kind = None
            if self.page is not None:
                self.page.show_short_header(segment.position, len(data), "APP6 EPPIM header")
            self._tiff(segment, "JPEG::EPPIM", 6)
        elif data.startswith(b"NITF\0"):
            self._kind = "NITF"
            self._directory(segment, "JPEG::NITF", 5, order="MM")
        elif data.startswith(b"TDHD\x01\0\0\0") and len(data) > 12:
            self._kind = "TDHD"
            self._directory(segment, "HP::TDHD", 12)
        elif data.startswith(b"GoPro\0"):
            self._kind = "GoPro"
            self._directory(segment, "GoPro::GPMF", 6)
        elif re.match(rb"DTAT\0\0.\{", data, _FLAGS):
            self._kind = "DJI_DTAT"
            self._segment_tag(segment, "APP6", data)
        elif self._is_infiray and len(data) >= 129:
            self._kind = "InfiRay MixMode"
            self._directory(segment, "InfiRay::MixMode", order="II")

    def _read_app7(self, segment: Segment) -> None:
        session, data = self._session, segment.data
        if match := re.match(rb"(PENTAX |RICOH)\0(II|MM)", data):
            start = len(match[1]) + 3
            session.byte_order = "II" if match[2] == b"II" else "MM"
            self._kind = None
            if self.page is not None:
                self.page.show_headers(segment.position, len(data), "APP7", "Pentax", start)
            self._directory(segment, "Pentax::Main", start, name="Pentax APP7", base=0)
        elif match := re.match(rb"HUAWEI\0\0(II|MM)", data):
            session.byte_order = "II" if match[1] == b"II" else "MM"
            self._kind = None
            if self.page is not None:
                self.page.show_headers(segment.position, len(data), "APP7", "Huawei", 16)
            session.group0, group = "APP7", session.group1
            session.set_group1("Huawei")
            directory = Directory(
                data=data,
                start=16,
                length=len(data) - 16,
                data_position=-8,
                base=segment.position + 8,
                name="Huawei APP7",
                parent=segment.name,
            )
            process_directory(session, directory, tag_table(f"{_PREFIX}Unknown::Main"))
            session.group0 = ""
            session.set_group1(group)
        elif data.startswith(b"DJI-DBG\0"):
            self._kind = "DJI Info"
            session.group0 = "APP7"
            self._directory(segment, "DJI::Info", 8, base=0)
            session.group0 = ""
        elif data.startswith(b"\x1aQualcomm Camera Attributes"):
            self._kind = "Qualcomm"
            self._directory(segment, "Qualcomm::Main", 27, name="Qualcomm")
        elif self._is_infiray and len(data) >= 32:
            self._kind = "InfiRay OpMode"
            self._directory(segment, "InfiRay::OpMode", order="II")

    def _read_app8(self, segment: Segment) -> None:
        data = segment.data
        if data.startswith(b"SPIFF\0") and len(data) == 32:
            self._kind = "SPIFF"
            self._directory(segment, "JPEG::SPIFF", 6)
        elif self._is_infiray and len(data) >= 32:
            self._kind = "InfiRay Isothermal"
            self._directory(segment, "InfiRay::Isothermal", order="II")
        elif data.startswith(b"SEAL\0"):
            self._kind = "SEAL"
            self._directory(segment, "XMP::SEAL", 5)

    def _read_app9(self, segment: Segment) -> None:
        data = segment.data
        if data.startswith(b"Media Jukebox\0") and len(data) > 22:
            self._kind = "MediaJukebox"
            reader = f"{_PREFIX}XMP::ProcessXMP"
            self._directory(segment, "JPEG::MediaJukebox", 22, name="MediaJukebox", reader=reader)
        elif self._is_infiray and len(data) >= 768:
            self._kind = "InfiRay Sensor"
            self._directory(segment, "InfiRay::Sensor", order="II")
        elif data.startswith(b"SEAL\0"):
            self._kind = "SEAL"
            self._directory(segment, "XMP::SEAL", 5)

    def _read_app11(self, segment: Segment, next_data: bytes) -> None:
        data, pending = segment.data, self._pending
        if data.startswith(b"HDR_RI "):
            self._kind = "JPEG-HDR"
            if pending.hdr:
                _header, separator, rest = data.partition(b"~\0")
                if separator:
                    pending.hdr += rest
                else:
                    self._session.warn("Invalid format for JPEG-HDR extended segment")
            else:
                pending.hdr = data
            if not next_data.startswith(b"HDR_RI "):
                self._directory(segment, "JPEG::HDR", data=pending.hdr)
                pending.hdr = b""
        elif data.startswith(b"JP") and len(data) >= 16:
            self._kind = "JUMBF"
            self._read_jumbf(segment)

    def _read_jumbf(self, segment: Segment) -> None:
        session, data = self._session, segment.data
        number, length, kind = struct.unpack_from(">II4s", data, 4)
        if kind == b"bmuj":
            session.warn("Wrong byte order in C2PA APP11 JUMBF header")
            kind, length = b"jumb", int.from_bytes(data[8:12], "little")
        header = 8
        if length == 1 and len(data) >= 24:
            header, length = 16, int.from_bytes(data[16:24])
        chunks = self._pending.jumbf.setdefault(kind, {})
        if length < header:
            session.warn("Invalid JUMBF segment")
            return
        if chunks.get(number):
            session.warn("Duplicate JUMBF sequence number")
            return
        if number > _LAST_JUMBF_CHUNK:
            session.warn("Invalid JUMBF sequence number")
            return
        if not number:
            session.warn("Incorrect JUMBF sequence numbering (should start from 1, not 0)")
        chunks[number] = data[8 + header :]
        is_complete = len(chunks.keys() | {0}) == max(chunks) + 1
        if not is_complete or header + sum(map(len, chunks.values())) != length:
            return
        first = int.from_bytes(data[8:12], "little" if data[12:16] == b"bmuj" else "big")
        block = first.to_bytes(4) + kind + data[16 : 8 + header]
        block += b"".join(chunks[key] for key in sorted(chunks))
        directory = Directory(data=block, length=len(block), name="JUMBF", parent=segment.name)
        directory.data_position = segment.position + 8
        directory.may_repeat = True
        session.byte_order = "MM"
        process_directory(session, directory, tag_table(f"{_PREFIX}Jpeg2000::Main"))
        del self._pending.jumbf[kind]

    def _read_app13(self, segment: Segment, next_data: bytes) -> None:
        data, pending = segment.data, self._pending
        is_old = data.startswith(_OLD_PHOTOSHOP_HEADER)
        if data.startswith(_PHOTOSHOP_HEADER) or is_old:
            self._kind = "Photoshop"
            pending.photoshop += data[len(_PHOTOSHOP_HEADER) :] if pending.photoshop else data
            if not next_data.startswith(_PHOTOSHOP_HEADER):
                block, pending.photoshop = pending.photoshop, b""
                self._directory(segment, "Photoshop::Main", 27 if is_old else 14, data=block)
        elif data.startswith(b"Adobe_CM"):
            self._kind = "Adobe_CM"
            self._directory(segment, "JPEG::AdobeCM", 8, order="MM")
