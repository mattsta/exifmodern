"""List the cities of the database. Source: ../exiftool/exiftool, option -listgeo."""

from __future__ import annotations

lazy import re
lazy from collections.abc import Iterator

lazy from exifmodern.geolocation.database import HEADER_LENGTH, City, CityDatabase
lazy from exifmodern.light_dataclasses import dataclass

_COLUMNS = (
    "City,Region,Subregion,CountryCode,Country,TimeZone,FeatureCode,Population,Latitude,Longitude"
)


@dataclass(frozen=True, slots=True)
class ListedCity:
    city: City
    # with commas between them
    alternate_names: str = ""

    def csv_line(self) -> str:
        city = self.city
        columns = (
            *(city.name, city.region, city.subregion, city.country_code, city.country),
            *(city.time_zone, city.feature_code, f"{city.population:.15g}"),
            *(city.latitude, city.longitude),
            *((self.alternate_names,) if self.alternate_names else ()),
        )
        return ",".join(columns)


def header_line(*, has_alternate_names: bool) -> str:
    return f"{_COLUMNS},AltNames" if has_alternate_names else _COLUMNS


def listed_cities(
    database: CityDatabase,
    *,
    by_name: bool = False,
    min_population: float = 0,
    features: str = "",
    with_alternate_names: bool = False,
    language: str = "",
) -> Iterator[ListedCity]:
    """Yield cities, in the order of the database or of their names.

    ``features`` has the codes of what to list, or of what to leave out after a minus sign.
    """
    names = database.alternate_names() if with_alternate_names else []
    records = database.cities
    # ExifTool adds the cities of the user at the end
    own = set(database.own)
    order = [*(index for index in range(len(records)) if index not in own), *database.own]
    if by_name:
        order.sort(key=lambda index: records[index][HEADER_LENGTH:])
    is_excluded = features.startswith("-")
    listed = set(re.split(r"\s*,\s*", features.removeprefix("-").lower())) - {""}
    for index in order:
        city = database.city(index, language)
        if city.population < min_population:
            continue
        if listed and (city.feature_code.lower() in listed) is is_excluded:
            continue
        others = names[index].decode("utf-8", "replace") if names else ""
        yield ListedCity(city, others.replace("\n", ","))
