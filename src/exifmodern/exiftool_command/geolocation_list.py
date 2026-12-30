"""The option -listgeo, which lists the cities of the database."""

from __future__ import annotations

lazy from pathlib import Path

lazy from exifmodern.exiftool_command.options import CommandOptions
lazy from exifmodern.public_api.requests import PublicGeolocationListRequest
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_number


def geolocation_list_request(
    options: CommandOptions, *, sort_by_city: bool, include_title: bool, language: str = ""
) -> PublicGeolocationListRequest:
    """Return which cities to list with some options of the API."""
    folder = options.get("GeoDir")
    alternate_names = options.values.get("GeolocAltNames", 1)
    return PublicGeolocationListRequest(
        folder=Path(str(folder)) if folder else None,
        sort_by_city=sort_by_city,
        min_population=float(to_number(str(options.get("GeolocMinPop") or 0))),
        feature_option=str(options.get("GeolocFeature") or ""),
        include_alternate_names=alternate_names not in {None, "", "0", 0},
        include_title=include_title,
        language=language or str(options.get("Lang") or ""),
    )
