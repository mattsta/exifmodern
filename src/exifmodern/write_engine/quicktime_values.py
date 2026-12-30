"""Change the values in the atoms of a movie, and make atoms for new ones.

An atom has a value in one of three ways: as it is, as text with a number for its language, or as
a list of "data" atoms with a type, a country and a language each.

Source: lib/Image/ExifTool/WriteQuickTime.pl, sub FormatQTValue and the parts of sub
WriteQuickTime about values.
"""

from __future__ import annotations

lazy import re
lazy import struct

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    VmValue,
)
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.numbers import write_value
lazy from exifmodern.table_engine.quicktime import (
    STRING_ENCODINGS,
    data_format,
    language_code,
    unpacked_language,
)
lazy from exifmodern.table_engine.values import read_value
lazy from exifmodern.write_engine.languages import rule_for_language
lazy from exifmodern.write_engine.new_values import NewValue
lazy from exifmodern.write_engine.rules import WriteRule
lazy from exifmodern.write_engine.writer import Writer

# the types of "data" atoms, by the formats of the values
_TYPES = {
    "undef": 0,
    "string": 1,
    **dict.fromkeys(("int8s", "int16s", "int32s", "int64s"), 0x15),
    **dict.fromkeys(("int8u", "int16u", "int32u", "int64u"), 0x16),
    "float": 0x17,
    "double": 0x18,
}
_UTF8 = 1
# what images begin with
_IMAGE_TYPES = (
    (re.compile("\xff\xd8\xff"), 0x0D),
    (re.compile("(\x89P|\x8aM|\x8bJ)NG\r\n\x1a\n"), 0x0E),
    (re.compile("BM.{15}\0", re.DOTALL), 0x1B),
)
_HEADER = struct.Struct(">I4sIHH")
_HAS_DATA = re.compile(rb"\0...data\0", re.DOTALL)
_LANGUAGE = re.compile(r"([A-Z]{3})?[-_]?([A-Z]{2})?", re.IGNORECASE)
_LAST_NULL = re.compile("\0(?=\n?\\Z)")
_LAST_NULLS = re.compile("\0+(?=\n?\\Z)")
# the number for a language that is not known, "und"
_NO_LANGUAGE = 0x55C4
# smaller numbers are those of the Macintosh
_FIRST_PACKED = 0x400
_UTF16_MARK = "\xfe\xff"
_LONG_HEADER = 6


class AtomDeletedError(Exception):
    """The atom is left out of the new file."""


def is_text(rule: WriteRule, tag: str) -> bool:
    """Whether a tag has text with a language."""
    return tag.startswith("\xa9") or rule.info.has("IText")


def format_value(
    writer: Writer, value: str, rule: WriteRule, number_format: str = ""
) -> tuple[bytes | None, int]:
    """Return a value as a file has it, and the type for a "data" atom.

    It is ``None``, after a warning, if it does not fit. Source: sub FormatQTValue.
    """
    writable = rule.text("Writable")
    writable = "" if writable == "0" else writable
    number_format = number_format or rule.info.text("Format")
    data: bytes | None
    if (number_format or writable or "string") != "string":
        data = write_value(value, number_format or writable, rule.info.number("Count"), "MM")
        kind = _TYPES.get(writable) or _TYPES.get(number_format, 0)
        if data is None:
            writer.warn(f"Error converting value for {rule.info.name}")
        return data, kind
    for pattern, kind in _IMAGE_TYPES:
        if pattern.match(value):
            return value.encode("latin-1"), kind
    return writer.encoded(value, "UTF8").encode("latin-1"), _UTF8


def language_numbers(writer: Writer, rule: WriteRule) -> tuple[int, int] | None:
    """Return the country and the language of a tag as numbers, or ``None`` after a warning."""
    if not rule.language:
        return 0, 0
    found = _LANGUAGE.fullmatch(rule.language)
    if found is None:
        writer.warn(f"Invalid language code for {rule.info.name}")
        return None
    country = language = 0
    if found[1] and found[1] != "und":
        for letter in found[1].lower():
            language = language << 5 | ord(letter) - 0x60
    if found[2] and found[2] != "ZZ":
        country = int.from_bytes(found[2].upper().encode())
    return country, language


