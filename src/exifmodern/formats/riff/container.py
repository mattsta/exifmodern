"""List the chunks of RIFF files: WAV, AVI and WebP. Only their headers are read."""

from __future__ import annotations

lazy from pathlib import Path
lazy from typing import BinaryIO

lazy from exifmodern.json_types import JsonArray, JsonObject

RIFF_SIGNATURES = (b"RIFF", b"RF64")
_FAMILIES = {b"WAVE": "WAV", b"AVI ": "AVI", b"WEBP": "WEBP"}
_HEADER_SIZE = 12
_CHUNK_HEADER_SIZE = 8
_LIST_TYPE_SIZE = 4

# what a writer does with a chunk, and what kind of metadata it has
type _Use = tuple[str, str]
_USES_OF_LISTS: dict[bytes, _Use] = {
    b"INFO": ("route_list_info_metadata", "info"),
    b"exif": ("route_list_exif_metadata", "riff_exif"),
    b"movi": ("preserve_media", "media"),
}
_USES: dict[bytes, _Use] = {
    b"_PMX": ("route_xmp_metadata", "xmp"),
    b"XMP ": ("route_xmp_metadata", "xmp"),
    b"EXIF": ("route_exif_metadata", "exif"),
    b"id3 ": ("route_id3_metadata", "id3"),
    b"ID3 ": ("route_id3_metadata", "id3"),
    b"C2PA": ("route_c2pa_metadata", "c2pa"),
    b"data": ("preserve_media", "media"),
    b"JUNK": ("preserve_padding", "unknown"),
    b"PAD ": ("preserve_padding", "unknown"),
    b"LIST": ("preserve_container", "unknown"),
}


def build_riff_inspection(path: Path, file_type: str) -> JsonObject:
    """Return the header and the chunks of a file, and what is wrong with them."""
    size = path.stat().st_size
    with path.open("rb") as file:
        header = file.read(_HEADER_SIZE)
        chunks, gates = _chunks(file, size)
    form_type = header[8:12]
    family = _FAMILIES.get(form_type, "unknown")
    declared = int.from_bytes(header[4:8], "little")
    return {
        "chunks": chunks,
        "file_type": file_type,
        "output_emission_gates": gates,
        "signature_validation": {
            "actual_file_size": size,
            "declared_file_size": declared + 8,
            "declared_size": declared,
            "declared_size_matches_file": declared + 8 == size,
            "declared_size_relation": _size_relation(declared + 8, size),
            "family": family,
            "form_type": _text(form_type),
            "is_rf64": header.startswith(b"RF64"),
            "is_supported_reader_variant": family != "unknown",
            "reason": "unsupported_riff_form_type" if family == "unknown" else None,
            "signature": _text(header[:4]),
        },
        "status": "unsupported" if gates or family == "unknown" else "planned",
    }


def _size_relation(declared: int, size: int) -> str:
    if declared == size:
        return "matches_file"
    return "declares_less_than_file" if declared < size else "declares_more_than_file"


def _chunks(file: BinaryIO, size: int) -> tuple[JsonArray, JsonArray]:
    chunks: JsonArray = []
    offset = _HEADER_SIZE
    while offset + _CHUNK_HEADER_SIZE <= size:
        file.seek(offset)
        header = file.read(_CHUNK_HEADER_SIZE)
        chunk_id, length = header[:4], int.from_bytes(header[4:], "little")
        start = offset + _CHUNK_HEADER_SIZE
        padding = length & 1
        if start + length > size:
            reason = f"Chunk {_text(chunk_id)} declares {length} payload bytes."
            return chunks, [{"code": "truncated_riff_chunk", "reason": reason}]
        if start + length + padding > size:
            reason = f"Odd-sized chunk {_text(chunk_id)} has no padding byte."
            return chunks, [{"code": "missing_odd_chunk_padding", "reason": reason}]
        list_type = b""
        if chunk_id == b"LIST" and length >= _LIST_TYPE_SIZE:
            list_type = file.read(_LIST_TYPE_SIZE)
        action, family = _USES_OF_LISTS.get(list_type) or _USES.get(
            chunk_id, ("preserve_unknown", "unknown")
        )
        chunks.append(
            {
                "action": action,
                "chunk_id": _text(chunk_id),
                "chunk_start_offset": offset,
                "effective_id": _text(chunk_id) + (f"_{_text(list_type)}" if list_type else ""),
                "encoded_length": _CHUNK_HEADER_SIZE + length + padding,
                "index": len(chunks),
                "list_type": _text(list_type) if list_type else None,
                "metadata_family": family,
                "padded_end_offset": start + length + padding,
                "padding_length": padding,
                "payload_body_length": length - len(list_type),
                "payload_body_offset": start + len(list_type),
                "payload_length": length,
                "payload_offset": start,
                "preservation_required": action.startswith("preserve"),
            }
        )
        offset = start + length + padding
    if offset != size:
        reason = "Trailing bytes are not enough to form a RIFF chunk header."
        return chunks, [{"code": "trailing_partial_chunk_header", "reason": reason}]
    return chunks, []


def _text(name: bytes) -> str:
    return name.decode("ascii", "replace")
