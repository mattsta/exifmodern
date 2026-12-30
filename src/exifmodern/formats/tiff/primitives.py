"""Minimal TIFF/EXIF parsing utilities for early JPEG APP1 read slices."""

from __future__ import annotations

lazy import math
lazy import re
lazy from fractions import Fraction
lazy from typing import Literal

lazy from exifmodern.exiftool_compat.exif import print_fraction
lazy from exifmodern.json_types import JsonObject, JsonValue
lazy from exifmodern.light_dataclasses import dataclass

type Endian = Literal["little", "big"]
type TagId = int
type TiffValue = int | str | bytes | Fraction | list[int] | list[Fraction | None] | None
type NumericTiffValue = int | Fraction
type TagNameMap = dict[TagId, str]
type DecodedTags = JsonObject


# TIFF, Panasonic RW2, Olympus ORF (two) and DNG camera profiles
TIFF_MAGIC_NUMBERS = frozenset({0x2A, 0x55, 0x4F52, 0x5352, 0x4352})

COPYRIGHT_TAG = 0x8298
# Exif.pm removes trailing white space from these.
RIGHT_TRIMMED_TAGS = frozenset({"Make", "Model", "Software", "Artist"})

TIFF_TYPE_BYTE = 1
TIFF_TYPE_ASCII = 2
TIFF_TYPE_SHORT = 3
TIFF_TYPE_LONG = 4
TIFF_TYPE_RATIONAL = 5
TIFF_TYPE_UNDEFINED = 7
TIFF_TYPE_SLONG = 9
TIFF_TYPE_SRATIONAL = 10
TIFF_TYPE_DOUBLE = 12

TYPE_SIZES = {
    TIFF_TYPE_BYTE: 1,
    TIFF_TYPE_ASCII: 1,
    TIFF_TYPE_SHORT: 2,
    TIFF_TYPE_LONG: 4,
    TIFF_TYPE_RATIONAL: 8,
    TIFF_TYPE_UNDEFINED: 1,
    TIFF_TYPE_SLONG: 4,
    TIFF_TYPE_SRATIONAL: 8,
    TIFF_TYPE_DOUBLE: 8,
}

IFD0_TAGS = {
    0x010E: "ImageDescription",
    0x010F: "Make",
    0x0110: "Model",
    0x0112: "Orientation",
    0x011A: "XResolution",
    0x011B: "YResolution",
    0x0128: "ResolutionUnit",
    0x0131: "Software",
    0x0132: "ModifyDate",
    0x013B: "Artist",
    0x013C: "HostComputer",
    0x0213: "YCbCrPositioning",
    0x0214: "ReferenceBlackWhite",
    0x8769: "ExifIFDPointer",
    0x8825: "GPSInfoIFDPointer",
    0x8298: "Copyright",
}

IFD1_TAGS = {
    0x0103: "Compression",
    0x0112: "Orientation",
    0x011A: "XResolution",
    0x011B: "YResolution",
    0x0128: "ResolutionUnit",
    0x0213: "YCbCrPositioning",
    0x0201: "ThumbnailOffset",
    0x0202: "ThumbnailLength",
}

EXIF_IFD_TAGS = {
    0x829A: "ExposureTime",
    0x829D: "FNumber",
    0x8822: "ExposureProgram",
    0x8827: "ISO",
    0x8830: "SensitivityType",
    0x8831: "StandardOutputSensitivity",
    0x9000: "ExifVersion",
    0x9010: "OffsetTime",
    0x9011: "OffsetTimeOriginal",
    0x9012: "OffsetTimeDigitized",
    0x9003: "DateTimeOriginal",
    0x9004: "CreateDate",
    0x9101: "ComponentsConfiguration",
    0x9102: "CompressedBitsPerPixel",
    0x9201: "ShutterSpeedValue",
    0x9202: "ApertureValue",
    0x9203: "BrightnessValue",
    0x9204: "ExposureCompensation",
    0x9205: "MaxApertureValue",
    0x9207: "MeteringMode",
    0x9208: "LightSource",
    0x9209: "Flash",
    0x920D: "Noise",
    0x920A: "FocalLength",
    0x9214: "SubjectArea",
    0x9286: "UserComment",
    0x9290: "SubSecTime",
    0x9291: "SubSecTimeOriginal",
    0x9292: "SubSecTimeDigitized",
    0xA000: "FlashpixVersion",
    0xA001: "ColorSpace",
    0xA002: "ExifImageWidth",
    0xA003: "ExifImageHeight",
    0xA20E: "FocalPlaneXResolution",
    0xA20F: "FocalPlaneYResolution",
    0xA210: "FocalPlaneResolutionUnit",
    0xA217: "SensingMethod",
    0xA406: "SceneCaptureType",
    0xA300: "FileSource",
    0xA301: "SceneType",
    0xA401: "CustomRendered",
    0xA402: "ExposureMode",
    0xA403: "WhiteBalance",
    0xA404: "DigitalZoomRatio",
    0xA405: "FocalLengthIn35mmFormat",
    0xA432: "LensInfo",
    0xA433: "LensMake",
    0xA434: "LensModel",
    0xA407: "GainControl",
    0xA408: "Contrast",
    0xA409: "Saturation",
    0xA40A: "Sharpness",
    0xA430: "OwnerName",
    0xA431: "SerialNumber",
    0x9405: "CameraElevationAngle",
}

