"""Read what is special about JPEG XL files: the image size, and JPEG reconstruction data.

A file with a "jbrd" box was made from a JPEG image, which can be restored from it. Its main EXIF
and XMP are in boxes of their own. All other segments and the trailer are in the "jbrd" box. As
ExifTool does, this puts the metadata back into a JPEG image without a picture, and reads that.

Source: ../exiftool/lib/Image/ExifTool/JXL.pm.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Callable
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.brotli_data import LARGEST
lazy from exifmodern.table_engine.brotli_data import uncompressed as content_of_stream
lazy from exifmodern.table_engine.directories import Directory, handle_tag
lazy from exifmodern.table_engine.jpeg import MARKER_NAMES, read_jpeg_data
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable, tag_table
lazy from exifmodern.table_engine.values import FileData
lazy from exifmodern.table_engine.verbose import VerboseOutput

# the boxes that have the main EXIF and XMP, in the order in which they go into the JPEG image
METADATA_BOXES = {"Exif": "EXIF", "xml ": "XMP"}
COMPRESSED_BOX = "brob"
IMAGE_BOX, PARTIAL_IMAGE_BOX = "jxlc", "jxlp"
# this kind of segment is in the "jbrd" box as it is. Others are 1 for ICC, 2 for EXIF, 3 for XMP
OTHER_SEGMENT, ICC_SEGMENT = 0, 1
XMP_HEADER = b"http://ns.adobe.com/xap/1.0/\0"
JPEG_START = b"\xff\xd8"
# a scan without content, which is needed to look for a trailer, and the end of the image
_JPEG_END = bytes.fromhex("ffda000c03010002110311003f00b3001fffd9")
_MAX_SEGMENT = 0xFFFF
# with room for the length and the header of a segment
_MAX_METADATA = 65533
_EXTENDED = {
    "Exif": re.compile(rb"\xff\xe1..Exif\0\0", re.DOTALL),
    "xml ": re.compile(rb"\xff\xe1..http://ns.adobe.com/xmp/extension/\0", re.DOTALL),
}

# --- numbers of any number of bits ----------------------------------------------------------

type _Choice = tuple[int, int]
# Four sizes with what is added to the number: two bits in front of a number tell its size.
APPLICATION_KINDS: tuple[_Choice, ...] = ((0, 0), (0, 1), (1, 2), (2, 4))
TAIL_SIZES: tuple[_Choice, ...] = ((0, 0), (8, 1), (16, 257), (22, 65793))
_TABLE_COUNTS: tuple[_Choice, ...] = ((0, 4), (3, 2), (4, 10), (6, 26))
_CODE_COUNTS: tuple[_Choice, ...] = ((0, 0), (0, 1), (3, 2), (8, 0))
_CODE_VALUES: tuple[_Choice, ...] = ((2, 0), (2, 4), (4, 8), (8, 1))
_LAST_PASSES: tuple[_Choice, ...] = ((0, 0), (0, 1), (0, 2), (3, 3))
_BLOCK_COUNTS: tuple[_Choice, ...] = ((0, 0), (2, 1), (4, 4), (16, 20))
_BLOCK_STEPS: tuple[_Choice, ...] = ((0, 0), (3, 1), (5, 9), (28, 41))
_RUN_LENGTHS: tuple[_Choice, ...] = ((0, 1), (2, 2), (4, 5), (8, 20))
# of uncompressed data in a Brotli stream. The last one means that there is none.
_PIECE_LENGTHS: tuple[_Choice, ...] = ((16, 0), (20, 0), (24, 0), (0, -1))


class BitReader:
    """Reads numbers that begin with their lowest bit. All are 0 after the end of the data."""

    __slots__ = ("data", "is_past_end", "position")

    def __init__(self, data: bytes, position: int = 0) -> None:
        self.data = data
        self.position = position
        self.is_past_end = False

    def number(self, size: int) -> int:
        """Source: sub GetBits."""
        if not size:
            return 0
        start, shift = divmod(self.position, 8)
        end = (self.position + size + 7) // 8
        self.position += size
        if end > len(self.data):
            self.is_past_end = True
            return 0
        return int.from_bytes(self.data[start:end], "little") >> shift & (1 << size) - 1

    def skip(self, size: int) -> None:
        self.position += size

    def choice(self, choices: tuple[_Choice, ...]) -> int:
        """Source: sub GetSel4."""
        size, added = choices[self.number(2)]
        return self.number(size) + added

    @property
    def next_byte(self) -> int:
        return (self.position + 7) // 8


# --- the image ------------------------------------------------------------------------------

_CODESTREAM = re.compile(rb"(\0\0\0\0)?\xff\x0a")
_SIZE_BITS = (9, 13, 18, 30)
_RATIOS = ((1, 1), (12, 10), (4, 3), (3, 2), (16, 9), (5, 4), (2, 1))
_SEARCHED, _SHORT = 64, 18


def process_codestream(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read the start of the image in a box. Source: sub ProcessJXLCodestream."""
    read_codestream(session, directory.data, table)
    return True


