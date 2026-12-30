"""Read ZIP archives, and the documents that are archives: Office, OpenDocument, iWork, EIP.

Source: ../exiftool/lib/Image/ExifTool/ZIP.pm, OOXML.pm, iWork.pm and CaptureOne.pm.
"""

from __future__ import annotations

lazy import re
lazy import struct
lazy from collections.abc import Callable
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
    VmScalar,
    VmValue,
)
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.binary_data import process_binary_data
lazy from exifmodern.table_engine.capture_one import (
    SETTINGS_TABLE,
    adjust_setting,
    store_setting,
)
lazy from exifmodern.table_engine.directories import Directory, handle_tag
lazy from exifmodern.table_engine.file_types import (
    mime_type_of,
    override_file_type,
    set_file_type,
)
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import (
    TagInfo,
    TagTable,
    modules_loaded_with,
    new_tag_info,
    tag_name,
    tag_table,
)
lazy from exifmodern.table_engine.values import FileData
lazy from exifmodern.table_engine.xmp import (
    Attributes,
    FoundProperty,
    XmlReader,
    convert_date,
    decode_packet,
    unescape,
)
lazy from exifmodern.table_engine.zip_archive import Archive, Member, Problem, ZipError

_PREFIX = "Image::ExifTool::"
_PROBLEMS = {
    Problem.OTHER: "Error 2",
    Problem.BAD_FORMAT: "Format error",
    Problem.CANNOT_READ: "IO error",
}
_LOCAL_HEADER_SIZE = 30
_OPEN_DOCUMENT = "application/vnd.oasis.opendocument."
_OPEN_DOCUMENT_TYPES = {
    f"{_OPEN_DOCUMENT}database": "ODB",
    f"{_OPEN_DOCUMENT}chart": "ODC",
    f"{_OPEN_DOCUMENT}formula": "ODF",
    f"{_OPEN_DOCUMENT}graphics": "ODG",
    f"{_OPEN_DOCUMENT}image": "ODI",
    f"{_OPEN_DOCUMENT}presentation": "ODP",
    f"{_OPEN_DOCUMENT}spreadsheet": "ODS",
    f"{_OPEN_DOCUMENT}text": "ODT",
    "application/vnd.adobe.indesign-idml-package": "IDML",
    "application/epub+zip": "EPUB",
}
_OFFICE_TYPES = tuple(
    [
        "DOCX",
        "DOCM",
        "DOTX",
        "DOTM",
        "POTX",
        "POTM",
        "PPAX",
        "PPAM",
        "PPSX",
        "PPSM",
        "PPTX",
        "PPTM",
        "THMX",
        "XLAM",
        "XLSX",
        "XLSM",
        "XLSB",
        "XLTX",
        "XLTM",
        "VSDX",
    ]
)
_IWORK_TYPES = {
    "NUMBERS": "application/x-iwork-numbers-sffnumbers",
    "PAGES": "application/x-iwork-pages-sffpages",
    "KEY": "application/x-iWork-keynote-sffkey",
    "KTH": "application/x-iWork-keynote-sffkth",
    "NMBTEMPLATE": "application/x-iwork-numbers-sfftemplate",
}
_IWORK_ELEMENTS = {"ls:document": "NUMBERS", "sl:document": "PAGES", "key:presentation": "KEY"}
_IWORK_MEMBERS = {"Index/Slide.iwa": "KEY", "Index/Tables/DataList.iwa": "NUMBERS"}
_IMAGE_MEMBERS = {
    "previews/preview.png": "PreviewPNG",
    "preview.jpg": "PreviewImage",
    "preview-web.jpg": "OtherImage",
    "preview-micro.jpg": "ThumbnailImage",
    "QuickLook/Thumbnail.jpg": "ThumbnailImage",
    "QuickLook/Preview.pdf": "PreviewPDF",
}
_SKETCH_MEMBER = "meta.json"
_CONTENT_TYPE_RES = (
    re.compile(
        rb"\sPartName\s*=\s*['\"](?:/ppt/presentation.xml|/word/document.xml|/xl/workbook.xml)['\"]"
        rb"[^>]*\sContentType\s*=\s*(['\"])([^\"']+)\.main(\+xml)?\1"
    ),
    re.compile(
        rb"<Override[^>]*\sPartName[^<]+\sContentType\s*=\s*(['\"])([^\"']+)\.main(\+xml)?\1"
    ),
    re.compile(rb"ContentType\s*=\s*(['\"])([^\"']+)\.main(\+xml)?\1"),
)
_IWORK_INDEX = (
    r"(?i)^(index\.(xml|apxl)|QuickLook/Thumbnail\.jpg|"
    r"[^/]+\.(pages|numbers|key)/Index.(zip|xml|apxl))$"
)
_IWORK_CONTENT_RE = re.compile(
    r"(index\.(xml|apxl)|QuickLook/Thumbnail\.jpg|[^/]+/preview(-micro|-web)?.jpg)", re.IGNORECASE
)
_XML_START = b'<?xml version="1.0"?>'
_MANIFEST_PATH_RE = re.compile(r"<(RawPath|SettingsPath)>(.*?)</\1>", re.DOTALL)
_EIP_CONTENT_RE = re.compile(r"([^/]+\.(iiq|jpe?g|tiff?)|CaptureOne/.*\.cos)", re.IGNORECASE)