def _written_language(writer: Writer, number: int) -> int:
    """Return the number for a language. That for no language is 0, unless "und" is wanted."""
    if number not in {0, _NO_LANGUAGE}:
        return number
    return _NO_LANGUAGE if writer.session.has_option("QuickTimeUndLang") else 0


def data_atom(kind: int, country: int, language: int, value: bytes) -> bytes:
    return _HEADER.pack(_HEADER.size + len(value), b"data", kind, country, language) + value


def new_value_atom(
    writer: Writer, rule: WriteRule, tag: str, value: str, *, has_items: bool
) -> bytes | None:
    """Return the content of an atom for a value that was not there."""
    data, kind = format_value(writer, value, rule)
    numbers = None if data is None else language_numbers(writer, rule)
    if data is None or numbers is None:
        return None
    country, language = numbers
    language = _written_language(writer, language)
    name = f"{rule.info.group(1)}:{rule.info.name}"
    if has_items:
        return data_atom(kind, country, language, data)
    if is_text(rule, tag):
        if country:
            writer.warn(f"Can't use country code for {name}")
            return None
        if (length := rule.info.number("IText")) >= _LONG_HEADER:
            return _with_long_header(data, length, language)
        return struct.pack(">HH", len(data) & 0xFFFF, language) + data
    if country or language not in {0, _NO_LANGUAGE}:
        writer.warn(f"Can't use language code for {name}")
        return None
    return data


def _with_long_header(value: bytes, length: int, language: int) -> bytes:
    """Return text whose first bytes belong in front of its language."""
    extra = length - _LONG_HEADER
    # there may be more spaces than are needed
    value += b" " * extra if len(value) < extra else b""
    return bytes(4) + value[:extra] + struct.pack(">H", language) + value[extra:] + b"\0"


