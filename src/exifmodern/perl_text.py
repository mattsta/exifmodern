"""Text as Perl has it, with a character for each byte, and text as Python has it."""

from __future__ import annotations

lazy import os
lazy import sys
lazy from io import BufferedReader, BytesIO, TextIOWrapper
lazy from pathlib import Path

lazy from exifmodern.given_path import GivenPath


def words(text: str) -> str:
    """Return text of ours as Perl has it."""
    return os.fsencode(text).decode("latin-1")


def upper_first(text: str) -> str:
    """Return text with a large first letter, as Perl's ucfirst. Bytes above 127 are no letters."""
    return text[:1].upper() + text[1:] if text[:1].isascii() else text


def readable(text: str) -> str:
    """Return text that Perl would print as we have it."""
    return text.encode("latin-1", "replace").decode("utf-8", "surrogateescape")


def system_name(name: str) -> str:
    """Return a file name that Perl has as we have it. What is not UTF-8 becomes surrogates."""
    return os.fsdecode(name.encode("latin-1"))


def system_path(name: str) -> Path:
    """Return the path for a file name that Perl has, which the system gets as it is."""
    return GivenPath(system_name(name))


def standard_input() -> BufferedReader | BytesIO:
    """Return standard input for bytes. A test may have replaced it by text."""
    stream = sys.stdin
    if isinstance(stream, TextIOWrapper) and isinstance(stream.buffer, (BufferedReader, BytesIO)):
        return stream.buffer
    return BytesIO(stream.read().encode())
