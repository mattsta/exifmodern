"""Read programs and libraries of Windows, macOS and Unix, scripts, and CHM files.

Source: ../exiftool/lib/Image/ExifTool/EXE.pm.
"""

from __future__ import annotations

lazy import re
lazy from dataclasses import replace

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import (
    Directory,
    handle_tag,
    new_tag,
    process_directory,
)
lazy from exifmodern.table_engine.file_types import override_file_type, set_file_type
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.structured_data import process_json
lazy from exifmodern.table_engine.tables import Lookup, TagTable, name_from_id, tag_table
lazy from exifmodern.table_engine.values import FileData, get_integer

_PREFIX = "Image::ExifTool::EXE::"
_HEADER_SIZE = 0x40
_SCRIPT = re.compile(rb"#!\s*/\S*bin/(\w+)")
_LANGUAGE = re.compile(rb"\b(perl|python|ruby|php)\b")
_SCRIPT_EXTENSIONS = {"perl": "pl", "python": "py", "ruby": "rb", "php": "php"}


def read_executable(session: Session, file: FileData, extension: str) -> bool:
    """Source: sub ProcessEXE."""
    head = file[0:_HEADER_SIZE]
    if head.startswith(b"MZ") and len(head) == _HEADER_SIZE:
        _read_dos(session, file, extension, head)
    elif len(head) > 12 and (head.startswith(_FAT_MAGIC) or head[:4] in _MACH_KINDS):
        _read_mach(session, file, extension, head)
    elif head.startswith(b"Joy!peff") and len(head) > 12:
        set_file_type(session, extension, "Classic MacOS executable", usual="")
        session.byte_order = "MM"
        _read_table(session, "PEF", head, 0)
    elif head.startswith(b"\x7fELF") and len(head) >= 16:
        _read_elf(session, file, extension, head)
    elif head.startswith(b"!<arch>\n"):
        _read_archive(session, file, extension)
    elif match := _SCRIPT.match(head):
        program = match[1].decode("latin-1")
        if program == "env" and (language := _LANGUAGE.search(head)):
            program = language[1].decode()
        usual = _SCRIPT_EXTENSIONS.get(program, "sh" if program.endswith("sh") else "")
        set_file_type(session, extension, f"{program} script", f"text/x-{program}", usual)
    else:
        return False
    return True


def read_help_file(session: Session, file: FileData, extension: str) -> bool:
    """Source: sub ProcessCHM."""
    head = file[0:56]
    if len(head) < 56:
        return False
    set_file_type(session, extension)
    session.byte_order = "II"
    _read_table(session, "CHM", head, 0)
    return True


def _read_table(session: Session, name: str, data: bytes, position: int, start: int = 0) -> None:
    directory = Directory(
        data=data,
        start=start,
        length=len(data) - start,
        data_position=position,
        may_repeat=True,
    )
    process_directory(session, directory, tag_table(f"{_PREFIX}{name}"))


# --- Windows --------------------------------------------------------------------------------------

_LIBRARY_FLAG = 0x2000
_PE_MAGICS = frozenset({0x107, 0x10B, 0x20B})
_LONG_MAGIC = 0x20B
_MAX_DEBUG_SIZE = 2800
_MAX_PACKAGE_SIZE = 10_000_000
_CODE_VIEW, _MISC, _REPRODUCIBLE = 2, 4, 16


def _read_dos(session: Session, file: FileData, extension: str, head: bytes) -> None:
    session.byte_order = "II"
    last_page, pages = get_integer(head, 2, 2, "II"), get_integer(head, 4, 2, "II")
    if (pages - bool(last_page)) * 512 + last_page < _HEADER_SIZE:
        session.warn("Invalid file size in DOS header")
    position = get_integer(head, 60, 4, "II")
    header = file[position : position + _HEADER_SIZE]
    match header[:2]:
        case b"NE":
            kind = "DLL" if len(header) > 12 and header[12] & 0x80 else "EXE"
            set_file_type(session, extension, f"Win16 {kind}", usual=kind)
        case b"PE":
            _WindowsReader(session, file).read(extension, position, header)
        case b"LE":
            set_file_type(session, extension, "Virtual Device Driver", usual="386")
        case _:
            set_file_type(session, extension, "DOS EXE", usual="exe")