GPS_IFD_TAGS = {
    0x0000: "GPSVersionID",
    0x0001: "GPSLatitudeRef",
    0x0002: "GPSLatitude",
    0x0003: "GPSLongitudeRef",
    0x0004: "GPSLongitude",
    0x0005: "GPSAltitudeRef",
    0x0006: "GPSAltitude",
    0x0007: "GPSTimeStamp",
    0x000A: "GPSMeasureMode",
    0x000B: "GPSDOP",
    0x000C: "GPSSpeedRef",
    0x000D: "GPSSpeed",
    0x000E: "GPSTrackRef",
    0x000F: "GPSTrack",
    0x0010: "GPSImgDirectionRef",
    0x0011: "GPSImgDirection",
    0x0012: "GPSMapDatum",
    0x0017: "GPSDestBearingRef",
    0x0018: "GPSDestBearing",
    0x001D: "GPSDateStamp",
    0x001F: "GPSHPositioningError",
}

ORIENTATION_PRINT = {
    1: "Horizontal (normal)",
    2: "Mirror horizontal",
    3: "Rotate 180",
    4: "Mirror vertical",
    5: "Mirror horizontal and rotate 270 CW",
    6: "Rotate 90 CW",
    7: "Mirror horizontal and rotate 90 CW",
    8: "Rotate 270 CW",
}

RESOLUTION_UNIT_PRINT = {
    1: "None",
    2: "inches",
    3: "cm",
}

COLOR_SPACE_PRINT = {
    1: "sRGB",
    0xFFFF: "Uncalibrated",
}

EXPOSURE_PROGRAM_PRINT = {
    0: "Not Defined",
    1: "Manual",
    2: "Program AE",
    3: "Aperture-priority AE",
    4: "Shutter speed priority AE",
    5: "Creative (Slow speed)",
    6: "Action (High speed)",
    7: "Portrait",
    8: "Landscape",
}

SENSITIVITY_TYPE_PRINT = {
    0: "Unknown",
    1: "Standard Output Sensitivity",
    2: "Recommended Exposure Index",
    3: "ISO Speed",
    4: "Standard Output Sensitivity and Recommended Exposure Index",
    5: "Standard Output Sensitivity and ISO Speed",
    6: "Recommended Exposure Index and ISO Speed",
    7: "Standard Output Sensitivity, Recommended Exposure Index and ISO Speed",
}

METERING_MODE_PRINT = {
    0: "Unknown",
    1: "Average",
    2: "Center-weighted average",
    3: "Spot",
    4: "Multi-spot",
    5: "Multi-segment",
    6: "Partial",
    255: "Other",
}

LIGHT_SOURCE_PRINT = {
    0: "Unknown",
    1: "Daylight",
    2: "Fluorescent",
    3: "Tungsten (Incandescent)",
    4: "Flash",
    9: "Fine Weather",
    10: "Cloudy",
    11: "Shade",
    12: "Daylight Fluorescent",
    13: "Day White Fluorescent",
    14: "Cool White Fluorescent",
    15: "White Fluorescent",
    17: "Standard Light A",
    18: "Standard Light B",
    19: "Standard Light C",
    20: "D55",
    21: "D65",
    22: "D75",
    23: "D50",
    24: "ISO Studio Tungsten",
    255: "Other",
}