def read_codestream(session: Session, data: bytes, table: TagTable | None = None) -> bool:
    """Read the size of the image and its orientation. Return ``False`` if it is no image."""
    if not _CODESTREAM.match(data):
        return False
    if session.fields.get("ProcessedJXLCodestream"):
        # this is another part of the image
        return True
    session.fields["ProcessedJXLCodestream"] = 1
    if session.verbose is not None:
        session.verbose.directory("JXLCodestream")
    if len(data) < _SHORT:
        data += bytes(_SHORT)
    bits = BitReader(data[:_SEARCHED].removeprefix(bytes(4)), 16)
    is_small = bits.number(1)

    def side() -> int:
        return (bits.number(5) + 1) * 8 if is_small else bits.number(_SIZE_BITS[bits.number(2)]) + 1

    height = side()
    if ratio := bits.number(3):
        numerator, denominator = _RATIOS[ratio - 1]
        width = height * numerator // denominator
    else:
        width = side()
    has_orientation = not bits.number(1) and bits.number(1)
    table = table or tag_table("Image::ExifTool::JXL::Main")
    handle_tag(session, table, "ImageWidth", width)
    handle_tag(session, table, "ImageHeight", height)
    handle_tag(session, table, "Orientation", bits.number(3) + 1 if has_orientation else 1)
    return True


# --- reconstruction data --------------------------------------------------------------------


@dataclass(slots=True)
class StoredSegment:
    """A segment with metadata of the JPEG image. ``kind`` is ``None`` for a comment."""

    kind: int | None
    # where it is in the data of all segments, and its length without the byte 0xff
    position: int
    length: int
    data: bytes = b""
    is_used: bool = False


@dataclass(slots=True)
class MetadataBox:
    """The box for the main EXIF or XMP. It has no ``data`` after that went into the image."""

    tag: str
    data: bytes | None


@dataclass(slots=True)
class Reconstruction:
    """What is known of the JPEG image before the box with the picture."""

    # all of the "jbrd" box, and positions of bits in it: the end of the lengths of comments, the
    # start and the end of the length of the trailer, and the end of all
    data: bytes = b""
    bit_positions: tuple[int, int, int, int] = (0, 0, 0, 0)
    is_grey: int = 0
    markers: list[int] = field(default_factory=list)
    segments: list[StoredSegment] = field(default_factory=list)
    # data between the markers, and after the end of the image
    between: bytes = b""
    trailer: bytes | None = None
    boxes: dict[str, MetadataBox] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Payload:
    """The sizes of the compressed data in a "jbrd" box."""

    # where the compressed data starts in the box
    start: int
    # of all data when it is not compressed, and of its last parts
    size: int
    between: int
    trailer: int
    is_damaged: bool


def is_reconstructed(session: Session, file: FileData) -> bool:
    """Whether a "jbrd" box comes before the image. Source: sub ProcessJXL."""
    position, has_data = 0, False
    while len(header := file[position : position + 8]) == 8:
        size, tag = int.from_bytes(header[:4]) - 8, header[4:].decode("latin-1")
        position += 8
        if tag == IMAGE_BOX:
            break
        if size == -7:
            wide = file[position : position + 8]
            position += 8
            if len(wide) < 8:
                break
            if int.from_bytes(wide[:4]):
                session.warn("Can't currently handle JPEG 2000 boxes > 4 GB")
                break
            size = int.from_bytes(wide[4:]) - 16
        if size < 0:
            break
        if tag == "jbrd":
            has_data = True
        elif tag == PARTIAL_IMAGE_BOX:
            first = file[position : position + 1]
            if size <= 1 or not first or is_last_part(first):
                break
        position += size
    return has_data


