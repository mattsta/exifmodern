"""Write PDF files. All changes are added to the end, so that they can be undone.

Source: lib/Image/ExifTool/WritePDF.pl.
"""

from __future__ import annotations

lazy import re
lazy from typing import BinaryIO

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.charsets import recode_text
lazy from exifmodern.table_engine.pdf import PdfCapture, read_pdf
lazy from exifmodern.table_engine.pdf_objects import (
    PdfDictionary,
    PdfObjects,
    PdfValue,
    Reference,
    is_set,
    number_of,
)
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import tag_table
lazy from exifmodern.table_engine.values import FileData
lazy from exifmodern.write_engine.conversions import as_text
lazy from exifmodern.write_engine.files import copy_data
lazy from exifmodern.write_engine.groups import DirectoryMap
lazy from exifmodern.write_engine.rules import WriteRule
lazy from exifmodern.write_engine.writer import OldDirectory, Writer

_INFO_TABLE = "Image::ExifTool::PDF::Info"
_XMP_TABLE = "Image::ExifTool::XMP::Main"
_PDF_MAP: DirectoryMap = {"XMP": "PDF"}
_LAST_KNOWN_VERSION = 2.0
_FIRST_VERSION_WITH_ESCAPED_NAMES = 1.2
_HEADER = re.compile(rb"(\s*)%PDF-(\d+\.\d+)")

# around what this program added, with the length of the file before that
_BEGIN, _END = b"%BeginExifToolUpdate", b"%EndExifToolUpdate "
_END_COMMENT = re.compile(_END + rb"(\d+)\s+(startxref\s+\d+\s+%%EOF\s+)?$")
_END_SIZE = 64

_NEEDS_HEXADECIMAL = re.compile(rb"[\0-\x08\x0a-\x1f\x7f\xff]")
_BYTES_IN_LINE = 40
_SPECIAL_IN_NAME = re.compile(rb"[\t\n\f\r ()<>\[\]{}/%#]")
# entries that belong to the old form of a stream
_FILTER_ENTRIES = ("Filter", "DecodeParms", "DL")
_LONGEST_IN_LINE = 10
_LAST_GENERATION = 65535
_LARGEST_SHORT_OFFSET = 0xFFFFFFFF
# the widths of the columns of a table that this program wrote
_OWN_WIDTHS = [1, 4, 2]


class _Problem(Exception):
    """The file cannot be written."""


def write_pdf(writer: Writer, data: FileData, output: BinaryIO) -> bool:
    header = _HEADER.match(data[0:1024])
    if header is None or len(data) < 8:
        return False
    options = {name: writer.session.option(name) for name in ("Password", "NoPDFList")}
    session = Session("PDF", "", file=data, options={**options, "RequestTags": "XMP"})
    capture = PdfCapture()
    read_pdf(session, data, "", lambda _session, _data: False, capture)
    version = session.text("PDFVersion")
    if float(version) > _LAST_KNOWN_VERSION:
        if writer.error(f"Writing PDF {version} is untested", 1):
            return False
    try:
        old = _old_pdf(writer, session, capture)
        _PdfWriter(writer, data, output, old, len(header[1])).write()
    except _Problem as problem:
        writer.error(str(problem))
    return True


@dataclass(slots=True)
class _OldPdf:
    """The dictionaries of a file that may change, and what was read from them."""

    session: Session
    capture: PdfCapture
    main: PdfDictionary
    root: PdfDictionary
    objects: PdfObjects

    @property
    def xmp(self) -> bytes | None:
        tag = self.session.tags.get("XMP")
        return None if tag is None else perl_string(tag.raw).encode("latin-1")

    def values(self, name: str) -> list[str] | None:
        """Return the values of a tag as they are printed, or ``None`` if it is not there."""
        keys = [key for key, tag in self.session.tags.items() if tag.group0 == "PDF"]
        # there may be another tag with the name, and then this one has a number after it
        key = name if name in keys else next((key for key in keys if key.startswith(name)), "")
        if not key:
            return None
        _, printed = self.session.value_and_print(self.session.tags[key])
        return [perl_string(item) for item in (printed if isinstance(printed, list) else [printed])]


def _old_pdf(writer: Writer, session: Session, capture: PdfCapture) -> _OldPdf:
    if capture.error:
        raise _Problem(capture.error)
    main, root, objects = capture.main, capture.root, capture.objects
    if main is None or root is None or objects is None:
        warning = session.tags.get("Warning")
        if warning is not None:
            # it may say why
            writer.error(perl_string(warning.raw))
        raise _Problem(f"Can't find {'Main' if main is None else 'Root'} object")
    return _OldPdf(session, capture, main, root, objects)


