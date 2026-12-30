"""Images and other data that offsets in image file directories lead to.

Source: lib/Image/ExifTool/WriteExif.pl, the end of sub WriteExif, and sub ValidateImageData.
"""

from __future__ import annotations

lazy import re
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer
lazy from exifmodern.table_engine.exif_directory import FORMAT_NAMES
lazy from exifmodern.table_engine.fixups import Fixup, PointerKind
lazy from exifmodern.table_engine.numbers import integer
lazy from exifmodern.table_engine.tables import TagInfo, tag_table
lazy from exifmodern.table_engine.validation import MOST_SAMPLES
lazy from exifmodern.table_engine.values import FORMAT_SIZES, ByteOrder, get_integer
lazy from exifmodern.write_engine.binary_data import LATER, PreviewData
lazy from exifmodern.write_engine.exif import ExifWriter
lazy from exifmodern.write_engine.maker_notes import named_order
lazy from exifmodern.write_engine.old_ifd import Abandoned, update_tiff_end
lazy from exifmodern.write_engine.rules import write_rule
lazy from exifmodern.write_engine.writer import ImageBlock

_STRIP_OFFSETS, _STRIP_SIZES = 0x111, 0x117
_TILE_OFFSETS, _TILE_SIZES = 0x144, 0x145
_RAW_DATA_OFFSET = 0x118
_WIDTH, _HEIGHT, _BITS_PER_SAMPLE, _COMPRESSION = 0x100, 0x101, 0x102, 0x103
_SAMPLES_PER_PIXEL = 0x115
_MOST_BITS = 32
_TYPES_WITH_ODD_SIZES = frozenset({"K25", "KDC", "MEF", "ORF", "SRF"})
# larger data than this is copied from file to file
_LARGE = 1_000_000
_NO_OFFSET = 0xFFFFFFFF
_SMALLEST_RAW_IMAGE = 1000
# the size of the text in ExifTool's sample files that stands for an image
_SAMPLE_RAW_IMAGE = 22
_PREVIEW_START = re.compile(rb".\xd8\xff[\xc4\xdb\xe0-\xef]", re.DOTALL)
_PANASONIC_TABLE = "Image::ExifTool::PanasonicRaw::Main"


@dataclass(slots=True)
class OffsetTag:
    """The offsets to some data, or their sizes, as an entry in the new directory has them."""

    info: TagInfo
    # where the value of the entry is
    position: int
    count: int
    # the offsets or sizes in the old file
    old: list[int]
    format_name: str
    # tiles that lead to the same data as this one strip
    tiles: OffsetTag | None = None
    # a second pointer to the same data
    twin_position: int | None = None
    # the data must stay at the same offset
    is_fixed: bool = False


type _Pair = tuple[OffsetTag, OffsetTag]


@dataclass(slots=True)
class _Place:
    """How offsets of a tag are counted, which is odd for some previews."""

    base: int
    data_position: int
    # to correct a wrong base in the file
    wrong_base: int = 0
    byte_order: ByteOrder = "II"
    # for offsets in a directory whose image data comes later
    fixup: Fixup | None = field(default=None)


