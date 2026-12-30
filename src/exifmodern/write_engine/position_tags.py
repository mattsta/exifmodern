"""The tags that set others from a track log or a database of cities.

Geotag loads a track, and Geotime looks up the position at a time in it. Geosync corrects the
clock of the camera, and Geolocate finds the city for a position, or the position of a city.

Source: ExifTool.pm, the entries of these tags, Geotag.pm, sub SetGeoValues, and Writer.pl, sub
GetGeolocateTags.
"""

from __future__ import annotations

lazy import os
lazy import re
lazy import time
lazy from collections.abc import Iterator
lazy from dataclasses import field
lazy from functools import cache, partial
lazy from pathlib import Path

lazy from exifmodern.exiftool_compat.core import time_zone_string
lazy from exifmodern.exiftool_compat.gps import gps_to_degrees
lazy from exifmodern.geolocation.database import City, GeolocationError, city_database
lazy from exifmodern.geolocation.search import CitySearch, Limits
lazy from exifmodern.geotag.geosync import Geosync
lazy from exifmodern.geotag.loading import ONLY_FOR_TIME, load_track_log, shown_fixes
lazy from exifmodern.geotag.position import PositionFinder, parse_time
lazy from exifmodern.geotag.track import IS_WARNING, GeotagError, Track, geotag_options, shown_time
lazy from exifmodern.given_path import GivenPath
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.charsets import recode_text
lazy from exifmodern.write_engine.conversions import ConversionError, ValueKind
lazy from exifmodern.write_engine.new_values import NewValues, SetOptions

POSITION_TAGS = frozenset({"Geotag", "Geotime", "Geosync", "Geolocate"})
# what Geotag and Geosync have as a value. The track itself is in ``PositionSources``.
_IS_SET = "1"
_ON_TRACK = re.compile(r"\bgeotag\b", re.IGNORECASE)
# all tags that Geotime can set
_TAGS_OF_POSITION = [
    "GPSLatitude",
    "GPSLatitudeRef",
    "GPSLongitude",
    "GPSLongitudeRef",
    "GPSAltitude",
    "GPSAltitudeRef",
    "GPSDateStamp",
    "GPSTimeStamp",
    "GPSDateTime",
    "GPSTrack",
    "GPSTrackRef",
    "GPSSpeed",
    "GPSSpeedRef",
    "GPSImgDirection",
    "GPSImgDirectionRef",
    "GPSPitch",
    "GPSRoll",
    "CameraElevationAngle",
    "AmbientTemperature",
    "GPSHPositioningError",
    "GPSCoordinates",
    "GPSMeasureMode",
    "GPSDOP",
]
_PLACES = {
    "xmp-iptcext": (
        "LocationShownCity LocationShownProvinceState LocationShownCountryCode "
        "LocationShownCountryName LocationShownGPSLatitude LocationShownGPSLongitude"
    ),
    "xmp-photoshop": "City State Country",
    "xmp-iptccore": "CountryCode",
    "iptc": ("City Province-State Country-PrimaryLocationCode Country-PrimaryLocationName"),
    "gps": "GPSLatitude GPSLongitude GPSLatitudeRef GPSLongitudeRef",
    "xmp-exif": "GPSLatitude GPSLongitude",
    "itemlist": "GPSCoordinates",
    "userdata": "GPSCoordinates",
}


@dataclass(slots=True)
class PositionSources:
    """The tracks that were loaded, and what to add to the times of images."""

    track: Track | None = None
    sync: Geosync = field(default_factory=Geosync)
    has_sync: bool = False


def set_from_position(
    values: NewValues, name: str, text: str, kind: ValueKind, want_group: str
) -> str:
    """Set the tags that belong to one of ``POSITION_TAGS``, and return its own value.

    Raises ``ConversionError``: without a text if there is nothing more to do.
    """
    problem = ""
    match name:
        case "Geotag":
            problem = _load_track(values, text)
        case "Geosync":
            problem = _add_sync(values, text)
        case "Geotime":
            problem = _set_position(values, text, want_group)
            if not problem:
                raise ConversionError("")
        case _:
            place = _coordinates(text) if kind == "PrintConv" else text
            if _ON_TRACK.search(place):
                # wait for the position
                return place
            problem = _set_place(values, place, want_group)
            if not problem:
                return ""
    if problem:
        raise ConversionError(f"{problem} in ", " (ValueConvInv)")
    return _IS_SET


def delete_position(values: NewValues, name: str, want_group: str) -> None:
    """Delete the tags that belong to one of ``POSITION_TAGS``."""
    if name == "Geolocate":
        for tag in place_tags(want_group, writes_position=None):
            values.set(tag, None)
        return
    _forget_position(values, want_group, SetOptions(ignore_permanent=True))