GAIN_CONTROL_PRINT = {
    0: "None",
    1: "Low gain up",
    2: "High gain up",
    3: "Low gain down",
    4: "High gain down",
}

NORMAL_LOW_HIGH_PRINT = {
    0: "Normal",
    1: "Low",
    2: "High",
}

SHARPNESS_PRINT = {
    0: "Normal",
    1: "Soft",
    2: "Hard",
}

FLASH_PRINT = {
    0x0000: "No Flash",
    0x0001: "Fired",
    0x0005: "Fired, Return not detected",
    0x0007: "Fired, Return detected",
    0x0008: "On, Did not fire",
    0x0009: "On, Fired",
    0x000D: "On, Return not detected",
    0x000F: "On, Return detected",
    0x0010: "Off, Did not fire",
    0x0018: "Auto, Did not fire",
    0x0019: "Auto, Fired",
    0x001D: "Auto, Fired, Return not detected",
    0x001F: "Auto, Fired, Return detected",
    0x0020: "No flash function",
    0x0041: "Fired, Red-eye reduction",
}

COMPRESSION_PRINT = {
    1: "Uncompressed",
    6: "JPEG (old-style)",
}

YCBCR_POSITIONING_PRINT = {
    1: "Centered",
    2: "Co-sited",
}

SENSING_METHOD_PRINT = {
    1: "Not defined",
    2: "One-chip color area",
    3: "Two-chip color area",
    4: "Three-chip color area",
    5: "Color sequential area",
    7: "Trilinear",
    8: "Color sequential linear",
}

SCENE_CAPTURE_TYPE_PRINT = {
    0: "Standard",
    1: "Landscape",
    2: "Portrait",
    3: "Night",
    4: "Other",
}

FILE_SOURCE_PRINT = {
    0: "Unknown (0)",
    3: "Digital Camera",
}

SCENE_TYPE_PRINT = {
    0: "Unknown (0)",
    1: "Directly photographed",
}

CUSTOM_RENDERED_PRINT = {
    0: "Normal",
    1: "Custom",
}

EXPOSURE_MODE_PRINT = {
    0: "Auto",
    1: "Manual",
    2: "Auto bracket",
}

WHITE_BALANCE_PRINT = {
    0: "Auto",
    1: "Manual",
}

COMPONENT_CONFIGURATION_PRINT = {
    0: "-",
    1: "Y",
    2: "Cb",
    3: "Cr",
    4: "R",
    5: "G",
    6: "B",
}

GPS_ALTITUDE_REF_PRINT = {
    0: "Above Sea Level",
    1: "Below Sea Level",
    2: "Positive Sea Level (sea-level ref)",
    3: "Negative Sea Level (sea-level ref)",
}

GPS_SPEED_REF_PRINT = {
    "K": "km/h",
    "M": "mph",
    "N": "knots",
}

GPS_NORTH_REF_PRINT = {
    "M": "Magnetic North",
    "T": "True North",
}


@dataclass(frozen=True)
class TiffHeader:
    byte_order: str
    endian: Endian
    first_ifd_offset: int


@dataclass(frozen=True)
class IfdEntry:
    tag_id: int
    field_type: int
    count: int
    value_offset: int
    entry_offset: int


@dataclass(frozen=True)
class Ifd:
    offset: int
    entries: list[IfdEntry]
    next_ifd_offset: int


def parse_tiff_header(data: bytes) -> TiffHeader:
    if len(data) < 8:
        raise ValueError("Truncated TIFF header")
    marker = data[:2]
    if marker == b"II":
        endian: Endian = "little"
        byte_order = "Little-endian (Intel, II)"
    elif marker == b"MM":
        endian = "big"
        byte_order = "Big-endian (Motorola, MM)"
    else:
        raise ValueError("Invalid TIFF byte-order marker")
    magic = read_u16(data, 2, endian)
    if magic not in TIFF_MAGIC_NUMBERS:
        raise ValueError(f"Invalid TIFF magic: {magic}")
    first_ifd_offset = read_u32(data, 4, endian)
    return TiffHeader(
        byte_order=byte_order,
        endian=endian,
        first_ifd_offset=first_ifd_offset,
    )