@dataclass(slots=True)
class OldAtom:
    """An atom with a value, and what its directory tells about changing it."""

    writer: Writer
    rule: WriteRule
    tag: str
    data: bytes
    # new values that are written already
    done: set[NewValue]
    # the entries for the tag in languages that have a new value
    languages: dict[str, WriteRule]
    # whether tags are added in this directory
    can_create: bool
    deletes_all: bool
    # whether the atom has to stay because others count on its place
    keeps_place: bool

    def changed(self, *, has_items: bool) -> bytes | None:
        """Return the new content, or ``None`` if nothing changes.

        Raises ``AtomDeletedError`` if the atom goes.
        """
        change = self._change(self.rule)
        if change is None and not self.languages and not self.deletes_all:
            return None
        if has_items and _HAS_DATA.search(self.data):
            return _ItemsWriter(self, change).write()
        if number_format := self.rule.info.text("Format"):
            value = read_value(self.data, 0, number_format, None, len(self.data), "MM")[0]
            return self._with_value(change, value, self.rule, None)
        length = self.rule.info.number("IText")
        if is_text(self.rule, self.tag):
            if len(self.data) >= (length or 4):
                return self._with_text(change, length)
            self.writer.warn(f"Corrupted {self.rule.info.name} value")
        return self._with_value(change, self.data.decode("latin-1"), self.rule, None)

    def _change(self, rule: WriteRule | None) -> NewValue | None:
        return None if rule is None else self.writer.values.find(rule)

    def for_language(self, code: str) -> WriteRule | None:
        """Source: WriteQuickTime.pl, sub GetLangInfo."""
        return rule_for_language(self.rule, code) if code else None

    def say(self, sign: str, rule: WriteRule | None, value: VmValue | bytes) -> None:
        name = ":" if rule is None else f"{rule.info.group(1)}:{rule.info.name}"
        self.writer.say_value(f"{sign} {name}", value)

    def _with_text(self, default: NewValue | None, length: int) -> bytes | None:
        """Change text, if it is in the language of a new value."""
        data, header = self.data, ""
        if length >= _LONG_HEADER:
            language = int.from_bytes(data[length - 2 : length])
            header = data[4 : length - 2].decode("latin-1")
            text = data[length:].decode("latin-1")
        else:
            size, language = struct.unpack_from(">HH", data)
            # some programs count the header, too
            size -= 4 if 4 + size > len(data) else 0
            size = size if 0 <= size <= len(data) - 4 else len(data) - 4
            text = data[4 : 4 + size].decode("latin-1")
        language = language or _NO_LANGUAGE
        charset = str(self.writer.session.option("CharsetQuickTime"))
        if text.startswith(_UTF16_MARK):
            encoding, text = "UTF16", text.removeprefix(_UTF16_MARK)
        else:
            encoding = charset if language < _FIRST_PACKED else "UTF8"
        if not self.rule.info.has("NoDecode"):
            text = _LAST_NULLS.sub("", decode_text(text, encoding, "MM"))
        rule = self.for_language(unpacked_language(language, keep_default=True))
        change = self._change(rule)
        if change is None and default is not None:
            if language == _NO_LANGUAGE and default not in self.done:
                change = default
            elif self.can_create:
                # the value without a language replaces those in all languages
                self.say("-", rule, header + text)
                self.writer.changes += 1
                raise AtomDeletedError
        return self._with_value(change, header + text, rule, language)

    def _with_value(
        self, change: NewValue | None, old: VmValue, rule: WriteRule | None, language: int | None
    ) -> bytes | None:
        if change is None or old is None:
            return None
        writer, info = self.writer, self.rule.info
        data = None
        if writer.is_overwriting(change, old):
            new = writer.values.value(change)
            if new is None and not self.can_create:
                new = ""
            writer.changes += 1
            self.say("-", rule, old)
            if (not isinstance(new, str) or change in self.done) and not self.keeps_place:
                raise AtomDeletedError
            assert new is None or isinstance(new, str)
            self.say("+", rule, new)
            number_format, text = info.text("Format"), new or ""
            if language is not None:
                data = self._encoded_text(text, language)
            elif not number_format or (
                number_format.startswith("string")
                and not info.has("Binary")
                and info.value_conv is None
            ):
                data = writer.encoded(text, "UTF8").encode("latin-1")
            elif not info.has("Binary"):
                data = write_value(text, number_format, info.number("Count"), "MM")
            else:
                data = text.encode("latin-1")
        self.done.add(change)
        return data

    def _encoded_text(self, text: str, language: int) -> bytes:
        info = self.rule.info
        length, header = info.number("IText"), ""
        if (extra := length - _LONG_HEADER) > 0:
            text += " " * extra if len(text) < extra else ""
            header, text = text[:extra], text[extra:]
        if not info.has("NoDecode"):
            is_old = language < _FIRST_PACKED
            # it has no character set of its own if it was in UTF-16
            is_marked = is_old and self.data[length or 4 :].startswith(b"\xfe\xff")
            charset = str(self.writer.session.option("CharsetQuickTime")) if is_old else "UTF8"
            text = text if is_marked else self.writer.encoded(text, charset)
        number = _written_language(self.writer, language)
        data = text.encode("latin-1")
        if length < _LONG_HEADER:
            return struct.pack(">HH", len(data) & 0xFFFF, number) + data
        return _with_long_header(header.encode("latin-1") + data, length, number)


