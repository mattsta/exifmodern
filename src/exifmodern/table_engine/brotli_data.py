"""Data that Brotli has compressed, in JPEG XL files and WOFF2 fonts.

The results are those of the Perl modules IO::Compress::Brotli and IO::Uncompress::Brotli.
"""

from __future__ import annotations

lazy import warnings
lazy from collections.abc import Iterator
lazy from contextlib import contextmanager

lazy import brotli

# ExifTool uncompresses no more than this
LARGEST = 100_000_000
# what ExifTool writes for no data
_NO_DATA = b"\x3b"
_CHUNK = 4096


@contextmanager
def _without_import_warning() -> Iterator[None]:
    """The package is loaded when it is needed first.

    A Python without a global lock then warns that it uses one from now on.
    """
    with warnings.catch_warnings(action="ignore", category=RuntimeWarning):
        yield


def compressed(data: bytes) -> bytes:
    """Return data as a Brotli stream. Source: sub bro."""
    if not data:
        return _NO_DATA
    with _without_import_warning():
        return brotli.compress(data)


def uncompressed(data: bytes, limit: int = LARGEST) -> bytes | None:
    """Return the content of a Brotli stream. Source: sub unbro.

    There is none if the stream is damaged or not complete, or if the content is larger than
    ``limit``. What comes after the end of the stream does not matter.
    """
    with _without_import_warning():
        try:
            decoder = brotli.Decompressor()
            content = decoder.process(data, output_buffer_limit=limit + 1)
        except brotli.error:
            return _before_error(data, limit)
        return content if decoder.is_finished() and len(content) <= limit else None


def _before_error(data: bytes, limit: int) -> bytes | None:
    """Return the content if a stream is complete, and only what comes after it is no part of it.

    The decoder does not tell that apart from a damaged stream. So it gets the data in parts, and
    the part with the error byte by byte.
    """
    position = 0
    for size in (_CHUNK, 1):
        decoder = brotli.Decompressor()
        parts = [decoder.process(data[:position], output_buffer_limit=limit + 1)]
        length = len(parts[0])
        try:
            while not decoder.is_finished() and length <= limit and position < len(data):
                part = data[position : position + size]
                parts.append(decoder.process(part, output_buffer_limit=limit + 1 - length))
                length += len(parts[-1])
                position += size
        except brotli.error:
            continue
        return b"".join(parts) if decoder.is_finished() and length <= limit else None
    return None
