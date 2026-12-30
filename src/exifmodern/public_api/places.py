"""List the cities of the database."""

from __future__ import annotations

lazy from exifmodern.geolocation.database import city_database
lazy from exifmodern.geolocation.listing import header_line, listed_cities
lazy from exifmodern.public_api.requests import (
    PublicGeolocationListRequest,
    PublicGeolocationListResult,
)


def list_geolocation(request: PublicGeolocationListRequest) -> PublicGeolocationListResult:
    database = city_database("" if request.folder is None else str(request.folder))
    has_names = request.include_alternate_names and bool(database.alternate_names())
    cities = tuple(
        listed_cities(
            database,
            by_name=request.sort_by_city,
            min_population=request.min_population,
            features=request.feature_option,
            with_alternate_names=has_names,
            language=request.language,
        )
    )
    lines = [
        *(("Geolocation database:",) if request.include_title else ()),
        header_line(has_alternate_names=has_names),
        *(listed.csv_line() for listed in cities),
    ]
    text = "\n".join(lines) + "\n"
    return PublicGeolocationListResult(
        request, database.path, cities, has_names, text, warning=database.names_warning
    )
