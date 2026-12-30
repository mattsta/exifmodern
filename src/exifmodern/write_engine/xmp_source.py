"""Take the properties out of XMP that is to be written again.

Source: lib/Image/ExifTool/WriteXMP.pl, sub CaptureXMP, and XMP.pm, subs ProcessXMP and
ParseXMPElement when they are used for writing.
"""

from __future__ import annotations

lazy import re
lazy import struct
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.tables import tag_table
lazy from exifmodern.table_engine.values import FileData
lazy from exifmodern.table_engine.xmp import (
    IGNORED_NAMESPACES,
    IGNORED_PROPERTIES,
    RDF_DESCRIPTION,
    Attributes,
    XmlReader,
    attribute_name,
    prefix_by_uri,
    tag_id_of,
    wide_encoding_of_packet,
)
lazy from exifmodern.write_engine.writer import OldDirectory, Writer

_XMP_TABLE = "Image::ExifTool::XMP::Main"
_BEGIN = b"<?xpacket begin="
_META = re.compile(rb"<x(mp)?:x[ma]pmeta")
_PACKET_OR_META = re.compile(rb"\s*(<\?xpacket begin=|<x(mp)?:x[ma]pmeta)")
_DOUBLE_ENCODED = re.compile(
    rb"((?:\0\0)?\xfe\xff|\xff\xfe(?:\0\0)?|\xef\xbb\xbf)\0*<\0*\?\0*x\0*p\0*a\0*c\0*k\0*e\0*t"
)
_WIDE_XML = re.compile(
    rb"((?:\0\0)?\xfe\xff|\xff\xfe(?:\0\0)?|\xef\xbb\xbf)\0*<\0*\?\0*x\0*m\0*l\0* "
)
_FILE_START = re.compile(
    rb"(\xfe\xff|\xff\xfe|\xef\xbb\xbf)?(<\?xml|<rdf:RDF|<x(?:mp)?:x[ma]pmeta|<svg\b)"
)
_DOUBLE_ENCODED_FILE = re.compile(rb"(\xfe\xff|\xff\xfe|\xef\xbb\xbf)<\?xpacket begin=")
_LEADING_COMMENT = re.compile(rb"\s*<!--.*?-->\s+", re.DOTALL)
_ENOUGH, _LONGEST_COMMENT, _READ_SIZE = 128, 10000, 256
_UTF8_MARK = b"\xef\xbb\xbf"
# by the letter that Perl has for the format of the numbers: their size and byte order
_WIDTHS = {"n": (2, ">H"), "v": (2, "<H"), "N": (4, ">I"), "V": (4, "<I")}
_WIDTH_OF_ENCODING = {"utf-16-be": "n", "utf-16-le": "v", "utf-32-be": "N", "utf-32-le": "V"}
_LARGEST_CHARACTER = 0x10FFFF

_CONTAINER = re.compile(r"rdf:(Bag|Seq|Alt)")
_IS_META = re.compile(r"x:x[ma]pmeta")
_IS_DESCRIPTION = re.compile(r"rdf:Description( |$)")
_COMMENT = re.compile(r"<!--.*?-->")
_SPACE = " \t\r\n\f\v"
# attributes that stay where they are, or that are written in a place of their own
_KEPT_ATTRIBUTES = frozenset(
    [
        "rdf:about",
        "x:xmptk",
        "x:xaptk",
        "rdf:parseType",
        "rdf:nodeID",
        "et:toolkit",
        "rdf:xmlns",
        "lastUpdate",
    ]
)
_WRITER_NAMESPACES = frozenset({"x", "iX"})


@dataclass(slots=True)
class Property:
    """A property as the text has it: characters that XML reserves are escaped."""

    value: str
    attributes: Attributes = field(default_factory=dict)


# by their paths, such as "dc:subject/rdf:Bag/rdf:li 10". The number in front of an index is that
# of its digits, so that the paths can be sorted as text.
type Properties = dict[str, Property]


