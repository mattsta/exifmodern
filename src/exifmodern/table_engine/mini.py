"""Read the "mini" box of HEIF and AVIF files with little overhead, which is also called SlimHEIF.

It has one row of bits instead of all the boxes of a HEIF file, then the data that these tell of.

Source: ../exiftool/lib/Image/ExifTool/Mini.pm.
"""

from __future__ import annotations

lazy import re
lazy import zlib
lazy from collections.abc import Callable
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.table_engine.directories import Directory, handle_tag
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, new_tag_info

# takes the next bits for a field, or skips them if it has no name. Returns whether there are any
type _Step = Callable[[int, str], bool]


@dataclass(frozen=True, slots=True)
class Chunk:
    """Metadata in the box. ``index`` is the place among all parts of the box."""

    tag: str
    name: str
    index: int
    is_compressible: bool


CHUNKS = (
    Chunk("icc", "ICC_Profile", 4, is_compressible=False),
    Chunk("exif", "EXIF", 10, is_compressible=True),
    Chunk("xmp", "XMP", 11, is_compressible=True),
)
COMPRESSED = "exif_xmp_compressed_flag"
# the fields with the sizes of the parts after the first one, which has the bits, and what is added
_SIZE_FIELDS = (
    ("main_item_codec_config_size", 0),
    ("alpha_item_codec_config_size", 0),
    ("gainmap_item_codec_config_size", 0),
    ("icc_data_size_minus1", 1),
    ("tmap_icc_data_size_minus1", 1),
    ("gainmap_metadata_size", 0),
    ("alpha_item_data_size", 0),
    ("gainmap_item_data_size", 0),
    ("main_item_data_size_minus1", 1),
    ("exif_data_size_minus1", 1),
    ("xmp_data_size_minus1", 1),
)


class BitsEndError(Exception):
    """The box is too short to go on."""


@dataclass(slots=True)
class MiniHeader:
    """The fields in the bits of a box. Those that a box does not have count as zero."""

    fields: dict[str, int] = field(default_factory=dict)

    def __getitem__(self, name: str) -> int:
        return self.fields.get(name, 0)

    def go_through(self, step: _Step) -> None:
        """Take a step for each field, to read or to write it. Which ones there are depends on
        those before them. Source: sub Process_mini.
        """
        step(2, "mini_version")
        for name in ("explicit_codec_types", "float", "full_range", "alpha", "explicit_cicp"):
            step(1, f"{name}_flag")
        for name in ("hdr", "icc", "exif", "xmp"):
            step(1, f"{name}_flag")
        step(2, "chroma_subsampling")
        step(3, "orientation_minus1")
        self._need(step, 1, "large_dimensions_flag")
        self._go_through_image(step)
        if self["hdr_flag"]:
            step(1, "gainmap_flag")
            if self["gainmap_flag"]:
                self._go_through_gain_map(step)
        self._go_through_sizes(step)

    @staticmethod
    def _need(step: _Step, size: int, name: str) -> None:
        if not step(size, name):
            raise BitsEndError

    @property
    def _dimension_size(self) -> int:
        return 15 if self["large_dimensions_flag"] else 7

    def _go_through_image(self, step: _Step) -> None:
        step(self._dimension_size, "width_minus1")
        step(self._dimension_size, "height_minus1")
        self._skip_colour_positions(step, self["chroma_subsampling"])
        self._go_through_depth(step, "", "bit_depth_minus_9")
        if self["alpha_flag"]:
            step(1, "alpha_is_premultiplied")
        if self["explicit_cicp_flag"]:
            step(8, "colour_primaries")
            step(8, "transfer_characteristics")
            if self["chroma_subsampling"]:
                step(8, "matrix_coefficients")
        if self["explicit_codec_types_flag"]:
            step(32, "infe_type")
            step(32, "codec_config_type")

    @staticmethod
    def _skip_colour_positions(step: _Step, subsampling: int) -> None:
        """Skip where the colours are between the pixels, in each direction with fewer of them."""
        if subsampling in {1, 2}:
            step(1, "")
        if subsampling == 1:
            step(1, "")

    def _go_through_depth(self, step: _Step, prefix: str, name: str) -> None:
        if self[f"{prefix}float_flag"]:
            step(2, f"{prefix}bit_depth_log2_minus4")
        else:
            step(1, f"{prefix}high_bit_depth_flag")
            if self[f"{prefix}high_bit_depth_flag"]:
                step(3, name)

    def _go_through_gain_map(self, step: _Step) -> None:
        step(self._dimension_size, "gainmap_width_minus1")
        step(self._dimension_size, "gainmap_height_minus1")
        step(8, "gainmap_matrix_coefficients")
        step(1, "gainmap_full_range_flag")
        step(2, "gainmap_chroma_subsampling")
        self._skip_colour_positions(step, self["gainmap_chroma_subsampling"])
        step(1, "gainmap_float_flag")
        self._go_through_depth(step, "gainmap_", "gainmap_bit_depth_minus9")
        step(1, "tmap_icc_flag")
        step(1, "tmap_explicit_cicp_flag")
        if self["tmap_explicit_cicp_flag"]:
            step(8, "tmap_colour_primaries")
            step(8, "tmap_transfer_characteristics")
            step(8, "tmap_matrix_coefficients")
            step(1, "tmap_full_range_flag")

    def _go_through_sizes(self, step: _Step) -> None:
        if any(self[f"{name}_flag"] for name in ("icc", "exif", "xmp", "gainmap")):
            step(1, "large_metadata_flag")
        else:
            self.fields["large_metadata_flag"] = 0
        step(1, "large_codec_config_flag")
        step(1, "large_item_data_flag")
        metadata = 20 if self["large_metadata_flag"] else 10
        codec = 12 if self["large_codec_config_flag"] else 3
        item = 28 if self["large_item_data_flag"] else 15
        if self["icc_flag"]:
            step(metadata, "icc_data_size_minus1")
        if self["tmap_icc_flag"]:
            step(metadata, "tmap_icc_data_size_minus1")
        if self["gainmap_flag"]:
            step(metadata, "gainmap_metadata_size")
            step(item, "gainmap_item_data_size")
            if self["gainmap_item_data_size"]:
                step(codec, "gainmap_item_codec_config_size")
        step(codec, "main_item_codec_config_size")
        self._need(step, item, "main_item_data_size_minus1")
        if self["alpha_flag"]:
            step(item, "alpha_item_data_size")
            if self["alpha_item_data_size"]:
                step(codec, "alpha_item_codec_config_size")
        if self["exif_flag"] or self["xmp_flag"]:
            step(1, COMPRESSED)
        else:
            self.fields[COMPRESSED] = 0
        if self["exif_flag"]:
            step(metadata, "exif_data_size_minus1")
        if self["xmp_flag"]:
            step(metadata, "xmp_data_size_minus1")

    def parts(self, header_size: int) -> list[tuple[int, int]]:
        """Return the start and the size of each part of the box."""
        sizes = [header_size]
        for name, added in _SIZE_FIELDS:
            is_there = name in self.fields or name == "main_item_data_size_minus1"
            sizes.append(self[name] + added if is_there else 0)
        starts = [sum(sizes[:index]) for index in range(len(sizes))]
        return [*zip(starts, sizes, strict=True)]


