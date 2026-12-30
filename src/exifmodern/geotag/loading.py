"""Load track logs of all formats that ExifTool knows.

Source: ../exiftool/lib/Image/ExifTool/Geotag.pm, sub LoadTrackLog. It finds out the format line
by line, so there may be other lines before those of the track.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Iterator
lazy from pathlib import Path
lazy from typing import Protocol

lazy from exifmodern.geotag.metadata_log import read_metadata_points
lazy from exifmodern.geotag.nmea_log import NmeaReader, igc_date
lazy from exifmodern.geotag.other_logs import (
    BramorReader,
    DashcamReader,
    GoogleReader,
    WinplusReader,
    is_70mai,
    is_bramor,
)
lazy from exifmodern.geotag.table_log import TableReader, is_table
lazy from exifmodern.geotag.track import (
    Fix,
    GeotagError,
    GeotagOptions,
    LogState,
    Track,
    as_number,
    shown_time,
)
lazy from exifmodern.geotag.xml_log import XmlReader
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression.vm import perl_string

# instead of a log: write dates and times, and no positions
ONLY_FOR_TIME = "DATETIMEONLY"
_START_LENGTH = 256
_MOST_UNKNOWN_LINES = 50
_MARK = "\xef\xbb\xbf"
_XML_RE = re.compile(r"(?:\xef\xbb\xbf)?<(?:\?xml|gpx)[\s>]", re.ASCII)
_LINE_END_RE = re.compile(r"\r\n|\r|\n")
_NMEA_RE = re.compile(r".*\$([A-Z]{2}(RMC|GGA|GLL|ZDA)|PMGNTRK),")
_OLD_GOOGLE_RE = re.compile(r'"(?:timelineObjects|placeVisit|activitySegment|latitudeE7)"\s*:')
_NEW_GOOGLE_RE = re.compile(r'"(?:durationMinutesOffsetFromStartTime|startTime)"\s*:')


class _Reader(Protocol):
    def read_line(self, line: str) -> None: ...


@dataclass(eq=False, slots=True)
class _Detector:
    """Looks for the first line that tells the format."""

    state: LogState
    options: GeotagOptions
    file_name: str
    format: str = ""
    # whether the reader has to begin with the first line again
    restarts: bool = False
    unknown_lines: int = 0
    _is_igc: bool = False

    def find_reader(self, line: str) -> _Reader | None:
        """Return the reader for the format that a line has."""
        state, options = self.state, self.options
        line = line.removeprefix(_MARK)
        if line.startswith(("\xff\xfe", "\xfe\xff")):
            raise GeotagError("ExifTool doesn't yet read UTF16-format track logs")
        if _XML_RE.match(line):
            self.format = "XML"
            return XmlReader(state)
        if match := _NMEA_RE.match(line):
            self.format = "NMEA"
            return NmeaReader(state, match[2] or match[1])
        if line.startswith(("AFLA", "AXSY", "AFIL")):
            self._is_igc = True
            return None
        date = igc_date(line)
        if date is not None or (self._is_igc and line.startswith("B")):
            self.format = "IGC"
            return NmeaReader(state, "B", date)
        if line.startswith("TP,D,"):
            self.format = "Winplus"
            return WinplusReader(state)
        if is_bramor(line):
            self.format = "Bramor"
            return BramorReader(state)
        if is_table(line, options.csv_delimiter):
            self.format = "CSV"
            return TableReader.from_headings(state, line, options, self.file_name)
        if _OLD_GOOGLE_RE.search(line):
            self.format, state.is_unordered = "JSON", True
            return GoogleReader(state)
        if _NEW_GOOGLE_RE.search(line):
            self.format, self.restarts = "JSON", True
            return GoogleReader(state)
        if is_70mai(line):
            self.format = "70Mai"
            state.track.kinds.add("track")
            return DashcamReader(state)
        self.unknown_lines += 1
        return None


def load_track_log(
    source: Path | str, options: GeotagOptions | None = None, track: Track | None = None
) -> Track:
    """Return the track of a file, or of the text of a log.

    With a ``track``, the points are added to it. Raises GeotagError if there are none.
    """
    options = options or GeotagOptions()
    track = track or Track()
    if str(source) == ONLY_FOR_TIME and not Path(source).exists():
        track.is_only_for_time = track.has_dates = True
        track.tell(0, "Geotagging date/time only")
        return track
    names, warnings = options.user_tag_names()
    for warning in warnings:
        track.warn(warning)
    if isinstance(source, Path):
        path, text = source, _text_of_file(source)
    else:
        path, text = None, source.encode("utf-8", "surrogateescape").decode("latin-1")
    place = "data" if path is None else f"file '{path}'"
    state = LogState(track, names, place=place)
    detector = _Detector(state, options, "" if path is None else path.as_posix())
    _read_lines(detector, text)
    if not detector.format and not read_metadata_points(
        state, text.encode("latin-1"), quicktime_utc=options.quicktime_utc
    ):
        raise GeotagError(f"Unrecognized file format '{source}'")
    track.format = detector.format
    _set_dates(state)
    if state.has_quality:
        _leave_out_bad_points(state, options)
    if state.is_unordered:
        state.times.sort()
    for moment in state.times:
        if moment in track.points:
            track.points[moment]["first"] = 1
            break
    _tell(state, detector.format or "unknown")
    if not state.count:
        raise GeotagError(f"No track points found in GPS {place}")
    track.forget_order()
    return track


def _tell(state: LogState, log_format: str) -> None:
    """Take note of what ExifTool prints about a log with -v."""
    messages = state.track.messages
    text = f"Loaded {state.count} points from {log_format}-format GPS track log {state.place}"
    messages.append((0, text))
    messages.extend(
        (0, f"Ignored {count} points due to {option} cut")
        for option, count in state.ignored.items()
    )
    state.track.last_times = state.times
    if state.times:
        first, last = state.times[0], state.times[-1]
        names = ("end:  ", "start:") if first > last else ("start:", "end:  ")
        for name, moment in zip(names, (first, last), strict=True):
            messages.append((1, f"  GPS track {name} {shown_time(moment)}"))


def _text_of_file(path: Path) -> str:
    try:
        data = path.read_bytes()
    except OSError as error:
        raise GeotagError(f"Error opening GPS file '{path}'") from error
    if not data:
        raise GeotagError(f"Empty track file '{path}'")
    start = data[:_START_LENGTH].decode("latin-1")
    # so does ExifTool, whether it is a text file or not
    if _XML_RE.match(start) is None and _LINE_END_RE.search(start) is None:
        raise GeotagError(f"Invalid track file '{path}'")
    return data.decode("latin-1")


def _read_lines(detector: _Detector, text: str) -> None:
    lines = _lines(text)
    reader: _Reader | None = None
    if _XML_RE.match(text):
        detector.format = "XML"
        reader = XmlReader(detector.state)
    while (line := next(lines, None)) is not None:
        if reader is not None:
            reader.read_line(line)
            continue
        reader = detector.find_reader(line)
        if reader is None:
            if "\0" in line or detector.unknown_lines > _MOST_UNKNOWN_LINES:
                break
        elif detector.restarts:
            lines = _lines(text)
        elif not isinstance(reader, TableReader):
            reader.read_line(line.removeprefix(_MARK))
    if isinstance(reader, NmeaReader):
        reader.finish()


def _lines(text: str) -> Iterator[str]:
    """Yield lines with their ends, which are like the first one, or ``>`` in XML."""
    match = _LINE_END_RE.search(text)
    end = ">" if _XML_RE.match(text) else match[0] if match else "\n"
    start = 0
    while start < len(text):
        position = text.find(end, start)
        stop = len(text) if position < 0 else position + len(end)
        yield text[start:stop]
        start = stop


def _set_dates(state: LogState) -> None:
    track = state.track
    if state.lacks_dates and not track.lacks_dates:
        # ExifTool has these two the wrong way round
        track.warn(
            "Fixes are date-less -- will use time-only interpolation"
            if state.has_dates
            else "Some fixes are date-less -- may use time-only interpolation"
        )
        track.lacks_dates = True
    track.has_dates = track.has_dates or state.has_dates


def _leave_out_bad_points(state: LogState, options: GeotagOptions) -> None:
    points = state.track.points
    kept = []
    for moment in state.times:
        fix = points.get(moment)
        if fix is None:
            continue
        if limit := _exceeded_limit(fix, options):
            del points[moment]
            state.count -= 1
            state.ignored[limit] += 1
        else:
            kept.append(moment)
    state.times = kept


def _exceeded_limit(fix: Fix, options: GeotagOptions) -> str:
    """Return the option that leaves a point out, or an empty text."""
    for option, name, limit in (
        ("GeoMaxPDOP", "pdop", options.max_pdop),
        ("GeoMaxHDOP", "hdop", options.max_hdop),
    ):
        if limit and as_number(fix.get(name)) > limit:
            return option
    satellites = fix.get("nsats")
    least = options.min_satellites
    is_seen_by_few = least and satellites not in {None, ""} and as_number(satellites) < least
    return "GeoMinSats" if is_seen_by_few else ""


def shown_fixes(track: Track, *moments: float) -> str:
    """Return what is known about some points of a track. Source: sub PrintFix."""
    lines = []
    for moment in moments:
        fix = track.points.get(moment, {})
        known = (
            f" {name}={perl_string(value)}"
            for name, value in sorted(fix.items())
            if name != "time" and value is not None
        )
        lines.append(f"    {shown_time(moment)} -{''.join(known)}")
    return "\n".join(lines)
