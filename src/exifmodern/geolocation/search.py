"""Look up a place by its coordinates or its names, as ExifTool does.

Source: ../exiftool/lib/Image/ExifTool/Geolocation.pm, sub Geolocate. The order in which it
visits the cities is part of the result, because it decides between cities at one distance.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Callable, Iterable, Mapping
lazy from dataclasses import field
lazy from math import atan2, cos, sin, sqrt

lazy from exifmodern.geolocation.database import (
    FEATURE_BITS,
    HEADER_LENGTH,
    CityDatabase,
    GeolocationError,
)
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.coerce import to_number

type OptionValue = str | int | float | None
type Accept = Callable[[int, bytes], bool]

_PI = 3.1415926536
_EARTH_RADIUS = 6371
# coordinates have 20 bits: the range of latitudes is half of that of longitudes
_RANGE = 0x100000
_LARGEST_INTEGER = 0xFFFFFFFFFFFFFFFF
_MOST_CITIES = 200

_EXPRESSION_RE = re.compile(rb"(-)?(\w{2})?/(.*)/(i?)")
_NUMBER_RE = re.compile(rb"[-+]?\d+(?:\.\d+)?")
_PAIR_RE = re.compile(
    rb"([-+]?\d+(?:\.\d+)?) *(?:([NS])[A-Z]*)? +([-+]?\d+(?:\.\d+)?) *(?:([EW])[A-Z]*)?",
    re.IGNORECASE,
)
_COUNT_RE = re.compile(rb"num=(\d+)", re.IGNORECASE)
_SEPARATOR_RE = re.compile(rb"\s*,\s*")
_FEATURE_SEPARATOR_RE = re.compile(r"\s*,-?\s*")
# what an expression is for, by the letters before it: a part of ``CityDatabase.places``, the
# name of the city, or any of them
_COUNTRY_CODE, _SUBREGION, _CITY, _ANY = 0, 3, 8, 9
_FIELDS = {b"cc": _COUNTRY_CODE, b"co": 1, b"re": 2, b"sr": _SUBREGION, b"ci": _CITY, b"": _ANY}
# in a Perl expression for bytes, these differ from Python
_PERL_ESCAPE_RE = re.compile(rb"\\[\s\S]|\[:(alpha|digit|alnum|upper|lower|space|punct):\]")
_PERL_ESCAPES = {
    rb"\z": rb"\Z",
    rb"\Z": rb"(?=\n?\Z)",
    rb"\h": rb"[\t ]",
    b"[:alpha:]": b"a-zA-Z",
    b"[:digit:]": b"0-9",
    b"[:alnum:]": b"a-zA-Z0-9",
    b"[:upper:]": b"A-Z",
    b"[:lower:]": b"a-z",
    b"[:space:]": rb"\s",
    b"[:punct:]": rb"!-/:-@\[-`{-~",
}


@dataclass(frozen=True, slots=True)
class Limits:
    """Which cities to consider: ExifTool's options that begin with ``Geoloc``."""

    # in the form of the 2 bytes of a record that have it
    min_population: bytes | None = None
    max_distance: float = 0
    # the numbers of the features to find
    features: frozenset[int] | None = None
    uses_alternate_names: bool = True
    # tells whether two searches have the same options
    key: tuple[str, str, str] = ("", "", "")

    @classmethod
    def from_options(cls, options: Mapping[str, OptionValue], database: CityDatabase) -> Limits:
        population, distance, features = (
            "" if (value := options.get(name)) in {None, "", "0", 0} else str(value)
            for name in ("GeolocMinPop", "GeolocMaxDist", "GeolocFeature")
        )
        if population:
            population = f"{float(to_number(population)):.1e}"
        listed = features.removeprefix("-")
        return cls(
            min_population=_population_code(population) if population else None,
            max_distance=float(to_number(distance)) if distance else 0,
            features=feature_numbers(features, database) if listed else None,
            uses_alternate_names=options.get("GeolocAltNames", 1) not in {None, "", "0", 0},
            key=(population, distance, listed),
        )


def _population_code(text: str) -> bytes:
    """Pack a number such as 3.1e+04 as in a record."""
    exponent, first, second = (
        int(digit) if digit.isdigit() else 0 for digit in (text[-1], text[0], text[2])
    )
    return bytes((exponent << 4 | first, second << 4))


