"""Read dates in the format of the option DateFormat.

ExifTool uses Time::Piece of Perl, whose rules are not those of ``datetime.strptime``: a date may
end before its format does, and a space in it skips what the format has up to its next space.

Source: Time::Piece, Piece.xs, sub _strptime
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Sequence
lazy from datetime import UTC, datetime, timedelta

_WEEK = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")
_YEAR = (
    *("January", "February", "March", "April", "May", "June"),
    *("July", "August", "September", "October", "November", "December"),
)
_SHORT = 3
# formats that stand for others
_COMBINED = {
    "D": "%m/%d/%y",
    "F": "%Y-%m-%d",
    "R": "%H:%M",
    "T": "%H:%M:%S",
    "X": "%H:%M:%S",
    "c": "%a %b %e %H:%M:%S %Y",
    "r": "%I:%M:%S %p",
    "x": "%m/%d/%y",
}
# how many digits a number has, and the least and largest one
_NUMBERS = {
    "C": (2, 19, 99),
    "H": (2, 0, 23),
    "I": (2, 0, 12),
    "M": (2, 0, 59),
    "S": (2, 0, 60),
    "U": (2, 0, 53),
    "W": (2, 0, 53),
    "Y": (4, 1900, 9999),
    "d": (2, 0, 31),
    "e": (2, 0, 31),
    "j": (3, 1, 366),
    "k": (2, 0, 23),
    "l": (2, 0, 12),
    "m": (2, 1, 12),
    "u": (1, 1, 7),
    "w": (1, 0, 6),
    "y": (2, 0, 99),
}
# these may be missing before a space
_OPTIONAL = frozenset("MSYy")
# a space after one of these skips the rest of the format up to a space
_BEFORE_SPACE = frozenset("HIMSYdeklmy")
_NOON = 12
# two digits from here on are a year of the last century
_LAST_CENTURY = 69


class DateFormatError(ValueError):
    """A date does not have the format."""


class _Reader:
    def __init__(self, text: str) -> None:
        self.text = text
        self.position = 0
        self.year, self.month, self.day = 1970, 1, 1
        self.hour = self.minute = self.second = 0
        self.day_of_year: int | None = None

    @property
    def rest(self) -> str:
        return self.text[self.position :]

    def read(self, date_format: str) -> None:
        place = 0
        while place < len(date_format) and self.rest:
            character = date_format[place]
            place += 1
            if character.isspace():
                self._skip_spaces()
            elif character != "%":
                self._expect(character)
            else:
                # %E and %O ask for other digits, which nobody has
                while date_format[place : place + 1] in {"E", "O"}:
                    place += 1
                kind = date_format[place : place + 1]
                place += 1
                self._read_part(kind)
                if kind in _BEFORE_SPACE and self.rest[:1].isspace():
                    while place < len(date_format) and not date_format[place].isspace():
                        place += 1

    def _expect(self, character: str) -> None:
        if self.rest[:1] != character:
            raise DateFormatError
        self.position += 1

    def _skip_spaces(self) -> None:
        self.position += len(self.rest) - len(self.rest.lstrip())

    def _read_part(self, kind: str) -> None:
        if kind in _COMBINED:
            self.read(_COMBINED[kind])
        elif kind in {"", "%"}:
            self._expect("%")
        elif kind in {"n", "t"}:
            self._skip_spaces()
        elif kind in {"A", "a"}:
            self._name(_WEEK)
        elif kind in {"B", "b", "h"}:
            self.month = self._name(_YEAR) + 1
        elif kind in {"P", "p"}:
            self._read_half_of_day()
        elif kind == "s":
            self._read_seconds()
        elif kind in _NUMBERS:
            if kind in {"d", "e"}:
                self._skip_spaces()
            if kind not in _OPTIONAL or not self.rest[:1].isspace():
                self._store(kind, self._number(kind))

    def _name(self, names: Sequence[str]) -> int:
        """Read a name, or its first three letters, and return its index."""
        rest = self.rest.lower()
        for index, name in enumerate(names):
            for known in (name.lower(), name[:_SHORT].lower()):
                if rest.startswith(known):
                    self.position += len(known)
                    return index
        raise DateFormatError

    def _number(self, kind: str) -> int:
        digits, least, largest = _NUMBERS[kind]
        found = re.match(rf"\d{{1,{digits}}}", self.rest, re.ASCII)
        if found is None or not least <= int(found[0]) <= largest:
            raise DateFormatError
        self.position += found.end()
        return int(found[0])

    def _store(self, kind: str, value: int) -> None:
        match kind:
            case "C":
                self.year = value * 100
            case "Y":
                self.year = value
            case "y":
                self.year = value + (1900 if value >= _LAST_CENTURY else 2000)
            case "m":
                self.month = value
            case "d" | "e":
                self.day = value
            case "j":
                self.day_of_year = value
            case "H" | "I" | "k" | "l":
                self.hour = value
            case "M":
                self.minute = value
            case "S":
                self.second = value

    def _read_half_of_day(self) -> None:
        half = self.rest[:2].upper()
        if half not in {"AM", "PM"} or self.hour > _NOON:
            raise DateFormatError
        self.position += 2
        self.hour = self.hour % _NOON + (_NOON if half == "PM" else 0)

    def _read_seconds(self) -> None:
        found = re.match(r"\s*[-+]?\d+", self.rest, re.ASCII)
        if found is None:
            raise DateFormatError
        self.position += found.end()
        date = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(seconds=int(found[0]))
        self.year, self.month, self.day = date.year, date.month, date.day
        self.hour, self.minute, self.second = date.hour, date.minute, date.second

    def date(self) -> datetime:
        """Return the date. Days after the end of a month are in the next one."""
        first = datetime(self.year, self.month, 1, tzinfo=UTC)
        days = self.day
        if self.day_of_year is not None:
            first, days = first.replace(month=1), self.day_of_year
        hours, minutes = self.hour, self.minute
        return first + timedelta(days=days - 1, hours=hours, minutes=minutes, seconds=self.second)


def read_date(text: str, date_format: str) -> tuple[datetime, bool]:
    """Return a date, and whether there is something after it that the format does not have.

    Raises ``DateFormatError``.
    """
    reader = _Reader(text)
    try:
        reader.read(date_format)
        return reader.date(), bool(reader.rest)
    except OverflowError as error:
        raise DateFormatError from error
