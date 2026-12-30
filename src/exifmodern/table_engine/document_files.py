"""Read vCards and calendars, HTML, Lytro images, ISO images and packet captures.

Each reader names its source, a sub in a module of ../exiftool/lib/Image/ExifTool.
"""

from __future__ import annotations

lazy import re
lazy from collections import Counter
lazy from dataclasses import replace
lazy from html.entities import name2codepoint

lazy from exifmodern.perl_text import upper_first
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ScalarReferenceValue,
    VmValue,
)
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import (
    Directory,
    handle_tag,
    new_tag,
    process_directory,
)
lazy from exifmodern.table_engine.file_types import set_file_type
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.structured_data import Item, read_json
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, tag_name, tag_table
lazy from exifmodern.table_engine.values import FileData, Stream, get_integer
lazy from exifmodern.table_engine.xmp import decode_base64, unescape

_PREFIX = "Image::ExifTool::"


# --- vCard, iCalendar, vNote ------------------------------------------------------------------

_CARD_TYPES = {
    "VCARD": ("VCard", "vCard", "Main", "VCF", ""),
    "VCALENDAR": ("ICS", "iCalendar", "VCalendar", "ICS", ""),
    "VNOTE": ("VNote", "vNote", "VNote", "VNT", "text/v-note"),
}
_COMPONENTS = frozenset({"Event", "Todo", "Journal", "Freebusy", "Timezone", "Alarm"})
_WHOLE_CARDS = frozenset({"Card", "Calendar", "Note"})


def _title(text: str) -> str:
    return upper_first(text.lower())


class _CardReader:
    """Source: VCard.pm, sub ProcessVCard."""

    def __init__(self, session: Session, table: TagTable, label: str) -> None:
        self._session = session
        self._table = table
        self._label = label
        self._component = ""
        self._component_numbers: Counter[str] = Counter()
        # names of the objects around a line, and how many of each kind they contain
        self._objects: list[tuple[str, Counter[str]]] = [("", Counter())]
        self._is_finished = False

    def read(self, lines: list[str]) -> None:
        session = self._session
        for line in lines:
            if match := re.fullmatch(r"(BEGIN|END):(V?)(\w+)", line, re.ASCII | re.IGNORECASE):
                self._change_object(match[1].upper() == "BEGIN", bool(match[2]), _title(match[3]))
                continue
            if self._is_finished:
                self._is_finished = False
                session.fields["DOC_NUM"] = session.next_document()
            self._read_line(line)
        session.set_group1("")
        session.fields.pop("DOC_NUM", None)
        if not self._is_finished:
            session.warn(f"Missing {self._label} end")

    def _change_object(self, begins: bool, is_standard: bool, name: str) -> None:
        if name in _WHOLE_CARDS:
            if begins:
                self._objects = [("", Counter())]
            else:
                self._is_finished = True
            return
        if name in _COMPONENTS:
            if begins and not self._component:
                self._objects = [("", Counter())]
                self._component = name
                self._component_numbers[name] += 1
                return
            if not begins and self._component == name:
                self._component = ""
                return
        if begins:
            self._objects[-1][1][name] += is_standard
            self._objects.append((name, Counter()))
        elif len(self._objects) > 1:
            self._objects.pop()

    def _read_line(self, line: str) -> None:
        session, table = self._session, self._table
        match = re.match(r"[-A-Za-z0-9.]+", line)
        if match is None:
            session.warn(f"Unrecognized line in {self._label} file")
            return
        tag, line = match[0], line[match.end() :]
        if grouped := re.fullmatch(r"([-A-Za-z0-9]+)\.(.*)", tag):
            session.set_group1(_title(grouped[1]))
            tag = grouped[2]
        elif self._component:
            session.set_group1(f"{self._component}{self._component_numbers[self._component]}")
        else:
            session.set_group1("")
        # keep the case of a name that has small letters
        name = upper_first(tag) if re.search(r"[a-z]", tag) else _title(tag)
        tag = _title(tag)
        source = self._known(tag)
        if source is not None:
            name = source.name
        elif name.startswith("X-"):
            name = name[2:3].upper() + name[3:]
        # the names of the objects around it come first
        for index in range(len(self._objects) - 2, -1, -1):
            outer = self._objects[index - 1][0]
            number = self._objects[index][1].get(outer, 0) or ""
            tag, name = f"{outer}{number}{tag}", f"{outer}{number}{name}"
        parameters, line = _card_parameters(line)
        if not line.startswith(":"):
            session.warn(f"Invalid line in {self._label} file")
            return
        line = line[1:]
        kind = parameters.get("Type", "")
        tag, name = tag + kind, name + kind
        encoding, language = parameters.get("Encoding", ""), parameters.get("Language", "")
        if data := re.match(r"data:(\w+)/(\w+);base64,", line, re.ASCII):
            suffix = _title(data[1]) + _title(data[2])
            tag, name, line, encoding = tag + suffix, name + suffix, line[data.end() :], "base64"
        info = self._entry(tag, name, source, language)
        handle_tag(session, table, tag, _card_value(line, encoding), info=info)
        for parameter in ("Geo", "Label", "Tzid"):
            if parameter in parameters:
                other = self._known(parameter)
                info = self._entry(
                    tag + parameter, name + (other.name if other else parameter), other, language
                )
                value = _card_value(parameters[parameter], "")
                handle_tag(session, table, tag + parameter, value, info=info)

    def _known(self, tag: str) -> TagInfo | None:
        choice = self._session.choose(self._table, tag) if self._table.tags(tag) else None
        return choice if isinstance(choice, TagInfo) else None

    def _entry(self, tag: str, name: str, source: TagInfo | None, language: str) -> TagInfo:
        """Source: sub GetVCardTag."""
        if entries := self._table.tags(tag):
            info = entries[0]
        elif source is None:
            if self._session.verbose is not None:
                self._session.verbose.note(f"[adding {tag}]")
            info = new_tag(self._table, tag, tag_name(name))
        else:
            properties = {
                key: value for key, value in source.properties.items() if key != "Description"
            }
            info = replace(source, tag_id=tag, name=tag_name(name), properties=properties)
            self._table.add(info)
        return info.in_language(language) if language else info