def feature_numbers(text: str, database: CityDatabase) -> frozenset[int]:
    """Return the features that an option lists, or all others after a minus sign."""
    listed = text.removeprefix("-").lower()
    names = set(_FEATURE_SEPARATOR_RE.split(listed))
    is_excluded = text.startswith("-")
    return frozenset(
        number
        for number, code in enumerate(database.feature_codes)
        if (code.lower() in names) is not is_excluded
    )


@dataclass(slots=True)
class _Query:
    """What the argument of a search asks for."""

    # empty for any city that has all of the other names, and ``None`` without any
    city: bytes | None = None
    others: list[bytes] = field(default_factory=list)
    # by the field, those that must match and those that must not
    wanted: dict[int, list[re.Pattern[bytes]]] = field(default_factory=dict)
    unwanted: dict[int, list[re.Pattern[bytes]]] = field(default_factory=dict)
    names: list[bytes] = field(default_factory=list)
    coordinates: list[float] = field(default_factory=list)
    count: int = 1
    uses_both: bool = False

    @property
    def has_position(self) -> bool:
        return len(self.coordinates) == 2

    @property
    def key(self) -> bytes:
        return b",".join(self.names)


def _parse_query(argument: bytes) -> _Query:
    query = _Query()
    for part in _SEPARATOR_RE.split(argument.strip()):
        if match := _EXPRESSION_RE.fullmatch(part):
            number = _FIELDS.get(match[2] or b"")
            if number is None:
                continue
            group = query.unwanted if match[1] else query.wanted
            group.setdefault(number, []).append(_expression(match[3], ignores_case=bool(match[4])))
            query.names.append(part)
            query.city = query.city or b""
        elif _NUMBER_RE.fullmatch(part):
            if len(query.coordinates) < 2:
                query.coordinates.append(float(part))
        elif match := _PAIR_RE.match(part):
            if not query.coordinates:
                query.coordinates = [
                    _signed(match[1], match[2], b"S"),
                    _signed(match[3], match[4], b"W"),
                ]
        elif part.lower() == b"both":
            query.uses_both = True
        elif match := _COUNT_RE.fullmatch(part):
            query.count = int(match[1])
        elif part:
            query.names.append(part)
            if query.city:
                query.others.append(part.lower())
            else:
                query.city = part.lower()
    return query


def _signed(number: bytes, direction: bytes | None, negative: bytes) -> float:
    value = float(number)
    return -abs(value) if (direction or b"").upper() == negative else value


def _expression(source: bytes, *, ignores_case: bool) -> re.Pattern[bytes]:
    def in_python(match: re.Match[bytes]) -> bytes:
        return _PERL_ESCAPES.get(match[0], match[0])

    flags = re.MULTILINE | (re.IGNORECASE if ignores_case else 0)
    try:
        return re.compile(_PERL_ESCAPE_RE.sub(in_python, source), flags)
    except re.error as error:
        text = source.decode("utf-8", "replace")
        # ExifTool ends with an error here
        raise SystemExit(f"Invalid regular expression /{text}/: {error}") from error


@dataclass(frozen=True, slots=True)
class Matches:
    """The numbers of cities, and for those near a place, the distance in km and the bearing."""

    cities: list[int]
    distances: list[tuple[str, int]] | None = None


@dataclass(slots=True)
class _Neighbour:
    index: int
    # in radians
    latitude: float
    longitude: float
    # on a sphere with a radius of 1, and half of it
    distance: float