@dataclass(frozen=True, slots=True)
class _Section:
    """A part of a program: where it is in the file, and in memory."""

    position: int
    size: int
    address: int


class _WindowsReader:
    def __init__(self, session: Session, file: FileData) -> None:
        self._session = session
        self._file = file
        self._sections: list[_Section] = []
        self._has_version = False
        # whether the resource that is being read is that one
        self._is_version = False

    def read(self, extension: str, position: int, header: bytes) -> None:
        session = self._session
        header = header.ljust(24, b"\0")
        machine, flags = get_integer(header, 4, 2, "II"), get_integer(header, 22, 2, "II")
        names = tag_table(f"{_PREFIX}Main").tags("0")[0].print_conv
        name = names.entries.get(str(machine), "") if isinstance(names, Lookup) else ""
        kind = "DLL" if flags & _LIBRARY_FLAG else "EXE"
        set_file_type(session, extension, f"Win{'64' if '64' in name else '32'} {kind}", usual=kind)
        size = get_integer(header, 20, 2, "II") + 24
        magic, end = 0, position + _HEADER_SIZE
        # ExifTool takes the first header for as long as it can be, even if the file ends before
        shown_position = min(len(self._file), position + max(size, _HEADER_SIZE)) - _HEADER_SIZE
        if size > _HEADER_SIZE:
            data = self._file[position : position + size]
            if len(data) == size:
                header, end = data, position + size
                shown_position = position
                magic = get_integer(header, 24, 2, "II")
                if magic not in _PE_MAGICS:
                    session.warn("Unknown PE magic number")
                    return
            else:
                session.warn("Error reading optional header")
        _read_table(session, "Main", header, shown_position, 4)
        self._read_sections(end, get_integer(header, 6, 2, "II"))
        entry = 184 if magic == _LONG_MAGIC else 168
        if self._sections and len(header) >= entry + 8 and magic in {0x10B, _LONG_MAGIC}:
            address, length = (get_integer(header, entry + at, 4, "II") for at in (0, 4))
            if address and length < _MAX_DEBUG_SIZE:
                self._read_debug_data(self._position_of(address), length)

    def _position_of(self, address: int) -> int:
        """Return where something in memory is in the file. Source: sub GetFileOffset."""
        for section in self._sections:
            if section.address <= address < section.address + section.size:
                return address + section.position - section.address
        return 0

    def _read_sections(self, position: int, count: int) -> None:
        """Source: sub ProcessPEDict."""
        data = self._file[position : position + 40 * count]
        if len(data) < 40 * count:
            return
        resources: int | None = None
        has_resources = False
        for start in range(0, len(data), 40):
            address, size, place = (get_integer(data, start + at, 4, "II") for at in (12, 16, 20))
            self._sections.append(_Section(place, size, address))
            name = data[start : start + 8]
            if name == b".pkgnote" and size < _MAX_PACKAGE_SIZE:
                note = self._file[place : place + size]
                if len(note) == size:
                    _read_package(self._session, note.partition(b"\0")[0])
            elif name == b".rsrc\0\0\0" and not has_resources:
                resources, has_resources = place, True
            elif name == b".text\0\0\0" and resources is None:
                resources = place
        if resources is not None and not self._read_resources(resources, 0, 0):
            self._session.warn("Error processing PE resources")

    def _read_resources(self, base: int, start: int, level: int) -> bool:
        """Source: sub ProcessPEResources."""
        file, position = self._file, base + start
        head = file[position : position + 16]
        if level > 10 or len(head) < 16:
            return False
        count = get_integer(head, 12, 2, "II") + get_integer(head, 14, 2, "II")
        entries = file[position + 16 : position + 16 + count * 8]
        if count > 10000 or len(entries) < count * 8:
            return False
        for entry in range(0, len(entries), 8):
            name, place = (get_integer(entries, entry + at, 4, "II") for at in (0, 4))
            if not level:
                if self._session.verbose is not None:
                    kind = _RESOURCE_TYPES.get(name) or f"Unknown (0x{name:x})"
                    self._session.verbose.say(f"{kind} resource:")
                elif name != _VERSION_RESOURCE:
                    continue
                self._is_version = name == _VERSION_RESOURCE
            if place & 0x80000000:
                if not self._read_resources(base, place & 0x7FFFFFFF, level + 1):
                    return False
            elif level == 2 and self._is_version and not self._has_version:
                info = file[base + place : base + place + 16]
                if len(info) < 16:
                    return False
                address, length = get_integer(info, 0, 4, "II"), get_integer(info, 4, 4, "II")
                offset = self._position_of(address)
                data = file[offset : offset + length] if offset else b""
                if not offset or len(data) < length:
                    return False
                if not _read_version(self._session, data):
                    self._session.warn("Possibly corrupt Version resource")
                self._has_version = True
        return True

    def _read_debug_data(self, position: int, length: int) -> None:
        session, file = self._session, self._file
        entries = file[position : position + length]
        if not position or len(entries) < length:
            return
        starts = range(0, length - 27, 28)
        if any(get_integer(entries, start + 12, 4, "II") == _REPRODUCIBLE for start in starts):
            # the times are digests then, so that building a program again gives the same file
            session.fields["ImageTypeRepro"] = "1"
            if (shown := session.tags.get("TimeStamp")) is not None:
                shown.info = replace(tag_table(f"{_PREFIX}Main").tags("2")[1], name="TimeStamp")
        for start in starts:
            kind, size, place = (get_integer(entries, start + at, 4, "II") for at in (12, 16, 24))
            if kind not in {_CODE_VIEW, _MISC} or size >= 10000:
                continue
            data = file[place : place + size]
            if len(data) < size:
                continue
            if kind == _CODE_VIEW:
                if data[:4] in {b"RSDS", b"NB10"}:
                    # the time is that of the list of debug data
                    timed = entries[start + 4 : start + 8] + data[4:]
                    _read_table(session, f"Debug{data[:4].decode()}", timed, place)
            elif size > 12:
                name = data[12:].decode("latin-1")
                if get_integer(data, 8, 4, "II"):
                    name = decode_text(name, "UTF16", session.byte_order)
                table = tag_table(f"{_PREFIX}Misc")
                text = name.partition("\0")[0]
                handle_tag(session, table, "12", text, data=data, data_position=place)


