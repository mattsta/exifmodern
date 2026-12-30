"""Write the contents of PNG chunks: text, profiles, EXIF, and tags that are a chunk themselves.

Source: lib/Image/ExifTool/PNG.pm, sub FoundPNG and those that it calls, and WritePNG.pl.
"""

from __future__ import annotations

lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.table_engine.charsets import recode_text
lazy from exifmodern.table_engine.png import RawProfile, parse_profile
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, tag_table
lazy from exifmodern.write_engine.compression import deflate, inflate
lazy from exifmodern.write_engine.conversions import NewItem
lazy from exifmodern.write_engine.languages import rule_for_language, standard_case
lazy from exifmodern.write_engine.rules import WriteRule, table_rule, write_rule
lazy from exifmodern.write_engine.writer import TIFF_WRITER, OldDirectory, Writer
lazy from exifmodern.write_engine.xmp_values import valid_packet

_PREFIX = "Image::ExifTool::"
MAIN_TABLE = f"{_PREFIX}PNG::Main"
TEXT_TABLE = f"{_PREFIX}PNG::TextualData"
EXIF_TABLE = f"{_PREFIX}Exif::Main"
XMP_TABLE = f"{_PREFIX}XMP::Main"
_IPTC_TABLE = f"{_PREFIX}IPTC::Main"
_EXIF_HEADER, _XMP_HEADER = b"Exif\0\0", b"http://ns.adobe.com/xap/1.0/\0"
_TIFF_HEADERS = (b"MM\0*", b"II*\0")
_DEFLATE = 2
_BYTES_PER_LINE = 36


def value_data(value: NewItem | None) -> bytes:
    """Return a new value as the bytes that are written, or none if there is no value."""
    return value.encode("latin-1") if isinstance(value, str) else b""


def profile_text(kind: bytes, content: bytes) -> bytes:
    """Return binary data as digits, as ImageMagick does. Source: sub HexEncode."""
    lines = (
        content[start : start + _BYTES_PER_LINE].hex().encode() + b"\n"
        for start in range(0, len(content), _BYTES_PER_LINE)
    )
    return b"\n%b\n%8d\n" % (kind, len(content)) + b"".join(lines)


