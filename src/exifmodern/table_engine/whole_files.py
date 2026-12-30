"""Read files of the types whose structure the engine knows as a whole.

JPEG, TIFF-based and QuickTime-based files have entry points of their own.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Callable

lazy from exifmodern.table_engine.apple_files import read_resources, read_sidecar
lazy from exifmodern.table_engine.archive_files import read_gzip, read_rar
lazy from exifmodern.table_engine.asf import read_asf
lazy from exifmodern.table_engine.audible import read_audible
lazy from exifmodern.table_engine.audio_files import (
    read_aac,
    read_aiff,
    read_audio,
    read_dsf,
    read_wavpack,
)
lazy from exifmodern.table_engine.bigtiff import read_bigtiff
lazy from exifmodern.table_engine.bitmap_files import (
    read_bmp,
    read_dpx,
    read_icc_file,
    read_icon,
    read_itc,
    read_moi,
    read_pcx,
    read_photo_cd,
    read_pict,
    read_ppm,
)
lazy from exifmodern.table_engine.boxes import read_boxes
lazy from exifmodern.table_engine.canon_files import read_crw, read_vrd
lazy from exifmodern.table_engine.capture_one import read_settings_file
lazy from exifmodern.table_engine.directories import (
    Directory,
    process_directory,
    read_directory,
)
lazy from exifmodern.table_engine.document_files import (
    read_capture,
    read_card,
    read_html,
    read_iso,
    read_lytro,
)
lazy from exifmodern.table_engine.executables import read_executable, read_help_file
lazy from exifmodern.table_engine.file_types import (
    ONLY_TYPE,
    TEST_LENGTH,
    candidate_types,
    set_file_type,
    types_of_extension,
    unreadable_reason,
)
lazy from exifmodern.table_engine.flashpix import (
    compound_file_type,
    is_compound_file,
    read_compound_file,
)
lazy from exifmodern.table_engine.fonts import read_font
lazy from exifmodern.table_engine.garmin import read_fit
lazy from exifmodern.table_engine.image_files import (
    FITS_CARD,
    read_bpg,
    read_exr,
    read_fits,
    read_flif,
    read_float_map,
    read_gif,
    read_miff,
    read_mrc,
    read_pgf,
    read_psp,
    read_radiance,
    read_wpg,
    read_xcf,
    read_xisf,
)
lazy from exifmodern.table_engine.indesign import read_indesign
lazy from exifmodern.table_engine.jpeg import read_embedded_jpeg, read_jpeg, read_jpeg_data
lazy from exifmodern.table_engine.jpeg_segments import read_flir_file, read_flir_public_image
lazy from exifmodern.table_engine.jxl import Reconstruction, is_reconstructed, read_codestream
lazy from exifmodern.table_engine.kandao import read_kandao
lazy from exifmodern.table_engine.m2ts import read_transport_stream
lazy from exifmodern.table_engine.matroska import read_matroska
lazy from exifmodern.table_engine.mie import read_mie
lazy from exifmodern.table_engine.mpeg import read_mpeg
lazy from exifmodern.table_engine.mxf import read_mxf
lazy from exifmodern.table_engine.pdf import read_pdf
lazy from exifmodern.table_engine.photoshop import read_psd
lazy from exifmodern.table_engine.png import read_png
lazy from exifmodern.table_engine.postscript import read_postscript
lazy from exifmodern.table_engine.quicktime import read_quicktime, read_quicktime_image
lazy from exifmodern.table_engine.raw_files import (
    is_dss,
    is_raf,
    read_dss,
    read_kyocera_raw,
    read_mrw,
    read_pmp,
    read_raf,
)
lazy from exifmodern.table_engine.rawzor import read_rawzor
lazy from exifmodern.table_engine.real import read_real
lazy from exifmodern.table_engine.record_files import (
    read_czi,
    read_dicom,
    read_flash,
    read_flash_video,
    read_lif,
    read_palm,
    read_tnef,
)
lazy from exifmodern.table_engine.riff import read_riff
lazy from exifmodern.table_engine.rtf import read_rtf
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.seven_zip import read_7z
lazy from exifmodern.table_engine.shortcuts import read_lnk
lazy from exifmodern.table_engine.sigma_raw import read_x3f
lazy from exifmodern.table_engine.tables import tag_table
lazy from exifmodern.table_engine.text_files import read_text_file
lazy from exifmodern.table_engine.tiff import read_tiff, read_tiff_file
lazy from exifmodern.table_engine.torrent import read_torrent
lazy from exifmodern.table_engine.trailers import read_trailers
lazy from exifmodern.table_engine.values import ByteOrder, FileData, get_integer
lazy from exifmodern.table_engine.video_files import read_dv, read_red, read_wtv
lazy from exifmodern.table_engine.xml_files import read_json_file, read_plist_file, read_xmp_file
lazy from exifmodern.table_engine.zip_files import read_zip

# reads a file and returns whether it has the type; the last argument is its extension
type WholeFileReader = Callable[[Session, FileData, str], bool]

_JP2_HEADERS = (b"\0\0\0\x0cjP  \x0d\x0a\x87\x0a", b"\0\0\0\x0cjP\x1a\x1a\x0d\x0a\x87\x0a")
_JXL_HEADER = b"\0\0\0\x0cJXL \x0d\x0a\x87\x0a"
_BOX_FILE_TYPES = {b"jpx ": "JPX", b"jpm ": "JPM", b"jxl ": "JXL", b"jph ": "JPH"}


def _read_crw(session: Session, file: FileData, extension: str) -> bool:
    set_file_type(session, extension)
    if not read_crw(session, file):
        return False
    read_trailers(session)
    return True


def _read_vrd(session: Session, file: FileData, extension: str) -> bool:
    set_file_type(session, extension)
    if read_vrd(session, file, len(file)) is None:
        session.warn("Format error in VRD file")
    return True


def _read_dr4(session: Session, file: FileData, extension: str) -> bool:
    set_file_type(session, extension)
    data = file[0 : len(file)]
    directory = Directory(data=data, length=len(data), name="DR4")
    # if the directory is invalid, ExifTool goes on with the next type for these first bytes
    return read_directory(session, directory, tag_table("Image::ExifTool::CanonVRD::DR4"))


def _read_jpeg2000(session: Session, file: FileData, extension: str) -> bool:
    if file[0:5] == b"\xff\x4f\xff\x51\0":
        set_file_type(session, extension, "J2C")
        read_jpeg_data(session, file)
        return True
    if file[0:12] not in _JP2_HEADERS:
        return False
    _read_box_file(session, file, extension)
    return True


def _read_box_file(session: Session, file: FileData, extension: str) -> None:
    brand = file[20:24] if file[16:20] == b"ftyp" else b""
    set_file_type(session, extension, _BOX_FILE_TYPES.get(brand, ""))
    read_boxes(session, file)


def _read_jxl(session: Session, file: FileData, extension: str) -> bool:
    if file[0:12] == _JXL_HEADER:
        session.fields["IsJXL"] = 1
        if is_reconstructed(session, file):
            session.reconstruction = Reconstruction()
        _read_box_file(session, file, extension)
        return True
    if len(file) < len(_JXL_HEADER) or file[0:2] != b"\xff\x0a":
        return False
    set_file_type(session, extension, "JXL Codestream", "image/jxl", "jxl")
    if session.wants_image_hash:
        session.hash_image(file[0 : len(file)], "JXL")
    return read_codestream(session, file[0 : len(_JXL_HEADER)])


def _read_flashpix(session: Session, file: FileData, extension: str) -> bool:
    if not is_compound_file(file):
        return False
    set_file_type(session, extension, compound_file_type(extension))
    if read_compound_file(session, file):
        return True
    _remove_type(session)
    return False


def _read_mie(session: Session, file: FileData, extension: str) -> bool:
    if not re.match(rb"~[\x10\x18]\x04.0MIE", file[0:8], re.DOTALL):
        return False
    set_file_type(session, extension)
    read_mie(session, file, 0, len(file))
    return True


def _read_jumbf(session: Session, file: FileData, extension: str) -> bool:
    """Source: Jpeg2000.pm, sub ProcessJUMBF."""
    match = re.match(rb".{4}jumb\0.{3}jumd(.{4})", file[0:20], re.DOTALL)
    if match is None:
        return False
    set_file_type(session, extension, "C2PA" if match[1] == b"c2pa" else "JUMBF")
    read_boxes(session, file, 0, "JUMBF")
    return True


def _read_nikon_adjustments(session: Session, file: FileData, extension: str) -> bool:
    """Source: Nikon.pm, sub ProcessNKA."""
    size = int.from_bytes(file[0x31:0x35], "little")
    data = file[0x35 : 0x35 + size]
    if len(file) < 0x35 or len(data) < size:
        return False
    set_file_type(session, extension, "NKA", "application/x-nikon-nxstudio")
    directory = Directory(data=data, length=size, data_position=0x35)
    return process_directory(session, directory, tag_table("Image::ExifTool::XMP::XML"))


def _read_raf(session: Session, file: FileData, extension: str) -> bool:
    if not is_raf(file):
        return False
    set_file_type(session, extension)
    if read_raf(session, file):
        return True
    _remove_type(session)
    return False


def _simple(reader: Callable[[Session, FileData], bool]) -> WholeFileReader:
    """Set the type before reading. The signatures of these formats are clear enough."""

    def read(session: Session, file: FileData, extension: str) -> bool:
        told = 0 if session.verbose is None else session.verbose.length
        set_file_type(session, extension)
        if reader(session, file):
            return True
        _remove_type(session, told)
        return False

    return read


def _remove_type(session: Session, told: int | None = None) -> None:
    """Remove the type of a file again, and what was told since ``told`` lines."""
    if session.verbose is not None and told is not None:
        session.verbose.shorten(told)
    for name in ("FileType", "FileTypeExtension", "MIMEType"):
        session.remove(name)


def _read_dss(session: Session, file: FileData, extension: str) -> bool:
    if not is_dss(file):
        return False
    set_file_type(session, extension, file[1:4].decode("latin-1").upper())
    if read_dss(session, file):
        return True
    _remove_type(session)
    return False


def read_inner_file(session: Session, data: bytes, extension: str = "") -> bool:
    """Read a complete file inside another one, with its type. Return whether it is known.

    ``extension`` is that of the file around it, which ExifTool also takes for the kind of a TIFF
    file. Source: ../ExifTool.pm, sub ExtractInfo with the option ReEntry.
    """
    names = ("FILE_TYPE", "TIFF_TYPE")
    fields = {name: session.fields[name] for name in names}
    file, order, processed = session.file, session.byte_order, session.start_file(data)
    block, session.exif_block = session.exif_block, None
    position, is_read = session.exif_position, False
    for file_type in candidate_types(data[:TEST_LENGTH], ""):
        session.fields |= {"FILE_TYPE": file_type, "TIFF_TYPE": file_type}
        session.path.append(file_type)
        if file_type == "JPEG":
            is_read = _read_jpeg_file(session, data, extension)
        elif reader := whole_file_reader(file_type):
            is_read = reader(session, data, extension)
        session.path.pop()
        if is_read:
            break
    if session.exif_block is not None:
        # tags that are made from others depend on the kind of the last file with EXIF
        fields["TIFF_TYPE"] = session.fields["TIFF_TYPE"]
        session.add_exif_block()
    session.exif_block, session.exif_position = block, position
    session.stop_counting_warnings()
    session.end_file(file, processed)
    session.byte_order = order
    session.fields |= fields
    return is_read


_KNOWN_START = re.compile(rb"\xff\xd8\xff|MM\0\x2a|II\x2a\0")


def read_after_unknown_header(session: Session, file: FileData, extension: str) -> bool:
    """Look for an image that starts near the beginning of a file of an unknown type.

    Source: ../ExifTool.pm, sub ExtractInfo.
    """
    match = _KNOWN_START.search(file[0:TEST_LENGTH])
    if match is None:
        return False
    skipped, file_type = match.start(), "JPEG" if match[0].startswith(b"\xff") else "TIFF"
    session.path.clear()
    session.warn(f"Processing {file_type}-like data after unknown {skipped}-byte header")
    if session.fast_level >= ONLY_TYPE:
        return True
    session.try_type(file_type)
    data = file[skipped : len(file)]
    is_type_enough = session.fast_level == ONLY_TYPE
    if is_type_enough and file_type == "JPEG":
        return True
    if file_type == "JPEG":
        if session.verbose is not None:
            set_file_type(session, "")
        read_embedded_jpeg(session, data, skipped, shown_from=skipped)
    else:
        order: ByteOrder = "II" if data.startswith(b"II") else "MM"
        start = get_integer(data, 4, 4, order) if len(data) >= 8 else 0
        # there may be a signature after the header, so that has to be there
        if start < 8 or (start >= 16 and len(data) < 16):
            return False
        if is_type_enough:
            return True
        if session.verbose is not None:
            set_file_type(session, "")
        session.add_extra_tag("ExifByteOrder", order)
        session.fields["TIFF_TYPE"] = extension if types_of_extension(extension) else "TIFF"
        if extension == "EXIF":
            session.exif_block, session.exif_position = data, skipped
        read_tiff(session, data, skipped, file=file)
    _remove_type(session)
    if session.verbose is not None and not session.text("DOC_NUM"):
        session.verbose.say("Reset file type due to unknown header")
    return True


def _read_jpeg_file(session: Session, file: FileData, extension: str) -> bool:
    """Read an image, or the metadata of one that Exiv2 stores alone."""
    head = file[0:7]
    if head[:2] == b"\xff\x01":
        if head[2:] != b"Exiv2":
            return False
        session.fields["FILE_TYPE"] = "EXV"
    elif head[:2] not in {b"\xff\xd8", b"\xff\x4f"}:
        return False
    session.fields["TIFF_TYPE"] = "APP1"
    # one inside another file gets its type where its segments are read
    if not session.text("DOC_NUM"):
        set_file_type(session, extension)
    low = session.fields["LOW_PRIORITY_DIR"]
    session.fields["LOW_PRIORITY_DIR"] = {**(low if isinstance(low, dict) else {}), "IFD1": 1}
    return read_jpeg(session)


def _read_fits(session: Session, file: FileData, extension: str) -> bool:
    return len(file) >= FITS_CARD and _simple(read_fits)(session, file, extension)


def _read_pgf(session: Session, file: FileData, extension: str) -> bool:
    if len(file) < 24:
        return False
    set_file_type(session, extension)

    def read_image(inner: Session, data: bytes) -> None:
        if not read_inner_file(inner, data):
            inner.add_extra_tag("Error", unreadable_reason(data, extension))

    return read_pgf(session, file, read_image)


def _read_pdf(session: Session, file: FileData, extension: str) -> bool:
    return read_pdf(session, file, extension, read_inner_file)


def _read_zip(session: Session, file: FileData, extension: str) -> bool:
    def read_embedded(inner: Session, data: bytes) -> None:
        read_inner_file(inner, data, extension)

    return read_zip(session, file, extension, read_embedded)


def whole_file_reader(file_type: str) -> WholeFileReader | None:
    """Return the reader for a type of ExifTool's table of signatures.

    This is no dictionary, so that a program loads only the readers it uses.
    """
    match file_type:
        case "7Z":
            return read_7z
        case "AAC":
            return read_aac
        case "AIFF":
            return read_aiff
        case "APE" | "FLAC" | "MP3" | "MPC" | "OGG":
            return read_audio
        case "BMP":
            return read_bmp
        case "DPX":
            return read_dpx
        case "ICC":
            return read_icc_file
        case "ICO":
            return read_icon
        case "ITC":
            return read_itc
        case "MOI":
            return read_moi
        case "PCD":
            return read_photo_cd
        case "PCX":
            return read_pcx
        case "PICT":
            return read_pict
        case "PPM":
            return read_ppm
        case "BPG":
            return _simple(read_bpg)
        case "COS":
            return read_settings_file
        case "CRW":
            return _read_crw
        case "CZI":
            return read_czi
        case "DICOM":
            return read_dicom
        case "DR4":
            return _read_dr4
        case "DSF":
            return read_dsf
        case "DSS":
            return _read_dss
        case "EPS" | "PS":
            return read_postscript
        case "EXR":
            return _simple(read_exr)
        case "FIT":
            return _simple(read_fit)
        case "FITS":
            return _read_fits
        case "FLIF":
            return _simple(read_flif)
        case "FLV":
            return _simple(read_flash_video)
        case "Font":
            return read_font
        case "FPX":
            return _read_flashpix
        case "GIF":
            return _simple(read_gif)
        case "GZIP":
            return read_gzip
        case "RAR":
            return read_rar
        case "HDR":
            return _simple(read_radiance)
        case "HTML":
            return read_html
        case "ISO":
            return read_iso
        case "JP2":
            return _read_jpeg2000
        case "JSON":
            return read_json_file
        case "JXL":
            return _read_jxl
        case "AA":
            return read_audible
        case "LIF":
            return read_lif
        case "FLIR":
            return read_flir_file
        case "FPF":
            return read_flir_public_image
        case "IND":
            return read_indesign
        case "KVAR":
            return read_kandao
        case "LFP":
            return _simple(read_lytro)
        case "LNK":
            return read_lnk
        case "MIE":
            return _read_mie
        case "MIFF":
            return _simple(read_miff)
        case "MPEG":
            return read_mpeg
        case "MRC":
            return _simple(read_mrc)
        case "MRW":
            return _simple(read_mrw)
        case "PCAP":
            return read_capture
        case "PDB":
            return read_palm
        case "PFM2":
            return read_float_map
        case "PGF":
            return _read_pgf
        case "PLIST":
            return read_plist_file
        case "PMP":
            return _simple(read_pmp)
        case "PNG":
            return read_png
        case "PSD":
            return read_psd
        case "PSP":
            return _simple(read_psp)
        case "RAF":
            return _read_raf
        case "RAW":
            return read_kyocera_raw
        case "Real":
            return read_real
        case "RIFF":
            return read_riff
        case "RTF":
            return _simple(read_rtf)
        case "SWF":
            return _simple(read_flash)
        case "TNEF":
            return _simple(read_tnef)
        case "Torrent":
            return read_torrent
        case "R3D":
            return read_red
        case "WTV":
            return read_wtv
        case "DV":
            return read_dv
        case "JUMBF":
            return _read_jumbf
        case "NKA":
            return _read_nikon_adjustments
        case "QTIF":
            return read_quicktime_image
        case "MacOS":
            return read_sidecar
        case "RWZ":
            return read_rawzor
        case "RSRC":
            return read_resources
        case "ASF":
            return read_asf
        case "MKV":
            return read_matroska
        case "MXF":
            return read_mxf
        case "M2TS":
            return read_transport_stream
        case "JPEG" | "EXV":
            return _read_jpeg_file
        case "EXIF" | "ORF" | "TIFF":
            return read_tiff_file
        case "MOV":
            return read_quicktime
        case "BTF":
            return read_bigtiff
        case "CHM":
            return read_help_file
        case "EXE":
            return read_executable
        case "AI" | "PDF":
            return _read_pdf
        case "TXT":
            return read_text_file
        case "VCard":
            return read_card
        case "VRD":
            return _read_vrd
        case "WPG":
            return _simple(read_wpg)
        case "WV":
            return read_wavpack
        case "X3F":
            return _simple(read_x3f)
        case "XCF":
            return _simple(read_xcf)
        case "XISF":
            return _simple(read_xisf)
        case "XMP":
            return read_xmp_file
        case "ZIP":
            return _read_zip
    return None
