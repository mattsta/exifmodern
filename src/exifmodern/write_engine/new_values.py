"""The new values for tags, and which tags and groups they are for.

Source: lib/Image/ExifTool/Writer.pl, sub SetNewValue and those that it uses.
"""

from __future__ import annotations

lazy import re
lazy from collections.abc import Iterator, Sequence
lazy from dataclasses import field, replace

lazy from exifmodern.exiftool_compat.time_shift import ShiftOffsets, TimeShiftError, shift_time
lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.read_graph_runtime.value_text import serialized
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.convert import EvaluateInputs
lazy from exifmodern.table_engine.fixups import Fixup
lazy from exifmodern.table_engine.numbers import ValueFormatError, decimal
lazy from exifmodern.table_engine.session import OptionValue, Session, properties_for_perl
lazy from exifmodern.table_engine.tables import Lookup, is_same_id
lazy from exifmodern.write_engine.conversions import (
    ConversionError,
    NewItem,
    PerlWarning,
    ValueKind,
    as_text,
    convert_back,
    match_input,
    run,
    run_conversion,
    run_inverse,
)
lazy from exifmodern.write_engine.dispatch import checked_value
lazy from exifmodern.write_engine.groups import (
    DEFAULT_WRITE_GROUPS,
    DELETABLE_GROUPS,
    DELETABLE_GROUPS_2,
    DELETED_WITH,
    EXCLUDED_WITH,
    EXIF_DIRECTORIES,
    FAMILY_2_GROUPS,
    GENERAL_GROUPS,
    GROUPS_WITH_OWN_PLACE,
    JPEG_MAP,
    KEPT_GROUPS,
    REMOVED_WITH,
    WANTED_GROUP_NAMES,
)
lazy from exifmodern.write_engine.languages import rule_for_language
lazy from exifmodern.write_engine.position_tags import (
    POSITION_TAGS,
    PositionSources,
    delete_position,
    set_from_position,
)
lazy from exifmodern.write_engine.rules import WriteRule
lazy from exifmodern.write_engine.tag_names import (
    EXTRA_TABLE,
    extra_rule,
    find_writable_tags,
    shortcut_tags,
    tag_exists,
)
lazy from exifmodern.write_engine.xmp_values import check_plain_xmp

# the priority of a tag whose group was asked for
_WANTED = 1000
_ALWAYS_WRITTEN = 500
_UNSAFE, _PROTECTED, _WRITE_ONLY = 1, 2, 4
_PROTECTION = {
    1: "unsafe",
    2: "protected",
    3: "unsafe and protected",
    4: "write-only and unsafe",
}
# for a deleted group in which new tags are written after that
_GETS_TAGS = 2
# tags of the Metadata Working Group have this check, and are only written as others
_MWG_CHECK = "MWG::ReconcileIPTCDigest"
# XMP that is set as a whole has this in its WriteCheck. It also changes the value.
_CHECK_OF_XMP = "::CheckXMP("
_NEVER_FOUND = "xxx never delete xxx"
# what tags with an image say when they are asked whether they can be deleted
_EMPTIED = '$val = ""; return undef'
_NUMBERED_DIRECTORY = re.compile(r"(IFD|SubIFD|Version|Track)(\d+)", re.IGNORECASE)
_MIE_GROUP = re.compile(r"MIE(\d*-?)(\w+)", re.IGNORECASE)
_LANGUAGE = re.compile(
    r"([?*\w]+)-(?:([a-z]{2})(_[a-z]{2})"
    r"|([a-z]{2,3}|[xi])(-[a-z\d]{2,8}(?:-[a-z\d]{1,8})*)?)",
    re.IGNORECASE | re.ASCII,
)
_OPTION_CHANGE = re.compile(r"\s*(?:\$opts\{(\w+)\}\s*=\s*(\d+)|delete \$opts\{(\w+)\})\s*;")
_XMP_GROUP = re.compile(r"(?:MIE\d+|XM[LP]-[-\w]*\w)", re.IGNORECASE | re.ASCII)


@dataclass(slots=True, eq=False)
class NewValue:
    """What is to be written for a tag in one group."""

    rule: WriteRule
    write_group: str
    order: int
    # the values to write, or None to delete the tag
    values: list[NewItem] | None = None
    # only these are replaced or deleted. None stands for any value, and "" for no tag at all.
    old_values: list[NewItem] | None = None
    # whether the tag is added where it is missing, or only where its directory is there
    creates: bool | None = None
    creates_groups: bool = True
    only_edits: bool = False
    only_creates: bool = False
    # all groups in family 0 where the tag is created
    create_groups: set[str] = field(default_factory=set)
    want_group: str | None = None
    keeps_earlier: bool = False
    # the number of values that were added after saving
    later_values: int | None = None
    shift: str | None = None
    # what the first shift came to, for the others
    shift_offsets: ShiftOffsets | None = None
    save: int = 0
    # for maker notes that were copied: the offsets in them
    fixup: Fixup | None = None

    @property
    def is_conditional(self) -> bool:
        return self.old_values is not None


@dataclass(frozen=True, slots=True)
class SetOptions:
    """How a value is set. The names in ExifTool are those of the options of SetNewValue."""

    kind: ValueKind | None = None
    # add to a list or replace an old value, instead of replacing all of them
    adds: bool = False
    adds_if_list: bool = False
    deletes: bool = False
    group: str | None = None
    # 1 forgets earlier new values for the tag, and 2 does only that
    replace: int = 0
    protected: int = 0
    # leave out tags that can only be written, such as one that makes a link to the file. A file
    # may have a tag with the same name.
    protects_write_only: bool = False
    edit_only: bool = False
    edit_group: bool = False
    # 0 to shift if the tag can be, and 1 or -1 for the direction
    shift: int | None = None
    no_flat: bool = False
    no_shortcut: bool = False
    protect_saved: int | None = None
    ignore_permanent: bool = False
    create_groups: set[str] | None = None
    list_only: bool | None = None
    set_tags: set[int] | None = None
    fixup: Fixup | None = None
    # what Perl's $1 and $2 have from the caller, which some expressions take for numbers that they
    # did not find. The program exiftool has the name and the value of an argument there.
    earlier_match: tuple[str, str] | None = None


