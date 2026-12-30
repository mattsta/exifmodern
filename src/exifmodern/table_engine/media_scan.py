"""Find metadata after the atoms of a QuickTime file, or somewhere in its media data.

Source: ../exiftool/lib/Image/ExifTool/QuickTime.pm, sub IdentifyTrailers, and
QuickTimeStream.pl, sub ScanMediaData.
"""

from __future__ import annotations

lazy import re

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.directories import Directory
lazy from exifmodern.table_engine.free_gps import read_free_gps
lazy from exifmodern.table_engine.insta360 import MAGIC, read_insta360
lazy from exifmodern.table_engine.jpeg_segments import process_gopro
lazy from exifmodern.table_engine.ligo_gps import process_ligo_gps
lazy from exifmodern.table_engine.mie import read_mie
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import tag_table
lazy from exifmodern.table_engine.timed_metadata import documents, stream_table
lazy from exifmodern.table_engine.values import FileData, Stream

_FOOTER_SIZE = 40
_BLOCK_SIZE = 0x8000
_SEARCHED = re.compile(rb"\0..\0freeGPS |GP\x06\0\0", re.DOTALL)
_MARK_SIZE = 12
# the first block is near the start of the media data, if there is one
_MAX_SCANNED = 20_000_000


@dataclass(frozen=True, slots=True)
class Trailer:
    kind: str
    start: int
    length: int

    @property
    def end(self) -> int:
        return self.start + self.length


def find_trailers(file: FileData) -> list[Trailer]:
    """Return the known trailers at the end of a file, in their order.

    Source: sub IdentifyTrailers.
    """
    trailers: list[Trailer] = []
    end = len(file)
    while end >= _FOOTER_SIZE:
        footer = file[end - _FOOTER_SIZE : end]
        if footer.endswith(MAGIC):
            kind, length = "Insta360", int.from_bytes(footer[:4], "little")
        elif footer[32:36] == b"&&&&":
            kind, length = "LigoGPS", int.from_bytes(footer[36:])
        elif match := re.search(
            rb"~\0\x04\0zmie~\0\0(?:\x06.{4}([\x10\x18])\x04|\x0a.{8}([\x10\x18])\x08)\Z",
            footer,
            re.DOTALL,
        ):
            order = "big" if (match[1] or match[2]) == b"\x10" else "little"
            data = footer[34:38] if match[1] else footer[30:38]
            kind, length = "MIE", int.from_bytes(data, "big" if order == "big" else "little")
        else:
            break
        if not length:
            break
        trailers.insert(0, Trailer(kind, end - length, length))
        if length > end:
            break
        end -= length
    return trailers


def read_trailer(session: Session, file: FileData, trailer: Trailer) -> None:
    match trailer.kind:
        case "LigoGPS":
            _read_ligo_trailer(session, file, trailer)
        case "Insta360" if session.has_option("ExtractEmbedded"):
            read_insta360(session, file, trailer.end)
        case "MIE":
            session.show_trailer("MIE", trailer.start, file, trailer.length)
            read_mie(session, file, trailer.start, trailer.end)


def _read_ligo_trailer(session: Session, file: FileData, trailer: Trailer) -> None:
    header = file[trailer.start : trailer.start + 8] if trailer.start >= 0 else b""
    if header[4:].lower() != b"skip":
        return
    if not session.has_option("ExtractEmbedded"):
        session.warn("Use the ExtractEmbedded option to decode timed GPS", 3)
        return
    length = int.from_bytes(header[:4]) - 16
    data = file[trailer.start + 8 : trailer.start + 8 + max(0, length)]
    if length > 0 and len(data) == length and data.startswith(b"LIGOGPSINFO\0"):
        if session.verbose is not None:
            session.verbose.dump(data, position=trailer.start + 8)
        directory = Directory(data=data, length=length, name="LigoGPSTrailer")
        process_ligo_gps(session, directory, stream_table())
    else:
        session.warn("Unrecognized data in LigoGPS trailer")


def scan_media_data(session: Session, file: FileData, start: int, length: int) -> None:
    """Look for blocks of GPS data that no atom tells about."""
    level = int(session.option("ExtractEmbedded") or 0)
    if session.timed.has_free_gps or not start:
        return
    if level > 2:
        length = len(file) - start
    stream, rest, position, verbose = Stream(file, start), b"", 0, session.verbose
    found = is_shown = False
    with documents(session):
        while length:
            size = min(_BLOCK_SIZE, length - position)
            piece = stream.read(size - len(rest)) if size > len(rest) else b""
            if not piece:
                break
            data = rest + piece
            match = _SEARCHED.search(data)
            if match is None:
                rest = data[-_MARK_SIZE:]
                position += len(data) - _MARK_SIZE
                if found or position < _MAX_SCANNED or level > 1:
                    continue
                break
            is_gopro = match[0].startswith(b"GP")
            if not is_gopro and len(data) < _BLOCK_SIZE:
                break
            if verbose is not None and not is_shown:
                verbose.say("---- Extract Embedded ----")
                verbose.enter()
                is_shown = True
            if is_gopro:
                if verbose is not None:
                    verbose.say(f"Unreferenced GoPro record at 0x{stream.position:x}")
                at = stream.position - len(data) + match.start()
                size = _read_gopro_records(session, file, at, length - (at - start))
                if size:
                    if not found:
                        # there may be some after the media data, too
                        length, found = len(file) - start, True
                    stream.position = at + size
                    position, rest = at + size - start, b""
                else:
                    rest = data[match.end() :]
                    position += match.end()
                continue
            found = True
            position += match.start()
            data = data[match.start() :]
            size = int.from_bytes(data[:4])
            if size < _MARK_SIZE:
                size = _MARK_SIZE
            else:
                if (missing := size - len(data)) > 0:
                    more = stream.read(missing)
                    if len(more) < missing:
                        break
                    data += more
                if verbose is not None:
                    verbose.directory("GPS", size=size)
                    verbose.dump(data, position=start + position)
                read_free_gps(session, data, position=start + position)
                session.timed.was_scanned = True
            position += size
            rest = data[size:]
    if verbose is not None and found:
        verbose.say("--------------------------")
        verbose.leave()


def _read_gopro_records(session: Session, file: FileData, position: int, length: int) -> int:
    """Read records in a row, and return how long they are. Source: GoPro.pm, sub ProcessGP6."""
    start, left = position, length
    table = tag_table("Image::ExifTool::GoPro::GPMF")
    with documents(session):
        while left > 16:
            header = file[position : position + 16]
            size = int.from_bytes(header[4:8])
            if size + 16 > left or not re.match(rb"GP..\0", header, re.DOTALL):
                break
            data = file[position + 16 : position + 16 + size]
            if len(header) < 16 or len(data) < size:
                break
            if data.startswith(b"DEVC"):
                session.fields["DOC_NUM"] = session.next_document()
                directory = Directory(data=data, length=size, data_position=position + 16)
                process_gopro(session, directory, table)
            position += size + 16
            left -= size + 16
    return position - start