_VERSION_RESOURCE = 16
_RESOURCE_TYPES = {
    1: "Cursor",
    2: "Bitmap",
    3: "Icon",
    4: "Menu",
    5: "Dialog",
    6: "String",
    7: "Font Dir",
    8: "Font",
    9: "Accelerator",
    10: "RC Data",
    11: "Message Table",
    12: "Group Cursor",
    14: "Group Icon",
    16: "Version",
    17: "Dialog Include",
    19: "Plug-n-Play",
    20: "VxD",
    21: "Animated Cursor",
    22: "Animated Icon",
    23: "HTML",
    24: "Manifest",
}


def _read_wide_text(data: bytes, position: int, end: int) -> tuple[str, int]:
    """Return a text that ends with a zero, and what comes after it. Source: sub ReadUnicodeStr."""
    end, text = min(end, len(data)), b""
    while position + 2 <= end:
        character = data[position : position + 2]
        position += 2
        if character == b"\0\0":
            break
        text += character
    return text.decode("latin-1"), position + (2 if position & 3 else 0)


def _plain_text(data: bytes, position: int, end: int) -> tuple[str, int]:
    text, position = _read_wide_text(data, position, end)
    wide = text.encode("latin-1").decode("utf-16-le", "replace")
    return wide.encode("utf-8", "replace").decode("latin-1"), position