# reads a file inside this one, as a document of its own
type EmbeddedReader = Callable[[Session, bytes], None]


@dataclass(slots=True)
class _Reader:
    """Reads the files of an archive that ExifTool looks at."""

    session: Session
    archive: Archive
    # reads images in the archive
    read_embedded: EmbeddedReader

    def say(self, text: str, above: int = 0) -> None:
        if self.session.verbose is not None:
            self.session.verbose.say(text, above)

    def find(self, name: str) -> Member | None:
        """Source: sub ExtractFile."""
        self.say(f"  (Extracting '{name}' from zip archive)", above=1)
        return self.archive.named(name)

    def contents(self, member: Member | None) -> bytes | None:
        """Return what is in a file, or ``None`` if there is none that can be read."""
        try:
            return None if member is None else self.archive.contents(member)
        except ZipError:
            return None

    def contents_or_warn(self, member: Member) -> bytes | None:
        if (data := self.contents(member)) is None:
            self.session.warn(f"Error extracting {member.name}")
        return data

    def start_document(self, number: int, member: Member, *, is_told: bool = True) -> None:
        """Store the tags of a file, in a document of their own. Source: sub HandleMember."""
        if is_told:
            self.say(f"File: {member.name}")
        self.session.fields["DOC_NUM"] = str(number)
        table = tag_table(f"{_PREFIX}ZIP::Main")
        values: dict[str, VmScalar] = {
            "2": member.version,
            "3": member.flags,
            "4": member.method,
            "5": member.date,
            "7": member.crc,
            "9": member.packed_size,
            "11": member.size,
            "15": member.name,
        }
        if member.comment:
            values["_com"] = member.comment.decode("latin-1")
        for tag, value in values.items():
            handle_tag(self.session, table, tag, value)


def read_zip(
    session: Session, file: FileData, extension: str, read_embedded: EmbeddedReader
) -> bool:
    """Source: sub ProcessZIP."""
    if file[0:4] != b"PK\3\4" or len(file) < _LOCAL_HEADER_SIZE:
        return False
    if session.verbose is not None:
        session.verbose.say("  --- using Archive::Zip ---", above=1)
    try:
        archive = Archive(file)
    except ZipError as error:
        session.warn(f"{_PROBLEMS[error.problem]} reading ZIP file")
        _read_local_headers(session, file, extension)
        return True
    _read_archive(_Reader(session, archive, read_embedded), extension)
    session.fields.pop("DOC_NUM", None)
    return True


