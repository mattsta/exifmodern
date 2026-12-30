"""Write the "mini" box of HEIF and AVIF files with little overhead, which is also called SlimHEIF.

Source: lib/Image/ExifTool/Mini.pm, sub Write_mini.
"""

from __future__ import annotations

lazy from exifmodern.table_engine.directories import sub_table
lazy from exifmodern.table_engine.mini import (
    CHUNKS,
    COMPRESSED,
    BitsEndError,
    Chunk,
    MiniHeader,
    read_header,
)
lazy from exifmodern.table_engine.tables import TagTable
lazy from exifmodern.write_engine.compression import deflate, inflate
lazy from exifmodern.write_engine.rules import table_rule
lazy from exifmodern.write_engine.writer import OldDirectory, Writer

_ORIENTATION = "orientation_minus1"
# metadata have a size of 10 bits, or of 20 if they are large
_SMALL, _LARGE = 0x400, 0x100000


def write_mini(writer: Writer, directory: OldDirectory, table: TagTable) -> bytes | None:
    if not writer.edited.get("Mini"):
        return None
    data = directory.data
    try:
        header, parts = read_header(data)
    except BitsEndError:
        parts = []
    if not parts or sum(parts[-1]) != len(data):
        writer.warn("Format error in mif3 mini box")
        return None
    box = _MiniWriter(writer, table, header, [data[start : start + size] for start, size in parts])
    return box.write()


class _MiniWriter:
    def __init__(
        self, writer: Writer, table: TagTable, header: MiniHeader, parts: list[bytes]
    ) -> None:
        self._writer = writer
        self._table = table
        self._header = header
        # the first one is the header itself
        self._parts = parts
        self._was_compressed = self._compresses = bool(header[COMPRESSED])
        if writer.session.option("Compress") is not None:
            self._compresses = writer.session.has_option("Compress")
            header.fields[COMPRESSED] = int(self._compresses)

    def write(self) -> bytes | None:
        writer = self._writer
        self._set_orientation()
        # whether the box has metadata that are compressed, and such that are not
        kinds = set()
        for chunk in CHUNKS:
            is_new = self._edit(chunk)
            if chunk.is_compressible and self._parts[chunk.index]:
                kinds.add(self._compresses if is_new else self._was_compressed)
        if not writer.changes:
            return None
        if kinds - {self._compresses}:
            writer.error("Compression error when writing Mini box")
        bits = size = 0

        def step(count: int, name: str) -> bool:
            nonlocal bits, size
            bits = bits << count | self._header[name] & (1 << count) - 1
            size += count
            return True

        self._header.go_through(step)
        unused = -size % 8
        return (bits << unused).to_bytes((size + unused) // 8) + b"".join(self._parts[1:])

    def _set_orientation(self) -> None:
        writer, header = self._writer, self._header
        entry = writer.values.find(table_rule(self._table).rules(_ORIENTATION)[0])
        value = writer.values.value(entry)
        if not isinstance(value, str) or not writer.is_overwriting(entry, header[_ORIENTATION]):
            return
        if int(value) != header[_ORIENTATION]:
            header.fields[_ORIENTATION] = int(value)
            writer.changes += 1

    def _edit(self, chunk: Chunk) -> bool:
        """Write metadata again if that is wanted. Return whether they are new."""
        writer, name, stored = self._writer, chunk.name, self._parts[chunk.index]
        is_repacked = chunk.is_compressible and self._compresses != self._was_compressed
        if not writer.added.get(name) and not (stored and (writer.edited.get(name) or is_repacked)):
            return False
        old = stored
        if chunk.is_compressible and self._was_compressed and stored:
            writer.say(0, f"{writer.indent}[Inflating compressed {name}]")
            inflated = inflate(stored)
            if inflated is None:
                writer.warn(f"Error inflating {name}")
                return False
            old = inflated
        new = self._changed(chunk, old)
        if new is None or new == old:
            if not is_repacked:
                return False
            new = stored if new is None else new
        if chunk.is_compressible and self._compresses and new:
            writer.say(0, f"{writer.indent}[Deflating {name} metadata]")
            new = deflate(new)
        if len(new) > (_LARGE if self._header["large_metadata_flag"] else _SMALL):
            if len(new) > _LARGE:
                hint = "" if self._compresses else ", try using the Compress option"
                writer.warn(f"{name} too large to write{hint}")
                return False
            writer.say(0, f"{writer.indent}[Setting large_metadata_flag due to {name}]")
            self._header.fields["large_metadata_flag"] = 1
        self._header.fields[f"{chunk.tag}_flag"] = int(bool(new))
        if new:
            self._header.fields[f"{chunk.tag}_data_size_minus1"] = len(new) - 1
        self._parts[chunk.index] = new
        writer.changes += 1
        return True

    def _changed(self, chunk: Chunk, old: bytes) -> bytes | None:
        """Return new metadata, or the old if nothing changes, or ``None`` after an error."""
        writer = self._writer
        if not writer.edited.get(chunk.name):
            return old
        changes = writer.changes
        info = self._table.tags(chunk.tag)[0]
        new = writer.write_directory(
            OldDirectory(old, length=len(old)),
            sub_table(info, self._table),
            table_rule(self._table).rules(chunk.tag)[0].text("WriteProc"),
        )
        if writer.changes == changes:
            return old
        # this counts when the box is written
        writer.changes = changes
        return new
