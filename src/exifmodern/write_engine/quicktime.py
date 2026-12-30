"""Write files made of atoms: MOV, MP4 and their relatives, HEIC, AVIF and CR3.

Source: lib/Image/ExifTool/WriteQuickTime.pl, sub WriteMOV and the end of sub WriteQuickTime.
"""

from __future__ import annotations

lazy import re
lazy from typing import BinaryIO

lazy from exifmodern.table_engine.media_scan import Trailer, find_trailers
lazy from exifmodern.table_engine.tables import tag_table
lazy from exifmodern.table_engine.values import FileData
lazy from exifmodern.write_engine.files import copy_data
lazy from exifmodern.write_engine.groups import DirectoryMap
lazy from exifmodern.write_engine.mie import write_mie
lazy from exifmodern.write_engine.quicktime_atoms import AtomWriter, MovieChanges
lazy from exifmodern.write_engine.quicktime_media import MediaMover, MovieError
lazy from exifmodern.write_engine.tag_names import extra_rule
lazy from exifmodern.write_engine.writer import OldDirectory, Writer

_MAX_BRANDS = 100_000
_QUICKTIME_BRAND = re.compile(rb"(?:....)+qt  ", re.DOTALL)
_IMAGE_BRANDS = (b"heic", b"mif1", b"msf1", b"heix", b"hevc", b"hevx", b"avif")

# where each directory is. Those for Keys are in a Meta atom of their own there.
_MP4_MAP: DirectoryMap = {
    # tags of no special group
    "QuickTime": "ItemList",
    "ItemList": "Meta",
    "Keys": "Movie",
    "AudioKeys": "Track",
    "VideoKeys": "Track",
    "Meta": "UserData",
    "UserData": "Movie",
    "Microsoft": "UserData",
    "Movie": "MOV",
    "XMP": "MOV",
    "GSpherical": "SphericalVideoXML",
    "SphericalVideoXML": "Track",
    "Track": "Movie",
}
_IN_EXIF: DirectoryMap = {
    "IFD0": "EXIF",
    **dict.fromkeys(("IFD1", "ExifIFD", "GPS", "SubIFD", "GlobParamIFD", "PrintIM"), "IFD0"),
    "InteropIFD": "ExifIFD",
    "MakerNotes": "ExifIFD",
}
_IMAGE_MAP: DirectoryMap = {
    **_IN_EXIF,
    "Meta": "MOV",
    "ItemInformation": "Meta",
    "ItemPropertyContainer": "Meta",
    "XMP": "ItemInformation",
    "EXIF": "ItemInformation",
    "ICC_Profile": "ItemPropertyContainer",
}
# files with one "mini" box instead of all these
_MINI_MAP: DirectoryMap = {
    **_IN_EXIF,
    "Mini": "MOV",
    **dict.fromkeys(("XMP", "EXIF", "ICC_Profile"), "Mini"),
}
_MAPS: dict[str, DirectoryMap] = {
    "MOV": {**_MP4_MAP, "XMP": "UserData"},
    "MP4": _MP4_MAP,
    "HEIC": _IMAGE_MAP,
    "MIF3": _MINI_MAP,
    "CR3": {
        "Movie": "MOV",
        "XMP": "MOV",
        "UUID-Canon": "Movie",
        "ExifIFD": "UUID-Canon",
        "IFD0": "UUID-Canon",
        "GPS": "UUID-Canon",
        "UUID-Canon2": "MOV",
        "CanonVRD": "UUID-Canon2",
    },
}


def write_movie(writer: Writer, data: FileData, output: BinaryIO) -> bool:
    """Write a whole file. Return ``False`` if it does not start with an atom."""
    header = data[0:8]
    table = tag_table("Image::ExifTool::QuickTime::Main")
    size = int.from_bytes(header[:4])
    if len(header) < 8 or 1 != size < 8 or not table.tags(header[4:].decode("latin-1")):
        return False
    file_type = _type_of(data, header[4:], size)
    if file_type == "MSF3":
        writer.error("Can't currently write msf3 files")
        return True
    session = writer.session
    writer.set_file_type(session.text("TIFF_TYPE"), file_type)
    places = _MAPS[file_type]
    writer.choose_directories(
        places, "EXIF" if file_type in {"HEIC", "MIF3"} else "XMP", "QuickTime"
    )
    writer.movie = MovieChanges(places)
    session.byte_order = "MM"
    session.fields["MediaType"] = ""
    directory = OldDirectory(data=b"", length=len(data), file=data, name="MOV")
    atoms = AtomWriter(writer, directory, table, data, find_trailers(data))
    if not atoms.write():
        return True
    mover = MediaMover(writer, atoms.output, atoms.places, atoms.media)
    try:
        mover.move(writer.movie.edits or [])
    except MovieError:
        return True
    mover.check(data)
    trailers = _kept_trailers(writer, atoms.trailers)
    if writer.errors:
        # there is no use in copying a large file then
        return True
    output.write(atoms.output)
    mover.write(data, output)
    output.write(atoms.last_data)
    for trailer in trailers:
        _write_trailer(writer, data, trailer, output)
    return True


def _type_of(data: FileData, tag: bytes, size: int) -> str:
    brands = data[8:size] if tag == b"ftyp" and 12 <= size < _MAX_BRANDS else b""
    if not brands or len(brands) != size - 8 or _QUICKTIME_BRAND.match(brands):
        return "MOV"
    if brands.startswith(b"crx "):
        return "CR3"
    if brands.startswith((b"mif3", b"msf3")):
        return brands[:4].decode().upper()
    return "HEIC" if brands.startswith(_IMAGE_BRANDS) else "MP4"


def _kept_trailers(writer: Writer, trailers: list[Trailer]) -> list[Trailer]:
    """Return the trailers that are not deleted, and tell what happens to each."""
    deleted = writer.values.deleted_groups
    rule = extra_rule("Trailer")
    entry = None if rule is None else writer.values.find(rule)
    deletes_all = "Trailer" in deleted or (
        entry is not None and not (entry.values and entry.values[0] not in {"", "0"})
    )
    kept = []
    for trailer in trailers:
        if deletes_all or trailer.kind in deleted:
            writer.warn(f"Deleted {trailer.kind} trailer", 1)
            writer.changes += 1
            continue
        kept.append(trailer)
        if trailer.kind != "MIE":
            place = f"offset 0x{trailer.start:x} ({trailer.length} bytes)"
            writer.warn(f"Copying {trailer.kind} trailer from {place}", 1)
    return kept


def _write_trailer(writer: Writer, data: FileData, trailer: Trailer, output: BinaryIO) -> None:
    if trailer.kind == "MIE":
        # it goes on to the end of the file
        if not write_mie(writer, data, output, trailer.start):
            writer.error("Error writing MIE trailer")
    elif copy_data(data, trailer.start, trailer.length, output) != trailer.length:
        writer.error(f"Error copying {trailer.kind} trailer")
