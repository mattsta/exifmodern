"""Collect the parts of a file for the page of ``-htmlDump`` while it is read.

Source: ../exiftool/lib/Image/ExifTool.pm, sub HDump and the end of ExtractInfo, and
HtmlDump.pm, sub FinishTiffDump. ``html_dump`` makes the page from the parts.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Iterator
lazy from contextlib import contextmanager
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_integer
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.html_dump import SAME_TIP, DumpFlag, HtmlDump
lazy from exifmodern.table_engine.session import FoundTag, Session

# tags with the places of data in the file, and those with their sizes
_PLACES = {
    "StripOffsets": "StripByteCounts",
    "TileOffsets": "TileByteCounts",
    "FreeOffsets": "FreeByteCounts",
    "ThumbnailOffset": "ThumbnailLength",
    "PreviewImageStart": "PreviewImageLength",
    "JpgFromRawStart": "JpgFromRawLength",
    "OtherImageStart": "OtherImageLength",
    "PreviewJXLStart": "PreviewJXLLength",
    "ImageOffset": "ImageByteCount",
    "AlphaOffset": "AlphaByteCount",
    "MPImageStart": "MPImageLength",
    "IDCPreviewStart": "IDCPreviewLength",
    "SamsungRawPointersOffset": "SamsungRawPointersLength",
}


@dataclass(frozen=True, slots=True)
class OffsetName:
    """An offset to a directory. Pointing at it on the page highlights the directory too."""

    name: str
    # of the entry with the offset, which is in a directory that may have a name as well
    entry_class: str

    @property
    def value_class(self) -> str:
        return f"Offset_{self.name}"


@dataclass(slots=True, eq=False)
class FilePage:
    """What the parts of a file are. The readers tell this, with positions as ExifTool has them."""

    session: Session
    # where the EXIF data that are read begin, and the first ones in the file
    exif_position: int | None = None
    first_exif_position: int | None = None
    # what the offsets inside a JPEG image in a raw file count from
    base_fudge: int = 0
    # the EXIF data are in several segments
    has_split_exif: bool = False
    # what follows the image, and where
    known_trailer: tuple[str, int] | None = None
    # why there is no page
    error: str = ""
    # parts of the file that are between those of one block of data: starts and ends
    _gaps: list[tuple[int, int]] = field(default_factory=list)
    # how many offsets to directories have names
    _offsets: int = 0
    _dump: HtmlDump = field(default_factory=HtmlDump)

    def show(
        self,
        start: int,
        size: int,
        meaning: str,
        tip: str | None = None,
        flags: DumpFlag | None = None,
        directory: str = "",
    ) -> None:
        """Tell what a part of the file is. Source: sub HDump."""
        start += self.session.base
        flags = DumpFlag.NONE if flags is None else flags
        meaning, tip = _as_text(meaning), None if tip is None else _as_text(tip)
        end = start + size
        for gap_start, gap_end in self._gaps:
            if end <= gap_start:
                break
            if start >= gap_end:
                start += gap_end - gap_start
                continue
            if start != gap_start:
                self._dump.add(start, gap_start - start, meaning, tip, flags, directory)
                size -= gap_start - start
                tip = SAME_TIP
            start = gap_end
        self._dump.add(start, size, meaning, tip, flags, directory)

    @contextmanager
    def without(self, gaps: list[tuple[int, int]]) -> Iterator[None]:
        """Show data that have ``gaps`` in the file."""
        self._gaps = gaps
        try:
            yield
        finally:
            self._gaps = []

    @contextmanager
    def exif_at(self, position: int) -> Iterator[None]:
        """Read EXIF data. Afterwards the first ones in the file count again."""
        outer, self.exif_position = self.exif_position, position + self.session.base
        if self.first_exif_position is None:
            self.first_exif_position = self.exif_position
        try:
            yield
        finally:
            if outer is not None:
                self.exif_position = outer

    def name_offset(self, directory: str) -> OffsetName:
        """Name an offset in a directory. Source: Exif.pm, sub NextOffsetName."""
        name = f"o{self._offsets}"
        self._offsets += 1
        offset_class = f"Offset_{name}"
        return OffsetName(name, f"{directory} {offset_class}" if directory else offset_class)

    # --- the end of the file ------------------------------------------------------

    def finish(self, file_name: str) -> str:
        """Add the data that tags lead to and what is left of the file. Return the page."""
        session = self.session
        file, options = session.file or b"", session.options
        size = len(file)
        for tag, length_tag in _PLACES.items():
            self._add_data(tag, length_tag, size)
        end = self._dump.end
        rest = size - end
        if rest > 0 and (end or session.unknown_level):
            if rest > 1 or size & 1:
                tip = f"Size: {rest} bytes"
                self._dump.add(end, rest, "[unknown data]", tip, DumpFlag.SHORT)
            else:
                self._dump.add(end, rest, "[trailing pad byte]", None, DumpFlag.SHORT)
        base = options.get("HtmlDumpBase")
        start = (self.first_exif_position or 0) if base is None else to_integer(base)
        is_exif = start == self.exif_position and not self.has_split_exif
        page, unread = self._dump.page(
            lambda position, count: file[position : position + count],
            size,
            base=start,
            data=(session.exif_block or b"") if is_exif else b"",
            level=to_integer(session.option("HtmlDump")),
            title=f"HTML Dump ({file_name})" if file_name else "HTML Dump",
            error=self.error,
        )
        if unread:
            session.warn(f"Error reading {unread}")
        return page

    def _add_data(self, name: str, length_name: str, file_size: int) -> None:
        """Source: sub FinishTiffDump."""
        session = self.session
        places = [(key, tag) for key, tag in session.tags.items() if tag.info.name == name]
        if name == "StripOffsets" and places and session.tags[name].info.has("PanasonicHack"):
            # these offsets are wrong. The data go on to the end of the file
            raw = [tag for tag in session.tags.values() if tag.info.name == "RawDataOffset"]
            starts = raw or [tag for _key, tag in places]
            start = self._numbers(starts[0])
            if len(starts) == 1 and len(start) == 1 and file_size > start[0]:
                size = file_size - start[0]
                tip = f"Size: {size} bytes"
                self._dump.add(start[0], size, "(Panasonic raw data)", tip, DumpFlag.SHORT)
                return
        for key, tag in places:
            _name, separator, number = key.partition(" ")
            lengths = session.tags.get(length_name + separator + number)
            if lengths is None or lengths.group1 != tag.group1:
                continue
            starts_of_parts, sizes = self._numbers(tag), self._numbers(lengths)
            if sizes == [0] or (name == "MPImageStart" and starts_of_parts == [0]):
                continue  # there are no data, or this is the whole file
            label = re.sub(r"(Offsets?|Start)$", " ", f"{tag.group1}:{name}", count=1)
            self._add_parts(label, starts_of_parts, sizes)

    def _numbers(self, tag: FoundTag) -> list[int]:
        value = self.session.value_and_print(tag)[1]
        text = perl_string(value.value if isinstance(value, ScalarReferenceValue) else value)
        return [to_integer(item) for item in text.split()]

    def _add_parts(self, label: str, starts: list[int], sizes: list[int]) -> None:
        """Add the parts of an image, with one block for those that follow each other."""
        pad_bytes = first = 0
        begin: int | None = None
        for index, (start, size) in enumerate(zip(starts, sizes, strict=False)):
            begin = start if begin is None else begin
            end = start + size
            if index + 1 < min(len(starts), len(sizes)):
                following = starts[index + 1]
                if end & 1 and end + 1 == following:
                    end += 1
                    pad_bytes += 1
                if end == following:
                    continue
            meaning = label
            if len(starts) > 1:
                meaning += f"{first}-{index} " if first != index else f"{index} "
                first = index + 1
            total = end - begin
            tip = f"Size: {total} bytes"
            if pad_bytes:
                tip += f", incl. {pad_bytes} pad bytes"
            self._dump.add(begin, total, f"({meaning}data)", tip, DumpFlag.SHORT)
            begin = None


def _as_text(text: str) -> str:
    """Return the characters of a Perl byte string."""
    if text.isascii():
        return text
    return text.encode("latin-1", "replace").decode("utf-8", "surrogateescape")