def parse_ifd(data: bytes, offset: int, endian: Endian) -> Ifd:
    if offset + 2 > len(data):
        raise ValueError(f"Truncated IFD entry count at offset {offset}")
    entry_count = read_u16(data, offset, endian)
    entries_start = offset + 2
    entries_end = entries_start + entry_count * 12
    next_offset_position = entries_end
    if next_offset_position + 4 > len(data):
        raise ValueError(f"Truncated IFD entries at offset {offset}")

    entries = []
    for index in range(entry_count):
        entry_offset = entries_start + index * 12
        entries.append(
            IfdEntry(
                tag_id=read_u16(data, entry_offset, endian),
                field_type=read_u16(data, entry_offset + 2, endian),
                count=read_u32(data, entry_offset + 4, endian),
                value_offset=read_u32(data, entry_offset + 8, endian),
                entry_offset=entry_offset,
            )
        )
    return Ifd(
        offset=offset,
        entries=entries,
        next_ifd_offset=read_u32(data, next_offset_position, endian),
    )


def read_named_ifd_values(
    data: bytes,
    ifd: Ifd,
    endian: Endian,
    tag_names: TagNameMap,
) -> DecodedTags:
    values: DecodedTags = {}
    for entry in ifd.entries:
        name = tag_names.get(entry.tag_id)
        if not name:
            continue
        try:
            raw_value = read_entry_value(data, entry, endian)
        except ValueError:
            continue  # one unreadable value must not hide the others
        values[name] = print_value(name, raw_value)
    return values


def inspect_ifd0(data: bytes) -> JsonObject:
    header = parse_tiff_header(data)
    ifd0 = parse_ifd(data, header.first_ifd_offset, header.endian)
    exif_ifd = None
    ifd1 = None
    gps_ifd = None
    exif_ifd_values: DecodedTags = {}
    ifd1_values: DecodedTags = {}
    gps_ifd_values: DecodedTags = {}
    ifd0_values = read_named_ifd_values(data, ifd0, header.endian, IFD0_TAGS)
    if ifd0.next_ifd_offset:
        ifd1 = parse_ifd(data, ifd0.next_ifd_offset, header.endian)
        ifd1_values = read_named_ifd_values(data, ifd1, header.endian, IFD1_TAGS)
    exif_offset = ifd0_values.get("ExifIFDPointer")
    if isinstance(exif_offset, int):
        exif_ifd = parse_ifd(data, exif_offset, header.endian)
        exif_ifd_values = read_named_ifd_values(
            data,
            exif_ifd,
            header.endian,
            EXIF_IFD_TAGS,
        )
    gps_offset = ifd0_values.get("GPSInfoIFDPointer")
    if isinstance(gps_offset, int):
        gps_ifd = parse_ifd(data, gps_offset, header.endian)
        gps_ifd_values = read_named_ifd_values(
            data,
            gps_ifd,
            header.endian,
            GPS_IFD_TAGS,
        )
    return {
        "byte_order": header.byte_order,
        "first_ifd_offset": header.first_ifd_offset,
        "ifd0_offset": ifd0.offset,
        "ifd0_entry_count": len(ifd0.entries),
        "next_ifd_offset": ifd0.next_ifd_offset,
        "ifd0_values": ifd0_values,
        "ifd0_entries": [
            {
                "tag_id": f"0x{entry.tag_id:04X}",
                "tag_name": IFD0_TAGS.get(entry.tag_id),
                "field_type": entry.field_type,
                "count": entry.count,
                "value_offset": entry.value_offset,
                "entry_offset": entry.entry_offset,
            }
            for entry in ifd0.entries
        ],
        "ifd1_offset": ifd1.offset if ifd1 else None,
        "ifd1_entry_count": len(ifd1.entries) if ifd1 else 0,
        "ifd1_values": ifd1_values,
        "ifd1_entries": [
            {
                "tag_id": f"0x{entry.tag_id:04X}",
                "tag_name": IFD1_TAGS.get(entry.tag_id),
                "field_type": entry.field_type,
                "count": entry.count,
                "value_offset": entry.value_offset,
                "entry_offset": entry.entry_offset,
            }
            for entry in ifd1.entries
        ]
        if ifd1
        else [],
        "exif_ifd_offset": exif_ifd.offset if exif_ifd else None,
        "exif_ifd_entry_count": len(exif_ifd.entries) if exif_ifd else 0,
        "exif_ifd_values": exif_ifd_values,
        "exif_ifd_entries": [
            {
                "tag_id": f"0x{entry.tag_id:04X}",
                "tag_name": EXIF_IFD_TAGS.get(entry.tag_id),
                "field_type": entry.field_type,
                "count": entry.count,
                "value_offset": entry.value_offset,
                "entry_offset": entry.entry_offset,
            }
            for entry in exif_ifd.entries
        ]
        if exif_ifd
        else [],
        "gps_ifd_offset": gps_ifd.offset if gps_ifd else None,
        "gps_ifd_entry_count": len(gps_ifd.entries) if gps_ifd else 0,
        "gps_ifd_values": gps_ifd_values,
        "gps_ifd_entries": [
            {
                "tag_id": f"0x{entry.tag_id:04X}",
                "tag_name": GPS_IFD_TAGS.get(entry.tag_id),
                "field_type": entry.field_type,
                "count": entry.count,
                "value_offset": entry.value_offset,
                "entry_offset": entry.entry_offset,
            }
            for entry in gps_ifd.entries
        ]
        if gps_ifd
        else [],
    }


