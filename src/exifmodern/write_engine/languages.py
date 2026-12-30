"""Entries for tags in other languages, such as ``Title-de``. Tables name the way in LANG_INFO."""

from __future__ import annotations

lazy import re
lazy from dataclasses import replace

lazy from exifmodern.table_engine.tables import tag_name
lazy from exifmodern.write_engine.rules import WriteRule

_LOCALE = re.compile(r"[a-z]{2}[-_][A-Z]{2}")
_WITH_COUNTRY = re.compile(r"([a-z]{2,3}|[xi])(-[a-z]{2})\b(.*)", re.ASCII | re.IGNORECASE)
_IN_NAME = re.compile(
    r"(\w+)[-_]([a-z]{2,3}|[xi])([-_][a-z\d]{2,8}([-_][a-z\d]{1,8})*)?", re.ASCII | re.IGNORECASE
)


def standard_case(code: str) -> str:
    """Source: XMP.pm, sub StandardLangCase."""
    found = _WITH_COUNTRY.match(code)
    return found[1].lower() + found[2].upper() + found[3].lower() if found else code.lower()


def split_language(name: str) -> tuple[str, str | None]:
    """Return a name without its language code, and the code. It is empty for the default.

    Source: XMPStruct.pl, sub GetLangCode.
    """
    found = _IN_NAME.fullmatch(name)
    if found is None:
        return name, None
    region = found[3] or ""
    code = found[2].lower() + (region.upper() if len(region) == 3 else region.lower())
    code = code.replace("_", "-")
    return found[1], "" if code == "x-default" else code


def rule_for_language(rule: WriteRule, code: str) -> WriteRule | None:
    """Return the entry of a tag for a language, or ``None`` if it cannot have one.

    Source: subs GetLangInfo in MIE.pm, PNG.pm, WriteQuickTime.pl and XMP.pm.
    """
    match rule.table.text("LANG_INFO").removeprefix("Image::ExifTool::"):
        case "MIE::GetLangInfo":
            if not _LOCALE.fullmatch(code) or rule.text("Writable") not in {"", "0", "string"}:
                return None
            code = code.replace("-", "_")
        case "PNG::GetLangInfo":
            if rule.info.sub_directory is not None:
                return None
            code = standard_case(code.replace("_", "-"))
        case "QuickTime::GetLangInfo":
            writable = rule.properties.get("Writable", rule.table.properties.get("WRITABLE"))
            if writable in {None, "", "0"}:
                return None
            code = code.replace("_", "-")
        case "XMP::GetLangInfo":
            if rule.text("Writable") != "lang-alt":
                return None
            code = code.replace("_", "-")
        case _:
            return None
    return _entry(rule, code)


def _entry(rule: WriteRule, code: str) -> WriteRule:
    """Source: Writer.pl, sub GetLangInfo."""
    info = rule.info
    tag_id = f"{info.tag_id}-{code}"
    if known := rule.table.rules(tag_id):
        return known[0]
    made = replace(
        rule,
        info=replace(info, tag_id=tag_id, name=tag_name(f"{info.name}-{code}")),
        language=code,
        source=rule,
    )
    rule.table.add(made)
    return made
