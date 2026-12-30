"""Tags about a file or the program that ExifTool gives only when they are asked for by name.

Source: ../exiftool/lib/Image/ExifTool.pm, sub ExtractInfo, and MacOS.pm.
"""

from __future__ import annotations

lazy import os
lazy import random
lazy import re
lazy import subprocess
lazy import sys
lazy import uuid
lazy from contextlib import suppress
lazy from datetime import datetime
lazy from pathlib import Path

lazy from exifmodern.table_engine.apple_files import store_attribute
lazy from exifmodern.table_engine.directories import handle_tag, new_tag
lazy from exifmodern.table_engine.session import Session
lazy from exifmodern.table_engine.tables import tag_name, tag_table
lazy from exifmodern.table_engine.verbose import VerboseOutput

_SECONDS = 60


def add_program_tags(session: Session, number: int) -> None:
    """Add what does not depend on the file. ``number`` counts the files, from 0."""
    now = datetime.now().astimezone()
    wants_all = session.has_option("RequestAll")
    if wants_all or session.is_requested("Now"):
        offset = now.strftime("%z")
        text = f"{now:%Y:%m:%d %H:%M:%S}{offset[:3]}:{offset[3:5]}"
        session.add_extra_tag("Now", text)
    if wants_all or session.is_requested("NewGUID"):
        count, process = number % 0x100, os.getpid() & 0xFFFF
        chance = random.getrandbits(48)
        guid = f"{now:%Y%m%d%H%M%S}{count:02X}{process:04X}{chance:012X}"
        session.add_extra_tag("NewGUID", guid)
    if wants_all or session.is_requested("NewUUID"):
        session.add_extra_tag("NewUUID", uuid.uuid4().hex.upper())
    if wants_all or session.is_requested("FileSequence"):
        session.add_extra_tag("FileSequence", number)


def add_file_tags(session: Session, path: Path, verbose: VerboseOutput | None = None) -> None:
    """Add what the file system knows about a file. ``verbose`` is for tags of macOS."""
    wants_all = session.has_option("RequestAll")
    if wants_all or session.is_requested("BaseName"):
        session.add_extra_tag("BaseName", path.name.rpartition(".")[0] or path.name)
    if wants_all or session.is_requested("FilePath"):
        session.add_extra_tag("FilePath", os.path.realpath(path))
    status = path.stat()
    wants_attributes = session.has_option("SystemTags") or (
        wants_all and session.option("SystemTags") is None
    )
    if wants_attributes or session.is_requested("FileAttributes"):
        session.add_extra_tag(
            "FileAttributes", f"{status.st_mode & 0xF000} {status.st_mode & 0x0E00}"
        )
    attributes = {
        "FileDeviceNumber": status.st_dev,
        "FileInodeNumber": status.st_ino,
        "FileHardLinks": status.st_nlink,
        "FileUserID": status.st_uid,
        "FileGroupID": status.st_gid,
        "FileDeviceID": status.st_rdev,
        "FileBlockSize": status.st_blksize,
        "FileBlockCount": status.st_blocks,
    }
    for name, value in attributes.items():
        if wants_attributes or session.is_requested(name):
            session.add_extra_tag(name, value)
    if sys.platform == "darwin":
        # standard input is there, but has none of these
        with suppress(FileNotFoundError):
            session.verbose = verbose
            _add_mac_tags(session, path)
            session.verbose = None


# --- macOS ----------------------------------------------------------------------------------------


def _add_mac_tags(session: Session, path: Path) -> None:
    verbose = session.verbose
    level = session.option("RequestAll")
    wants_all = int(level or 0) > 1 or session.is_requested("MacOS:")
    if wants_all or session.is_requested("FileCreateDate"):
        created = datetime.fromtimestamp(path.stat().st_birthtime).astimezone()
        offset = created.strftime("%z")
        if verbose is not None:
            verbose.say("(running stat)")
        session.set_group1("MacOS")
        session.add_extra_tag(
            "FileCreateDate", f"{created:%Y:%m:%d %H:%M:%S}{offset[:3]}:{offset[3:5]}"
        )
        session.set_group1("")
    if path.is_file() and (
        wants_all or session.has_option("MDItemTags") or session.requests_prefix("mditem")
    ):
        if verbose is not None:
            verbose.say("(running mdls)")
        _add_search_attributes(session, path)
    if wants_all or session.has_option("XAttrTags") or session.requests_prefix("xattr"):
        if verbose is not None:
            verbose.say("(running xattr)")
        names = _output("xattr", os.fspath(path))
        if names:
            _add_extended_attributes(session, path, names.splitlines())


def _output(program: str, *arguments: str) -> str | None:
    try:
        completed = subprocess.run(
            [f"/usr/bin/{program}", *arguments], capture_output=True, check=True, timeout=_SECONDS
        )
    except OSError, subprocess.SubprocessError:
        return None
    return completed.stdout.decode("latin-1")


def _add_search_attributes(session: Session, path: Path) -> None:
    """Add what Spotlight knows. Source: MacOS.pm, sub ExtractMDItemTags."""
    output = _output("mdls", os.fspath(path))
    if not output:
        session.warn('Error running "mdls" to extract MDItem tags')
        return
    table = tag_table("Image::ExifTool::MacOS::MDItem")
    tag = ""
    items: list[str] | None = None
    verbose = session.verbose
    if verbose is not None:
        verbose.enter()
        verbose.directory("MDItem")
    for line in output.splitlines():
        value: str | list[str]
        if items is None:
            match = re.match(r"k?(\w+)\s*= (.*)", line, re.ASCII)
            if match is None:
                continue
            tag, text = match[1], match[2]
            if text == "(":
                items = []
                continue
            value = shown = _unquoted(text)
        elif line == ")":
            value, items = items, None
            if not value:
                continue
            shown = value[0]
        else:
            text = _unquoted(line.removeprefix("    ").removesuffix(","))
            items.append(text.replace('\\"', '"').replace("\\\\", "\\"))
            continue
        if not table.tags(tag):
            name = re.sub(r"_([a-z])", lambda found: found[1].upper(), tag.removeprefix("com_"))
            if verbose is not None:
                verbose.say(f"  [adding {tag}]")
            info = new_tag(table, tag, tag_name(name))
            if re.match(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", shown):
                info.value_conv = table.tags("MDItemFSCreationDate")[0].value_conv
                info.print_conv = "$self->ConvertDateTime($val)"
                info.properties["Groups"] = {"2": "Time"}
            if isinstance(value, list):
                info.properties["List"] = "1"
        handle_tag(session, table, tag, [*value] if isinstance(value, list) else value)
    if verbose is not None:
        verbose.leave()


def _unquoted(text: str) -> str:
    if text == "(null)":
        return ""
    return text[1:].removesuffix('"') if text.startswith('"') else text


def _add_extended_attributes(session: Session, path: Path, names: list[str]) -> None:
    """Source: MacOS.pm, sub ExtractXAttrTags."""
    verbose = session.verbose
    if verbose is not None:
        verbose.enter()
        verbose.directory("XAttr")
    for name in names:
        digits = _output("xattr", "-px", name, os.fspath(path))
        if digits is not None:
            store_attribute(session, name, bytes.fromhex(digits))
    if verbose is not None:
        verbose.leave()
