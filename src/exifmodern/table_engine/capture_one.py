"""The settings of Capture One, which are XML, alone and in EIP files.

Source: ../exiftool/lib/Image/ExifTool/CaptureOne.pm.
"""

from __future__ import annotations

lazy import re

lazy from exifmodern.table_engine.directories import handle_tag
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable, new_tag_info, tag_name, tag_table
lazy from exifmodern.table_engine.values import FileData
lazy from exifmodern.table_engine.xml_files import read_xml_file
lazy from exifmodern.table_engine.xmp import Attributes, unescape

SETTINGS_TABLE = "Image::ExifTool::CaptureOne::Main"


def read_settings_file(session: Session, file: FileData, extension: str) -> bool:
    """Source: sub ProcessCOS."""
    table = tag_table(SETTINGS_TABLE)
    # here the type is told by the reader of XML, which is one directory further
    with session.directory("", in_path=False):
        if session.verbose is not None:
            session.verbose.enter()
        return read_xml_file(
            session, file, extension, table=table, found=store_setting, adjust=adjust_setting
        )


def adjust_setting(
    name: str, names: list[str], attributes: Attributes, text: str
) -> tuple[str, str | None]:
    """Use the attributes K and V as name and value. Source: CaptureOne.pm, HandleCOSAttrs."""
    if text or not {"K", "V"} <= attributes.keys():
        return name, None
    names.remove("K")
    names.remove("V")
    return attributes.pop("K"), attributes.pop("V")


def store_setting(
    session: Session, table: TagTable, properties: list[str], text: str, _attributes: Attributes
) -> bool:
    tag = properties[-1] if properties else ""
    if not tag:
        return False
    info = next(iter(table.tags(tag)), None)
    if info is None:
        if session.verbose is not None:
            session.verbose.say(f"  | [adding {tag}]")
        info = new_tag_info(table, tag, tag_name(tag))
        if re.search(r"Date(?![a-z])", tag):
            info = new_tag_info(
                table,
                tag,
                tag_name(tag),
                value_conv="Image::ExifTool::XMP::ConvertXMPDate($val,1)",
                print_conv="$self->ConvertDateTime($val)",
            )
            info.properties["Groups"] = {"2": "Time"}
        table.add(info)
    handle_tag(session, table, tag, unescape(text), info=info)
    return False
