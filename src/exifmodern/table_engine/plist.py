"""Read Apple property lists.

Source: ../exiftool/lib/Image/ExifTool/PLIST.pm.
"""

from __future__ import annotations

lazy import re
lazy import zlib

lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ArrayReferenceValue,
    ScalarReferenceValue,
    VmScalar,
    VmValue,
)
lazy from exifmodern.safe_expression.vm import perl_string
lazy from exifmodern.table_engine.binary_plist import BinaryPlist
lazy from exifmodern.table_engine.charsets import decode_text
lazy from exifmodern.table_engine.directories import Directory, handle_tag
lazy from exifmodern.table_engine.file_types import override_file_type
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.structured_data import process_json
lazy from exifmodern.table_engine.tables import (
    Lookup,
    TagInfo,
    TagTable,
    new_tag_info,
    tag_name,
    tag_table,
)
lazy from exifmodern.table_engine.values import StructureItem
lazy from exifmodern.table_engine.xmp import (
    Attributes,
    XmlReader,
    convert_date,
    decode_base64,
    decode_packet,
    unescape,
)

_MAX_DEPTH = 50
_MAX_INFLATED = 0x4000000


def read_binary_plist(session: Session, data: bytes, table: TagTable) -> StructureItem:
    """Store the values of a list, and return the one at the top if that has no keys.

    The result is ``None`` if there is no list. Source: sub ProcessBinaryPLIST.
    """
    if session.verbose is not None:
        session.verbose.directory("Binary PLIST")

    def store(tag: str, value: StructureItem, has_date: bool) -> None:
        # with -U, a number has a name like any unknown tag, and stays in the table with it
        if not table.tags(tag):
            session.choose(table, tag)
        info = _plist_tag(session, table, tag, is_date=has_date)
        handle_tag(session, table, tag, plist_value(value), info=info)

    reads_large_data = session.has_option("Binary")
    return BinaryPlist(data, store, session.warn, reads_large_data).read()


def plist_value(value: StructureItem) -> VmValue:
    """Return a value that is no structure."""
    if isinstance(value, dict):
        return serialize(value)
    if isinstance(value, list):
        return [_item(item) for item in value]
    return value


def _item(value: StructureItem) -> VmScalar:
    if isinstance(value, list):
        return ArrayReferenceValue([_item(item) for item in value])
    return serialize(value) if isinstance(value, dict) else value


def _plist_tag(session: Session, table: TagTable, tag: str, *, is_date: bool) -> TagInfo:
    """Return the entry of a tag, which most lists define themselves."""
    if entries := table.tags(tag):
        info = entries[0]
    else:
        if session.verbose is not None:
            session.verbose.note(f"[adding {tag}]")
        name = re.sub(r"^MetaDataList//", "", tag)
        name = re.sub(r"//name$", "", name, count=1)
        name = re.sub(r"([^A-Za-z])([a-z])", lambda match: match[1] + match[2].upper(), name)
        conversion = "$self->ConvertDateTime($val)" if is_date else None
        info = new_tag_info(table, tag, tag_name(name), print_conv=conversion)
        info.properties["List"] = "1"
        if is_date:
            info.properties["Groups"] = {"2": "Time"}
        table.add(info)
    if session.last_plist_tag is not info:
        # a tag that occurs again later is no list
        session.end_lists()
        session.last_plist_tag = info
    return info