def is_last_part(data: bytes) -> bool:
    """Whether a "jxlp" box has the last part of the image, for which ExifTool waits."""
    return data[:1] >= b"\x80"


def parse_reconstruction(
    found: Reconstruction, data: bytes, verbose: VerboseOutput | None = None
) -> Payload:
    """Read the start of a "jbrd" box, which tells what the compressed data after it is.

    Source: sub Process_jbrd.
    """
    bits = BitReader(data)
    found.data = data
    found.is_grey = bits.number(1)
    found.markers = _markers(bits)
    if verbose is not None:
        verbose.note(f"JPEG Markers: {' '.join(map(_marker_name, found.markers))}")
    size = _read_segments(bits, found, verbose)
    comments_end = bits.position
    tables = _skip_tables(bits)
    codes = _skip_codes(bits)
    _skip_scans(bits, found.markers)
    between = sum(bits.number(16) for marker in found.markers if marker == 0xFF)
    trailer_start = bits.position
    trailer = bits.choice(TAIL_SIZES)
    trailer_end = bits.position
    if bits.number(1):
        bits.skip(bits.number(24))
    found.bit_positions = comments_end, trailer_start, trailer_end, bits.position
    size += between + trailer
    start = bits.next_byte
    if verbose is not None:
        verbose.note(f"Num quantization tables: {tables}", above=1)
        verbose.note(f"Num Huffman tables: {codes}", above=1)
        verbose.note(f"Intermarker data length: {between}", above=1)
        verbose.note(f"Tail data length: {trailer}", above=1)
        verbose.note(f"Bitstream size: {bits.position} bits ({start} bytes)", above=1)
    left = len(data) - start
    # one byte is enough for no data
    is_damaged = bits.is_past_end or left < 1 or (left == 1 and bool(size))
    return Payload(start, size, between, trailer, is_damaged)


def _markers(bits: BitReader) -> list[int]:
    markers = [0xC0 + bits.number(6)]
    # ExifTool never stops if there is no end
    while markers[-1] != 0xD9 and not bits.is_past_end:
        markers.append(0xC0 + bits.number(6))
    return markers


def _marker_name(marker: int) -> str:
    if name := MARKER_NAMES.get(marker):
        return name
    if marker == 0xFF:
        return "0xff"
    return f"APP{marker & 0xF}" if marker & 0xF0 == 0xE0 else "UNK"


def _read_segments(bits: BitReader, found: Reconstruction, verbose: VerboseOutput | None) -> int:
    """Read where the segments with metadata are. Return the length of those that are here."""
    size, found.segments = 0, []
    names = {OTHER_SEGMENT: "APP", ICC_SEGMENT: "ICC", 2: "EXIF", 3: "XMP"}
    for marker in found.markers:
        if marker & 0xF0 == 0xE0:
            kind = bits.choice(APPLICATION_KINDS)
            length = bits.number(16) + 1
            found.segments.append(StoredSegment(kind, size, length))
            if verbose is not None:
                place = "" if kind else f" pos={size}"
                name = names.get(kind, str(kind))
                verbose.note(f"{name} segment:{place} len={length}", above=1)
            size += 0 if kind else length
    for _comment in range(found.markers.count(0xFE)):
        length = bits.number(16) + 1
        found.segments.append(StoredSegment(None, size, length))
        if verbose is not None:
            verbose.note(f"COM segment: pos=0x{size:x} len={length}", above=1)
        size += length
    return size


def _skip_tables(bits: BitReader) -> int:
    """Skip the quantization tables and components. Return how many tables there are."""
    tables = bits.number(2) + 1
    bits.skip(4 * tables)
    match bits.number(2):
        case 3:
            components = bits.number(2) + 1
            bits.skip(8 * components)
        case 0:
            components = 1
        case _:
            components = 3
    bits.skip(2 * components)
    return tables


def _skip_codes(bits: BitReader) -> int:
    """Skip the Huffman codes. Return how many tables of them there are."""
    tables = bits.choice(_TABLE_COUNTS)
    for _table in range(tables):
        bits.skip(4)
        # there is one length more than in a JPEG file
        for _value in range(sum(bits.choice(_CODE_COUNTS) for _length in range(17))):
            bits.choice(_CODE_VALUES)
    return tables


