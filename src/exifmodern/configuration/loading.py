"""Load a configuration file of ExifTool, with tags and settings of the user."""

from __future__ import annotations

lazy from dataclasses import field
lazy from pathlib import Path

lazy from exifmodern.configuration.perl_data import PerlFile, PerlItem, read_perl_data
lazy from exifmodern.configuration.user_tables import UserTables
lazy from exifmodern.geolocation.database import use_cities
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.tables import use_changes

_USER = "Image::ExifTool::UserDefined"


@dataclass(slots=True)
class Configuration:
    """What a file sets, besides its tags."""

    # options as for -api, such as ``Duplicates``
    options: dict[str, str | None] = field(default_factory=dict)
    # arguments that come before those of a command
    arguments: list[str] = field(default_factory=list)


def load_configuration(*sources: str | Path) -> Configuration:
    """Use the tags of configuration files from now on, in addition to those of ExifTool.

    A path is read, and text is the configuration itself. Later ones add to those before them.
    Without any, only ExifTool's own tags are left. This is for the whole program.

    Raises ``PerlDataError`` for a file that does more than to define things, and ``OSError`` if it
    cannot be read.
    """
    found = PerlFile()
    for source in sources:
        text = source.read_text("latin-1") if isinstance(source, Path) else source
        found = read_perl_data(text, found)
    changes = UserTables(found) if sources else None
    use_changes(changes)
    if changes is None:
        use_cities([])
    else:
        use_cities(changes.cities(), changes.names_of_places())
    options = found.hashes.get(f"{_USER}::Options", {})
    arguments = found.lists.get(f"{_USER}::Arguments", [])
    return Configuration(
        options={name: _text(value) for name, value in options.items()},
        arguments=[item for item in arguments if isinstance(item, str)],
    )


def _text(value: PerlItem) -> str | None:
    return value if isinstance(value, str) else None