def _read_version(session: Session, data: bytes) -> bool:
    """Source: sub ProcessPEVersion."""
    position, end, is_first = 0, len(data), True
    while (position := (position + 3) & ~3) + 6 <= end:
        length, size = (get_integer(data, position + at, 2, "II") for at in (0, 2))
        if position + length > end or not (length or size):
            return False
        name, start = _plain_text(data, position + 6, position + length)
        if start + size > end:
            return False
        if is_first and name != "VS_VERSION_INFO":
            session.warn("Invalid Version Info block")
            return False
        is_first = False
        if name == "VS_VERSION_INFO":
            directory = Directory(data=data, start=start, length=size, may_repeat=True)
            process_directory(session, directory, tag_table(f"{_PREFIX}PEVersion"))
            position = start + size
        elif name == "StringFileInfo" and not size:
            position += length
            if not _read_version_texts(session, data, start, position):
                return False
        else:
            position += length + size
    return True


def _read_version_texts(session: Session, data: bytes, position: int, end: int) -> bool:
    table, is_first = tag_table(f"{_PREFIX}PEString"), True
    while position + 6 < end:
        length, size = (get_integer(data, position + at, 2, "II") for at in (0, 2))
        if not length:
            session.warn("Invalid PEString entry")
            break
        entry_end = position + length
        if entry_end > len(data):
            return False
        tag, position = _plain_text(data, position + 6, entry_end)
        if is_first:
            is_first = False
            handle_tag(session, table, "LanguageCode", tag[:4].upper())
            if character_set := tag[4:].upper():
                handle_tag(session, table, "CharacterSet", character_set)
            continue
        text = ""
        if size:
            wide, position = _read_wide_text(data, position, entry_end)
            text = decode_text(wide, "UTF16", "II")
        if not table.tags(tag):
            if session.verbose is not None:
                session.verbose.note(f"[adding {tag}]")
            new_tag(table, tag, name_from_id(tag))
        handle_tag(session, table, tag, text)
        position = (entry_end + 3) & ~3
    return True


# --- macOS and Unix -------------------------------------------------------------------------------

_FAT_MAGIC = b"\xca\xfe\xba\xbe"
_MACH_KINDS = {
    b"\xfe\xed\xfa\xce": ("32 bit", "Big endian"),
    b"\xce\xfa\xed\xfe": ("32 bit", "Little endian"),
    b"\xfe\xed\xfa\xcf": ("64 bit", "Big endian"),
    b"\xcf\xfa\xed\xfe": ("64 bit", "Little endian"),
}
_MACH_TYPES = {
    1: ("object file", "O"),
    6: ("dynamic link library", "DYLIB"),
    8: ("dynamic bound bundle", "DYLIB"),
    9: ("dynamic link library stub", "DYLIB"),
}
_ELF_TYPES = {"1": ("ELF object file", "O"), "3": ("ELF shared library", "SO")}
# files with a higher "number of architectures" are Java programs
_MAX_ARCHITECTURES = 30
_MAX_MEMBERS = 10


def _signed(data: bytes, position: int, session: Session) -> int:
    number = get_integer(data, position, 4, session.byte_order)
    return number - (1 << 32) if number >= 1 << 31 else number


def _name_mach_type(session: Session, kind: int, prefix: str = "") -> None:
    """Source: sub MachOverride."""
    if known := _MACH_TYPES.get(kind):
        override_file_type(session, f"Mach-O {prefix}{known[0]}", usual=known[1])


def _read_mach_header(session: Session, data: bytes, *, is_library: bool) -> bool:
    """Source: sub ExtractMachTags."""
    kind = _MACH_KINDS.get(data[:4])
    if kind is None:
        return False
    table = tag_table(f"{_PREFIX}MachO")
    session.byte_order = "II" if kind[1].startswith("Little") else "MM"
    data = data.ljust(28, b"\0")
    processor, model = _signed(data, 4, session), _signed(data, 8, session)
    values: dict[str, str | int] = {
        "0": kind[0],
        "1": kind[1],
        "3": processor,
        "4": f"{processor} {model}",
    }
    if not is_library:
        values["5"] = get_integer(data, 12, 4, session.byte_order)
        values["6"] = get_integer(data, 24, 4, session.byte_order)
    for tag, value in values.items():
        handle_tag(session, table, tag, value)
    if is_library:
        override_file_type(session, "Mach-O static library", usual="A")
    else:
        _name_mach_type(session, get_integer(data, 12, 4, session.byte_order))
    return True