@dataclass(slots=True)
class XmpSource:
    """What old XMP has. Without any, new XMP begins with this."""

    text: str = ""
    properties: Properties = field(default_factory=dict)
    # URIs by the prefixes in use
    namespaces: dict[str, str] = field(default_factory=dict)
    # None if nothing says what the XMP is about
    about: str | None = None
    is_xml: bool = False
    has_packet: bool = True
    # of a file that is no packet
    has_mark: bool = False
    has_meta: bool = True
    # why it cannot be written without a loss
    problem: str = ""


class XmpError(Exception):
    """Old XMP cannot be read, or not without a loss that the user has not agreed to.

    The writer has the message, if there is one.
    """


class _XmpTaker(XmlReader):
    """Collects the properties with their attributes, instead of making tags of them."""

    def __init__(self, writer: Writer, source: XmpSource) -> None:
        super().__init__(writer.session, tag_table(_XMP_TABLE))
        self._writer = writer
        self._source = source
        # an attribute of the last element that is lost if there are other elements in it
        self._lost_attribute = ""

    def _found_broken(self, problem: str) -> None:
        """What comes after an error would be lost, so nothing is written."""
        self._writer.error(problem)

    def _too_deep(self) -> int:
        self._source.problem = "XMP is nested too deeply"
        return 0

    def _stops_at_long_list(self) -> bool:
        tag, prefix = tag_id_of(self._properties)
        text = f"Excessive number of items for {prefix}:{tag}. Processing may be slow"
        self._session.warn(text, 1)
        return False

    def _read_shorthand(
        self, name: str, names: list[str], attributes: Attributes, node: str | None
    ) -> bool:
        found, self._lost_attribute = False, ""
        for attribute in names:
            value = attributes.get(attribute)
            if value is None:
                continue
            prefix, full = attribute_name(name, attribute)
            if full == "rdf:about":
                self._note_about(value)
            if prefix == "xmlns":
                if prefix_by_uri().get(value) not in _WRITER_NAMESPACES:
                    self._source.namespaces.setdefault(full.partition(":")[2], value)
                del attributes[attribute]
                continue
            if full in _KEPT_ATTRIBUTES:
                continue
            if prefix in IGNORED_NAMESPACES or full in IGNORED_PROPERTIES:
                self._lost_attribute = full
                continue
            del attributes[attribute]
            self._properties.append(full)
            if node is None:
                self._found_property(value, {})
            else:
                self._save_blank_node(value, {})
            self._properties.pop()
            found = True
        return found

    def _note_about(self, value: str) -> None:
        source = self._source
        if source.about in {None, "", "0"}:
            source.about = value
        elif source.about != value:
            problem = "Different 'rdf:about' attributes not handled"
            # it is one error for all parts of extended XMP
            if f"[minor] {problem}" not in self._writer.errors:
                self._writer.error(problem, 1)

    def _read_content(
        self,
        name: str,
        attributes: Attributes,
        attribute_text: str,
        span: tuple[int, int],
        node: str | None,
        depth: int,
        *,
        given: str | None,
        has_comment: bool,
        is_first: bool,
        has_shorthand: bool,
    ) -> int:
        lost, (start, end) = self._lost_attribute, span
        if self._read_elements(start, end, node, depth + 1):
            if lost:
                self._source.problem = f"Can't handle XMP attribute '{lost}'"
        elif not has_shorthand or start != end:
            value = self._text[start:end]
            if name == RDF_DESCRIPTION:
                value = _COMMENT.sub("", value).strip(_SPACE)
            if node is None:
                self._found_property(value, attributes)
            else:
                self._save_blank_node(value, attributes)
        return 1

    def _found_property(self, value: str, attributes: Attributes) -> None:
        """Source: sub CaptureXMP."""
        properties, source = self._properties, self._source
        if len(properties) < 3:
            return
        if properties[0] == "rdf:RDF" and _IS_DESCRIPTION.search(properties[1]):
            source.has_meta = False
            # it stays there for the properties that follow
            properties.insert(0, "x:xmpmeta")
        elif not (
            _IS_META.fullmatch(properties[0])
            and properties[1] == "rdf:RDF"
            and _IS_DESCRIPTION.search(properties[2])
        ):
            source.problem = f"Improperly enclosed XMP property: {'/'.join(properties)}"
            return
        if len(properties) < 4:
            # just the description
            return
        if _CONTAINER.fullmatch(properties[-1]):
            self._session.warn(f"Ignored empty {properties[-1]} list for {properties[-2]}", 1)
            return
        path = "/".join(properties[3:])
        if path in source.properties:
            source.problem = f"Duplicate XMP property: {path}"
        else:
            source.properties[path] = Property(value, attributes)


