"""Calculate what the quantization tables of a JPEG image tell about how it was saved.

Source: ../exiftool/lib/Image/ExifTool/JPEGDigest.pm.
"""

from __future__ import annotations

lazy import hashlib
lazy from dataclasses import replace

lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import Lookup, package_variable, tag_table

# for each quality from 1 to 100: some values of the tables added up, and all values added up
_COLOR_VALUES = (
    *(1020, 1015, 932, 848, 780, 735, 702, 679, 660, 645),
    *(632, 623, 613, 607, 600, 594, 589, 585, 581, 571),
    *(555, 542, 529, 514, 494, 474, 457, 439, 424, 410),
    *(397, 386, 373, 364, 351, 341, 334, 324, 317, 309),
    *(299, 294, 287, 279, 274, 267, 262, 257, 251, 247),
    *(243, 237, 232, 227, 222, 217, 213, 207, 202, 198),
    *(192, 188, 183, 177, 173, 168, 163, 157, 153, 148),
    *(143, 139, 132, 128, 125, 119, 115, 108, 104, 99),
    *(94, 90, 84, 79, 74, 70, 64, 59, 55, 49),
    *(45, 40, 34, 30, 25, 20, 15, 11, 6, 4),
)
_COLOR_SUMS = (
    *(32640, 32635, 32266, 31495, 30665, 29804, 29146, 28599, 28104, 27670),
    *(27225, 26725, 26210, 25716, 25240, 24789, 24373, 23946, 23572, 22846),
    *(21801, 20842, 19949, 19121, 18386, 17651, 16998, 16349, 15800, 15247),
    *(14783, 14321, 13859, 13535, 13081, 12702, 12423, 12056, 11779, 11513),
    *(11135, 10955, 10676, 10392, 10208, 9928, 9747, 9564, 9369, 9193),
    *(9017, 8822, 8639, 8458, 8270, 8084, 7896, 7710, 7527, 7347),
    *(7156, 6977, 6788, 6607, 6422, 6236, 6054, 5867, 5684, 5495),
    *(5305, 5128, 4945, 4751, 4638, 4442, 4248, 4065, 3888, 3698),
    *(3509, 3326, 3139, 2957, 2775, 2586, 2405, 2216, 2037, 1846),
    *(1666, 1483, 1297, 1109, 927, 735, 554, 375, 201, 128),
)
_GREY_VALUES = (
    *(510, 505, 422, 380, 355, 338, 326, 318, 311, 305),
    *(300, 297, 293, 291, 288, 286, 284, 283, 281, 280),
    *(279, 278, 277, 273, 262, 251, 243, 233, 225, 218),
    *(211, 205, 198, 193, 186, 181, 177, 172, 168, 164),
    *(158, 156, 152, 148, 145, 142, 139, 136, 133, 131),
    *(129, 126, 123, 120, 118, 115, 113, 110, 107, 105),
    *(102, 100, 97, 94, 92, 89, 87, 83, 81, 79),
    *(76, 74, 70, 68, 66, 63, 61, 57, 55, 52),
    *(50, 48, 44, 42, 39, 37, 34, 31, 29, 26),
    *(24, 21, 18, 16, 13, 11, 8, 6, 3, 2),
)
_GREY_SUMS = (
    *(16320, 16315, 15946, 15277, 14655, 14073, 13623, 13230, 12859, 12560),
    *(12240, 11861, 11456, 11081, 10714, 10360, 10027, 9679, 9368, 9056),
    *(8680, 8331, 7995, 7668, 7376, 7084, 6823, 6562, 6345, 6125),
    *(5939, 5756, 5571, 5421, 5240, 5086, 4976, 4829, 4719, 4616),
    *(4463, 4393, 4280, 4166, 4092, 3980, 3909, 3835, 3755, 3688),
    *(3621, 3541, 3467, 3396, 3323, 3247, 3170, 3096, 3021, 2952),
    *(2874, 2804, 2727, 2657, 2583, 2509, 2437, 2362, 2290, 2211),
    *(2136, 2068, 1996, 1915, 1858, 1773, 1692, 1620, 1552, 1477),
    *(1398, 1326, 1251, 1179, 1109, 1031, 961, 884, 814, 736),
    *(667, 592, 518, 441, 369, 292, 221, 151, 86, 64),
)
_MAX_TABLES = 4


def add_jpeg_digest(session: Session, segments: dict[int, bytes], sampling: str) -> None:
    """Add the tags that were asked for. ``segments`` has the tables by their index.

    Source: sub Calculate.
    """
    tables = [segments[index] for index in sorted(segments)]
    if session.wants_costly_tag("JPEGQualityEstimate"):
        quality = _estimated_quality(tables)
        session.add_extra_tag("JPEGQualityEstimate", "<unknown>" if quality is None else quality)
    if sampling and session.wants_costly_tag("JPEGDigest"):
        digest = hashlib.md5(b"\0".join(tables), usedforsecurity=False).hexdigest()
        known = package_variable("Image::ExifTool::JPEGDigest::PrintConv")
        entries = {key: str(text) for key, text in known.items()} if isinstance(known, dict) else {}
        if digest not in entries:
            digest = f"{digest}:{sampling}"
        info = tag_table("Image::ExifTool::Extra").tags("JPEGDigest")[0]
        session.found(replace(info, print_conv=Lookup(entries, None, None)), digest)


def _estimated_quality(segments: list[bytes]) -> int | None:
    """Source: sub EstimateQuality."""
    tables = [
        segment[start : start + 64]
        for segment in segments
        for start in range(1, len(segment) - 63, 65)
    ][:_MAX_TABLES]
    if not tables:
        return None
    total, value = sum(map(sum, tables)), tables[0][2] + tables[0][53]
    values, sums = _GREY_VALUES, _GREY_SUMS
    if len(tables) > 1:
        value += tables[1][0] + tables[1][63]
        values, sums = _COLOR_VALUES, _COLOR_SUMS
    for index, (least_value, least_sum) in enumerate(zip(values, sums, strict=True)):
        if value < least_value and total < least_sum:
            continue
        is_match = value <= least_value and total <= least_sum
        return index + 1 if is_match or index >= 50 else None
    return None