def read_entry_value(data: bytes, entry: IfdEntry, endian: Endian) -> TiffValue:
    field_size = TYPE_SIZES.get(entry.field_type)
    if field_size is None:
        raise ValueError(f"Unsupported TIFF field type: {entry.field_type}")
    byte_count = field_size * entry.count
    if byte_count <= 4:
        raw = entry.value_offset.to_bytes(4, endian)[:byte_count]
    else:
        value_start = entry.value_offset
        value_end = value_start + byte_count
        if value_end > len(data):
            raise ValueError(f"Truncated TIFF value at offset {value_start}")
        raw = data[value_start:value_end]

    if entry.field_type == TIFF_TYPE_ASCII:
        return _ascii_text(entry.tag_id, raw)
    if entry.field_type == TIFF_TYPE_SHORT:
        values = [read_u16(raw, index * 2, endian) for index in range(entry.count)]
        return values[0] if entry.count == 1 else values
    if entry.field_type == TIFF_TYPE_LONG:
        values = [read_u32(raw, index * 4, endian) for index in range(entry.count)]
        return values[0] if entry.count == 1 else values
    if entry.field_type == TIFF_TYPE_SLONG:
        values = [read_s32(raw, index * 4, endian) for index in range(entry.count)]
        return values[0] if entry.count == 1 else values
    if entry.field_type == TIFF_TYPE_RATIONAL:
        rational_values: list[Fraction | None] = []
        for index in range(entry.count):
            item_offset = index * 8
            numerator = read_u32(raw, item_offset, endian)
            denominator = read_u32(raw, item_offset + 4, endian)
            rational_values.append(Fraction(numerator, denominator) if denominator else None)
        return rational_values[0] if entry.count == 1 else rational_values
    if entry.field_type == TIFF_TYPE_SRATIONAL:
        srational_values: list[Fraction | None] = []
        for index in range(entry.count):
            item_offset = index * 8
            numerator = read_s32(raw, item_offset, endian)
            denominator = read_s32(raw, item_offset + 4, endian)
            srational_values.append(Fraction(numerator, denominator) if denominator else None)
        return srational_values[0] if entry.count == 1 else srational_values
    if entry.field_type == TIFF_TYPE_UNDEFINED:
        return raw
    if entry.field_type == TIFF_TYPE_BYTE:
        return raw[0] if entry.count == 1 else list(raw)
    if entry.field_type == TIFF_TYPE_DOUBLE:
        return raw
    raise ValueError(f"Unsupported TIFF field type: {entry.field_type}")


def _ascii_text(tag_id: int, raw: bytes) -> str:
    """Decode a string, which ends at its first NUL.

    Copyright may hold a photographer and an editor with a NUL between them. ExifTool
    shows them on two lines, each without trailing blanks.
    """
    text = raw.decode("utf-8", errors="replace")
    if tag_id != COPYRIGHT_TAG:
        return text.partition("\0")[0]
    photographer, _, editor = text.partition("\0")
    lines = (photographer.rstrip(" "), editor.partition("\0")[0].rstrip(" "))
    return "\n".join(lines).removesuffix("\n")