# --- encodings -------------------------------------------------------------------------------


@dataclass(slots=True)
class _Form:
    """How the data of a packet or of a file begin."""

    data: bytes
    is_file: bool = False
    is_xml: bool = False
    is_rdf: bool = False
    has_mark: bool = False
    # a byte order mark before a packet that seems to be encoded twice
    double: bytes = b""
    # a letter for the size and byte order of characters that are no UTF-8
    width: str = ""
    # of a file that is not XMP
    file_type: str = ""


def _form_of_block(data: bytes) -> _Form:
    form = _Form(data)
    if found := _DOUBLE_ENCODED.match(data):
        form.double = found[1]
    elif found := _WIDE_XML.match(data):
        form.width = "n" if b"\xfe\xff" in found[1] else "v"
        if b"\0\0" in found[1]:
            form.width = form.width.upper()
        form.is_xml = True
    return form


def _start_without_comments(data: FileData) -> bytes | None:
    """Return the start of a file without null characters, or ``None`` for a long comment."""
    position = _READ_SIZE
    text = data[0:position].replace(b"\0", b"")
    while re.match(rb"\s*<!--", text):
        if comment := _LEADING_COMMENT.match(text):
            text = text[comment.end() :]
            if len(text) > _ENOUGH:
                continue
        elif len(text) > _LONGEST_COMMENT:
            return None
        more = data[position : position + _READ_SIZE]
        if not more:
            break
        position += _READ_SIZE
        text += more.replace(b"\0", b"")
    return text


def _form_of_file(writer: Writer, data: FileData) -> _Form | None:
    """Tell what a file is, or return ``None`` if it is not one that can be written."""
    text = _start_without_comments(data)
    if text is None:
        return None
    form = _Form(b"", is_file=True)
    if not _PACKET_OR_META.match(text):
        if found := _FILE_START.match(text):
            mark = found[1] or b""
            form.has_mark = bool(mark)
            form.width = {b"\xfe\xff": "n", b"\xff\xfe": "v"}.get(mark, "")
            kind = {b"<rdf:RDF": "RDF", b"<svg": "SVG", b"<?xml": "XML"}.get(found[2], "")
            if kind == "SVG" and form.width:
                return None
            form.is_xml = kind in {"SVG", "XML"}
            if kind == "XML":
                other = _kind_of_xml(text, form)
                if other is None:
                    return None
                kind = other
                form.file_type = "" if kind in {"RDF", "XMP"} else kind
            form.is_rdf = kind == "RDF"
            if kind in {"INX", "SVG"}:
                what = "SVG images" if kind == "SVG" else "INX files"
                writer.error(f"ExifTool does not yet support writing of {what}")
                return None
        elif found := _DOUBLE_ENCODED_FILE.match(text):
            form.double, form.has_mark = found[1], True
        else:
            return None
        start = data[0:4]
        if start.startswith(b"\0\0"):
            form.width = "N"
        elif start[2:4] == b"\0\0":
            form.width = "V"
        elif not form.width:
            form.width = "n" if start[:1] == b"\0" else "v" if start[1:2] == b"\0" else ""
    form.data = data[0 : len(data)]
    return form


