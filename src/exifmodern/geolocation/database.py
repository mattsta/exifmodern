"""The database of cities. Source: ../exiftool/lib/Image/ExifTool/Geolocation.pm.

A city is a packed record of 13 bytes and its name, in UTF-8. Searches work on the records as
they are in the file, because it takes too long to make an object of each.

The database of the package comes from GeoNames, by ``exifmodern-dev geonames-build``. It has a file
more than those of ExifTool, with exact populations and coordinates.
"""

from __future__ import annotations

lazy import re
lazy import struct
lazy import sys
lazy from bisect import bisect_right
lazy from dataclasses import field
lazy from functools import cache
lazy from pathlib import Path

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.package_resources import geolocation_database_path

HEADER_LENGTH = 13
FEATURE_BITS = 0x3F
_FILE_NAME = "Geolocation.dat"
_NAMES_FILE = "AltNames.dat"
_EXACT_FILE = "Exact.dat"
_LANGUAGE_FOLDER = "GeoLang"
_VERSION_RE = re.compile(rb"Geolocation(\d+\.\d+)\t(\d+)")
_LIMIT_RE = re.compile(rb" (\d+) ")
_WRONG_NUMBER = "Bad number of entries in Geolocation database"
_CITY_RE = re.compile(rb"([\0-\xff]{%d}[^\n]*)\n" % HEADER_LENGTH)
_HEADER = struct.Struct(">HBHIHBB")
# the population, and the coordinates in units of 0.00001 degrees
_EXACT = struct.Struct(">Iii")
_VALUES_OF_CITY = 10
# the largest places in the lists that fit into a record
_MOST_COUNTRIES, _MOST_ZONES, _MOST_REGIONS = 0xFF, 0x1FF, 0xFFF
_MOST_SUBREGIONS, _MOST_OLD_SUBREGIONS = 0xFFFF, 0x7FFF
_LANGUAGE_RE = re.compile(r"[a-z]{2}(_[a-z]{2})?")
# a line of a Perl hash, such as: 'US,' => 'Vereinigte Staaten',
_TRANSLATION_RE = re.compile(
    rb"^\s*(?:'((?:[^'\\\n]|\\.)*)'|(\w+)) => '((?:[^'\\\n]|\\.)*)',", re.MULTILINE
)
# a line that begins with this ends each list
_END = b"\n\0\0\0\0"
_LAST_END = b"\n\0\0\0\0\0\n"
_END_LENGTH = 6
# the older format has no list of feature codes, and the high bit of the time zone elsewhere
_OLD_VERSION = b"1.02"
_OLD_FEATURE_CODES = (
    "Other PPL PPLA PPLA2 PPLA3 PPLA4 PPLA5 PPLC PPLCH PPLF PPLG PPLL PPLR PPLS STLMT PPLX"
)


class GeolocationError(Exception):
    """Why no city was found, as a warning of ExifTool."""


class _CutOffError(ValueError):
    """The end of the database is missing."""


@dataclass(frozen=True, slots=True)
class City:
    """What the database knows about a city."""

    name: str
    region: str
    subregion: str
    country_code: str
    country: str
    time_zone: str
    feature_code: str
    population: int | float
    latitude: str
    longitude: str
    feature_type: str