def _read_archive(reader: _Reader, extension: str) -> None:
    archive = reader.archive
    if archive.comment:
        reader.session.add_extra_tag("Comment", archive.comment.decode("latin-1"))
    contents = reader.contents(reader.find("[Content_Types].xml")) or b""
    matches = (pattern.search(contents) for pattern in _CONTENT_TYPE_RES)
    mime_type = next((match[2].decode("latin-1") for match in matches if match), "")
    if mime_type or archive.matching(r"^docProps/.*\.(xml|XML)$"):
        _read_office(reader, extension, mime_type)
    elif archive.matching(r"^CaptureOne/.*\.(cos|COS)$"):
        _read_eip(reader, extension)
    elif archive.matching(_IWORK_INDEX):
        _read_iwork(reader, extension)
    elif not _read_open_document(reader, extension):
        _list_members(reader, extension)


def _read_xml(
    session: Session, data: bytes, table: TagTable, reader: XmlReader, *, skipped: int = 0
) -> None:
    """Read XML with a table. What is ``skipped`` before it counts for the size that is shown."""
    session.modules |= modules_loaded_with(table.name)
    with session.directory("XML"):
        text = decode_packet(session, data, table, skipped=skipped)
        reader.read(text)


def _tell_property(session: Session, properties: list[str]) -> None:
    if session.verbose is not None:
        session.verbose.say(f"  | - Tag '{'/'.join(properties)}'", above=1)


# --- Office -----------------------------------------------------------------------------------


def _read_office(reader: _Reader, extension: str, mime_type: str) -> None:
    """Source: OOXML.pm, sub ProcessDOCX."""
    session = reader.session
    by_mime = {mime_type_of(kind): kind for kind in _OFFICE_TYPES}
    file_type = by_mime.get(mime_type or mime_type_of("DOCX"), "")
    if file_type == "PPTX" and extension == "THMX":
        file_type = "THMX"
    elif not file_type:
        reader.say(f"Unrecognized MIME type: {mime_type}")
        file_type = extension if extension in _OFFICE_TYPES else "DOCX"
    set_file_type(session, extension, file_type)
    table = tag_table(f"{_PREFIX}OOXML::Main")
    # attributes wait for a property, which can be in the next file
    found = _OfficeProperties()
    for number, member in enumerate(reader.archive.members, 1):
        reader.start_document(number, member)
        match = re.match(
            r"docProps/(.*\.xml|(thumbnail\.(jpe?g|wmf)))$", member.name, re.IGNORECASE
        )
        if match is None:
            continue
        data = reader.contents_or_warn(member)
        if data is None:
            continue
        if match[2]:
            name = "PreviewWMF" if match[3].lower() == "wmf" else "PreviewImage"
            session.add_extra_tag(name, ScalarReferenceValue(data.decode("latin-1")))
            continue
        declaration = re.search(rb"<\?xml\s+.*?\?>", data)
        start = declaration.end() if declaration else 0
        parser = XmlReader(session, table, found=found.store)
        _read_xml(session, data[start:], table, parser, skipped=start)


@dataclass(slots=True)
class _OfficeProperties:
    """Stores the properties of an Office document. Source: OOXML.pm, sub FoundTag."""

    # attributes of a property, whose value comes after them
    queued: dict[str, str] = field(default_factory=dict)
    vector: list[VmScalar] = field(default_factory=list)
    vector_size: int = 0

    def store(
        self,
        session: Session,
        table: TagTable,
        properties: list[str],
        text: str,
        _attributes: Attributes,
    ) -> bool:
        if not properties:
            return False
        _tell_property(session, properties)
        last = properties[-1]
        text = re.sub(
            r"_x([0-9a-fA-F]{4})_",
            lambda match: chr(int(match[1], 16)).encode("utf-8", "surrogatepass").decode("latin-1"),
            unescape(text),
        )
        if last in {"fmtid", "pid", "name"}:
            self.queued[last] = text
            return False
        tag, space = _office_tag(properties)
        value: VmValue = text
        info: TagInfo | None = None
        if not tag:
            title = re.sub(
                r"(^| )([a-z])",
                lambda match: match[1] + match[2].upper(),
                self.queued.get("name", ""),
            )
            tag = re.sub(r"[^-\w]", "", title, flags=re.ASCII)
            if not tag:
                return False
            is_date = last == "vt:filetime"
            info = _known(table, tag) or _add(session, table, tag, is_date=is_date, mark="| ")
            info.properties.setdefault("Description", title)
        elif tag == "xmlns":
            return False
        elif space_table := _xmp_table(space):
            table = space_table
        elif len(properties) > 2 and "vt:vector" in properties:
            if last == "vt:size":
                self.vector_size, self.vector = int(text) if text.isdigit() else 0, []
                return False
            if last == "vt:baseType":
                return False
            if self.vector_size:
                self.vector_size -= 1
                if self.vector_size:
                    self.vector.append(text)
                    return False
                value = [*self.vector, text] if self.vector else text
        info = info or _known(table, tag) or _add(session, table, tag)
        if isinstance(value, str) and "date" in {info.text("Format"), info.text("Writable")}:
            value = convert_date(value)
        handle_tag(session, table, tag, value, info=info)
        self.queued, self.vector_size = {}, 0
        return True


