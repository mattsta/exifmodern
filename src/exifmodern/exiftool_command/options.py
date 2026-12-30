"""The options of ExifTool's API, as a command line sets them.

Source: lib/Image/ExifTool.pm, sub Options.
"""

from __future__ import annotations

lazy import os
lazy import re
lazy import time

lazy from exifmodern.read_graph_runtime.file_tags import requested_tags
lazy from exifmodern.table_engine.charsets import character_set_name
lazy from exifmodern.table_engine.session import OptionValue
lazy from exifmodern.table_engine.tables import translations
lazy from exifmodern.table_engine.tag_shortcuts import expand_shortcuts

# options that work, but are not in ExifTool's list
_OTHER_NAMES = ("Debug", "EncodeHangs", "GeoDir", "LigoGPSScale", "List", "ListSep", "XMPShorthand")
_CHARSETS_WITHOUT_DEFAULT = frozenset({"CharsetEXIF", "CharsetFileName", "CharsetRIFF"})
_NAME_CHARACTERS = re.compile(r"[^-\w#]", re.ASCII)


# what Compact and XMPShorthand can have
_WORDS = {
    "Compact": frozenset(
        [
            "nopadding",
            "noindent",
            "nonewline",
            "shorthand",
            "onedesc",
            "all",
            "allspace",
            "allformat",
            "nonewlines",
            "nospace",
            "nospaces",
            "nopad",
            "onedescr",
            "0",
            "1",
            "2",
            "3",
            "4",
            "5",
        ]
    ),
    "XMPShorthand": frozenset("012"),
}


def _unknown_word(name: str, text: str) -> str:
    """Return the first word that an option cannot have, or an empty text."""
    words = re.findall(r"\w+", text, re.ASCII)
    return next((word for word in words if word.lower() not in _WORDS[name]), "")


# those in the list of -api
OPTION_NAMES = [
    "Binary",
    "ByteOrder",
    "ByteUnit",
    "Charset",
    "CharsetEXIF",
    "CharsetFileName",
    "CharsetID3",
    "CharsetIPTC",
    "CharsetPhotoshop",
    "CharsetQuickTime",
    "CharsetRIFF",
    "Compact",
    "Composite",
    "Compress",
    "CoordFormat",
    "DateFormat",
    "Duplicates",
    "Escape",
    "Exclude",
    "ExtendedXMP",
    "ExtractEmbedded",
    "FastScan",
    "Filter",
    "FilterW",
    "FixBase",
    "Geolocation",
    "GeolocAltNames",
    "GeolocFeature",
    "GeolocMinPop",
    "GeolocMaxDist",
    "GeoMaxIntSecs",
    "GeoMaxExtSecs",
    "GeoMaxHDOP",
    "GeoMaxPDOP",
    "GeoMinSats",
    "GeoHPosErr",
    "GeoSpeedRef",
    "GeoUserTag",
    "GlobalTimeShift",
    "GPSQuadrant",
    "Group#",
    "HexTagIDs",
    "HtmlDump",
    "HtmlDumpBase",
    "IgnoreGroups",
    "IgnoreMinorErrors",
    "IgnoreTags",
    "ImageHashType",
    "KeepUTCTime",
    "Lang",
    "LargeFileSupport",
    "LimitLongValues",
    "ListItem",
    "ListJoin",
    "ListSplit",
    "MakerNotes",
    "MDItemTags",
    "MissingTagValue",
    "NoMandatory",
    "NoMultiExif",
    "NoPDFList",
    "NoWarning",
    "Password",
    "Plot",
    "PrintCSV",
    "PrintConv",
    "QuickTimeHandler",
    "QuickTimePad",
    "QuickTimeUndLang",
    "QuickTimeUTC",
    "RequestAll",
    "RequestTags",
    "SaveBin",
    "SaveFormat",
    "SavePath",
    "ScanForXMP",
    "Sort",
    "Sort2",
    "StrictDate",
    "StrictWrite",
    "StrictXMP",
    "Struct",
    "StructFormat",
    "SystemTags",
    "SystemTimeRes",
    "TextOut",
    "TimeZone",
    "UndefTags",
    "Unknown",
    "UserParam",
    "Validate",
    "Verbose",
    "WindowsLongPath",
    "WindowsWideFile",
    "WriteMode",
    "XAttrTags",
    "XMPAutoConv",
]
_NAMES = {name.lower(): name for name in (*OPTION_NAMES, *_OTHER_NAMES)}


