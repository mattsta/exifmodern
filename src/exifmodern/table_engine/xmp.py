"""Read XMP, and other XML, with ExifTool's tables.

Source: ../exiftool/lib/Image/ExifTool/XMP.pm, subs ProcessXMP, ParseXMPElement, FoundXMP and
GetXMPTagID, and WriteXMP.pl, sub ProcessBlankInfo. This follows ExifTool's own scan of the
text, not an XML parser, because it also accepts XML that is not well formed. Text is a Perl
byte string of UTF-8.
"""

from __future__ import annotations

lazy import base64
lazy import binascii
lazy import re
lazy from collections.abc import Callable
lazy from dataclasses import field, replace
lazy from functools import cache

lazy from exifmodern.json_types import JsonObject
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
    VmValue,
)
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import (
    Directory,
    handle_tag,
    process_directory,
    sub_table,
)
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.structures import restore_structures
lazy from exifmodern.table_engine.tables import (
    Lookup,
    TagInfo,
    TagTable,
    new_tag_info,
    package_hash,
    tag_name,
    tag_table,
)
lazy from exifmodern.table_engine.validation import XmpCheck, start_xmp_check
lazy from exifmodern.table_engine.values import FileData, PathPart
lazy from exifmodern.table_engine.verbose import VerboseOutput

type Attributes = dict[str, str]
type FoundProperty = Callable[[Session, TagTable, list[str], str, Attributes], bool]
# changes the list of attribute names, and the attributes, of an element with a name and a
# content. Returns the name to use and the value, if that is not the content.
type AdjustElement = Callable[[str, list[str], Attributes, str], tuple[str, str | None]]

_PREFIX = "Image::ExifTool::XMP::"
_MAX_ITEMS = 1000
_MAX_DEPTH = 100
# a longer one of an unknown property is only printed on request
_LARGEST_TEXT = 65536
RDF_DESCRIPTION = "rdf:Description"
_BASE64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
# ExifTool decodes this many characters at a time
_BASE64_CHUNK = 60
# names that ExifTool gives namespaces, and the prefixes they stand for
_TABLE_PREFIXES = {
    "iptcCore": "Iptc4xmpCore",
    "iptcExt": "Iptc4xmpExt",
    "photomech": "photomechanic",
    "microsoft": "MicrosoftPhoto",
    "getty": "GettyImagesGIFT",
}
_PREFIX_RE = re.compile(r"[A-Z_a-z\x80-\xff][-.0-9A-Z_a-z\x80-\xff]*")
IGNORED_NAMESPACES = frozenset({"x", "rdf", "xmlns", "xml", "svg", "office"})
IGNORED_PROPERTIES = frozenset(
    f"et:{name}" for name in ("desc", "prt", "val", "id", "tagid", "toolkit", "table", "index")
)
# attributes with a tag of their own: table, tag ID and name
_ATTRIBUTE_TAGS = {
    "rdf:about": ("rdf", "about", "About"),
    "x:xmptk": ("x", "xmptk", "XMPToolkit"),
    "x:xaptk": ("x", "xmptk", "XMPToolkit"),
    "lastUpdate": ("XML", "lastUpdate", "LastUpdate"),
}
_ENTITIES = {"quot": 34, "amp": 38, "apos": 39, "lt": 60, "gt": 62}


_FLAGS = re.ASCII | re.DOTALL
_BLOCK_TABLE_RE = re.compile(r"::(Jpeg2000|QuickTime)::")
_PACKET_END_RE = re.compile(rb"<\?xpacket end=['\"][wr]['\"]\?>")
_ELEMENT_RE = re.compile(r"<([?/]?)([-\w:.\x80-\xff]+|!--)([^>]*)>|(<!\[CDATA\[)", _FLAGS)
_ATTRIBUTE_RE = re.compile(r"(\S+?)\s*=\s*(['\"])", _FLAGS)
# in very long attributes, ExifTool looks back for the name from each quote
_LONG_ATTRIBUTES, _LONGEST_NAME = 2000, 1000
_QUOTE_RE = re.compile(r"=\s*(['\"])", _FLAGS)
_SPACES = " \t\n\r\f\v"
_CDATA_RE = re.compile(r"<!\[CDATA\[(.*?)\]\]>", _FLAGS)
_COMMENT_RE = re.compile(r"<!--.*?-->", _FLAGS)
_ENTITY_RE = re.compile(r"&(#?\w+);", _FLAGS)
_LIST_ITEM_RE = re.compile(r"rdf:li \d+", _FLAGS)
_CONTAINER_RE = re.compile(r"rdf:(Bag|Seq|Alt)", _FLAGS)
_VALUE_ATTRIBUTE_RE = re.compile(r"\brdf:(?:value|resource)=(['\"])(.*?)\1", _FLAGS)
_ABOUT_ATTRIBUTE_RE = re.compile(r"\brdf:about=(['\"])(.*?)\1", _FLAGS)
_EXIFTOOL_URI_RE = re.compile(r"http://ns.exiftool.(?:ca|org)/(.*?)/(.*?)/", _FLAGS)
_NO_GROUP_RE = re.compile(r"[^-_0-9A-Za-z]")
_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}:\d{2})(:\d{2})?\s*(\S*)$", _FLAGS)
_RATIONAL_RE = re.compile(r"\+?(-?\d+)/(-?\d+)$", _FLAGS)
_BINARY_RE = re.compile(r"[\0-\x08\x0b0x\x0c\x0e-\x1f]")


@dataclass(slots=True)
class XmpState:
    """What all XMP in a file shares: entries for properties that the tables do not have."""

    made: dict[tuple[str, str], TagInfo] = field(default_factory=dict)
    # names of groups for namespace prefixes that are no names
    valid_prefixes: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class _BlankNode:
    """An RDF node with an ID instead of a place in the tree."""

    prefixes: set[str] = field(default_factory=set)
    # value, attributes and complete path, by the path after the node
    values: dict[str, tuple[str, Attributes, str]] = field(default_factory=dict)


