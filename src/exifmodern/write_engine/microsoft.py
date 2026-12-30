"""Write the tags that Windows stores in the "Xtra" atom of a movie.

Source: lib/Image/ExifTool/Microsoft.pm, subs WriteXtra, WriteXtraValue and AddNewValues.
"""

from __future__ import annotations

lazy import re

lazy from exifmodern.exiftool_compat.core import get_unix_time
lazy from exifmodern.exiftool_compat.types import perl_number
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.microsoft import SECONDS_TO_1970, XtraKind, read_xtra_values
lazy from exifmodern.table_engine.numbers import integer, is_integer
lazy from exifmodern.table_engine.tables import TagTable
lazy from exifmodern.table_engine.values import get_integer
lazy from exifmodern.write_engine.new_values import NewValue
lazy from exifmodern.write_engine.rules import WriteRule
lazy from exifmodern.write_engine.writer import OldDirectory, Writer

# of a date in a value of the kind for any type
_FILE_TIME = b"\x40\0\0\0"
_GUID_DIGITS = re.compile(r"[0-9a-fA-F]{32}")


def write_xtra(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Return the new tags, or ``None`` if nothing changes."""
    return _XtraWriter(writer, table).write(directory.data)


class _XtraWriter:
    def __init__(self, writer: Writer, table: TagTable) -> None:
        self._writer = writer
        self._new = {rule.info.tag_id: rule for rule in writer.rules_for(table)}
        # tags whose new values are written
        self._done: set[str] = set()
        self._output = bytearray()
        self._is_changed = False

    def write(self, data: bytes) -> bytes | None:
        writer = self._writer
        if "Microsoft" in writer.values.deleted_groups:
            self._is_changed = bool(data)
            data = b""
        elif not self._new:
            return None
        position = 0
        while position + 4 <= len(data):
            size = int.from_bytes(data[position : position + 4])
            length = get_integer(data, position + 4, 4, "MM")
            if size < 8 or position + size > len(data) or length + 18 > size:
                writer.warn("Microsoft Xtra format error")
                return None
            entry = data[position : position + size]
            position += size
            tag = entry[8 : 8 + length].decode("latin-1")
            values = self._changed(tag, entry[8 + length :])
            if values is None:
                self._output += entry
            else:
                self._is_changed = True
                self._append(self._new[tag], values)
        for _tag, rule in sorted(self._new.items()):
            self._add(rule)
        if not self._is_changed:
            return None
        writer.changes += 1
        return bytes(self._output)

    def _changed(self, tag: str, data: bytes) -> list[str] | None:
        """Return all values that a tag has now, or ``None`` if they stay the same."""
        writer, rule = self._writer, self._new.get(tag)
        change = None if rule is None else writer.values.find(rule)
        if rule is None or change is None:
            return None
        if change.only_creates:
            del self._new[tag]
            return None
        values: list[str] = []
        for old in read_xtra_values(writer.session, data) or []:
            if not writer.is_overwriting(change, old):
                values.append(perl_string(old))
                continue
            writer.say(1, f"  - Microsoft:{rule.info.name} = {perl_string(old)}")
            if tag not in self._done:
                self._done.add(tag)
                values += self._new_values(change)
        # new items of a list go behind those that stay
        if tag not in self._done and rule.info.has("List") and (new := self._new_values(change)):
            values += new
            self._done.add(tag)
        return values if tag in self._done else None

    def _new_values(self, change: NewValue) -> list[str]:
        values = [value for value in self._writer.values.values(change) if isinstance(value, str)]
        for value in values:
            self._writer.say(1, f"  + Microsoft:{change.rule.info.name} = {value}")
        return values

    def _add(self, rule: WriteRule) -> None:
        change = self._writer.values.find(rule)
        if rule.info.tag_id in self._done or change is None:
            return
        if not change.creates or change.only_edits:
            return
        if (values := self._new_values(change)) and self._append(rule, values):
            self._is_changed = True

    def _append(self, rule: WriteRule, values: list[str]) -> bool:
        """Write a tag, if it has any value."""
        found = [data for value in values if (data := self._value(rule, value)) is not None]
        if not found:
            return False
        tag = rule.info.tag_id.encode("latin-1")
        data = len(tag).to_bytes(4) + tag + len(found).to_bytes(4) + b"".join(found)
        self._output += (len(data) + 4).to_bytes(4) + data
        return True

    def _value(self, rule: WriteRule, value: str) -> bytes | None:
        """Return a value with its length and its kind, or ``None`` if it has no proper one."""
        data: bytes | None = None
        match rule.text("Writable"):
            case "Unicode":
                kind, data = XtraKind.TEXT, self._wide(value)
            case "int64u":
                kind = XtraKind.NUMBER
                data = integer(int(value), 8, "II") if is_integer(value) else None
            case "date":
                kind, data = XtraKind.DATE, _file_time(value, to_utc=True)
            case "vt_filetime":
                kind, data = XtraKind.VARIANT, _file_time(value, to_utc=False)
                data = None if data is None else _FILE_TIME + data
            case "GUID":
                kind, digits = XtraKind.GUID, value.replace("-", "")
                if _GUID_DIGITS.fullmatch(digits):
                    data = bytes.fromhex(digits)
                    data = data[3::-1] + data[5:3:-1] + data[7:5:-1] + data[8:]
            case _:
                kind = XtraKind.TEXT
                self._writer.warn(f"Error converting value for Microsoft:{rule.info.name}")
        if data is None:
            return None
        return (len(data) + 6).to_bytes(4) + kind.to_bytes(2) + data

    def _wide(self, value: str) -> bytes:
        return self._writer.encoded(value, "UTF16", "II").encode("latin-1") + bytes(2)


def _file_time(value: str, *, to_utc: bool) -> bytes | None:
    """Return a date in units of 100 nanoseconds since the year 1601."""
    seconds = perl_number(get_unix_time([value, 1] if to_utc else [value]))
    if not seconds:
        return None
    return integer(int((seconds + SECONDS_TO_1970) * 1e7), 8, "II")