def _number_or_undef(value: int | Fraction | None) -> str:
    if value is None:
        return "undef"
    return str(rational_number(value) if isinstance(value, Fraction) else value)


def rational_number(value: Fraction) -> int | float:
    """The number ExifTool holds for a rational, which has 10 significant digits."""
    if value.denominator == 1:
        return value.numerator
    return float(f"{float(value):.10g}")


def print_value(name: str, value: TiffValue) -> JsonValue:
    if name == "Orientation" and isinstance(value, int):
        return ORIENTATION_PRINT.get(value, value)
    if name in {"ResolutionUnit", "FocalPlaneResolutionUnit"} and isinstance(value, int):
        return RESOLUTION_UNIT_PRINT.get(value, value)
    if name == "Compression" and isinstance(value, int):
        return COMPRESSION_PRINT.get(value, value)
    if name == "YCbCrPositioning" and isinstance(value, int):
        return YCBCR_POSITIONING_PRINT.get(value, value)
    if name == "ColorSpace" and isinstance(value, int):
        return COLOR_SPACE_PRINT.get(value, value)
    if name == "UserComment" and isinstance(value, bytes):
        return print_exif_user_comment(value)
    if name == "ExposureProgram" and isinstance(value, int):
        return EXPOSURE_PROGRAM_PRINT.get(value, value)
    if name == "SensitivityType" and isinstance(value, int):
        return SENSITIVITY_TYPE_PRINT.get(value, f"Unknown ({value})")
    if name == "MeteringMode" and isinstance(value, int):
        return METERING_MODE_PRINT.get(value, value)
    if name == "LightSource" and isinstance(value, int):
        return LIGHT_SOURCE_PRINT.get(value, f"Unknown ({value})")
    if name == "Flash" and isinstance(value, int):
        return FLASH_PRINT.get(value, value)
    if name == "SensingMethod" and isinstance(value, int):
        return SENSING_METHOD_PRINT.get(value, value)
    if name == "SceneCaptureType" and isinstance(value, int):
        return SCENE_CAPTURE_TYPE_PRINT.get(value, value)
    if name == "CustomRendered" and isinstance(value, int):
        return CUSTOM_RENDERED_PRINT.get(value, value)
    if name == "ExposureMode" and isinstance(value, int):
        return EXPOSURE_MODE_PRINT.get(value, value)
    if name == "WhiteBalance" and isinstance(value, int):
        return WHITE_BALANCE_PRINT.get(value, value)
    if name == "DigitalZoomRatio" and isinstance(value, Fraction):
        return value.numerator if value.denominator == 1 else float(value)
    if name == "GainControl" and isinstance(value, int):
        return GAIN_CONTROL_PRINT.get(value, value)
    if name in {"Contrast", "Saturation"} and isinstance(value, int):
        return NORMAL_LOW_HIGH_PRINT.get(value, value)
    if name == "Sharpness" and isinstance(value, int):
        return SHARPNESS_PRINT.get(value, value)
    if name in {"ExifVersion", "FlashpixVersion"} and isinstance(value, bytes):
        return value.decode("ascii", errors="replace")
    if name == "ComponentsConfiguration" and isinstance(value, bytes):
        return components_configuration_print(value)
    if name == "FileSource" and isinstance(value, bytes) and value:
        return FILE_SOURCE_PRINT.get(value[0], value[0])
    if name == "SceneType" and isinstance(value, bytes) and value:
        return SCENE_TYPE_PRINT.get(value[0], value[0])
    if name == "GPSVersionID" and isinstance(value, list):
        return ".".join(str(item) for item in value)
    if name in {"GPSLatitudeRef", "GPSLongitudeRef"} and isinstance(value, str):
        return gps_ref_print(value)
    if name in {"GPSLatitude", "GPSLongitude"} and isinstance(value, list):
        return gps_coordinate_print(value)
    if name == "GPSAltitudeRef" and isinstance(value, int):
        return GPS_ALTITUDE_REF_PRINT.get(value, value)
    if name == "GPSAltitude" and isinstance(value, Fraction):
        return f"{gps_altitude_number(value)} m"
    if name == "GPSHPositioningError" and isinstance(value, Fraction):
        return f"{gps_altitude_number(value)} m"
    if name in {"GPSTrack", "GPSImgDirection", "GPSDestBearing"} and isinstance(value, Fraction):
        return gps_direction_number(value)
    if name == "GPSTimeStamp" and isinstance(value, list):
        return gps_time_print(value)
    if name == "GPSMeasureMode" and isinstance(value, str):
        return value.rstrip("\x00")
    if name == "GPSSpeedRef" and isinstance(value, str):
        return GPS_SPEED_REF_PRINT.get(value.upper(), value)
    if name in {"GPSTrackRef", "GPSImgDirectionRef", "GPSDestBearingRef"} and isinstance(
        value, str
    ):
        return GPS_NORTH_REF_PRINT.get(value.upper(), value)
    if name == "ShutterSpeedValue" and isinstance(value, Fraction):
        return print_shutter_speed(value)
    if name == "ExposureTime" and isinstance(value, Fraction):
        return print_exposure_time(value)
    if name == "FNumber" and isinstance(value, Fraction):
        return print_f_number(value)
    if name in {"ApertureValue", "MaxApertureValue"} and isinstance(value, Fraction):
        exponent = float(value) / 2
        return round_half_up(math.pow(2, exponent), 1) if exponent < 1000 else "Inf"
    if name == "BrightnessValue" and isinstance(value, Fraction):
        return round_half_up(float(value), 9)
    if name == "ExposureCompensation" and isinstance(value, Fraction):
        return print_exposure_compensation(value)
    if name == "FocalLength" and isinstance(value, Fraction):
        return f"{float(value):.1f} mm"
    if name == "FocalLengthIn35mmFormat" and isinstance(value, int):
        return f"{value} mm"
    if name == "LensInfo" and isinstance(value, list):
        return print_lens_info(value)
    if name == "SubjectArea" and isinstance(value, list):
        return " ".join(str(item) for item in value)
    if name in {"SubSecTime", "SubSecTimeOriginal", "SubSecTimeDigitized"} and isinstance(
        value,
        str,
    ):
        return value
    if name == "ReferenceBlackWhite" and isinstance(value, list):
        return reference_black_white_print(value)
    if isinstance(value, Fraction):
        return rational_number(value)
    if isinstance(value, str) and name in RIGHT_TRIMMED_TAGS:
        return value.rstrip()
    if isinstance(value, (str, int)) or value is None:
        return value
    # damaged files can have any type and count here
    if isinstance(value, bytes):
        return value.partition(b"\0")[0].decode("utf-8", errors="replace")
    return " ".join(_number_or_undef(item) for item in value)