class CommandOptions:
    """The options for one command, and the values that a user gave names."""

    def __init__(self) -> None:
        self.values: dict[str, OptionValue] = {"Duplicates": 0}
        self.user_values: dict[str, str] = {}
        # their names with the capitals that they had
        self.user_names: dict[str, str] = {}

    def get(self, name: str) -> OptionValue:
        return self.values.get(name)

    def is_on(self, name: str) -> bool:
        return self.values.get(name) not in {None, "", "0", 0}

    def set(self, name: str, value: OptionValue) -> str:
        """Set an option. Return what is wrong with the value, if anything is."""
        adds = name.endswith("+") and name.lower() not in _NAMES
        name = name.removesuffix("+") if adds else name
        name = _NAMES.get(name.lower(), name)
        name = re.sub(r"^group(?=\d*$)", "Group", name, flags=re.IGNORECASE)
        text = "" if value is None else str(value)
        if name.startswith("Charset") or name == "IPTCCharset":
            return self._set_charset(name, text)
        match name:
            case "Lang":
                if value is None or text == "en":
                    self.values.pop("Lang", None)
                elif translations(text):
                    self.values["Lang"] = text
            case "UserParam":
                self._set_user_value(value)
            case "RequestTags":
                known = self.values.get(name)
                added = requested_tags(expand_shortcuts(re.findall(r"[-\w?*:]+", text, re.ASCII)))
                self.values[name] = None if value is None else f"{known or ''} {added}".strip()
            case "NoWarning":
                return self._set_unwanted_warnings(value, adds=adds)
            case "ImageHashType":
                if text.upper() not in {"MD5", "SHA256", "SHA512"}:
                    return self._wrong(name, value)
                self.values[name] = text.upper()
            case "StructFormat":
                if value is not None and text.upper() not in {"JSON", "JSONQ"}:
                    return self._wrong(name, text)
                self.values[name] = None if value is None else text.upper()
            case "ByteUnit":
                kinds = {"S": "SI", "M": "SI", "I": "Binary", "B": "Binary"}
                if text[:1].upper() not in kinds:
                    return self._wrong(name, value)
                self.values[name] = kinds[text[:1].upper()]
            case "ListJoin":
                self.values["List"] = int(value is None)
                if value is not None:
                    self.values["ListSep"] = value
            case "Exclude" if value is not None:
                # a text is one tag, and there is none with a space
                tags = (
                    [] if re.search(r"\s", text) else expand_shortcuts([text], keeps_suffix=False)
                )
                self.values[name] = " ".join(tags) or None
            case "Plot" if value is not None and self.values.get(name) is not None:
                self.values[name] = f"{self.values[name]},{text}"
            case "Compact" | "XMPShorthand" if wrong := _unknown_word(name, text):
                return self._wrong(name, wrong)
            case "TimeZone":
                self.values[name] = value
                if text:
                    os.environ["TZ"] = text
                    time.tzset()
            case "IgnoreTags" | "IgnoreGroups" if value is not None:
                words = re.findall(r"[-\w?*:#]+", text, re.ASCII)
                words = expand_shortcuts(words) if name == "IgnoreTags" else words
                self.values[name] = " ".join(filter(None, (str(self.get(name) or ""), *words)))
            case _:
                self.values[name] = value
        return ""

    def _wrong(self, name: str, value: OptionValue) -> str:
        if value is None:
            return f"Can't set {name} to undef"
        return f"Invalid {name} setting '{value}'"

    def _set_charset(self, name: str, text: str) -> str:
        if text not in {"", "0"}:
            charset = character_set_name(text)
            if charset is None:
                return f"Invalid Charset {text}"
            self.values["CharsetIPTC" if name == "IPTCCharset" else name] = charset
        elif name in _CHARSETS_WITHOUT_DEFAULT:
            self.values[name] = text or None
        else:
            self.values[name] = "MacRoman" if name == "CharsetQuickTime" else "Latin"
        return ""

    def _set_user_value(self, value: OptionValue) -> None:
        """Set or delete a value of the user. A ``#`` after the name makes it a tag as well."""
        if value is None:
            self.user_values = {}
            return
        name, equals, text = str(value).partition("=")
        is_forced = name.endswith("^")
        name = _NAME_CHARACTERS.sub("", name)
        key = name.lower()
        self.user_names[key] = name
        for known in (key, f"{key}#", key.removesuffix("#")):
            self.user_values.pop(known, None)
        if equals and (text or is_forced):
            self.user_values[key] = text

    def _set_unwanted_warnings(self, value: OptionValue, *, adds: bool) -> str:
        if value is not None:
            try:
                re.compile(str(value))
            except re.error as error:
                return f"NoWarning: {_in_words_of_perl(error, str(value))}"
        known = self.values.get("NoWarning")
        if adds and known is not None:
            value = known if value is None else f"{known}|{value}"
        self.values["NoWarning"] = value
        return ""


# what Perl says about a wrong pattern, by what Python says
_PATTERN_PROBLEMS = {
    "missing ), unterminated subpattern": "Unmatched (",
    "unbalanced parenthesis": "Unmatched )",
    "unterminated character set": "Unmatched [",
    "nothing to repeat": "Quantifier follows nothing",
}


def _in_words_of_perl(error: re.PatternError, pattern: str) -> str:
    problem = _PATTERN_PROBLEMS.get(error.msg)
    if problem is None or error.pos is None:
        return str(error)
    end = error.pos + 1
    place = f"{pattern[:end]} <-- HERE {pattern[end:]}"
    return f"{problem} in regex; marked by <-- HERE in m/{place}/"
