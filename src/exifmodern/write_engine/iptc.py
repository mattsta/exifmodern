"""Write IPTC data, and trailers with the same structure. Source: ExifTool's WriteIPTC.pl."""

from __future__ import annotations

lazy import hashlib
lazy import re
lazy import struct

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.charsets import recode_text
lazy from exifmodern.table_engine.metadata_blocks import STANDARD_IPTC_PATHS
lazy from exifmodern.table_engine.tables import TagTable, tag_table
lazy from exifmodern.write_engine.rules import WriteRule, table_rule
lazy from exifmodern.write_engine.writer import OldDirectory, Writer
lazy from exifmodern.write_engine.xmp_values import fix_utf8

_IPTC_TABLE = "Image::ExifTool::IPTC::Main"
_PHOTOSHOP_TABLE = "Image::ExifTool::Photoshop::Main"
_DIGEST_TAG = "1061"
_MARKER = 0x1C
_HEADER_SIZE = 5
# the length of a value has at most this many bytes
_MAX_LENGTH_SIZE = 8
_LONGEST_SHORT = 0x7FFF
# these records must have a version, which is their first tag
_RECORDS_WITH_VERSION = frozenset({1, 2, 3})
_VERSION_TAG, _VERSION = 0, "4"
_CHARSET_RECORD, _CHARSET_TAG = 1, 90
# text of these is in the character set that record 1 names
_LAST_TEXT_RECORD = 6
_UTF8 = "\x1b%G"
_OTHER_CHARSET = "\x1b%"
# stands for a character set that ExifTool does not know
_BAD = "bad"
_LENGTH_LIMITS = re.compile(r"string\[(\d+),?(\d*)\]")