def _card_parameters(line: str) -> tuple[dict[str, str], str]:
    """Return the parameters between a name and its value, and the rest of the line."""
    parameters: dict[str, str] = {}
    while match := re.match(r";([-A-Za-z0-9]*)(=?)", line):
        name, line = _title(match[1]), line[match.end() :]
        if not match[2]:
            name, line = "Type", match[1] + line
        value = ""
        while item := re.match(r'"([^"]*)",?|([^";:,]+,?)', line):
            line = line[item.end() :]
            text = item[1] if item[1] is not None else item[2]
            value += _title(text) if name == "Type" else text
        parameters[name] = _without_escapes(parameters.get(name, "") + value)
    return parameters, line


def _without_escapes(text: str) -> str:
    return re.sub(r"\\(.)", lambda m: "\n" if m[1] in "nN" else m[1], text, flags=re.DOTALL)


def _card_value(text: str, encoding: str) -> VmValue:
    """Source: sub DecodeVCardText."""
    encoding = encoding.lower()
    if encoding in {"b", "base64"}:
        return ScalarReferenceValue(decode_base64(text))
    if encoding == "quoted-printable":
        text = re.sub(r"=([0-9a-fA-F]{2})", lambda match: chr(int(match[1], 16)), text)
    text = decode_text(text, "UTF8", "MM")
    text = re.sub(r"(\\.)|,", lambda match: match[1] or "\0", text)
    items = _without_escapes(text).split("\0")
    while len(items) > 1 and not items[-1]:
        items.pop()
    return [*items] if len(items) > 1 else items[0]


