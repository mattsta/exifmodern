"""Read the metadata of PDF files, and of Adobe Illustrator files that are PDF files.

Source: ../exiftool/lib/Image/ExifTool/PDF.pm.
"""

from __future__ import annotations

lazy import re
lazy from collections import defaultdict
lazy from collections.abc import Callable
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression.vm import ScalarReferenceValue
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import Directory, handle_tag, process_directory
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.pdf_encryption import Cipher, Protection
lazy from exifmodern.table_engine.pdf_objects import (
    PdfDictionary,
    PdfObjects,
    PdfValue,
    Reference,
    is_set,
    number_of,
)
lazy from exifmodern.table_engine.pdf_verbose import ShownPdfReader
lazy from exifmodern.table_engine.seal import read_seal
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, new_tag_info, tag_table
lazy from exifmodern.table_engine.values import FileData

_PREFIX = "Image::ExifTool::PDF::"
_END_SIZE = 1024
_VERSION_WITHOUT_INFO = 2.0
_HEADER = re.compile(rb"(\s*)%PDF-(\d+\.\d+)")
_START_OF_TABLE = re.compile(rb".*startxref(\s+)(\d+)(\s+)((?:%[^\r\n]*\s+)*)%%EOF", re.DOTALL)
_SEAL = re.compile(rb"(%+\s*)<seal seal=")
# some writers do not fill up the numbers with zeros
_TABLE_ENTRY = re.compile(rb"\s*(\d+)\s+(\d+)\s+([fn])\s*$")
_DATE = re.compile(rb"(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(.*)")
_ZONE = re.compile(rb"\s*([-+])\s*(\d+)[': ]+(\d*)")
_DEFAULT_DATE = b"00000101000000"
_MAX_NESTING = 50
_LARGE, _LARGE_METADATA = 10000, 100000

type InnerReader = Callable[[Session, bytes], bool]
# the numbered parts of streams, by the name of the tag that they are together
type Streams = defaultdict[str, dict[int, bytes]]


class _InvalidFileError(Exception):
    """The file cannot be read any further, for a reason to warn about."""


@dataclass(slots=True)
class PdfCapture:
    """What one has to know to change a file. Source: PDF_CAPTURE in PDF.pm."""

    # the place of the last table, as text, and what ends a line there
    start: bytes = b""
    line_end: bytes = b"\n"
    # the dictionary after the last table, and after the one before it
    main: PdfDictionary | None = None
    previous: PdfDictionary | None = None
    info: PdfDictionary | None = None
    root: PdfDictionary | None = None
    # unused objects in the last table that is not a stream: the next one, and the generation
    unused: dict[int, tuple[int, int]] = field(default_factory=dict)
    objects: PdfObjects | None = None
    error: str = ""


def read_pdf(
    session: Session,
    file: FileData,
    extension: str,
    read_inner: InnerReader,
    capture: PdfCapture | None = None,
) -> bool:
    """``read_inner`` reads an image inside the file. Source: sub ProcessPDF."""
    head = file[0:_END_SIZE]
    header = _HEADER.match(head)
    if len(head) < 8 or header is None:
        return False
    if header[1]:
        session.warn("PDF header is not at start of file", 1)
    version = header[2].decode()
    session.fields |= {"PDFVersion": version, "FILE_EXT": extension}
    set_file_type(session, extension)
    handle_tag(session, tag_table(f"{_PREFIX}Root"), "Version", version)
    objects = PdfObjects(file, len(header[1]), float(version), session.warn)
    if capture is not None:
        capture.objects = objects
    try:
        reader = PdfReader if session.verbose is None else ShownPdfReader
        reader(session, objects, read_inner, capture).read(head, len(file))
    except _InvalidFileError as problem:
        if str(problem):
            session.warn(str(problem))
    return True