def write_iptc(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Write IPTC, and keep its digests in case Photoshop:IPTCDigest needs them."""
    new: bytes | None = None
    # everything else would change the digest, and add versions, although nobody asked for it
    if directory.name in writer.edited or (table.name == _IPTC_TABLE and "IPTC" in writer.edited):
        try:
            new = _IptcWriter(writer, directory, table).write()
        except _KeepOldError:
            new = None
    new = _keep_digests(writer, directory, new)
    if new and "IPTC" in writer.forced:
        writer.changes += 1
    return new


def _keep_digests(writer: Writer, directory: OldDirectory, new: bytes | None) -> bytes | None:
    """Remember the digests if a tag asks for them. Return the new data.

    IFD0 stores IPTC as whole numbers of 4 bytes, so the digest is that of padded data.
    """
    rule = table_rule(tag_table(_PHOTOSHOP_TABLE)).rules(_DIGEST_TAG)[0]
    entry = writer.values.find(rule)
    if entry is None or "-".join(writer.session.path) not in STANDARD_IPTC_PATHS:
        return new
    wanted = [*writer.values.values(entry), *(entry.old_values or ())]
    old, is_kept = directory.old_data, new is None
    is_padded = directory.parent == "IFD0" and "new" in wanted
    if is_padded and new:
        new += bytes(-len(new) % 4)
    latest = old if new is None else new
    if is_padded and new is None and len(old) % 4:
        # old data gets this padding, too, although that does not count as a change
        latest = new = old + bytes(-len(old) % 4)
    for word, name, data in (
        ("new", "NewIPTCDigest", latest),
        ("old", "OldIPTCDigest", latest if is_kept and "new" in wanted else old),
    ):
        # there is none if the IPTC is deleted
        if word in wanted and data:
            digest = hashlib.md5(data, usedforsecurity=False).digest()
            writer.session.fields[name] = digest.decode("latin-1")
    return new


class _KeepOldError(Exception):
    """The old data has a problem, and is not changed."""


@dataclass(frozen=True, slots=True)
class _Entry:
    """A tag in the old data, and where its value is."""

    record: int
    tag: int
    start: int
    end: int


class _IptcWriter:
    """Puts new tags between the old ones, in the order of the records."""

    def __init__(self, writer: Writer, directory: OldDirectory, table: TagTable) -> None:
        self._writer = writer
        self._name = directory.name
        self._data = self._in_order(directory.old_data)
        self._output = bytearray()
        self._own_charset = str(writer.session.option("Charset") or "UTF8")
        # that of the data, or None if it is our own
        self._charset = self._other_charset(str(writer.session.option("CharsetIPTC")))
        self._has_versions = table.name == _IPTC_TABLE
        self._tables = _record_tables(table)
        # the tags that are still to be added, by record
        self._new = self._new_tags()
        self._rules = {
            (record, int(rule.info.tag_id)): rule
            for record, rules in self._new.items()
            for rule in rules
        }
        self._replacing: WriteRule | None = None
        self._existed: set[tuple[int, int]] = set()
        self._deleted: set[tuple[int, int]] = set()
        self._created: set[tuple[int, int]] = set()
        # of the last record: where it starts in the output, and what it has so far
        self._record = -1
        self._record_start = 0
        self._has_only_version = False
        self._has_deleted = False

    def _in_order(self, data: bytes) -> bytes:
        if len(data) < 4 or data[0] == _MARKER or data[3] != _MARKER:
            return data
        self._writer.warn("IPTC data was improperly byte-swapped")
        padded = data + bytes(-len(data) % 4)
        swapped = (padded[start : start + 4][::-1] for start in range(0, len(padded), 4))
        return b"".join(swapped)[: len(data)]

    def _new_tags(self) -> dict[int, list[WriteRule]]:
        found = {
            record: sorted(self._writer.rules_for(table), key=lambda rule: int(rule.info.tag_id))
            for record, table in sorted(self._tables.items())
        }
        return {record: rules for record, rules in found.items() if rules}

    def write(self) -> bytes:
        """Return the new data. Source: sub DoWriteIPTC."""
        position = 0
        while True:
            start = position
            entry, position = self._next_entry(start)
            is_new_record = entry is None or entry.record != self._record
            if is_new_record or self._replacing is not None:
                self._add_tags(entry, is_new_record=is_new_record)
            if entry is None:
                break
            if is_new_record:
                self._start_record(entry.record)
            if not self._is_replaced(entry):
                if not _is_version(entry.record, entry.tag):
                    self._has_only_version = False
                self._output += self._data[start:position]
        if self._data[start:].strip(b"\0"):
            self._complain("Unrecognized data in IPTC padding")
        return bytes(self._output)

    def _complain(self, message: str) -> None:
        """Give up, unless minor problems are ignored."""
        if self._writer.warn(message, 2):
            raise _KeepOldError

    # --- old tags ----------------------------------------------------------------------

    def _next_entry(self, position: int) -> tuple[_Entry | None, int]:
        """Return the entry at a position, and where the one after it starts."""
        data, end = self._data, len(self._data)
        if position + _HEADER_SIZE > end:
            return None, position
        marker, record, tag, length = struct.unpack_from(">BBBH", data, position)
        if marker != _MARKER:
            return None, position
        if record < self._record:
            if record == 0:
                self._complain("IPTC record 0 encountered, subsequent records ignored")
                return None, end
            self._complain("IPTC doesn't conform to spec: Records out of sequence")
        position += _HEADER_SIZE
        if length > _LONGEST_SHORT:
            size = length & _LONGEST_SHORT
            if position + size <= end and size <= _MAX_LENGTH_SIZE:
                length = int.from_bytes(data[position : position + size])
                position += size
            else:
                length = end
        after = min(position + length, end)
        return _Entry(record, tag, position, after), after

    def _is_replaced(self, entry: _Entry) -> bool:
        """Whether an old tag goes away. If a new one takes its place, that is written next."""
        key = entry.record, entry.tag
        if key not in self._deleted | self._created:
            self._existed.add(key)
        value = self._data[entry.start : entry.end].decode("latin-1")
        rule = self._rules.get(key)
        if rule is None:
            if key == (_CHARSET_RECORD, _CHARSET_TAG):
                self._charset = self._named_charset(value)
            return False
        change = self._writer.values.find(rule)
        charset = self._charset
        shown = self._read(rule, value, entry.record)
        if not self._writer.is_overwriting(change, shown):
            return False
        # the character set is not that of this value, because it is not written
        self._charset = charset
        self._writer.say_value(f"- {self._name}:{rule.info.name}", shown)
        self._writer.changes += 1
        self._existed.discard(key)
        self._deleted.add(key)
        self._has_deleted = True
        is_next = next(iter(self._new), None) == entry.record
        if change is not None and change.values and is_next and key not in self._created:
            self._replacing = rule
        return True

    def _read(self, rule: WriteRule, value: str, record: int) -> str:
        """Return a value as it is compared with others. Source: sub FormatIPTC."""
        name = _format_of(rule)
        if name.startswith("int"):
            is_number = len(value) <= _MAX_LENGTH_SIZE
            return str(int.from_bytes(value.encode("latin-1"))) if is_number else value
        if name.startswith("string"):
            if rule.info.text("Format"):
                value = re.sub(r"\0+$", "", value, count=1)
            return self._recoded(rule, value, record, reads=True)
        return value

    # --- new tags ----------------------------------------------------------------------

    def _start_record(self, record: int) -> None:
        self._record = record
        self._record_start = len(self._output)
        self._has_only_version, self._has_deleted = True, False

    def _add_tags(self, entry: _Entry | None, *, is_new_record: bool) -> None:
        """Write the new tags that come before an old one, or all if there is none."""
        if self._replacing is not None:
            rule, self._replacing = self._replacing, None
            self._add(rule, next(iter(self._new)))
            if not is_new_record:
                return
        while True:
            record = next(iter(self._new), None)
            if record is None or record != self._record:
                self._finish_record()
                if record is None:
                    return
                self._start_record(record)
            if entry is not None and entry.record <= record:
                return
            self._add(self._new[record].pop(0), record)
            if not self._new[record]:
                del self._new[record]

    def _finish_record(self) -> None:
        """Add the version if a record needs one, or delete a record that has only this left."""
        if len(self._output) <= self._record_start:
            return
        record = self._record
        if self._has_only_version and self._has_deleted:
            left = sum(key[0] == record for key in self._existed)
            if left and not any(key[0] == record for key in self._created):
                del self._output[self._record_start :]
                self._writer.say(1, f"    - {left} mandatory tags")
            return
        if not self._has_versions or record not in _RECORDS_WITH_VERSION:
            return
        if (record, _VERSION_TAG) in self._existed | self._deleted | self._created:
            return
        rule = table_rule(self._tables[record]).rules(str(_VERSION_TAG))[0]
        self._writer.say_value(f"+ IPTC:{rule.info.name}", _VERSION, " (mandatory)")
        self._append(rule, _VERSION, record)

    def _add(self, rule: WriteRule, record: int) -> None:
        change = self._writer.values.find(rule)
        assert change is not None
        key = record, int(rule.info.tag_id)
        if key in self._deleted:
            is_wanted = key not in self._created
        elif key in self._existed | self._created:
            is_wanted = rule.info.has("List") and not change.only_creates
        else:
            is_wanted = bool(change.creates)
        if not is_wanted:
            return
        for value in self._writer.values.values(change):
            assert isinstance(value, str)
            self._created.add(key)
            self._writer.say_value(f"+ {self._name}:{rule.info.name}", value)
            if not _is_version(*key):
                self._has_only_version = False
            self._append(rule, value, record)
            self._writer.changes += 1

    def _append(self, rule: WriteRule, value: str, record: int) -> None:
        data = self._written(rule, value, record)
        size = len(data)
        self._output += bytes((_MARKER, record, int(rule.info.tag_id)))
        if size <= _LONGEST_SHORT:
            self._output += struct.pack(">H", size)
        else:
            # the length follows in 4 bytes
            self._output += struct.pack(">HI", 0x8004, size)
        self._output += data

    def _written(self, rule: WriteRule, value: str, record: int) -> bytes:
        """Return a value as it is in the file. Source: sub FormatIPTC."""
        name = _format_of(rule)
        if found := re.match(r"int(\d+)", name):
            size = {"8": 1, "16": 2}.get(found[1], 4)
            return (int(value) & ((1 << size * 8) - 1)).to_bytes(size)
        if name.startswith("string"):
            value = self._recoded(rule, value, record, reads=False)
            if limits := _LENGTH_LIMITS.fullmatch(name):
                shortest = int(limits[1])
                value = self._fitting(rule, value, shortest, int(limits[2] or 0) or shortest)
        return value.encode("latin-1")

    def _fitting(self, rule: WriteRule, value: str, shortest: int, longest: int) -> str:
        warn, name = self._writer.warn, f"IPTC:{rule.info.name}"
        if len(value) < shortest and warn(f"String too short for {name} (padded)", 2):
            return value.ljust(shortest)
        if len(value) > longest and warn(f"{name} exceeds length limit (truncated)", 2):
            value = value[:longest]
            if (self._charset or self._own_charset) == "UTF8":
                # the last character may have been cut
                value = fix_utf8(value, ".")
        return value

    # --- character sets ----------------------------------------------------------------

    def _other_charset(self, charset: str) -> str | None:
        return None if charset == self._own_charset else charset

    def _named_charset(self, value: str) -> str | None:
        """Return what CodedCharacterSet stands for. Source: sub HandleCodedCharset."""
        if value == _UTF8:
            return self._other_charset("UTF8")
        if value.startswith(_OTHER_CHARSET):
            return _BAD
        return self._other_charset(str(self._writer.session.option("CharsetIPTC")))

    def _recoded(self, rule: WriteRule, value: str, record: int, *, reads: bool) -> str:
        """Return text in the character set of the data, or in ours. Source: sub FormatIPTC."""
        if record == _CHARSET_RECORD:
            if rule.info.name == "CodedCharacterSet":
                self._charset = self._named_charset(value)
            return value
        charset, own = self._charset, self._own_charset
        if charset is None or record > _LAST_TEXT_RECORD or value.isascii():
            return value
        warn = self._writer.warn
        if charset == _BAD:
            warn("Some IPTC characters not converted (unsupported CodedCharacterSet)")
            self._charset = None
            return value
        if not reads:
            return recode_text(value, own, charset, "MM", warn)
        if re.search(r"[\x14\x15\x1b]", value):
            warn("Some IPTC characters not converted (ISO 2022 shifting not supported)")
            return value
        return recode_text(value, charset, own, "MM", warn)


def _is_version(record: int, tag: int) -> bool:
    return record in _RECORDS_WITH_VERSION and tag == _VERSION_TAG


def _format_of(rule: WriteRule) -> str:
    return rule.info.text("Format") or rule.info.table.text("FORMAT")


def _record_tables(table: TagTable) -> dict[int, TagTable]:
    """Return the tables of the records by their numbers."""
    return {
        int(tag_id): tag_table(info.sub_directory["TagTable"])
        for tag_id in table.tag_ids
        for info in table.tags(tag_id)
        if info.sub_directory is not None
    }