@dataclass(frozen=True, slots=True)
class SetResult:
    """How many tags were set, and what ExifTool warns of."""

    count: int
    message: str = ""


@dataclass(slots=True)
class _Candidate:
    rule: WriteRule
    write_group: str
    priority: int


@dataclass(frozen=True, slots=True)
class _WantedGroup:
    """A group that a tag has to be in, such as ``1xmp-dc``, with its family if that is given."""

    family: int | None
    name: str


class _Refused(Exception):
    """A tag cannot be set to a value. ``level`` is that of -v which tells it at once."""

    def __init__(self, message: str, level: int = 2) -> None:
        super().__init__(message)
        self.level = level


class _Skipped(Exception):
    """A tag is left out, and that is fine."""


class _OnlyOthers(Exception):
    """A tag is not set itself, but those that it writes are."""


class NewValues:
    """All new values, by tag, and the groups that are deleted."""

    def __init__(self, options: dict[str, OptionValue] | None = None) -> None:
        self.session = Session("", "", options=dict(options or {}), byte_order="MM")
        # no file was read, so these are not known
        for name in ("Make", "Model", "FileType"):
            del self.session.fields[name]
        self.session.new_value_of = self.named_value
        # 2 instead of 1 if tags were set after the group was deleted
        self.deleted_groups: dict[str, int] = {}
        # set by checks that accept a value but have something to say
        self.check_warning = ""
        self.warnings: list[str] = []
        # of maker notes that were copied. New EXIF gets the same.
        self.maker_note_order = ""
        # the modules of ExifTool that files needed whose tags were copied
        self.modules: set[str] = set()
        # what -v prints, and what stands before it for a tag that goes with another one
        self.messages: list[str] = []
        self.message_prefix = ""
        # what the tag Geotag loaded, for Geotime
        self.positions = PositionSources()
        self._entries: dict[int, list[NewValue]] = {}
        self._saved: dict[int, list[NewValue]] = {}
        self._saved_groups: dict[str, int] = {}
        self._saves = 0
        self._count = 0
        self._priorities: dict[str, int] = {}
        self.set_write_groups(())

    # --- what is there -----------------------------------------------------------------

    def __iter__(self) -> Iterator[NewValue]:
        for entries in [*self._entries.values()]:
            yield from entries

    def __bool__(self) -> bool:
        return bool(self._entries or self.deleted_groups)

    @property
    def change_content(self) -> bool:
        """Whether a file has to be written again, and not only renamed and the like."""
        return bool(self.deleted_groups) or any(
            not entry.rule.has("WritePseudo") and not entry.rule.has("WriteNothing")
            for entry in self
        )

    def for_rule(self, rule: WriteRule) -> list[NewValue]:
        return self._entries.get(id(rule), [])

    def find(self, rule: WriteRule, write_group: str = "") -> NewValue | None:
        """Return the new value of a tag for a group. Source: sub GetNewValueHash."""
        for entry in self.for_rule(rule):
            own = entry.write_group
            if (
                not write_group
                or own == write_group
                or own in {"QuickTime", "All"}
                or write_group == "All"
                or (own == "EXIF" and "IFD" in write_group)
            ):
                return entry
        return None

    def find_rules(self, name: str) -> list[WriteRule]:
        """Return the tags that can be written with a name."""
        return find_writable_tags(name, with_mwg=self.session.uses_mwg)

    def find_by_name(self, name: str) -> NewValue | None:
        """Return the new value that a name stands for, as in ``EXIF:Artist``.

        One that may be added goes before the others. Source: sub GetNewValue.
        """
        group, _, tag = name.rpartition(":")
        if not group and (rule := extra_rule(tag)) and rule.has("Writable"):
            return self.find(rule)
        found: NewValue | None = None
        for rule in self.find_rules(tag):
            info = rule.info
            for entry in self.for_rule(rule):
                own = info.group(1 if entry.write_group == info.group(0) else 0)
                if all(part in {entry.write_group, own} for part in group.split(":") if part):
                    found = entry
                    break
            if found is not None and found.creates is not None:
                break
        return found

    def counts(self) -> tuple[int, int]:
        """Return how many tags and groups change, and how many of them only the file system has.

        Source: sub CountNewValues.
        """
        rules = [rule for rule in self.rules() if not rule.has("WriteNothing")]
        pseudo = sum(rule.has("WritePseudo") for rule in rules)
        return len(rules) + len(self.deleted_groups), pseudo

    def rules(self) -> list[WriteRule]:
        return [entries[0].rule for entries in self._entries.values()]

    def warn_once(self, text: str) -> None:
        """Remember a warning that is not about one tag. It is given once."""
        if text not in self.warnings:
            self.warnings.append(text)

    def say(self, level: int, text: str) -> None:
        """Tell what is done, for the option -v."""
        if int(self.session.option("Verbose") or 0) > level:
            self.messages.append(text)

    def option(self, name: str) -> str:
        value = self.session.option(name)
        return "" if value is None else str(value)

    # --- setting -----------------------------------------------------------------------

    def set_write_groups(self, groups: Sequence[str]) -> None:
        """Choose the groups to write tags to, the first one first. Source: sub SetNewGroups."""
        names = [name.lower() for name in groups or DEFAULT_WRITE_GROUPS]
        self._priorities = {name: (len(names) - i) * 10 for i, name in enumerate(names)}
        self._priorities |= {"file": _ALWAYS_WRITTEN, "composite": _ALWAYS_WRITTEN}

    def set(
        self,
        name: str,
        value: NewItem | None = None,
        options: SetOptions | None = None,
        so_far: SetResult | None = None,
    ) -> SetResult:
        """Set a tag, or delete it without a value. ``name`` may begin with groups.

        ``so_far`` is the result for other tags that count as the same request.
        """
        options = options or SetOptions()
        if isinstance(value, list) and len(value) > 1:
            return self._set_list(name, value, options)
        if isinstance(value, list):
            value = value[0] if value else None
        group, colon, tag = name.rpartition(":")
        if colon and group and tag:
            options = replace(options, group=group, earlier_match=(group, tag))
        else:
            tag = name
        if tag.endswith("#") and len(tag) > 1:
            tag = tag[:-1]
            options = replace(options, kind="ValueConv", earlier_match=None)
        is_printed = self.session.option("PrintConv") not in {0, "0", ""}
        kind = options.kind or ("PrintConv" if is_printed else "ValueConv")
        options = replace(options, kind=kind)
        tag = tag.partition(" ")[0]
        tag = "*" if tag.lower() == "all" else tag
        return _Setter(self, tag, value, options, so_far or SetResult(0)).run()

    def _set_list(self, name: str, values: list[NewItem], options: SetOptions) -> SetResult:
        """Set tags that are lists to all values, and others to all of them as one text."""
        so_far = SetResult(0)
        for index, value in enumerate(values):
            item_options = replace(options, list_only=True, replace=0 if index else options.replace)
            result = self.set(name, value, item_options)
            so_far = SetResult(so_far.count + result.count, result.message or so_far.message)
        texts = [value for value in values if isinstance(value, str)]
        if len(texts) < len(values):
            return SetResult(so_far.count)
        text = (self.option("ListSep") or ", ").join(texts)
        return self.set(name, text, replace(options, list_only=False), so_far)

    def create(
        self,
        rule: WriteRule,
        write_group: str,
        protect_saved: int | None,
        *,
        deletes: bool,
    ) -> NewValue | None:
        """Return the entry to change, a new one if needed, or ``None`` if it is protected."""
        entry = self.find(rule, write_group)
        if entry is not None and entry.save:
            is_protected = protect_saved is not None and entry.save > protect_saved
            adds_to_it = (
                entry.keeps_earlier
                or deletes
                or (entry.old_values is not None and entry.shift is None)
            )
            if is_protected and not adds_to_it:
                return None
            self._saved.setdefault(id(rule), []).insert(
                0,
                replace(
                    entry,
                    values=None if entry.values is None else [*entry.values],
                    old_values=None if entry.old_values is None else [*entry.old_values],
                ),
            )
            entry.save = 0
            if is_protected and entry.values is not None:
                entry.later_values = len(entry.values)
        if entry is None:
            entry = NewValue(rule, write_group, self._count)
            self._count += 1
            self._entries.setdefault(id(rule), []).append(entry)
        return entry

    def forget(self, entry: NewValue) -> None:
        """Drop a new value. Source: sub RemoveNewValueHash."""
        entries = self._entries.get(id(entry.rule), [])
        entries[:] = [other for other in entries if other is not entry]
        if not entries:
            self._entries.pop(id(entry.rule), None)
        if entry.save:
            self._saved.setdefault(id(entry.rule), []).insert(0, entry)

    def forget_if_unprotected(
        self, rule: WriteRule, write_group: str, protect_saved: int | None
    ) -> None:
        entry = self.find(rule, write_group)
        if entry is not None and not (
            protect_saved is not None and entry.save and entry.save > protect_saved
        ):
            self.forget(entry)

    def forget_group(self, group: str) -> None:
        """Drop the new values of a group. Source: sub RemoveNewValuesForGroup."""
        removed = {name.lower() for name in (group, *REMOVED_WITH.get(group, ()))}
        for entry in [*self]:
            family_0, family_1 = entry.rule.info.group(0), entry.rule.info.group(1)
            own = family_1 if entry.write_group == family_0 else entry.write_group
            is_removed = bool(removed & {family_0.lower(), own.lower()})
            if entry.rule.has("KeepWhenDeleteAll"):
                # deleting this one changes the layout of the file, which "all" does not
                is_removed = False
            if "*" in {family_0, own} or is_removed:
                self.say(1, f"Removed new value for {own}:{entry.rule.info.name}")
                self.forget(entry)

    # --- saving ------------------------------------------------------------------------

    def save(self) -> int:
        """Remember all new values, so that ``restore`` can bring them back."""
        self._saves += 1
        for entry in self:
            entry.save = entry.save or self._saves
        self._saved = {}
        self._saved_groups = dict(self.deleted_groups)
        return self._saves

    def restore(self) -> None:
        for key, entries in [*self._entries.items()]:
            entries[:] = [entry for entry in entries if entry.save]
            if not entries:
                del self._entries[key]
        for key, entries in self._saved.items():
            self._entries.setdefault(key, []).extend(entries)
        self._saved = {}
        self.deleted_groups = dict(self._saved_groups)

    # --- getting -----------------------------------------------------------------------

    def values(self, entry: NewValue | None) -> list[NewItem]:
        """Return the values to write as a file has them. Source: sub GetNewValue."""
        if entry is None or not entry.values:
            return []
        rule = entry.rule
        values = [*entry.values]
        if rule.raw_inverse is not None or entry.shift is not None:
            try:
                values = [self._raw_value(entry, value) for value in values]
            except ConversionError as error:
                if message := error.message(rule.info.name):
                    self.session.warn(message)
                return []
        if len(values) > 1 and self.option("NoDups") not in {"", "0"}:
            values = [value for index, value in enumerate(values) if value not in values[:index]]
        return values

    def _raw_value(self, entry: NewValue, value: NewItem) -> NewItem:
        rule = entry.rule
        if entry.shift is not None and isinstance(value, str):
            value = checked_value(self, rule, value, "Raw")
        inverse = rule.raw_inverse
        if inverse is None or isinstance(inverse, (list, Lookup)) or not isinstance(value, str):
            return value
        try:
            inputs: EvaluateInputs = {}
            if isinstance(inverse, str) and "$tagInfo" in inverse:
                inputs = {"$tagInfo": properties_for_perl(rule.properties)}
            result = run_inverse(self.session, rule, "RawConvInv", inverse, value, inputs)
        except PerlWarning as warning:
            before = f"{warning} in " if str(warning) else ""
            raise ConversionError(before, " (RawConvInv)") from warning
        if result is None:
            raise ConversionError("")
        return as_text(result)

    def named_value(self, name: str) -> str | None:
        """Return the new value of a tag as text, if it has one."""
        value = self.value(self.find_by_name(name))
        return value if isinstance(value, str) else None

    def value(self, entry: NewValue | None) -> NewItem | None:
        values = self.values(entry)
        return values[0] if values else None


