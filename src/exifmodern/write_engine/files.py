"""Write the metadata of a whole file. Source: lib/Image/ExifTool/Writer.pl, sub WriteInfo."""

from __future__ import annotations

lazy from collections.abc import Callable
lazy from dataclasses import field
lazy from typing import BinaryIO

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.file_types import (
    TEST_LENGTH,
    candidate_types,
    file_extension,
    has_signature,
    types_of_extension,
)
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import user_changes
lazy from exifmodern.table_engine.values import FileData
lazy from exifmodern.write_engine.canon_raw import write_crw_file
lazy from exifmodern.write_engine.canon_vrd import write_dr4_file, write_vrd_file
lazy from exifmodern.write_engine.flif import write_flif
lazy from exifmodern.write_engine.gif import write_gif
lazy from exifmodern.write_engine.icc_profile import write_icc_file
lazy from exifmodern.write_engine.indesign import write_indesign
lazy from exifmodern.write_engine.jpeg import write_jpeg
lazy from exifmodern.write_engine.jpeg2000 import write_jp2, write_jxl
lazy from exifmodern.write_engine.mie import write_mie
lazy from exifmodern.write_engine.new_values import NewValues
lazy from exifmodern.write_engine.pdf import write_pdf
lazy from exifmodern.write_engine.photoshop import write_psd
lazy from exifmodern.write_engine.png import write_png
lazy from exifmodern.write_engine.postscript import write_postscript
lazy from exifmodern.write_engine.ppm import write_ppm
lazy from exifmodern.write_engine.quicktime import write_movie
lazy from exifmodern.write_engine.raw_files import write_mrw_file, write_raf_file, write_x3f_file
lazy from exifmodern.write_engine.riff import write_riff
lazy from exifmodern.write_engine.tiff import write_tiff_file
lazy from exifmodern.write_engine.writer import Writer
lazy from exifmodern.write_engine.xmp import write_xmp_file

_BLOCK = 1 << 20
# types that can be made from nothing
CREATABLE_TYPES = frozenset({"XMP", "ICC", "MIE", "VRD", "DR4", "EXIF", "EXV"})
# files of a type that can be written, by extensions that cannot
_NOT_WRITTEN = {
    "TIFF": {"DCR", "K25", "KDC", "SRF"},
    "XMP": {"SVG", "INX", "NXD"},
    "JP2": {"J2C", "JPC"},
    "MOV": {"INSV"},
}
_WRITTEN_TYPES = frozenset(
    [
        "JPEG",
        "TIFF",
        "GIF",
        "CRW",
        "MRW",
        "ORF",
        "RAF",
        "RAW",
        "PNG",
        "MIE",
        "PSD",
        "XMP",
        "PPM",
        "EPS",
        "X3F",
        "PS",
        "PDF",
        "ICC",
        "VRD",
        "DR4",
        "JP2",
        "JXL",
        "EXIF",
        "AI",
        "AIT",
        "IND",
        "MOV",
        "EXV",
        "FLIF",
    ]
)
# returns False if the file is not of the type
type FileWriter = Callable[[Writer, FileData, BinaryIO], bool]


@dataclass(slots=True)
class Outcome:
    """What became of a file. Without errors, the output has the new one."""

    is_changed: bool = False
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    # the number of changes that ExifTool counts
    changes: int = 0

    @property
    def is_written(self) -> bool:
        return not self.errors


def type_of_name(name: str) -> str:
    """Return the type that the name of a file tells, or that an extension alone does."""
    extension = file_extension(name) or name.upper()
    types = types_of_extension(extension)
    return extension if len(types) > 1 else next(iter(types), "")


def is_creatable_name(name: str) -> bool:
    """Whether a file can be made from nothing. Source: ExifTool.pm, sub CanCreate."""
    extension = file_extension(name) or name.upper()
    file_type = type_of_name(name)
    return bool(file_type) and (extension in CREATABLE_TYPES or file_type in CREATABLE_TYPES)


def find_file_writer(file_type: str) -> FileWriter | None:
    """Return the writer of a type. This is not a table, because that would load all modules."""
    match file_type:
        case "JPEG" | "EXV":
            return write_jpeg
        case "PNG":
            return write_png
        case "FLIF":
            return write_flif
        case "JP2":
            return write_jp2
        case "JXL":
            return write_jxl
        case "RIFF" | "WEBP":
            return write_riff
        case "TIFF" | "ORF" | "RAW" | "EXIF":
            return write_tiff_file
        case "CRW":
            return write_crw_file
        case "DR4":
            return write_dr4_file
        case "VRD":
            return write_vrd_file
        case "MIE":
            return write_mie
        case "EPS" | "PS":
            return write_postscript
        case "IND":
            return write_indesign
        case "PSD":
            return write_psd
        case "GIF":
            return write_gif
        case "ICC":
            return write_icc_file
        case "PPM":
            return write_ppm
        case "MRW":
            return write_mrw_file
        case "PDF":
            return write_pdf
        case "RAF":
            return write_raf_file
        case "X3F":
            return write_x3f_file
        case "MOV":
            return write_movie
        case "XMP":
            return write_xmp_file
    return None