def _native(text: str) -> str:
    return os.fsdecode(text.encode("latin-1"))


# --- tracks -------------------------------------------------------------------------------------


# with -v4, each point of a track is listed
_ALL_POINTS = 3


def _load_track(values: NewValues, text: str) -> str:
    source = _native(text)
    is_text = "\n" in source or "\r" in source or source.startswith(("<?xml", "<gpx"))
    is_text = is_text or (source == ONLY_FOR_TIME and not Path(source).exists())
    track = values.positions.track or Track()
    problem = ""
    try:
        load_track_log(
            source if is_text else GivenPath(source), geotag_options(values.session.options), track
        )
        values.positions.track = track
    except GeotagError as error:
        problem = str(error).encode("utf-8", "surrogateescape").decode("latin-1")
    for number, (level, message) in enumerate(track.messages, 1):
        if number == len(track.messages) and int(values.option("Verbose") or 0) > _ALL_POINTS:
            for moment in track.last_times:
                values.say(_ALL_POINTS, shown_fixes(track, moment))
        if level == IS_WARNING:
            _warn(values, message)
        else:
            values.say(level, message)
    track.messages.clear()
    return problem


def _add_sync(values: NewValues, text: str) -> str:
    sync, problem = values.positions.sync, ""
    try:
        sync.add(_native(text))
        values.positions.has_sync = True
    except GeotagError as error:
        problem = str(error).encode("utf-8", "surrogateescape").decode("latin-1")
    for level, message in sync.messages:
        values.say(level, message)
    sync.messages.clear()
    return problem


def _warn(values: NewValues, message: str, minor: int = 0) -> None:
    """Warn, and tell it right away with -v, among the other messages."""
    warnings = values.session.warnings
    known = len(warnings)
    values.session.warn(message, minor)
    for warning in warnings[known:]:
        values.say(0, f"Warning = {warning}")


def _set_position(values: NewValues, text: str, group: str) -> str:
    """Set the tags for the position at a time, or return why there is none."""
    sources = values.positions
    forgets = SetOptions(ignore_permanent=True, replace=2)
    track = sources.track or Track()
    options = geotag_options(values.session.options)
    sync = sources.sync if sources.has_sync else None
    finder = PositionFinder(track, options, sync)
    finder.tell = partial(values.say, 2)
    if track.points or track.is_only_for_time:
        _tell_time(values, text, track, sync)
    try:
        position = finder.find(text)
    except GeotagError as error:
        finder.error, position = str(error), None
    if position is None:
        _forget_position(values, group, forgets)
        return finder.error
    finder.warn = partial(_warn, values, minor=1)
    set_options = SetOptions(kind="ValueConv", group=group or None)
    only_existing = SetOptions(kind="ValueConv", group="XMP", edit_only=True)
    for name, value, is_for_existing in finder.steps(position, group):
        text_value = None if value is None else _as_text(name, value)
        values.set(name, text_value, only_existing if is_for_existing else set_options)
        if name == "GPSCoordinates":
            _set_place_on_track(values, position.fix.get("lat"), position.fix.get("lon"))
    return ""


def _as_text(name: str, value: str | float) -> str:
    """Return a value as text. Coordinates are calculated with, and need all their digits."""
    needs_all = name in {"GPSLatitude", "GPSLongitude"} and isinstance(value, float)
    return repr(value) if needs_all else perl_string(value)


def _tell_time(values: NewValues, text: str, track: Track, sync: Geosync | None) -> None:
    """Print the time that is looked up, for -v2."""
    moment = parse_time(text if track.has_dates else re.sub(r"^\S+\s+", "", text))
    if moment is None:
        return
    seconds, more = moment.seconds, ""
    if sync is not None:
        offset = sync.offset_at(seconds)
        seconds += offset
        more = f" (incl. Geosync offset of {offset:+.3f} sec)"
    if re.search(r"(?:Z|[-+]\d+:\d+)$", text) is None:
        zone = time_zone_string(time.localtime(seconds).tm_gmtoff / 60)
        more += f" (local timezone is {zone})"
    values.say(1, f"  Geotime value:   {shown_time(seconds)}{more}")


def _forget_position(values: NewValues, group: str, options: SetOptions) -> None:
    names, _ = geotag_options(values.session.options).user_tag_names()
    for name in names.values():
        values.set(name.removeprefix("_"), None, options)
    prefix = f"{group}:" if group else ""
    for name in _TAGS_OF_POSITION:
        values.set(prefix + name, None, options)


