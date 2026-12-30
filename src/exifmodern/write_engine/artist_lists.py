"""Keep several artists in the one text of EXIF:Artist, as the Metadata Working Group wants.

Source: lib/Image/ExifTool/MWG.pm, subs OverwriteStringList and ListToString.
"""

from __future__ import annotations

lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.session import Session, string_list
lazy from exifmodern.write_engine.new_values import NewValue
lazy from exifmodern.write_engine.rules import WriteRule

_ARTIST = "315"


def is_artist_list(rule: WriteRule) -> bool:
    """Whether a tag is EXIF:Artist as a list. Other tags of EXIF with a list have no text."""
    return rule.info.tag_id == _ARTIST and rule.info.has("List")


def changed_artists(session: Session, change: NewValue, old: str | None) -> tuple[bool, str | None]:
    """Return whether the text changes, and the new one, which is ``None`` to delete the tag."""
    mode = str(session.option("WriteMode") or "").lower()
    if ("c" if old is None else "w") not in mode:
        return False, None
    artists: list[str] = []
    place: int | None = None
    if change.old_values is not None and old is not None:
        known = string_list(session, old)
        for artist in map(perl_string, known if isinstance(known, list) else [known]):
            if artist not in change.old_values:
                artists.append(artist)
            else:
                place = place or len(artists)
    place = len(artists) if place is None else place
    artists[place:place] = [value for value in change.values or [] if isinstance(value, str)]
    return True, "; ".join(map(_quoted, artists)) if artists else None


def _quoted(artist: str) -> str:
    if not (artist.startswith('"') or "; " in artist):
        return artist
    return '"' + artist.replace('"', '""') + '"'