def read_header(
    data: bytes, found: Callable[[str, int], None] | None = None
) -> tuple[MiniHeader, list[tuple[int, int]]]:
    """Read the fields of a box. Return them, and the start and the size of each part.

    ``found`` hears of each field at once. Raises ``BitsEndError`` if the box is too short.
    """
    header, position = MiniHeader(), 0

    def step(size: int, name: str) -> bool:
        nonlocal position
        end = (position + size + 7) // 8
        if end > len(data):
            # shorter fields after this one may still fit
            return False
        bits = int.from_bytes(data[position // 8 : end])
        position += size
        if name:
            value = header.fields[name] = bits >> 8 * end - position & (1 << size) - 1
            if found is not None:
                found(name, value)
        return True

    header.go_through(step)
    return header, header.parts((position + 7) // 8)


def process_mini(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub Process_mini."""
    data, verbose = directory.data, session.verbose
    if verbose is not None:
        verbose.directory("Mini", size=len(data))
    if session.text("FileType") == "MSF3":
        session.warn("Can't yet read msf3 mini metadata")
        return True

    def found(name: str, value: int) -> None:
        info = None if table.tags(name) else _field_info(table, name)
        if info is None or session.unknown_level:
            handle_tag(session, table, name, value, info=info)
        elif verbose is not None:
            verbose.tag(name, info, value, table=table)

    try:
        header, parts = read_header(data, found)
    except BitsEndError:
        return False
    for chunk in CHUNKS:
        start, size = parts[chunk.index]
        if not size or start + size > len(data):
            continue
        content = data
        if chunk.is_compressible and header[COMPRESSED]:
            if verbose is not None:
                verbose.note(f"[Inflating compressed {chunk.name}]")
            inflater = zlib.decompressobj()
            try:
                content = inflater.decompress(data[start : start + size])
            except zlib.error:
                content = b""
            if not inflater.eof:
                session.warn(f"Error inflating {chunk.name}")
                continue
            start, size = 0, len(content)
        # these may be at the same place as something in the file
        session.forget_directories()
        handle_tag(session, table, chunk.tag, data=content, start=start, size=size)
    if sum(parts[-1]) != len(data):
        session.warn("Unexpected mini box size")
    return True


def _field_info(table: TagTable, name: str) -> TagInfo:
    """Return the entry for a field that the table does not have. Source: sub HandleTag."""
    shown = re.sub(r"_(.)", lambda match: "_" + match[1].upper(), name)
    shown = re.sub(r"([a-z])_([A-Z])", r"\1\2", shown)
    return new_tag_info(table, name, upper_first(shown), unknown=1)