@dataclass(eq=False, slots=True)
class CityDatabase:
    """The cities, in the order of their latitudes, and the lists that their records refer to."""

    path: Path
    # with other names of the cities, if there is such a file
    names_path: Path
    version: bytes
    comment: bytes
    cities: list[bytes]
    # a code of two letters, and the name
    countries: list[bytes]
    regions: list[bytes]
    subregions: list[bytes]
    time_zones: list[bytes]
    feature_codes: list[str]
    feature_types: dict[str, str]
    # the places of the cities that the user added, in their order
    own: list[int] = field(default_factory=list)
    # why ``alternate_names`` is empty although there is a file
    names_warning: str = ""
    # what the records round, for each city: only the database of the package has it
    exact: bytes = b""
    _alternate_names: list[bytes] | None = field(default=None)
    # names of the user, by the language
    own_names: dict[str, dict[bytes, bytes]] = field(default_factory=dict)
    _translations: dict[str, dict[bytes, bytes]] = field(default_factory=dict)

    @property
    def description(self) -> str:
        """Which file this is, for verbose output."""
        limit = _LIMIT_RE.search(self.comment)
        population = limit[1].decode() if limit else "0"
        count = f"{len(self.cities)} cities with population > {population}"
        return f"{self.path} v{self.version.decode()}: {count}"

    @property
    def is_old(self) -> bool:
        return self.version == _OLD_VERSION

    def places(self, record: bytes) -> tuple[bytes, bytes, bytes, bytes]:
        """Return the code and the name of a city's country, its region and its subregion."""
        _, _, _, code, subregion, _, _ = _HEADER.unpack_from(record)
        country = self.countries[code >> 24]
        if self.is_old:
            subregion &= 0x7FFF
        return country[:2], country[2:], self.regions[code & 0xFFF], self.subregions[subregion]

    def city(self, index: int, language: str = "") -> City:
        """Unpack a record, with names in a language such as ``zh_cn``. Source: sub GetEntry."""
        record = self.cities[index]
        high_latitude, low, high_longitude, code, subregion, zone, feature = _HEADER.unpack_from(
            record
        )
        if subregion & 0x8000 if self.is_old else feature & 0x80:
            zone += 0x100
        latitude = (high_latitude << 4 | low >> 4) * 180 / 0x100000 - 90
        longitude = (high_longitude << 4 | low & 15) * 360 / 0x100000 - 180
        population = float(f"{code >> 16 & 15}.{code >> 12 & 15}e{code >> 20 & 15}")
        if self.exact:
            number, north, east = _EXACT.unpack_from(self.exact, index * _EXACT.size)
            population, latitude, longitude = float(number), north / 1e5, east / 1e5
        number = feature & FEATURE_BITS
        feature_code = self.feature_codes[number] if number < len(self.feature_codes) else "Other"
        feature_type = self.feature_types.get(feature_code, "")
        name = record[HEADER_LENGTH:]
        country_code, country, region, subregion_name = self.places(record)
        if names := self.translations(language):
            code = country_code
            name = (
                names.get(b"%b%b,%b,%b" % (code, region, subregion_name, name))
                or names.get(b"%b%b,%b" % (code, region, name))
                or names.get(b"%b,%b" % (code, name))
                or names.get(b",%b" % name)
                or names.get(name, name)
            )
            subregion_name = names.get(b"%b%b,%b," % (code, region, subregion_name)) or names.get(
                subregion_name, subregion_name
            )
            region = names.get(b"%b%b," % (code, region)) or names.get(region, region)
            country = names.get(b"%b," % code) or names.get(country, country)
            if translated := names.get(feature_code.encode()):
                feature_type = _text(translated)
        return City(
            name=_text(name),
            region=_text(region),
            subregion=_text(subregion_name),
            country_code=_text(country_code),
            country=_text(country),
            time_zone=_text(self.time_zones[zone]),
            feature_code=feature_code,
            population=int(population) if population.is_integer() else population,
            latitude=f"{latitude:.4f}",
            longitude=f"{longitude:.4f}",
            feature_type=feature_type,
        )

    def translations(self, language: str) -> dict[bytes, bytes]:
        """Return the names in a language, by the keys of ExifTool's folder ``GeoLang``."""
        own_names = self.own_names.get(language, {})
        if not language or (language == "en" and not own_names):
            return {}
        if language not in self._translations:
            self._translations[language] = self._read_translations(language) | own_names
        return self._translations[language]

    def _read_translations(self, language: str) -> dict[bytes, bytes]:
        path = self.names_path.parent / _LANGUAGE_FOLDER / f"{language}.pm"
        if not _LANGUAGE_RE.fullmatch(language) or not path.is_file():
            return {}
        names = {
            key or code: name for key, code, name in _TRANSLATION_RE.findall(path.read_bytes())
        }
        # only a few names have quotes
        return {
            _unquoted(key) if b"\\" in key else key: _unquoted(name) if b"\\" in name else name
            for key, name in names.items()
        }

    def add(self, values: list[str]) -> None:
        """Add a city of the user. Source: sub AddEntry.

        ``values`` are its name, region, subregion, code and name of the country, time zone, feature
        code, population, latitude and longitude, and maybe other names.
        """
        if len(values) < _VALUES_OF_CITY:
            name = values[0] if values else ""
            raise GeolocationError(
                f"Too few arguments in {name} definition (check for updated format)"
            )
        if len(values[3]) != 2:
            raise GeolocationError(f"Country code '{values[3]}' is not 2 characters")
        name, region, subregion, code, country, zone, feature, number, north, east = values[:10]
        feature, _, kind = feature.partition(" ")
        if kind:
            self.feature_types[feature] = kind
        upper = [known.upper() for known in self.feature_codes]
        is_new = bool(feature) and feature.upper() not in upper
        if is_new and not self.is_old and len(upper) <= FEATURE_BITS:
            self.feature_codes.append(feature.upper())
            upper.append(feature.upper())
        feature_number = upper.index(feature.upper()) if feature.upper() in upper else 0
        country_number = next(
            (
                number
                for number, known in enumerate(self.countries)
                if known[:2].lower() == code.lower().encode()
            ),
            len(self.countries),
        )
        if country_number > _MOST_COUNTRIES:
            raise GeolocationError("AddEntry: Too many countries")
        if country_number == len(self.countries) or country:
            self.countries[country_number : country_number + 1] = [f"{code}{country}".encode()]
        zone_number = _number_in(self.time_zones, zone, _MOST_ZONES, "time zones")
        region_number = _number_in(self.regions, region, _MOST_REGIONS, "regions")
        most = _MOST_OLD_SUBREGIONS if self.is_old else _MOST_SUBREGIONS
        subregion_number = _number_in(self.subregions, subregion, most, "subregions")
        if zone_number > 0xFF:
            feature_number |= 0 if self.is_old else 0x80
            subregion_number |= 0x8000 if self.is_old else 0
            zone_number -= 0x100
        digits = f"{float(number):.1e}"
        population = int(digits[-1]) << 20 | int(digits[0]) << 16 | int(digits[2]) << 12
        latitude = int((float(north) + 90) / 180 * 0x100000 + 0.5) & 0xFFFFF
        longitude = int((float(east) + 180) / 360 * 0x100000 + 0.5) & 0xFFFFF
        record = _HEADER.pack(
            latitude >> 4,
            (latitude & 15) << 4 | longitude & 15,
            longitude >> 4,
            country_number << 24 | population | region_number,
            subregion_number,
            zone_number,
            feature_number,
        )
        record += name.encode("latin-1")
        place = bisect_right(self.cities, record[:3], key=lambda known: known[:3])
        self.alternate_names()
        self.cities.insert(place, record)
        self.own = [*(known + (known >= place) for known in self.own), place]
        if self._alternate_names:
            others = "\n".join(
                [*(value.replace(",", "\n") for value in values[10:11]), *values[11:]]
            )
            self._alternate_names.insert(place, others.encode("latin-1"))
        if self.exact:
            exact = _EXACT.pack(
                int(float(number)), round(float(north) * 1e5), round(float(east) * 1e5)
            )
            at = place * _EXACT.size
            self.exact = self.exact[:at] + exact + self.exact[at:]

    def alternate_names(self) -> list[bytes]:
        """Return other names of each city, one in a line, if there is a file with such names."""
        if self._alternate_names is None:
            self._alternate_names = self._read_alternate_names()
        return self._alternate_names

    def _read_alternate_names(self) -> list[bytes]:
        if not self.names_path.is_file():
            return []
        try:
            data = self.names_path.read_bytes()
        except OSError:
            self.names_warning = f"Error reading {self.names_path.parent}/{_NAMES_FILE}"
            return []
        names = data.removesuffix(b"\0").split(b"\0")
        if len(names) != len(self.cities):
            self.names_warning = "Bad number of entries in AltNames database"
            return []
        return names