class _Setter:
    """Sets one name, which may stand for many tags."""

    def __init__(
        self,
        values: NewValues,
        tag: str,
        value: NewItem | None,
        options: SetOptions,
        so_far: SetResult,
    ) -> None:
        self.values = values
        self.tag = tag
        self.value = value
        self.options = options
        self.wanted: list[_WantedGroup] = []
        self.want_group = options.group or ""
        # the directories that the group stands for, if it does
        self.ifd = self.mie_group = self.track = ""
        self.message = so_far.message
        self.count = so_far.count
        self.has_match = False
        self.protection = ""
        self.not_created = ""
        self.set_preferred = False
        self.create_groups = options.create_groups

    def run(self) -> SetResult:
        options = self.options
        if not self._read_groups():
            return SetResult(0)
        if self._is_group_deletion() and (result := self._delete_group()):
            return result
        only_creates, only_edits, only_in_groups = self._write_mode()
        if only_creates and only_edits:
            return SetResult(0)
        self._name_directories()
        if "?" in self.tag or "*" in self.tag:
            self.options = replace(self.options, protects_write_only=True)
        original = self.tag
        matching = self._matching_tags()
        if isinstance(matching, SetResult):
            return matching
        if not matching:
            message = self.message if options.list_only else self._no_tag(original)
            if not options.list_only:
                self.values.say(2, message)
            return SetResult(self.count, message)
        candidates = [found for rule in matching if (found := self._candidate(rule))]
        preferred = self._preferred(candidates)
        highest: dict[str, int] = {}
        for found in candidates:
            if found.rule.info.group(0) == "QuickTime":
                name = found.rule.info.name.lower()
                highest[name] = max(highest.get(name, found.priority), found.priority)
        # those that write other tags come first, and the one that matters most is last
        candidates.sort(key=lambda found: (not found.rule.write_also, found.priority))
        self.values.check_warning = ""
        written: set[int] = set()
        for found in candidates:
            if id(found.rule) in written:
                continue
            is_list = found.rule.info.has("List")
            if options.list_only is not None and options.list_only != is_list:
                continue
            is_preferred = id(found.rule) in preferred
            if not is_preferred and found.rule.info.has("Avoid") and found.rule.write_also:
                continue
            try:
                value = self._set_tag(
                    found,
                    is_preferred=is_preferred,
                    is_highest=found.priority >= highest.get(found.rule.info.name.lower(), -999),
                    only_creates=only_creates,
                    only_edits=only_edits,
                    only_in_groups=only_in_groups,
                )
            except _Refused as refusal:
                self.message = str(refusal)
                self.values.say(refusal.level, self.message)
                continue
            except _Skipped:
                continue
            except _OnlyOthers:
                self.count += 1
                value = None
            self._write_also(found, value, written)
        return self._result(original, matching)

    # --- the groups --------------------------------------------------------------------

    def _read_groups(self) -> bool:
        """Read the groups before the name. Returns whether tags can be written by them."""
        for part in self.want_group.split(":"):
            found = re.fullmatch(r"(\d*)(.*)", part, re.DOTALL)
            assert found is not None
            family, name = int(found[1]) if found[1] else None, found[2]
            if not part:
                continue
            if name[:3].lower() == "id-":
                if family not in {None, 7}:
                    return False
                self.wanted.append(_WantedGroup(7, name[3:]))
                continue
            if family is not None and family > 2:
                return False
            if name.lower() not in {"*", "all"}:
                self.wanted.append(_WantedGroup(family, name.lower()))
        if not self.wanted:
            self.want_group = ""
        return True

    def _is_group_deletion(self) -> bool:
        return (
            self.tag == "*"
            and self.value is None
            and len(self.wanted) < 2
            and not any(
                group.family == 2 or (group.family is None and group.name in FAMILY_2_GROUPS)
                for group in self.wanted
            )
        )

    def _delete_group(self) -> SetResult | None:
        """Delete a whole group, or keep it although all are deleted."""
        want, keeps = self.want_group, self.options.replace > 1
        if want:
            is_any_xmp = re.fullmatch(r"XM[LP]-\*", want, re.IGNORECASE)
            names = [name for name in DELETABLE_GROUPS if name.lower() == want.lower()]
            names = [] if is_any_xmp else names
            if names and keeps:
                names += [*EXCLUDED_WITH.get(names[0], ()), *_directories_above(names[0])]
            if _XMP_GROUP.fullmatch(want):
                names.append(want.upper())
        else:
            names = [name for name in DELETABLE_GROUPS if name not in KEPT_GROUPS] + ["*"]
        if not names:
            if want.lower() in {name.lower() for name in DELETABLE_GROUPS_2}:
                # its tags are deleted one by one
                return None
            return SetResult(0, f"Not a deletable group: {want}")
        done: list[str] = []
        for name in names:
            if keeps:
                done += self._keep_group(name)
                continue
            also = DELETED_WITH.get(name, ())
            self.values.deleted_groups[name] = 1
            self.values.deleted_groups |= dict.fromkeys(also, 1)
            self.values.forget_group(name)
            done += [*also, name]
        if done:
            what = "Excluding from deletion" if keeps else "Deleting tags in"
            self.values.say(1, f"  {what}: {' '.join(sorted(done))}")
        return SetResult(1)

    def _keep_group(self, name: str) -> list[str]:
        """Take a group from those that are deleted. Return all that are kept because of it."""
        deleted = self.values.deleted_groups
        kept: list[str] = []
        is_kept = name in deleted
        if found := re.fullmatch(r"(XM[LP])(-.*)?", name, re.DOTALL):
            kind = found[1]
            if name == kind:
                for other in [*deleted]:
                    if other.removeprefix("-").startswith(f"{kind}-"):
                        del deleted[other]
                        kept += [] if other.startswith("-") else [other]
            elif f"{kind}-*" in deleted and f"-{name}" not in deleted:
                # the rest is deleted one namespace at a time
                kept += [kind] if deleted.pop(kind, None) else []
                deleted[f"-{name}"] = 1
                is_kept = True
        deleted.pop(name, None)
        return [*kept, name] if is_kept else kept

    def _write_mode(self) -> tuple[bool, bool, bool]:
        """Return whether tags are only created, only changed, and only put in old groups."""
        mode = self.values.option("WriteMode").lower() or "wcg"
        return (
            "w" not in mode,
            self.options.edit_only or "c" not in mode,
            self.options.edit_group or ("c" in mode and "g" not in mode),
        )

    def _name_directories(self) -> None:
        for group in self.wanted:
            if group.family not in {None, 1}:
                continue
            name = ""
            if found := _NUMBERED_DIRECTORY.fullmatch(group.name):
                kinds = {"ifd": "IFD", "subifd": "SubIFD", "version": "Version", "track": "Track"}
                name = kinds[found[1].lower()] + found[2]
                if name.startswith("Track"):
                    self.track = name
                else:
                    self.ifd = name
            elif group.name in EXIF_DIRECTORIES:
                name = EXIF_DIRECTORIES[group.name]
                if not (self.ifd and group.name in GENERAL_GROUPS):
                    self.ifd = name
            elif found := _MIE_GROUP.fullmatch(group.name):
                self.mie_group = name = f"MIE{found[1]}{found[2].capitalize()}"
            if name:
                pattern = re.compile(re.escape(name), re.IGNORECASE)
                self.want_group = pattern.sub(name, self.want_group, count=1)

    # --- the tags ----------------------------------------------------------------------

    def _matching_tags(self) -> list[WriteRule] | SetResult:
        """Return the tags with the name, or the result for those of a shortcut."""
        found = self.values.find_rules(self.tag)
        if found:
            return found
        if language := _LANGUAGE.fullmatch(self.tag):
            self.tag = language[1]
            region = language[3] or language[5] or ""
            code = (language[2] or language[4]).lower()
            # a country has two letters
            code += region.upper() if len(region) == 3 else region.lower()
            return [
                rule
                for source in self.values.find_rules(self.tag)
                if (rule := rule_for_language(source, code)) is not None
            ]
        names = [] if self.options.no_shortcut else shortcut_tags(self.tag)
        if not names:
            return []
        count, message = 0, ""
        for name in names:
            options = replace(self.options, no_shortcut=True)
            result = self.values.set(name, self.value, options)
            count += result.count
            message = result.message or message
        return SetResult(count, "" if count else message)

    def _no_tag(self, original: str) -> str:
        want = f"{self.want_group}:" if self.want_group else ""
        if not tag_exists(self.tag):
            if not re.fullmatch(r"[-\w*?]+", self.tag, re.ASCII):
                hint = " (remove the leading '$')" if self.tag.startswith("$") else ""
                return f"Invalid tag name '{self.tag}'{hint}"
            message = f"Tag '{want}{original}' is not defined"
            if "-" in original:
                message += " or has a bad language code"
            if not want and original.upper() == "TAG":
                message += f" (specify a writable tag name, not '{original}' literally)"
            return message
        if self.tag != original:
            return f"Tag '{self.tag}' does not support alternate languages"
        if self.want_group:
            return f"Sorry, {want}{original} doesn't exist or isn't writable"
        return f"Sorry, {original} is not writable"

    def _candidate(self, rule: WriteRule) -> _Candidate | None:
        """Return a tag with the group to write it to, if it is in the wanted groups."""
        self.tag = rule.info.name
        write_group, priority = "", 0
        if self.want_group:
            wanted = self._wanted_place(rule)
            if wanted is None:
                return None
            write_group, priority = wanted
        self.has_match = True
        if not rule.is_writable:
            return None
        group_0 = rule.info.group(0)
        if not write_group or (
            write_group in GROUPS_WITH_OWN_PLACE and rule.text("WriteGroup") != "All"
        ):
            write_group = rule.write_group or group_0
            if not priority and not (rule.info.has("Avoid") and rule.write_also):
                known = self.values._priorities
                priority = known.get(write_group.lower(), 0) or known.get(group_0.lower(), 0)
            priority += rule.preference
        if write_group == "XMP":
            write_group = rule.write_group or write_group
        protection = rule.number("Protected")
        if self.options.no_flat and rule.defines("Flat"):
            protection = _UNSAFE
        if self.options.protects_write_only and not protection and rule.has("WriteOnly"):
            protection = _WRITE_ONLY
        protection &= ~self.options.protected
        if protection:
            self.protection = _PROTECTION[protection]
            name = self._full_name(_Candidate(rule, write_group, priority))
            self.values.say(1, f"Sorry, {name} is {self.protection} for writing")
            return None
        return _Candidate(rule, write_group, priority)

    def _wanted_place(self, rule: WriteRule) -> tuple[str, int] | None:
        """Return the group to write to and the priority, or ``None`` for another group."""
        info = rule.info
        is_general = rule.text("WriteGroup") == "All"
        families = [info.group(0), info.group(1), info.group(2)]
        allowed = rule.text("AllowGroup")
        write_group, priority = "", _WANTED
        for group in self.wanted:
            name = WANTED_GROUP_NAMES.get(group.name, group.name)
            priority += rule.preference
            if group.family is None:
                if name == families[0].lower():
                    # a tag for all groups goes to the one that was asked for
                    write_group = write_group or (families[0] if is_general else "")
                    continue
                if name == families[2].lower():
                    continue
            elif group.family == 7:
                if is_same_id(info.tag_id, group.name):
                    continue
            elif group.family != 1 and not allowed:
                if name == families[group.family].lower():
                    continue
                if is_general and group.family == 0 and name in GENERAL_GROUPS:
                    write_group = write_group or "1"
                    continue
                return None
            if families[0] in {"EXIF", "SonyIDC"} or is_general:
                if not self.ifd or name != self.ifd.lower():
                    if not (is_general and not group.family and name in GENERAL_GROUPS):
                        return None
                    write_group = write_group or "1"
                    continue
                if is_general and name in GENERAL_GROUPS and group.family:
                    return None
                write_group = self.ifd
            elif families[0] == "QuickTime":
                if families[1] == "Track#":
                    if not self.track or name != self.track.lower():
                        return None
                    write_group = self.track
                else:
                    own = rule.table.text("WRITE_GROUP")
                    if not own or name != own.lower():
                        return None
                    write_group = own
            elif families[0] == "MIE":
                if not self.mie_group or name != self.mie_group.lower():
                    return None
                write_group = self.mie_group
                own = rule.table.text("WRITE_GROUP")
                if own and re.fullmatch(r"MIE\d+", write_group):
                    write_group = write_group + own.removeprefix("MIE")
            elif not (allowed and re.fullmatch(allowed, name, re.IGNORECASE)):
                if name != families[1].lower():
                    return None
        return write_group or rule.write_group or families[0], priority

    def _preferred(self, candidates: list[_Candidate]) -> set[int]:
        """Return the tags that are created. Others are only changed where they are."""
        chosen: set[int] = set()
        by_name: dict[str, list[_Candidate]] = {}
        for found in candidates:
            by_name.setdefault(found.rule.info.name.lower(), []).append(found)
        for group in by_name.values():
            highest = max(found.priority for found in group)
            best = [found for found in group if found.priority == highest]
            if highest == 0:
                continue
            avoided = [found for found in best if found.rule.info.has("Avoid")]
            if avoided and len(avoided) < len(best):
                best = [found for found in best if not found.rule.info.has("Avoid")]
            elif avoided and highest < _WANTED:
                best = _next_best(group, highest) or best
            chosen.update(id(found.rule) for found in best)
        return chosen

    # --- one tag -----------------------------------------------------------------------

    def _full_name(self, found: _Candidate) -> str:
        """Return a name with its group for messages. Source: sub GetWriteGroup1."""
        group = found.write_group
        if group in {"MakerNotes", "XMP", "Composite", "QuickTime"}:
            group = found.rule.info.group(1)
        return f"{group}:{found.rule.info.name}"

    def _set_tag(
        self,
        found: _Candidate,
        *,
        is_preferred: bool,
        is_highest: bool,
        only_creates: bool,
        only_edits: bool,
        only_in_groups: bool,
    ) -> NewItem | None:
        """Add a new value for one tag, and return it as the file has it."""
        rule, options, values = found.rule, self.options, self.values
        info, full_name = rule.info, self._full_name(found)
        is_list = info.has("List")
        is_permanent = rule.is_permanent
        if is_permanent is None:
            is_permanent = found.write_group == "MakerNotes"
        shift = self._shift(rule, full_name)
        value, is_raw = self._starting_value(
            rule, full_name, shift=shift, is_permanent=is_permanent
        )
        if value is not None and not is_raw:
            try:
                value = self._converted(rule, value, full_name)
            except ConversionError as error:
                self.message = error.message(full_name)
                if not self.message:
                    # it counts as written, because an expression did what there was to do
                    self.count += 1
                    return error.value
                if self.value is not None and not options.deletes:
                    raise _Refused(self.message) from error
                values.say(2, self.message)
                # a permanent tag that cannot be empty is refused below
                value = None if self.value is None else _NEVER_FOUND
        if options.replace:
            values.forget_if_unprotected(rule, found.write_group, options.protect_saved)
            for name in rule.write_also:
                prefix = f"{found.write_group}:" if rule.text("WriteGroup") == "All" else ""
                self.count += values.set(prefix + name, None, SetOptions(replace=2)).count
            if options.replace == 2:
                self.count += 1
                raise _Skipped
        if value is None:
            self._delete_tag(found, full_name, is_permanent=is_permanent)
        else:
            entry = values.create(
                rule,
                found.write_group,
                options.protect_saved,
                deletes=options.deletes and not shift,
            )
            if entry is None:
                self.count += 1
                raise _Skipped
            if is_list and not options.replace:
                entry.keeps_earlier = True
            entry.want_group = self.want_group or None
            entry.only_edits = entry.only_edits or only_edits
            if options.fixup is not None and info.has("MakerNotes"):
                entry.fixup = options.fixup
            adds = options.adds and (bool(shift) or is_list or not options.adds_if_list)
            if only_creates:
                entry.old_values = [""]
                entry.only_creates = True
            elif options.deletes or adds or shift:
                entry.old_values = entry.old_values or []
                if shift:
                    entry.shift = str(value)
                elif options.deletes:
                    if value != "" and not is_list:
                        entry.creates = False
                    old_values = value if isinstance(value, list) else [value]
                    entry.old_values += old_values
                    verb = "Replacing" if is_permanent else "Deleting"
                    place = " from list" if is_list else ""
                    for old in old_values:
                        text = old if isinstance(old, str) else serialized(old)
                        self._tell(f"{verb} {full_name}{place} if value is '{text}'")
            preference = rule.preference
            if info.group(0) == "QuickTime" and not is_highest:
                preference = 0
            if is_preferred or preference:
                self._mark_created(
                    entry,
                    is_changed_only=bool(is_permanent or shift),
                    only_edits=only_edits,
                    only_in_groups=only_in_groups,
                )
            if entry.creates:
                self._write_after_deletion()
            elif only_creates:
                reason = "avoided" if info.has("Avoid") else "not preferred"
                reason = "shifting" if shift and not info.has("Avoid") else reason
                self.not_created = "permanent" if is_permanent else reason
                values.say(2, f"Not creating {full_name} ({self.not_created})")
                raise _Skipped
            if shift or not options.deletes:
                _add_values(entry, value, is_list=is_list)
                verb = "Shifting" if shift else ("Adding" if options.adds else "Writing")
                condition = self._when_written(entry, only_creates=only_creates)
                self._tell(f"{verb} {full_name}{condition}")
        if options.set_tags is not None:
            options.set_tags.add(id(rule))
        self.set_preferred = self.set_preferred or is_preferred
        self.count += 1
        return value

    def _tell(self, text: str) -> None:
        self.values.say(1, f"{self.values.message_prefix}{text}")

    def _write_after_deletion(self) -> None:
        """Remember that deleted groups get new tags."""
        deleted = self.values.deleted_groups
        names = sorted(name for name, level in deleted.items() if level != _GETS_TAGS)
        self.values.deleted_groups = dict.fromkeys(deleted, _GETS_TAGS)
        if names:
            text = " ".join(names)
            self.values.say(1, f"  Writing new tags after deleting groups: {text}")

    def _when_written(self, entry: NewValue, *, only_creates: bool) -> str:
        """Say what has to be so in a file for a tag to be written, for -v."""
        rule, group = entry.rule, entry.write_group
        if rule.has("IsComposite"):
            others = ",".join(f"+{name}" for name in sorted(rule.write_also))
            return f" ({others}):" if others else ""
        if not entry.creates:
            return " if tag was deleted" if entry.old_values else " if tag exists"
        needs_group = f" if {group} exists" if not entry.creates_groups else ""
        if only_creates:
            return f"{needs_group} and tag doesn't" if needs_group else " if tag doesn't exist"
        return needs_group

    def _shift(self, rule: WriteRule, full_name: str) -> int:
        """Return the direction to shift a value in, or 0 to replace it."""
        options, shift = self.options, self.options.shift
        if shift is None:
            return 0
        is_list = rule.info.has("List")
        shiftable = "" if is_list else rule.properties.get("Shift")
        if not is_list and not shift:
            if options.adds:
                shift = 1
            # -= deletes a value if the tag has no time in it
            if options.deletes and shiftable == "Time":
                shift = -1
        if is_list:
            shift = 0
        if shift and self.value in {None, ""}:
            shift = 0
        if shiftable in {"", "0"} and (shift or (shiftable == "0" and options.deletes)):
            raise _Refused(f"{full_name} is not shiftable", 0)
        return shift

    def _starting_value(
        self, rule: WriteRule, full_name: str, *, shift: int, is_permanent: bool
    ) -> tuple[NewItem | None, bool]:
        """Return the value to convert, and whether it is as in the file already."""
        value, options = self.value, self.options
        if value is not None:
            is_list = rule.info.has("List")
            if options.adds and not shift and not is_list and not options.adds_if_list:
                raise _Refused(f"Can't add {full_name} (not a List type)")
            if shift:
                return self._shift_value(rule, str(value), shift, full_name), True
            if value == "" and options.deletes:
                return value, True
            if isinstance(value, dict) and not rule.has("Struct"):
                raise _Refused(f"Can't write a structure to {full_name}")
            return value, False
        if is_permanent:
            if options.ignore_permanent:
                raise _Skipped
            # it cannot be deleted, but it can be empty
            if rule.defines("DelValue"):
                return rule.text("DelValue"), True
            return "", False
        if options.adds or options.deletes:
            raise _Refused(f"No value to add or delete in {full_name}")
        return self._check_deletion(rule, full_name), True

    def _shift_value(self, rule: WriteRule, value: str, shift: int, full_name: str) -> str:
        if rule.text("Shift") == "Time":
            try:
                shift_time("2005:11:02 09:00:13.25-04:00", value, shift)
            except TimeShiftError as error:
                raise _Refused(f"{error} for {full_name}") from error
            return ("+" if shift > 0 else "-") + value
        number = decimal(value)
        if number is None:
            raise _Refused(f"Shift value for {full_name} is not a number")
        return number if shift > 0 else f"-{number}".replace("--", "")

    def _check_deletion(self, rule: WriteRule, full_name: str) -> str | None:
        """Ask the tag whether it can be deleted, and delete the group that it stands for.

        Return the text to set if it cannot, but may be empty.
        """
        if rule.info.name in POSITION_TAGS and rule.info.table.name == EXTRA_TABLE:
            delete_position(self.values, rule.info.name, self.want_group)
            self.count += rule.info.name != "Geosync"
            raise _Skipped
        check = rule.code("DelCheck")
        if check == _EMPTIED:
            return ""
        if isinstance(check, str) and _MWG_CHECK in check:
            self._update_digest()
            raise _OnlyOthers
        if isinstance(check, str):
            try:
                problem = run(self.values.session, check, {"$wantGroup": self.want_group or None})
            except PerlWarning as warning:
                problem = str(warning)
            if problem is not None:
                text = str(problem)
                if not text:
                    raise _OnlyOthers
                text += "" if text.endswith("delete") else " for"
                raise _Refused(f"{text} {full_name}")
        if rule.has("DelGroup") and not self.options.deletes:
            name = rule.info.name
            names = (name, *DELETED_WITH.get(name, ()))
            self.values.deleted_groups |= dict.fromkeys(names, 1)
            self.values.forget_group(name)
            self.values.say(0, f"  Deleting tags in: {' '.join(names)}")
            self.count += 1
            raise _Skipped
        return None

    def _converted(self, rule: WriteRule, value: NewItem, full_name: str) -> NewItem:
        kind = self.options.kind or "PrintConv"
        session = self.values.session
        want_group = self.want_group or None
        if rule.info.name in POSITION_TAGS and isinstance(value, str):
            name = rule.info.name
            return set_from_position(self.values, name, value, kind, self.want_group)
        value = convert_back(session, rule, value, kind, want_group, self.options.earlier_match)
        check = rule.code("WriteCheck")
        if isinstance(check, str) and isinstance(value, str) and _CHECK_OF_XMP in check:
            try:
                return check_plain_xmp(self.values, rule, value, kind)
            except ValueFormatError as error:
                raise ConversionError(f"{error} for ") from error
        if isinstance(check, str) and _MWG_CHECK in check:
            self._update_digest()
            raise ConversionError("", value=value)
        if isinstance(check, str) and isinstance(value, str):
            try:
                problem = run(session, check, {"$val": value})
            except PerlWarning as warning:
                raise ConversionError(f"{warning} for ") from warning
            if problem is not None:
                raise ConversionError(f"{problem} for " if problem else "", value=value)
        if rule.raw_inverse is not None:
            return value
        return checked_value(self.values, rule, value, kind)

    def _update_digest(self) -> None:
        """Let the digest of IPTC follow its changes, if it was right before.

        Source: MWG.pm, sub ReconcileIPTCDigest.
        """
        if any(map(self.values.for_rule, find_writable_tags("IPTCDigest"))):
            return
        name = "Photoshop:IPTCDigest"
        self.values.set(name, "old", SetOptions(protected=1, deletes=True))
        self.values.set(name, "new", SetOptions(protected=1))

    def _delete_tag(self, found: _Candidate, full_name: str, *, is_permanent: bool) -> None:
        if is_permanent:
            raise _Refused(f"Can't delete Permanent tag {full_name}", 1)
        if self.options.adds or self.options.deletes:
            self.values.say(1, "Adding/Deleting nothing does nothing")
            raise _Skipped
        self.values.forget_if_unprotected(found.rule, found.write_group, None)
        entry = self.values.create(found.rule, found.write_group, None, deletes=False)
        assert entry is not None
        entry.want_group = self.want_group or None
        self._tell(f"Deleting {full_name}")

    def _mark_created(
        self, entry: NewValue, *, is_changed_only: bool, only_edits: bool, only_in_groups: bool
    ) -> None:
        """Let a preferred tag be added where it is missing."""
        if is_changed_only:
            entry.creates = False
            return
        is_list = entry.rule.info.has("List")
        if not (
            (is_list and not self.options.deletes) or not entry.old_values or "" in entry.old_values
        ):
            return
        entry.creates = not only_edits
        entry.creates_groups = not only_in_groups
        if self.create_groups is None:
            self.create_groups = set()
        self.create_groups.add(entry.rule.info.group(0))
        entry.create_groups = self.create_groups

    def _write_also(self, found: _Candidate, value: NewItem | None, written: set[int]) -> None:
        """Set the tags that go with a tag, such as the length of a thumbnail."""
        rule, options = found.rule, self.options
        prefix = f"{found.write_group}:" if rule.text("WriteGroup") == "All" else ""
        # all expressions have the same value, and Perl warns of it only once
        known_texts: set[str] = set()
        # one of the tags that has others itself takes this away for those after it
        self.values.message_prefix = "+" if rule.write_also else self.values.message_prefix
        for name, source in sorted(rule.write_also.items()):
            also = SetOptions(
                kind="ValueConv",
                protected=options.protected | _PROTECTED,
                adds=options.adds,
                adds_if_list=options.adds_if_list,
                deletes=options.deletes,
                shift=options.shift,
                replace=options.replace,
                create_groups=self.create_groups,
                set_tags=written,
            )
            also, source = _changed_options(also, source)
            text = value if isinstance(value, str) else None
            try:
                result = run_conversion(
                    self.values.session,
                    source,
                    text,
                    match_input(options.earlier_match),
                    known_texts,
                )
                new = None if value is None or result is None else as_text(result)
                other = self.values.set(prefix + name, new, also)
                message = other.message
                self.count += other.count
                self.set_preferred = self.set_preferred or bool(other.count)
            except PerlWarning as warning:
                message = str(warning)
            if message:
                if not re.search(r" for [-\w:]+$", message):
                    message += f" for {name}"
                message = f"{message} in {self._full_name(found)} (WriteAlso)"
                self.message = self.message or message
                self.values.say(2, message)
        if rule.write_also:
            self.values.message_prefix = ""

    # --- the result --------------------------------------------------------------------

    def _result(self, original: str, matching: list[WriteRule]) -> SetResult:
        """Return what ExifTool warns of after all."""
        if self.message and not self.set_preferred:
            return SetResult(self.count, self.message)
        if self.count:
            warning = self.values.check_warning
            if warning:
                self.values.say(2, warning)
            elif int(self.values.option("Verbose") or 0):
                # with -v, ExifTool also returns what went wrong with less important tags
                warning = self.message
            return SetResult(self.count, warning)
        want = f"{self.want_group}:" if self.want_group else ""
        name = f"{want}{self.tag}"
        message = self.message
        if self.protection:
            if self.options.replace != 2:
                message = f"Sorry, {name} is {self.protection} for writing"
        elif not self.options.list_only:
            if "?" in original or "*" in original:
                if self.not_created:
                    message = f"No tags matching 'pre{original}' will be created"
                elif self.has_match:
                    message = f"Sorry, no writable tags matching '{want}{original}'"
                else:
                    message = f"No matching tags for '{want}{original}'"
            elif self.not_created:
                message = f"Not creating {name}"
            elif self.has_match:
                message = f"Sorry, {name} is not writable"
            elif self.want_group and matching:
                message = f"Sorry, {name} doesn't exist or isn't writable"
            else:
                message = f"Tag '{name}' is not defined"
        if message and not (self.protection or self.not_created):
            self.values.say(2, message)
        return SetResult(0, message)