@dataclass(slots=True)
class _Scope:
    """Namespaces in use while one packet is read."""

    # prefix in the text: prefix to use instead
    prefixes: dict[str, str] = field(default_factory=dict)
    uri_by_prefix: dict[str, str] = field(default_factory=dict)
    prefix_by_uri: dict[str, str] = field(default_factory=dict)


STANDARD_XMP_PATHS = {"JPEG": "JPEG-APP1-XMP", "TIFF": "TIFF-IFD0-XMP", "PSD": "PSD-XMP"}


def process_spherical(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read the description of a spherical video. Source: sub ProcessGSpherical.

    ExifTool always leaves out 16 bytes of the text, which only movies of QuickTime have before it.
    """
    session.add_block("SphericalVideoXML", bytes(directory.data[directory.start :]))
    return process_xmp(session, directory, table)


def process_xmp(
    session: Session,
    directory: Directory,
    table: TagTable,
    reader_type: type[XmlReader] | None = None,
) -> bool:
    """Source: sub ProcessXMP, for a packet inside another file."""
    # without a length, it is all the rest
    size = directory.length or len(directory.data) - directory.start
    end = directory.start + size
    data = directory.data[directory.start : end]
    needs_wrapper, is_whole = False, directory.name == "XMP"
    if is_whole and session.checks_places and not session.text("DOC_NUM"):
        place = STANDARD_XMP_PATHS.get(session.text("FILE_TYPE"))
        if place is not None and not session.is_in_place("XMP", {place}):
            if session.uses_mwg:
                return True
        elif not directory.is_extended:
            session.note_standard_block("XMP")
            needs_wrapper = place is not None
    data = without_extra_encoding(session, data)
    info = directory.tag_info
    block = info if info is not None and is_block_in_box(info) else None
    name = "XMP" if block is None else block.name
    if directory.name == name and session.extract_block(name, data, block):
        return True
    text = decode_packet(session, data, table)
    if needs_wrapper and is_without_wrapper(data):
        session.warn_if_validating("XMP is missing xpacket wrapper", 1)
    if table.name == "Image::ExifTool::XMP::Main":
        session.fields["FoundXMP"] = 1
    details = {} if info is None else info.sub_directory or {}
    if block is not None:
        # ExifTool builds no structures from XMP that it could extract as a block
        session.fields["NO_STRUCT"] = 1
    reader = (reader_type or XmlReader)(session, table, ignored=_ignored_properties(details))
    if session.validation is not None and directory.name == "XMP":
        reader.check = start_xmp_check(session)
    was_read = reader.read(text)
    session.fields.pop("NO_STRUCT", None)
    if was_read:
        return True
    if directory.name != "XMP":
        return False
    if re.fullmatch(r" *\0*", text):
        session.warn("Invalid XMP")
        return False
    session.warn("Empty XMP", 1)
    return True


def is_block_in_box(info: TagInfo) -> bool:
    """Whether a box of a file can be extracted as a whole. Other tables use the same mark."""
    return info.has("BlockExtract") and _BLOCK_TABLE_RE.search(info.table.name) is not None


def scan_for_xmp(session: Session, file: FileData) -> None:
    """Look for a packet anywhere in a file. Source: sub ScanForXMP."""
    if session.verbose is not None:
        session.verbose.say("Scanning for XMP")
    data = file[0 : len(file)]
    position = 0
    while (start := data.find(b"<?xpacket begin=", position)) >= 0:
        end = _PACKET_END_RE.search(data, start)
        if end is None:
            return
        # one with null characters is none
        if (null := data.rfind(b"\0", start, end.end())) < 0:
            packet = data[start : end.end()]
            directory = Directory(data=packet, length=len(packet))
            process_xmp(session, directory, tag_table("Image::ExifTool::XMP::Main"))
            return
        position = null + 1


def _ignored_properties(details: dict[str, str]) -> frozenset[str]:
    return frozenset(details.get("IgnoreProp", "").split())


_PLAIN_PACKET_RE = re.compile(rb"<\?xpacket begin=")
_PLAIN_META_RE = re.compile(rb"<x(mp)?:x[ma]pmeta")
_MARK_RE = re.compile(rb"((?:\0\0)?\xfe\xff|\xff\xfe(?:\0\0)?|\xef\xbb\xbf)\0*<")
_MARKED_PACKET_RE = re.compile(_MARK_RE.pattern + rb"\0*\?\0*x\0*p\0*a\0*c\0*k\0*e\0*t")
# by the null characters between two others: the encodings with the last and the first byte of a
# character first, and what each has after "begin=" and a quote
_WIDE_PACKETS = (
    (1, ("utf-16-le", b"\0\xff\xfe"), ("utf-16-be", b"\xfe\xff")),
    (3, ("utf-32-le", b"\0\0\0\xff\xfe\0\0"), ("utf-32-be", b"\0\0\xfe\xff")),
)


def is_without_wrapper(data: bytes) -> bool:
    """Whether XMP lacks the element ``xpacket`` around it."""
    if _PLAIN_PACKET_RE.match(data):
        return False
    return _MARK_RE.match(data) is not None or _PLAIN_META_RE.search(data) is not None


def wide_encoding_of_packet(data: bytes, warn: Callable[[str], bool]) -> str:
    """Return the encoding of a packet whose start is not in UTF-8, or an empty text."""
    for zeros, small, large in _WIDE_PACKETS:
        gap = b"\0" * zeros
        begin = gap.join(bytes((code,)) for code in b"<?xpacket begin=") + gap
        encoding, mark = large if data.startswith(gap) else small
        start = zeros if data.startswith(gap) else 0
        end = start + len(begin) + 1
        if not data.startswith(begin, start) or len(data) < end:
            continue
        if not data.startswith(mark, end):
            warn("Invalid XMP encoding marker")
        return encoding
    return ""


def decode_packet(
    session: Session,
    data: bytes,
    table: TagTable,
    *,
    is_svg: bool = False,
    is_file: bool = False,
    skipped: int = 0,
) -> str:
    """Return a packet or other XML as UTF-8, before it is read with a table.

    That a whole file has another encoding shows sooner. What is ``skipped`` before the packet
    counts for the size that verbose output has. ExifTool only knows UTF-16 and UTF-32 if there is
    an ``xpacket``, or a mark and ``<?xml``. Here a mark or the start of a file is enough.
    """
    if session.verbose is not None:
        session.verbose.directory("SVG" if is_svg else table.group(1), 0, len(data) + skipped)
    encoding = ""
    if marked := _MARK_RE.match(data):
        encoding = _wide_encoding(marked[1])
    elif _PLAIN_PACKET_RE.match(data) or _PLAIN_META_RE.search(data):
        # a zero byte before text that can be read does not make it another encoding
        pass
    elif not (encoding := wide_encoding_of_packet(data, session.warn)) and is_file:
        encoding = _wide_encoding_of_text(data) if b"\0" in data[:2] else ""
    if encoding:
        size = 4 if "32" in encoding else 2
        data = data[: len(data) - len(data) % size]
        try:
            decoded = data.decode(encoding, "surrogatepass")
        except UnicodeDecodeError:
            decoded = data.decode(encoding, "replace")
        data = decoded.removeprefix("\ufeff").encode("utf-8", "surrogatepass")
    return data.decode("latin-1")


def _wide_encoding(mark: bytes) -> str:
    return {
        b"\xfe\xff": "utf-16-be",
        b"\xff\xfe": "utf-16-le",
        b"\0\0\xfe\xff": "utf-32-be",
        b"\xff\xfe\0\0": "utf-32-le",
    }.get(mark, "")


def _wide_encoding_of_text(data: bytes) -> str:
    if data.startswith(b"\0\0"):
        return "utf-32-be"
    if data[1:4] == b"\0\0\0":
        return "utf-32-le"
    return "utf-16-be" if data.startswith(b"\0") else "utf-16-le"


def without_extra_encoding(session: Session, data: bytes, *, is_file: bool = False) -> bytes:
    """Undo a second encoding of a packet that is in UTF-8 already.

    A byte order mark before the packet tells of it. If there is only the mark, it is left out.
    """
    marked = _MARKED_PACKET_RE.match(data)
    if marked is None:
        return data
    mark = marked[1]
    rest = data[len(mark) :]
    try:
        decoded = rest.decode(_wide_encoding(mark) or "utf-8").encode("latin-1")
    except UnicodeError:
        if not is_file:
            session.warn("Superfluous BOM at start of XMP")
        return rest
    session.warn("XMP is double UTF-encoded")
    return decoded


class XmlReader:
    """Reads the elements of one packet or file.

    Writing takes the properties from a file with the same scan. What it does in another way is
    in methods of their own: ``_read_shorthand``, ``_read_content``, ``_found_property``,
    ``_stops_at_long_list`` and ``_too_deep``.
    """

    def __init__(
        self,
        session: Session,
        table: TagTable,
        *,
        is_svg: bool = False,
        ignored: frozenset[str] = frozenset(),
        unnamed: frozenset[str] = frozenset(),
        found: FoundProperty | None = None,
        adjust: AdjustElement | None = None,
        shorten: Callable[[str], str] | None = None,
    ) -> None:
        self._session = session
        self._table = table
        self._is_svg = is_svg
        # ExifTool's IgnoreProp, which hides the attributes of these elements as well, and its
        # XmpIgnoreProps, which only leaves the elements out of the names of tags
        self._ignored, self._unnamed = ignored, unnamed
        self._found = found
        self._adjust = adjust
        self._shorten = shorten
        self._scope = _Scope()
        self._properties: list[str] = []
        self._nodes: dict[str, _BlankNode] = {}
        self._text = ""
        if session.xmp is None:
            session.xmp = XmpState()
        self._state = session.xmp
        self._keeps_places = session.has_option("Struct") and not session.fields.get("NO_STRUCT")
        # for the option Validate
        self.check: XmpCheck | None = None

    def read(self, text: str) -> int:
        """Read all properties, and return how many elements there are at the top."""
        self._text = text
        session = self._session
        splits_lists, session.splits_lists = session.splits_lists, session.has_option("Struct")
        try:
            count = self._read_elements(0, len(text), None, 0)
            self._read_blank_nodes()
            if self._keeps_places:
                restore_structures(session, self._state.made)
        finally:
            session.splits_lists = splits_lists
        return count

    # --- elements -----------------------------------------------------------------

    def _read_elements(self, start: int, end: int, outer_node: str | None, depth: int) -> int:
        """Source: sub ParseXMPElement."""
        if depth > _MAX_DEPTH:
            return self._too_deep()
        text, outer_prefixes = self._text, self._scope.prefixes
        count = items = 0
        position = start
        while position <= end - 4:
            element = _ELEMENT_RE.search(text, position, end)
            if element is None:
                break
            position = element.end()
            if element[1]:
                continue
            if element[4]:
                close = text.find("]]>", position, end)
                if close < 0:
                    self._found_broken("Missing CDATA terminator")
                    break
                position = close + 3
                continue
            name, attribute_text = element[2], element[3]
            if name == "!--":
                if not attribute_text.endswith("--"):
                    close = text.find("-->", position)
                    if close < 0:
                        break
                    position = close + 3
                continue
            value_start = value_end = position
            has_comment = False
            if attribute_text.endswith("/"):
                attribute_text = attribute_text[:-1]
            else:
                closing = self._find_closing(name, position, end)
                if closing is None:
                    break
                value_end, position, has_comment = closing
            if self.check is not None:
                self.check.start_element()
            names, attributes = self._read_attributes(attribute_text)
            name = self._translated(name)
            if name == "rdf:li":
                if items == _MAX_ITEMS and self._stops_at_long_list():
                    break
                if not items and not any(_LIST_ITEM_RE.match(p) for p in self._properties):
                    self._session.end_lists()
                name = f"rdf:li {len(str(items))}{items}"
                items += 1
            was_read = self._read_element(
                name,
                names,
                attributes,
                attribute_text,
                (value_start, value_end),
                outer_node,
                depth,
                is_first=not count,
                has_comment=has_comment,
            )
            count += was_read
            if self.check is not None:
                self.check.end_element()
            while position < end and text[position] in " \t\r\n\f\v":
                position += 1
        self._scope.prefixes = outer_prefixes
        return count

    def _too_deep(self) -> int:
        return 0

    def _stops_at_long_list(self) -> bool:
        tag, namespace = tag_id_of(self._properties, self._ignored)
        return self._session.warn(
            f"Extracted only 1000 {namespace}:{tag} items. Ignore minor errors to extract all", 2
        )

    def _found_broken(self, problem: str) -> None:
        """Tell of an error that ends the reading of an element."""
        self._session.warn(problem)

    def _find_closing(self, name: str, position: int, end: int) -> tuple[int, int, bool] | None:
        """Return where the value ends, where the element ends, and if there is a comment."""
        text, nesting, has_comment = self._text, 1, False
        pattern = re.compile(
            rf"<(?:(/?){re.escape(name)}([-\w:.\x80-\xff]*)(.*?(/?))>|(!\[CDATA\[|!--))", _FLAGS
        )
        while True:
            match = pattern.search(text, position, end)
            if match is None:
                self._found_broken(f"XMP format error (no closing tag for {name})")
                return None
            position = match.end()
            if match[5]:
                is_comment = match[5] == "!--"
                terminator = "-->" if is_comment else "]]>"
                close = text.find(terminator, position, end)
                if close < 0:
                    kind = "comment" if is_comment else "CDATA"
                    self._found_broken(f"Missing {kind} terminator")
                    return None
                position = close + 3
                has_comment = has_comment or is_comment
            elif match[2]:
                continue
            elif match[1]:
                nesting -= 1
                if not nesting:
                    return match.start(), position, has_comment
            elif not match[4]:
                nesting += 1

    def _read_attributes(self, text: str) -> tuple[list[str], Attributes]:
        names: list[str] = []
        attributes: Attributes = {}
        position = 0
        while found := _next_attribute(text, position):
            name, quote, start = found
            close = text.find(quote, start)
            if close < 0:
                break
            value = text[start:close]
            position = close + 1
            prefix, colon, rest = name.partition(":")
            if colon and prefix == "xmlns":
                if self.check is not None:
                    self.check.define(rest)
                new, value = self._define_namespace(rest, value, names, attributes)
                name = new or name
            elif colon:
                name = self._translated(name)
            names.append(name)
            attributes[name] = value
        return names, attributes

    def _converts_unknown(self, info: TagInfo) -> bool:
        return info.has("IsDefault") and self._session.has_option("XMPAutoConv")

    def _translated(self, name: str) -> str:
        prefix, colon, rest = name.partition(":")
        if colon and self.check is not None:
            self.check.use(prefix)
        other = self._scope.prefixes.get(prefix) if colon else None
        return f"{other}:{rest}" if other else name

    def _define_namespace(
        self, prefix: str, uri: str, names: list[str], attributes: Attributes
    ) -> tuple[str | None, str]:
        """Note a prefix. Return the attribute's new name, if another one is used, and the URI."""
        scope = self._scope
        standard, uri = self._standard_prefix(prefix, uri)
        new: str | None = None
        if standard:
            if standard != prefix:
                new = standard
            elif prefix in scope.prefixes:
                new = ""
        elif uri in scope.prefix_by_uri:
            if scope.prefix_by_uri[uri] != prefix:
                new = scope.prefix_by_uri[uri]
        else:
            used = prefix
            if prefix in scope.uri_by_prefix or prefix in package_hash(f"{_PREFIX}nsURI"):
                number = 0
                while f"tmp{number}" in scope.uri_by_prefix:
                    number += 1
                new = used = f"tmp{number}"
            scope.prefix_by_uri[uri] = used
            scope.uri_by_prefix[used] = uri
        if new is None:
            return None, uri
        scope.prefixes = dict(scope.prefixes)
        if not new:
            del scope.prefixes[prefix]
            return None, uri
        scope.prefixes[prefix] = new
        # attributes before the definition can use the prefix too
        for index, name in enumerate(names):
            if name.startswith(f"{prefix}:"):
                names[index] = new + name[len(prefix) :]
                attributes[names[index]] = attributes.pop(name)
        return f"xmlns:{new}", uri

    def _standard_prefix(self, prefix: str, uri: str) -> tuple[str, str]:
        known = prefix_by_uri()
        if uri in known:
            return known[uri], uri
        other = uri.removesuffix("/") if uri.endswith("/") else f"{uri}/"
        if other in known:
            self._session.warn(f"Fixed incorrect URI for xmlns:{prefix}", 1)
            return known[other], other
        if uri.startswith("http://ns.nikon.com/BASIC_PARAM"):
            self._session.override_file_type("NXD")
            return "", uri
        # the version may be another one
        pattern = re.sub(r"/\d+\\\.\d+(/|$)", r"/\\d+\\.\\d+\1", re.escape(uri), count=1)
        for candidate, standard in known.items():
            if re.fullmatch(pattern, candidate):
                if self._session.verbose is not None:
                    self._session.verbose.note(f"[different {standard} version: {uri}]")
                return standard, uri
        return "", uri

    def _read_element(
        self,
        name: str,
        names: list[str],
        attributes: Attributes,
        attribute_text: str,
        span: tuple[int, int],
        node: str | None,
        depth: int,
        *,
        has_comment: bool,
        is_first: bool,
    ) -> int:
        """Read one element. Return how much it counts for the element around it."""
        properties, (value_start, value_end) = self._properties, span
        given: str | None = None
        if self._adjust is not None:
            content = self._text[value_start:value_end]
            name, given = self._adjust(name, names, attributes, content)
        is_resource = name == RDF_DESCRIPTION and RDF_DESCRIPTION in properties
        if is_resource:
            attributes["rdf:parseType"] = "Resource"
        elif name == "xmp:xmpmeta":
            name = "x:xmpmeta"
            if self.check is not None:
                self._session.warn("Wrong namespace for xmpmeta")
        if "rdf:nodeID" in attributes:
            node = attributes.pop("rdf:nodeID")
            name += f" #{node}"
            is_resource = False
        if not is_resource:
            properties.append(name)
        if self._is_svg:
            is_shown = self._session.unknown_level > 1 or self._session.verbose is not None
            if name not in {"svg", "metadata"} and len(properties) > 1 and not is_shown:
                if not re.search(r"\b(metadata|desc|title)$", properties[1], re.ASCII):
                    properties.pop()
                    return 0
            if name in {"svg", "metadata"}:
                properties[-1] = f"svg:{name}"
        elif properties and properties[0] in self._unnamed:
            properties.pop()
            is_resource = True
        has_shorthand = self._read_shorthand(name, names, attributes, node)
        counted = self._read_content(
            name,
            attributes,
            attribute_text,
            span,
            node,
            depth,
            given=given,
            has_comment=has_comment,
            is_first=is_first,
            has_shorthand=has_shorthand,
        )
        if not is_resource and properties:
            properties.pop()
        return counted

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
        """Read what is inside an element, or its value. Return how much the element counts."""
        value_start, value_end = span
        if (
            value_start != value_end
            and given is None
            and self._read_elements(value_start, value_end, node, depth + 1)
        ):
            return 1
        value = self._text[value_start:value_end] if given is None else given
        if value and (has_comment or name == RDF_DESCRIPTION):
            value = _COMMENT_RE.sub("", value)
        if name == RDF_DESCRIPTION:
            value = value.strip(" \t\r\n\f\v")
        was_empty = False
        if not value and (
            match := _VALUE_ATTRIBUTE_RE.search(attribute_text)
            or _ABOUT_ATTRIBUTE_RE.search(attribute_text)
        ):
            value, was_empty = match[2], True
        if value or not has_shorthand:
            last = self._properties[-1] if self._properties else ""
            if node is not None:
                self._save_blank_node(value, {})
            elif last == "et:desc" or (last in {"et:prt", "et:val"} and not is_first):
                # the option -X -l writes a value in three ways, of which the first one counts
                return 0
            elif not (last == "rdf:type" and was_empty):
                if self.check is not None:
                    self.check.check_property(self._properties, attributes.get("xml:lang"))
                self._found_property(value, attributes)
        return 1

    def _read_shorthand(
        self, name: str, names: list[str], attributes: Attributes, node: str | None
    ) -> bool:
        """Read the properties that are written as attributes."""
        found = False
        for attribute in names:
            if attribute not in attributes:
                continue
            prefix, full = attribute_name(name, attribute)
            value = attributes[attribute]
            if full == "rdf:about" and self.check is not None:
                self.check.check_about(value)
            is_ignored = (
                prefix in IGNORED_NAMESPACES or name in self._ignored or full in IGNORED_PROPERTIES
            )
            if is_ignored:
                if full in _ATTRIBUTE_TAGS and value:
                    self._read_attribute_tag(full, value)
                continue
            del attributes[attribute]
            self._properties.append(full)
            if node is None:
                if self.check is not None:
                    self.check.check_property(self._properties)
                self._found_property(value, {})
            else:
                self._save_blank_node(value, {})
            self._properties.pop()
            found = True
        return found

    def _read_attribute_tag(self, full: str, value: str) -> None:
        table_name, tag_id, name = _ATTRIBUTE_TAGS[full]
        text = unescape(value)
        tag = self._session.tags.get(name)
        if tag is None or tag.raw != text:
            handle_tag(self._session, tag_table(_PREFIX + table_name), tag_id, text)

    # --- nodes with an ID ----------------------------------------------------------

    def _save_blank_node(self, value: str, attributes: Attributes) -> None:
        path = "/".join(self._properties)
        for node in re.findall(r" #([^ /]*)", path):
            match = re.fullmatch(rf"(.*?)/([^/]*) #{re.escape(node)}((?:/.*)?)", path, _FLAGS)
            if match is None:
                continue
            before, name, after = match.groups()
            if name != RDF_DESCRIPTION:
                if after:
                    after = f"/{name}{after}"
                else:
                    before = f"{before}/{name}"
            info = self._nodes.setdefault(node, _BlankNode())
            info.prefixes.add(before)
            if after or value:
                info.values[after] = (value, attributes, path)

    def _read_blank_nodes(self) -> None:
        verbose = self._session.verbose
        if self._nodes and verbose is not None:
            verbose.say("  [Elements with nodeID set:]", above=1)
        for _node, info in sorted(self._nodes.items()):
            prefixes = [p for p in sorted(info.prefixes) if f"/{RDF_DESCRIPTION}/" in p]
            for prefix in prefixes:
                for after, (value, attributes, _path) in _by_path(info):
                    self._properties = f"{prefix}{after}".split("/")
                    self._found_property(value, attributes)
            if not prefixes and info.values:
                if verbose is not None or int(self._session.option("Verbose") or 0):
                    self._session.warn("An XMP resource is about nothing")
                for _after, (value, attributes, path) in _by_path(info):
                    self._properties = path.split("/")
                    self._found_property(value, attributes)
        self._properties = []

    # --- properties ----------------------------------------------------------------

    def _found_property(self, value: str, attributes: Attributes) -> None:
        """Store a property as a tag. Source: sub FoundXMP."""
        if self._found is not None:
            self._found(self._session, self._table, self._properties, value, attributes)
            return
        session, table, properties = self._session, self._table, self._properties
        parts = tag_parts(properties, self._ignored)
        tag, prefix = _tag_id_of_parts(parts)
        if not tag:
            return
        prefix = package_hash(f"{_PREFIX}stdXlatNS").get(prefix, prefix)
        table, tag_id, is_other_xml = self._place(table, tag, prefix)
        if table.group(0) == "XMP" and not table.text("NAMESPACE"):
            prefix = self._valid_prefix(prefix)
        if table.name.startswith(_PREFIX) and not table.text("NAMESPACE"):
            parts[0][2].name = f"{_TABLE_PREFIXES.get(prefix, prefix)}:{parts[0][2].name}"
        info, verbose = self._entry(table, tag_id), session.verbose
        known, is_new = len(self._state.made), False
        if info is None:
            info = self._new_entry(table, tag, tag_id, prefix, parts, attributes, value)
            is_new = len(self._state.made) > known
        converted: VmValue = self._decoded(value, attributes)
        language = attributes.get("xml:lang")
        if language is not None and language.lower() != "x-default":
            info = self._language_entry(info, language)
        rational = None
        if isinstance(converted, str):
            text = decode_text(_unescape_with_cdata(converted), "UTF8", "MM")
            converted, rational = converted_value(
                text, info.text("Writable"), self._converts_unknown(info)
            )
            if len(converted) > _LARGEST_TEXT and self._converts_unknown(info):
                info.properties["Binary"] = "1"
            if converted != text and rational is None and _DATE_RE.match(text):
                self._mark_as_date(info)
            if self.check is not None and info.text("Writable") == "boolean":
                self.check.check_boolean(converted, f"XMP-{prefix}:{info.name}")
            if verbose is not None:
                self._tell(verbose, info, text if text not in {"", "0"} else converted)
        elif verbose is not None:
            self._tell(verbose, info, converted)
        key = session.found(info, converted, rational=rational)
        if key is None:
            return
        places = [place for _name, _prefix, place in parts]
        if self._keeps_places and (len(places) > 1 or places[0].places):
            session.tags[key].places = places
        if is_other_xml:
            session.tags[key].group0 = "XML"
            session.tags[key].group1 = f"XML-{prefix}"
        elif prefix and not info.has("StaticGroup1"):
            session.tags[key].group1 = f"{table.group(0)}-{prefix}"
        if verbose is not None and is_new:
            names = "/".join(name for name, _prefix, _place in parts)
            path = f" ({names})" if len(parts) > 1 else ""
            verbose.note(f"[adding {session.tags[key].group1}:{tag}]{path}")
        if info.sub_directory is not None:
            self._read_sub_directory(info, key, table)

    def _tell(self, verbose: VerboseOutput, info: TagInfo, value: VmValue) -> None:
        verbose.tag("/".join(self._properties), info, value)

    def _valid_prefix(self, prefix: str) -> str:
        """Return a namespace prefix as the name of a group."""
        if not prefix or prefix in _TABLE_PREFIXES or _PREFIX_RE.fullmatch(prefix):
            return prefix
        if prefix not in self._state.valid_prefixes:
            self._session.warn(f"Invalid XMP namespace prefix '{prefix}'")
            valid = re.sub(r"[^-.0-9A-Z_a-z\x80-\xff]", "", prefix)
            is_name = _PREFIX_RE.fullmatch(valid) is not None
            self._state.valid_prefixes[prefix] = valid if is_name else f"ns_{valid}"
        return self._state.valid_prefixes[prefix]

    def _place(self, table: TagTable, tag: str, prefix: str) -> tuple[TagTable, str, bool]:
        """Return the table and ID of a property, and whether it is in unknown XML."""
        name = ""
        for info in table.tags(prefix)[:1]:
            name = (info.sub_directory or {}).get("TagTable", "")
        if not name and self._properties[0] == "svg:svg":
            if not prefix:
                if tag == "id" and self._properties[1:2] == ["svg:metadata"]:
                    tag = "metadataId"
                name = f"{_PREFIX}SVG"
            elif not any(item.startswith("rdf:") for item in self._properties):
                name = f"{_PREFIX}otherSVG"
        general = table.group(0)
        if not prefix and general != "XMP" and not name:
            return table, tag, False
        if general == "XML" and not name:
            return table, f"{prefix}:{tag}", False
        table = tag_table(name or f"{_PREFIX}other")
        if table.text("NAMESPACE"):
            return table, tag, general == "XML"
        return table, f"{_TABLE_PREFIXES.get(prefix, prefix)}:{tag}", general == "XML"

    def _entry(self, table: TagTable, tag_id: str) -> TagInfo | None:
        made = self._state.made.get((table.name, tag_id))
        if made is not None:
            return made
        choice = self._session.choose(table, tag_id)
        return choice if isinstance(choice, TagInfo) else None

    def _new_entry(
        self,
        table: TagTable,
        tag: str,
        tag_id: str,
        prefix: str,
        parts: list[tuple[str, str, PathPart]],
        attributes: Attributes,
        value: str,
    ) -> TagInfo:
        """Make an entry for a property that no table has."""
        properties = self._properties
        info = self._field_entry(table, tag, tag_id, parts)
        if info is None:
            name = tag_name(tag)
            info = new_tag_info(
                table, tag_id, tag_name(self._shorten(name)) if self._shorten else name
            )
            info.properties |= {"IsDefault": "1", "Priority": "0"}
        tag_id = info.tag_id
        is_mixed = table.group(0) == "XMP" and not table.text("NAMESPACE")
        if is_mixed and (namespace := _TABLE_PREFIXES.get(prefix, prefix)):
            info.properties["Namespace"] = namespace
        if groups := _EXIFTOOL_URI_RE.match(self._scope.uri_by_prefix.get(prefix, "")):
            # anyone can make such a file, so the names may have any characters
            general, specific = (_NO_GROUP_RE.sub("", name) or "XMP" for name in groups.groups())
            if specific == "System":
                general, specific = "XML", "XML-System"
            elif specific[:1].isdigit():
                general, specific = "XML", f"XML-{general}"
            info.properties["Groups"] = {"0": general, "1": specific}
            info.properties["StaticGroup1"] = "1"
        if len(properties) > 2 and _LIST_ITEM_RE.fullmatch(properties[-1]):
            if container := _CONTAINER_RE.fullmatch(properties[-2]):
                if container[1] == "Alt" and attributes.get("xml:lang"):
                    info.properties["Writable"] = "lang-alt"
                else:
                    info.properties["List"] = container[1]
        if not value and attributes.get("rdf:parseType") == "Resource":
            info.properties.setdefault("Struct", {"STRUCT_NAME": "XMP Unknown"})
        self._state.made[table.name, tag_id] = info
        return info

    def _field_entry(
        self, table: TagTable, tag: str, tag_id: str, parts: list[tuple[str, str, PathPart]]
    ) -> TagInfo | None:
        """Make an entry for an unknown field of a known structure."""
        ids: list[str] = []
        for part, _prefix, _place in parts:
            ids.append(ids[-1] + upper_first(part) if ids else part)
        if not any(self._structure(table, part_id) for part_id in ids):
            return None
        rest = ""
        for index in range(len(parts) - 2, -1, -1):
            rest = parts[index + 1][0] + upper_first(rest)
            structure = self._structure(table, ids[index])
            if structure is None:
                continue
            info, space = structure
            flat = info.text("FlatName") or info.name
            name = flat + upper_first(rest)
            if space is not None:
                break
            # the fields of this structure can be from any namespace
            prefix = parts[index + 1][1]
            prefix = package_hash(f"{_PREFIX}stdXlatNS").get(prefix, prefix)
            standard = _TABLE_PREFIXES.get(prefix, prefix)
            if standard == table.text("NAMESPACE"):
                break
            tag_id = f"{standard}:{tag}"
            place = parts[index + 1][2]
            place.name = f"{standard}:{place.name}"
            if made := self._entry(table, tag_id):
                return made
            for main in tag_table(f"{_PREFIX}Main").tags(prefix)[:1]:
                other = tag_table((main.sub_directory or {}).get("TagTable", ""))
                known = self._entry(other, rest)
                if known is not None:
                    kept = {k: v for k, v in known.properties.items() if k != "Groups"}
                    # the group of the other table does not count
                    has_own = "Groups" in known.properties
                    groups: JsonObject = {"2": known.group(2)} if has_own else {}
                    return replace(
                        known,
                        table=table,
                        tag_id=tag_id,
                        name=flat + known.name,
                        properties={**kept, "Groups": groups},
                    )
            break
        else:
            return None
        info = new_tag_info(table, tag_id, tag_name(name))
        info.properties |= {"IsDefault": "1", "Priority": "0"}
        return info

    def _structure(self, table: TagTable, tag_id: str) -> tuple[TagInfo, str | None] | None:
        """Return a tag that is a structure, and the namespace of its fields, if they have one."""
        for info in table.tags(tag_id)[:1]:
            structure = info.properties.get("Struct")
            if isinstance(structure, dict):
                space = structure.get("NAMESPACE", "")
                return info, None if space is None else str(space)
        return None

    def _language_entry(self, info: TagInfo, language: str) -> TagInfo:
        """Source: subs GetLangInfo and StandardLangCase."""
        if info.text("Writable") != "lang-alt":
            return info
        match = re.match(r"([a-z]{2,3}|[xi])(-[a-z]{2})\b(.*)", language, _FLAGS | re.IGNORECASE)
        code = match[1].lower() + match[2].upper() + match[3].lower() if match else language.lower()
        code = code.replace("_", "-")
        key = (info.table.name, f"{info.tag_id}-{code}")
        if key not in self._state.made:
            entry = info.in_language(code)
            self._state.made[key] = replace(entry, name=tag_name(entry.name))
        return self._state.made[key]

    def _decoded(self, value: str, attributes: Attributes) -> str | ScalarReferenceValue:
        encoding = attributes.get("rdf:datatype") or attributes.get("et:encoding") or ""
        if "base64" not in encoding:
            return value
        data = decode_base64(value)
        is_text = len(data) <= 100 and not _BINARY_RE.search(data)
        return data if is_text else ScalarReferenceValue(data)

    def _mark_as_date(self, info: TagInfo) -> None:
        if info.has("IsDefault") and "Groups" not in info.properties:
            info.properties["Groups"] = {"2": "Time"}

    def _read_sub_directory(self, info: TagInfo, key: str, table: TagTable) -> None:
        raw = self._session.tags[key].raw
        text = perl_string(raw.value) if isinstance(raw, ScalarReferenceValue) else ""
        if not text and isinstance(raw, str):
            text = raw
        if info.text("Encoding") == "Base64":
            text = decode_base64(text)
        details = info.sub_directory or {}
        data = text.encode("latin-1", "replace")
        directory = Directory(
            data=data,
            length=len(data),
            name=details.get("DirName") or info.name,
            tag_name=info.name,
            tag_info=info,
            may_repeat=True,
        )
        order = self._session.byte_order
        if wanted := details.get("ByteOrder", ""):
            self._session.byte_order = "II" if wanted.lower().startswith(("little", "ii")) else "MM"
        # the XML in a value is no real XMP, and has no structures
        self._session.fields["NO_STRUCT"] = 1
        process_directory(
            self._session, directory, sub_table(info, table), details.get("ProcessProc", "")
        )
        self._session.fields.pop("NO_STRUCT", None)
        self._session.byte_order = order


@cache
def prefix_by_uri() -> dict[str, str]:
    """Return the prefixes of the namespaces that ExifTool knows."""
    uris = {uri: prefix for prefix, uri in package_hash(f"{_PREFIX}nsURI").items()}
    return {"http://ns.exiftool.ca/1.0/": "et", **uris}


def _next_attribute(text: str, position: int) -> tuple[str, str, int] | None:
    """Return the name of the next attribute, its quote, and where the value starts.

    In a long text, ExifTool looks back from the quote, with ``(\\S+)\\s*=\\s*$quote$`` for at most
    1000 characters. Only the word before the equals sign fits. A search with this expression would
    try each character before it as the start.
    """
    if len(text) < _LONG_ATTRIBUTES:
        match = _ATTRIBUTE_RE.search(text, position)
        return None if match is None else (match[1], match[2], match.end())
    quote = _QUOTE_RE.search(text, position)
    if quote is None:
        return None
    before = text[max(quote.end() - _LONGEST_NAME, 0) : quote.start()].rstrip(_SPACES)
    name = before[max(map(before.rfind, _SPACES)) + 1 :]
    return (name, quote[1], quote.end()) if name else None


def _by_path(node: _BlankNode) -> list[tuple[str, tuple[str, Attributes, str]]]:
    return sorted(node.values.items(), key=lambda item: item[0])


# --- names --------------------------------------------------------------------------------


def attribute_name(element: str, attribute: str) -> tuple[str, str]:
    """Return the prefix and the whole name of an attribute. It can take the element's prefix."""
    prefix, colon, _rest = attribute.partition(":")
    if colon:
        return prefix, attribute
    prefix = element.partition(":")[0] if ":" in element else ""
    return prefix, f"{prefix}:{attribute}" if prefix else attribute


def tag_parts(
    properties: list[str], ignored: frozenset[str] = frozenset()
) -> list[tuple[str, str, PathPart]]:
    """Return the parts of a tag's ID, each with its namespace prefix.

    The last item tells the place of a part in structures. Source: sub GetXMPTagID.
    """
    parts: list[tuple[str, str, PathPart]] = []
    for item in properties:
        prefix, colon, name = item.partition(":")
        if not colon:
            prefix, name = "", item
        if prefix in IGNORED_NAMESPACES or item in ignored or item in IGNORED_PROPERTIES:
            if parts and (match := re.fullmatch(r"rdf:(_\d+)", item, re.ASCII)):
                parts[-1] = (parts[-1][0] + match[1], *parts[-1][1:])
            elif parts and (match := re.fullmatch(r"rdf:li (\d+)", item, re.ASCII)):
                parts[-1][2].places.append(match[1])
            continue
        name = name.partition(" ")[0]
        if not re.search(r"[a-z]", name) and not _is_known(prefix, name):
            # all capitals: use the usual spelling
            name = re.sub(r"_([a-z])", lambda match: match[1].upper(), name.lower())
        parts.append((name, prefix, PathPart(name)))
    return parts


def _is_known(prefix: str, name: str) -> bool:
    prefix = package_hash(f"{_PREFIX}stdXlatNS").get(prefix, prefix)
    for info in tag_table(f"{_PREFIX}Main").tags(prefix)[:1]:
        table_name = (info.sub_directory or {}).get("TagTable")
        return bool(table_name) and bool(tag_table(table_name or "").tags(name))
    return False


def tag_id_of(properties: list[str], ignored: frozenset[str] = frozenset()) -> tuple[str, str]:
    """Return a tag's ID and the prefix of its namespace."""
    return _tag_id_of_parts(tag_parts(properties, ignored))


def _tag_id_of_parts(parts: list[tuple[str, str, PathPart]]) -> tuple[str, str]:
    if not parts:
        return "", ""
    first, *others = (name for name, _prefix, _place in parts)
    tag = first + "".join(upper_first(name) for name in others)
    prefix = next((prefix for _name, prefix, _place in parts if prefix), "")
    # a namespace of an ignored property counts too, if it is the first
    return tag, prefix


# --- values -------------------------------------------------------------------------------


def unescape(text: str) -> str:
    """Source: sub UnescapeXML."""

    def character(match: re.Match[str]) -> str:
        name = match[1]
        number = _ENTITIES.get(name)
        if number is None:
            if hexadecimal := re.fullmatch(r"#x([0-9a-fA-F]+)", name):
                number = int(hexadecimal[1], 16)
            elif decimal := re.fullmatch(r"#(\d+)", name, re.ASCII):
                number = int(decimal[1])
            else:
                return match[0]
        if number > 0x10FFFF:
            return "?"
        return chr(number).encode("utf-8", "surrogatepass").decode("latin-1")

    return _ENTITY_RE.sub(character, text) if "&" in text else text


def _unescape_with_cdata(text: str) -> str:
    if "<![CDATA[" not in text:
        return unescape(text)
    parts, position = [], 0
    for match in _CDATA_RE.finditer(text):
        parts += [unescape(text[position : match.start()]), match[1]]
        position = match.end()
    return "".join([*parts, unescape(text[position:])])


def decode_base64(text: str) -> str:
    """Source: sub DecodeBase64, which stops at the first character that does not belong."""
    text = re.sub(r"[^A-Za-z0-9+/= \t\n\r\f].*", "", text, flags=re.DOTALL)
    text = re.sub(r"[= \t\n\r\f]", "", text)
    extra = ""
    if len(text) % 4 == 1:
        # Perl takes a last character alone for the size of more data, and gives null characters
        extra = "\0" * _BASE64.index(text[-1]) if len(text) % _BASE64_CHUNK != 1 else ""
        text = text[:-1]
    try:
        data = base64.b64decode(text + "=" * (-len(text) % 4))
    except binascii.Error:
        return ""
    return data.decode("latin-1") + extra


def converted_value(text: str, format_name: str, is_new: bool) -> tuple[str, str | None]:
    """Convert a value from its XMP format, and return a rational number's text too."""
    if not format_name and not is_new:
        return text, None
    if (is_new or format_name == "rational") and (match := _RATIONAL_RE.match(text)):
        numerator, denominator = int(match[1]), int(match[2])
        if denominator:
            return perl_string(numerator / denominator), text
        return "inf" if numerator else "undef", text
    if is_new or format_name == "date":
        return convert_date(text, is_unsure=is_new), None
    return text, None


def convert_date(text: str, *, is_unsure: bool = False) -> str:
    """Source: sub ConvertXMPDate."""
    if match := _DATE_RE.match(text):
        year, month, day, time, seconds, zone = match.groups()
        return f"{year}:{month}:{day} {time}{seconds or ''}{zone}"
    if not is_unsure and re.match(r"\d{4}(-\d{2}){0,2}", text, re.ASCII):
        return text.replace("-", ":")
    return text


def convert_rational_list(text: str, _lookup: Lookup | None) -> str:
    """Source: sub ConvertRationalList."""
    parts = text.split()
    converted = [converted_value(part, "rational", is_new=False)[0] for part in parts]
    is_list = len(parts) == 4 and all(_RATIONAL_RE.match(part) for part in parts)
    return " ".join(converted) if is_list else text