def _number_in(names: list[bytes], name: str, most: int, kind: str) -> int:
    """Return the place of a name in a list, whatever its case. A new one is added.

    ``most`` is the largest place that a record can have.
    """
    wanted = name.encode("latin-1")
    for number, known in enumerate(names):
        if known.lower() == wanted.lower():
            return number
    if len(names) > most:
        raise GeolocationError(f"AddEntry: Too many {kind}")
    names.append(wanted)
    return len(names) - 1


def _text(value: bytes) -> str:
    return value.decode("utf-8", "replace")


def _unquoted(text: bytes) -> bytes:
    return re.sub(rb"\\(['\\])", rb"\1", text)


_own_cities: list[list[str]] = []
_own_names: dict[str, dict[bytes, bytes]] = {}


def use_cities(cities: list[list[str]], names: dict[str, dict[bytes, bytes]] | None = None) -> None:
    """Add places of the user, and names in some languages, to each database.

    They replace those before.
    """
    _own_cities[:] = cities
    _own_names.clear()
    _own_names.update(names or {})
    city_database.cache_clear()


@cache
def city_database(folder: str = "") -> CityDatabase:
    """Return the database in a folder or that of the package, with the cities of the user."""
    database = _database_of(folder)
    for city in _own_cities:
        try:
            database.add(city)
        except GeolocationError as error:
            print(error, file=sys.stderr)
    database.own_names = dict(_own_names)
    return database