def print_exif_user_comment(value: bytes) -> str:
    if len(value) >= 8 and value[:8] in {
        b"ASCII\x00\x00\x00",
        b"\x00\x00\x00\x00\x00\x00\x00\x00",
    }:
        return value[8:].split(b"\x00", 1)[0].decode("utf-8", errors="replace")
    return value.decode("utf-8", errors="replace")


def gps_altitude_number(value: Fraction) -> str:
    if value.denominator == 1:
        return str(value.numerator)
    return f"{float(value):.10g}"


def gps_direction_number(value: Fraction) -> float | int:
    if value.denominator == 1:
        return value.numerator
    return float(f"{float(value):.10g}")


def reference_black_white_print(value: list[int] | list[Fraction | None]) -> str:
    numbers = numeric_tiff_values(value)
    if numbers is None:
        return " ".join("" if item is None else str(item) for item in value)
    rendered_values: list[str] = []
    for item in numbers:
        if isinstance(item, int):
            rendered_values.append(str(item))
        elif item.denominator == 1:
            rendered_values.append(str(item.numerator))
        else:
            rendered_values.append(str(float(item)))
    return " ".join(rendered_values)


def print_exposure_compensation(value: Fraction) -> int | str:
    """Print like ExifTool's ``PrintFraction``: ``+2/3``, ``-1`` or ``+0.7``."""
    printed = str(print_fraction(rational_number(value)))
    return int(printed) if re.fullmatch(r"0|-[1-9]\d*", printed) else printed


def print_f_number(value: Fraction) -> float:
    raw_value = float(value)
    digits = 2 if raw_value < 1 else 1
    return round_half_up(raw_value, digits)


def components_configuration_print(value: bytes) -> str:
    return ", ".join(COMPONENT_CONFIGURATION_PRINT.get(item, str(item)) for item in value)