def _office_tag(properties: list[str]) -> tuple[str, str]:
    """Return the ID of a tag, and its namespace. Source: OOXML.pm, sub GetTagID."""
    tag = space = ""
    for item in properties:
        prefix, name = item.split(":", 1) if ":" in item else ("", item)
        if prefix == "vt":
            continue
        if tag:
            tag += upper_first(name)
        elif item not in {"Properties", "cp:coreProperties", "property"}:
            tag, space = name, space or prefix
    return tag, space


def _xmp_table(space: str) -> TagTable | None:
    for info in tag_table(f"{_PREFIX}XMP::Main").tags(space)[:1] if space else []:
        if info.sub_directory is not None and (name := info.sub_directory.get("TagTable")):
            return tag_table(name)
    return None


def _known(table: TagTable, tag: str) -> TagInfo | None:
    return next(iter(table.tags(tag)), None)


def _add(
    session: Session, table: TagTable, tag: str, *, is_date: bool = False, mark: str = ""
) -> TagInfo:
    if session.verbose is not None:
        session.verbose.say(f"  {mark}[adding {tag}]")
    conversion = "$self->ConvertDateTime($val)" if is_date else None
    info = new_tag_info(table, tag, tag_name(tag), print_conv=conversion)
    if is_date:
        info.properties |= {"Groups": {"2": "Time"}, "Format": "date"}
    table.add(info)
    return info


# --- iWork ------------------------------------------------------------------------------------


def _read_iwork(reader: _Reader, extension: str) -> None:
    """Source: iWork.pm, sub Process_iWork."""
    session, archive = reader.session, reader.archive
    file_type = extension if extension in _IWORK_TYPES else ""
    if not file_type:
        if indexes := archive.matching(r"^index\.(xml|apxl)$"):
            index = reader.contents(indexes[0]) or b""
            element = re.match(rb"\s*<\?xml version=[^<]+<(\w+:\w+)", index, re.DOTALL)
            name = element[1].decode() if element else ""
            file_type = _IWORK_ELEMENTS.get(name, "")
        elif packages := archive.matching(r"(?i)^.*\.(pages|numbers|key)/Index.*"):
            match = re.search(r"\.(pages|numbers|key)", packages[0].name, re.IGNORECASE)
            file_type = match[1].upper() if match else ""
    set_file_type(session, extension, file_type or "ZIP", _IWORK_TYPES.get(file_type, ""))
    table = tag_table(f"{_PREFIX}iWork::Main")
    for number, member in enumerate(archive.members, 1):
        reader.start_document(number, member)
        if not _IWORK_CONTENT_RE.fullmatch(member.name):
            continue
        data = reader.contents_or_warn(member)
        if data is None:
            continue
        if member.name.endswith(".jpg"):
            kind = re.search(r"preview-(\w+)", member.name, re.ASCII)
            name = "Preview" if kind is None else "Other" if kind[1] == "web" else "Thumbnail"
            session.add_extra_tag(f"{name}Image", ScalarReferenceValue(data.decode("latin-1")))
            continue
        if (start := re.search(rb"<(\w+):metadata>", data)) is None:
            continue
        end = data.find(ending := b"</%s:metadata>" % start[1], start.end())
        if end >= 0:
            metadata = _XML_START + data[start.end() : end + len(ending)]
            _read_xml(session, metadata, table, XmlReader(session, table, found=_store_iwork))


