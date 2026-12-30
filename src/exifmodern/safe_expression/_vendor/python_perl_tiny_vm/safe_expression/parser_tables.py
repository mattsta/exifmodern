"""Pre-built parser tables.

Building the LALR parser takes over 100 ms; loading saved tables takes about 10. The file
is only used if it was written for exactly this grammar and this version of Lark. In every
other case the parser is built from the grammar, so a stale file costs time, not
correctness.

``scripts/build-parser-tables.py`` writes the file.
"""

from __future__ import annotations

import hashlib
import io
from pathlib import Path

import lark
from lark import Lark, Token, Transformer

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.ast import AstNode
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.grammar import (
    SAFE_EXPRESSION_GRAMMAR,
    build_parser,
)

TABLES_PATH = Path(__file__).with_name("parser_tables.bin")


def tables_key() -> bytes:
    """Identify the grammar and Lark version, as the first line of the file."""
    digest = hashlib.sha256(SAFE_EXPRESSION_GRAMMAR.encode()).hexdigest()
    return f"lark {lark.__version__} grammar {digest}\n".encode()


def load_parser(
    transformer: Transformer[Token, AstNode], path: Path = TABLES_PATH
) -> Lark | None:
    """Load saved tables, or return ``None`` if there are none for this grammar."""
    try:
        with path.open("rb") as file:
            if file.readline() != tables_key():
                return None
            # Lark's generated stand-alone parsers load their tables the same way; the
            # public Lark.load cannot attach a transformer.
            return Lark.__new__(Lark)._load(file, transformer=transformer)
    except OSError:
        return None


def write_tables(path: Path = TABLES_PATH) -> None:
    tables = io.BytesIO()
    build_parser().save(tables)
    path.write_bytes(tables_key() + tables.getvalue())