def read_card(session: Session, file: FileData, extension: str) -> bool:
    match = re.match(rb"BEGIN:(VCARD|VCALENDAR|VNOTE)\r\n", file[0:24], re.IGNORECASE)
    if match is None:
        return False
    file_type, label, table, usual, mime_type = _CARD_TYPES[match[1].decode().upper()]
    set_file_type(session, extension, file_type, mime_type, usual)
    lines: list[str] = []
    for line in file[0 : len(file)].decode("latin-1").split("\r\n"):
        # a line that starts with a space continues the one before
        if lines and line[:1] in {" ", "\t"}:
            lines[-1] += line[1:]
        else:
            lines.append(line)
    if lines[-1] == "":
        lines.pop()
    _CardReader(session, tag_table(f"{_PREFIX}VCard::{table}"), label).read(lines)
    return True


# --- HTML -------------------------------------------------------------------------------------

_CHARSETS = {
    "macintosh": "MacRoman",
    "iso-8859-1": "Latin",
    "utf-8": "UTF8",
    "windows-1252": "Latin",
}
_ELEMENT = re.compile(r"<([\w:.-]+)(.*?)>", re.ASCII | re.DOTALL)
_OFFICE_ELEMENT = re.compile(r"<([\w-]+):([\w-]+)(?:\s.*?)?>([^<]*?)</\1:\2>", re.ASCII)
_FLAGS = re.ASCII | re.DOTALL | re.IGNORECASE


def read_html(session: Session, file: FileData, extension: str) -> bool:
    """Source: HTML.pm, sub ProcessHTML."""
    start = file[0:256]
    match = re.match(rb"(?:\xef\xbb\xbf)?\s*<(!DOCTYPE\s+HTML|HTML|\?xml)", start, re.IGNORECASE)
    if match is None or not re.search(rb"<(!DOCTYPE\s+)?HTML", start, re.IGNORECASE):
        return False
    set_file_type(session, extension)
    separator = line_separator(start)
    if not separator:
        session.warn("Invalid HTML data")
        return True
    head = _html_head(file, separator)
    if head is not None:
        _HtmlReader(session, separator.decode()).read(head)
    return True


def line_separator(start: bytes) -> bytes:
    """Return what ends a line. Source: PostScript.pm, sub GetInputRecordSeparator."""
    feed, carriage = (start.find(mark) for mark in (b"\n", b"\r"))
    if feed < 0 or carriage < 0:
        return b"\n" if feed >= 0 else b"\r" if carriage >= 0 else b""
    if abs(feed - carriage) == 1:
        return b"\r\n" if feed > carriage else b"\n\r"
    return b"\r" if feed > carriage else b"\n"


def _html_head(file: FileData, separator: bytes) -> str | None:
    stream, head = Stream(file), None
    while line := stream.read_line(separator):
        if head is None:
            if match := re.search(rb"<head\b", line, re.IGNORECASE):
                head = [line[match.end() :]]
            continue
        head.append(line)
        if b"</head>" in line.lower():
            break
    return None if head is None else b"".join(head).decode("latin-1")


