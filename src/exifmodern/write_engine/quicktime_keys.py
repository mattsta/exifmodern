"""Write the names of the tags that an ItemList has by number.

Source: lib/Image/ExifTool/WriteQuickTime.pl, sub WriteKeys.
"""

from __future__ import annotations

lazy import re
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.quicktime import MEDIA_NAMES
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable
lazy from exifmodern.write_engine.rules import WriteRule
lazy from exifmodern.write_engine.writer import OldDirectory, Writer

_HEADER_SIZE = 8
_NAMESPACE = b"mdta"
_DOMAIN = "com.apple.quicktime."
# what tags with a full name begin with. Others belong to the domain of Apple.
_FULL_NAME = "com."


@dataclass(slots=True)
class KeyChanges:
    """How the numbers of keys change, for the ItemList that follows."""

    # the new number for each old one. It is zero for a deleted key.
    numbers: dict[int, int] = field(default_factory=dict)
    # the known tags by their old numbers, and the added ones by their new ones
    known: dict[int, WriteRule] = field(default_factory=dict)
    added: dict[int, WriteRule] = field(default_factory=dict)


def keys_group(session: Session) -> str:
    """Return the group of the keys here: tracks for sound and video have their own."""
    return MEDIA_NAMES.get(session.text("MediaType"), "") + "Keys"


def write_keys(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    return _KeysWriter(writer, directory, table).write()


class _KeysWriter:
    def __init__(self, writer: Writer, directory: OldDirectory, table: TagTable) -> None:
        self._writer = writer
        self._table = table
        self._group = keys_group(writer.session)
        self._data = directory.data
        self._new = {rule.info.tag_id: rule for rule in writer.rules_for(table)}
        self._changes = KeyChanges()
        self._output = bytearray()
        self._count = 0
        # the tags that are there already
        self._found: set[str] = set()

    def write(self) -> bytes:
        writer = self._writer
        if len(self._data) < _HEADER_SIZE:
            writer.warn("Short Keys box")
            self._data = bytes(_HEADER_SIZE)
        self._output += self._data[:_HEADER_SIZE]
        if self._group in writer.values.deleted_groups:
            self._delete_all()
        else:
            self._copy_keys()
        self._add_keys()
        assert writer.movie is not None
        writer.movie.keys[self._group] = self._changes
        if not self._count:
            return b""
        self._output[4:8] = self._count.to_bytes(4)
        return bytes(self._output)

    def _delete_all(self) -> None:
        count = int.from_bytes(self._data[4:8])
        # what the ItemList has under a number that no key can have is not worth the memory
        possible = min(count, len(self._data) // _HEADER_SIZE)
        self._changes.numbers = dict.fromkeys(range(1, possible + 1), 0)
        entries = "entry" if count == 1 else "entries"
        self._writer.say(0, f"  [deleting {count} {self._group} {entries}]")
        self._writer.changes += 1

    def _copy_keys(self) -> None:
        position, index = _HEADER_SIZE, 1
        while position < len(self._data) - 4:
            length = int.from_bytes(self._data[position : position + 4])
            if length < _HEADER_SIZE or position + length > len(self._data):
                break
            entry = self._data[position : position + length]
            position += length
            tag = _name_of(entry)
            self._found.add(tag)
            rule = self._writer.rule_for(self._table, tag, b"")
            if rule is not None:
                self._changes.known[index] = rule
            if rule is not None and tag in self._new and self._is_deleted(rule):
                self._writer.say(1, f"  [deleting {self._group} entry {index} '{tag}']")
                self._changes.numbers[index] = 0
                self._writer.changes += 1
            else:
                self._output += entry
                self._count += 1
                self._changes.numbers[index] = self._count
            index += 1

    def _is_deleted(self, rule: WriteRule) -> bool:
        """Whether a key goes. It stays if there may be a value for it in another language."""
        writer = self._writer
        change = writer.values.find(rule)
        if writer.is_overwriting(change) <= 0 or writer.values.value(change) is not None:
            return False
        others = [writer.values.find(new) for new in self._new.values() if new.source is rule]
        return not any(
            writer.is_overwriting(other) and writer.values.value(other) is not None
            for other in others
        )

    def _add_keys(self) -> None:
        writer = self._writer
        for tag_id, rule in sorted(self._new.items()):
            tag = tag_id if rule.source is None else rule.source.info.tag_id
            if tag in self._found:
                continue
            change = writer.values.find(rule)
            if (
                change is None
                or not change.creates
                or not writer.is_overwriting(change)
                or writer.values.value(change) is None
            ):
                continue
            name = tag if tag.startswith(_FULL_NAME) else _DOMAIN + tag
            data = _NAMESPACE + name.encode("latin-1")
            self._output += (len(data) + 4).to_bytes(4) + data
            self._count += 1
            writer.say(1, f"  [adding {self._group} entry {self._count} '{tag}']")
            self._changes.added[self._count] = rule
            writer.changes += 1


def _name_of(entry: bytes) -> str:
    """Return the ID of the tag that a key is for."""
    namespace = entry[4:8]
    name = entry[8:].partition(b"\0")[0].decode("latin-1")
    if namespace == _NAMESPACE:
        name = re.sub(r"^com\.apple\.quicktime\.", "", name)
    return f"Tag_{namespace.decode('latin-1')}" if name in {"", "0"} else name
