"""Write XMP, in files of its own and inside others.

Source: lib/Image/ExifTool/WriteXMP.pl, subs WriteXMP, XMPOpen and WriteGSpherical.
"""

from __future__ import annotations

lazy import re
lazy from typing import BinaryIO

lazy from exifmodern.table_engine.tables import TagTable, package_hash, tag_table
lazy from exifmodern.table_engine.values import FileData
lazy from exifmodern.table_engine.xmp import STANDARD_XMP_PATHS, tag_id_of, unescape
lazy from exifmodern.write_engine.new_values import NewValue
lazy from exifmodern.write_engine.rules import table_rule
lazy from exifmodern.write_engine.tag_names import extra_rule
lazy from exifmodern.write_engine.writer import OldDirectory, Writer
lazy from exifmodern.write_engine.xmp_changes import XmpChanger
lazy from exifmodern.write_engine.xmp_source import (
    XmpError,
    XmpSource,
    source_from_block,
    source_from_file,
)
lazy from exifmodern.write_engine.xmp_structures import escape_xml
lazy from exifmodern.write_engine.xmp_text import (
    META_CLOSE,
    RDF_CLOSE,
    RDF_OPEN,
    TOOLKIT,
    XmpSerializer,
    XmpText,
    compact_settings,
)
lazy from exifmodern.write_engine.xmp_values import PACKET_CLOSE, PACKET_OPEN

_XML_OPEN = "<?xml version='1.0' encoding='UTF-8'?>\n"
_MARK = "\xef\xbb\xbf"
_EXTENDED_NOTE = "xmpNote:HasExtendedXMP"
_EXIFTOOL_GROUPS = re.compile(r"http://ns.exiftool.(?:ca|org)/(.*?)/(.*?)/")

# room for later changes
_PADDING_LINE = " " * 100 + "\n"
_PADDING_LINES = 24
_PACKET_CLOSE_SIZE = len(PACKET_CLOSE.format(mode="w"))


