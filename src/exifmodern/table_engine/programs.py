"""Expressions compiled ahead of time, so that reading a file does not compile any.

``scripts/build-tag-programs.py`` writes the file. It has a header, then one 16-byte entry
for each expression (the hash of its source, and where its data is), sorted by hash, then the
data. An expression that is not in the file is compiled when it is first used.
"""

from __future__ import annotations

lazy import pickle
lazy import struct
lazy from functools import cache
lazy from hashlib import blake2b
lazy from pathlib import Path

lazy from exifmodern.package_resources import tag_programs_path
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    BYTECODE_VERSION,
)
lazy from exifmodern.table_engine.expressions import (
    Expression,
)

type Compiled = Expression | str

HEADER = struct.Struct("<8sII")
ENTRY = struct.Struct("<8sII")
MAGIC = b"EMPROG2\0"


def digest_of(source: str) -> bytes:
    return blake2b(source.encode(), digest_size=8).digest()


class _ProgramFile:
    def __init__(self, path: Path) -> None:
        self._content = path.read_bytes()
        magic, version, count = HEADER.unpack_from(self._content)
        is_usable = magic == MAGIC and version == BYTECODE_VERSION
        self._count = count if is_usable else 0

    def find(self, source: str) -> Compiled | None:
        """Search the sorted entries for a source."""
        wanted, low, high = digest_of(source), 0, self._count
        while low < high:
            middle = (low + high) // 2
            digest, offset, length = ENTRY.unpack_from(
                self._content, HEADER.size + middle * ENTRY.size
            )
            if digest == wanted:
                value: Compiled = pickle.loads(self._content[offset : offset + length])
                return value
            if digest < wanted:
                low = middle + 1
            else:
                high = middle
        return None


@cache
def _program_file() -> _ProgramFile | None:
    path = tag_programs_path()
    return None if path is None else _ProgramFile(path)


def find_program(source: str) -> Compiled | None:
    """Return what an expression was compiled to, or ``None`` if it was not."""
    programs = _program_file()
    return None if programs is None else programs.find(source)