class _HtmlReader:
    def __init__(self, session: Session, separator: str) -> None:
        self._session = session
        self._separator = separator
        self._main = tag_table(f"{_PREFIX}HTML::Main")
        self._charset = ""

    def read(self, text: str) -> None:
        position = 0
        while match := _ELEMENT.search(text, position):
            position = match.end()
            name, attributes = match[1], match[2]
            tag, value = name.lower(), ""
            if not attributes.endswith("/"):
                closing = f"</{name}>"
                end = text.find(closing, position)
                if end >= 0:
                    value, position = text[position:end], end + len(closing)
                elif tag != "meta":
                    continue
            if tag == "meta":
                self._read_meta(attributes, value)
            elif tag == "xml":
                self._read_office_properties(value)
            elif tag == "title":
                self._store(self._main, tag, name, "", value)

    def _read_meta(self, attributes: str, value: str) -> None:
        if match := re.search(r"\bname\s*=\s*['\"]?([\w:.-]+)", attributes, _FLAGS):
            name = match[1]
        elif match := re.search(r"\bhttp-equiv\s*=\s*['\"]?([\w:.-]+)", attributes, _FLAGS):
            name = f"HTTP-equiv.{match[1]}"
        else:
            return
        content = re.search(r"\bcontent\s*=\s*(['\"])(.*?)\1", attributes, _FLAGS) or re.search(
            r"\bcontent\s*=\s*(['\"]?)([\w:.-]+)", attributes, _FLAGS
        )
        if content is None and not value:
            return
        value = content[2] if content is not None else value
        tag, group, table = name.lower(), "", self._main
        if parts := re.match(r"([\w-]+)[:.]([\w-]+)", tag, re.ASCII):
            group, tag = parts[1], parts[2]
            other = self._table_of(group)
            if other is not None:
                table = other
            else:
                tag = f"{group}.{tag}"
        self._store(table, tag, name, group, value)

    def _table_of(self, group: str) -> TagTable | None:
        info = self._session.choose(self._main, group) if self._main.tags(group) else None
        if isinstance(info, TagInfo) and info.sub_directory is not None:
            return tag_table(info.sub_directory["TagTable"])
        return None

    def _read_office_properties(self, text: str) -> None:
        if self._session.verbose is not None:
            self._session.verbose.say("Parsing XML")
        for match in _OFFICE_ELEMENT.finditer(text):
            table, tag = self._table_of(match[1]), match[2]
            if table is None:
                continue
            is_new = not table.tags(tag)
            if is_new:
                name = re.sub(
                    r"_x([0-9a-f]{4})_", lambda m: chr(int(m[1], 16)), tag, flags=re.IGNORECASE
                )
                name = re.sub(r"\s(.)", lambda m: m[1].upper(), upper_first(name))
                info = new_tag(table, tag, tag_name(name))
                if self._session.verbose is not None:
                    self._session.verbose.say(f"  [adding {tag} '{info.name}']")
            handle_tag(self._session, table, tag, unescape(self._decoded(match[3])))

    def _decoded(self, text: str) -> str:
        return decode_text(text, self._charset, "MM") if self._charset else text

    def _store(self, table: TagTable, tag: str, name: str, group: str, value: str) -> None:
        if not table.tags(tag):
            info = new_tag(
                table,
                tag,
                tag_name(re.sub(r"\W+(\w)", lambda m: m[1].upper(), name, flags=re.ASCII)),
            )
            groups = {"0": "HTML"}
            if group:
                groups["1"] = "HTTP-equiv" if group == "http-equiv" else f"HTML-{group}"
            info.properties["Groups"] = {**groups}
            if self._session.verbose is not None:
                self._session.verbose.say(f"  [adding {tag} '{name}']")
        value = re.sub(
            rf"\s*{re.escape(self._separator)}\s*", " ", self._decoded(value), flags=re.ASCII
        )
        value = unescape_html(value)
        if tag == "content-type":
            charset = re.search(r"charset=['\"]?([-\w]+)", value, re.ASCII)
            if charset is not None:
                self._charset = _CHARSETS.get(charset[1].lower(), "")
        handle_tag(self._session, table, tag, value)


def unescape_html(text: str) -> str:
    """Replace the names that HTML adds to those of XML."""

    def character(match: re.Match[str]) -> str:
        number = name2codepoint.get(match[1])
        if number is None or match[1] in {"amp", "lt", "gt", "quot"}:
            return match[0]
        return chr(number).encode().decode("latin-1")

    return unescape(re.sub(r"&(\w+);", character, text, flags=re.ASCII))


# --- Lytro ------------------------------------------------------------------------------------