def check_image_size(
    owner: ExifWriter, checked: dict[int, str], offsets: dict[int, OffsetTag], directory: str
) -> None:
    """See whether the data of an image without compression is complete.

    Source: sub ValidateImageData.
    """
    stored = offsets.get(_STRIP_SIZES) or offsets.get(_TILE_SIZES)
    if stored is None or not stored.old or checked.get(_COMPRESSION, "1") != "1":
        return
    width, height = checked.get(_WIDTH, "0"), checked.get(_HEIGHT, "0")
    if width in {"", "0"} or height in {"", "0"}:
        return
    writer = owner.writer
    minor = int(writer.file_type != "TIFF")
    samples = to_integer(checked.get(_SAMPLES_PER_PIXEL) or 1) or 1
    if samples > MOST_SAMPLES:
        writer.error("Invalid SamplesPerPixel")
        return
    given = checked.get(_BITS_PER_SAMPLE) or ""
    bits = [to_integer(item) for item in given.split()] or [1] * samples
    if len(bits) != samples:
        if writer.file_type != "EPS" or len(bits) != 1:
            ending = "" if samples == 1 else "s"
            text = f"{directory} BitsPerSample should have {samples} value{ending}"
            writer.warn(text, minor)
        bits += bits[:1] * (samples - len(bits))
        for item in bits:
            if item != bits[0]:
                writer.warn(f"{directory} BitsPerSample values are different", minor)
            if not 1 <= item <= _MOST_BITS:
                writer.warn(f"Invalid {directory} BitsPerSample value", minor)
    expected = (to_integer(width) * to_integer(height) * sum(bits) + 7) // 8
    total = sum(stored.old)
    if expected == total or writer.tiff_type in _TYPES_WITH_ODD_SIZES:
        return
    kind = "Under" if expected > total else "Over"
    extent = f"{total} bytes, but expected {expected}"
    problem = f"{kind}sized {directory} {stored.info.name} ({extent})"
    if expected > total:
        # some of the image may get lost
        writer.error(problem, 1)
    else:
        writer.warn(problem, 1)