def _changed_options(options: SetOptions, source: str) -> tuple[SetOptions, str]:
    """Apply what an expression does to %opts, and return what is left of it."""
    while found := _OPTION_CHANGE.match(source):
        source = source[found.end() :]
        if found[3] == "Type":
            options = replace(options, kind=None)
        elif found[1] == "EditGroup":
            options = replace(options, edit_group=found[2] != "0")
    return options, source


def _add_values(entry: NewValue, value: NewItem, *, is_list: bool) -> None:
    if not is_list:
        entry.values = [value]
        return
    added = value if isinstance(value, list) else [value]
    known = entry.values or []
    if entry.later_values is not None and len(known) >= entry.later_values:
        # values of a later argument stay behind these
        place = len(known) - entry.later_values
        entry.values = [*known[:place], *added, *known[place:]]
    else:
        entry.values = [*known, *added]


def _next_best(group: list[_Candidate], highest: int) -> list[_Candidate]:
    """Return the best tags that are not to be avoided, if there are others than these."""
    others = [
        found
        for found in group
        if found.priority
        and found.priority != highest
        and not found.rule.info.has("Avoid")
        and not found.rule.is_permanent
        and found.write_group != "MakerNotes"
    ]
    best = max((found.priority for found in others), default=0)
    return [found for found in others if found.priority == best]


def _directories_above(name: str) -> Iterator[str]:
    """Yield the segments and directories that a directory of a JPEG file may be in."""
    waiting = [name]
    while waiting:
        above = JPEG_MAP.get(waiting.pop(0), ())
        above = (above,) if isinstance(above, str) else above
        yield from above
        waiting.extend(above)