class _PdfWriter:
    def __init__(
        self, writer: Writer, data: FileData, output: BinaryIO, old: _OldPdf, base: int
    ) -> None:
        self._writer = writer
        self._file = data
        self._output = output
        self._origin = output.tell()
        self._old = old
        # where the header is, from which offsets count
        self._base = base
        self._version = float(old.session.text("PDFVersion"))
        self._newline = old.capture.line_end
        self._cipher = old.objects.cipher
        # what is written: objects by their references, and None for those that are not used
        # any more
        self._new: dict[str, PdfDictionary | None] = {}
        # where the last update by this program begins
        self._last_update: int | None = None
        # the number of objects before that, and the number for the next new one
        self._old_size = self._next_number = number_of(old.main.entries.get("Size"))

    def write(self) -> None:
        writer, old = self._writer, self._old
        writer.choose_directories(_PDF_MAP, "XMP")
        if self._copy_old():
            return
        info = old.main.entries.get("Info")
        if self._last_update is not None:
            previous = old.capture.previous
            if previous is None:
                raise _Problem("Can't locate trailer dictionary prior to last edit")
            info = previous.entries.get("Info")
            # the table does not grow if metadata is added and deleted over and over
            self._old_size = self._next_number = number_of(previous.entries.get("Size"))
        self._write_info(info if is_set(info) else None)
        self._write_xmp()
        if writer.changes:
            self._write_update()
        elif self._last_update is not None:
            start = self._last_update + self._base
            copy_data(self._file, start, len(self._file) - start, self._output)
        deleted = writer.values.deleted_groups
        if writer.changes and ("PDF" in deleted or "XMP" in deleted):
            text = "ExifTool PDF edits are reversible. Deleted tags may be recovered!"
            writer.warn(text, 1)

    def _copy_old(self) -> bool:
        """Copy the file up to the last update. Return whether that is all there is to do."""
        writer, file = self._writer, self._file
        if len(file) < _END_SIZE:
            raise _Problem("Error writing output file")
        found = _END_COMMENT.search(file[len(file) - _END_SIZE : len(file)])
        undoes = "PDF-update" in writer.values.deleted_groups
        if found is None:
            if undoes:
                raise _Problem("File contains no previous ExifTool update")
            copy_data(file, 0, len(file), self._output)
            return False
        self._last_update = int(found[1])
        end = self._last_update + self._base
        if end <= len(file):
            copy_data(file, 0, end, self._output)
        if file[end : end + len(_BEGIN)] != _BEGIN:
            raise _Problem("Previous ExifTool update is corrupted")
        if undoes:
            writer.say(0, "  Reverted previous ExifTool updates")
            writer.changes += 1
        return undoes

    def _was_updated(self, reference: str) -> bool:
        """Whether an object is in the last update. Then the new one has to have it, too."""
        if self._last_update is None:
            return False
        place = self._old.objects.place_of(reference)
        return isinstance(place, int) and place > self._last_update

    # --- the Info dictionary -----------------------------------------------------------

    def _write_info(self, previous: PdfValue) -> None:
        """Change the dictionary with the tags of PDF. ``previous`` leads to the old one."""
        writer, old = self._writer, self._old
        info, changes = old.capture.info, 0
        is_deleted = info is not None and "PDF" in writer.values.deleted_groups
        if is_deleted:
            writer.say(0, "  Deleting PDF Info dictionary")
            info, changes = None, 1
        info = info or PdfDictionary()
        if previous is not None and not isinstance(previous, Reference):
            raise _Problem("Info dictionary is not an indirect object")
        reference = previous or Reference(f"{self._next_number} 0 R")
        self._encrypt_again(info, reference.name)
        rules = {rule.info.tag_id: rule for rule in writer.rules_for(tag_table(_INFO_TABLE))}
        for _, rule in sorted(rules.items()):
            values = None if is_deleted else old.values(rule.info.name)
            changes += self._write_tag(info, rule, values, reference.name)
        writer.changes += changes
        if not changes and not self._was_updated(reference.name):
            return
        if info.entries:
            self._new[reference.name] = info
            old.main.entries["Info"] = reference
            if previous is None:
                self._next_number += 1
            return
        old.main.entries.pop("Info", None)
        if previous is not None:
            self._new[reference.name] = None

    def _encrypt_again(self, info: PdfDictionary, reference: str) -> None:
        """Encrypt strings that were in an encrypted stream. Source: sub CryptObject."""
        needed = info.needs_encryption
        for key, value in info.entries.items():
            if needed.get(key, needed.get("*", False)):
                info.entries[key] = self._encrypted_again(value, reference)

    def _encrypted_again(self, value: PdfValue, reference: str) -> PdfValue:
        if isinstance(value, list):
            return [self._encrypted_again(item, reference) for item in value]
        if isinstance(value, bytes) and value[:1] in {b"(", b"<"}:
            self._old.objects.last_reference = None
            plain = self._old.objects.readable(value)
            return self._string(plain if isinstance(plain, bytes) else b"", reference)
        return value

    def _write_tag(
        self, info: PdfDictionary, rule: WriteRule, old: list[str] | None, reference: str
    ) -> int:
        """Change one tag. Return the number of changes, as ExifTool counts them."""
        writer, tag_id, name = self._writer, rule.info.tag_id, rule.info.name
        if self._version >= _LAST_KNOWN_VERSION and not rule.has("PDF2"):
            text = f"Writing PDF:{name} is deprecated for PDF 2.0 documents"
            if writer.warn(text, 2):
                return 0
        entry = writer.values.find(rule)
        assert entry is not None
        kept: list[str] = []
        changes = 0
        if old is not None:
            for value in old:
                if writer.is_overwriting(entry, value) > 0:
                    writer.say_value(f"- PDF:{name}", value)
                    changes += 1
                else:
                    kept.append(value)
            if not kept:
                info.entries.pop(tag_id, None)
        elif entry.only_edits:
            return 0
        kind = rule.info.text("List")
        if not changes and not kind and tag_id in info.entries:
            return 0
        new = [as_text(value) for value in writer.values.values(entry)]
        for value in new:
            writer.say_value(f"+ PDF:{name}", value)
        changes += bool(new)
        values = [*kept, *new]
        if not values:
            info.entries.pop(tag_id, None)
            return changes
        encoded = self._encoded_tag(rule, values, reference)
        if encoded is None:
            writer.warn(f"Error converting {name} value")
            return changes
        info.entries[tag_id] = encoded
        return changes + 1

    def _encoded_tag(self, rule: WriteRule, values: list[str], reference: str) -> PdfValue:
        number_format = rule.text("Writable") or rule.table.text("WRITABLE")
        kind = rule.info.text("List")
        if kind == "array":
            items = [self._encoded(value, number_format, reference) for value in values]
            return None if None in items else [*items]
        separator = str(self._writer.session.option("ListSep") or ", ")
        text = separator.join(values) if kind else values[0]
        return self._encoded(text, number_format, reference)

    def _encoded(self, value: str, number_format: str, reference: str) -> bytes | None:
        """Return a value as the file has it. Source: sub WritePDFValue."""
        match number_format:
            case "string":
                if not value.isascii():
                    charset = str(self._writer.session.option("Charset") or "UTF8")
                    value = "\xfe\xff" + recode_text(value, charset, "UCS2", "MM")
                return self._string(value.encode("latin-1"), reference)
            case "date":
                value = re.sub(r"(:\d{2})\.\d*", r"\1", value, count=1, flags=re.ASCII)
                value = re.sub(r"([-+]\d{2}):(\d{2})", r"\1'\2'", value, count=1, flags=re.ASCII)
                value = value.replace(" ", "").replace(":", "")
                return self._string(f"D:{value}".encode("latin-1"), reference)
            case "integer" | "real" | "boolean":
                return value.encode("latin-1")
            case "name":
                return self._name(value.encode("latin-1"))
        return None

    def _name(self, value: bytes) -> bytes | None:
        if b"\0" in value:
            return None
        if self._version >= _FIRST_VERSION_WITH_ESCAPED_NAMES:
            value = _SPECIAL_IN_NAME.sub(lambda found: b"#%02x" % found[0][0], value)
        elif _SPECIAL_IN_NAME.search(value.replace(b"#", b"")):
            return None
        return b"/" + value

    def _string(self, value: bytes, reference: str) -> bytes:
        """Return a string, encrypted if the file is. Source: sub EncodeString."""
        if self._cipher is not None:
            value = self._cipher.encrypt(value, reference)
        if not _NEEDS_HEXADECIMAL.search(value):
            return b"(" + re.sub(rb"([()\\])", rb"\\\1", value) + b")"
        rows = (value[at : at + _BYTES_IN_LINE] for at in range(0, len(value), _BYTES_IN_LINE))
        return b"<" + self._newline.join(row.hex().encode() for row in rows) + b">"

    # --- XMP ---------------------------------------------------------------------------

    def _write_xmp(self) -> None:
        writer, old, main = self._writer, self._old, self._old.main
        xmp, changes = old.xmp, writer.changes
        directory = OldDirectory(xmp or b"", 0, len(xmp or b""), parent="PDF", exists=bool(xmp))
        new = writer.write_directory(directory, tag_table(_XMP_TABLE))
        new = xmp or b"" if new is None else new
        if not new and not xmp:
            writer.changes = changes
            writer.say(0, "  (XMP not changed -- still empty)")
        known = old.root.entries.get("Metadata")
        is_changed = writer.changes != changes or (
            isinstance(known, Reference) and self._was_updated(known.name)
        )
        root_is_changed = is_changed and self._place_xmp(new, known)
        root = main.entries.get("Root")
        if not isinstance(root, Reference):
            raise _Problem("Can't find Root dictionary")
        if root_is_changed or self._was_updated(root.name):
            self._new[root.name] = old.root

    def _place_xmp(self, xmp: bytes, known: PdfValue) -> bool:
        """Give XMP its object, or free the old one. Return whether Root is changed."""
        root = self._old.root
        reference = known if isinstance(known, Reference) else None
        if not xmp:
            if reference is None:
                return False
            self._new[reference.name] = None
            del root.entries["Metadata"]
            return True
        # one that the last update added is not there any more
        if self._last_update is not None and reference is not None:
            if int(reference.name.partition(" ")[0]) >= self._old_size:
                reference = None
        is_new = reference is None
        if reference is None:
            reference = Reference(f"{self._next_number} 0 R")
            self._next_number += 1
            root.entries["Metadata"] = reference
        self._new[reference.name] = PdfDictionary(
            {"Type": b"/Metadata", "Subtype": b"/XML"},
            ["Type", "Subtype"],
            stream=xmp,
            is_decrypted=True,
        )
        return is_new

    # --- the update --------------------------------------------------------------------

    def _position(self) -> int:
        """Return where the file goes on, as its own tables count."""
        return self._output.tell() - self._origin - self._base

    def _write(self, *parts: bytes) -> None:
        self._output.write(b"".join(parts))

    def _write_update(self) -> None:
        old, newline, main = self._old, self._newline, self._old.main
        end_of_old = self._position()
        self._write(_BEGIN)
        table = _NewTable()
        for name, dictionary in sorted(self._new.items()):
            number, generation = (int(part) for part in name.split()[:2])
            if dictionary is None:
                table.unused[number] = min(generation + 1, _LAST_GENERATION)
                continue
            table.used[number] = self._position() + len(newline), generation
            self._write_object(number, generation, dictionary)
        if self._last_update is None:
            main.entries["Prev"] = old.capture.start
        # the head of the list of unused objects
        table.unused[0] = _LAST_GENERATION
        has_stream = main.text("Type") == b"/XRef"
        if self._last_update is not None:
            for number, generation in self._unused_before(is_stream=has_stream).items():
                if number not in table.used:
                    table.unused.setdefault(number, generation)
        # those that were added by updates are gone without a trace
        table.unused = {
            number: generation
            for number, generation in table.unused.items()
            if number < self._next_number
        }
        main.entries["Size"] = str(self._next_number).encode()
        _change_id(main)
        start = self._position() + len(newline)
        if has_stream:
            self._write_stream_table(table)
        else:
            self._write(newline, b"xref", newline, table.as_text(newline), b"trailer")
            self._write_value(main)
        lines = (_END + str(end_of_old).encode(), b"startxref", str(start).encode(), b"%%EOF", b"")
        self._write(newline, newline.join(lines))

    def _unused_before(self, *, is_stream: bool) -> dict[int, int]:
        """Return the unused objects in the last table, with their generations."""
        if not is_stream:
            unused = self._old.capture.unused
            return {number: generation for number, (_, generation) in unused.items()}
        tables = self._old.objects.stream_tables
        return tables[0].unused() if tables and tables[0].widths == _OWN_WIDTHS else {}

    def _write_stream_table(self, table: _NewTable) -> None:
        main, number = self._old.main, self._next_number
        table.used[number] = self._position() + len(self._newline), 0
        main.entries["Size"] = str(number + 1).encode()
        width = 4 if table.last_offset <= _LARGEST_SHORT_OFFSET else 8
        main.stream, main.is_decrypted = table.as_stream(width), None
        main.entries["W"] = [b"1", str(width).encode(), b"2"]
        numbers = [value for section in table.sections() for value in section]
        main.entries["Index"] = [str(value).encode() for value in numbers]
        self._write_object(number, 0, main)

    def _write_object(self, number: int, generation: int, dictionary: PdfDictionary) -> None:
        name, cipher = f"{number} {generation} obj", self._cipher
        self._write(self._newline, name.encode())
        if dictionary.is_decrypted and dictionary.stream and cipher is not None:
            # this is XMP, because nothing else is written that has a stream to encrypt
            if cipher.encrypts_streams and cipher.encrypts_metadata:
                dictionary.stream = cipher.encrypt(dictionary.stream, name)
        self._write_value(dictionary)
        self._write(self._newline, b"endobj")

    def _write_value(self, value: PdfValue) -> None:
        """Write a value with space before it. Source: sub WriteObject."""
        newline = self._newline
        if isinstance(value, Reference):
            self._write(b" ", value.name.encode("latin-1"))
        elif isinstance(value, list):
            self._write(newline if len(value) > _LONGEST_IN_LINE else b" ", b"[")
            for item in value:
                self._write_value(item)
            self._write(b" ]")
        elif isinstance(value, PdfDictionary):
            self._write_dictionary(value)
        else:
            self._write(b" ", value or b"")

    def _write_dictionary(self, dictionary: PdfDictionary) -> None:
        newline, entries, stream = self._newline, dictionary.entries, dictionary.stream
        self._write(newline, b"<<")
        first = [*dictionary.keys]
        if stream:
            entries["Length"] = str(len(stream)).encode()
            first.append("Length")
            for key in _FILTER_ENTRIES:
                entries.pop(key, None)
        # the old ones stay where they were
        for key in dict.fromkeys([*first, *sorted(entries)]):
            if entries.get(key) is not None:
                self._write(newline, b"/", key.encode("latin-1"))
                self._write_value(entries[key])
        self._write(newline, b">>")
        if stream:
            self._write(newline, b"stream\r\n", stream, newline, b"endstream")