class _ItemsWriter:
    """Changes the "data" atoms of a tag, which are for a language and a country each."""

    def __init__(self, atom: OldAtom, default: NewValue | None) -> None:
        self._atom = atom
        self._writer = atom.writer
        self._rule = atom.rule
        # the new value for no language
        self._default = default
        # the format of the last value is that of all after it, and of new ones
        self._format = atom.rule.info.text("Format")
        # the new content, once something changed
        self._new: bytearray | None = None

    def write(self) -> bytes | None:
        data, position = self._atom.data, 0
        while position + _HEADER.size <= len(data):
            length, kind, flags, country, language = _HEADER.unpack_from(data, position)
            if not length or position + length > len(data):
                break
            if kind == b"data" and length >= _HEADER.size:
                self._write_item(position, length, flags, country, language or _NO_LANGUAGE)
            else:
                _rule, change, _is_deleted = self._choose(country, language or _NO_LANGUAGE)
                if change is not None:
                    self._atom.done.add(change)
                self._keep(position, length)
            position += length
        else:
            self._add_languages(position)
        if self._new is None:
            return None
        return bytes(self._new + data[position:])

    def _keep(self, position: int, length: int) -> None:
        if self._new is not None:
            self._new += self._atom.data[position : position + length]

    def _changed(self, position: int) -> bytearray:
        """Return the new content so far, up to ``position`` in the old one."""
        if self._new is None:
            self._new = bytearray(self._atom.data[:position])
        return self._new

    def _choose(
        self, country: int, language: int
    ) -> tuple[WriteRule | None, NewValue | None, bool]:
        """Return the entry for a language, its new value, and whether an item is deleted."""
        atom = self._atom
        code = language_code(language, country, keep_default=True)
        rule = atom.for_language(code)
        change = None if rule is None else self._writer.values.find(rule)
        if change is None and country and language == _NO_LANGUAGE and len(code) != 2:
            # the new value may be for a country only
            rule = atom.for_language(country.to_bytes(2).decode("latin-1").lower())
            change = None if rule is None else self._writer.values.find(rule)
        is_deleted = atom.deletes_all
        if change is None and self._default is not None:
            if language == _NO_LANGUAGE and not country and self._default not in atom.done:
                change = self._default
            else:
                is_deleted = True
        return rule, change, is_deleted

    def _write_item(
        self, position: int, length: int, flags: int, country: int, language: int
    ) -> None:
        atom, writer = self._atom, self._writer
        rule, change, is_deleted = self._choose(country, language)
        piece = atom.data[position + _HEADER.size : position + length]
        old, flags = self._old_value(piece, flags)
        if is_deleted or (change is not None and writer.is_overwriting(change, old)):
            new = writer.values.value(change)
            if is_deleted or not isinstance(new, str) or change in atom.done:
                atom.say("-", rule, old)
                self._changed(position)
                writer.changes += 1
                return
            value, flags = format_value(writer, new, self._rule, self._format)
            if value is None:
                return
            atom.say("-", rule, old)
            atom.say("+", rule, new)
            number = _written_language(writer, language)
            self._changed(position).extend(data_atom(flags, country, number, value))
            writer.changes += 1
        else:
            self._keep(position, length)
        if change is not None:
            atom.done.add(change)

    def _old_value(self, data: bytes, flags: int) -> tuple[VmValue, int]:
        text, info = data.decode("latin-1"), self._rule.info
        if encoding := STRING_ENCODINGS.get(flags):
            text = decode_text(text, encoding, "MM")
            return text if info.has("Binary") else _LAST_NULL.sub("", text, count=1), _UTF8
        if self._format:
            known = _TYPES.get(self._rule.text("Writable")) or _TYPES.get(self._format)
            flags = known or flags
        else:
            self._format = data_format(flags, len(data))
        if not self._format:
            return text, flags
        count = info.number("Count") or None
        return read_value(data, 0, self._format, count, len(data), "MM")[0], flags

    def _add_languages(self, position: int) -> None:
        """Add values in languages that the atom does not have yet."""
        atom, writer = self._atom, self._writer
        for _tag_id, rule in sorted(atom.languages.items()):
            change = writer.values.find(rule)
            if change is None or change in atom.done:
                continue
            atom.done.add(change)
            if not change.creates or not writer.is_overwriting(change):
                continue
            new = writer.values.value(change)
            if not isinstance(new, str):
                continue
            value, flags = format_value(writer, new, self._rule, self._format)
            numbers = None if value is None else language_numbers(writer, rule)
            if value is None or numbers is None:
                continue
            country, language = numbers[0], _written_language(writer, numbers[1])
            self._changed(position).extend(data_atom(flags, country, language, value))
            atom.say("+", rule, new)
            writer.changes += 1