def _read_mach(session: Session, file: FileData, extension: str, head: bytes) -> None:
    if not head.startswith(_FAT_MAGIC):
        if len(head) >= 16:
            set_file_type(session, extension, "Mach-O executable", usual="")
            _read_mach_header(session, head, is_library=False)
        return
    session.byte_order = "MM"
    count = get_integer(head, 4, 4, "MM")
    if count > _MAX_ARCHITECTURES:
        mime_type = "application/java-byte-code"
        set_file_type(session, extension, "Java bytecode", mime_type, "class")
        return
    set_file_type(session, extension, "Mach-O fat binary executable", usual="")
    data = file[0 : max(_HEADER_SIZE, 8 + count * 20)]
    if len(data) < 8 + count * 20:
        session.warn("Error reading fat-arch headers")
        return
    table = tag_table(f"{_PREFIX}MachO")
    handle_tag(session, table, "2", count)
    for start in range(8, 8 + count * 20, 20):
        processor, model = _signed(data, start, session), _signed(data, start + 4, session)
        handle_tag(session, table, "3", processor)
        handle_tag(session, table, "4", f"{processor} {model}")
    offset = get_integer(data.ljust(20, b"\0"), 16, 4, "MM")
    header = file[offset : offset + 16]
    if len(header) < 16:
        session.warn("Error reading file")
    elif header[:4] in _MACH_KINDS:
        session.byte_order = "MM" if header.startswith(b"\xfe\xed") else "II"
        kind = get_integer(header, 12, 4, session.byte_order)
        handle_tag(session, table, "5", kind)
        _name_mach_type(session, kind, "fat ")
    elif header.startswith(b"!<arch>\n"):
        handle_tag(session, table, "5", -1)
        override_file_type(session, "Mach-O fat static library", usual="A")
    else:
        session.warn("Unrecognized object file type")


@dataclass(frozen=True, slots=True)
class _ElfClass:
    """Where the fields of a file for 32 or 64 bits are. Its addresses have that size."""

    header_size: int
    section_size: int
    address_size: int
    # in the header: the address of the sections, and their size, number, and that of their names
    sections_at: int
    counts_at: int
    # in the header of a section: its address and size, and the section that it links to
    address_at: int
    size_at: int
    link_at: int


_ELF_CLASSES = {
    1: _ElfClass(52, 40, 4, sections_at=32, counts_at=46, address_at=16, size_at=20, link_at=24),
    2: _ElfClass(64, 64, 8, sections_at=40, counts_at=58, address_at=24, size_at=32, link_at=40),
}
_NOTE_SECTION = 7
# where a file can be read, even if it is shorter
_LAST_POSITION = (1 << 63) - 1
_NAMES_ELSEWHERE = 0xFFFF
_PACKAGE_SECTION = b".note.package\0"
_PACKAGE_NOTE, _PACKAGE_OWNER = 0xCAFE1A7E, b"FDO\0"


@dataclass(frozen=True, slots=True)
class _ElfSection:
    name_at: int
    kind: int
    address: int
    size: int


def _read_elf(session: Session, file: FileData, extension: str, head: bytes) -> None:
    set_file_type(session, extension, "ELF executable", usual="")
    if not _read_elf_header(session, file, head):
        session.warn("Error processing ELF metadata")


def _read_elf_header(session: Session, file: FileData, head: bytes) -> bool:
    """Source: sub ProcessELF."""
    layout = _ELF_CLASSES.get(head[4])
    if layout is None or head[5] not in {1, 2}:
        return False
    session.byte_order = "II" if head[5] == 1 else "MM"
    if len(head) < layout.header_size:
        return False
    header = Directory(data=head, length=layout.header_size, may_repeat=True)
    process_directory(session, header, tag_table(f"{_PREFIX}ELF"))
    kind = session.tags.get("ObjectFileType")
    if kind is not None and (known := _ELF_TYPES.get(str(kind.raw))):
        override_file_type(session, known[0], usual=known[1])
    sections = _elf_sections(session, file, head, layout)
    if sections is None:
        return False
    names, sections = sections[0], sections[1:]
    all_names = _elf_section_data(file, names)
    if all_names is None:
        return False
    for section in sections:
        if section.kind != _NOTE_SECTION or not all_names.startswith(
            _PACKAGE_SECTION, section.name_at
        ):
            continue
        notes = _elf_section_data(file, section)
        if notes is None or not _read_elf_notes(session, notes):
            return False
    return True