def _store_iwork(
    session: Session, table: TagTable, properties: list[str], text: str, _attributes: Attributes
) -> bool:
    if not properties:
        return False
    _tell_property(session, properties)
    if re.fullmatch(r"\w+:ID", properties[-1], re.ASCII):
        return False
    tag = properties[0].partition(":")[2] or properties[0]
    info = _known(table, tag) or _add(session, table, tag)
    handle_tag(session, table, tag, unescape(text), info=info)
    return True


# --- Capture One ------------------------------------------------------------------------------


def _read_eip(reader: _Reader, extension: str) -> None:
    """Source: CaptureOne.pm, sub ProcessEIP."""
    session, archive = reader.session, reader.archive
    set_file_type(session, extension, "EIP")
    # the manifest with the highest number tells which files belong to the image
    wanted: set[str] = set()
    if manifests := archive.matching(r"^manifest\d*.xml$"):
        newest = max(reversed(manifests), key=lambda member: member.name)
        manifest = (reader.contents(newest) or b"").decode("latin-1")
        paths = [match[2] for match in _MANIFEST_PATH_RE.finditer(manifest)]
        wanted = {
            path for path in paths if re.search(r"\.(cos|iiq|jpe?g|tiff?)$", path, re.IGNORECASE)
        }
        if all(path.lower().endswith(".cos") for path in wanted):
            wanted = set()
    table = tag_table(SETTINGS_TABLE)
    for number, member in enumerate(archive.members, 1):
        reader.start_document(number, member)
        name = member.name
        if name not in wanted if wanted else not _EIP_CONTENT_RE.fullmatch(name):
            continue
        data = reader.contents_or_warn(member)
        if data is None:
            continue
        if name.lower().endswith(".cos"):
            found: FoundProperty = store_setting
            parser = XmlReader(session, table, found=found, adjust=adjust_setting)
            _read_xml(session, data, table, parser)
        else:
            if session.page is not None:
                session.page.error = "Sorry, can't dump images embedded in ZIP files"
            reader.read_embedded(session, data)


# --- OpenDocument, and other archives ---------------------------------------------------------


def _read_open_document(reader: _Reader, extension: str) -> bool:
    """Read an OpenDocument, IDML or EPUB file, whose member "mimetype" tells what it is."""
    session = reader.session
    declared = re.search(rb"[\x21-\xfe]+", reader.contents(reader.find("mimetype")) or b"")
    if declared is None:
        return False
    mime_type = declared[0].lower().decode("latin-1")
    file_type = _OPEN_DOCUMENT_TYPES.get(mime_type, "")
    set_file_type(session, extension, file_type or "ZIP", mime_type)
    if not file_type:
        session.warn(f"Unrecognized MIMEType {mime_type}")
    metadata = reader.find("meta.xml") or reader.find("META-INF/metadata.xml")
    if (data := reader.contents(metadata)) is not None:
        _read_open_metadata(session, data, tag_table(f"{_PREFIX}XMP::Main"))
    if metadata is None or mime_type == "application/epub+zip":
        metadata = _read_book(reader) or metadata
    if not file_type and metadata is None:
        return False
    for name, tag in (("jpg", "PreviewImage"), ("png", "PreviewPNG")):
        image = reader.contents(reader.find(f"Thumbnails/thumbnail.{name}"))
        if image is not None:
            session.add_extra_tag(tag, image.decode("latin-1"))
    return True


def _read_open_metadata(
    session: Session, data: bytes, table: TagTable, ignored: frozenset[str] = frozenset()
) -> None:
    """Read XML that may have parts of structures in unusual places, without a warning."""
    session.fields["NO_STRUCT_WARN"] = 1
    _read_xml(session, data, table, XmlReader(session, table, ignored=ignored))
    session.fields.pop("NO_STRUCT_WARN", None)


