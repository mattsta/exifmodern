"""Which function reads the directories of a table, by the name of ExifTool's own."""

from __future__ import annotations

lazy from exifmodern.table_engine import (
    adobe_dng,
    audible,
    audio_files,
    boxes,
    camera_streams,
    canon_files,
    canon_lens_corrections,
    dashcams,
    djvu,
    executables,
    flashpix,
    free_gps,
    gm,
    google,
    id3,
    image_files,
    insta360,
    jxl,
    leaf,
    ligo_gps,
    maker_notes,
    metadata_blocks,
    microsoft,
    misb,
    nikon,
    photoshop,
    plist,
    postscript,
    protobuf,
    quicktime,
    quicktime_samples,
    raw_files,
    real,
    record_files,
    riff,
    riff_dashcams,
    seal,
    shortcuts,
    sigma_raw,
    sony,
    structured_data,
    timed_text,
    vendor_readers,
)
lazy from exifmodern.table_engine.apple_files import process_attributes, process_resources
lazy from exifmodern.table_engine.asf import asf_reader
lazy from exifmodern.table_engine.binary_data import process_binary_data
lazy from exifmodern.table_engine.directories import Reader
lazy from exifmodern.table_engine.exif_directory import process_exif, process_tiff_ifd
lazy from exifmodern.table_engine.jpeg_segments import SEGMENT_READERS
lazy from exifmodern.table_engine.kandao import process_kandao
lazy from exifmodern.table_engine.mini import process_mini
lazy from exifmodern.table_engine.mxf import process_local_set, process_primer
lazy from exifmodern.table_engine.tiff import (
    process_jpg_from_raw,
    process_sub_tiff,
    process_tiff,
)
lazy from exifmodern.table_engine.trailers import process_samsung_box
lazy from exifmodern.table_engine.video_files import process_wtv_metadata
lazy from exifmodern.table_engine.xmp import process_spherical, process_xmp

_PREFIX = "Image::ExifTool::"


