"""Tell in which city a file was made, from its GPS position or the names of places in it.

Source: ../exiftool/lib/Image/ExifTool.pm, sub DoneExtract.
"""

from __future__ import annotations

lazy import re
lazy from functools import cache

lazy from exifmodern.geolocation.database import CityDatabase, GeolocationError, city_database
lazy from exifmodern.geolocation.search import CitySearch, Limits, Matches
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_number
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.charsets import utf8_text
lazy from exifmodern.table_engine.session import FoundTag, Session

# where to look for a position or a city, if the option does not name tags
_TAGS = [
    "GPSLatitude",
    "GPSLongitude",
    "GPSLatitudeRef",
    "GPSLongitudeRef",
    "GPSCoordinates",
    "LocationShownGPSLatitude",
    "LocationShownGPSLongitude",
    "XMP:City",
    "State",
    "CountryCode",
    "Country",
    "IPTC:City",
    "Province-State",
    "Country-PrimaryLocationCode",
    "Country-PrimaryLocationName",
    "LocationShownCity",
    "LocationShownProvinceState",
    "LocationShownCountryCode",
    "LocationShownCountryName",
]
_ALL = frozenset({"*", "all"})


def add_geolocation_tags(session: Session) -> None:
    """Add the tags of the option Geolocation. Its value has what to look for, or where."""
    argument = _argument(session, _byte_string(str(session.option("Geolocation"))))
    if not argument:
        return
    folder = session.option("GeoDir")
    if folder == "":
        session.warn("No Geolocation database")
        return
    search = _search(str(folder or ""))
    if session.verbose is not None:
        session.verbose.say(f"Loaded {search.database.description}")
        session.verbose.say(f"Geolocation arguments: '{_byte_string(argument)}'")
    try:
        matches = search.find(argument, Limits.from_options(session.options, search.database))
    except GeolocationError as error:
        session.warn(str(error))
        return
    if (
        len(matches.cities) > 1
        and matches.distances is None
        and session.warn("Multiple Geolocation cities are possible", 2)
    ):
        return
    _add_cities(session, search.database, matches)


@cache
def _search(folder: str) -> CitySearch:
    return CitySearch(city_database(folder))


def _add_cities(session: Session, database: CityDatabase, matches: Matches) -> None:
    if len(matches.cities) > 1:
        text = f"Search matched {len(matches.cities)} cities"
        session.add_extra_tag("GeolocationWarning", text)
    for position, index in enumerate(matches.cities):
        if position:
            session.fields["DOC_NUM"] = session.next_document()
        _add_city(session, database, index)
        if matches.distances is not None:
            distance, bearing = matches.distances[position]
            session.add_extra_tag("GeolocationDistance", distance)
            session.add_extra_tag("GeolocationBearing", bearing)
        if not session.has_option("Duplicates"):
            break
    session.fields.pop("DOC_NUM", None)


def _add_city(session: Session, database: CityDatabase, index: int) -> None:
    city = database.city(index, str(session.option("Lang") or "en"))
    session.add_extra_tag("GeolocationCity", _byte_string(city.name))
    for name, value in (
        ("Region", city.region),
        ("Subregion", city.subregion),
        ("CountryCode", city.country_code),
        ("Country", city.country),
        ("TimeZone", city.time_zone),
        ("FeatureCode", city.feature_code),
        ("FeatureType", city.feature_type),
    ):
        if value not in {"", "0"}:
            session.add_extra_tag(f"Geolocation{name}", _byte_string(value))
    session.add_extra_tag("GeolocationPopulation", city.population)
    session.add_extra_tag("GeolocationPosition", f"{city.latitude} {city.longitude}")


def _byte_string(text: str) -> str:
    return text.encode("utf-8", "surrogateescape").decode("latin-1")


# --- what to look for -------------------------------------------------------------------------