class _NewTable:
    """The table of the places of objects in the update."""

    def __init__(self) -> None:
        # by number: the place and the generation, or only that for unused objects
        self.used: dict[int, tuple[int, int]] = {}
        self.unused: dict[int, int] = {}

    @property
    def last_offset(self) -> int:
        return max((offset for offset, _ in self.used.values()), default=0)

    def sections(self) -> list[tuple[int, int]]:
        """Return the first number and the length of each run of numbers."""
        found: list[tuple[int, int]] = []
        for number in sorted({*self.used, *self.unused}):
            if found and sum(found[-1]) == number:
                found[-1] = found[-1][0], found[-1][1] + 1
            else:
                found.append((number, 1))
        return found

    def _rows(self) -> dict[int, tuple[int, int, bool]]:
        """Return the place and generation of all objects, and whether they are in use.

        The place of an unused object is the number of the next one.
        """
        unused = sorted(self.unused)
        rows = {number: (*place, True) for number, place in self.used.items()}
        for number, following in zip(unused, [*unused[1:], 0], strict=True):
            rows[number] = following, self.unused[number], False
        return rows

    def as_text(self, newline: bytes) -> bytes:
        rows, text = self._rows(), ""
        # each entry has 20 bytes
        end = " " if len(newline) == 1 else ""
        for first, count in self.sections():
            text += f"{first} {count}\n"
            for number in range(first, first + count):
                place, generation, is_used = rows[number]
                text += f"{place:010d} {generation:05d} {'n' if is_used else 'f'}{end}\n"
        return text.encode().replace(b"\n", newline)

    def as_stream(self, width: int) -> bytes:
        return b"".join(
            bytes((is_used,)) + place.to_bytes(width) + generation.to_bytes(2)
            for _, (place, generation, is_used) in sorted(self._rows().items())
        )


def _change_id(main: PdfDictionary) -> None:
    """Change the second identifier of the file, which is for this version of it."""
    identifiers = main.entries.get("ID")
    if not isinstance(identifiers, list) or len(identifiers) < 2:
        return
    old = identifiers[1]
    if not isinstance(old, bytes):
        return
    if found := re.match(rb"<([0-9a-f]{2})", old, re.IGNORECASE):
        new = b"%02x" % ((int(found[1], 16) + 1) & 0xFF)
        identifiers[1] = b"<" + new + old[3:]
    elif (found := re.match(rb"\((.)", old, re.DOTALL)) and found[1] not in {b"\\", b")", b"("}:
        character = bytes(((found[1][0] + 1) & 0xFF,))
        # some have a meaning, or could cause problems
        if character in b"()\\" or _NEEDS_HEXADECIMAL.match(character):
            character = b"a"
        identifiers[1] = b"(" + character + old[2:]