def _read_book(reader: _Reader) -> Member | None:
    """Read the package file of an EPUB, which its container names. Return it."""
    container = reader.contents(reader.find("META-INF/container.xml"))
    root = re.search(rb"<rootfile\s+[^>]*?\bfull-path=(['\"])(.*?)\1", container or b"", re.DOTALL)
    package = None if root is None else reader.archive.named(root[2].decode("latin-1"))
    data = reader.contents(package)
    if data is None:
        return package
    # the names of tags for dates tell which event they are for
    events = re.compile(rb'<dc:date opf:event="(\w+)">([^<]+)</dc:date>')
    names = {match[1].decode("latin-1") for match in events.finditer(data)}
    core = tag_table(f"{_PREFIX}XMP::dc")
    for name in sorted(names):
        if not core.tags(f"{name}Date"):
            _add_event(core, f"{name}Date")
    data = events.sub(rb"<dc:\1Date>\2</dc:\1Date>", data)
    table = tag_table(f"{_PREFIX}XMP::XML")
    _read_open_metadata(reader.session, data, table, frozenset({"package", "metadata"}))
    return package


def _add_event(table: TagTable, tag: str) -> None:
    info = new_tag_info(table, tag, tag_name(tag), print_conv="$self->ConvertDateTime($val)")
    info.properties |= {"Groups": {"2": "Time"}, "Writable": "date", "List": "Seq"}
    table.add(info)


def _list_members(reader: _Reader, extension: str) -> None:
    session = reader.session
    set_file_type(session, extension)
    iwork_type, members = "", reader.archive.members
    for number, member in enumerate(members, 1):
        reader.start_document(number, member, is_told=False)
        name = member.name
        if tag := _IMAGE_MEMBERS.get(name):
            if (data := reader.contents_or_warn(member)) is not None:
                session.add_extra_tag(tag, data.decode("latin-1"))
        elif name == _SKETCH_MEMBER:
            if (data := reader.contents_or_warn(member)) is not None:
                _read_sketch(reader, data)
        elif name == "Index/Document.iwa" and not iwork_type:
            iwork_type = extension if extension in _IWORK_TYPES else "PAGES"
        elif name in _IWORK_MEMBERS:
            iwork_type = _IWORK_MEMBERS[name]
    if iwork_type:
        override_file_type(session, iwork_type)
    session.fields.pop("DOC_NUM", None)
    _suggest_duplicates(session, len(members))


def _read_sketch(reader: _Reader, data: bytes) -> None:
    """Read what a design file says about itself."""
    reader.read_embedded(reader.session, data)
    program = reader.session.tags.get("App")
    if program is not None and "sketch" in perl_string(program.raw).lower():
        override_file_type(reader.session, "SKETCH")


def _suggest_duplicates(session: Session, count: int) -> None:
    if count > 1 and not session.option("Duplicates"):
        session.warn(f"Use the Duplicates option to extract tags for all {count} files", 1)


def _read_local_headers(session: Session, file: FileData, extension: str) -> None:
    """Read a damaged archive from its beginning."""
    if session.verbose is not None:
        session.verbose.say("  -- processing as binary data --", above=1)
    set_file_type(session, extension)
    session.byte_order = "II"
    table = tag_table(f"{_PREFIX}ZIP::Main")
    position = count = 0
    while (header := file[position : position + _LOCAL_HEADER_SIZE]).startswith(b"PK\3\4"):
        if len(header) < _LOCAL_HEADER_SIZE:
            break
        flags, size, name_size, extra_size = struct.unpack_from("<6xH10xI4xHH", header)
        data = file[position : position + _LOCAL_HEADER_SIZE + name_size + extra_size]
        if len(data) < _LOCAL_HEADER_SIZE + name_size + extra_size:
            break
        count += 1
        session.fields["DOC_NUM"] = str(count)
        directory = Directory(data=data, length=len(data), data_position=position, name="ZIP")
        with session.directory("ZIP"):
            process_binary_data(session, directory, table)
        if flags & 8:
            session.warn("Stream mode data encountered, file list may be incomplete")
            break
        position += len(data) + size
    session.fields.pop("DOC_NUM", None)
    _suggest_duplicates(session, count)
