"""Which groups of tags can be written or deleted, and what goes with them.

Source: the lists at the start of lib/Image/ExifTool/Writer.pl.
"""

from __future__ import annotations

# the groups to write a tag to if nobody says otherwise, the first ones first
DEFAULT_WRITE_GROUPS = (
    *("EXIF", "IPTC", "XMP", "MakerNotes", "QuickTime", "Photoshop", "ICC_Profile"),
    *("CanonVRD", "Adobe"),
)

DELETABLE_GROUPS = tuple(
    [
        "Adobe",
        "AFCP",
        "APP0",
        "APP1",
        "APP2",
        "APP3",
        "APP4",
        "APP5",
        "APP6",
        "APP7",
        "APP8",
        "APP9",
        "APP10",
        "APP11",
        "APP12",
        "APP13",
        "APP14",
        "APP15",
        "AROT",
        "AudioKeys",
        "CanonVRD",
        "CIFF",
        "Ducky",
        "EXIF",
        "ExifIFD",
        "File",
        "FlashPix",
        "FotoStation",
        "GlobParamIFD",
        "GPS",
        "ICC_Profile",
        "IFD0",
        "IFD1",
        "Insta360",
        "InteropIFD",
        "IPTC",
        "ItemList",
        "iTunes",
        "JFIF",
        "Jpeg2000",
        "JUMBF",
        "Keys",
        "MakerNotes",
        "Meta",
        "MetaIFD",
        "Microsoft",
        "MIE",
        "MPF",
        "Nextbase",
        "NikonApp",
        "NikonCapture",
        "PDF",
        "PDF-update",
        "PhotoMechanic",
        "Photoshop",
        "PNG",
        "PNG-pHYs",
        "PrintIM",
        "QuickTime",
        "RMETA",
        "RSRC",
        "SEAL",
        "SubIFD",
        "Trailer",
        "UserData",
        "VideoKeys",
        "Vivo",
        "XML",
        "XML-*",
        "XMP",
        "XMP-*",
    ]
)
# groups in family 2, whose tags can be deleted
DELETABLE_GROUPS_2 = tuple(
    [
        "Audio",
        "Author",
        "Camera",
        "Document",
        "ExifTool",
        "Image",
        "Location",
        "Other",
        "Preview",
        "Printing",
        "Time",
        "Video",
    ]
)
FAMILY_2_GROUPS = frozenset(name.lower() for name in (*DELETABLE_GROUPS_2, "Unknown"))
# groups that go with another one when that is deleted
DELETED_WITH = {
    "QuickTime": ("ItemList", "UserData", "Keys"),
    "XMP": ("XMP-*",),
    "XML": ("XML-*",),
    "SEAL": ("XMP-SEAL",),
}
# groups that stay when everything is deleted
KEPT_GROUPS = frozenset({"IFD1", "SubIFD", "InteropIFD", "GlobParamIFD", "PDF-update", "Adobe"})
# directories that are only emptied
PERMANENT_DIRECTORIES = frozenset({"QuickTime", "Jpeg2000"})
# the new values of these groups go as well when a group is deleted
REMOVED_WITH = {
    "IFD0": ("EXIF", "MakerNotes"),
    "EXIF": ("MakerNotes",),
    "ExifIFD": ("MakerNotes", "InteropIFD"),
    # a CanonVRD block can be added again
    "Trailer": ("CanonVRD",),
}
# groups that cannot be deleted as a whole when another one is kept
EXCLUDED_WITH = {
    "EXIF": tuple(
        [
            "IFD0",
            "IFD1",
            "ExifIFD",
            "GPS",
            "MakerNotes",
            "GlobParamIFD",
            "InteropIFD",
            "PrintIM",
            "SubIFD",
        ]
    ),
    **dict.fromkeys(
        ("IFD0", "IFD1", "ExifIFD", "GPS", "MakerNotes", "InteropIFD", "GlobParamIFD", "PrintIM"),
        ("EXIF",),
    ),
    "CIFF": ("MakerNotes",),
    **dict.fromkeys(("AFCP", "FotoStation", "CanonVRD", "PhotoMechanic", "MIE"), ("Trailer",)),
    "QuickTime": ("ItemList", "UserData", "Keys"),
}