def found_xml_property(
    session: Session, table: TagTable, properties: list[str], text: str, _attributes: Attributes
) -> bool:
    """Store a property of a list in XML. Source: sub FoundTag."""
    if not properties:
        return False
    keys, name = session.plist_keys, properties[-1]
    if (verbose := session.verbose) is not None:
        verbose.note(f"[{'/'.join(properties)} = {verbose.printable(text)}]", above=1)
    text = unescape(text)
    value: VmScalar = text
    if name not in {"data", "date"}:
        value = text = decode_text(text, "UTF8", "MM")
    match name:
        case "data":
            if re.fullmatch(r"(?:[0-9a-f]{2})+", text):
                value = ScalarReferenceValue(bytes.fromhex(text).decode("latin-1"))
            else:
                value = ScalarReferenceValue(decode_base64(text))
        case "date":
            value = convert_date(text)
        case "true" | "false":
            value = name.capitalize()
        case "key":
            level = max(len(properties) - 3, 0)
            keys[level:] = [text]
            while len(keys) <= level:
                keys.insert(0, "")
            return False
        case _:
            pass
    if not keys:
        return False
    tag = "/".join(keys)
    info = _plist_tag(session, table, tag, is_date=name == "date")
    if tag == "adjustmentBaseVersion" and session.text("FILE_TYPE") == "XMP":
        override_file_type(session, "AAE")
    if info.has("CompressedPLIST") and isinstance(value, ScalarReferenceValue):
        value = _inflated(value)
    handle_tag(session, table, tag, value, info=info)
    return True


def _inflated(value: ScalarReferenceValue) -> ScalarReferenceValue:
    """Return the content of compressed data, or the data itself if it is something else."""
    data = perl_string(value.value).encode("latin-1")
    if data.startswith(b"bplist00"):
        return value
    inflater = zlib.decompressobj(-zlib.MAX_WBITS)
    try:
        content = inflater.decompress(data, _MAX_INFLATED)
    except zlib.error:
        return value
    is_complete = inflater.eof or len(content) == _MAX_INFLATED
    return ScalarReferenceValue(content.decode("latin-1")) if is_complete else value


def process_binary_plist(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read a list inside maker notes."""
    end = directory.start + directory.length
    order = session.byte_order
    was_read = read_binary_plist(session, directory.data[directory.start : end], table) is not None
    session.byte_order = order
    return was_read


def process_plist(session: Session, directory: Directory, table: TagTable) -> bool:
    """Read a list in either form. Source: sub ProcessPLIST."""
    data = directory.data[directory.start : directory.start + directory.length]
    if data.startswith(b"bplist0"):
        group, order = session.group1, session.byte_order
        session.set_group1("PLIST")
        table = tag_table("Image::ExifTool::PLIST::Main")
        if read_binary_plist(session, data, table) is None:
            session.add_extra_tag("Error", "Error reading binary PLIST file")
        session.set_group1(group)
        session.byte_order = order
        return True
    if data.startswith(b"<"):
        session.plist_keys = []
        text = decode_packet(session, data, table)
        return XmlReader(session, table, found=found_xml_property).read(text) > 0
    if data.startswith(b'{"'):
        # edits of Apple Photos, such as a crop
        return process_json(session, directory, tag_table("Image::ExifTool::JSON::Main"))
    return False


def convert_plist(text: str, _lookup: Lookup | None) -> VmValue:
    """Source: Apple.pm, sub ConvertPLIST."""
    return plist_value(BinaryPlist(text.encode("latin-1")).read())


def serialize(value: StructureItem, closing: str = "", depth: int = 0) -> str:
    """Print a structure the way ExifTool does: ``{a=1,b=[2,3]}``.

    Source: XMPStruct.pl, sub SerializeStruct.
    """
    if depth > _MAX_DEPTH:
        return ""  # damaged lists can contain themselves
    if isinstance(value, dict):
        fields = (f"{key}={serialize(value[key], '}', depth + 1)}" for key in sorted(value))
        return "{" + ",".join(fields) + "}"
    if isinstance(value, list):
        return "[" + ",".join(serialize(item, "]", depth + 1) for item in value) + "]"
    text = perl_string(value.value if isinstance(value, ScalarReferenceValue) else value)
    text = re.sub(rf"([{re.escape(closing)},|])", r"|\1", text)
    return re.sub(r"^([\s\[{])", r"|\1", text)