def _database_of(folder: str) -> CityDatabase:
    """Return the database in a folder that a user gave, or else that of the package.

    Source: the end of the declarations in Geolocation.pm. The values of a folder are always those
    that ExifTool has for it, so its ``Exact.dat`` does not count.
    """
    default = geolocation_database_path()
    names_path = Path(folder or default.parent, _NAMES_FILE)
    if folder:
        try:
            return _read_database(Path(folder, _FILE_NAME), names_path)
        except OSError:
            print(f"Error reading {folder}/{_FILE_NAME}", file=sys.stderr)
        except _CutOffError:
            print(f"Error reading {folder}/{_FILE_NAME} (truncated file?)", file=sys.stderr)
        except ValueError as error:
            if error.args:
                print(error, file=sys.stderr)
    database = _read_database(default, names_path)
    database.exact = default.with_name(_EXACT_FILE).read_bytes()
    return database


def _read_database(path: Path, names_path: Path) -> CityDatabase:
    """Source: sub ReadDatabase."""
    data = path.read_bytes()
    first, _, rest = data.partition(b"\n")
    match = _VERSION_RE.match(first)
    if match is None:
        raise ValueError("Bad format Geolocation database")
    version, comment = match[1], rest.partition(b"\n")[0]
    if version not in {_OLD_VERSION, b"1.03"}:
        which = "database" if float(version) < 1.03 else "ExifTool"
        raise ValueError(f"Incompatible Geolocation database (update your {which})")
    if _LIMIT_RE.search(comment) is None:
        raise ValueError
    start = len(first) + len(comment) + 2
    if data.rfind(_LAST_END) < 0:
        # part of the file is missing
        if _count_cities(data, start) != int(match[2]):
            raise ValueError(_WRONG_NUMBER)
        raise _CutOffError
    end, lists = _lists(data, 4 if version == _OLD_VERSION else 5)
    cities = _CITY_RE.findall(data, start, end)
    if len(cities) != int(match[2]):
        raise ValueError(_WRONG_NUMBER)
    countries, regions, subregions, time_zones, *features = lists
    codes, types = _OLD_FEATURE_CODES.split(), dict[str, str]()
    if features:
        pairs = [_text(line).partition(" ") for line in features[0]]
        codes = [code for code, _, _ in pairs]
        types = {code: name for code, separator, name in pairs if separator}
    return CityDatabase(
        path,
        names_path,
        version,
        comment,
        cities,
        countries,
        regions,
        subregions,
        time_zones,
        feature_codes=codes,
        feature_types=types,
    )


def _count_cities(data: bytes, position: int) -> int:
    """Return how many cities there are up to the end of a file that is not complete."""
    count = 0
    while position < len(data):
        end = data.find(b"\n", position)
        if end - position == _END_LENGTH - 1 and b"\0\0\0\0" in data[position:end]:
            break
        while 0 <= end < position + HEADER_LENGTH:
            # the record itself has a byte like the end of a line
            end = data.find(b"\n", end + 1)
        position = end + 1 if end >= 0 else len(data)
        count += 1
    return count


def _lists(data: bytes, count: int) -> tuple[int, list[list[bytes]]]:
    """Return where the cities end, and the lists after them.

    This starts at the end of the file: the records of cities may have a line like the last one
    of a list, and the lists only have text.
    """
    end = data.rfind(_END)
    lists: list[list[bytes]] = []
    for _ in range(count):
        start = data.rfind(_END, 0, end)
        if start < 0:
            raise ValueError("Bad format Geolocation database")
        lists.append(data[start + 1 : end + 1].split(b"\n")[1:-1])
        end = start
    return end + 1, lists[::-1]
