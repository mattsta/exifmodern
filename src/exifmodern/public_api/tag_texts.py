"""Choose files with -if, and print them with -p.

Source: ../exiftool/exiftool, subs GetImageInfo and AddPrintFormat.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Iterator, Mapping, Sequence
lazy from copy import replace
lazy from dataclasses import field

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import readable, words
lazy from exifmodern.read_graph_runtime.file_tags import FileTags
lazy from exifmodern.table_engine.session import OptionValue, Session
lazy from exifmodern.write_engine.tag_text import MissingTagError, TagText

# so that all tags can be copied
OPTIONS_FOR_SET_TAGS: tuple[tuple[str, str], ...] = (
    ("MakerNotes", "1"),
    ("Struct", "2"),
    ("CoordFormat", "%d %d %.8f"),
)
_SECTION = re.compile(r"#\[(HEAD|SECT|IF|BODY|ENDS|TAIL)\]")
_TAG_IN_TEXT = re.compile(r"\$\{?((?:[-\w]+:)*[-\w?*]+)", re.ASCII)


def tags_in_text(text: str) -> list[str]:
    """Return the names of the tags in a condition or a format, so that a reader looks for them."""
    return _TAG_IN_TEXT.findall(text)


def tags_for_texts(
    session: Session | None,
    options: Mapping[str, OptionValue],
    user_values: Mapping[str, str],
    alternates: Mapping[str, Session],
) -> FileTags:
    """Return the tags of a file with those of other files, and ``options`` for how to show them.

    ``user_values`` have the names in lower case. ``alternates`` are named as in ``File1:Make``.
    """
    # a damaged file may have nothing
    tags = FileTags(Session("", "") if session is None else session)
    tags.user_values = {name: words(value) for name, value in user_values.items()}
    tags.alternates = {name: FileTags(other) for name, other in alternates.items()}
    for other in (tags, *tags.alternates.values()):
        other.session.options = {**other.session.options, **options}
    return tags


@dataclass(frozen=True, slots=True)
class FormattedSection:
    """What the sections SECT, BODY and ENDS of a format give for a document in a file."""

    # what begins and ends a section, or None if the format has no sections
    header: str | None
    body: str
    end: str


@dataclass(frozen=True, slots=True)
class FormattedFile:
    """What a format gives for a file. How it goes together depends on the files around it."""

    head: str = ""
    sections: tuple[FormattedSection, ...] = ()
    tail: str = ""


@dataclass(slots=True)
class FormattedText:
    """Puts together what a format gives for files that share an output."""

    # the header of the section that has begun
    _header: str | None = None
    _section_end: str = ""
    _file_end: str = ""

    def add(self, file: FormattedFile) -> str:
        """Return what is printed when a file comes. Files with the same header are a section."""
        parts = [file.head]
        for section in file.sections:
            if section.header is not None:
                if self._header and self._header != section.header:
                    parts.append(self._section_end)
                    self._header = None
                self._section_end = ""
                if not self._header:
                    self._header = section.header
                    parts.append(section.header)
            parts.append(section.body)
            if self._header is not None:
                self._section_end += section.end
        self._file_end = file.tail
        return readable("".join(parts))

    def end(self) -> str:
        """Return what comes after the last file, or after each if they have their own output."""
        text, self._section_end = self._section_end + self._file_end, ""
        return readable(text)


def text_of_files(files: Sequence[FormattedFile]) -> str:
    """Return the text for files that all go into one output file.

    It is the same as on standard output. ExifTool loses the end of all sections but the last.
    """
    text = FormattedText()
    parts = [
        text.add(replace(file, head=file.head if index == 0 else ""))
        for index, file in enumerate(files)
    ]
    return "".join([*parts, text.end()])


@dataclass(slots=True)
class PrintFormat:
    """The lines of -p, by their sections."""

    sections: dict[str, list[str]] = field(default_factory=dict)
    # each file has an output file
    is_for_files: bool = False

    def add(self, line: str) -> None:
        """Add a line. One that begins with ``#`` is a comment, unless it names a section."""
        found = _SECTION.match(line)
        if found is None and line.startswith("#"):
            return
        name = "BODY" if found is None else found[1]
        self.sections.setdefault(name, []).append(
            words(line if found is None else line[found.end() :])
        )

    def for_file(self, tags: FileTags) -> FormattedFile:
        """Return what is printed for a file. Warnings go to its session."""
        session, keys = tags.session, tags.keys
        session.counts_warnings = False
        head = tail = ""
        sections: list[FormattedSection] = []
        for document in _documents(session):
            texts = self._texts(tags, keys, document)
            head, tail = texts.pop("HEAD", head), texts.pop("TAIL", tail)
            sections.append(
                FormattedSection(texts.get("SECT"), texts.get("BODY", ""), texts.get("ENDS", ""))
            )
        if not self.is_for_files:
            # the header is only for the first file
            self.sections.pop("HEAD", None)
        return FormattedFile(head, tuple(sections), tail)

    def _texts(self, tags: FileTags, keys: Sequence[str], document: str) -> dict[str, str]:
        """Return the text of each section of the format for a document."""
        texts: dict[str, str] = {}
        is_met, ignores_minor = True, tags.session.has_option("IgnoreMinorErrors")
        is_part = document not in {"", "Main"}
        for name in ("HEAD", "SECT", "IF", "BODY", "ENDS", "TAIL"):
            if name not in self.sections or (is_part and name in {"HEAD", "TAIL"}):
                continue
            if name == "BODY" and not is_met:
                continue
            is_later = is_part and document != "Doc1"
            is_silent = name == "IF" or (is_later and not ignores_minor)
            lines = [*self._lines(name, tags, keys, document, is_silent=is_silent)]
            if name == "IF":
                is_met = None not in lines
            else:
                texts[name] = "".join(line for line in lines if line is not None)
        return texts

    def _lines(
        self, name: str, tags: FileTags, keys: Sequence[str], document: str, *, is_silent: bool
    ) -> Iterator[str | None]:
        session = tags.session

        def report(problem: str) -> None:
            if not is_silent:
                session.warn(problem)

        ignores_missing = not is_silent and session.has_option("IgnoreMinorErrors")
        text = TagText(tags, keys, report, ignores_missing=ignores_missing, document=document)
        for line in self.sections[name]:
            try:
                yield text.insert(line)
            except MissingTagError as error:
                if not is_silent:
                    session.warn(str(error), 2)
                yield None


def _documents(session: Session) -> Iterator[str]:
    """Return the documents in a file as groups, in order. Without the option -ee, all are one."""
    count = session.document_count if session.has_option("ExtractEmbedded") else 0
    if not count:
        yield ""
        return
    known = {tag.document for tag in session.tags.values()}
    yield "Main"
    numbers = [1]
    while numbers[0] <= count:
        yield f"Doc{'-'.join(map(str, numbers))}"
        numbers.append(1)
        while len(numbers) > 1 and "-".join(map(str, numbers)) not in known:
            numbers.pop()
            numbers[-1] += 1