def gps_ref_print(value: str) -> str:
    return {
        "N": "North",
        "S": "South",
        "E": "East",
        "W": "West",
    }.get(value, value)


def gps_coordinate_print(value: list[int] | list[Fraction | None]) -> str:
    numbers = numeric_tiff_values(value)
    if numbers is None:
        return ", ".join("" if item is None else str(item) for item in value)
    if len(numbers) != 3:
        return ", ".join(str(item) for item in numbers)
    degrees, raw_minutes, raw_seconds = numbers
    minutes = int(raw_minutes)
    seconds = (float(raw_minutes) - minutes) * 60 + float(raw_seconds)
    return f"{int(degrees)} deg {minutes}' {seconds:.2f}\""


def gps_time_print(value: list[int] | list[Fraction | None]) -> str:
    numbers = numeric_tiff_values(value)
    if numbers is None:
        return ":".join("" if item is None else str(item) for item in value)
    if len(numbers) != 3:
        return ":".join(str(item) for item in numbers)
    hours, minutes, seconds = numbers
    return f"{int(hours):02d}:{int(minutes):02d}:{gps_seconds_print(seconds)}"


def gps_seconds_print(value: NumericTiffValue) -> str:
    if isinstance(value, int) or value.denominator == 1:
        return f"{int(value):02d}"
    rendered = f"{float(value):05.2f}".rstrip("0").rstrip(".")
    return rendered if len(rendered.split(".", 1)[0]) == 2 else f"0{rendered}"


def print_lens_info(value: list[int] | list[Fraction | None]) -> str:
    numbers = numeric_tiff_values(value)
    if numbers is None or len(numbers) != 4:
        return " ".join("" if item is None else str(item) for item in value)
    short_focal, long_focal, short_aperture, long_aperture = numbers
    focal = lens_range_print(short_focal, long_focal, "mm")
    aperture = lens_range_print(short_aperture, long_aperture, "")
    return f"{focal} f/{aperture}"


def lens_range_print(start: NumericTiffValue, end: NumericTiffValue, suffix: str) -> str:
    start_text = lens_number_print(start)
    end_text = lens_number_print(end)
    if start_text == end_text:
        return f"{start_text}{suffix}"
    return f"{start_text}-{end_text}{suffix}"


def lens_number_print(value: NumericTiffValue) -> str:
    rendered = f"{float(value):.2f}".rstrip("0").rstrip(".")
    if "." not in rendered:
        return rendered
    if len(rendered.split(".", 1)[1]) == 1:
        return f"{rendered}0".rstrip("0")
    return rendered


def numeric_tiff_values(value: list[int] | list[Fraction | None]) -> list[NumericTiffValue] | None:
    numbers: list[NumericTiffValue] = []
    for item in value:
        if item is None:
            return None
        numbers.append(item)
    return numbers


def print_shutter_speed(value: Fraction) -> str | int | float:
    if abs(float(value)) >= 100:
        return 0
    seconds = math.pow(2, -float(value))
    if seconds < 1:
        denominator = round(1 / seconds)
        return f"1/{denominator}"
    if abs(seconds - round(seconds)) < 1e-9:
        return round(seconds)
    return round_half_up(seconds, 2)


def print_exposure_time(value: Fraction) -> str | int | float:
    if value <= 0:
        return 0
    if value < 1:
        denominator = round(1 / float(value))
        return f"1/{denominator}"
    if value.denominator == 1:
        return value.numerator
    return round_half_up(float(value), 2)


def round_half_up(value: float, digits: int) -> float:
    scale = 10**digits
    return float(math.floor(value * scale + 0.5) / scale)


def read_u16(data: bytes, offset: int, endian: Endian) -> int:
    if offset + 2 > len(data):
        raise ValueError(f"Truncated 16-bit value at offset {offset}")
    return int.from_bytes(data[offset : offset + 2], endian)


def read_u32(data: bytes, offset: int, endian: Endian) -> int:
    if offset + 4 > len(data):
        raise ValueError(f"Truncated 32-bit value at offset {offset}")
    return int.from_bytes(data[offset : offset + 4], endian)


def read_s32(data: bytes, offset: int, endian: Endian) -> int:
    if offset + 4 > len(data):
        raise ValueError(f"Truncated signed 32-bit value at offset {offset}")
    return int.from_bytes(data[offset : offset + 4], endian, signed=True)