@dataclass(eq=False, slots=True)
class CitySearch:
    """Searches a database, and remembers the last search by name, for the next file."""

    database: CityDatabase
    _last_key: tuple[bytes, tuple[str, str, str]] | None = None
    # populations by the numbers of cities
    _found: dict[int, bytes] = field(default_factory=dict)
    # filled if the search was for the one next to a place
    _by_latitude: list[int] = field(default_factory=list)

    def find(self, argument: str, limits: Limits) -> Matches:
        """Return the cities for an argument such as ``Paris,France`` or ``48.85,2.35``.

        Raises GeolocationError if there is none.
        """
        query = _parse_query(argument.encode("utf-8", "surrogateescape"))
        if query.city is None and not query.has_position:
            raise GeolocationError("Insufficient information to determine geolocation")
        if query.city is not None and (not query.has_position or query.uses_both):
            self._find_names(query, limits)
            if not self._found:
                raise GeolocationError("No such city in Geolocation database")
            if not query.has_position:
                if len(self._found) > _MOST_CITIES:
                    raise GeolocationError("Too many matching cities")
                if query.count < 2 or len(self._found) > 1:
                    return Matches(self._by_population())
                # return the cities near the only one with this name
                city = self.database.city(next(iter(self._found)))
                query.coordinates = [float(city.latitude), float(city.longitude)]
        return self._find_nearest(query, limits)

    # --- by name ---------------------------------------------------------------------------

    def _find_names(self, query: _Query, limits: Limits) -> None:
        key = query.key, limits.key
        if key == self._last_key:
            return
        self._last_key = key
        accepts = self._filters(query, limits)
        self._found = {
            index: record[6:8]
            for index, record in self._cities_named(query.city or b"", limits)
            if all(accept(index, record) for accept in accepts)
        }
        self._by_latitude = [*self._found] if query.has_position else []

    def _cities_named(self, name: bytes, limits: Limits) -> Iterable[tuple[int, bytes]]:
        cities = self.database.cities
        if not name:
            return enumerate(cities)
        found = {
            index for index, record in enumerate(cities) if record[HEADER_LENGTH:].lower() == name
        }
        if limits.uses_alternate_names and (others := self.database.alternate_names()):
            pattern = _expression(b"^" + name + b"$", ignores_case=True)
            found.update(index for index, names in enumerate(others) if pattern.search(names))
        return ((index, cities[index]) for index in sorted(found))

    def _filters(self, query: _Query, limits: Limits) -> list[Accept]:
        """Return the tests that a city must pass. All that need no names of places come first."""
        accepts: list[Accept] = []
        least, features = limits.min_population, limits.features
        if least is not None:
            accepts.append(lambda _index, record: record[6:8] >= least)
        if features is not None:
            accepts.append(lambda _index, record: record[12] & FEATURE_BITS in features)
        wanted, unwanted = query.wanted, query.unwanted
        for patterns, is_wanted in ((wanted, True), (unwanted, False)):
            for pattern in patterns.get(_CITY, ()):
                accepts.append(_name_test(pattern, is_wanted=is_wanted))
        if query.others or len({*wanted, *unwanted} - {_CITY}):
            accepts.append(self._place_test(query))
        return accepts

    def _place_test(self, query: _Query) -> Accept:
        others = set(query.others)
        tests = [
            (number, pattern, is_wanted)
            for patterns, is_wanted in ((query.wanted, True), (query.unwanted, False))
            for number, listed in patterns.items()
            if number != _CITY
            for pattern in listed
        ]

        def accept(_index: int, record: bytes) -> bool:
            places = self.database.places(record)
            if others and not others <= {place.lower() for place in places if place}:
                return False
            for number, pattern, is_wanted in tests:
                text = (
                    b"\n".join((record[HEADER_LENGTH:], *places))
                    if number == _ANY
                    else places[number]
                )
                if (pattern.search(text) is not None) is not is_wanted:
                    return False
            return True

        return accept

    def _by_population(self) -> list[int]:
        """Return the cities that were found, with the largest one first."""
        cities = self.database.cities
        ordered = sorted(self._found, key=lambda index: cities[index])
        return sorted(ordered, key=lambda index: self._found[index], reverse=True)

    # --- by position -----------------------------------------------------------------------

    def _find_nearest(self, query: _Query, limits: Limits) -> Matches:
        """Find cities near a place, which must be some of those with a name if there is one."""
        latitude, longitude = query.coordinates
        north = _scaled((latitude + 90) / 180)
        east = _scaled((longitude + 180) / 360)
        # a latitude of 0 is a problem for the calculations
        north = north or (1 if latitude < 0 else _RANGE - 1)
        origin = north * _PI / _RANGE - _PI / 2, east * _PI / (_RANGE // 2) - _PI
        neighbours = self._neighbours(north, origin, east, query.count, limits)
        if not neighbours:
            raise GeolocationError("No suitable location in Geolocation database")
        return Matches(
            [neighbour.index for neighbour in neighbours],
            [_distance_and_bearing(origin, neighbour) for neighbour in neighbours],
        )

    def _neighbours(
        self, north: int, origin: tuple[float, float], east: int, count: int, limits: Limits
    ) -> list[_Neighbour]:
        cities, order = self.database.cities, self._by_latitude
        latitude, longitude = origin
        cosine = cos(latitude)
        # the largest distance on a sphere with a radius of 1, and in units of the coordinates
        largest, band = _PI, 2.0 * _RANGE
        if limits.max_distance:
            largest = limits.max_distance / (2 * _EARTH_RADIUS)
            band = limits.max_distance * _RANGE / (_PI * _EARTH_RADIUS)
        least, features = limits.min_population, limits.features
        nearest: list[_Neighbour] = []
        found: _Neighbour | None = None
        for positions in self._outwards(north, east):
            for position in positions:
                index = order[position] if order else position
                record = cities[index]
                low = record[2]
                city_north = record[0] << 12 | record[1] << 4 | low >> 4
                # all others in this direction are too far away as well
                if abs(city_north - north) > band:
                    break
                if least is not None and least > record[6:8]:
                    continue
                if features is not None and record[12] & FEATURE_BITS not in features:
                    continue
                city_east = record[3] << 12 | record[4] << 4 | low & 15
                city_latitude = city_north * _PI / _RANGE - _PI / 2
                city_longitude = city_east * _PI / (_RANGE // 2) - _PI
                across = sin((city_latitude - latitude) / 2)
                along = sin((city_longitude - longitude) / 2)
                part = across * across + cosine * cos(city_latitude) * along * along
                distance = atan2(sqrt(part), sqrt(1 - part))
                if distance > largest:
                    continue
                found = _Neighbour(index, city_latitude, city_longitude, distance)
                if count <= 1:
                    largest = distance
                else:
                    _insert(nearest, found, count)
                    if len(nearest) >= count:
                        largest = nearest[-1].distance
                band = largest * (2 * _RANGE) / _PI
        if len(nearest) > 1:
            return nearest
        return [] if found is None else [found]

    def _outwards(self, north: int, east: int) -> tuple[range, range]:
        """Return where to look for the nearest city: first to the south, and then to the north."""
        cities, order = self.database.cities, self._by_latitude
        place = bytes((north >> 12, north >> 4 & 255, (north & 15) << 4 | east & 15))
        place += (east >> 4).to_bytes(2)
        length = len(order) or len(cities)
        first, last = 0, length - 1
        while last - first > 1:
            middle = (first + last) // 2
            if place < cities[order[middle] if order else middle]:
                last = middle
            else:
                first = middle
        return range(first, -1, -1), range(last, length) if first != last else range(0)


def _name_test(pattern: re.Pattern[bytes], *, is_wanted: bool) -> Accept:
    return lambda _index, record: (pattern.search(record[HEADER_LENGTH:]) is not None) is is_wanted


def _scaled(part: float) -> int:
    """Return a coordinate with 20 bits. Perl limits what does not fit into an integer."""
    return min(int(part * _RANGE + 0.5), _LARGEST_INTEGER) & (_RANGE - 1)


def _insert(nearest: list[_Neighbour], found: _Neighbour, count: int) -> None:
    """Add a city to a list with the closest ones first."""
    position = next(
        (i for i, other in enumerate(nearest) if found.distance < other.distance), len(nearest)
    )
    nearest.insert(position, found)
    del nearest[count:]


def _distance_and_bearing(origin: tuple[float, float], city: _Neighbour) -> tuple[str, int]:
    latitude, longitude = origin
    distance = f"{2 * _EARTH_RADIUS * city.distance:.2f}"
    bearing = atan2(
        sin(city.longitude - longitude) * cos(city.latitude - latitude),
        cos(latitude) * sin(city.latitude)
        - sin(latitude) * cos(city.latitude) * cos(city.longitude - longitude),
    )
    return distance, int(bearing * 180 / _PI + 360.5) % 360
