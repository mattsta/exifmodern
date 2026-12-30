"""Which function writes the directories of a table, by the name of ExifTool's own."""

from __future__ import annotations

lazy from collections.abc import Callable

lazy from exifmodern.table_engine.tables import TagTable
lazy from exifmodern.write_engine import (
    adobe_dng,
    canon,
    nikon,
    phase_one,
    sony,
    vendor_writers,
)
lazy from exifmodern.write_engine.binary_data import write_binary_data
lazy from exifmodern.write_engine.canon_raw import write_canon_raw
lazy from exifmodern.write_engine.canon_vrd import (
    write_canon_dr4,
    write_canon_vrd,
    write_dr4,
    write_edit_data,
)
lazy from exifmodern.write_engine.ducky import write_ducky
lazy from exifmodern.write_engine.exif import write_exif, write_profile
lazy from exifmodern.write_engine.icc_profile import write_icc_profile
lazy from exifmodern.write_engine.iptc import write_iptc
lazy from exifmodern.write_engine.jpeg import write_loose_segments
lazy from exifmodern.write_engine.jpeg2000 import write_boxes, write_brotli
lazy from exifmodern.write_engine.maker_notes import write_unknown_or_preview
lazy from exifmodern.write_engine.microsoft import write_xtra
lazy from exifmodern.write_engine.mini import write_mini
lazy from exifmodern.write_engine.photoshop import write_photoshop
lazy from exifmodern.write_engine.quicktime_atoms import write_atoms
lazy from exifmodern.write_engine.quicktime_keys import write_keys
lazy from exifmodern.write_engine.raw_files import write_jpg_from_raw, write_mrw
lazy from exifmodern.write_engine.tiff import write_tiff
lazy from exifmodern.write_engine.writer import OldDirectory, Writer
lazy from exifmodern.write_engine.xmp import write_spherical_video, write_xmp

# returns the new data: none to delete the directory, or None after an error
type DirectoryWriter = Callable[[Writer, OldDirectory, TagTable], bytes | None]

_PREFIX = "Image::ExifTool::"


def find_writer(name: str) -> DirectoryWriter | None:
    """Return a writer. This is not a table, because that would load every module at once."""
    match name.removeprefix(_PREFIX):
        case "WriteBinaryData":
            return write_binary_data
        case "Exif::WriteExif":
            return write_exif
        case "Exif::ProcessTiffIFD":
            return write_profile
        case "Canon::WriteCanon":
            return canon.write_canon
        case "CanonCustom::WriteCanonCustom":
            return canon.write_canon_custom
        case "CanonCustom::WriteCanonCustom2":
            return canon.write_canon_custom2
        case "Canon::WriteVignettingCorr":
            return canon.write_lens_corrections
        case "DNG::WriteAdobeStuff":
            return adobe_dng.write_adobe_data
        case "DNG::ProcessAdobeMakN":
            return adobe_dng.write_adobe_maker_notes
        case "DNG::ProcessAdobeCRW":
            return adobe_dng.write_adobe_crw
        case "DNG::ProcessAdobeMRW":
            return adobe_dng.write_adobe_mrw
        case "Kodak::WriteKodakIFD":
            return vendor_writers.write_kodak_ifd
        case "MakerNotes::WriteUnknownOrPreview":
            return write_unknown_or_preview
        case "Nikon::ProcessNikon":
            return nikon.write_nikon
        case "Nikon::ProcessNikonEncrypted":
            return nikon.write_nikon_encrypted
        case "NikonCapture::WriteNikonCapture":
            return nikon.write_nikon_capture
        case "PanasonicRaw::WriteDistortionInfo":
            return vendor_writers.write_distortion_info
        case "PhaseOne::WritePhaseOne":
            return phase_one.write_phase_one
        case "Samsung::WriteSTMN":
            return vendor_writers.write_samsung_stmn
        case "Sony::ProcessMoreInfo":
            return sony.write_more_info
        case "Sony::WriteEnciphered":
            return sony.write_enciphered
        case "Sony::WriteSR2":
            return sony.write_sr2
        case "MinoltaRaw::WriteMRW":
            return write_mrw
        case "PanasonicRaw::WriteJpgFromRaw":
            return write_jpg_from_raw
        case "WriteJPEG":
            return write_loose_segments
        case "WriteTIFF":
            return write_tiff
        case "CanonRaw::WriteCanonRaw":
            return write_canon_raw
        case "CanonVRD::WriteCanonVRD":
            return write_canon_vrd
        case "CanonVRD::WriteCanonDR4":
            return write_canon_dr4
        case "CanonVRD::ProcessEditData":
            return write_edit_data
        case "CanonVRD::ProcessDR4":
            return write_dr4
        case "IPTC::WriteIPTC":
            return write_iptc
        case "Photoshop::WritePhotoshop":
            return write_photoshop
        case "ICC_Profile::WriteICC_Profile":
            return write_icc_profile
        case "APP12::WriteDucky":
            return write_ducky
        case "DummyWriteProc":
            return _keep
        case (
            "DNG::ProcessAdobeIFD"
            | "DNG::ProcessAdobeRAF"
            | "DNG::ProcessAdobeSR2"
            | "Exif::Main/50459/WriteProc"
            | "Nikon::Main/3603/WriteProc"
        ):
            # ExifTool cannot write these either, and keeps them
            return _write_nothing
        case "Jpeg2000::ProcessJpeg2000Box":
            return write_boxes
        case "Jpeg2000::ProcessBrotli":
            return write_brotli
        case "Mini::Write_mini":
            return write_mini
        case "Microsoft::WriteXtra":
            return write_xtra
        case "QuickTime::WriteKeys":
            return write_keys
        case "QuickTime::WriteNextbase":
            return _write_nextbase
        case "QuickTime::WriteQuickTime":
            return write_atoms
        case "XMP::WriteXMP":
            return write_xmp
        case "XMP::WriteGSpherical":
            return write_spherical_video
    return None


def _keep(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Source: sub DummyWriteProc."""
    return b"1"


def _write_nothing(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    return None


def _write_nextbase(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """The data of these cameras can only be deleted. Source: sub WriteNextbase."""
    if "Nextbase" not in writer.values.deleted_groups:
        return directory.data
    writer.changes += 1
    return b""
