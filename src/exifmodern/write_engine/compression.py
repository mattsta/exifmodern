"""Compress data to the same bytes as the zlib modules of Perl."""

from __future__ import annotations

lazy import zlib

# Compress::Zlib and IO::Compress use the most memory that zlib can. Python does not.
_MEMORY_LEVEL = 9


def deflate(data: bytes, *, has_header: bool = True) -> bytes:
    """Return compressed data. Without ``has_header``, it is what Perl's rawdeflate makes."""
    bits = zlib.MAX_WBITS if has_header else -zlib.MAX_WBITS
    packer = zlib.compressobj(zlib.Z_DEFAULT_COMPRESSION, zlib.DEFLATED, bits, _MEMORY_LEVEL)
    return packer.compress(data) + packer.flush()


def inflate(data: bytes) -> bytes | None:
    """Return the data that was compressed, or ``None`` if it is damaged or not complete."""
    unpacker = zlib.decompressobj()
    try:
        content = unpacker.decompress(data)
    except zlib.error:
        return None
    return content if unpacker.eof else None