def _skip_scans(bits: BitReader, markers: list[int]) -> None:
    scans = markers.count(0xDA)
    for _scan in range(scans):
        bits.skip(20 + 6 * (bits.number(2) + 1))
        bits.choice(_LAST_PASSES)
    if 0xDD in markers:
        bits.skip(16)
    for _scan in range(scans):
        for _reset in range(bits.choice(_BLOCK_COUNTS)):
            bits.choice(_BLOCK_STEPS)
        for _run in range(bits.choice(_BLOCK_COUNTS)):
            bits.choice(_RUN_LENGTHS)
            bits.choice(_BLOCK_STEPS)


def keep_payload(
    found: Reconstruction, payload: Payload, data: bytes, verbose: VerboseOutput | None = None
) -> None:
    """Divide the data of a "jbrd" box, which is not compressed any more, among its segments."""
    for segment in found.segments:
        if segment.kind:
            continue
        # the first byte of a marker is not stored
        segment.data = b"\xff" + data[segment.position : segment.position + segment.length]
        if verbose is not None:
            name = "COM" if segment.kind is None else "APP"
            place = f"pos=0x{segment.position:x} len={segment.length}"
            verbose.note(f"{name} data: {place}", above=1)
            verbose.dump(segment.data[1:], position=segment.position)
    parts = (("Intermarker", payload.between), ("Tail", payload.trailer))
    end = payload.size - payload.between - payload.trailer
    for name, size in parts:
        start, end = end, end + size
        if not size:
            continue
        part = data[start:end]
        if name == "Tail":
            found.trailer = part
        else:
            found.between = part
        if verbose is not None:
            verbose.note(f"{name} data: pos=0x{start:x} len={size}", above=1)
            verbose.dump(part, position=start)


def uncompressed(data: bytes, tell: Callable[[str], bool], limit: int = LARGEST) -> bytes | None:
    """Return data that Brotli has compressed, or ``None`` after a message.

    A stream may have its data as they are. Those are taken even if there are more than there
    should be. Source: sub BrotliUncompress.
    """
    if not data:
        return None
    if len(data) == 1 and data[0] & 0x30 == 0x30:
        return b""
    if (content := content_of_stream(data, limit)) is not None:
        return content
    # after the size of the window
    bits = BitReader(data, 4)
    is_last = bits.number(1)
    size = 0 if is_last else bits.choice(_PIECE_LENGTHS) + 1
    if size > 0 and bits.number(1) and bits.next_byte + size + 1 == len(data):
        return data[bits.next_byte : bits.next_byte + size]
    tell("Uncompress error. Try updating to IO::Uncompress::Brotli 0.004 or later")
    return None