def _date(text: bytes) -> bytes:
    """Return a date the way ExifTool shows them. Source: sub ConvertPDFDate."""
    text = text.removeprefix(b"D:")
    text += _DEFAULT_DATE[len(text) :]
    match = _DATE.match(text)
    if match is None:
        return text
    date = b":".join(match.groups()[:3]) + b" " + b":".join(match.groups()[3:6])
    if re.match(rb"\s*[Zz]", match[7]):
        return date + b"Z"
    if zone := _ZONE.match(match[7]):
        return date + zone[1] + zone[2] + b":" + (zone[3] if is_set(zone[3]) else b"00")
    return date


def _text(value: bytes) -> str:
    """Return a string as text, from the character set it is in."""
    text = value.decode("latin-1")
    if re.search(rb"[\x18-\x1f\x80-\xff]", value) is None:
        return text
    if value.startswith(b"\xfe\xff"):
        return decode_text(text[2:], "UTF16", "MM")
    return decode_text(text, "PDFDoc", "MM")


def _split(text: str) -> list[str]:
    """Return the items of a list that is stored as text."""
    commas, semicolons = text.count(","), text.count(";")
    if not commas and not semicolons:
        return [item for item in re.split(r"[ \t\n\r\f\v]+", text) if item]
    mark = "," if commas > semicolons else ";"
    items = re.split(rf"{mark}+[ \t\n\r\f\v]*", text)
    while items and not items[-1]:
        items.pop()
    return items


def _as_dictionary(items: list[PdfValue]) -> PdfDictionary:
    """Return a dictionary for an array of keys and values."""
    result = PdfDictionary()
    for key, value in zip(items[::2], items[1::2], strict=False):
        name = (key if isinstance(key, bytes) else b"").removeprefix(b"/").decode("latin-1")
        result.keys.append(name)
        result.entries[name] = value
    return result