def read_lytro(session: Session, file: FileData) -> bool:
    """Source: Lytro.pm, sub ProcessLFP."""
    if len(file) < 16:
        return False
    session.byte_order = "MM"
    table, verbose = tag_table(f"{_PREFIX}Lytro::Main"), session.verbose
    stream = Stream(file, 16)
    while len(head := stream.read(16)) == 16:
        size = int.from_bytes(head[12:])
        if not head.startswith(b"\x89LF"):
            session.warn("LFP format error")
            break
        if size & 0x80000000:
            session.warn("Invalid LFP segment size")
            break
        name = stream.read(80)
        if len(name) < 80:
            session.warn("Truncated LFP segment")
            break
        if verbose is not None:
            shown = name.partition(b"\0")[0].decode("latin-1")
            verbose.say(f"{head[1:4].decode('latin-1')} segment ({size} bytes, {shown})")
        if size > 20000000:
            stream.position += size
        else:
            data = stream.read(size)
            if len(data) < size:
                session.warn("Truncated LFP data")
                break
            if verbose is not None:
                verbose.dump(data, position=stream.position - size)
            text = data.decode("latin-1")
            if re.match(rb'\{\s+"', data):
                handle_tag(session, table, "JSONMetadata", text)
                _read_lytro_metadata(session, table, read_json(text, is_block=True), "")
            elif data.startswith(b"\xff\xd8\xff"):
                handle_tag(session, table, "EmbeddedImage", text)
        stream.position += -size % 16
    return True


def _read_lytro_metadata(session: Session, table: TagTable, value: Item, parent: str) -> None:
    """Source: sub ExtractTags."""
    if not isinstance(value, dict):
        session.warn("Invalid LFP metadata")
        return
    for key, content in value.items():
        tag = parent + upper_first(key)
        for item in content if isinstance(content, list) else [content]:
            if isinstance(item, dict):
                _read_lytro_metadata(session, table, item, tag)
                continue
            if not table.tags(tag):
                name = re.sub(r"[^-\w](.?)", lambda m: m[1].upper(), tag, flags=re.ASCII)
                name = name.replace("ParametersVendorContentComLytroTags", "", 1)
                is_device = name.startswith("Devices")
                name = name.removeprefix("Devices")
                if session.verbose is not None:
                    renamed = "" if name == tag else f" as {name}"
                    session.verbose.say(f"  [adding {tag}{renamed}]")
                info = new_tag(table, tag, tag_name(name))
                if not is_device:
                    info.properties["Groups"] = {"2": "Image"}
                if isinstance(content, list):
                    info.properties["List"] = "1"
            if not isinstance(item, list):
                handle_tag(session, table, tag, item)


# --- ISO images -------------------------------------------------------------------------------

_SECTOR = 2048
_LAST_DESCRIPTOR = 255


_DESCRIPTORS = {
    0: "Boot Record",
    1: "Primary Volume",
    2: "Supplementary Volume",
    3: "Volume Partition",
    255: "Terminator",
}


def read_iso(session: Session, file: FileData, extension: str) -> bool:
    """Source: ISO.pm, sub ProcessISO."""
    table = tag_table(f"{_PREFIX}ISO::Main")
    stream, found = Stream(file, 32768), False
    while len(data := stream.read(_SECTOR)) == _SECTOR:
        if not re.match(rb"[\0-\x03\xff]CD001", data):
            break
        if not found:
            set_file_type(session, extension)
            session.byte_order = "II"
            found = True
        if session.verbose is not None:
            kind = _DESCRIPTORS.get(data[0], "")
            session.verbose.say(f"Volume descriptor type {data[0]} ({kind})")
        if data[0] == _LAST_DESCRIPTOR:
            break
        entries = table.tags(str(data[0]))
        if entries and entries[0].sub_directory:
            directory = Directory(
                data=data, length=len(data), data_position=stream.position - _SECTOR
            )
            process_directory(session, directory, tag_table(entries[0].sub_directory["TagTable"]))
    return found


# --- packet captures --------------------------------------------------------------------------

_MICROSECONDS = frozenset({b"\xc3\xd4", b"\xd4\xc3"})
_PCAP = re.compile(
    rb"\xa1\xb2(\xc3\xd4|\x3c\x4d)\0.\0.|(\xd4\xc3|\x4d\x3c)\xb2\xa1.\0.\0", re.DOTALL
)
_PCAPNG = re.compile(rb"\x0a\x0d\x0d\x0a.{4}(\x1a\x2b\x3c\x4d|\x4d\x3c\x2b\x1a)", re.DOTALL)


