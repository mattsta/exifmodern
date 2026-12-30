"""Read SEAL, a signature in XML that shows who made a file, and that nobody changed it.

Source: ../exiftool/lib/Image/ExifTool/XMP2.pl, subs ProcessSEAL and FoundSEAL.
"""

from __future__ import annotations

lazy from exifmodern.table_engine.directories import Directory, process_directory
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagTable, tag_table
lazy from exifmodern.table_engine.xmp import Attributes, XmlReader, process_xmp

_TABLE = "Image::ExifTool::XMP::SEAL"
_CONTAINER = "seal"


class _SealReader(XmlReader):
    def _found_property(self, value: str, attributes: Attributes) -> None:
        """Store a property without the element around all of them in its name."""
        properties = self._properties
        if properties[:1] == [_CONTAINER]:
            self._properties = properties[1:]
        super()._found_property(value, attributes)
        self._properties = properties


def process_seal(session: Session, directory: Directory, table: TagTable) -> bool:
    """Source: sub ProcessSEAL."""
    return process_xmp(session, directory, table, _SealReader)


def read_seal(session: Session, data: bytes) -> None:
    """Read SEAL that is in a comment of a file."""
    directory = Directory(data=data, length=len(data), may_repeat=True)
    process_directory(session, directory, tag_table(_TABLE))
