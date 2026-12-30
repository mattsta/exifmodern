"""Read track logs in XML: GPX, KML and the formats of Garmin.

ExifTool does not parse XML. It goes from one ``>`` to the next one, collects what it knows
until it has a position and a time, and takes the elements around a point as its limits. A log
that has something before its XML is read line by line instead.

Source: ../exiftool/lib/Image/ExifTool/Geotag.pm, sub LoadTrackLog.
"""

from __future__ import annotations

lazy import re
lazy from dataclasses import field

lazy from exifmodern.geotag.track import (
    KINDS,
    XML_TAGS,
    Fix,
    FixValue,
    LogState,
    as_number,
    exact_time,
    xml_time,
)
lazy from exifmodern.light_dataclasses import dataclass

_SIMPLE_RE = re.compile(r"[^<]+</[^>]+>")
_FIRST_SPACE_RE = re.compile(r"\s+<", re.ASCII)
_SPACE_RE = re.compile(r"\s+", re.ASCII)
_COORDINATES_RE = re.compile(r"(\S+)\s+(\S+)\s+(\S+)(</gx:coord>)", re.ASCII)
_EQUALS_RE = re.compile(r"\s*=\s*(['\"])\s*", re.ASCII)
_ATTRIBUTE_RE = re.compile(r"(?:\w+:)?(\w+)=(['\"])(.*?)\2", re.ASCII)
_ELEMENT_RE = re.compile(r"([^<>]*)<(/)?(?:\w+:)?(\w+)(?:>|$)", re.ASCII)
_NUMBER_RE = re.compile(r"[+-]?\d+\.?\d*", re.ASCII)
_DESCRIBED_TIME_RE = re.compile(
    r"[\s>](\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2}(?:\.\d+)?)", re.ASCII
)
# of these there is a flag, but no kind
_OTHER_KINDS = frozenset({"atemp", "err"})

type _Place = tuple[FixValue, FixValue, FixValue]


@dataclass(eq=False, slots=True)
class XmlReader:
    state: LogState
    _fix: Fix = field(default_factory=dict)
    # the point that began last, which also gets what comes after its time
    _open: Fix | None = None
    # other coordinates of one KML element, and times that wait for coordinates
    _places: list[_Place] = field(default_factory=list)
    _times: list[str] = field(default_factory=list)
    # how many KML elements had a period
    _periods: int = 0

    def read_line(self, line: str) -> None:
        """Read what comes before a ``>``, and that."""
        if _SIMPLE_RE.match(line):
            if space := _FIRST_SPACE_RE.match(line):
                line = line[space.end() - 1 :]
            # Google separates the coordinates of a KML track by spaces
            line = _COORDINATES_RE.sub(r"\1,\2,\3\4", line, count=1)
            parts = [line]
        else:
            line = _EQUALS_RE.sub(r"=\1", line)
            parts = [part for part in _SPACE_RE.split(line) if part]
        has_cell = False
        for part in parts:
            position = 0
            if match := _ATTRIBUTE_RE.match(part):
                self._keep(match[1].lower(), match[3])
                position = match.end()
            for element in _ELEMENT_RE.finditer(part, position):
                tag = element[3].lower()
                has_cell = has_cell or (tag == "td" and not element[1])
                self._read_element(element[1], tag, is_end=bool(element[2]))
        if has_cell and not self._fix.get("time"):
            # the description of a KML point may have its time, which ExifTool takes for UTC
            if match := _DESCRIBED_TIME_RE.search(line):
                self._fix["time"] = f"{match[1]}T{match[2]}Z"

    def _name(self, tag: str) -> str | None:
        known = XML_TAGS.get(tag)
        return self.state.user_tags.get(tag) if known is None else known

    def _keep(self, tag: str, value: str) -> None:
        name = self._name(tag)
        if not name:
            return
        self._fix[name] = value if name != "alt" or _NUMBER_RE.match(value) else None
        if name in KINDS or name in _OTHER_KINDS:
            self.state.track.kinds.add(KINDS.get(name, name))

    def _read_element(self, text: str, tag: str, *, is_end: bool) -> None:
        name = self._name(tag)
        if name == "":
            if not is_end:
                self._fix = self._open = {}
                self._places = []
                return
            if self._open is not None and self._fix:
                for key, value in self._fix.items():
                    if self._open.get(key) is None:
                        self._open[key] = value
                self._open = None
        if text:
            if name == "coords":
                self._keep_coordinates(text)
            elif tag == "when" and self._fix.get("time"):
                self._times.append(text)
            else:
                self._keep(tag, text)
            return
        self._finish_point()

    def _keep_coordinates(self, text: str) -> None:
        fix = self._fix
        place = fix.get("lon"), fix.get("lat"), fix.get("alt")
        if None not in place:
            self._places.append(place)
        parts = [*text.rstrip(",").split(","), None, None]
        fix["lon"], fix["lat"], fix["alt"] = parts[:3]
        if fix["alt"] not in {None, "", "0"}:
            self.state.track.kinds.add("alt")

    def _finish_point(self) -> None:
        fix, state = self._fix, self.state
        latitude, longitude = fix.get("lat"), fix.get("lon")
        if latitude is None or longitude is None:
            return
        if fix.get("time") is None:
            if not self._times:
                return
            fix["time"] = self._times.pop(0)
        if not (_NUMBER_RE.match(str(latitude)) and _NUMBER_RE.match(str(longitude))):
            state.tell_once("Coordinate format error")
            return
        moment = xml_time(fix["time"])
        if moment is None:
            state.tell_once("Timestamp format error")
            return
        if any(fix.get(name) is not None for name in ("pdop", "hdop", "nsats")):
            state.has_quality = True
        if fix.get("begin") not in {None, "", "0"}:
            begin = xml_time(fix["begin"])
            fix["begin"] = None
            if begin is not None and begin < moment:
                self._add_places(begin, moment)
        state.add_dated(moment, fix)
        self._fix, self._places = {}, []

    def _add_places(self, begin: float, end: float) -> None:
        """Add the coordinates before the last ones, in even steps of time."""
        fix, state = self._fix, self.state
        self._periods += 1
        fix["span"] = self._periods
        # with just one, the camera was there from the beginning to the end
        places = self._places or [(fix.get("lon"), fix.get("lat"), fix.get("alt"))]
        for number, (longitude, latitude, altitude) in enumerate(places):
            moment = begin + (end - begin) * (number / len(places))
            if not number and exact_time(moment) in state.track.points:
                moment += 0.001
            place: Fix = {"lon": longitude, "lat": latitude, "alt": altitude, "span": self._periods}
            state.add(moment, place)
            state.count -= 1


def has_same_period(first: Fix, second: Fix) -> bool:
    """Whether two points come from one KML element with a period."""
    span = first.get("span")
    return bool(span) and as_number(span) == as_number(second.get("span"))
