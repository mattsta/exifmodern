"""Correct the clock of a camera, also one that runs too fast or too slow.

Source: ../exiftool/lib/Image/ExifTool/Geotag.pm, subs ConvertGeosync and ApplySyncCorr.
"""

from __future__ import annotations

lazy import re
lazy import time
lazy from bisect import bisect_right
lazy from dataclasses import field
lazy from math import remainder
lazy from pathlib import Path

lazy from exifmodern.geotag.track import (
    SECONDS_PER_DAY,
    GeotagError,
    exact_time,
    shown_time,
    unix_time,
)
lazy from exifmodern.given_path import GivenPath
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.read_dispatch import build_dispatched_read_graph
lazy from exifmodern.read_graph_runtime.models import ReadGraph
lazy from exifmodern.safe_expression.vm import perl_string

_DATED_RE = re.compile(r"(\d+:\d+:\d+)\s+\d+", re.ASCII)
_NUMBER_RE = re.compile(r"(?=\d|\.\d)\d*(?:\.\d*)?", re.ASCII)
# where the time of an image is looked for
_TIME_TAGS = (
    *("SubSecDateTimeOriginal", "SubSecCreateDate", "SubSecModifyDate"),
    *("DateTimeOriginal", "CreateDate", "ModifyDate", "FileModifyDate"),
)


@dataclass(eq=False, slots=True)
class Geosync:
    """What to add to the times of images, in seconds."""

    offset: float = 0
    # by the times of images. With two or more, the offset changes with the time.
    points: dict[float, float] = field(default_factory=dict)
    # what ExifTool prints with -v, with the level from which on it does
    messages: list[tuple[int, str]] = field(default_factory=list)

    def add(self, value: str) -> None:
        """Use a value of the tag Geosync, as well as those before it.

        It is a difference such as ``-1:20``, ``GPSTIME@IMAGETIME``, ``GPSTIME@FILE``, or a file
        that has both times. Raises GeotagError if it is none of them.
        """
        image_time = gps_time = ""
        file: Path | None = None
        if "@" in value:
            gps_time, _, image_time = value.partition("@")
            if GivenPath(image_time).is_file():
                file, image_time = GivenPath(image_time), ""
        elif (not value[:1].isdigit() or ":" not in value) and GivenPath(value).is_file():
            file = GivenPath(value)
        if file is not None:
            gps_time, image_time = self._times_of_file(file, gps_time)
        if gps_time:
            self._add_times(gps_time, image_time)
        else:
            self.offset = _difference(value)

    def _add_times(self, gps_time: str, image_time: str) -> None:
        image_date, gps_date = _DATED_RE.match(image_time), _DATED_RE.match(gps_time)
        # a time without a date is of the same day as the other, or of today
        date = (image_date and image_date[1]) or (gps_date and gps_date[1])
        day = date or time.strftime("%Y:%m:%d")
        image_seconds = unix_time(
            image_time if image_date else f"{day} {image_time}", is_local=True
        )
        if image_seconds is None:
            raise GeotagError(f"Invalid image time '{image_time}'")
        gps_seconds = unix_time(gps_time if gps_date else f"{day} {gps_time}", is_local=True)
        if gps_seconds is None:
            raise GeotagError(f"Invalid GPS time '{gps_time}'")
        if not (image_date and gps_date):
            # the two are less than half a day apart
            difference = remainder(image_seconds - gps_seconds, SECONDS_PER_DAY)
            if not gps_date:
                gps_seconds = image_seconds - difference
            else:
                image_seconds = gps_seconds + difference
        self.offset = gps_seconds - image_seconds
        if date:
            self.points[exact_time(image_seconds)] = self.offset
            self.messages += [
                (1, "Added Geosync point:"),
                (1, f"  GPS time stamp:  {shown_time(gps_seconds)}"),
                (1, f"  Image date/time: {shown_time(image_seconds)}"),
            ]

    def _times_of_file(self, file: Path, gps_time: str) -> tuple[str, str]:
        graph = build_dispatched_read_graph(file)
        if not gps_time:
            gps_time = _value(graph, "GPSDateTime")
            if not gps_time and (gps_time := _value(graph, "GPSTimeStamp")):
                gps_time += "Z"
        if not gps_time:
            raise GeotagError(f"No GPSTimeStamp in '{file}")
        for name in _TIME_TAGS:
            if image_time := _value(graph, name):
                self.messages.append((2, f"Geosyncing with {name} from '{file}'"))
                return gps_time, image_time
        raise GeotagError(f"No image timestamp in '{file}'")

    def offset_at(self, moment: float) -> float:
        """Return what to add to a time. A clock gains or loses the same in each second."""
        if len(self.points) < 2:
            return self.offset
        times = sorted(self.points)
        second = min(max(bisect_right(times, moment), 1), len(times) - 1)
        start, end = times[second - 1], times[second]
        part = (moment - start) / (end - start)
        return self.points[end] * part + self.points[start] * (1 - part)


def _difference(value: str) -> float:
    """Return the seconds of a difference such as ``-1 02:03:04.5``, with a day at the start."""
    numbers = [float(number) for number in _NUMBER_RE.findall(value)]
    if not numbers:
        raise GeotagError("Invalid value (please refer to geotag documentation)")
    units = (1, 60, 3600, SECONDS_PER_DAY)
    seconds = sum(unit * number for unit, number in zip(units, reversed(numbers), strict=False))
    return -seconds if value.lstrip().startswith("-") else seconds


def _value(graph: ReadGraph, name: str) -> str:
    """Return the preferred tag with a name, before it is converted to text."""
    for tag in graph.tags:
        if tag.name == name and not tag.is_duplicate:
            value = tag.value if tag.numeric_value is None else tag.numeric_value
            return perl_string(value) if isinstance(value, (str, int, float)) else ""
    return ""