def write_xmp(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Write XMP that is a part of another file. Without changes, the result is ``None``."""
    place = STANDARD_XMP_PATHS.get(writer.file_type)
    path = "-".join(writer.session.path)
    if place is not None and path != place:
        if writer.session.has_option("StrictXMP"):
            writer.warn(f"Not editing non-standard XMP at {path}")
            return None
        writer.warn(f"Editing non-standard XMP at {path}")
    # a segment of a JPEG file is there even if it is empty, and it is wrong then
    exists = bool(directory.length or (directory.max_length and directory.exists))
    try:
        source = source_from_block(writer, directory) if exists else XmpSource()
    except XmpError:
        return None
    job = _XmpJob(writer, source, directory, is_old=exists)
    job.change()
    is_too_long = directory.max_length is not None and len(directory.data) > directory.max_length
    if not (job.count or is_too_long):
        return None
    new = job.text()
    for prefix in job.unknown_prefixes:
        writer.warn(f"Undefined XMP namespace: {prefix}")
    if new is None or job.unknown_prefixes:
        return None
    writer.changes += job.count
    if not (source.properties or directory.in_place or directory.no_delete):
        return b""
    return new.encode("latin-1")


def write_xmp_file(writer: Writer, data: FileData, output: BinaryIO) -> bool:
    try:
        source = source_from_file(writer, data)
    except XmpError:
        return False
    if writer.value_by_name("ForceWrite") is not None:
        writer.choose_directories({}, "XMP")
    job = _XmpJob(writer, source, OldDirectory(b""), is_old=True, is_file=True)
    if job.write_block(output):
        return True
    job.change()
    if not job.count:
        output.write(source.text.encode("latin-1"))
        return True
    new = job.text()
    for prefix in job.unknown_prefixes:
        writer.error(f"Undefined XMP namespace: {prefix}")
    if new is not None and not job.unknown_prefixes:
        writer.changes += job.count
        output.write(new.encode("latin-1"))
    return True


def write_spherical_video(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    """Write the XML that spherical video has, by making it look like XMP for a while.

    Source: sub WriteGSpherical.
    """
    directory.is_compact = True
    if directory.length:
        text = directory.old_data.decode("latin-1")
        packet = PACKET_OPEN.replace(_MARK, ".*?")
        start = f"{packet}<x:xmpmeta xmlns:x='adobe:ns:meta/'><rdf:RDF"
        text = text.replace("<rdf:SphericalVideo", start, 1)
        text = re.sub(r"\s*xmlns:GSpherical", ">\n<rdf:Description xmlns:GSpherical", text, count=1)
        text = text.replace("</rdf:SphericalVideo>", "</rdf:Description>", 1)
        text += f"</rdf:RDF></x:xmpmeta>{PACKET_CLOSE.format(mode='w')}"
        directory.data, directory.start = text.encode("latin-1"), 0
        directory.length = len(directory.data)
    new = write_xmp(writer, directory, table)
    if not new:
        return new
    text = new.decode("latin-1")
    text = re.sub(
        r"^<\?xpacket begin.*?<rdf:RDF", "<rdf:SphericalVideo\n", text, count=1, flags=re.DOTALL
    )
    text = re.sub(r">\s*<rdf:Description rdf:about=''\s*", "\n ", text, count=1)
    text = re.sub(
        r"\s*</rdf:Description>\s*(</rdf:RDF>)", r"\n</rdf:SphericalVideo>\1", text, count=1
    )
    text = re.sub(r"\s*</rdf:RDF>\s*</x:xmpmeta>.*", "", text, count=1, flags=re.DOTALL)
    return text.encode("latin-1")


class _XmpJob:
    """Changes XMP and makes its new text. ``count`` is the number of changes."""

    def __init__(
        self,
        writer: Writer,
        source: XmpSource,
        directory: OldDirectory,
        *,
        is_old: bool,
        is_file: bool = False,
    ) -> None:
        self._writer = writer
        self._source = source
        self._directory = directory
        self._is_old = is_old
        self._is_file = is_file
        self._settings = compact_settings(writer.session)
        self._about = ""
        self._meta = ""
        self.count = 0
        # of properties that cannot be written
        self.unknown_prefixes: list[str] = []

    def write_block(self, output: BinaryIO) -> bool:
        """Write the tag XMP as a whole file. Return whether there is a new value for it."""
        rule = extra_rule("XMP")
        entry = self._writer.values.find(rule) if rule is not None else None
        if entry is None:
            return False
        # this has no effect here, but it is told
        self._change_about()
        value = self._writer.values.value(entry)
        if isinstance(value, str) and value:
            self._writer.say(0, "  Writing XMP as a block")
            self._writer.changes += 1
            output.write(value.encode("latin-1"))
        return True

    def change(self) -> None:
        writer, properties = self._writer, self._source.properties
        self._change_about()
        if self._is_old and "XMP" in writer.forced:
            self.count += 1
        self._delete_groups()
        if (note := properties.pop(_EXTENDED_NOTE, None)) is not None:
            # it is made again if it is needed
            writer.say_value(f"- XMP-{_EXTENDED_NOTE}", note.value)
        if self._source.has_meta:
            self._meta = self._open_tag()
        changer = XmpChanger(
            writer,
            properties,
            self._source.namespaces,
            write_group=self._directory.write_group,
            prefers_xmp=self._is_file or writer.preferred_group == "XMP",
        )
        changer.apply()
        self.count += changer.count

    def _attribute_value(self, table: str, tag_id: str) -> tuple[NewValue | None, str | None]:
        """Return the new value of a tag that is an attribute around all properties."""
        rule = table_rule(tag_table(f"Image::ExifTool::XMP::{table}")).rules(tag_id)[0]
        entry = self._writer.values.find(rule)
        value = self._writer.values.value(entry)
        return entry, value if isinstance(value, str) else None

    def _change_about(self) -> None:
        entry, value = self._attribute_value("rdf", "about")
        old = self._source.about
        if entry is None:
            self._about = "" if old in {None, "0"} else old or ""
            return
        value = "" if value in {None, "0"} else value or ""
        if self._is_old:
            if old is not None:
                self._writer.say_value("- XMP-rdf:About", unescape(old))
            # for new XMP, this alone is no reason to make it
            self.count += 1
        self._writer.say_value("+ XMP-rdf:About", value)
        self._about = escape_xml(value)

    def _open_tag(self) -> str:
        """Return the element ``x:xmpmeta``, with the toolkit. Source: sub XMPOpen."""
        entry, toolkit = self._attribute_value("x", "xmptk")
        if entry is None:
            toolkit = TOOLKIT
        else:
            is_set = toolkit not in {None, "", "0"}
            shown = "(undef)" if toolkit is None else toolkit
            self._writer.say_value(f"{'+' if is_set else '-'} XMP-x:XMPToolkit", shown)
            self._writer.changes += 1
            toolkit = toolkit if is_set else None
        attribute = "" if toolkit is None else f" x:xmptk='{escape_xml(toolkit)}'"
        return f"<x:xmpmeta xmlns:x='adobe:ns:meta/'{attribute}>\n"

    # --- groups ------------------------------------------------------------------------

    def _delete_groups(self) -> None:
        """Delete the properties of groups such as XMP-dc, or those of RDF that ExifTool made."""
        deleted, namespaces = self._writer.values.deleted_groups, self._source.namespaces
        if not deleted or not (
            any(re.match(r"XMP-.", name) for name in deleted)
            or any(re.match(r"http://ns.exiftool.(?:ca|org)/", uri) for uri in namespaces.values())
        ):
            return
        names = package_hash("Image::ExifTool::XMP::stdXlatNS")
        properties = self._source.properties
        for path in [*properties]:
            tag, prefix = tag_id_of(path.split("/"))
            prefix = names.get(prefix, prefix)
            found = _EXIFTOOL_GROUPS.match(namespaces.get(prefix, ""))
            if found and not found[2][:1].isdigit():
                group = key = found[2]
                general = found[1]
            else:
                group = f"XML-{found[1]}" if found else f"XMP-{prefix}"
                # the names of these are in capitals
                key, general = group.upper(), f"{group[:4]}*"
            if key in deleted or (general in deleted and f"-{key}" not in deleted):
                self._writer.say_value(f"- {group}:{tag}", properties.pop(path).value)
                self.count += 1

    # --- text --------------------------------------------------------------------------

    def text(self) -> str | None:
        """Return the new XMP, or ``None`` if there is no room for it."""
        source, directory = self._source, self._directory
        start = PACKET_OPEN if source.has_packet else _MARK if source.has_mark else ""
        start += _XML_OPEN if source.is_xml else ""
        start += self._meta + RDF_OPEN
        serializer = XmpSerializer(
            source.properties,
            source.namespaces,
            self._settings,
            about=self._about,
            has_meta=source.has_meta,
        )
        text = serializer.write(start, directory.max_length)
        self.unknown_prefixes = serializer.unknown_prefixes
        is_padded = "NoPadding" not in self._settings and not directory.is_compact
        if directory.max_length:
            longest = directory.max_length - len(RDF_CLOSE + META_CLOSE) - _PACKET_CLOSE_SIZE
            parts = self._limited(serializer, text, longest)
            text = parts.text
            if len(text) + len(_PADDING_LINE) * _PADDING_LINES > longest:
                is_padded = False
        text += RDF_CLOSE + (META_CLOSE if source.has_meta else "")
        if not source.has_packet:
            return text
        end = PACKET_CLOSE.format(mode="r" if directory.is_read_only else "w")
        size = len(text) + len(end)
        if directory.in_place and not (directory.in_place == 2 and size > directory.length):
            if size > directory.length:
                hint = "" if "Shorthand" in self._settings else ". Try Shorthand feature"
                self._writer.warn(f"Not enough room to edit XMP in place{hint}")
                return None
            text += _padding(directory.length - size)
        elif is_padded and not self._is_file and not directory.is_read_only:
            text += _PADDING_LINE * _PADDING_LINES
        return text + end

    def _limited(self, serializer: XmpSerializer, text: str, longest: int) -> XmpText:
        parts = serializer.limited(text, longest, self._open_tag)
        if parts.extended:
            self._writer.say_value(f"+ XMP-{_EXTENDED_NOTE}", parts.guid)
        self._directory.extended_data = parts.extended.encode("latin-1")
        self._directory.extended_guid = parts.guid
        return parts


def _padding(size: int) -> str:
    lines, rest = divmod(size, len(_PADDING_LINE))
    return _PADDING_LINE * lines + (" " * (rest - 1) + "\n" if rest else "")