class PdfReader:
    def __init__(
        self,
        session: Session,
        objects: PdfObjects,
        read_inner: InnerReader,
        capture: PdfCapture | None,
    ) -> None:
        self._session = session
        self._objects = objects
        self._read_inner = read_inner
        self._capture = capture
        self._keeps_unused = capture is not None
        self._fetched: set[str] = set()
        self._has_embedded = session.has_option("ExtractEmbedded")

    def read(self, head: bytes, size: int) -> None:
        """Source: sub ReadPDF."""
        session, objects = self._session, self._objects
        main = tag_table(f"{_PREFIX}Main")
        self._read_linearized(main, head, size)
        file = objects.file.data
        match = _START_OF_TABLE.match(file[max(0, size - _END_SIZE) : size])
        if match is None:
            raise _InvalidFileError("Invalid xref table")
        for comment in match[4].split(b"\r"):
            if seal := _SEAL.match(comment):
                read_seal(session, comment[seal.end(1) :])
        if line_end := re.search(rb"\r\n|\r|\n", match[1] + match[3]):
            objects.line_end = line_end[0]
        capture = self._capture
        if capture is not None:
            capture.start, capture.line_end = match[2], objects.line_end
        dictionaries = self._read_tables(match[2])
        encryption: PdfValue = None
        document_id = b""
        for dictionary, _ in dictionaries:
            if dictionary.has("Encrypt"):
                encryption = dictionary.entries["Encrypt"]
                encryption = None if encryption == b"null" else encryption
            identifiers = dictionary.entries.get("ID")
            if isinstance(identifiers, list) and identifiers:
                first = objects.readable(identifiers[0])
                document_id = first if isinstance(first, bytes) else b""
        if encryption is not None:
            if isinstance(encryption, Reference):
                encryption = objects.fetch(encryption.name, "Encrypt")
            if problem := self._start_decryption(encryption, document_id):
                if capture is not None:
                    capture.error = problem
                raise _InvalidFileError(problem)
        for number, (dictionary, kind) in enumerate(dictionaries, 1):
            if session.verbose is not None:
                place = f"({number} of {len(dictionaries)}) with {len(dictionary.keys)} entries"
                session.verbose.say(f"PDF dictionary {place}:")
            self._read_dictionary(main, dictionary, 0, kind)
        if objects.cipher is not None and objects.cipher.error:
            session.warn(objects.cipher.error)
            if capture is not None:
                capture.error = objects.cipher.error

    def _read_linearized(self, table: TagTable, head: bytes, size: int) -> None:
        is_linearized = False
        if (start := head.find(b"<<")) >= 0:
            first = self._objects.parse(head[start:])
            if isinstance(first, PdfDictionary) and first.has("Linearized") and first.has("L"):
                is_linearized = first.number("L") == size - self._objects.base
        handle_tag(self._session, table, "_linearized", "true" if is_linearized else "false")

    # --- the tables of objects -------------------------------------------------------------

    def _read_tables(self, start: bytes) -> list[tuple[PdfDictionary, str]]:
        """Read all tables that tell where objects are.

        Return the dictionaries after them, and how each one was found.
        """
        session, objects = self._session, self._objects
        dictionaries: list[tuple[PdfDictionary, str]] = []
        waiting, loaded = [(start, "Main")], set[int]()
        highest, stated, shown = 0, 0, "0"

        def fail(problem: str, later_problem: str) -> None:
            """Give up, unless another table was read before."""
            if not loaded:
                raise _InvalidFileError(problem)
            session.warn(later_problem)

        while waiting:
            place, kind = waiting.pop(0)
            offset = number_of(place)
            if offset in loaded:
                continue
            if offset + objects.base < 0:
                fail("Invalid xref offset", "Bad offset for secondary xref table")
                continue
            objects.file.position = offset + objects.base
            line = objects.file.read_line(objects.line_end)
            while line and line.isspace():
                line = objects.file.read_line(objects.line_end)
            if not line:
                fail("Error reading xref table", "Bad offset for secondary xref table")
                continue
            is_stream = False
            if match := re.match(rb"\s*xref\s+", line):
                line, number = self._read_table(line[match.end() :])
                highest = max(highest, number)
            elif match := re.match(rb"\s*(\d+)\s+(\d+)\s+obj", line):
                line, is_stream = line[match.end() :], True
            else:
                fail("Invalid xref table", "Invalid secondary xref table")
                continue
            dictionary = objects.read_from_file(line)
            if not isinstance(dictionary, PdfDictionary):
                fail("Error reading main dictionary", "Error loading secondary dictionary")
                continue
            if (size := dictionary.number("Size")) > stated:
                stated, shown = size, dictionary.text("Size").decode("latin-1")
            if is_stream and not objects.add_table(dictionary):
                fail(
                    "Invalid xref stream in main dictionary",
                    "Invalid xref stream in secondary dictionary",
                )
            loaded.add(offset)
            dictionaries.append((dictionary, kind))
            waiting += [
                (value if isinstance(value, bytes) else b"", key)
                for key in ("XRefStm", "Prev")
                if is_set(value := dictionary.entries.get(key))
            ]
        if highest > stated:
            problem = f"Objects in xref table ({highest}) exceed trailer dictionary Size ({shown})"
            if self._capture is None:
                session.warn(problem)
            else:
                self._capture.error = problem
        return dictionaries

    def _read_table(self, line: bytes) -> tuple[bytes, int]:
        """Read a table. Return the start of the dictionary after it, and the highest number."""
        objects = self._objects
        file, places, highest = objects.file, objects.places, 0
        while True:
            while not line or line.isspace():
                line = file.read_line(objects.line_end)
                if not line:
                    raise _InvalidFileError("Error reading xref table")
            if match := re.match(rb"\s*trailer(?=[\s<[(])", line):
                self._keeps_unused = False
                return line[match.end() :], highest
            match = re.match(rb"\s*(\d+)\s+(\d+)\s+", line)
            if match is None:
                raise _InvalidFileError("Invalid xref table")
            first, count = int(match[1]), int(match[2])
            file.position -= len(line) - match.end()
            for number in range(first, first + count):
                data = file.read(20)
                if len(data) < 20:
                    raise _InvalidFileError("Error reading xref table")
                entry = _TABLE_ENTRY.match(data)
                if entry is None:
                    raise _InvalidFileError("Invalid xref table")
                highest = max(highest, number)
                key = str(number)
                if objects.stream_tables:
                    objects.place_of(key)
                # the first table has the newest objects
                if places.get(key) is None:
                    places[key] = int(entry[1])
                    if self._keeps_unused and self._capture is not None and entry[3] == b"f":
                        self._capture.unused[number] = int(entry[1]), int(entry[2])
                    if entry[3] == b"n":
                        places[f"{number} {int(entry[2])} R"] = int(entry[1])
            line = b""

    # --- encryption -----------------------------------------------------------------------

    def _start_decryption(self, entry: PdfValue, document_id: bytes) -> str:
        """Find the key of the file. Return what is wrong, or nothing. Source: sub DecryptInit."""
        session, objects = self._session, self._objects
        if not isinstance(entry, PdfDictionary):
            return "Error loading Encrypt object"
        name = entry.text("Filter").decode("latin-1")
        if not name.startswith("/"):
            return "Encrypt dictionary has no Filter!"
        name = name[1:]
        version, revision = entry.number("V"), entry.number("R")
        bits = entry.number("Length") or 40
        is_standard = name == "Standard"
        shown = f"{name} V{version}" + (f".{revision}" if is_standard else "")
        if entry.text("SubFilter").startswith(b"/"):
            shown += f" ({entry.text('SubFilter')[1:].decode('latin-1')})"
        table = tag_table(f"{_PREFIX}Encrypt")
        handle_tag(session, table, "Filter", shown + (f" ({bits}-bit)" if is_standard else ""))
        if not is_standard:
            return f"Encryption filter {name} currently not supported"
        if "R" not in entry.entries:
            return "Standard security handler missing revision"
        if not (entry.has("O") and entry.has("P") and entry.has("U")):
            return "Incomplete Encrypt specification"
        if float(f"{version}.{abs(revision)}") >= 5.6:
            session.warn("Decryption is very slow for encryption V5.6 or higher", 3)
        handle_tag(session, table, "P", entry.text("P").decode("latin-1"))
        method, encrypted = "", {"StrF": True, "StmF": True}
        keys = {"OE": b"", "UE": b""}
        if version in {4, 5}:
            for key in encrypted:
                flag = entry.text(key).decode("latin-1")
                encrypted[key] = flag not in {"", "0", "/Identity"}
                if encrypted[key] and flag != "/StdCF":
                    return f"Unsupported {key} encryption {flag}"
            if any(encrypted.values()):
                filters = entry.dictionary("CF")
                settings = None if filters is None else filters.dictionary("StdCF")
                if settings is None or not settings.has("CFM"):
                    return "Missing or invalid Encrypt StdCF entry"
                method = settings.text("CFM").decode("latin-1")
                if method not in {"/V2", "/AESV2", "/AESV3"}:
                    return f"Unsupported encryption method {method}"
                method = "" if method == "/V2" else method[1:].lower()
            if version == 5:
                for key in keys:
                    if not entry.has(key):
                        return f"Missing Encrypt {key} entry"
                    keys[key] = self._string(entry, key)
                    if len(keys[key]) != 32:
                        return f"Invalid Encrypt {key} entry"
        elif version not in {1, 2}:
            return f"Encryption version {version} currently not supported"
        if not is_set(document_id):
            return "Can't decrypt (no document ID)"
        if version in {2, 4} and bits < 40:
            return "Bad Encrypt Length"
        setting = entry.text("EncryptMetadata").lower()
        protection = Protection(
            version=version,
            revision=revision,
            owner=self._string(entry, "O"),
            user=self._string(entry, "U"),
            permissions=entry.number("P"),
            bits=bits,
            document_id=document_id,
            encrypts_metadata=version < 4 or b"false" not in setting,
            owner_key=keys["OE"],
            user_key=keys["UE"],
        )
        if version == 5 and min(len(protection.owner), len(protection.user)) < 48:
            return "Invalid O or U Encrypt entries"
        found = protection.find_key("")
        if found is None:
            password = session.option("Password")
            if password is None:
                return "Document is password protected (use Password option)"
            found = protection.find_key(str(password))
        if found is None:
            return "Incorrect password"
        objects.cipher = Cipher(
            key=found,
            method=method,
            encrypts_strings=encrypted["StrF"],
            encrypts_streams=encrypted["StmF"],
            encrypts_metadata=protection.encrypts_metadata,
        )
        return ""

    def _string(self, dictionary: PdfDictionary, key: str) -> bytes:
        value = self._objects.readable(dictionary.entries.get(key))
        return value if isinstance(value, bytes) else b""

    # --- dictionaries ---------------------------------------------------------------------

    def _read_dictionary(
        self, table: TagTable, dictionary: PdfDictionary, depth: int, kind: str = ""
    ) -> None:
        """Source: sub ProcessDict, and subs ProcessAcroForm and ProcessAF, which call it."""
        session = self._session
        match table.name.removeprefix(_PREFIX):
            case "AcroForm":
                handle_tag(session, table, "_has_xfa", "true" if dictionary.has("XFA") else "false")
                if session.verbose is None:
                    return
            case "AF":
                relation = dictionary.text("AFRelationship").decode("latin-1")
                session.fields["AFRelationship"] = relation
                if relation != "/C2PA_Manifest" and session.verbose is None:
                    return
        if depth >= _MAX_NESTING:
            session.warn("Nesting too deep (directory ignored)")
            return
        if self._capture is not None:
            _keep(self._capture, table.name.removeprefix(_PREFIX), dictionary, kind)
        streams: Streams = defaultdict(dict)
        table, dictionary = self._read_entries(table, dictionary, streams, depth)
        self._read_joined_streams(table, streams)
        if is_set(dictionary.stream):
            self._read_stream(table, dictionary)

    def _read_entries(
        self, table: TagTable, dictionary: PdfDictionary, streams: Streams, depth: int
    ) -> tuple[TagTable, PdfDictionary]:
        """Read all entries. Return where to go on, which is the same dictionary here."""
        with_unknown = table.text("EXTRACT_UNKNOWN")
        reads_numbered = with_unknown == "0" and self._has_embedded
        is_checked = (
            self._session.validation is not None
            and table.name == f"{_PREFIX}Info"
            and float(self._session.text("PDFVersion") or 0) >= _VERSION_WITHOUT_INFO
        )
        for key in dictionary.keys:
            value = dictionary.entries[key]
            info = self._entry(table, key)
            if is_checked:
                self._check_info_tag(key, info)
            if info is not None and info.has("NoProcess"):
                continue
            if info is None and reads_numbered:
                info = self._numbered_entry(table, key, value, streams)
                if info is not None:
                    with self._session.document_if_used():
                        self._read_entry(info, dictionary, key, value, depth)
                continue
            if info is None:
                if with_unknown != "1":
                    continue
                info = new_pdf_tag(table, key)
            self._read_entry(info, dictionary, key, value, depth)
        return table, dictionary

    def _check_info_tag(self, key: str, info: TagInfo | None) -> None:
        """Most tags about a document are not for this version of PDF any more."""
        if info is None or info.has("NoProcess"):
            self._session.warn(f"PDF Info tag '{key}' is deprecated in PDF 2.0")
        elif not info.has("PDF2"):
            self._session.warn(f"PDF:{info.name} is deprecated in PDF 2.0")

    def _entry(self, table: TagTable, key: str) -> TagInfo | None:
        choice = self._session.choose(table, key)
        return choice if isinstance(choice, TagInfo) else None

    def _numbered_entry(
        self, table: TagTable, key: str, value: PdfValue, streams: Streams
    ) -> TagInfo | None:
        """Return the entry of a tag with a number after its name.

        Some of these are parts of a longer stream. They are kept, and have no entry.
        """
        objects = self._objects
        numbered = re.fullmatch(r"(.*?)(\d+)", key, re.DOTALL)
        if numbered is None or not table.tags(numbered[1]):
            return None
        if isinstance(value, Reference) and value.name in self._fetched:
            return None
        info = self._entry(table, numbered[1])
        if info is None or not info.has("JoinStreams"):
            return info
        if isinstance(value, Reference):
            self._fetched.add(value.name)
            part = objects.fetch(value.name, key)
            if isinstance(part, PdfDictionary) and is_set(part.stream):
                objects.decode_stream(part)
                streams[numbered[1]][int(numbered[2])] = part.stream or b""
        return None

    def _read_inner_dictionary(
        self, key: str, table: TagTable, dictionary: PdfDictionary, depth: int
    ) -> None:
        self._read_dictionary(table, dictionary, depth)

    def _read_entry(
        self, info: TagInfo, dictionary: PdfDictionary, key: str, value: PdfValue, depth: int
    ) -> None:
        if info.sub_directory is None:
            self._store(info, dictionary, key, value)
            return
        name = info.sub_directory.get("TagTable", "")
        if not name.startswith(_PREFIX):
            return
        values: list[PdfValue] = value if isinstance(value, list) else [value]
        if (
            info.has("ConvertToDict")
            and isinstance(value, list)
            and len(value) == 2
            and isinstance(value[0], bytes)
        ):
            values = [_as_dictionary(value)]
        for item in values:
            if not is_set(item):
                break
            previous = self._objects.last_reference
            content = item
            if isinstance(item, Reference):
                if item.name in self._fetched:
                    continue
                if info.has("IgnoreDuplicates"):
                    flag = f"ProcessedPDF_{key}"
                    if self._session.text(flag):
                        if self._session.warn(f"Ignored duplicate {key} dictionary", 2):
                            continue
                    else:
                        self._session.fields[flag] = 1
                self._fetched.add(item.name)
                content = self._objects.fetch(item.name, key)
                if content is None:
                    if not self._objects.last_is_known:
                        self._session.warn(f"Error reading {key} object ({item.name})")
                    continue
            if isinstance(content, list):
                if len(content) < 2:
                    continue
                content = _as_dictionary(content)
            if isinstance(content, PdfDictionary):
                if self._objects.last_reference is None:
                    content.needs_encryption["*"] = True
                self._read_inner_dictionary(key, tag_table(name), content, depth + 1)
                self._objects.last_reference = previous

    def _store(self, info: TagInfo, dictionary: PdfDictionary, key: str, value: PdfValue) -> None:
        """Store the value of a tag."""
        session, objects = self._session, self._objects
        if isinstance(value, Reference):
            previous = objects.last_reference
            value = objects.fetch(value.name, key)
            if value is not None:
                value = objects.readable(value)
                if objects.cipher is not None and objects.cipher.encrypts_strings:
                    dictionary.needs_encryption[key] = objects.last_reference is None
                objects.last_reference = previous
        else:
            value = objects.readable(value)
        if isinstance(value, list):
            if info.has("List"):
                session.end_lists(info)
            for item in value:
                if isinstance(item, bytes):
                    session.found(info, item.decode("latin-1"))
                elif isinstance(item, Reference):
                    session.found(info, ScalarReferenceValue(item.name))
        elif isinstance(value, bytes):
            if "date" in {info.text("Format"), info.text("Writable")}:
                value = _date(value)
            text = value.decode("latin-1") if info.has("Binary") else _text(value)
            if info.has("List") and not session.has_option("NoPDFList"):
                for part in _split(text):
                    session.found(info, part)
            else:
                session.found(info, text)

    def _read_joined_streams(self, table: TagTable, streams: Streams) -> None:
        for key, parts in sorted(streams.items()):
            match = re.match(rb"%.*?([\r\n]*)", parts.get(1, b""))
            if match is None:
                return
            data, number = b"%!PS-Adobe-3.0" + match[1], 1
            while number in parts:
                data += parts[number]
                number += 1
            with self._session.document_if_used():
                handle_tag(self._session, table, key, data.decode("latin-1"))
            self._session.fields.pop("DOC_NUM", None)

    def _read_stream(self, table: TagTable, dictionary: PdfDictionary) -> None:
        """Read the metadata, or the image, that follows a dictionary."""
        session, objects = self._session, self._objects
        kind = dictionary.text("Subtype").decode("latin-1").removeprefix("/")
        info = session.choose(table, f"{kind}_stream")
        if not isinstance(info, TagInfo):
            return
        if info.sub_directory is None:
            self._read_image(table, info, dictionary)
            return
        cipher, length = objects.cipher, dictionary.number("Length")
        if (
            cipher is not None
            and (cipher.method == "aesv2" or (cipher.method == "aesv3" and length > _LARGE))
            and not dictionary.is_decrypted
            and (dictionary.text("Type") != b"/Metadata" or length > _LARGE_METADATA)
            and self._capture is None
        ):
            if not session.has_option("IgnoreMinorErrors"):
                session.warn(f"Skipping large AES-encrypted {info.name}", 2)
                return
            session.warn(f"Decrypting large {info.name} (will be slow)")
        if not objects.decode_stream(dictionary):
            return
        data = dictionary.stream or b""
        if session.verbose is not None:
            session.verbose.note(f"{session.text('DIR_NAME')} stream data", above=2)
            session.verbose.dump(data)
        directory = Directory(
            data=data,
            length=len(data),
            name=info.sub_directory.get("DirName", ""),
            parent="PDF",
            may_repeat=True,
        )
        if not process_directory(session, directory, tag_table(info.sub_directory["TagTable"])):
            session.warn(f"Error processing {info.name} information")

    def _read_image(self, table: TagTable, info: TagInfo, dictionary: PdfDictionary) -> None:
        session = self._session
        for entry in table.tags("Filter"):
            session.end_lists(entry)
        last = dictionary.entries.get("Filter")
        if isinstance(last, list):
            last = last[-1] if last else None
        kind = "(unsupported)"
        if last in (b"/DCTDecode", b"/JPXDecode"):
            if not self._objects.decode_stream(dictionary):
                return
            data = dictionary.stream or b""
            session.found(info, ScalarReferenceValue(data.decode("latin-1")))
            if self._read_inner(session, data):
                return
            kind = "(unknown)"
        session.add_extra_tag("FileType", kind)


def _keep(capture: PdfCapture, table: str, dictionary: PdfDictionary, kind: str) -> None:
    """Keep the newest dictionaries, which are read first."""
    match table, kind:
        case "Main", "Main":
            capture.main = capture.main or dictionary
        case "Main", "Prev":
            capture.previous = capture.previous or dictionary
        case "Info", _:
            capture.info = capture.info or dictionary
        case "Root", _:
            capture.root = capture.root or dictionary


def new_pdf_tag(table: TagTable, key: str) -> TagInfo:
    """Source: sub NewPDFTag."""
    name = re.sub(r"(?i)#([0-9a-f]{2})", lambda code: chr(int(code[1], 16)), key)
    name = re.sub(r"[^-A-Za-z0-9_]+", "_", name)
    name = re.sub(r"(^|_)([a-z])", lambda found: found[2].upper(), name)
    if len(name) < 2 or not name[0].isalpha():
        name = f"Tag{name}"
    info = new_tag_info(table, key, name)
    table.add(info)
    return info