@dataclass(slots=True)
class ChunkEditor:
    """Changes what is in chunks. New contents are ``None`` if the old ones stay."""

    writer: Writer
    # the tags of PNG that are still to be added, by ID
    new_tags: dict[str, WriteRule] = field(default_factory=dict)
    # the kind of chunk for the text that was made last, until somebody takes note of it
    text_chunk: str = ""

    def edit(
        self,
        table: TagTable,
        tag: str,
        data: bytes,
        *,
        compression: int = 0,
        charset: str = "",
        language: str = "",
    ) -> bytes | None:
        """Return new data for a tag: none to delete it. Source: sub FoundPNG."""
        writer, language = self.writer, standard_case(language) if language else ""
        rule = self._rule(table, tag, language)
        problem = ""
        if compression:
            data, problem = _unpacked(tag, data, compression)
        is_directory = rule is not None and rule.info.sub_directory is not None
        text = data.decode("latin-1")
        if charset and not problem and not is_directory:
            text = recode_text(text, charset, writer.values.option("Charset"), "MM", writer.warn)
        if rule is None:
            if "PNG" not in writer.values.deleted_groups or table.name != TEXT_TABLE:
                return None
            writer.changes += 1
            writer.say_value(f"- PNG:{tag}", text)
            return b""
        if is_directory and problem:
            new = self._keep_packed(rule, tag)
        elif is_directory:
            new = self._edit_directory(rule, table, data, is_unpacked=compression > 0)
        elif rule.is_writable:
            tag_id = f"{tag}-{language}" if language else tag
            new = self._new_value(rule, tag_id, text, problem)
        else:
            new = None
        if not new:
            return new
        if charset:
            return self.text_data(tag, rule, new, language)
        if compression and not problem:
            packed = deflate(new)
            return b"\0" + len(new).to_bytes(4) + packed if tag.lower() == "zxif" else packed
        return new

    def _rule(self, table: TagTable, tag: str, language: str) -> WriteRule | None:
        # some software forgets the capital letter
        names = (tag, upper_first(tag))
        if language:
            for name in names:
                if rule := self._chosen(table, f"{name}-{language}"):
                    return rule
        rule = next(filter(None, (self._chosen(table, name) for name in names)), None)
        if rule is None or not language:
            return rule
        return rule_for_language(rule, language)

    def _chosen(self, table: TagTable, tag: str) -> WriteRule | None:
        info = self.writer.session.choose(table, tag) if table.tags(tag) else None
        return write_rule(info) if isinstance(info, TagInfo) else None

    # --- values ------------------------------------------------------------------------

    def _new_value(self, rule: WriteRule, tag_id: str, old: str, problem: str) -> bytes | None:
        writer, new = self.writer, None
        if "PNG" in writer.values.deleted_groups:
            # it stays in the list of tags to add, and so may come back later
            level = 1
        else:
            self.new_tags.pop(tag_id, None)
            self.new_tags.pop(upper_first(tag_id), None)
            entry = writer.values.find(rule)
            level = writer.is_overwriting(entry)
            if problem:
                if level > 0:
                    old = "<deflate error>"
                elif level:
                    level = 0
                    writer.warn(problem)
            elif level < 0:
                level = writer.is_overwriting(entry, old)
            # a shift is known only now
            new = writer.values.value(entry)
        if not level:
            return None
        writer.changes += 1
        writer.say_value(f"- PNG:{rule.info.name}", old)
        if new is not None:
            writer.say_value(f"+ PNG:{rule.info.name}", value_data(new))
        return value_data(new)

    def text_data(self, tag: str, rule: WriteRule, value: bytes, language: str = "") -> bytes:
        """Return the data of a text chunk, and note its kind. Source: sub BuildTextChunk."""
        writer = self.writer
        is_xmp = is_international = False
        wants_small = writer.session.has_option("Compress")
        charset = writer.values.option("Charset")
        if rule.info.sub_directory is not None:
            is_xmp = rule.info.name == "XMP"
            wants_small = False
        elif language:
            tag = tag.removesuffix(f"-{language}")
            is_international = True
        elif rule.has("iTXt") or (charset != "Latin" and not value.isascii()):
            # tags of the user can ask for it
            is_international = True
        packed: bytes | None = None
        if wants_small or (rule.info.sub_directory is not None and not is_xmp):
            packed = deflate(value)
            if len(packed) >= len(value):
                packed = None
                if wants_small:
                    problem = "uncompressed data is smaller"
                    writer.warn(f"PNG:{rule.info.name} not compressed ({problem})", 1)
        name = tag.encode("latin-1") + b"\0"
        if is_international or is_xmp:
            self.text_chunk = "iTXt"
            if is_international and packed is None:
                text = recode_text(value.decode("latin-1"), charset, "UTF8", "MM", writer.warn)
                value = text.encode("latin-1")
            flags = b"\0\0" if packed is None else b"\1\0"
            name += flags + language.encode("latin-1") + b"\0\0"
        elif packed is not None:
            self.text_chunk = "zTXt"
            name += b"\0"
        else:
            self.text_chunk = "tEXt"
        return name + (value if packed is None else packed)

    # --- directories -------------------------------------------------------------------

    def _keep_packed(self, rule: WriteRule, tag: str) -> bytes | None:
        """Deal with a directory that cannot be read, because it is compressed badly."""
        writer, deleted = self.writer, self.writer.values.deleted_groups
        name = _directory_name(rule)
        is_exif = name == "EXIF"
        if name in deleted or (is_exif and "IFD0" in deleted):
            writer.changes += 1
            writer.say(0, f"  Deleting {tag} chunk")
            return b""
        if name in writer.edited or (is_exif and "IFD0" in writer.edited):
            writer.warn(f"Can't write {name}. Requires Compress::Zlib")
        return self._done(name, None, rule)

    def _edit_directory(
        self, rule: WriteRule, table: TagTable, data: bytes, *, is_unpacked: bool
    ) -> bytes | None:
        self._unindent()
        writer, details = self.writer, rule.info.sub_directory or {}
        name = _directory_name(rule)
        inner = tag_table(details["TagTable"]) if "TagTable" in details else table
        if not table_rule(inner).text("WRITE_PROC"):
            if name not in writer.values.deleted_groups:
                return None
            writer.say(0, f"  Deleting {name}")
            writer.changes += 1
            return b""
        reader = details.get("ProcessProc", "").rpartition("::")[2]
        if reader == "ProcessPNG_Compressed" and is_unpacked:
            reader = ""
        if reader or inner.name == TEXT_TABLE:
            with writer.own_positions(), writer.inside(name):
                match reader:
                    case "ProcessPNG_Compressed":
                        return self._edit_compressed(rule, inner, data)
                    case "ProcessPNG_iTXt":
                        return self._edit_international_text(inner, data)
                    case "ProcessPNG_eXIf":
                        return self._edit_exif(rule, data)
                    case "ProcessProfile":
                        return self._edit_profile(rule, inner, data)
                    case "":
                        return self._edit_text(inner, data)
            return None
        if name not in writer.edited:
            return None
        directory = OldDirectory(data, length=len(data), name=name, tag_info=rule.info)
        directory.is_read_only = True
        new = writer.write_directory(directory, inner)
        if rule.info.name == "XMP" and new:
            # a change in its place would make the checksum wrong
            new = valid_packet(new.decode("latin-1"), "r").encode("latin-1") or new
        return self._done(name, new, rule)

    def _unindent(self) -> None:
        """Do not set a directory apart, because it is the same data as the one around it."""
        if len(self.writer.indent) > len("  "):
            self.writer.indent = self.writer.indent[:-2]

    def _done(self, name: str, new: bytes | None, rule: WriteRule) -> bytes | None:
        """Do not add a directory again, unless this was not its usual place.

        Source: sub DoneDir.
        """
        writer = self.writer
        group = "EXIF" if name == "IFD0" else name
        if not rule.has("NonStandard"):
            writer.added.pop(group, None)
            if group == "EXIF":
                writer.added.pop("IFD0", None)
        elif {group, name} & writer.values.deleted_groups.keys():
            writer.say(0, f"  Deleting non-standard {group}")
            return b""
        return new

    def _edit_text(self, table: TagTable, data: bytes) -> bytes | None:
        """Source: sub ProcessPNG_tEXt."""
        self._unindent()
        tag, separator, text = data.partition(b"\0")
        if not separator:
            return None
        return self.edit(table, tag.decode("latin-1"), text, charset="Latin")

    def _edit_international_text(self, table: TagTable, data: bytes) -> bytes | None:
        """Source: sub ProcessPNG_iTXt."""
        self._unindent()
        tag, _, content = data.partition(b"\0")
        parts = content[2:].split(b"\0", 2)
        if len(content) < 4 or len(parts) < 3:
            return None
        return self.edit(
            table,
            tag.decode("latin-1"),
            parts[2],
            compression=2 + content[1] if content[0] else 0,
            charset="UTF8",
            language=parts[0].decode("latin-1"),
        )

    def _edit_compressed(self, rule: WriteRule, table: TagTable, data: bytes) -> bytes | None:
        """Write text or a colour profile. Source: sub ProcessPNG_Compressed."""
        head, _, content = data.partition(b"\0")
        if len(content) < 2:
            return None
        method, content = content[:1], content[1:]
        compression = 2 + method[0]
        if rule.info.name != "ICC_Profile":
            tag = head.decode("latin-1")
            return self.edit(table, tag, content, compression=compression, charset="Latin")
        writer, main = self.writer, tag_table(MAIN_TABLE)
        writer.say(0, "  + [iCCP directory]")
        new = self.edit(main, "iCCP", content, compression=compression)
        if not new:
            return new
        name = self.profile_name()
        if name is not None:
            writer.say_value("+ PNG:ProfileName", name)
            head = name
        return head + b"\0" + method + new

    def profile_name(self) -> bytes | None:
        """Return the new name of the colour profile, if there is one."""
        rule = table_rule(tag_table(MAIN_TABLE)).rules("iCCP-name")[0]
        name = self.writer.new_value(rule)
        return None if name is None else value_data(name)

    def _edit_exif(self, rule: WriteRule, data: bytes) -> bytes | None:
        """Source: sub ProcessPNG_eXIf."""
        writer, tag = self.writer, rule.info.tag_id
        is_deleted = bool({"EXIF", "IFD0"} & writer.values.deleted_groups.keys())
        if data.startswith(_EXIF_HEADER):
            writer.warn('Improper "Exif00" header in EXIF chunk')
            data = data.removeprefix(_EXIF_HEADER)
        if data.startswith(b"\0"):
            return self.edit(tag_table(MAIN_TABLE), tag, data[5:], compression=_DEFLATE)
        if not data.startswith((b"II", b"MM")):
            if not is_deleted:
                writer.warn(f"Invalid {tag} chunk")
                return None
            writer.say(0, f"  Deleting invalid {tag} chunk")
            writer.changes += 1
            return b""
        if is_deleted and tag.lower() == "zxif":
            writer.say(0, f"  Deleting {tag} chunk")
            writer.changes += 1
            return b""
        if "IFD0" not in writer.edited:
            return None
        directory = OldDirectory(data, length=len(data), name="EXIF", tag_info=rule.info)
        new = writer.write_directory(directory, tag_table(EXIF_TABLE), TIFF_WRITER)
        return self._done("IFD0", new, rule)

    # --- profiles as text --------------------------------------------------------------

    def _edit_profile(self, rule: WriteRule, table: TagTable, data: bytes) -> bytes | None:
        """Source: sub ProcessProfile."""
        profile = parse_profile(data)
        if profile is None:
            return None
        writer = self.writer
        if warning := profile.size_problem(rule.info.name):
            writer.warn(warning)
        self._unindent()
        writer.processed.clear()
        changes = writer.changes
        if table.name == EXIF_TABLE:
            new = self._edit_application_data(rule, profile)
        else:
            if rule.info.name == "IPTC_Profile" and profile.content.startswith(b"\x1c"):
                table = tag_table(_IPTC_TABLE)
            name = rule.info.name
            name = name if name.startswith("ICC") else name.replace("_Profile", "")
            new = self._edit_profile_directory(rule, table, profile.content, name)
        if not new:
            return new
        return profile_text(profile.kind, new) if writer.changes != changes else None

    def _edit_application_data(self, rule: WriteRule, profile: RawProfile) -> bytes | None:
        """Write what would be in an APP1 segment of a JPEG file."""
        writer, content = self.writer, profile.content
        if content.startswith(_XMP_HEADER):
            table = tag_table(XMP_TABLE)
            return self._edit_profile_directory(rule, table, content, "XMP", _XMP_HEADER)
        if content.startswith(_EXIF_HEADER):
            header, kind = _EXIF_HEADER, "APP1 EXIF"
        elif content.startswith(_TIFF_HEADERS):
            header, kind = b"", "EXIF/TIFF"
        else:
            writer.warn(f"Unknown raw profile '{profile.shown_kind}'")
            return None
        if "IFD0" in writer.edited and {"EXIF", "IFD0"} & writer.values.deleted_groups.keys():
            writer.say(0, f"  Deleting non-standard {kind} information")
            return b""
        table = tag_table(EXIF_TABLE)
        return self._edit_profile_directory(rule, table, content, "IFD0", header)

    def _edit_profile_directory(
        self, rule: WriteRule, table: TagTable, content: bytes, name: str, header: bytes = b""
    ) -> bytes | None:
        writer, start = self.writer, len(header)
        if name not in writer.edited:
            return None
        directory = OldDirectory(content, start, len(content) - start, parent="PNG")
        writer_name = TIFF_WRITER if name == "IFD0" else ""
        new = writer.write_directory(directory, table, writer_name)
        return self._done(name, header + new if new else new, rule)


def _directory_name(rule: WriteRule) -> str:
    return (rule.info.sub_directory or {}).get("DirName") or rule.info.name


def _unpacked(tag: str, data: bytes, compression: int) -> tuple[bytes, str]:
    """Return data without compression, or as it is and why that does not work."""
    if compression != _DEFLATE:
        return data, f"Unknown compression method {compression - 2} for {tag}"
    content = inflate(data)
    return (data, f"Error inflating {tag}") if content is None else (content, "")
