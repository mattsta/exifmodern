"""Read track logs with NMEA sentences, and those of gliders, which are called IGC.

NMEA has no end of a point: several sentences make one, and some have a time without a date.

Source: ../exiftool/lib/Image/ExifTool/Geotag.pm, sub LoadTrackLog.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Sequence
lazy from dataclasses import field

lazy from exifmodern.geotag.track import SECONDS_PER_DAY, Fix, LogState, utc_seconds
lazy from exifmodern.light_dataclasses import dataclass

# seconds that a clock may go back, and those after which a date or a point is an old one
_JITTER = 2
_SEPARATE = 10

_SENTENCE_RE = re.compile(r"(.*)\$([A-Z]{2}(RMC|GGA|GLL|GSA|ZDA)|PMGNTRK|PTNTHPR),")
_CLOCK = r"(\d{2})(\d{2})(\d+(?:\.\d*)?)"
_PLACE = r"(\d*?)(\d{1,2}\.\d+),([NS]),(\d*?)(\d{1,2}\.\d+),([EW])"
_DATE = r"(\d{2})(\d{2})(\d+)"
_DOP = r"(\d+\.?\d*|\.\d+)?"
_IGC_RE = re.compile(
    r"B(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(\d{3})([NS])(\d{3})(\d{2})(\d{3})([EW])([AV])"
    r"(\d{5})(\d{5})",
    re.ASCII,
)
_IGC_DATE_RE = re.compile(r"HFDTE(?:DATE:)?(\d{2})(\d{2})(\d{2})", re.ASCII)
_RMC_RE = re.compile(
    rf"\$[A-Z]{{2}}RMC,{_CLOCK},A?,{_PLACE},(\d*\.?\d*),(\d*\.?\d*),{_DATE}", re.ASCII
)
_GGA_RE = re.compile(
    rf"\$[A-Z]{{2}}GGA,{_CLOCK},{_PLACE},[1-6]?,(\d+)?,(\.\d+|\d+\.?\d*)?,(-?\d+\.?\d*)?,M?",
    re.ASCII,
)
_GLL_RE = re.compile(rf"\$[A-Z]{{2}}GLL,{_PLACE},{_CLOCK},A", re.ASCII)
_GSA_RE = re.compile(
    rf"\$[A-Z]{{2}}GSA,[AM],([23]),((?:\d*,){{11}}(?:\d*)),{_DOP},{_DOP},{_DOP}\*", re.ASCII
)
_ZDA_RE = re.compile(r"\$[A-Z]{2}ZDA,(\d{2})(\d{2})(\d{2}(?:\.\d*)?),(\d+),(\d+),(\d+)", re.ASCII)
_MAGELLAN_RE = re.compile(
    r"\$PMGNTRK,(\d+)(\d{2}\.\d+),([NS]),(\d+)(\d{2}\.\d+),([EW]),(-?\d+\.?\d*),([MF]),"
    rf"{_CLOCK},A,(?:[^,]*,{_DATE})?",
    re.ASCII,
)
_ATTITUDE_RE = re.compile(r"\$PTNTHPR,(-?[\d.]+),[MNO],(-?[\d.]+),[MNO],(-?[\d.]+),[MNO]", re.ASCII)
_KINDS = {"GGA": "alt", "PMGNTRK": "alt", "B": "alt", "RMC": "track", "PTNTHPR": "orient"}


@dataclass(slots=True)
class _Sentence:
    """What one line says. A date is that of its midnight."""

    fix: Fix
    seconds: float | None = None
    date: int | None = None


@dataclass(eq=False, slots=True)
class NmeaReader:
    state: LogState
    # the kind of sentence that begins a point: that of the first one in the log
    first_kind: str
    # of an IGC log, which has it only once
    igc_date: int | None = None
    _fix: Fix = field(default_factory=dict)
    _fix_seconds: float | None = None
    # whether this point is the reason for ``LogState.lacks_dates``
    _is_dateless: bool = False
    _last_date: int | None = None
    _last_seconds: float = 0
    _kinds: set[str] = field(default_factory=set)

    def read_line(self, line: str) -> None:
        kind = "B"
        if self.first_kind != "B":
            match = _SENTENCE_RE.match(line)
            if match is None:
                return
            kind = match[3] or match[2]
            line = line[len(match[1]) :]
        sentence = self._read_igc(line) if kind == "B" else _read_sentence(kind, line)
        if sentence is None:
            return
        if kind in {"GGA", "GSA"}:
            self.state.has_quality = True
        self._kinds.add(kind)
        self._complete_date(sentence)
        self._add(kind, sentence)

    def finish(self) -> None:
        self.state.track.kinds.update(_KINDS[kind] for kind in self._kinds if kind in _KINDS)

    def _read_igc(self, line: str) -> _Sentence | None:
        match = _IGC_RE.match(line)
        if match is None:
            return None
        numbers = [int(part) if part.isdigit() else 0 for part in match.groups()]
        latitude = numbers[3] + (numbers[4] + numbers[5] / 1000) / 60
        longitude = numbers[7] + (numbers[8] + numbers[9] / 1000) / 60
        fix: Fix = {
            "lat": latitude if match[7] == "N" else -latitude,
            "lon": longitude if match[11] == "E" else -longitude,
            "alt": match[14] if match[12] == "A" else None,
        }
        seconds = _seconds_of(match.group(1, 2, 3))
        if self.igc_date and seconds < self._last_seconds - _JITTER:
            self.igc_date += SECONDS_PER_DAY
        return _Sentence(fix, seconds, self.igc_date)

    def _complete_date(self, sentence: _Sentence) -> None:
        """Use the date of a sentence shortly before one that has none."""
        seconds = sentence.seconds
        if seconds is not None and sentence.date is None and self._last_date is not None:
            if seconds < self._last_seconds - _JITTER:
                self._last_seconds -= SECONDS_PER_DAY
                self._last_date += SECONDS_PER_DAY
            if seconds - self._last_seconds < _SEPARATE:
                sentence.date = self._last_date
            else:
                self._last_date, self._last_seconds = None, 0
        if sentence.date is not None:
            self._last_date, self._last_seconds = sentence.date, seconds or 0

    def _add(self, kind: str, sentence: _Sentence) -> None:
        if kind == self.first_kind or self._is_separate(sentence.seconds):
            self._start_point(sentence)
            return
        for name, value in sentence.fix.items():
            if self._fix.get(name) is None:
                self._fix[name] = value
        seconds, date, state, start = sentence.seconds, sentence.date, self.state, self._fix_seconds
        if date is None or seconds is None or start is None or "isDate" in self._fix:
            return
        # now that there is a date, move the point to it
        state.remove_last(start)
        # midnight may be between the start of the point and this sentence
        date -= SECONDS_PER_DAY if seconds < start else 0
        self._fix["isDate"] = 1
        state.has_dates = True
        if self._is_dateless:
            state.lacks_dates = False
        state.add(date + start, self._fix)

    def _is_separate(self, seconds: float | None) -> bool:
        if seconds is None:
            return False
        start = self._fix_seconds
        return start is None or (seconds - start) % SECONDS_PER_DAY >= _SEPARATE

    def _start_point(self, sentence: _Sentence) -> None:
        self._fix, self._fix_seconds = sentence.fix, sentence.seconds
        self._is_dateless = False
        if sentence.date is not None:
            self._fix["isDate"] = 1
            self.state.has_dates = True
            self.state.add(sentence.date + (sentence.seconds or 0), self._fix)
        elif sentence.seconds is not None:
            self._is_dateless = self.state.lacks_dates = True
            self.state.add(sentence.seconds, self._fix)


def igc_date(line: str) -> int | None:
    """Return the date of the flight if a line has it."""
    match = _IGC_DATE_RE.match(line)
    return None if match is None else _date_of(match.group(1, 2, 3))


def _read_sentence(kind: str, line: str) -> _Sentence | None:
    match kind:
        case "RMC":
            return _read_rmc(line)
        case "GGA":
            return _read_gga(line)
        case "GLL":
            found = _GLL_RE.match(line)
            if found is None:
                return None
            return _Sentence(_place_of(found.groups()[:6]), _seconds_of(found.groups()[6:]))
        case "GSA":
            return _read_gsa(line)
        case "ZDA":
            found = _ZDA_RE.match(line)
            if found is None:
                return None
            date = utc_seconds(int(found[6]), int(found[5]), int(found[4]))
            return _Sentence({}, _seconds_of(found.group(1, 2, 3)), date)
        case "PMGNTRK":
            return _read_magellan(line)
        case _:
            found = _ATTITUDE_RE.match(line)
            return found and _Sentence({"dir": found[1], "pitch": found[2], "roll": found[3]})


def _read_rmc(line: str) -> _Sentence | None:
    match = _RMC_RE.match(line)
    if match is None or not _is_date(match.groups()[-3:]):
        return None
    fix = _place_of(match.groups()[3:9])
    if match[10]:
        fix["speed"] = match[10]
    if match[11]:
        fix["track"] = match[11]
    return _Sentence(fix, _seconds_of(match.group(1, 2, 3)), _date_of(match.groups()[-3:]))


def _read_gga(line: str) -> _Sentence | None:
    match = _GGA_RE.match(line)
    if match is None:
        return None
    fix = _place_of(match.groups()[3:9])
    fix |= {"nsats": match[10], "hdop": match[11], "alt": match[12]}
    return _Sentence(fix, _seconds_of(match.group(1, 2, 3)))


def _read_gsa(line: str) -> _Sentence | None:
    match = _GSA_RE.match(line)
    if match is None:
        return None
    fix: Fix = {
        **{"fixtype": f"{match[1]}d", "sats": match[2]},
        **{"pdop": match[3], "hdop": match[4], "vdop": match[5]},
        "nsats": len(re.findall(r"\d+", match[2], re.ASCII)),
    }
    return _Sentence(fix)


def _read_magellan(line: str) -> _Sentence | None:
    match = _MAGELLAN_RE.match(line)
    if match is None:
        return None
    fix = _place_of(match.group(1, 2, 3, 4, 5, 6))
    fix["alt"] = match[7] if match[8] == "M" else float(match[7]) * 12 * 0.0254
    date = match.groups()[-3:]
    if date[2] is None:
        return _Sentence(fix, _seconds_of(match.group(9, 10, 11)))
    if not _is_date(date):
        return None
    return _Sentence(fix, _seconds_of(match.group(9, 10, 11)), _date_of(date))


def _place_of(parts: Sequence[str]) -> Fix:
    """Return coordinates, which NMEA has as degrees and minutes without a mark between them."""
    latitude = int(parts[0] or 0) + float(parts[1]) / 60
    longitude = int(parts[3] or 0) + float(parts[4]) / 60
    return {
        "lat": latitude if parts[2] == "N" else -latitude,
        "lon": longitude if parts[5] == "E" else -longitude,
    }


def _seconds_of(parts: Sequence[str]) -> float:
    return (int(parts[0]) * 60 + int(parts[1])) * 60 + float(parts[2])


def _is_date(parts: Sequence[str]) -> bool:
    day, month, year = map(int, parts)
    return day <= 31 and month <= 12 and year <= 99


def _date_of(parts: Sequence[str]) -> int:
    day, month, year = map(int, parts)
    return utc_seconds(year + (1900 if year >= 70 else 2000), month, day)
