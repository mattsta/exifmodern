"""Write what macOS keeps for a file outside of it.

Source: lib/Image/ExifTool/MacOS.pm, sub SetMacOSTags.
"""

from __future__ import annotations

lazy import re
lazy import subprocess
lazy import sys
lazy from typing import Literal

lazy from exifmodern.exiftool_compat.core import convert_unix_time, get_unix_time
lazy from exifmodern.write_engine.new_values import NewValue
lazy from exifmodern.write_engine.tag_names import extra_rule, find_writable_tags
lazy from exifmodern.write_engine.writer import Writer

_TAGS = (
    *("FileCreateDate", "MDItemFinderComment", "MDItemFSCreationDate", "MDItemFSLabel"),
    *("MDItemUserTags", "XAttrQuarantine", "XAttrMDItemWhereFroms"),
)
_ATTRIBUTES = {
    "XAttrQuarantine": "com.apple.quarantine",
    "XAttrMDItemWhereFroms": "com.apple.metadata:kMDItemWhereFroms",
}
_LABELS = 8
# what xattr returns if a file does not have an attribute
_NO_ATTRIBUTE = 256


def set_mac_tags(writer: Writer, name: str) -> Literal[1, 0, -1]:
    """Return 1 if something was set, or -1 after an error."""
    result: Literal[1, 0, -1] = 0
    for tag in _TAGS:
        entry = _entry(writer, tag)
        if entry is None:
            continue
        if sys.platform != "darwin":
            if tag == "FileCreateDate":
                continue
            writer.warn("Can only set MDItem tags on MacOS")
            break
        done = _set_tag(writer, name, tag, entry)
        if done == 1 or not result:
            result = done
    return result


def _entry(writer: Writer, tag: str) -> NewValue | None:
    rule = extra_rule(tag)
    rules = [rule] if rule is not None else find_writable_tags(tag)
    return next((entry for rule in rules for entry in writer.values.for_rule(rule)), None)


def _set_tag(writer: Writer, name: str, tag: str, entry: NewValue) -> Literal[1, 0, -1]:
    values = [str(value) for value in writer.values.values(entry)]
    value = values[0] if values else None
    how = writer.is_overwriting(entry)
    is_list = entry.rule.info.has("List")
    if not is_list and how <= 0:
        if how < 0:
            what = "Shifting" if entry.shift is not None else "Conditional replacement"
            writer.warn(f"{what} of MacOS {tag} not yet supported")
        return 0
    result: Literal[1, 0, -1] = 0
    status = 0
    ignored = None
    if tag in {"MDItemFSCreationDate", "FileCreateDate"}:
        value = _local_date(value or "")
        command = ["/usr/bin/setfile", "-d", value, name]
    elif tag == "MDItemUserTags":
        if how < 0 and entry.old_values:
            deleted = ",".join(map(str, entry.old_values))
            status = _run(["/usr/local/bin/tag", "-r", deleted, name])
            if not status:
                writer.say_value(f"- {tag}", deleted)
                result = 1
                if not values:
                    return result
        value = ",".join(values)
        command = ["/usr/local/bin/tag", "-s" if how > 0 else "-a", value, name]
        if how > 0:
            writer.say(1, f"    - {tag} = (all)")
        value = value or None
    elif tag in _ATTRIBUTES:
        command = ["/usr/bin/xattr", "-d", _ATTRIBUTES[tag], name]
        ignored = _NO_ATTRIBUTE
    else:
        command = _finder_command(tag, value, name)
        if tag == "MDItemFinderComment":
            value = value or ""
    status = status or _run(command)
    if not status:
        if value is not None:
            writer.say_value(f"+ {tag}", value)
        return 1
    if status != ignored:
        program = command[0].rpartition("/")[2]
        writer.warn(f'Error {status} running "{program}" to set {tag}')
        return result or -1
    return result


def _local_date(value: str) -> str:
    """Return a date as setfile wants it, in local time."""
    if re.search(r"[-+Z]", value):
        seconds = get_unix_time([value, 1])
        if seconds:
            value = str(convert_unix_time([seconds, 1]))
            value = re.sub(r"[-+].*", "", value)
    return re.sub(r"(\d{4}):(\d{2}):(\d{2})", r"\2/\3/\1", value, count=1)


def _finder_command(tag: str, value: str | None, name: str) -> list[str]:
    """Return a script for the Finder, which sets the comment and the colour of a file."""
    path = re.sub(r'([\\"])', r"\\\1", name)
    if tag == "MDItemFinderComment":
        text = re.sub(r'([\\"])', r"\\\1", value or "")
        attribute = "comment"
    else:
        text = str(_LABELS - int(value)) if value and value != "0" else "0"
        attribute = "label index"
    return [
        "/usr/bin/osascript",
        *("-e", f'set fp to POSIX file "{path}" as alias'),
        *("-e", f'tell application "Finder" to set {attribute} of file fp to "{text}"'),
    ]


def _run(command: list[str]) -> int:
    """Run a program and return its status as Perl's function system does."""
    arguments = [part.encode("latin-1") for part in command]
    try:
        done = subprocess.run(arguments, capture_output=True, check=False)
    except OSError:
        return -1
    return done.returncode << 8 if done.returncode >= 0 else -done.returncode