def _argument(session: Session, option: str) -> str:
    """Return the argument for a search: what the tags of the file say, or else the option."""
    names: list[str] = []
    defaults: list[str] = []
    uses_both = False
    for item in re.split(r"\s*,\s*", re.sub(r"[\s,]+$", "", option)):
        if item.lower() == "both":
            uses_both = True
        elif item.startswith("$"):
            names.append(item[1:])
        else:
            defaults.append(item)
    places = _places_in_file(session, names or _TAGS)
    if not places:
        places = [] if defaults == ["1"] else defaults
        uses_both = True
    argument = ",".join(places)
    if argument in {"", "0"}:
        return ""
    text = utf8_text(f"{argument},both" if uses_both else argument)
    return text.encode("latin-1", "replace").decode("utf-8", "surrogateescape")


def _places_in_file(session: Session, names: list[str]) -> list[str]:
    """Return the coordinates or the names of a place that tags have, if there are any."""
    position: list[str | None] = [None, None]
    directions = ["", ""]
    city: list[str] = []
    is_city_done = False
    for tag in _wanted_tags(session, names):
        value = session.value_and_print(tag)[0]
        if value is None:
            continue
        name = tag.info.name
        text = ", ".join(map(perl_string, value)) if isinstance(value, list) else perl_string(value)
        if session.verbose is not None:
            session.verbose.say(f"Found {name} ({text})")
        if "Coordinates" in name:
            if None in position[:2]:
                position = [*text.split(), None, None]
        elif "Latitude" in name or "Longitude" in name:
            axis = 0 if "Latitude" in name else 1
            if name.endswith("Ref"):
                directions[axis] = directions[axis] or text
            elif position[axis] is None:
                position[axis] = text
        elif "City" in name and city:
            is_city_done = True
        elif "City" in name or (city and not is_city_done):
            city.append(text)
    if None in position[:2]:
        return city
    coordinates = [part for part in position if part is not None]
    for axis, negative in enumerate("SW"):
        if directions[axis] == negative and (number := to_number(coordinates[axis])) > 0:
            coordinates[axis] = perl_string(-number)
    return coordinates


def _wanted_tags(session: Session, names: list[str]) -> list[FoundTag]:
    """Return the tags that have names, in the order for output.

    Source: subs SetFoundTags and GetTagList, without duplicate tags.
    """
    keys: list[str] = []
    for request in names:
        group, _, name = request.rpartition(":")
        name = name.removesuffix("#")
        has_any_group = group.lower() in _ALL
        is_wildcard = name.lower() in _ALL or "*" in name or "?" in name
        pattern = _name_pattern(name)
        found = [
            key
            for key, tag in session.tags.items()
            if pattern.fullmatch(tag.info.name)
            and (group or " " not in key)
            and (has_any_group or not group or session.is_in_groups(tag, group))
        ]
        if is_wildcard and not has_any_group:
            found = [key for key in found if " " not in key]
        found.sort(key=lambda key: session.tags[key].order)
        keys.extend(found if is_wildcard or has_any_group else _preferred(session, found))
    order = str(session.option("Sort") or "")
    if order == "Tag":
        keys.sort()
    tags = [session.tags[key] for key in dict.fromkeys(keys)]
    return _in_group_order(tags, order) if order.startswith("Group") else tags


def _preferred(session: Session, keys: list[str]) -> list[str]:
    """Return the last one of the keys with the highest priority."""
    best = keys[:1]
    for key in keys[1:]:
        if session.priority_of(key) >= (session.priority_of(best[0]) or 1):
            best = [key]
    return best


def _name_pattern(name: str) -> re.Pattern[str]:
    if name.lower() in _ALL:
        return re.compile(r".*")
    source = re.sub(r"[^-\w*?]", "", name, flags=re.ASCII)
    source = source.replace("*", r"[-\w]*").replace("?", r"[-\w]")
    return re.compile(source, re.IGNORECASE | re.ASCII)


def _in_group_order(tags: list[FoundTag], order: str) -> list[FoundTag]:
    """Return tags by their groups, which are in the order in which they are in the file."""
    tags = sorted(tags, key=lambda tag: tag.order)
    families = [int(number) for number in re.findall(r"\d+", order)] or [0]

    def group(tag: FoundTag) -> tuple[str, ...]:
        groups = (tag.group0, tag.group1, tag.group2, tag.document, "", tag.path, tag.format, "")
        return tuple(groups[family] for family in families)

    first = {name: number for number, name in reversed([*enumerate(map(group, tags))])}
    return sorted(tags, key=lambda tag: first[group(tag)])
