"""Read PDF files for verbose output, which shows more of a file than its metadata.

Source: ../exiftool/lib/Image/ExifTool/PDF.pm, what sub ProcessDict does with ``$verbose``.
"""

from __future__ import annotations

lazy from exifmodern.table_engine.pdf import (
    InnerReader,
    PdfCapture,
    PdfReader,
    Streams,
    new_pdf_tag,
)
lazy from exifmodern.table_engine.pdf_objects import (
    PdfDictionary,
    PdfObjects,
    PdfValue,
    Reference,
)
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import TagInfo, TagTable, new_tag_info

_NEXT = "Next"
_UNKNOWN_TABLE = "Image::ExifTool::PDF::Unknown"


class ShownPdfReader(PdfReader):
    """Goes into all dictionaries, and tells about each entry.

    Lists of dictionaries, where each has the "Next" one, are not nested: the next one follows
    after all other entries.
    """

    def __init__(
        self,
        session: Session,
        objects: PdfObjects,
        read_inner: InnerReader,
        capture: PdfCapture | None,
    ) -> None:
        super().__init__(session, objects, read_inner, capture)
        self._waits_for_next = False
        self._next: tuple[TagTable, PdfDictionary] | None = None

    def _read_entries(
        self, table: TagTable, dictionary: PdfDictionary, streams: Streams, depth: int
    ) -> tuple[TagTable, PdfDictionary]:
        reads_numbered = table.text("EXTRACT_UNKNOWN") == "0" and self._has_embedded
        keys, index, has_next = [*dictionary.keys], 0, False
        while keys or has_next:
            is_next = not keys
            has_next = has_next and not is_next
            key = keys.pop(0) if keys else _NEXT
            value = dictionary.entries[key]
            info, is_document = self._entry(table, key), False
            if info is not None and info.has("NoProcess"):
                info = None
            elif info is None and reads_numbered:
                info = self._numbered_entry(table, key, value, streams)
                is_document = info is not None
            if key == _NEXT and not is_next and self._is_new(value):
                has_next = True
                continue
            info, value = self._show(table, key, info, value, index)
            index += 1
            if info is None or value is None:
                continue
            self._waits_for_next = is_next
            if is_document:
                with self._session.document_if_used():
                    self._read_entry(info, dictionary, key, value, depth)
            else:
                self._read_entry(info, dictionary, key, value, depth)
            self._waits_for_next = False
            if self._next is not None:
                (table, dictionary), self._next = self._next, None
                keys, index = [*dictionary.keys], 0
        return table, dictionary

    def _is_new(self, value: PdfValue) -> bool:
        return isinstance(value, Reference) and value.name not in self._fetched

    def _show(
        self, table: TagTable, key: str, info: TagInfo | None, value: PdfValue, index: int
    ) -> tuple[TagInfo | None, PdfValue]:
        """Print an entry. Return how to read it, and the object that its value refers to."""
        verbose, shown = self._session.verbose, ""
        assert verbose is not None
        if isinstance(value, Reference):
            extra = f", indirect object ({value.name})"
            if self._is_new(value):
                self._fetched.add(value.name)
                value = self._objects.fetch(value.name, key)
                if value is None:
                    is_free = self._objects.last_is_known
                    shown = "<free>" if is_free else "<err>"
                    verbose.note(f"{'Object was freed' if is_free else 'Error reading object'}:")
            else:
                shown = f"ref({value.name})"
        elif isinstance(value, PdfDictionary):
            extra = ", direct dictionary"
        elif isinstance(value, list):
            extra = f", direct array of {len(value)} objects"
        else:
            extra = ", direct object"
        if _has_dictionaries(value):
            if info is None:
                info = new_tag_info(table, key, key)
                info.sub_directory = {"TagTable": _UNKNOWN_TABLE}
        else:
            shown = shown or _as_text(value)
            if info is None and value is not None and table.text("EXTRACT_UNKNOWN") == "1":
                info = new_pdf_tag(table, key)
        verbose.tag(key, info, shown, index=index, extra=extra)
        return info, value

    def _read_inner_dictionary(
        self, key: str, table: TagTable, dictionary: PdfDictionary, depth: int
    ) -> None:
        session, verbose = self._session, self._session.verbose
        assert verbose is not None
        if self._waits_for_next:
            self._waits_for_next = False
            self._next = table, dictionary
            verbose.directory(key, len(dictionary.keys))
            return
        name = session.fields.get("DIR_NAME")
        session.fields["DIR_NAME"] = key
        with session.indented():
            verbose.directory(key, len(dictionary.keys))
            super()._read_inner_dictionary(key, table, dictionary, depth)
        session.fields["DIR_NAME"] = name


def _has_dictionaries(value: PdfValue) -> bool:
    if isinstance(value, list):
        return bool(value) and all(isinstance(item, (PdfDictionary, Reference)) for item in value)
    return isinstance(value, PdfDictionary)


def _as_text(value: PdfValue) -> str:
    """Return the source of a value. Source: sub ExpandArray."""
    match value:
        case bytes():
            return value.decode("latin-1")
        case Reference():
            return f"ref({value.name})"
        case list():
            return f"[{','.join(map(_as_text, value))}]"
        case PdfDictionary():
            return "(dictionary)"
        case None:
            return "<undef>"
