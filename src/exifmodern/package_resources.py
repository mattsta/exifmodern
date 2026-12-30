"""Where the data files of the package are.

They are files in a folder. ``importlib.resources`` could also find data in an archive, but the tag
tables have to be beside each other in a folder, and it loads 20 modules that nothing else needs.
"""

from __future__ import annotations

lazy import csv
lazy import errno
lazy from functools import cache
lazy from importlib import metadata
lazy from pathlib import Path
lazy from typing import Literal

type GeneratedIndex = Literal["lists", "tag_lookup", "tags"]

_PACKAGE = Path(__file__).parent


@cache
def runtime_data_resource_path(*parts: str) -> Path | None:
    """Return the path of a data file, or ``None`` if the package does not have it."""
    path = _PACKAGE.joinpath("data", *parts)
    return path if path.is_file() else None


def missing_package_file(error: OSError) -> str | None:
    """Return the name of the package's own file that an error is about, if it is about one."""
    name = error.filename
    if not isinstance(name, (str, Path)) or not Path(name).is_relative_to(_PACKAGE):
        return None
    return Path(name).relative_to(_PACKAGE.parent).as_posix()


def installed_files() -> tuple[int, list[str]]:
    """Return how many files an installer has put into the package, and those that are wrong now.

    A file is wrong if it is missing, or has another size than in the record of the installer. There
    is nothing to compare with if the program runs from its source.
    """
    try:
        # metadata.files() leaves out the files that are missing
        record = metadata.distribution("exifmodern").read_text("RECORD") or ""
    except metadata.PackageNotFoundError:
        return 0, []
    checked, wrong = 0, []
    for name, _checksum, size in csv.reader(record.splitlines()):
        if name.startswith("exifmodern/") and not name.endswith(".pyc"):
            checked += 1
            path = _PACKAGE.parent / name
            if not path.is_file() or (size and path.stat().st_size != int(size)):
                wrong.append(name)
    return checked, wrong


def tag_tables_path() -> Path:
    """The directory of tag tables, exported by ``perl/export_tag_tables.pl``."""
    return _required_resource_path("tag_tables", "Exif.tables").parent


def tag_programs_path() -> Path | None:
    """The tables' compiled expressions, built by ``scripts/build-tag-programs.py``."""
    return runtime_data_resource_path("tag_tables", "expressions.programs")


def _required_resource_path(*parts: str) -> Path:
    path = runtime_data_resource_path(*parts)
    if path is None:
        place = str(_PACKAGE.joinpath("data", *parts))
        raise FileNotFoundError(errno.ENOENT, "exifmodern is missing its data file", place)
    return path


def generated_index_package_path() -> Path:
    """The list of what ``scripts/build-generated-index.py`` built, next to the lists."""
    return _required_resource_path("generated-index", "manifest.json")


def generated_index_path(name: GeneratedIndex) -> Path:
    return _required_resource_path("generated-index", f"{name}.json")


def html_dump_path() -> Path:
    """The parts that every ``-htmlDump`` page has, exported by ``perl/html_dump.pl``."""
    return _required_resource_path("html_dump.json")


def geolocation_database_path() -> Path:
    """The database of cities, which ``exifmodern-dev geonames-build`` makes from GeoNames."""
    return _required_resource_path("geolocation", "Geolocation.dat")