# --- places ---------------------------------------------------------------------------------------


def _set_place_on_track(
    values: NewValues, latitude: str | float | None, longitude: str | float | None
) -> None:
    """Find the city for a position on a track, if Geolocate has the value ``geotag``."""
    entry = values.find_by_name("Geolocate")
    text = values.value(entry)
    if entry is None or not isinstance(text, str) or not _ON_TRACK.search(text):
        return
    # expressions that a city has to match go with the position
    conditions = [part for part in re.split(r"\s*,\s*", text) if "/" in part]
    place = f"{perl_string(latitude)},{perl_string(longitude)}"
    if conditions:
        place += f",{','.join(conditions)},both"
    group = f"{entry.want_group}:" if entry.want_group else ""
    values.set(f"{group}Geolocate", place)


def _coordinates(text: str) -> str:
    """Return the numbers for coordinates such as ``48 deg 30' N``. Source: PrintConvInv."""
    parts: list[str] = []
    is_latitude = True
    for part in re.split(r"\s*,\s*", text):
        if re.match(r"[-+]?\d", part) and len(re.findall(r"\.\d+", part)) < 2:
            part = perl_string(gps_to_degrees([part, 1, "lat" if is_latitude else "lon"]))
            is_latitude = not is_latitude
        parts.append(part)
    while parts and not parts[-1]:
        parts.pop()
    return ",".join(parts)


@cache
def _search(folder: str) -> CitySearch:
    return CitySearch(city_database(folder))


def _set_place(values: NewValues, text: str, group: str) -> str:
    """Set the names for a position, or the position for a name. Return what is wrong."""
    session = values.session
    charset = str(session.option("Charset") or "UTF8")
    argument = _native(recode_text(f"{text},both", charset, "UTF8", "MM"))
    search = _search(str(session.option("GeoDir") or ""))
    limits = Limits.from_options(session.options, search.database)
    try:
        found = search.find(argument, limits)
    except GeolocationError as error:
        return str(error)
    if len(found.cities) > 1 and session.warn("Multiple matching cities found", 2):
        return "[Minor] Multiple matching cities found"
    city = search.database.city(found.cities[0], str(session.option("Lang") or "en"))
    for tag in place_tags(group, writes_position=not found.distances):
        value = _place_value(tag, city)
        if value is not None:
            shown = value.encode("utf-8", "surrogateescape").decode("latin-1")
            shown = recode_text(shown, "UTF8", charset, "MM")
            values.set(tag, shown, SetOptions(kind="PrintConv"))
    return ""


def _place_value(tag: str, city: City) -> str | None:
    if found := re.search(r"GPS(Coordinates|Latitude|Longitude)", tag):
        return {
            "Coordinates": f"{city.latitude},{city.longitude}",
            "Latitude": city.latitude,
            "Longitude": city.longitude,
        }[found[1]]
    if tag == "Keys:LocationName":
        parts = [part for part in (city.name, city.region, city.country) if part]
        return ", ".join(parts) if city.name else None
    if "Code" in tag:
        # IPTC wants three letters
        return city.country_code + (" " if tag == "iptc:Country-PrimaryLocationCode" else "")
    if "City" in tag:
        return city.name
    return city.region if "Province" in tag or "State" in tag else city.country


def place_tags(want_group: str, *, writes_position: bool | None) -> Iterator[str]:
    """Yield the tags for a place: a position, names, or both of them to delete these.

    Source: sub GetGeolocateTags.
    """
    groups = want_group.lower().split(":") if want_group else []
    if "exif" in groups and "gps" not in groups:
        groups.append("gps")
    tags = [f"{group}:{name}" for group in groups for name in _PLACES.get(group, "").split()]
    if not writes_position:
        if "keys" in groups:
            tags.append("Keys:LocationName")
        if "xmp" in groups or not (tags or "quicktime" in groups):
            tags += ["XMP:City", "XMP:State", "XMP:CountryCode", "XMP:Country"]
            tags.append("Keys:LocationName")
    needs_position = writes_position is None or writes_position
    if needs_position and "keys" in groups:
        tags.append("Keys:GPSCoordinates")
    has_movie_tag = any(tag.endswith("GPSCoordinates") for tag in tags)
    is_default = needs_position and not tags and "xmp" not in groups
    if ("quicktime" in groups and not has_movie_tag) or is_default:
        tags.append("QuickTime:GPSCoordinates")
    if needs_position:
        if "xmp" in groups and "xmp-exif" not in groups:
            tags += ["XMP:GPSLatitude", "XMP:GPSLongitude"]
        if not want_group:
            tags += _PLACES["gps"].split()
    yield from tags
