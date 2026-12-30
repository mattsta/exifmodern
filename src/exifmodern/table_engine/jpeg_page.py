"""Show the segments of JPEG images on the page of ``-htmlDump``.

Source: ../exiftool/lib/Image/ExifTool.pm, sub ProcessJPEG where it has ``$htmlDump``.
"""

from __future__ import annotations

lazy from exifmodern.table_engine.file_page import FilePage
lazy from exifmodern.table_engine.html_dump import DumpFlag

# the marker, and the length
_MARKER_SIZE = 4


class JpegPage:
    """Shows one image. Positions are those of the data of segments, after their length."""

    def __init__(self, page: FilePage, before: int, *, is_exiv2: bool | None) -> None:
        """``before`` is how much of the same file is in front of the image.

        ``is_exiv2`` is ``None`` for segments without the start of an image.
        """
        self._page = page
        self._before = before
        if is_exiv2 is None:
            self._end = self.last_position = 0
            return
        # up to where the image was shown
        self._end = 7 if is_exiv2 else 2
        # where the data of the last segment are that has any
        self.last_position = -before
        if before:
            page.show(-before, before, "[unknown header]")
        name, marker = ("EXV", "TEM") if is_exiv2 else ("JPEG", "SOI")
        page.show(0, self._end, f"{name} header", f"{marker} Marker")

    def show_skipped(self, size: int) -> None:
        """Show what is between two segments.

        For ExifTool this is before the last segment with data, also if the next one has none.
        """
        start = self.last_position - _MARKER_SIZE
        self._page.show(start - size, size, f"[unknown {size} bytes]", flags=DumpFlag.SHORT)
        self._end = start

    def show_segment(self, position: int, size: int, meaning: str, tip: str | None = None) -> None:
        start = position - _MARKER_SIZE
        self._page.show(start, size + _MARKER_SIZE, meaning, tip, DumpFlag.SHORT)
        self._end = position + size

    def show_headers(
        self, position: int, size: int, segment: str, kind: str, header_size: int
    ) -> None:
        """Show what is before data that are shown on their own."""
        start = position - _MARKER_SIZE
        self._page.show(start, _MARKER_SIZE, f"{segment} header", f"Data size: {size} bytes")
        tip = f"{segment} data type: {kind}"
        self._page.show(position, header_size, f"{kind} header", tip)
        self._end = position + size

    def gap_before(self, position: int, header_size: int) -> tuple[int, int]:
        """Return the headers before ``position`` as a gap between data. This is in the file."""
        end = position + self._before
        return end - header_size - _MARKER_SIZE, end

    def show_short_header(self, position: int, size: int, meaning: str) -> None:
        self._page.show(position - _MARKER_SIZE, 10, meaning)
        self._end = position + size

    def show_end(self, position: int) -> None:
        """Show the image data, up to the end of the image."""
        if self._end:
            size = position - 2 - self._end
            self._page.show(self._end, size, "[JPEG Image Data]", flags=DumpFlag.SHORT)
            self._page.show(position - 2, 2, "JPEG EOI")
            self._end = 0