def _elf_sections(
    session: Session, file: FileData, head: bytes, layout: _ElfClass
) -> list[_ElfSection] | None:
    """Return the section with the names, and then all sections, or ``None`` if one is cut off."""
    order = session.byte_order
    start = get_integer(head, layout.sections_at, layout.address_size, order)
    size, count, names = (get_integer(head, layout.counts_at + at, 2, order) for at in (0, 2, 4))
    first = file[start : start + size]
    if not start or size < layout.section_size or len(first) < size:
        return None
    # numbers that are too large for the header are in the first section
    count = count or get_integer(first, layout.size_at, layout.address_size, order)
    if names == _NAMES_ELSEWHERE:
        names = get_integer(first, layout.link_at, 4, order)
    if names >= count or start + count * size > len(file):
        return None
    table = file[start : start + count * size]
    sections = [
        _ElfSection(
            get_integer(table, at, 4, order),
            get_integer(table, at + 4, 4, order),
            get_integer(table, at + layout.address_at, layout.address_size, order),
            get_integer(table, at + layout.size_at, layout.address_size, order),
        )
        for at in range(0, len(table), size)
    ]
    return [sections[names], *sections]


def _elf_section_data(file: FileData, section: _ElfSection) -> bytes | None:
    """Return the content of a section, or ``None`` if it is not in the file."""
    if section.address > _LAST_POSITION:
        return None
    end = section.address + section.size
    return file[section.address : end] if not section.size or end <= len(file) else None


def _read_elf_notes(session: Session, notes: bytes) -> bool:
    """Read what is told of a package. Returns ``False`` if a note is cut off."""
    position = 0
    while position + 12 <= len(notes):
        name_size, size, kind = (
            get_integer(notes, position + at, 4, session.byte_order) for at in (0, 4, 8)
        )
        name_at = position + 12
        start = name_at + (name_size + 3 & ~3)
        position = start + (size + 3 & ~3)
        if position > len(notes):
            return False
        if kind != _PACKAGE_NOTE or notes[name_at : name_at + name_size] != _PACKAGE_OWNER:
            continue
        # the text has to end with a zero
        text, zeros = re.subn(rb"\0+(?=\n?\Z)", b"", notes[start : start + size], count=1)
        if zeros:
            _read_package(session, text)
    return True


def _read_package(session: Session, text: bytes) -> None:
    """Read what a Linux distribution tells of the package that a program is from, in JSON."""
    directory = Directory(data=text, length=len(text), name="UAPI8", may_repeat=True)
    process_directory(session, directory, tag_table(f"{_PREFIX}UAPI8"))


def process_package(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessUAPI8."""
    is_read = process_json(session, directory, table)
    if not is_read:
        session.warn("UAPI.8 JSON format error")
    return is_read


def _read_archive(session: Session, file: FileData, extension: str) -> None:
    set_file_type(session, extension, "Static library", usual="A")
    position = 8
    for index in range(_MAX_MEMBERS):
        head = file[position : position + 60]
        if len(head) < 60:
            return
        if head[58:] != b"`\n":
            session.warn("Invalid archive header")
            return
        if not index:
            _read_table(session, "AR", head, position)
        start = position + 60
        if match := re.match(rb"#1/(\d+) *$", head[:16]):
            length = int(match[1])
            if length > 256:
                session.warn("Invalid extended archive name length")
                return
            if len(file[start : start + length]) < length:
                session.warn("Error reading archive name")
                return
            start += length
        size = re.match(rb"\d+", head[48:58])
        data = file[start : start + 28]
        if size is None or len(data) < 28 or _read_mach_header(session, data, is_library=True):
            return
        position += 60 + int(size[0])
        position += position & 1