class ImageDataWriter:
    """Adds the data to the new directories, or leaves large images for later."""

    def __init__(self, owner: ExifWriter) -> None:
        self._owner = owner
        self._writer = owner.writer
        self._session = owner.session
        self._directory = owner.directory
        self._later: list[_Pair] = []
        # the size of all blocks that are copied later
        self._block_size = 0
        self._ttw_length: int | None = None

    def write(self) -> None:
        owner = self._owner
        self._add_hidden_data()
        known = len(owner.image_blocks)
        self._block_size = sum(block.size + block.padding for block in owner.image_blocks)
        # those of the first directory come last
        for number in reversed(range(len(owner.offsets))):
            name = self._name_of(number)
            for pair in self._pairs(number, name):
                self._copy_data(pair, is_later=False)
        for pair in self._later:
            self._copy_data(pair, is_later=True)
        if self._ttw_length is not None and self._ttw_length != len(owner.data):
            self._writer.error("Internal error writing MRW TTW")
        self._point_to_blocks(known)

    def _name_of(self, number: int) -> str:
        name = self._owner.original.name or "unknown"
        return f"{re.sub(r'[0-9]+$', '', name)}{number}" if number else name

    def _add_hidden_data(self) -> None:
        """Copy a block of Sony raw files that only maker notes know of."""
        writer, owner, hidden = self._writer, self._owner, self._writer.hidden_data
        if hidden is None or owner.original.fixup is not None or writer.file_type != "TIFF":
            return
        owner.fixup.set_pointers(owner.data, "HiddenData", len(owner.data))
        file = self._directory.file
        data = b"" if file is None else file[hidden.position : hidden.position + hidden.size]
        if len(data) == hidden.size and data.startswith(b"\x55\x26\x11\x05\0"):
            owner.data += data
        else:
            writer.error("Error copying hidden data", 1)

    # --- what there is -----------------------------------------------------------------

    def _pairs(self, number: int, name: str) -> list[_Pair]:
        """Return the offsets and sizes of a directory, thumbnails before images."""
        writer, offsets = self._writer, self._owner.offsets[number]
        if _STRIP_OFFSETS in offsets and _TILE_OFFSETS in offsets:
            self._join_strips_and_tiles(offsets, name)
        strips, raw = offsets.get(_STRIP_OFFSETS), offsets.get(_RAW_DATA_OFFSET)
        if any(tag and write_rule(tag.info).has("PanasonicHack") for tag in (strips, raw)):
            if problem := self._patch_panasonic(offsets, number):
                writer.error(problem)
        pairs: list[_Pair] = []
        for tag_id in sorted(offsets, reverse=True):
            tag = offsets[tag_id]
            if not tag.info.has("IsOffset"):
                continue
            sizes = offsets.get(int(tag.info.text("OffsetPair") or 0))
            if sizes is None:
                writer.error(f"No size tag for {name}:{tag.info.name}")
            elif self._is_for_later(tag_id, tag, sizes):
                self._later.append((tag, sizes))
            else:
                pairs.append((tag, sizes))
        return pairs

    def _is_for_later(self, tag_id: int, tag: OffsetTag, sizes: OffsetTag) -> bool:
        if self._directory.file is None or not self._owner.original.image_data:
            return False
        if tag.info.text("DataTag") in self._owner.pointed_data:
            # there is new data
            return False
        is_large = bool(sizes.old) and sizes.old[0] * len(sizes.old) > _LARGE
        return tag_id in {_STRIP_OFFSETS, _TILE_OFFSETS} or is_large

    def _join_strips_and_tiles(self, offsets: dict[int, OffsetTag], name: str) -> None:
        """Some raw files of Sony lead to the same data by strips and by tiles."""
        strips, tiles = offsets[_STRIP_OFFSETS], offsets[_TILE_OFFSETS]
        is_sony = name == "SubIFD" and self._writer.tiff_type == "ARW"
        has_sizes = _STRIP_SIZES in offsets and _TILE_SIZES in offsets
        if not (is_sony and has_sizes and strips.count == 1):
            self._writer.error(f"TIFF {name} contains both strip and tile data")
        elif strips.old[0] == tiles.old[0]:
            strips.tiles = tiles
            del offsets[_TILE_OFFSETS], offsets[_TILE_SIZES]

    def _patch_panasonic(self, offsets: dict[int, OffsetTag], number: int) -> str:
        """Find the real size of raw data. Source: PanasonicRaw.pm, sub PatchRawDataOffset."""
        strips, sizes = offsets.get(_STRIP_OFFSETS), offsets.get(_STRIP_SIZES)
        raw = offsets.get(_RAW_DATA_OFFSET)
        is_bad = number != 0
        if strips is not None or sizes is not None:
            is_bad |= strips is None or sizes is None or strips.count != 1
        elif raw is not None:
            # some models have no sizes, and need the data at the same offset
            info = tag_table(_PANASONIC_TABLE).tags(str(_STRIP_SIZES))[0]
            sizes = offsets[_STRIP_SIZES] = OffsetTag(info, 0, 1, [0], "int32u")
            raw.is_fixed = True
        if raw is not None and not is_bad:
            is_bad = raw.count != 1
            if strips is not None and sizes is not None:
                is_bad |= strips.old[0] != _NO_OFFSET and sizes.old[0] != 0
        if is_bad or sizes is None:
            return "Unsupported Panasonic/Leica RAW variant"
        if raw is not None:
            if strips is not None and strips.old[0] != _NO_OFFSET:
                raw.twin_position = strips.position
            strips = offsets[_STRIP_OFFSETS] = raw
            del offsets[_RAW_DATA_OFFSET]
        assert strips is not None
        file = self._directory.file
        length = (0 if file is None else len(file)) - strips.old[0]
        is_small = length < _SMALLEST_RAW_IMAGE and length != _SAMPLE_RAW_IMAGE
        if is_small or length & 0x80000000:
            return "Error reading Panasonic raw data"
        # the size in the file stays as it is
        sizes.old = [length]
        return ""

    # --- copying -----------------------------------------------------------------------

    def _place_of(self, info: TagInfo) -> _Place:
        directory, first_base = self._directory, self._owner.first_base
        place = _Place(directory.base, directory.data_position)
        if info.text("IsOffset") == "2":
            place.base = first_base
            place.data_position += directory.base - first_base
        if expression := info.text("WrongBase"):
            place.wrong_base = self._session.number(expression, {}) or 0
            place.base += place.wrong_base
            place.data_position -= place.wrong_base
        place.byte_order = self._writer.byte_order
        if wanted := write_rule(info).text("ByteOrder"):
            place.byte_order = named_order(wanted, place.byte_order)
        return place

    def _copy_data(self, pair: _Pair, *, is_later: bool) -> None:
        """Copy all blocks that a tag leads to, and set its offsets."""
        writer, data, order = self._writer, self._owner.data, self._writer.byte_order
        tag, sizes = pair
        if tag.count != sizes.count:
            writer.error(f"Offsets/ByteCounts disagree on count for {tag.info.name}")
            raise Abandoned
        size_length = FORMAT_SIZES[sizes.format_name]
        offsets_at, sizes_at = tag.position, sizes.position
        if tag.count > 1:
            offsets_at = get_integer(data, offsets_at, 4, order)
        if tag.count * size_length > 4:
            sizes_at = get_integer(data, sizes_at, 4, order)
        if sizes_at + tag.count * size_length > len(data):
            writer.error(f"Error reading {tag.info.name} byte counts")
            raise Abandoned
        place = self._place_of(tag.info)
        for index in range(tag.count):
            size = self._size_of(tag, sizes, index, sizes_at + index * size_length, place)
            old = tag.old[index] if index < len(tag.old) else None
            if old is not None and index < len(sizes.old):
                update_tiff_end(writer, old + sizes.old[index] + place.base)
            if old is None and size != LATER:
                writer.error("Internal error (no offset)")
                raise Abandoned
            block = _Block(tag, sizes, index, size, old, sizes_at + index * size_length)
            if is_later and size != LATER:
                offset, piece = self._postpone(block, place, offsets_at), b""
            else:
                offset = len(data) - place.wrong_base
                found = self._load(block, place)
                if found is None:
                    continue
                piece, offset = found
            self._point_to(tag, offset, offsets_at + index * 4, place)
            data += piece + bytes(len(piece) & 1)

    def _size_of(
        self, tag: OffsetTag, sizes: OffsetTag, index: int, position: int, place: _Place
    ) -> int:
        if write_rule(tag.info).has("PanasonicHack"):
            # it may be another one than the file says
            return sizes.old[index]
        length = FORMAT_SIZES[sizes.format_name]
        return get_integer(self._owner.data, position, length, place.byte_order)

    def _point_to(self, tag: OffsetTag, offset: int, position: int, place: _Place) -> None:
        """Set an offset, and remember that it moves with the data."""
        data, order = self._owner.data, place.byte_order
        kind = PointerKind(order, tag.info.text("DataTag"))
        positions = {position: offset}
        if tag.twin_position is not None:
            positions[tag.twin_position] = offset
        if (tiles := tag.tiles) is not None:
            start = tiles.position
            if tiles.count > 1:
                start = get_integer(data, start, 4, order)
            for index, old in enumerate(tiles.old[: tiles.count]):
                positions[start + 4 * index] = offset + old - tag.old[0]
        for where, value in positions.items():
            data[where : where + 4] = integer(value, 4, order)
            self._owner.fixup.add(where, kind)
            if place.fixup is not None and where != tag.twin_position:
                place.fixup.add(where, kind)

    def _postpone(self, block: _Block, place: _Place, offsets_at: int) -> int:
        """Leave data in the file until the directories are written. Return its new offset."""
        owner, tag = self._owner, block.tag
        assert block.old is not None
        position = block.old + place.base
        offset = len(owner.data) - place.wrong_base
        if tag.is_fixed:
            offset += self._padding_to_fixed(
                block, offset + place.data_position, position, offsets_at
            )
        size, sizes = block.size, block.sizes.old
        following = tag.old[block.index + 1] if block.index + 1 < tag.count else None
        end = block.old + sizes[block.index] if block.index < len(sizes) else None
        padding = 0
        if (self._block_size + size) & 1 and (following is None or not end or end != following):
            padding = 1
        keeps_padding = owner.original.keeps_image_padding
        if keeps_padding and following is not None and end and following > end:
            padding = following - end
        added = ImageBlock(position, size, padding)
        offset += self._block_size
        if owner.original.image_data == "SubIFD" and place.fixup is None:
            place.fixup = added.fixup = Fixup()
        owner.image_blocks.append(added)
        owner.original.image_blocks = owner.image_blocks
        self._block_size += size + padding
        return offset

    def _padding_to_fixed(self, block: _Block, offset: int, position: int, offsets_at: int) -> int:
        """Fill the space before data that must not move. Return how much that is."""
        writer, owner = self._writer, self._owner
        if block.tag.count > 1:
            writer.error("Can't handle fixed offsets with count > 1")
            return 0
        fixed = get_integer(owner.data, offsets_at, 4, writer.byte_order)
        padding = fixed - offset
        padding -= sum(item.size + item.padding for item in owner.image_blocks)
        if padding < 0:
            writer.error("Metadata too large to fit before fixed-offset image data")
            return 0
        owner.image_blocks.append(ImageBlock(position, 0, padding))
        writer.warn(f"Adding {padding} bytes of padding before fixed-offset image data", 1)
        return padding

    def _load(self, block: _Block, place: _Place) -> tuple[bytes, int] | None:
        """Return data to write now, and its offset. ``None`` leaves out the pointer as well."""
        writer, owner, tag = self._writer, self._owner, block.tag
        data = owner.data
        offset = len(data) - place.wrong_base
        if block.size == LATER:
            piece = self._new_data(block, place)
        else:
            assert block.old is not None
            start = block.old - place.data_position
            if start >= 0 and start + block.size <= len(self._directory.data):
                piece = self._directory.data[start : start + block.size]
            elif writer.tiff_type == "MRW":
                # the data is after the segment with the directories, which has a length of 4n
                piece = bytes(-len(data) & 3)
                if self._ttw_length is None:
                    self._ttw_length = len(data) + len(piece)
                offset = block.old + self._ttw_length - len(self._directory.data)
            else:
                piece = self._read(block, place, start)
        if tag.info.name == "PreviewImageStart":
            return self._keep_preview(block, piece, offset, place)
        return piece, offset

    def _new_data(self, block: _Block, place: _Place) -> bytes:
        writer, tag, sizes = self._writer, block.tag, block.sizes
        marker = tag.info.text("DataTag")
        problem = ""
        if not marker:
            problem = f"No DataTag defined for {tag.info.name}"
        elif marker not in self._owner.pointed_data:
            problem = f"Internal error (no {marker})"
        elif tag.count > 1:
            problem = f"Can't modify {tag.info.name} with count {tag.count}"
        elif FORMAT_SIZES[sizes.format_name] != 4:
            problem = f"{sizes.info.name} is not int32"
        if problem:
            writer.error(problem)
            raise Abandoned
        piece = self._owner.pointed_data[marker]
        self._set_size(block, len(piece), place)
        return piece

    def _set_size(self, block: _Block, size: int, place: _Place) -> None:
        length = FORMAT_SIZES[block.sizes.format_name]
        position = block.size_position
        self._owner.data[position : position + length] = integer(size, length, place.byte_order)
        block.size = size

    def _read(self, block: _Block, place: _Place, start: int) -> bytes:
        """Read data that is not in memory, or part of it if that is all there is."""
        writer, directory, name = self._writer, self._directory, block.tag.info.name
        position = start + place.base + place.data_position
        file = directory.file
        if file is not None and position >= 0:
            piece = file[position : position + block.size]
            if len(piece) == block.size:
                if writer.tiff_type == "ARW" and name == "ThumbnailOffset":
                    return self._a100_thumbnail(piece, position)
                return piece
        available = len(directory.data) - start
        if name == "ThumbnailOffset" and 0 <= start < len(directory.data):
            # some cameras write a wrong size
            text = f"ThumbnailImage runs outside EXIF data by {block.size - available} bytes"
            writer.warn(f"{text} (truncated)", 1)
            self._set_size(block, available, place)
            return directory.data[start:]
        if name == "PreviewImageStart" and writer.file_type == "JPEG":
            whole = self._session.file
            if whole is not None and file is None:
                position = start + directory.base + directory.data_position
                piece = whole[position : position + block.size] if position >= 0 else b""
                if len(piece) == block.size and _PREVIEW_START.match(piece):
                    return piece
            block.is_missing = True
            return b""
        what = block.tag.info.text("DataTag") or name
        shown = self._owner.shown_name
        problem = f"Error reading {what} data in {shown}"
        # some photos of Samsung tell a wrong place for it
        can_do_without = writer.file_type == "JPEG" and what == "OtherImageStart"
        if writer.error(problem, int(self._owner.in_maker_notes or can_do_without)):
            raise Abandoned
        return b""

    def _a100_thumbnail(self, piece: bytes, position: int) -> bytes:
        """The first firmware of a Sony camera wrote only half of the offset."""
        file = self._directory.file
        if self._session.text("Model") != "DSLR-A100" or piece.startswith(b"\xff\xd8\xff"):
            return piece
        if position < 0x10000 and file is not None:
            other = file[position + 0x10000 : position + 0x10000 + len(piece)]
            if len(other) == len(piece) and other.startswith(b"\xff\xd8\xff"):
                self._writer.warn("Adjusted incorrect A100 ThumbnailOffset", 1)
                return other
        self._writer.error("Invalid ThumbnailImage")
        return piece

    def _keep_preview(
        self, block: _Block, piece: bytes, offset: int, place: _Place
    ) -> tuple[bytes, int] | None:
        """Hold a preview until it is known whether it fits into the EXIF segment."""
        writer, info = self._writer, block.tag.info
        if writer.file_type == "JPEG" and not write_rule(info).has("MakerPreview"):
            if block.size:
                if writer.preview is None:
                    writer.preview = PreviewData(None if block.is_missing else piece)
                if info.text("IsOffset") == "2":
                    writer.preview.has_base_shift = False
                start = (block.old or 0) - place.data_position
                if start >= 0 and start + block.size <= len(self._directory.data):
                    writer.preview.was_contained = True
            return b"", offset
        if writer.tiff_type == "ARW" and self._session.text("Model") == "DSLR-A100":
            # two tags lead to the same preview
            if writer.a100_preview_length:
                return None
            writer.a100_preview_length = len(piece)
        return piece, offset

    # --- blocks ------------------------------------------------------------------------

    def _point_to_blocks(self, known: int) -> None:
        """Set the offsets of large values, and correct those of directories inside."""
        owner, data, order = self._owner, self._owner.data, self._writer.byte_order
        size = 0
        for number, block in enumerate(owner.image_blocks):
            if (entry := block.entry) is not None:
                length = FORMAT_SIZES[FORMAT_NAMES[get_integer(data, entry + 2, 2, order)]]
                data[entry + 4 : entry + 8] = integer(block.size // length, 4, order)
                data[entry + 8 : entry + 12] = integer(len(data) + size, 4, order)
                owner.fixup.add(entry + 8, owner.kind())
                fixup = None
                if owner.original.image_data == "SubIFD":
                    fixup = Fixup()
                    fixup.add(entry + 8, owner.kind())
                block.entry = None
                old_fixup, block.fixup = block.fixup, fixup
            else:
                old_fixup = block.fixup
            if old_fixup is not None and block.block_length is not None and number < known:
                # the offsets expect the data right after their own directory
                old_fixup.shift += len(data) - block.block_length - 2 * old_fixup.start + size
                old_fixup.apply(data)
            size += block.size + block.padding


@dataclass(slots=True)
class _Block:
    """One of the pieces that a tag leads to."""

    tag: OffsetTag
    sizes: OffsetTag
    index: int
    size: int
    old: int | None
    # where its size is in the new data
    size_position: int
    is_missing: bool = False
