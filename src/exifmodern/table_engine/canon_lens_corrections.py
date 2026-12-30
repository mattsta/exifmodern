"""Read how Canon cameras correct what a lens does to a picture.

A block has some settings, and then curves whose places and sizes depend on the camera and the
lens. ExifTool changes its tag table for each block. Here a block gets a copy of the table.

Source: ../exiftool/lib/Image/ExifTool/Canon.pm, sub SetupVignettingCorr.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Callable
lazy from functools import lru_cache

lazy from exifmodern.json_types import JsonObject
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.binary_data import process_binary_data
lazy from exifmodern.table_engine.directories import Directory
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable
lazy from exifmodern.table_engine.values import get_integer

_SMALLEST_BLOCK = 200
# where the picture is not distorted
_UNITY = 16384
_WRAPPED_BLOCK = 352
_FEWEST_KNOTS = 4
# the number of points of the curves for lenses with an adapter, and the first of these curves
_COUNT_AT, _FIRST_CURVE = 415, 416
_ADAPTER_VERSION = 96
_REMEMBERED_LAYOUTS = 64


@dataclass(frozen=True, slots=True)
class Curve:
    """Where a curve starts, and how many points it has. The unit is a number of two bytes."""

    start: int
    count: int


@dataclass(frozen=True, slots=True)
class _Places:
    """Where the curves start, and the most knots that there is space for."""

    vignetting: int
    axis: int
    distortion: int
    most_knots: int


# the vignetting, the knots of the other curves, the distortion, and a second distortion. None is
# for a curve that a block does not have.
type Curves = tuple[Curve | None, Curve | None, Curve | None, Curve | None]
type Number = Callable[[int], int]


def process_lens_corrections(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessVignettingCorr."""
    layout = lens_correction_layout(session, directory, table)
    return process_binary_data(session, directory, layout)


def lens_correction_layout(session: Session, directory: Directory, table: TagTable) -> TagTable:
    """Return a table with the places of the curves in a block."""
    data, start, size = directory.data, directory.start, directory.length
    order = session.byte_order

    def number(index: int) -> int:
        return get_integer(data, start + 2 * index, 2, order)

    curves = None
    if size >= _SMALLEST_BLOCK:
        if (places := _known_places(number, size)) is not None:
            curves = _flat_curves(number, size, places)
        elif re.search(r"EOS R6$", session.text("Model")):
            curves = _adapter_curves(number, size)
    # without curves, the table already says that nothing follows the settings
    return table if curves is None else _layout(table, curves)


def _is_unity(number: Number, size: int, index: int) -> bool:
    return (index + 1) * 2 <= size and number(index) == _UNITY


def _known_places(number: Number, size: int) -> _Places | None:
    """Return the places in a block that has each curve at a fixed one.

    The version of the block does not tell how it is laid out, but the start of the distortion
    curve does.
    """
    if number(2) == _WRAPPED_BLOCK and _is_unity(number, size, 545):
        return _Places(246, 523, 545, 22)
    if number(1) != size:
        return None
    if number(8):
        return _Places(67, 183, 366, 40) if _is_unity(number, size, 366) else None
    return _Places(69, 185, 368, 16) if _is_unity(number, size, 368) else None


def _flat_curves(number: Number, size: int, places: _Places) -> Curves | None:
    """Return the curves of a block. Their knots tell how long they are, because they rise."""
    knots = previous = 0
    while knots < places.most_knots and (places.axis + knots + 1) * 2 <= size:
        knot = number(places.axis + knots)
        if knot <= previous:
            break
        previous = knot
        knots += 1
    if knots < _FEWEST_KNOTS or (places.distortion + knots + 1) * 2 > size:
        return None
    # each curve also has a point for the center
    vignetting = Curve(places.vignetting, knots + 1)
    return vignetting, Curve(places.axis, knots), Curve(places.distortion, knots + 1), None


def _adapter_curves(number: Number, size: int) -> Curves | None:
    """Return the curves of the first EOS R6 for an EF lens. They follow each other."""
    points = number(_COUNT_AT)
    is_complete = number(1) == size and _is_unity(number, size, _FIRST_CURVE)
    if number(0) & 0xFF != _ADAPTER_VERSION or not is_complete or not 5 <= points <= 25:
        return None
    second = _after_zeros(number, size, _FIRST_CURVE + points)
    axis = _after_zeros(number, size, second + points)
    if not _is_unity(number, size, second) or (axis + points - 1) * 2 > size:
        return None
    if not 0 < number(axis) < number(axis + 1):
        return None
    return None, Curve(axis, points - 1), Curve(_FIRST_CURVE, points), Curve(second, points)


def _after_zeros(number: Number, size: int, index: int) -> int:
    while (index + 1) * 2 <= size and not number(index):
        index += 1
    return index


@lru_cache(maxsize=_REMEMBERED_LAYOUTS)
def _layout(table: TagTable, curves: Curves) -> TagTable:
    """Return a copy of the table in which each hook moves to the next curve."""
    tags = table.properties["TAGS"]
    assert isinstance(tags, dict)
    changed: JsonObject = dict(tags)
    ids = sorted((tag_id for tag_id in tags if table.tags(tag_id)[0].has("Hook")), key=int)
    places = [*curves[: len(ids)]]
    hooks = [
        f"$varSize = {(place.start - int(tag_id)) * 2}" if place is not None else "$varSize += 0"
        for place, tag_id in zip(places, ids[1:], strict=False)
    ]
    hooks += ["$varSize += 0"] * (len(ids) - len(hooks))
    for index, tag_id in enumerate(ids):
        entry = {**table.tags(tag_id)[0].properties, "Hook": hooks[index]}
        if index:
            place = places[index - 1]
            entry["Format"] = "int16s" if place is None else f"int16s[{place.count}]"
            if place is None:
                # nothing is found here
                entry["RawConv"] = "undef"
        changed[tag_id] = [entry]
    return TagTable(table.name, {**table.properties, "TAGS": changed})