def read_capture(session: Session, file: FileData, extension: str) -> bool:
    """Source: PCAP.pm, sub ProcessPCAP."""
    head = file[0:24]
    if len(head) < 24:
        return False
    table = tag_table(f"{_PREFIX}PCAP::Main")
    if head.startswith(b"GMBU\0\x02"):
        set_file_type(session, "", "CAP", "application/octet-stream", "cap")
        _read_network_monitor(session, table, file, head)
        return True
    if match := _PCAP.match(head):
        file_type, version_at, is_big = "PCAP", 4, head[0] == 0xA1
        is_exact = (match[1] or match[2]) not in _MICROSECONDS
        session.fields["TSResol"] = 1e-9 if is_exact else 1e-6
    elif match := _PCAPNG.match(head):
        file_type, version_at, is_big = "PCAPNG", 12, match[1][0] == 0x1A
    else:
        return False
    set_file_type(session, extension, file_type)
    order = session.byte_order = "MM" if is_big else "II"
    major, minor = (get_integer(head, version_at + at, 2, order) for at in (0, 2))
    handle_tag(session, table, "PCAPVersion", f"{file_type} {major}.{minor}")
    handle_tag(session, table, "ByteOrder", order)
    if file_type == "PCAPNG":
        _read_capture_options(session, table, Stream(file, 24))
        return True
    handle_tag(session, table, "LinkType", get_integer(head, 22, 2, order))
    time = file[24:32]
    if len(time) < 8:
        session.warn("Truncated PCAP file")
        return True
    resolution = 1e-9 if is_exact else 1e-6
    seconds = get_integer(time, 0, 4, order) + get_integer(time, 4, 4, order) * resolution
    handle_tag(session, table, "TimeStamp", seconds)
    return True


def _read_network_monitor(session: Session, table: TagTable, file: FileData, head: bytes) -> None:
    kind, year, month, _weekday, day, hour, minute, second, fraction = (
        get_integer(head, at, 2, "II") for at in range(6, 24, 2)
    )
    session.fields["WindowsTS"] = "1"
    handle_tag(session, table, "LinkType", kind)
    time = f"{hour:02d}:{minute:02d}:{second:02d}.{fraction:03d}"
    handle_tag(session, table, "TimeStamp", f"{year:04d}:{month:02d}:{day:02d} {time}")
    place = file[40:48]
    position, size = get_integer(place, 0, 4, "II"), get_integer(place, 4, 4, "II")
    comment = file[position : position + size]
    if len(place) == 8 and size < 1024 and len(comment) == size:
        handle_tag(session, table, "1", comment.decode("latin-1"))


def _read_capture_options(session: Session, table: TagTable, stream: Stream) -> None:
    order, block = session.byte_order, "SHB"
    while len(head := stream.read(4)) == 4:
        option, size = get_integer(head, 0, 2, order), get_integer(head, 2, 2, order)
        if option:
            position = stream.position
            data = stream.read(size + 3 & 0xFFFC)
            if len(data) < size + 3 & 0xFFFC:
                session.warn(f"Error reading {block} options")
                return
            tag = str(option) if table.tags(str(option)) else f"{block}-{option}"
            if not table.tags(tag):
                if session.verbose is not None:
                    session.verbose.note(f"[adding {tag}]")
                new_tag(table, tag, tag_name(tag))
            handle_tag(session, table, tag, data=data, size=size, data_position=position)
            continue
        # after the options of a block, the next one starts
        data = stream.read(20)
        kind = get_integer(data, 4, 4, order)
        if len(data) < 20:
            return
        if kind == 1:
            handle_tag(session, table, "LinkType", get_integer(data, 12, 2, order))
            block = "IDB"
            continue
        resolution = session.fields.get("TSResol")
        low = stream.read(4)
        if kind == 6 and len(low) == 4 and isinstance(resolution, (str, int, float)):
            offset = float(session.text("TSOff") or 0)

            ticks = 4294967296 * get_integer(data, 16, 4, order) + get_integer(low, 0, 4, order)
            handle_tag(session, table, "TimeStamp", ticks * float(resolution) + offset)
        return