def find_reader(name: str) -> Reader | None:
    """Return a reader. This is not a table, because that would load every module at once."""
    match name.removeprefix(_PREFIX):
        case "ProcessBinaryData":
            return process_binary_data
        case "APP12::ProcessAPP12":
            return vendor_readers.process_app12
        case "CBOR::ProcessCBOR":
            return structured_data.process_cbor
        case "ProcessTIFF":
            return process_tiff
        case "Canon::ProcessCMT3":
            return canon_files.process_raw_maker_notes
        case "Canon::ProcessCTMD":
            return quicktime_samples.process_canon_timed_metadata
        case "Canon::ProcessExifInfo":
            return quicktime_samples.process_canon_exif_info
        case "Canon::ProcessFilters":
            return vendor_readers.process_canon_filters
        case "Canon::ProcessSerialData":
            return vendor_readers.process_canon_serial_data
        case "Canon::ProcessVignettingCorr":
            return canon_lens_corrections.process_lens_corrections
        case "CanonVRD::ProcessDR4":
            return canon_files.process_dr4
        case "CanonVRD::ProcessEditData":
            return canon_files.process_edit_data
        case "CanonVRD::ProcessIHL":
            return canon_files.process_ihl
        case "CanonVRD::ProcessIHLExif":
            return canon_files.process_ihl_exif
        case "CanonCustom::ProcessCanonCustom":
            return vendor_readers.process_canon_custom
        case "CanonCustom::ProcessCanonCustom2":
            return vendor_readers.process_canon_custom2
        case "DNG::ProcessAdobeData":
            return adobe_dng.process_adobe_data
        case "DNG::ProcessAdobeCRW":
            return adobe_dng.process_adobe_crw
        case "DNG::ProcessAdobeMRW":
            return adobe_dng.process_adobe_mrw
        case "DNG::ProcessAdobeRAF":
            return adobe_dng.process_adobe_raf
        case "DNG::ProcessOriginalRaw":
            return adobe_dng.process_original_raw
        case "DNG::ProcessAdobeIFD":
            return adobe_dng.process_adobe_ifd
        case "DNG::ProcessAdobeSR2":
            return adobe_dng.process_adobe_sr2
        case "Exif::ProcessExif":
            return process_exif
        case "Exif::ProcessTiffIFD":
            return process_tiff_ifd
        case "ProcessSubTIFF":
            return process_sub_tiff
        case "EXE::ProcessUAPI8":
            return executables.process_package
        case "FujiFilm::ProcessFaceRec":
            return vendor_readers.process_face_rec
        case "HP::ProcessHP":
            return vendor_readers.process_hp
        case "HP::ProcessTDHD":
            return vendor_readers.process_tdhd
        case "FlashPix::ProcessCommentBy":
            return flashpix.process_comment_by
        case "FlashPix::ProcessContents":
            return flashpix.process_contents
        case "FlashPix::ProcessFPX":
            return flashpix.process_compound_file
        case "FlashPix::ProcessLastSavedBy":
            return flashpix.process_last_saved_by
        case "FlashPix::ProcessProperties":
            return flashpix.process_properties
        case "FlashPix::ProcessWordDocument":
            return flashpix.process_word_document
        case "Google::ProcessHDRP":
            return google.process_hdrp
        case "JSON::ProcessJSON":
            return structured_data.process_json
        case "Jpeg2000::ProcessBrotli":
            return boxes.process_brotli
        case "Jpeg2000::ProcessJUMB":
            return boxes.process_jumb
        case "Jpeg2000::ProcessJUMD":
            return boxes.process_jumd
        case "Jpeg2000::ProcessJpeg2000Box":
            return boxes.process_boxes
        case "JXL::ProcessJXLCodestream":
            return jxl.process_codestream
        case "JXL::Process_jbrd":
            return jxl.process_reconstruction
        case "Mini::Process_mini":
            return process_mini
        case "FujiFilm::ProcessMRAW":
            return raw_files.process_m_raw
        case "MinoltaRaw::ProcessMRW":
            return raw_files.process_mrw
        case "PLIST::ProcessPLIST":
            return plist.process_plist
        case "RIFF::ProcessChunks":
            return riff.process_chunks
        case "RIFF::ProcessSGLT":
            return riff_dashcams.process_sglt
        case "RIFF::ProcessSLLT":
            return riff_dashcams.process_sllt
        case "RIFF::ProcessLucas":
            return riff_dashcams.process_lucas
        case "RIFF::ProcessStreamData":
            return riff.process_stream_data
        case "Audible::ProcessAudible_meta":
            return audible.process_audible_meta
        case "Audible::ProcessAudible_cvrx":
            return audible.process_audible_cvrx
        case "AIFF::ProcessComment":
            return audio_files.process_aiff_comments
        case "DjVu::ProcessAnt":
            return djvu.process_annotations
        case "DjVu::ProcessBZZ":
            return djvu.process_compressed_annotations
        case "FLAC::ProcessBitStream":
            return audio_files.process_bit_stream
        case "Vorbis::ProcessComments":
            return audio_files.process_vorbis_comments
        case "ID3::ProcessGEOB":
            return id3.process_object
        case "ID3::ProcessID3":
            return id3.process_id3_quietly
        case "ID3::ProcessID3Dir":
            return id3.process_id3
        case "ID3::ProcessPrivate":
            return id3.process_private
        case "ID3::ProcessSynText":
            return id3.process_timed_text
        case "LNK::ProcessItemID":
            return shortcuts.process_item_ids
        case "LNK::ProcessLinkInfo":
            return shortcuts.process_link_info
        case "LNK::ProcessURI":
            return shortcuts.process_link_target
        case "Flash::ProcessMeta":
            return record_files.process_flash_metadata
        case "TNEF::ProcessProps":
            return record_files.process_mail_properties
        case "Real::ProcessRealMeta":
            return real.process_metadata
        case "Real::ProcessRealProperties":
            return real.process_properties
        case "PostScript::ProcessPS":
            return postscript.process_postscript
        case "GIMP::ProcessParasites":
            return image_files.process_parasites
        case "PSP::ProcessExtData":
            return image_files.process_psp_extension
        case "SigmaRaw::ProcessX3FHeader":
            return sigma_raw.process_header
        case "SigmaRaw::ProcessX3FProperties":
            return sigma_raw.process_properties
        case "Protobuf::ProcessProtobuf":
            return protobuf.process_protobuf
        case "JVC::ProcessJVCText":
            return vendor_readers.process_jvc_text
        case "Kodak::ProcessKodakIFD":
            return vendor_readers.process_kodak_ifd
        case "Kodak::ProcessKodakText":
            return vendor_readers.process_kodak_text
        case "Kodak::ProcessPose":
            return camera_streams.process_pose
        case "Leaf::ProcessLeaf":
            return leaf.process_leaf
        case "MISB::ProcessKLV":
            return misb.process_klv
        case "MakerNotes::FixLeicaBase":
            return maker_notes.fix_leica_base
        case "MakerNotes::ProcessCanon":
            return maker_notes.process_canon
        case "MakerNotes::ProcessGE2":
            return vendor_readers.process_ge2
        case "MakerNotes::ProcessKodakPatch":
            return vendor_readers.process_kodak_patch
        case "MakerNotes::ProcessUnknown":
            return maker_notes.process_unknown
        case "MakerNotes::ProcessUnknownOrPreview":
            return maker_notes.process_unknown_or_preview
        case "Nikon::ProcessNikon":
            return nikon.process_nikon
        case "Nikon::ProcessNikonAVI":
            return nikon.process_nikon_avi
        case "Microsoft::ProcessXtra":
            return microsoft.process_xtra
        case "Nikon::ProcessNikonCaptureEditVersions":
            return nikon.process_capture_versions
        case "Nikon::ProcessNikonCaptureOffsets":
            return nikon.process_capture_offsets
        case "Nikon::ProcessNikonEncrypted":
            return nikon.process_nikon_encrypted
        case "Nikon::ProcessNikonMOV":
            return nikon.process_nikon_mov
        case "NikonCapture::ProcessNikonCapture":
            return nikon.process_nikon_capture
        case "NikonSettings::ProcessNikonSettings":
            return nikon.process_nikon_settings
        case "Parrot::Process_mett":
            return camera_streams.process_mett
        case "PLIST::ProcessBinaryPLIST":
            return plist.process_binary_plist
        case "Panasonic::ProcessLeicaLEIC":
            return vendor_readers.process_leica_leic
        case "PanasonicRaw::ProcessDistortionInfo":
            return vendor_readers.process_distortion
        case "PanasonicRaw::ProcessJpgFromRaw":
            return process_jpg_from_raw
        case "PhaseOne::ProcessPhaseOne":
            return vendor_readers.process_phase_one
        case "PrintIM::ProcessPrintIM":
            return vendor_readers.process_print_im
        case "Qualcomm::ProcessQualcomm":
            return vendor_readers.process_qualcomm
        case "QuickTime::ProcessEncodingParams":
            return quicktime.process_encoding_parameters
        case "QuickTime::Process_3gf":
            return dashcams.process_3gf
        case "QuickTime::Process_gdat":
            return dashcams.process_gdat
        case "QuickTime::Process_gps0":
            return dashcams.process_gps0
        case "QuickTime::Process_gsen":
            return dashcams.process_gsen
        case "QuickTime::Process_nbmt":
            return timed_text.process_nbmt
        case "QuickTime::Process_text":
            return timed_text.process_text
        case "QuickTime::Process_tx3g":
            return timed_text.process_tx3g
        case "QuickTime::Process360Fly":
            return dashcams.process_360_fly
        case "QuickTime::ProcessCAMM":
            return dashcams.process_camm
        case "QuickTime::ProcessFMAS":
            return dashcams.process_fmas
        case "QuickTime::ProcessFreeGPS":
            return free_gps.process_free_gps
        case "QuickTime::ProcessGarminGPS":
            return dashcams.process_garmin_gps
        case "QuickTime::ProcessInsta360":
            return insta360.process_insta360
        case "QuickTime::ProcessKenwood":
            return dashcams.process_kenwood
        case "QuickTime::ProcessTTAD":
            return dashcams.process_ttad
        case "QuickTime::ProcessWolfbox":
            return dashcams.process_wolfbox
        case "LigoGPS::ProcessGKU":
            return ligo_gps.process_gku
        case "LigoGPS::ProcessLigoGPS":
            return ligo_gps.process_ligo_gps
        case "LigoGPS::ProcessLigoJSON":
            return ligo_gps.process_ligo_json
        case "QuickTime::ProcessHybrid":
            return quicktime.process_hybrid
        case "QuickTime::ProcessKeys":
            return quicktime.process_keys
        case "QuickTime::ProcessMetaKeys":
            return quicktime_samples.process_timed_keys
        case "QuickTime::Process_mebx":
            return quicktime_samples.process_mebx
        case "QuickTime::ProcessMOV":
            return quicktime.process_mov
        case "QuickTime::ProcessMetaData":
            return quicktime.process_meta_data
        case "QuickTime::ProcessNextbase":
            return quicktime.process_nextbase
        case "QuickTime::ProcessRights":
            return quicktime.process_rights
        case "QuickTime::ProcessSampleDesc":
            return quicktime.process_sample_description
        case "Ricoh::ProcessRicohRDT":
            return vendor_readers.process_ricoh_rdt
        case "Ricoh::ProcessRicohText":
            return vendor_readers.process_ricoh_text
        case "Samsung::ProcessINFO":
            return vendor_readers.process_samsung_info
        case "Samsung::ProcessSamsung":
            return process_samsung_box
        case "Samsung::ProcessSamsungIFD":
            return vendor_readers.process_samsung_ifd
        case "Samsung::ProcessSamsungMeta":
            return vendor_readers.process_samsung_meta
        case "Sony::ProcessEnciphered":
            return sony.process_enciphered
        case "Sony::ProcessMoreInfo":
            return sony.process_more_info
        case "Sony::ProcessSonyPIC":
            return sony.process_sony_pic
        case "Sony::Process_rtmd":
            return camera_streams.process_rtmd
        case "Sony::ProcessSR2":
            return sony.process_sr2
        case "Sony::ProcessSRF":
            return sony.process_srf
        case "ICC_Profile::ProcessICC_Profile":
            return metadata_blocks.process_icc_profile
        case "ICC_Profile::ProcessMetadata":
            return metadata_blocks.process_icc_metadata
        case "IPTC::ProcessIPTC":
            return metadata_blocks.process_iptc
        case "Photoshop::ProcessAnnotations":
            return photoshop.process_annotations
        case "Photoshop::ProcessChannelOptions":
            return metadata_blocks.process_channel_options
        case "Photoshop::ProcessDocumentData":
            return photoshop.process_document_data
        case "Photoshop::ProcessLayers":
            return photoshop.process_layers
        case "Photoshop::ProcessPhotoshop":
            return metadata_blocks.process_photoshop
        case "GM::Process_mrld":
            return gm.process_dictionary
        case "GM::Process_mrlv":
            return gm.process_values
        case "GM::Process_marl":
            return gm.process_samples
        case "Kandao::ProcessKandao":
            return process_kandao
        case "RSRC::ProcessRSRC":
            return process_resources
        case "MacOS::ProcessATTR":
            return process_attributes
        case "MXF::ProcessLocalSet":
            return process_local_set
        case "MXF::ProcessPrimer":
            return process_primer
        case "WTV::ProcessMetadata":
            return process_wtv_metadata
        case "XMP::ProcessSEAL":
            return seal.process_seal
        case "XMP::ProcessGSpherical":
            return process_spherical
        case "XMP::ProcessXMP":
            return process_xmp
        case other if other.startswith("ASF::"):
            return asf_reader(other.removeprefix("ASF::"))
        case other:
            return SEGMENT_READERS.get(other)
