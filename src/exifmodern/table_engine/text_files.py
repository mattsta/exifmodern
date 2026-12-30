"""Describe plain text files: their encoding, and how many lines, words and columns they have.

Source: ../exiftool/lib/Image/ExifTool/Text.pm, sub ProcessTXT.
"""

from __future__ import annotations

lazy import re
lazy from collections import Counter

lazy from exifmodern.table_engine.directories import handle_tag
lazy from exifmodern.table_engine.file_types import TypeIsKnownError, set_file_type
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import tag_table
lazy from exifmodern.table_engine.values import FileData

_SAMPLE_SIZE = 65536
_MAX_SIZE = 20_000_000
_MAX_ROWS = 1000
_CONTROL_RE = re.compile(rb"[\0-\x06\x0e-\x1a\x1c-\x1f\x7f]")
_NEWLINE_RE = re.compile(rb"\r\n|\r|\n")
# byte-order mark: name of the encoding, and the pattern of a line's end
_WIDE_ENCODINGS = (
    (b"\xff\xfe\0\0", "utf-32le", re.compile(rb"(\r\0\0\0\n|\r|\n)\0\0\0")),
    (b"\0\0\xfe\xff", "utf-32be", re.compile(rb"\0\0\0(\r\0\0\0\n|\r|\n)")),
    (b"\xff\xfe", "utf-16le", re.compile(rb"(\r\0\n|\r|\n)\0")),
    (b"\xfe\xff", "utf-16be", re.compile(rb"\0(\r\0\n|\r|\n)")),
)


def utf8_kind(data: bytes, *, may_be_cut: bool = False) -> int:
    """Return 0 for plain ASCII, 1 for UTF-8, and -1 for anything else. Source: sub IsUTF8."""
    if data.isascii():
        return 0
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as error:
        first = data[error.start]
        size = 2 if first < 0xE0 else 3 if first < 0xF0 else 4
        is_cut = 0xC2 <= first < 0xF8 and error.start + size > len(data)
        return 1 if may_be_cut and is_cut else -1
    return 1


def read_text_file(session: Session, file: FileData, extension: str) -> bool:
    sample = file[0:_SAMPLE_SIZE]
    if not sample:
        return False
    newline, encoding = b"", ""
    has_mark = kind = None
    if _CONTROL_RE.search(sample):
        for mark, name, pattern in _WIDE_ENCODINGS:
            if sample.startswith(mark):
                encoding = name
                match = pattern.search(sample)
                newline = b"" if match is None else match[1].replace(b"\0", b"")
                has_mark = 1
                break
        else:
            return False
    else:
        kind = utf8_kind(sample, may_be_cut=True)
        if kind == 0:
            encoding = "us-ascii"
        elif kind > 0:
            encoding = "utf-8"
            has_mark = int(sample.startswith(b"\xef\xbb\xbf"))
        else:
            encoding = _single_byte_encoding(sample)
        if found := _NEWLINE_RE.search(sample):
            newline = found[0]
    table = tag_table("Image::ExifTool::Text::Main")
    try:
        set_file_type(session, extension)
    except TypeIsKnownError:
        handle_tag(session, table, "MIMEEncoding", encoding)
        raise
    is_csv = session.text("FileType") == "CSV"
    data, whole_encoding = b"", encoding
    if kind is not None and not is_csv and not session.fast_level and len(file) <= _MAX_SIZE:
        data = file[0 : len(file)]
        whole_encoding = _whole_encoding(data, encoding, kind)
    handle_tag(session, table, "MIMEEncoding", encoding)
    if has_mark is not None:
        handle_tag(session, table, "ByteOrderMark", has_mark)
    handle_tag(session, table, "Newlines", newline.decode("latin-1"))
    if kind is None or session.fast_level:
        return True
    if is_csv:
        _describe_table(session, file, newline)
    elif not data:
        session.warn("Not counting lines/words in text file larger than 20 MB", 2)
    else:
        if not newline and (found := _NEWLINE_RE.search(data)):
            # the first line is longer than the sample
            newline = found[0]
            if (shown := session.tags.get("Newlines")) is not None:
                shown.raw = newline.decode("latin-1")
        shown = session.tags.get("MIMEEncoding")
        if whole_encoding != encoding and shown is not None:
            shown.raw = whole_encoding
            if session.verbose is not None:
                session.verbose.say(f"  MIMEEncoding [override] = {whole_encoding}")
        lines = data.split(newline) if newline else [data]
        handle_tag(session, table, "LineCount", len(lines) - (not lines[-1]))
        handle_tag(session, table, "WordCount", len(re.findall(rb"\S+", data)))
    return True


def _single_byte_encoding(data: bytes) -> str:
    return "unknown-8bit" if re.search(rb"[\x80-\x9f]", data) else "iso-8859-1"


def _whole_encoding(data: bytes, encoding: str, kind: int) -> str:
    """Correct what the beginning of a file tells about its encoding."""
    rest = data[_SAMPLE_SIZE:]
    if not rest:
        return encoding
    if kind >= 0:
        whole = utf8_kind(data)
        if whole > 0:
            return "utf-8"
        return _single_byte_encoding(rest) if whole < 0 else encoding
    return "unknown-8bit" if re.search(rb"[\x80-\x9f]", rest) else encoding


def _describe_table(session: Session, file: FileData, newline: bytes) -> None:
    table = tag_table("Image::ExifTool::Text::Main")
    data = file[0 : min(len(file), _MAX_SIZE)]
    rows = data.split(b"\n") if b"\n" in newline or not newline else data.split(newline)
    rows = rows[:-1] if rows and not rows[-1] else rows
    first = rows[0].decode("latin-1") if rows else ""
    counts = Counter(re.findall(r"[,;\t]", first))
    delimiter, quote, columns = "", "", 1
    if counts[","] > counts[";"] and counts[","] > counts["\t"]:
        delimiter = ","
    elif counts[";"] > counts["\t"]:
        delimiter = ";"
    elif counts["\t"]:
        delimiter = "\t"
    field_re = re.compile(rf"(^|{delimiter})([\"'])(.*?)\2(?={delimiter}|$)", re.DOTALL)
    if delimiter:
        inside = 0
        for match in field_re.finditer(first):
            quote = match[2]
            inside += match[3].count(delimiter)
        columns = counts[delimiter] - inside + 1
    for row in rows[1:_MAX_ROWS]:
        if quote:
            break
        if quoted := field_re.search(row.decode("latin-1")):
            quote = quoted[2]
    is_long = len(rows) >= _MAX_ROWS and session.warn("Not counting rows past 1000", 2)
    handle_tag(session, table, "Delimiter", delimiter)
    handle_tag(session, table, "Quoting", quote)
    handle_tag(session, table, "ColumnCount", columns)
    if rows and not is_long:
        handle_tag(session, table, "RowCount", len(rows))
