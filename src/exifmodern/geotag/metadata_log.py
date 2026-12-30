"""Read a track from the GPS tags of an image, a video or any other file.

Source: ../exiftool/lib/Image/ExifTool/Geotag.pm, the end of sub LoadTrackLog.
"""

from __future__ import annotations

lazy from dataclasses import field

lazy from exifmodern.geotag.track import (
    KINDS,
    SPEED_FACTORS,
    Fix,
    FixValue,
    LogState,
    as_number,
    exact_time,
    unix_time,
)
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.read_graph_runtime.exif_tags import whole_file_tags
lazy from exifmodern.read_graph_runtime.models import ReadGraphRuntimeOptions
lazy from exifmodern.safe_expression.vm import perl_string

# the tags that make a point, and what of the point they give. The last two only serve to make
# Composite:GPSDateTime.
_NAMES = {
    "GPSDateTime": "time",
    "GPSLatitude": "lat",
    "GPSLongitude": "lon",
    "GPSTrack": "track",
    "GPSSpeed": "speed",
    "GPSAltitude": "alt",
    "TimeStamp": "time",
    "GPSTimeStamp": "",
    "GPSDateStamp": "",
}


@dataclass(eq=False, slots=True)
class _Points:
    """Collects the tags of one document of the file, which make a point."""

    state: LogState
    _moment: float = 0
    _fix: Fix = field(default_factory=dict)

    def add(self, name: str, value: FixValue) -> None:
        key = _NAMES[name]
        if key == "time":
            self._moment = self._moment or unix_time(perl_string(value), uses_zone=False) or 0
        elif key and self._fix.get(key) is None:
            self._fix[key] = value
            if key in KINDS:
                self.state.track.kinds.add(KINDS[key])

    def finish_point(self) -> None:
        moment, fix = exact_time(self._moment), self._fix
        self._moment, self._fix = 0, {}
        if not moment or not _is_true(fix.get("lat")) or not _is_true(fix.get("lon")):
            return
        if _is_true(fix.get("speed")):
            fix["speed"] = as_number(fix["speed"]) / SPEED_FACTORS["km/h"]
        if (known := self.state.track.points.get(moment)) is not None:
            known.update(fix)
            return
        self.state.add_dated(moment, fix)


def _is_true(value: FixValue) -> bool:
    return value not in {None, "", "0", 0}


def read_metadata_points(state: LogState, data: bytes, *, quicktime_utc: bool) -> bool:
    """Add the points of a file. Return whether it is one of a known type."""
    options = {
        "IgnoreTags": "all",
        "KeepUTCTime": "1",
        "RequestTags": " ".join((*_NAMES, "Error")),
        **({"QuickTimeUTC": "1"} if quicktime_utc else {}),
    }
    # without a name, because ExifTool does not tell its extension here
    tags = whole_file_tags(
        [],
        data,
        "",
        ReadGraphRuntimeOptions(extract_embedded_level=3, exiftool_options=tuple(options.items())),
    )
    if any(tag.name == "Error" for tag in tags):
        return False
    state.is_unordered = True
    points = _Points(state)
    document: str | None = None
    names: set[str] = set()
    for tag in tags:
        if tag.name not in _NAMES:
            continue
        if tag.provenance.family_3_group != document:
            points.finish_point()
            document = tag.provenance.family_3_group
        value = tag.value if tag.numeric_value is None else tag.numeric_value
        if isinstance(value, (str, int, float)):
            points.add(tag.name, value)
            names.add(tag.name)
    points.finish_point()
    state.has_dates = state.has_dates or bool(names)
    return True