def can_write(name: str) -> bool:
    """Whether files with an extension are written when a folder is, or made with -o.

    ``name`` may also be only the extension. Source: sub CanWrite.
    """
    extension = file_extension(name) or name.upper()
    file_type = next(iter(types_of_extension(extension)), "")
    if (changes := user_changes()) and extension in changes.unwritable_types().get(file_type, ()):
        return False
    if file_type in _NOT_WRITTEN:
        return extension not in _NOT_WRITTEN[file_type]
    if file_type == "RIFF":
        return extension == "WEBP"
    return file_type in _WRITTEN_TYPES


def write_file(values: NewValues, data: FileData | None, output: BinaryIO, name: str) -> Outcome:
    """Write ``data`` with new values to ``output``, or a new file if there is no data.

    ``name`` is that of the old file, or of the new one if there is no old one. Its extension
    says what the file may be.
    """
    writer = new_writer(values, data)
    write_data(writer, data, output, name)
    check_changes(writer)
    return Outcome(
        is_changed=bool(writer.changes) and not writer.errors,
        errors=writer.errors,
        warnings=writer.session.warnings,
        messages=writer.messages,
        changes=writer.changes,
    )


def check_changes(writer: Writer) -> None:
    """Store an error if nothing changed because a part of the metadata is damaged."""
    if not writer.errors and not writer.changes and writer.had_demoted_error:
        writer.error("Nothing written due to metadata errors")


def new_writer(values: NewValues, data: FileData | None) -> Writer:
    session = Session("", "", file=data, options=values.session.options)
    session.mutes_conversions = True
    return Writer(session, values)


def write_data(
    writer: Writer, data: FileData | None, output: BinaryIO, name: str, wanted_type: str = ""
) -> None:
    """Write data with new values. The writer has the errors, if there are any.

    The file has to be of ``wanted_type`` if there is one.
    """
    extension, session = file_extension(name), writer.session
    if data is None:
        file_type = next(iter(types_of_extension(extension)), extension)
        if problem := _why_not_created(extension, file_type, writer.values):
            writer.error(problem)
            return
        types = [file_type]
        writer.say(0, f"Creating {file_type} file...")
    else:
        if name:
            writer.say(0, f"Rewriting {name}...")
        types = [*types_of_extension(extension)] or [*candidate_types(data[0:TEST_LENGTH], "")]
    start = data[0:TEST_LENGTH] if data is not None else b""
    if not writer.values.change_content:
        # nothing is to be written, so the file stays as it is
        if data:
            copy_data(data, 0, len(data), output)
        else:
            writer.error("Nothing to write")
        return
    origin = output.tell()
    is_written = is_supported = False
    for file_type in types:
        if start and not has_signature(start, file_type):
            continue
        write = find_file_writer(file_type)
        # whoever asks for one of the others by its name gets it written
        changes = user_changes()
        of_user = changes.unwritable_types().get(file_type, []) if changes else []
        is_refused = file_type == "TIFF" and extension in {*_NOT_WRITTEN[file_type], *of_user}
        is_supported = write is not None and not is_refused
        if write is None or not is_supported:
            if is_refused:
                # only the messages tell this
                writer.choose_directories(file_type)
            continue
        session.try_type(file_type)
        session.fields |= {"TIFF_TYPE": extension or "TIFF", "FILE_EXT": extension}
        writer.choose_directories(file_type)
        is_written = write(writer, data if data is not None else b"", output)
        if is_written or writer.errors:
            break
        output.seek(origin)
        output.truncate()
    # ExifTool has one more error for a file whose extension it does not know
    if not is_written and not (writer.errors and types_of_extension(extension)):
        writer.error(_why_not_written(start, extension, types, is_supported=is_supported))
    kind = session.text("FILE_TYPE")
    allowed = {wanted_type, *types_of_extension(wanted_type)}
    if wanted_type and not writer.errors and kind not in allowed:
        writer.error(f"Can't create {wanted_type} file from {kind}")
    if not writer.errors and output.tell() == origin:
        writer.error(
            f"Can't delete all meta information from {kind} file" if start else "Nothing to write"
        )


def _why_not_created(extension: str, file_type: str, values: NewValues) -> str:
    if not extension:
        return "Can't create file (unknown type)"
    if extension not in CREATABLE_TYPES and file_type not in CREATABLE_TYPES:
        return f"Can't create {extension} files"
    if "g" not in values.option("WriteMode").lower():
        return f"Not creating new {extension} file (disallowed by WriteMode)"
    return ""


def _why_not_written(start: bytes, extension: str, types: list[str], *, is_supported: bool) -> str:
    known = types_of_extension(extension)
    if not known:
        return "Writing of this type of file is not supported"
    if start and not any(has_signature(start, file_type) for file_type in types):
        problem = f"Not a valid {extension}"
        for file_type in candidate_types(start, "", by_signature=True):
            return f"{problem} (looks more like a {file_type})"
        return problem
    if not is_supported:
        return f"Writing of {extension} files is not yet supported"
    if extension == "RAW":
        return "Writing this type of RAW file is not supported"
    return "Format error in file"


def copy_data(data: FileData, start: int, size: int, output: BinaryIO) -> int:
    """Copy a part of a file. Return how much was there."""
    copied = 0
    while copied < size:
        piece = data[start + copied : start + min(size, copied + _BLOCK)]
        if not piece:
            break
        output.write(piece)
        copied += len(piece)
    return copied