# groups that are called something else where they are looked for
WANTED_GROUP_NAMES = {"ciff": "canonraw"}
# groups whose tags say themselves where they are written, whatever was asked for
GROUPS_WITH_OWN_PLACE = {
    "EXIF": "ExifIFD",
    "Meta": "MetaIFD",
    "File": "Comment",
    "MIE": "MIE",
    "APP14": "APP14",
}
# directories of EXIF and Meta by their names in lower case
EXIF_DIRECTORIES = {
    "gps": "GPS",
    "exififd": "ExifIFD",
    "subifd": "SubIFD",
    "globparamifd": "GlobParamIFD",
    "interopifd": "InteropIFD",
    "previewifd": "PreviewIFD",
    "metaifd": "MetaIFD",
    "makernotes": "MakerNotes",
}
# families of groups that tags for all groups may be written to
GENERAL_GROUPS = frozenset({"exif", "makernotes"})

type DirectoryMap = dict[str, str | tuple[str, ...]]

# the directories that a directory may be in, the usual one first. Others are in the file itself.
_EXIF_MAP: DirectoryMap = {
    "IFD1": "IFD0",
    "EXIF": "IFD0",
    "ExifIFD": "IFD0",
    "GPS": "IFD0",
    "SubIFD": "IFD0",
    "GlobParamIFD": "IFD0",
    "PrintIM": "IFD0",
    "InteropIFD": "ExifIFD",
    "MakerNotes": "ExifIFD",
}
_EXIF_MAP["NikonCapture"] = "MakerNotes"
_TIFF_MAP: DirectoryMap = {
    "IFD0": "TIFF",
    "IFD1": "IFD0",
    **dict.fromkeys(
        [
            "XMP",
            "ICC_Profile",
            "ExifIFD",
            "GPS",
            "SubIFD",
            "GlobParamIFD",
            "PrintIM",
            "IPTC",
            "Photoshop",
            "SEAL",
        ],
        "IFD0",
    ),
    "InteropIFD": "ExifIFD",
    "MakerNotes": "ExifIFD",
    "CanonVRD": "MakerNotes",
    "NikonCapture": "MakerNotes",
    "PhaseOne": "MakerNotes",
}
JPEG_MAP: DirectoryMap = {
    **_EXIF_MAP,
    "JFIF": "APP0",
    "CIFF": "APP0",
    "IFD0": "APP1",
    "XMP": "APP1",
    "ICC_Profile": "APP2",
    "FlashPix": "APP2",
    "MPF": "APP2",
    "Meta": "APP3",
    "MetaIFD": "Meta",
    "RMETA": "APP5",
    "SEAL": ("APP8", "APP9"),
    "AROT": "APP10",
    "JUMBF": "APP11",
    "Ducky": "APP12",
    "Photoshop": "APP13",
    "Adobe": "APP14",
    "IPTC": "Photoshop",
    "MakerNotes": ("ExifIFD", "CIFF"),
    "CanonVRD": "MakerNotes",
    "NikonCapture": "MakerNotes",
    "Comment": "COM",
}
# by the type of the file. Other types bring their own.
DIRECTORY_MAPS: dict[str, DirectoryMap] = {
    "JPEG": JPEG_MAP,
    "EXV": JPEG_MAP,
    "TIFF": _TIFF_MAP,
    "ORF": _TIFF_MAP,
    "RAW": _TIFF_MAP,
    "EXIF": _EXIF_MAP,
}
# where EXIF is in images whose files are lists of chunks or boxes. Each has a map of its own that
# begins with this one.
CHUNK_EXIF_MAP: DirectoryMap = {
    **dict.fromkeys(("IFD1", "ExifIFD", "GPS", "SubIFD", "GlobParamIFD", "PrintIM"), "IFD0"),
    **dict.fromkeys(("InteropIFD", "MakerNotes"), "ExifIFD"),
}