def _kind_of_xml(text: bytes, form: _Form) -> str | None:
    """Return what is in a file that begins as XML does, or ``None`` if it cannot be XMP."""
    if not form.width and re.match(rb"[^\n\r]*[\n\r]+<\?aid ", text):
        return "INX"
    if _META.search(text):
        return "XMP"
    if doctype := re.search(rb"<!DOCTYPE\s+(\w+)", text):
        kinds = {b"svg": "SVG", b"plist": "PLIST", b"REDXIF": "RMD", b"fcpxml": "XML"}
        return kinds.get(doctype[1])
    if re.search(rb"<svg[\s>]", text):
        return "SVG"
    return "RDF" if b"<rdf:RDF" in text else "XML"


def _numbers(data: bytes, width: str) -> tuple[int, ...]:
    size, form = _WIDTHS[width]
    return tuple(number for (number,) in struct.iter_unpack(form, data[: len(data) // size * size]))


def _without_second_encoding(writer: Writer, form: _Form) -> bytes:
    """Undo the first encoding of data that was encoded twice, if it was."""
    rest = form.data[len(form.double) :]
    try:
        if form.double == _UTF8_MARK:
            decoded = rest.decode("utf-8").encode("latin-1")
        else:
            width = "n" if form.double.endswith(b"\xfe\xff") else "v"
            width = width if len(form.double) == 2 else width.upper()
            decoded = bytes(_numbers(rest, width))
    except ValueError:
        if not form.is_file:
            writer.warn("Superfluous BOM at start of XMP")
        return rest
    writer.warn("XMP is double UTF-encoded")
    return decoded


def _decoded(writer: Writer, form: _Form, source: XmpSource) -> str:
    """Return the text in UTF-8, with a character for each byte, and note what encloses it."""
    data = _without_second_encoding(writer, form) if form.double else form.data
    width = form.width
    source.is_xml = form.is_xml
    source.has_packet = data.startswith(_BEGIN) and not (form.is_xml or form.is_rdf)
    if not source.has_packet and not (form.is_xml or form.is_rdf or _META.search(data)):
        source.has_packet = True
        width = _WIDTH_OF_ENCODING.get(wide_encoding_of_packet(data, writer.warn), "")
    source.has_mark = form.has_mark
    if width:
        characters = (
            chr(number) if number <= _LARGEST_CHARACTER else "\ufffd"
            for number in _numbers(data, width)
        )
        # halves of a pair stay what they are, as in Perl
        data = "".join(characters).encode("utf-8", "surrogatepass")
    return data.decode("latin-1")


# --- reading ---------------------------------------------------------------------------------


def source_from_block(writer: Writer, directory: OldDirectory) -> XmpSource:
    """Read XMP inside a file, or raise ``XmpError``."""
    source = XmpSource()
    source.text = _decoded(writer, _form_of_block(directory.old_data), source)
    is_read = bool(_XmpTaker(writer, source).read(source.text))
    if not is_read and directory.name == "XMP":
        if re.fullmatch(r" *\0*", source.text):
            writer.warn("Invalid XMP")
        else:
            writer.warn("Empty XMP", 1)
            is_read = True
    if (not is_read or source.problem) and writer.warn(
        source.problem or "Error parsing XMP", 2 if is_read else 0
    ):
        raise XmpError
    return source


def _tell_type(writer: Writer, file_type: str) -> None:
    session = writer.session
    mime_type = "application/xml" if file_type == "RMD" else ""
    set_file_type(session, session.text("FILE_EXT"), file_type, mime_type)
    for name in ("FileType", "FileTypeExtension", "MIMEType"):
        writer.say(0, f"  {name} = {perl_string(session.tags[name].raw)}")


def source_from_file(writer: Writer, data: FileData) -> XmpSource:
    """Read a file of XMP or RDF, or raise ``XmpError``. An empty one is fine."""
    if not len(data):
        return XmpSource()
    form = _form_of_file(writer, data)
    if form is None:
        raise XmpError
    _tell_type(writer, form.file_type)
    source = XmpSource()
    source.text = _decoded(writer, form, source)
    is_read = bool(_XmpTaker(writer, source).read(source.text))
    if source.problem:
        if writer.error(source.problem, int(is_read)):
            raise XmpError
    elif not is_read:
        raise XmpError
    return source