def process_reconstruction(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read a "jbrd" box. Its metadata are read later, see ``read_reconstructed``.

    Source: sub Process_jbrd.
    """
    found, data, verbose = session.reconstruction, directory.data, session.verbose
    if found is None:
        return False
    if verbose is not None:
        verbose.directory("JPEGReconstructionData")
    handle_tag(session, table, "JPEGReconstructionData", "Exists")
    payload = parse_reconstruction(found, data, verbose)
    if payload.is_damaged:
        session.warn("Error parsing jbrd bitstream")
    if verbose is not None:
        left = len(data) - payload.start
        verbose.note(f"Compressed jbrd payload ({left} bytes):", above=1)
        verbose.dump(data, payload.start, position=directory.base)
    if payload.size <= payload.between:
        return True
    content = uncompressed(data[payload.start :], session.warn, payload.size)
    if content is None:
        session.end_reconstruction()
        return False
    if verbose is not None:
        verbose.note(f"Uncompressed jbrd payload ({len(content)} bytes):", above=1)
        verbose.dump(content)
    if len(content) != payload.size:
        session.warn(wrong_size(content, payload))
        return False
    keep_payload(found, payload, content, verbose)
    return True


def wrong_size(content: bytes, payload: Payload) -> str:
    sizes = f"found {len(content)} bytes, expected {payload.size}"
    return f"Incorrect jbrd payload size ({sizes})"


# --- the JPEG image -------------------------------------------------------------------------


class NoRoomError(Exception):
    """No more metadata goes into the image. Whoever made it has the message."""


class JpegBuilder:
    """Puts metadata into a JPEG image without a picture. Source: sub Finish_jbrd."""

    def __init__(
        self, session: Session, found: Reconstruction, tell_too_large: Callable[[str], bool]
    ) -> None:
        self._session = session
        self._found = found
        self._tell_too_large = tell_too_large
        self._data = bytearray(JPEG_START)

    def metadata(self, tag: str, *, is_limited: bool = True) -> bytes | None:
        """Take the main EXIF or XMP out of its box. Return ``None`` if there is none in it.

        Raises ``NoRoomError`` if ExifTool gives up. ``is_limited`` is for what has to go into
        one segment.
        """
        session, box = self._session, self._found.boxes[tag]
        data, box.data = box.data or b"", None
        if box.tag == COMPRESSED_BOX:
            is_written = "IsWriting" in session.fields
            content = uncompressed(data[4:], self._tell_too_large if is_written else session.warn)
            if not content:
                raise NoRoomError
            data = content
            if session.verbose is not None:
                size = f"{len(data)} bytes"
                session.verbose.note(f" Uncompressed Brotli '{tag}' box ({size}):", above=2)
                session.verbose.dump(data)
        if is_limited and len(data) > _MAX_METADATA:
            self._tell_too_large(f"Box '{tag}' too large for recoverable JPG")
            raise NoRoomError
        if tag != "Exif":
            return data
        if len(data) < 4:
            session.warn("Short Exif data")
            return None
        start = int.from_bytes(data[:4]) + 4
        if len(data) < start:
            session.warn("Bad Exif header")
            return None
        return data[start:]

    def add_metadata(self, tag: str) -> None:
        """Add the main EXIF or XMP, and the segments that go on with it."""
        content = self.metadata(tag)
        if content is None:
            return
        content = (b"Exif\0\0" if tag == "Exif" else XMP_HEADER) + content
        size = len(content) + 2
        if size > _MAX_SEGMENT:
            self._session.warn(f"{'Exif' if tag == 'Exif' else 'XMP'} too large")
            raise NoRoomError
        self._data += b"\xff\xe1" + size.to_bytes(2) + content
        for segment in extended_segments(self._found, tag):
            self._data += segment.data
            segment.is_used = True

    def add_others(self) -> None:
        """Add the comments, then the other segments, and end the image with its trailer."""
        segments = [segment for segment in self._found.segments if not segment.is_used]
        for kind in (None, OTHER_SEGMENT):
            self._data += b"".join(segment.data for segment in segments if segment.kind == kind)
        self._data += _JPEG_END + (self._found.trailer or b"")

    @property
    def has_content(self) -> bool:
        return len(self._data) > len(JPEG_START + _JPEG_END)

    @property
    def data(self) -> bytes:
        return bytes(self._data)


def extended_segments(found: Reconstruction, tag: str) -> list[StoredSegment]:
    """Return the segments for EXIF or XMP that did not fit into the first one."""
    return [
        segment
        for segment in found.segments
        if segment.kind == OTHER_SEGMENT
        and not segment.is_used
        and _EXTENDED[tag].match(segment.data)
    ]


def read_reconstructed(session: Session) -> None:
    """Read the metadata of the JPEG image. This is right before the picture.

    Source: sub Finish_jbrd.
    """
    found, verbose = session.reconstruction, session.verbose
    assert found is not None
    builder = JpegBuilder(session, found, session.warn)
    try:
        for tag in METADATA_BOXES:
            if tag in found.boxes:
                builder.add_metadata(tag)
    except NoRoomError:
        pass
    builder.add_others()
    session.end_reconstruction()
    if not builder.has_content:
        if verbose is not None:
            verbose.say("  | |  (no metadata for reconstructed JPEG)")
        return
    data, indent = builder.data, ""
    file, processed = session.file, session.start_file(data)
    file_type, session.fields["FILE_TYPE"] = session.fields["FILE_TYPE"], "JPEG"
    session.file_type = "JPEG"
    if verbose is not None:
        verbose.say("---- Reconstructed JPEG ----")
        indent, verbose.indent = verbose.indent, "  "
        verbose.directory("JPEG", size=len(data))
    path, session.path = session.path, ["JPEG"]
    read_jpeg_data(session, data, has_trailers=not session.fast_level)
    session.path = path
    if verbose is not None:
        verbose.indent = indent
        verbose.say("-" * 28)
    session.end_file(file, processed)
    session.fields["FILE_TYPE"] = file_type
    session.file_type = str(file_type)
