"""What becomes of one entry while an image file directory is written."""

from __future__ import annotations

lazy from dataclasses import field
lazy from typing import ClassVar

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.exif_directory import FORMAT_NUMBERS
lazy from exifmodern.table_engine.fixups import Fixup
lazy from exifmodern.table_engine.tables import TagInfo
lazy from exifmodern.table_engine.values import FORMAT_SIZES
lazy from exifmodern.write_engine.old_ifd import OldEntry
lazy from exifmodern.write_engine.rules import WriteRule
lazy from exifmodern.write_engine.writer import ImageBlock


@dataclass(slots=True)
class NewEntry:
    tag_id: int
    is_new: bool
    # the entry in the file, if there is one
    old: OldEntry | None
    # nothing changes
    keeps_old: bool = False
    # the whole value is a new one
    overwrites: bool = False
    info: TagInfo | None = None
    format_name: str = ""
    count: int = 0
    value: bytes = b""
    block: ImageBlock | None = None
    # a value of the same size has a whole number of items
    is_whole: bool = True
    # the format to state in the directory, if the value is converted with another one
    _directory_format: str = ""

    def __post_init__(self) -> None:
        self.restore()

    def restore(self) -> None:
        """Go back to what the file has."""
        if self.old is not None:
            self.info, self.value = self.old.info, self.old.value
            self.format_name, self.count = self.old.format_name, self.old.count
            self.block = self.old.block

    def set_new_format(self, rule: WriteRule) -> bool:
        """Take the format that the tag says. Return ``False`` if it says none."""
        own, writable = rule.info.text("Format"), rule.text("Writable")
        self.format_name = own or writable
        self._directory_format = writable if own else ""
        return self.format_name in FORMAT_NUMBERS

    def set_changed_format(self, rule: WriteRule, *, in_maker_notes: bool) -> None:
        """Take the format for a value that replaces another one."""
        old = self.old
        assert old is not None
        writable = rule.text("Writable")
        writable = old.format_name if writable in {"", "0", "1"} else writable
        self.format_name = old.format_name
        wanted = rule.info.text("Format") or writable
        if wanted != old.format_name:
            self.format_name = wanted
            if in_maker_notes:
                # programs of the maker may ask for the usual one
                self._directory_format = old.format_name
            elif writable != wanted:
                self._directory_format = writable
        if in_maker_notes and old.read_format not in {"string", "undef"}:
            size = old.count * FORMAT_SIZES[old.format_name]
            self.count, rest = divmod(size, FORMAT_SIZES[self.format_name])
            self.is_whole = not rest

    def use_directory_format(self) -> None:
        if self._directory_format in FORMAT_NUMBERS:
            self.format_name = self._directory_format


@dataclass(slots=True)
class SubDirectoryData:
    """A directory that is put after the values, where an offset leads to it."""

    # stands for the offset until it is known
    PLACEHOLDER: ClassVar[int] = 0xFEEDF00D

    data: bytes
    fixup: Fixup | None
    # where the offset is in the entries, or in the values if there are several
    offset: int
    is_in_values: bool = False
    blocks: list[ImageBlock] = field(default_factory=list)
    # the tag of an old directory
    tag_id: str = ""
