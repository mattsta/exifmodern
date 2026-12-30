"""Write metadata from Python, with the write engine and the rules of ExifTool's command line."""

from __future__ import annotations

lazy import re
lazy from pathlib import Path
lazy from typing import Literal

lazy from exifmodern.exiftool_command.arguments import ArgumentReader, is_option
lazy from exifmodern.exiftool_command.command import finish_options
lazy from exifmodern.exiftool_command.messages import Messages
lazy from exifmodern.exiftool_command.new_file_values import CommandError
lazy from exifmodern.exiftool_command.writing import WritingRun
lazy from exifmodern.json_types import JsonObject
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.perl_text import system_name, words
lazy from exifmodern.public_api.requests import Diagnostic
lazy from exifmodern.public_api.tag_lookup import writable_selection_diagnostics

type WritePolicy = Literal[
    "preserve_original",
    "overwrite_original",
    "overwrite_original_in_place",
]
type MetadataAssignmentOperation = Literal[
    "set", "set_from_file", "add_list_value", "delete_list_value", "delete"
]
type MetadataWriteStatus = Literal["ok", "failed"]
type MetadataChange = MetadataAssignment | MetadataCopy

_SIGNS: dict[MetadataAssignmentOperation, str] = {
    "set": "=",
    # the value is the name of a file with the value, such as an image
    "set_from_file": "<=",
    "add_list_value": "+=",
    "delete_list_value": "-=",
    "delete": "=",
}
_POLICIES: dict[WritePolicy, list[str]] = {
    "preserve_original": [],
    "overwrite_original": ["-overwrite_original"],
    "overwrite_original_in_place": ["-overwrite_original_in_place"],
}
_TAG_NAME = re.compile(r"[-\w*?:.]+#?", re.ASCII)
_MESSAGE = re.compile(r"(Warning|Error)?:? *(.*)", re.DOTALL)


@dataclass(frozen=True, slots=True)
class MetadataAssignment:
    """A change of one tag, or of all tags that a name with a group or a wildcard stands for."""

    tag: str
    value: str = ""
    operation: MetadataAssignmentOperation = "set"


@dataclass(frozen=True, slots=True)
class MetadataCopy:
    """Tags to copy from another file, as after ``-tagsFromFile``. Without names, all of them.

    A name may also be ``SOURCE>TARGET``, ``TARGET<SOURCE`` or ``-TAG`` to leave one out.
    """

    source: Path
    tags: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class MetadataWriteRequest:
    """What to change in some files. Changes are made in their order."""

    paths: tuple[Path, ...]
    changes: tuple[MetadataChange, ...] = ()
    policy: WritePolicy = "preserve_original"
    preserve_file_times: bool = False
    # a file, a directory, or a name with codes such as %f, as after -o
    output_path: str | None = None
    # divides the values of lists
    list_separator: str | None = None
    # an index of tags, such as the one of the package, to tell which tags the changes concern
    tag_lookup_package_path: Path | None = None


@dataclass(frozen=True, slots=True)
class MetadataWriteResult:
    """What came of a request, with the messages that ExifTool prints for it."""

    request: MetadataWriteRequest
    status: MetadataWriteStatus
    diagnostics: tuple[Diagnostic, ...] = ()
    # files that were written, also new ones
    changed_paths: tuple[Path, ...] = ()


def write_metadata(request: MetadataWriteRequest) -> MetadataWriteResult:
    """Write the changes to all files of a request.

    Raises ``ValueError`` for a name that cannot be the name of a tag.
    """
    if not request.changes and request.output_path is None:
        return MetadataWriteResult(request, "ok")
    messages = Messages()
    messages.hold()
    reader = ArgumentReader([words(argument) for argument in write_arguments(request)], messages)
    reader.read_first()
    if not reader.is_bad:
        reader.read_again()
    # this reads a file, which must not fail after the writing
    lookup_diagnostics = _lookup_diagnostics(request)
    has_failed = True
    written: list[str] = []
    if not reader.is_bad:
        finish_options(reader.command, has_failed_before=False)
        run = WritingRun(reader.command, messages)
        try:
            run.prepare()
            has_failed = run.run() != 0
        except CommandError:
            has_failed = messages.has_failed
        written = run.written
    errors = messages.take_errors()
    return MetadataWriteResult(
        request,
        "failed" if has_failed else "ok",
        (*map(_diagnostic, errors.splitlines()), *lookup_diagnostics),
        tuple(Path(_text(name)) for name in dict.fromkeys(written)),
    )


def _lookup_diagnostics(request: MetadataWriteRequest) -> tuple[Diagnostic, ...]:
    if request.tag_lookup_package_path is None:
        return ()
    changes = tuple(
        ("delete" if change.operation == "delete" else "assignment", change.tag)
        for change in request.changes
        if isinstance(change, MetadataAssignment)
    )
    return writable_selection_diagnostics(request.tag_lookup_package_path, changes)


def write_arguments(request: MetadataWriteRequest) -> list[str]:
    """Return the arguments of exiftool for a request."""
    # the summary is for people
    arguments = ["-q", *_POLICIES[request.policy]]
    if request.preserve_file_times:
        arguments.append("-P")
    if request.list_separator is not None:
        arguments += ["-sep", request.list_separator]
    if request.output_path is not None:
        arguments += ["-o", request.output_path]
    for change in request.changes:
        arguments += _change_arguments(change)
    return [*arguments, "--", *map(str, request.paths)]


def _change_arguments(change: MetadataChange) -> list[str]:
    match change:
        case MetadataCopy(source, tags):
            if options := [tag for tag in tags if tag != "*" and is_option(tag)]:
                raise ValueError(
                    f"{options[0]!r} is an option of exiftool and not the name of a tag"
                )
            return ["-tagsFromFile", str(source), *(f"-{tag}" for tag in tags)]
        case MetadataAssignment(tag, value, operation):
            if not _TAG_NAME.fullmatch(tag):
                raise ValueError(f"{tag!r} is not the name of a tag")
            # an empty value deletes a tag without this mark
            mark = "^" if operation == "set" and not value else ""
            # _SIGNS has the sign of a deletion too, which comes without a value
            argument = f"{tag}{mark}{_SIGNS[operation]}{'' if operation == 'delete' else value}"
            if is_option(argument):
                raise ValueError(f"{tag!r} is an option of exiftool and not the name of a tag")
            return [f"-{argument}"]


def _text(name: str) -> str:
    return system_name(name)


def _diagnostic(line: str) -> Diagnostic:
    found = _MESSAGE.fullmatch(line)
    assert found is not None
    return Diagnostic((found[1] or "Error").lower(), found[2])


def metadata_write_result_to_json_value(result: MetadataWriteResult) -> JsonObject:
    """Return a result as JSON has it."""
    return {
        "status": result.status,
        "changed_paths": [path.as_posix() for path in result.changed_paths],
        "diagnostics": [
            {"code": diagnostic.code, "message": diagnostic.message}
            | ({} if diagnostic.details is None else {"details": diagnostic.details})
            for diagnostic in result.diagnostics
        ],
    }
