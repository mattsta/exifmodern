"""The bytecode interpreter.

One :class:`Interpreter` runs one program once. Instructions dispatch through a table
keyed by instruction class; each handler reads registers, writes registers, and returns
``None``, or a :class:`_Signal` when it interrupts straight-line execution.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from enum import Enum, auto
from functools import cmp_to_key
from itertools import zip_longest

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.disassembler import walk_instructions
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.errors import (
    SafeExpressionCompileError,
    SafeExpressionLimitError,
    SafeExpressionUnsupportedError,
    SafeExpressionVmError,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.external_functions import (
    ExternalFunctionError,
    ExternalValue,
    FunctionRegistry,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.policy import ExecutionPolicy
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression import bytecode as bc
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    BYTECODE_VERSION,
    ArrayReferenceValue,
    HashReferenceValue,
    SafeExpressionProgram,
    SafeExpressionResult,
    ScalarReferenceValue,
    VmInputs,
    VmInstruction,
    VmRegisters,
    VmScalar,
    VmValue,
    context_path_input_name,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.pack_template import (
    parse_pack_template,
    template_codes,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.regex_translation import (
    compiled_regex,
    translate_regex,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm import binary, coerce, strings
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.containers import (
    PLAIN_TYPES,
    REFERENCES,
    Array,
    Cell,
    Hash,
    InputItems,
    reference_text,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.convert import (
    Exporter,
    external_from_vm,
    vm_from_external,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.host import group_name_or_none, user_name_or_none
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.sprintf import perl_sprintf

_CHARACTERS_PER_STEP = 1024
_ITEMS_PER_STEP = 64
# A hash from the caller with more entries than this gets a table to look them up.
_SEARCHED_ENTRIES = 8


class _Signal(Enum):
    NEXT = auto()
    LAST = auto()
    RETURN = auto()


class _Alias:
    """The element of an array that the variable of a running loop stands for."""

    __slots__ = ("has_moved", "index", "items", "register")

    def __init__(self, register: str, items: list[VmScalar]) -> None:
        self.register = register
        self.items = items
        self.index = 0
        self.has_moved = False


class Interpreter:
    def __init__(
        self,
        inputs: VmInputs,
        registry: FunctionRegistry,
        policy: ExecutionPolicy,
    ) -> None:
        self._inputs = inputs
        self._registry = registry
        self._policy = policy
        self._registers: VmRegisters = {}
        self._program: SafeExpressionProgram | None = None
        self._steps_left = policy.max_steps
        self._captures: Sequence[str | None] = ()
        # pos of variables, and whether the match that ended there was empty
        self._positions: dict[str, tuple[int, bool]] = {}
        self._returned: VmValue = None
        self._context_updates: list[bc.ContextUpdate] = []
        self._found_tags: list[bc.FoundTagUpdate] = []
        self._loops: list[_Alias] = []
        # tables for the hashes of the caller, by the id of the hash
        self._tables: dict[int, tuple[HashReferenceValue, Hash]] | None = None

    def run(self, program: SafeExpressionProgram) -> SafeExpressionResult:
        if program.version != BYTECODE_VERSION:
            raise SafeExpressionVmError(
                f"The program uses bytecode version {program.version}, but this VM "
                f"runs version {BYTECODE_VERSION}; recompile it from source."
            )
        self._program = program
        try:
            signal = self._execute(program.instructions)
            value = self._returned if signal else self._read(program.result)
            updates = self._context_updates
            if updates:
                updates = list(map(self._exported_update, updates))
            if type(value) not in PLAIN_TYPES:
                value = self._exported(value)
            return SafeExpressionResult(value, updates, self._found_tags)
        except RecursionError as error:
            raise SafeExpressionLimitError("The program is nested too deeply.") from (
                error
            )

    def _exported(self, value: VmValue) -> VmValue:
        """Return a value for the outside, with no connection to the program."""
        if isinstance(value, list):
            return self._exporter().items(value)
        if isinstance(value, REFERENCES):
            return self._exporter().scalar(value)
        return value

    def _exported_update(self, update: bc.ContextUpdate) -> bc.ContextUpdate:
        value = self._exported(update.value)
        return bc.ContextUpdate(update.namespace, update.path, value, update.is_deleted)

    def _exporter(self) -> Exporter:
        return Exporter(self._policy.max_list_length, self._charge)

    # --- machinery ------------------------------------------------------------

    def _execute(self, instructions: Sequence[VmInstruction]) -> _Signal | None:
        self._charge(len(instructions))
        for instruction in instructions:
            try:
                handler = _HANDLERS[type(instruction)]
            except KeyError:
                raise SafeExpressionVmError(
                    f"Unknown instruction: {type(instruction).__name__}"
                ) from None
            signal = handler(self, instruction)
            if signal is not None:
                return signal
        return None

    def _charge(self, steps: int) -> None:
        self._steps_left -= steps
        if self._steps_left < 0:
            raise SafeExpressionLimitError(
                f"The program exceeded {self._policy.max_steps} steps."
            )

    def _read(self, name: str) -> VmValue:
        try:
            return self._registers[name]
        except KeyError:
            kind = "input" if name[0] in "$@" else "register"
            raise SafeExpressionVmError(f"Missing VM {kind}: {name}") from None

    def _read_optional(self, name: str | None) -> VmValue:
        return None if name is None else self._read(name)

    def _text(self, name: str) -> str:
        return coerce.to_string(self._read(name))

    def _integer(self, name: str) -> int:
        return coerce.to_integer(self._read(name))

    def _list(self, name: str) -> list[VmScalar]:
        value = self._read(name)
        if not isinstance(value, list):
            raise SafeExpressionVmError(
                f"Expected a list, got {_describe(value)}. Pass a Python list for an "
                "input that is indexed or used as an array."
            )
        return value

    def _array(self, name: str) -> list[VmScalar]:
        """Return an array register's list for in-place modification."""
        value = self._registers.get(name)
        if not isinstance(value, list):
            value = [] if value is None else [value]
            self._registers[name] = value
        return value

    def _store_text(self, target: str, text: str) -> None:
        self._check_length(len(text))
        self._registers[target] = text

    def _check_length(self, length: int) -> None:
        if length > self._policy.max_string_length:
            raise SafeExpressionLimitError(
                f"A string of {length} characters exceeds the limit of "
                f"{self._policy.max_string_length}."
            )
        self._charge(length // _CHARACTERS_PER_STEP)

    def _check_items(self, count: int) -> None:
        if count > self._policy.max_list_length:
            self._check_size(count)
        self._charge(count // _ITEMS_PER_STEP)

    def _check_size(self, count: int) -> None:
        if count > self._policy.max_list_length:
            raise SafeExpressionLimitError(
                f"A list of {count} items exceeds the limit of "
                f"{self._policy.max_list_length}."
            )

    def _store_list(self, target: str, items: list[VmScalar]) -> None:
        self._check_items(len(items))
        self._registers[target] = items

    # --- loads and stores -----------------------------------------------------

    def _load_const(self, i: bc.LoadConst) -> None:
        value = i.value
        self._registers[i.target] = list(value) if isinstance(value, list) else value

    def _load_input(self, i: bc.LoadInput) -> None:
        name = i.name
        if name not in self._inputs and name[0] == "@":
            name = f"${name[1:]}"
        if name in self._inputs:
            value = self._inputs[name]
            # In-place changes to @val must not show through $val.
            if isinstance(value, list):
                value = list(value)
            elif (
                i.optional and name[0] == "%" and isinstance(value, HashReferenceValue)
            ):
                value = Hash(dict(self._readable_hash(value).items))
            self._registers[i.target] = value
        elif not i.optional:
            raise SafeExpressionVmError(f"Missing VM input: {name}")

    def _move(self, i: bc.Move) -> None:
        value = self._read(i.source)
        self._registers[i.target] = list(value) if isinstance(value, list) else value

    def _load_capture(self, i: bc.LoadCapture) -> None:
        captures = self._captures
        self._registers[i.target] = (
            captures[i.group] if i.group < len(captures) else None
        )

    def _path(self, segments: Sequence[bc.ContextPathSegment]) -> list[str]:
        return [
            segment.value
            if isinstance(segment, bc.StaticContextPathSegment)
            else self._text(segment.register)
            for segment in segments
        ]

    def _load_context_path(self, i: bc.LoadContextPath) -> None:
        path = self._path(i.segments)
        self._registers[i.target] = self._context_value(i.namespace, path)

    def _context_value(self, namespace: str, path: list[str]) -> VmValue:
        for update in reversed(self._context_updates):
            size = len(update.path)
            if update.namespace == namespace and update.path == path[:size]:
                return self._value_at(update.value, path[size:])
        name = context_path_input_name(namespace, path)
        if name in self._inputs:
            return self._inputs[name]
        is_object = namespace.startswith("$$")
        container = namespace[1:] if is_object else namespace
        if container not in self._inputs and not is_object:
            # Unlike a field of $self, a package variable is data the caller must supply.
            raise SafeExpressionVmError(f"Missing VM input: {name}")
        whole = self._inputs.get(container)
        if (
            self._policy.require_context
            and not self._has_path(whole, path)
            and not self._may_assign(namespace, path)
        ):
            raise SafeExpressionVmError(f"Missing VM input: {name}")
        return self._value_at(whole, path)

    def _value_at(self, value: VmValue, path: Sequence[str]) -> VmValue:
        for key in path:
            value = self._element(value, key, is_strict=False)
        return value

    def _has_path(self, value: VmValue, path: list[str]) -> bool:
        container = self._value_at(value, path[:-1])
        return isinstance(container, HashReferenceValue) and any(
            entry.key == path[-1] for entry in container.entries
        )

    def _may_assign(self, namespace: str, path: list[str]) -> bool:
        assert self._program is not None
        return any(
            isinstance(instruction, bc.StoreContextPath)
            and instruction.namespace == namespace
            and len(instruction.segments) == len(path)
            and all(
                isinstance(segment, bc.DynamicContextPathSegment)
                or segment.value == key
                for segment, key in zip(instruction.segments, path, strict=True)
            )
            for instruction in walk_instructions(self._program)
        )

    def _store_context_path(self, i: bc.StoreContextPath) -> None:
        value, path = self._read(i.value), self._path(i.segments)
        self._registers[i.target] = value
        for update in reversed(self._context_updates):
            size = min(len(update.path), len(path))
            if update.namespace != i.namespace or update.path[:size] != path[:size]:
                continue
            if size == len(path) or not isinstance(update.value, REFERENCES):
                break
            # the program made the data that this field is in
            container = self._value_at(update.value, path[size:-1])
            if type(container) is Array:
                self._put(container, coerce.to_integer(path[-1]), _as_item(value))
            elif type(container) is not Hash:
                break
            elif i.deletes:
                container.items.pop(path[-1], None)
            else:
                self._put(container, path[-1], _as_item(value))
            return
        self._context_updates.append(
            bc.ContextUpdate(i.namespace, path, value, i.deletes)
        )

    # --- references -----------------------------------------------------------

    def _load_hash_path(self, i: bc.LoadHashPath) -> None:
        segments = i.segments
        if len(segments) == 1 and not i.vivifies:
            container = self._read(i.source)
        else:
            container = self._holder(i.source, segments, i.vivifies)
        key = self._key(segments[-1])
        value = self._element(container, key)
        if value is None and i.creates and type(container) in {list, Array, Hash}:
            self._put(container, key, None)
        self._registers[i.target] = value

    def _store_element(self, i: bc.StoreElement) -> None:
        value = _as_item(self._read(i.value))
        container = self._holder(i.source, i.segments, i.vivifies, stores=True)
        self._put(container, self._key(i.segments[-1]), value)

    def _element_exists(self, i: bc.ElementExists) -> None:
        container = self._holder(i.source, i.segments, i.vivifies)
        key = str(self._key(i.segments[-1]))
        if isinstance(container, ArrayReferenceValue):
            raise _not_a_reference(container, "HASH")
        self._registers[i.target] = isinstance(container, HashReferenceValue) and (
            key in self._readable_hash(container).items
        )

    def _delete_element(self, i: bc.DeleteElement) -> None:
        container = self._holder(i.source, i.segments, i.vivifies, stores=True)
        key = str(self._key(i.segments[-1]))
        if container is None:
            self._registers[i.target] = None
        elif type(container) is Hash:
            self._registers[i.target] = container.items.pop(key, None)
        else:
            raise _cannot_change(container, "HASH")

    def _holder(
        self,
        source: str,
        segments: Sequence[bc.ContextPathSegment],
        vivifies: bool,
        *,
        stores: bool = False,
    ) -> VmValue:
        """Return the hash or array that has the last key, and make those on the way.

        Reading makes them only in data of the program, never in inputs.
        """
        value = self._read(source)
        if value is None:
            if not vivifies:
                return None
            value = _new_container(segments[0])
            self._set_variable(source, value, stores=stores)
        for position in range(len(segments) - 1):
            key = self._key(segments[position])
            item = self._element(value, key)
            if item is None and (stores or type(value) in {list, Array, Hash}):
                item = _new_container(segments[position + 1])
                self._put(value, key, item)
            value = item
        return value

    def _set_variable(self, name: str, value: VmScalar, *, stores: bool) -> None:
        """Give a variable a value, and also the item of the array that it stands for."""
        self._registers[name] = value
        for alias in self._loops:
            if alias.register == name and (stores or type(alias.items) is list):
                self._store_alias(alias, value)

    def _key(self, segment: bc.ContextPathSegment) -> str | int:
        if isinstance(segment, bc.StaticContextPathSegment):
            return segment.value
        if segment.is_index:
            return self._integer(segment.register)
        return self._text(segment.register)

    def _element(
        self, container: VmValue, key: str | int, *, is_strict: bool = True
    ) -> VmScalar:
        """Read an element, or ``undef`` where there is no container.

        Inputs may be a hash where the program has an array, or the other way round.
        """
        if isinstance(container, HashReferenceValue):
            if type(container) is Hash:
                if is_strict and isinstance(key, int):
                    raise _not_a_reference(container, "ARRAY")
                return container.items.get(str(key))
            entries = container.entries
            if len(entries) > _SEARCHED_ENTRIES:
                return self._readable_hash(container).items.get(str(key))
            key = str(key)
            return next((entry.value for entry in entries if entry.key == key), None)
        if isinstance(container, ArrayReferenceValue):
            if is_strict and type(container) is Array and isinstance(key, str):
                raise _not_a_reference(container, "HASH")
            container = container.values
        elif type(container) is Cell:
            raise _not_a_reference(
                container, "HASH" if isinstance(key, str) else "ARRAY"
            )
        if isinstance(container, list):
            index = key if isinstance(key, int) else coerce.to_integer(key)
            return _item(container, index)
        return None

    def _put(self, container: VmValue, key: str | int, value: VmScalar) -> None:
        if isinstance(key, int):
            if isinstance(container, list):
                self._set_item(container, key, value)
            elif type(container) is Array:
                self._set_item(container.values, key, value)
            else:
                raise _cannot_change(container, "ARRAY")
        elif type(container) is Hash:
            container.set(key, value)
            self._check_size(len(container.items))
        else:
            raise _cannot_change(container, "HASH")

    def _readable_hash(self, reference: HashReferenceValue) -> Hash:
        """Return a hash in which looking up a key takes no time."""
        if type(reference) is Hash:
            return reference
        if self._tables is None:
            self._tables = {}
        known = self._tables.get(id(reference))
        if known is None:
            entries = reference.entries
            self._charge(len(entries) // _ITEMS_PER_STEP)
            items: dict[str, VmScalar] = {}
            for entry in entries:
                items.setdefault(entry.key, entry.value)
            known = self._tables[id(reference)] = reference, Hash(items)
        return known[1]

    def _load_container(self, i: bc.LoadContainer) -> None:
        use = i.use
        holder: VmValue = None
        last: str | int = ""
        value: VmValue
        if i.segments:
            stores = use == "change"
            holder = self._holder(i.source, i.segments, i.vivifies, stores=stores)
            last = self._key(i.segments[-1])
            value = self._element(holder, last)
        else:
            value = self._read(i.source)
        if value is None:
            if use == "count":
                self._registers[i.target] = None
                return
            new: VmScalar = (
                Array([])
                if i.kind == "array"
                else Hash({})
                if i.kind == "hash"
                else Cell(None)
            )
            if use == "read":
                pass
            elif not i.segments and i.vivifies:
                self._set_variable(i.source, new, stores=use == "change")
            elif i.segments and (
                use == "change" or type(holder) in {list, Array, Hash}
            ):
                self._put(holder, last, new)
            elif use in {"change", "refer"}:
                raise _cannot_change(None, i.kind.upper())
            value = new
        elif not isinstance(value, (list, *REFERENCES)) and (
            i.is_own or type(holder) in {Array, Hash}
        ):
            # only inputs may have a value where the program expects a reference
            raise _not_a_reference(value, i.kind.upper())
        self._registers[i.target] = self._contents(value, i.kind, use)

    def _contents(
        self, value: VmValue, kind: bc.ReferenceKind, use: bc.ReferenceUse
    ) -> VmValue:
        """Return what ``value`` refers to: a list, a hash, a cell, or a number of items."""
        if kind == "hash":
            if use == "change" and type(value) is not Hash:
                raise _cannot_change(value, "HASH")
            if not isinstance(value, HashReferenceValue):
                raise _not_a_reference(value, "HASH")
            if use == "refer":
                return value
            readable = self._readable_hash(value)
            if use == "loop" and type(value) is not Hash:
                return Hash(dict(readable.items))
            return len(readable.items) if use == "count" else readable
        if kind == "scalar":
            if isinstance(value, ScalarReferenceValue) and use == "refer":
                return value
            if type(value) is Cell:
                return value
            if use == "refer" and not isinstance(value, (list, *REFERENCES)):
                return Cell(value)
            raise _cannot_change(value, "SCALAR")
        if use == "change" and type(value) is not Array:
            raise _cannot_change(value, "ARRAY")
        if isinstance(value, ArrayReferenceValue):
            if use == "refer":
                return value
            items = value.values
            if use == "loop" and type(value) is not Array:
                items = InputItems(items)
        elif isinstance(value, REFERENCES):
            raise _not_a_reference(value, "ARRAY")
        elif isinstance(value, list):
            raise SafeExpressionVmError("A list cannot be dereferenced.")
        else:
            # Callers may pass the item itself where the program expects a reference.
            items = [value]
            if use == "refer":
                return Array(items)
        return len(items) if use == "count" else items

    def _make_hash(self, i: bc.MakeHash) -> None:
        self._registers[i.target] = Hash(_pairs(self._list(i.source)))

    def _make_array(self, i: bc.MakeArray) -> None:
        self._registers[i.target] = Array(list(self._list(i.source)))

    def _make_array_reference(self, i: bc.MakeArrayReference) -> None:
        self._registers[i.target] = Array(self._array(i.array))

    def _hash(self, name: str) -> Hash:
        value = self._read(name)
        if not isinstance(value, HashReferenceValue):
            raise SafeExpressionVmError(f"Expected a hash, got {_describe(value)}.")
        return self._readable_hash(value)

    def _hash_items(self, i: bc.HashItems) -> None:
        source = self._hash(i.source)
        source.restart()
        listed: list[VmScalar]
        if i.part == "keys":
            listed = list(source.items)
        elif i.part == "values":
            listed = list(source.items.values())
        else:
            self._check_size(2 * len(source.items))
            listed = [part for item in source.items.items() for part in item]
        self._store_list(i.target, listed)

    def _hash_length(self, i: bc.HashLength) -> None:
        source = self._hash(i.source)
        if i.restarts:
            source.restart()
        self._registers[i.target] = len(source.items)

    def _hash_each(self, i: bc.HashEach) -> None:
        source = self._hash(i.source)
        if source.is_at_start():
            self._charge(len(source.items) // _ITEMS_PER_STEP)
        key = source.next_key()
        if i.key_only:
            self._registers[i.target] = key
        else:
            self._registers[i.target] = [] if key is None else [key, source.items[key]]

    def _hash_assign(self, i: bc.HashAssign) -> None:
        target, values = self._hash(i.hash), self._list(i.values)
        self._charge(len(values) // _ITEMS_PER_STEP)
        target.restart()
        target.items = _pairs(values)

    def _slice_hash(self, i: bc.SliceHash) -> None:
        items, keys = self._hash(i.source).items, self._list(i.keys)
        texts = map(coerce.to_string, keys)
        if i.deletes:
            values = [items.pop(key, None) for key in texts]
        else:
            if i.creates:
                items.update(
                    {
                        key: None
                        for key in map(coerce.to_string, keys)
                        if key not in items
                    }
                )
            values = [items.get(key) for key in texts]
        self._store_list(i.target, values)

    def _store_slice(self, i: bc.StoreSlice) -> None:
        container, keys = self._read(i.container), self._list(i.keys)
        convert = coerce.to_integer if isinstance(container, list) else coerce.to_string
        self._charge(len(keys) // _ITEMS_PER_STEP)
        for key, value in zip_longest(keys, self._list(i.values)[: len(keys)]):
            self._put(container, convert(key), value)

    def _make_reference(self, i: bc.MakeScalarReference) -> None:
        value = self._read(i.value)
        if isinstance(value, list):
            self._registers[i.target] = Array(list(value))
        else:
            self._registers[i.target] = Cell(value)

    def _make_cell(self, i: bc.MakeCell) -> None:
        if not i.optional or i.value in self._registers:
            self._registers[i.target] = Cell(_as_item(self._read(i.value)))

    def _cell(self, name: str) -> Cell:
        cell = self._read(name)
        assert isinstance(cell, Cell)
        return cell

    def _load_cell(self, i: bc.LoadCell) -> None:
        self._registers[i.target] = self._cell(i.cell).value

    def _store_cell(self, i: bc.StoreCell) -> None:
        self._cell(i.cell).set(_as_item(self._read(i.value)))

    def _dereference(self, i: bc.DereferenceScalar) -> None:
        value = self._read(i.value)
        if isinstance(value, ScalarReferenceValue):
            self._registers[i.target] = value.value
        elif isinstance(value, ArrayReferenceValue):
            self._registers[i.target] = list(value.values)
        elif isinstance(value, list):
            raise SafeExpressionVmError("A list cannot be dereferenced.")
        else:
            # Callers may pass the referenced value directly for inputs like $valPt.
            self._registers[i.target] = value

    # --- operators ------------------------------------------------------------

    def _numeric_binary(self, i: bc.NumericBinary) -> None:
        self._registers[i.target] = coerce.numeric_binary(
            self._read(i.left), i.operator, self._read(i.right)
        )

    def _numeric_unary(self, i: bc.NumericUnary) -> None:
        value = self._read(i.value)
        if i.reused_operand and isinstance(value, str):
            raise _ambiguous_strings("~")
        self._registers[i.target] = coerce.numeric_unary(i.operator, value)

    def _increment(self, i: bc.Increment) -> None:
        self._registers[i.target] = coerce.increment(self._read(i.value))

    def _bitwise_binary(self, i: bc.BitwiseBinary) -> None:
        left, right = self._read(i.left), self._read(i.right)
        if isinstance(left, str) and isinstance(right, str):
            if i.reused_operand and not i.operator.startswith("shift"):
                raise _ambiguous_strings("This operator")
            self._charge((len(left) + len(right)) // _CHARACTERS_PER_STEP)
        self._registers[i.target] = coerce.bitwise_binary(left, i.operator, right)

    def _compare(self, i: bc.Compare) -> None:
        self._registers[i.target] = coerce.compare(
            self._read(i.left), i.operator, self._read(i.right)
        )

    def _truthy_not(self, i: bc.TruthyNot) -> None:
        self._registers[i.target] = not coerce.perl_truthy(self._read(i.value))

    def _concat(self, i: bc.StringConcat) -> None:
        left, right = self._text(i.left), self._text(i.right)
        self._check_length(len(left) + len(right))
        self._registers[i.target] = left + right

    def _repeat(self, i: bc.StringRepeat) -> None:
        text, count = self._text(i.value), max(self._integer(i.count), 0)
        self._check_length(len(text) * count)
        self._registers[i.target] = text * count if text else ""

    # --- control flow ---------------------------------------------------------

    def _ternary(self, i: bc.LazyTernary) -> _Signal | None:
        if coerce.perl_truthy(self._read(i.condition)):
            return self._lazy(i.target, i.true_instructions, i.true_result)
        return self._lazy(i.target, i.false_instructions, i.false_result)

    def _lazy(
        self, target: str, instructions: Sequence[VmInstruction], result: str
    ) -> _Signal | None:
        signal = self._execute(instructions)
        if signal is None:
            self._registers[target] = self._read(result)
        return signal

    def _and(self, i: bc.LazyTruthyAnd) -> _Signal | None:
        left = self._read(i.left)
        if coerce.perl_truthy(left):
            return self._lazy(i.target, i.right_instructions, i.right_result)
        self._registers[i.target] = left
        return None

    def _or(self, i: bc.LazyTruthyOr) -> _Signal | None:
        left = self._read(i.left)
        if not coerce.perl_truthy(left):
            return self._lazy(i.target, i.right_instructions, i.right_result)
        self._registers[i.target] = left
        return None

    def _defined_or(self, i: bc.LazyDefinedOr) -> _Signal | None:
        left = self._read(i.left)
        if left is None:
            return self._lazy(i.target, i.right_instructions, i.right_result)
        self._registers[i.target] = left
        return None

    def _branch(self, i: bc.Branch) -> _Signal | None:
        if coerce.perl_truthy(self._read(i.condition)):
            return self._execute(i.true_instructions)
        return self._execute(i.false_instructions)

    def _while(self, i: bc.WhileLoop) -> _Signal | None:
        while True:
            self._charge(1)
            signal = self._execute(i.condition_instructions)
            if signal is not None:
                return signal
            if not coerce.perl_truthy(self._read(i.condition_result)):
                return None
            signal = self._execute(i.body_instructions)
            if signal is _Signal.LAST:
                return None
            if signal is _Signal.RETURN:
                return signal
            signal = self._execute(i.step_instructions)
            if signal is not None:
                return signal

    def _for_each(self, i: bc.ForEach) -> _Signal | None:
        if i.array is not None:
            return self._for_each_item(i, i.array)
        source = self._read(i.source)
        items = list(source) if isinstance(source, list) else [source]
        for item in items:
            self._charge(1)
            self._registers[i.item_register] = item
            signal = self._execute(i.body_instructions)
            if signal is _Signal.LAST:
                return None
            if signal is _Signal.RETURN:
                return signal
        return None

    def _for_each_item(self, i: bc.ForEach, name: str) -> _Signal | None:
        """Loop over the elements of an array itself, which may change on the way."""
        array = self._array(name)
        indexes = None if i.indexes is None else list(self._list(i.indexes))
        if indexes is not None:
            self._create_items(array, indexes)
        alias = _Alias(i.item_register, array)
        self._loops.append(alias)
        try:
            position = 0
            while position < len(array if indexes is None else indexes):
                index = position
                if indexes is not None:
                    index = coerce.to_integer(indexes[position])
                position += 1
                self._charge(1)
                if indexes is not None and alias.has_moved:
                    raise _items_moved()
                self._show_item(alias, index)
                signal = self._execute(i.body_instructions)
                if signal is _Signal.LAST:
                    return None
                if signal is _Signal.RETURN:
                    return signal
            return None
        finally:
            self._loops.pop()

    def _create_items(self, array: list[VmScalar], indexes: list[VmScalar]) -> None:
        """Create the elements of a slice, which Perl does before a loop over them."""
        for index in map(coerce.to_integer, indexes):
            if -len(array) <= index < len(array):
                continue
            if index < 0:
                raise _not_creatable(index)
            self._check_size(index + 1)
            self._charge((index + 1 - len(array)) // _ITEMS_PER_STEP)
            array.extend([None] * (index + 1 - len(array)))

    def _show_item(self, alias: _Alias, index: int) -> None:
        alias.index = index if index >= 0 else len(alias.items) + index
        self._registers[alias.register] = _item(alias.items, index)
        alias.has_moved = False

    def _move_items(self, array: list[VmScalar], start: int) -> None:
        """Note that the items from ``start`` on are not where the loops over them saw them."""
        for alias in self._loops:
            if alias.items is array and alias.index >= start:
                alias.has_moved = True

    def _store_item(self, i: bc.StoreItem) -> None:
        value = _as_item(self._read(i.item_register))
        for alias in reversed(self._loops):
            if alias.register == i.item_register:
                self._store_alias(alias, value)
                return

    def _store_alias(self, alias: _Alias, value: VmScalar) -> None:
        if alias.has_moved:
            raise _items_moved()
        self._set_item(alias.items, alias.index, value)

    def _loop_control(self, i: bc.LoopControl) -> _Signal:
        return _Signal.NEXT if i.kind == "next" else _Signal.LAST

    def _return(self, i: bc.Return) -> _Signal:
        self._returned = self._read(i.value)
        return _Signal.RETURN

    def _eval(self, i: bc.EvalBlock) -> None:
        loops = len(self._loops)
        try:
            signal = self._execute(i.instructions)
        except SafeExpressionLimitError, SafeExpressionUnsupportedError:
            raise
        except SafeExpressionVmError:
            del self._loops[loops:]
            self._registers[i.target] = None
            return
        self._registers[i.target] = (
            self._returned if signal is _Signal.RETURN else self._read(i.result)
        )

    def _die(self, i: bc.Die) -> None:
        raise SafeExpressionVmError(self._text(i.message) or "Died")

    # --- lists ----------------------------------------------------------------

    def _flatten(self, i: bc.FlattenList) -> None:
        items: list[VmScalar] = []
        for name in i.values:
            value = self._read(name)
            if isinstance(value, list):
                items.extend(value)
            else:
                items.append(value)
        self._store_list(i.target, items)

    def _range(self, i: bc.RangeList) -> None:
        start, stop = self._read(i.start), self._read(i.stop)
        for bound in (start, stop):
            if isinstance(bound, str) and not strings.is_float_text(bound):
                raise SafeExpressionUnsupportedError(
                    "Ranges of strings are not supported."
                )
        first, last = coerce.to_integer(start), coerce.to_integer(stop)
        self._check_items(max(last - first + 1, 0))
        self._registers[i.target] = list(range(first, last + 1))

    def _repeat_list(self, i: bc.ListRepeat) -> None:
        items, count = self._list(i.value), max(self._integer(i.count), 0)
        self._check_items(len(items) * count)
        self._registers[i.target] = items * count if items else []

    def _length(self, i: bc.ListLength) -> None:
        self._registers[i.target] = len(self._list(i.value))

    def _load_index(self, i: bc.LoadIndex) -> None:
        self._registers[i.target] = _item(self._list(i.source), i.index)

    def _load_dynamic_index(self, i: bc.LoadDynamicIndex) -> None:
        self._registers[i.target] = _item(self._list(i.source), self._integer(i.index))

    def _slice(self, i: bc.ListSlice) -> None:
        source = self._list(i.source)
        if i.creates:
            self._create_items(source, self._list(i.indexes))
        self._store_list(
            i.target,
            [
                _item(source, coerce.to_integer(index))
                for index in self._list(i.indexes)
            ],
        )

    def _tail(self, i: bc.ListTail) -> None:
        self._store_list(i.target, self._list(i.source)[i.start :])

    def _set_index(self, i: bc.ListIndexSet) -> None:
        item = _as_item(self._read(i.item))
        self._set_item(self._array(i.array), self._integer(i.index), item)

    def _set_item(self, array: list[VmScalar], index: int, item: VmScalar) -> None:
        if type(array) is InputItems:
            raise _cannot_change(ArrayReferenceValue(array), "ARRAY")
        position = index if index >= 0 else len(array) + index
        if position < 0:
            raise _not_creatable(index)
        missing = position + 1 - len(array)
        if missing > 0:
            self._check_size(position + 1)
            self._charge(missing // _ITEMS_PER_STEP)
            array.extend([None] * missing)
        array[position] = item
        for alias in self._loops:
            if alias.items is array and alias.index == position:
                self._registers[alias.register] = item

    def _assign(self, i: bc.ListAssign) -> None:
        array, values = self._array(i.array), self._list(i.values)
        self._charge(len(values) // _ITEMS_PER_STEP)
        array[:] = values
        self._move_items(array, 0)

    def _resize(self, i: bc.ListResize) -> None:
        array, size = self._array(i.array), max(self._integer(i.last) + 1, 0)
        self._check_items(size)
        if size < len(array):
            del array[size:]
            self._move_items(array, size)
        array.extend([None] * (size - len(array)))

    def _push(self, i: bc.ListPush) -> None:
        array = self._array(i.array)
        for name in i.values:
            value = self._read(name)
            array.extend(value if isinstance(value, list) else [value])
        if len(array) > self._policy.max_list_length:
            self._check_items(len(array))
        self._registers[i.target] = len(array)

    def _remove(self, i: bc.ListRemove) -> None:
        array = self._array(i.array)
        self._charge(len(array) // _ITEMS_PER_STEP if i.end == "first" else 0)
        self._registers[i.target] = (
            array.pop(0 if i.end == "first" else -1) if array else None
        )
        if self._loops:
            self._move_items(array, 0 if i.end == "first" else len(array))

    def _splice(self, i: bc.SpliceList) -> None:
        array = self._array(i.array)
        start = self._integer(i.start)
        begin = start if start >= 0 else len(array) + start
        if begin < 0:
            raise SafeExpressionVmError("splice offset is before the array start.")
        begin = min(begin, len(array))
        end = len(array)
        length = self._read_optional(i.length)
        if length is not None:
            count = coerce.to_integer(length)
            end = begin + count if count >= 0 else len(array) + count
        end = max(min(end, len(array)), begin)
        removed = array[begin:end]
        del array[begin:end]
        self._move_items(array, begin)
        self._store_list(i.target, removed)

    def _reverse_list(self, i: bc.ReverseList) -> None:
        self._store_list(i.target, self._list(i.value)[::-1])

    def _sort(self, i: bc.SortList) -> None:
        self._store_list(i.target, sorted(self._list(i.source), key=coerce.to_string))

    def _sort_by_block(self, i: bc.SortByBlock) -> None:
        registers = self._registers

        def compare(left: VmScalar, right: VmScalar) -> int:
            registers[i.left_register], registers[i.right_register] = left, right
            self._execute(i.order_instructions)
            order = coerce.to_number(self._read(i.order_result))
            return (order > 0) - (order < 0)

        self._store_list(
            i.target, sorted(self._list(i.source), key=cmp_to_key(compare))
        )

    def _items(
        self, value: str, array: str | None, item_register: str
    ) -> Iterator[VmScalar]:
        """Yield the items for ``map`` and ``grep``, each in the register of the item."""
        items = list(self._list(value))
        if array is None:
            for item in items:
                self._registers[item_register] = item
                yield item
            return
        alias = _Alias(item_register, self._array(array))
        self._loops.append(alias)
        try:
            for index, item in enumerate(items):
                alias.index = index
                self._registers[item_register] = item
                yield item
        finally:
            if alias in self._loops:
                self._loops.remove(alias)

    def _map(self, i: bc.MapList) -> _Signal | None:
        mapped: list[VmScalar] = []
        for _ in self._items(i.value, i.array, i.item_register):
            signal = self._execute(i.item_instructions)
            if signal is not None:
                return signal
            result = self._read(i.item_result)
            if isinstance(result, list):
                mapped.extend(result)
            else:
                mapped.append(result)
            if len(mapped) > self._policy.max_list_length:
                break
        self._store_list(i.target, mapped)
        return None

    def _grep(self, i: bc.GrepList) -> _Signal | None:
        kept: list[VmScalar] = []
        for _ in self._items(i.value, i.array, i.item_register):
            signal = self._execute(i.item_instructions)
            if signal is not None:
                return signal
            if coerce.perl_truthy(self._read(i.item_result)):
                kept.append(_as_item(self._registers[i.item_register]))
        self._store_list(i.target, kept)
        return None

    # --- strings --------------------------------------------------------------

    def _interpolate(self, i: bc.InterpolateString) -> None:
        pieces = [
            segment.text
            if isinstance(segment, bc.InterpolationLiteral)
            else self._text(segment.value)
            for segment in i.segments
        ]
        self._join_pieces(i.target, "", pieces)

    def _join(self, i: bc.JoinString) -> None:
        value = self._read(i.value)
        items = value if isinstance(value, list) else [value]
        self._join_pieces(
            i.target, self._text(i.separator), [coerce.to_string(x) for x in items]
        )

    def _join_pieces(self, target: str, separator: str, pieces: list[str]) -> None:
        self._check_length(
            sum(map(len, pieces)) + len(separator) * max(len(pieces) - 1, 0)
        )
        self._registers[target] = separator.join(pieces)

    def _split(self, i: bc.SplitString) -> None:
        text = self._text(i.value)
        self._charge(len(text) // _CHARACTERS_PER_STEP)
        limit = None if i.limit is None else self._integer(i.limit)
        self._store_list(
            i.target,
            strings.split_string(
                i.pattern, i.flags, text, limit, self._policy.byte_strings
            ),
        )

    def _reverse_string(self, i: bc.ReverseString) -> None:
        self._store_text(i.target, self._text(i.value)[::-1])

    def _substr(self, i: bc.Substr) -> None:
        length = None if i.length is None else self._integer(i.length)
        text = strings.substr_string(
            self._text(i.value), self._integer(i.start), length
        )
        self._registers[i.target] = text
        self._charge(len(text or "") // _CHARACTERS_PER_STEP)

    def _string_index(self, i: bc.StringIndex) -> None:
        text = self._text(i.value)
        self._charge(len(text) // _CHARACTERS_PER_STEP)
        self._registers[i.target] = strings.string_index(
            text,
            self._text(i.needle),
            None if i.start is None else self._integer(i.start),
            i.from_end,
        )

    def _sprintf(self, i: bc.Sprintf) -> None:
        template = (
            i.template
            if i.template_register is None
            else self._text(i.template_register)
        )
        values: list[VmScalar] = []
        for name in i.values:
            value = self._read(name)
            values.extend(value if isinstance(value, list) else [value])
        self._store_text(
            i.target, perl_sprintf(template, values, self._policy.max_string_length)
        )

    # --- regular expressions --------------------------------------------------

    def _regex(
        self, i: bc.RegexMatch | bc.RegexMatchList | bc.RegexSubstitute
    ) -> re.Pattern[str]:
        pattern, flags = i.pattern, i.flags
        if i.pattern_register is not None:
            made = self._text(i.pattern_register)
            if made == "":
                raise SafeExpressionUnsupportedError(
                    "An empty pattern repeats Perl's last successful match."
                )
            self._charge(len(made) // _CHARACTERS_PER_STEP)
            try:
                pattern = translate_regex(made, flags, is_interpolated=True).pattern
            except SafeExpressionCompileError as error:
                raise SafeExpressionUnsupportedError(error.message) from error
        return compiled_regex(pattern, flags, self._policy.byte_strings)

    def _match(self, i: bc.RegexMatch) -> None:
        value = self._read(i.value)
        # code tests for a value like this without knowing that it may be a list
        if isinstance(value, REFERENCES):
            text = reference_text(value)
        else:
            text = coerce.to_string(value)
        regex = self._regex(i)
        if i.position is None:
            match = regex.search(text)
        else:
            match = next(self._matches(regex, text, i.position), None)
            self._positions.pop(i.position, None)
            if match is not None:
                self._positions[i.position] = match.end(), match[0] == ""
        if match is not None:
            self._captures = (match[0], *match.groups())
        self._registers[i.target] = match is not None

    def _matches(
        self, regex: re.Pattern[str], text: str, position: str
    ) -> Iterator[re.Match[str]]:
        """Yield the matches from the position on. There is one empty match at most there."""
        start, was_empty = self._positions.get(position, (0, False))
        for match in regex.finditer(text, start):
            if not (was_empty and match.end() == start):
                yield match

    def _match_list(self, i: bc.RegexMatchList) -> None:
        text = self._text(i.value)
        regex = self._regex(i)
        if not i.find_all:
            match = regex.search(text)
            if match is None:
                self._registers[i.target] = []
                return
            self._captures = (match[0], *match.groups())
            self._registers[i.target] = list(match.groups()) or [1]
            return
        found: list[VmScalar] = []
        for match in self._matches(regex, text, i.position or ""):
            self._captures = (match[0], *match.groups())
            found.extend(match.groups() or (match[0],))
            self._charge(1)
        self._positions.pop(i.position or "", None)
        self._store_list(i.target, found)

    def _load_position(self, i: bc.LoadMatchPosition) -> None:
        position = self._positions.get(i.position)
        self._registers[i.target] = None if position is None else position[0]

    def _store_position(self, i: bc.StoreMatchPosition) -> None:
        value = self._read_optional(i.value)
        if value is None or i.text is None:
            self._positions.pop(i.position, None)
            return
        size, position = len(self._text(i.text)), coerce.to_integer(value)
        position = max(position + size, 0) if position < 0 else min(position, size)
        self._positions[i.position] = position, False

    def _substitute(self, i: bc.RegexSubstitute) -> _Signal | None:
        text = self._text(i.value)
        pieces: list[str] = []
        length = position = count = 0
        for match in self._regex(i).finditer(text):
            self._captures = (match[0], *match.groups())
            signal = self._execute(i.replacement_instructions)
            if signal is not None:
                return signal
            replacement = self._text(i.replacement_result)
            pieces += (text[position : match.start()], replacement)
            length += len(pieces[-1]) + len(pieces[-2])
            if length > self._policy.max_string_length:
                self._check_length(length)
            position = match.end()
            count += 1
            if not i.replace_all:
                break
        pieces.append(text[position:])
        if count:
            self._join_pieces(i.target, "", pieces)
        else:
            self._registers[i.target] = self._read(i.value)
        self._registers[i.count] = count or False
        return None

    def _transliterate(self, i: bc.Transliterate) -> None:
        text = self._text(i.value)
        self._charge(len(text) // _ITEMS_PER_STEP)
        result, count = strings.transliterate(i, text)
        self._registers[i.target] = result if count else self._read(i.value)
        self._registers[i.count] = count

    # --- binary data ----------------------------------------------------------

    def _pack(self, i: bc.PackBinary) -> None:
        values: list[VmScalar] = []
        for name in i.values:
            value = self._read(name)
            values.extend(value if isinstance(value, list) else [value])
        self._store_text(
            i.target,
            binary.pack_binary(
                self._template(i.template, i.template_register),
                values,
                self._policy.max_string_length,
            ),
        )

    def _unpack(self, i: bc.UnpackBinary) -> None:
        self._store_list(
            i.target,
            binary.unpack_binary(
                self._template(i.template, i.template_register),
                self._read(i.value),
                self._policy.max_list_length,
            ),
        )

    def _template(self, template: str, register: str | None) -> str:
        """Return a pack template, checking one that was made at run time."""
        if register is None:
            return template
        template = self._text(register)
        try:
            items = parse_pack_template(template)
        except ValueError as error:
            raise SafeExpressionUnsupportedError(str(error)) from error
        if any(code in "UW" for code in template_codes(items)):
            raise SafeExpressionUnsupportedError(
                "pack and unpack support U and W only in constant pack templates."
            )
        return template

    def _read_binary(self, i: bc.ReadBinaryValue) -> None:
        order: binary.ByteOrder = "big"
        if i.byte_order is not None:
            order = binary.byte_order(self._read(i.byte_order))
        self._registers[i.target] = binary.read_binary_value(
            self._read(i.value), self._integer(i.offset), i.kind, order
        )

    def _pack_value(self, i: bc.PackBinaryValue) -> None:
        self._registers[i.target] = binary.pack_int16(
            self._read(i.value), binary.byte_order(self._read(i.byte_order))
        )

    # --- function calls -------------------------------------------------------

    def _numeric_call(self, i: bc.UnaryNumericCall) -> None:
        self._registers[i.target] = coerce.numeric_function(
            i.function, self._read(i.value)
        )

    def _binary_numeric_call(self, i: bc.BinaryNumericCall) -> None:
        left, right = (
            float(coerce.to_number(self._read(name))) for name in (i.left, i.right)
        )
        self._registers[i.target] = coerce.tidy(math.atan2(left, right))

    def _scalar_call(self, i: bc.UnaryScalarCall) -> None:
        value = self._read(i.value)
        if i.function in {"getpwuid", "getgrgid"}:
            lookup = (
                user_name_or_none if i.function == "getpwuid" else group_name_or_none
            )
            allowed = self._policy.allow_host_lookups
            self._registers[i.target] = (
                lookup(coerce.to_integer(value)) if allowed else None
            )
            return
        function = strings.SCALAR_FUNCTIONS[i.function]
        if self._policy.byte_strings:
            function = strings.BYTE_FUNCTIONS.get(i.function, function)
        self._registers[i.target] = function(value)

    def _external(self, value: VmScalar) -> ExternalValue:
        exported = self._exported(value)
        assert not isinstance(exported, list)
        return external_from_vm(exported)

    def _external_call(self, i: bc.ExternalFunctionCall) -> None:
        values: list[ExternalValue] = []
        for argument in i.values:
            value = self._read(argument.value)
            if isinstance(argument, bc.ExternalVariadicArgument):
                items = value if isinstance(value, list) else [value]
                values.extend(map(self._external, items))
            elif isinstance(value, list):
                raise SafeExpressionVmError(
                    f"{i.function} was passed a list where it takes a scalar; "
                    "write @val to expand a list input."
                )
            else:
                values.append(self._external(value))
        try:
            kind, result, effect = self._registry.call(i.function, values)
            if kind == "list":
                returned = result if isinstance(result, tuple) else (result,)
                self._store_list(
                    i.target, [vm_from_external(value) for value in returned]
                )
                return
            self._registers[i.target] = vm_from_external(result)
            if effect is None:
                return
            for update in effect.context_updates:
                self._context_updates.append(
                    bc.ContextUpdate(
                        update.namespace,
                        list(update.path),
                        vm_from_external(update.value),
                    )
                )
            for tag in effect.found_tags:
                self._found_tags.append(
                    bc.FoundTagUpdate(tag.name, vm_from_external(tag.value))
                )
        except ExternalFunctionError as error:
            raise SafeExpressionVmError(str(error)) from error
        except SafeExpressionVmError:
            raise
        except Exception as error:
            raise SafeExpressionVmError(
                f"{i.function} raised {type(error).__name__}: {error}"
            ) from error


def _ambiguous_strings(operator: str) -> SafeExpressionUnsupportedError:
    return SafeExpressionUnsupportedError(
        f"{operator} was given strings that Perl may already treat as numbers, which "
        "changes the result. Add 0 to each operand to combine them as numbers."
    )


def _describe(value: VmValue) -> str:
    return "undef" if value is None else type(value).__name__


def _item(items: list[VmScalar], index: int) -> VmScalar:
    if index > coerce.IV_MAX:
        index -= 2**64  # An unsigned index is reinterpreted as signed.
    return items[index] if -len(items) <= index < len(items) else None


def _as_item(value: VmValue) -> VmScalar:
    if isinstance(value, list):
        raise SafeExpressionVmError("A list cannot be stored in one array element.")
    return value


def _items_moved() -> SafeExpressionVmError:
    return SafeExpressionUnsupportedError(
        "An item cannot change after its loop has moved the items of the array."
    )


def _not_creatable(index: int) -> SafeExpressionVmError:
    return SafeExpressionVmError(
        f"Modification of non-creatable array value, subscript {index}."
    )


def _pairs(values: list[VmScalar]) -> dict[str, VmScalar]:
    return {
        coerce.to_string(key): value
        for key, value in zip_longest(values[::2], values[1::2])
    }


def _new_container(segment: bc.ContextPathSegment) -> Hash | Array:
    """Make what a key selects from: an array for one in square brackets."""
    is_index = isinstance(segment, bc.DynamicContextPathSegment) and segment.is_index
    return Array([]) if is_index else Hash({})


def _not_a_reference(value: VmValue, kind: str) -> SafeExpressionVmError:
    if isinstance(value, REFERENCES):
        article = "an" if kind == "ARRAY" else "a"
        return SafeExpressionVmError(f"Not {article} {kind} reference.")
    return SafeExpressionUnsupportedError(
        f"A value of type {_describe(value)} cannot be used as a reference."
    )


def _cannot_change(value: VmValue, kind: str) -> SafeExpressionVmError:
    """Say why a change is not possible. Inputs belong to the caller, who would not see it."""
    if (type(value), kind) in _INPUT_KINDS:
        return SafeExpressionUnsupportedError(
            "The program cannot change data of its caller through a reference."
        )
    return _not_a_reference(value, kind)


_INPUT_KINDS = {
    (ArrayReferenceValue, "ARRAY"),
    (HashReferenceValue, "HASH"),
    (ScalarReferenceValue, "SCALAR"),
}


# Handlers take the concrete instruction class they are registered under, which the type
# system cannot express for a heterogeneous table.
type _Handler = Callable[..., _Signal | None]  # type: ignore[explicit-any]
_HANDLERS: Mapping[type[VmInstruction], _Handler] = {
    bc.LoadConst: Interpreter._load_const,
    bc.LoadInput: Interpreter._load_input,
    bc.Move: Interpreter._move,
    bc.LoadCapture: Interpreter._load_capture,
    bc.LoadContextPath: Interpreter._load_context_path,
    bc.LoadHashPath: Interpreter._load_hash_path,
    bc.StoreElement: Interpreter._store_element,
    bc.DeleteElement: Interpreter._delete_element,
    bc.ElementExists: Interpreter._element_exists,
    bc.LoadContainer: Interpreter._load_container,
    bc.MakeCell: Interpreter._make_cell,
    bc.LoadCell: Interpreter._load_cell,
    bc.StoreCell: Interpreter._store_cell,
    bc.MakeArrayReference: Interpreter._make_array_reference,
    bc.HashItems: Interpreter._hash_items,
    bc.HashLength: Interpreter._hash_length,
    bc.HashEach: Interpreter._hash_each,
    bc.HashAssign: Interpreter._hash_assign,
    bc.SliceHash: Interpreter._slice_hash,
    bc.StoreSlice: Interpreter._store_slice,
    bc.StoreItem: Interpreter._store_item,
    bc.ListAssign: Interpreter._assign,
    bc.SortByBlock: Interpreter._sort_by_block,
    bc.MakeHash: Interpreter._make_hash,
    bc.MakeArray: Interpreter._make_array,
    bc.StoreContextPath: Interpreter._store_context_path,
    bc.MakeScalarReference: Interpreter._make_reference,
    bc.DereferenceScalar: Interpreter._dereference,
    bc.NumericBinary: Interpreter._numeric_binary,
    bc.NumericUnary: Interpreter._numeric_unary,
    bc.Increment: Interpreter._increment,
    bc.BitwiseBinary: Interpreter._bitwise_binary,
    bc.Compare: Interpreter._compare,
    bc.TruthyNot: Interpreter._truthy_not,
    bc.StringConcat: Interpreter._concat,
    bc.StringRepeat: Interpreter._repeat,
    bc.LazyTernary: Interpreter._ternary,
    bc.LazyTruthyAnd: Interpreter._and,
    bc.LazyTruthyOr: Interpreter._or,
    bc.LazyDefinedOr: Interpreter._defined_or,
    bc.Branch: Interpreter._branch,
    bc.WhileLoop: Interpreter._while,
    bc.ForEach: Interpreter._for_each,
    bc.LoopControl: Interpreter._loop_control,
    bc.Return: Interpreter._return,
    bc.EvalBlock: Interpreter._eval,
    bc.Die: Interpreter._die,
    bc.FlattenList: Interpreter._flatten,
    bc.RangeList: Interpreter._range,
    bc.ListRepeat: Interpreter._repeat_list,
    bc.ListLength: Interpreter._length,
    bc.LoadIndex: Interpreter._load_index,
    bc.LoadDynamicIndex: Interpreter._load_dynamic_index,
    bc.ListSlice: Interpreter._slice,
    bc.ListTail: Interpreter._tail,
    bc.ListIndexSet: Interpreter._set_index,
    bc.ListResize: Interpreter._resize,
    bc.ListPush: Interpreter._push,
    bc.ListRemove: Interpreter._remove,
    bc.SpliceList: Interpreter._splice,
    bc.SortList: Interpreter._sort,
    bc.ReverseList: Interpreter._reverse_list,
    bc.MapList: Interpreter._map,
    bc.GrepList: Interpreter._grep,
    bc.InterpolateString: Interpreter._interpolate,
    bc.JoinString: Interpreter._join,
    bc.SplitString: Interpreter._split,
    bc.ReverseString: Interpreter._reverse_string,
    bc.Substr: Interpreter._substr,
    bc.StringIndex: Interpreter._string_index,
    bc.Sprintf: Interpreter._sprintf,
    bc.RegexMatch: Interpreter._match,
    bc.RegexMatchList: Interpreter._match_list,
    bc.LoadMatchPosition: Interpreter._load_position,
    bc.StoreMatchPosition: Interpreter._store_position,
    bc.RegexSubstitute: Interpreter._substitute,
    bc.Transliterate: Interpreter._transliterate,
    bc.PackBinary: Interpreter._pack,
    bc.UnpackBinary: Interpreter._unpack,
    bc.ReadBinaryValue: Interpreter._read_binary,
    bc.PackBinaryValue: Interpreter._pack_value,
    bc.UnaryNumericCall: Interpreter._numeric_call,
    bc.BinaryNumericCall: Interpreter._binary_numeric_call,
    bc.UnaryScalarCall: Interpreter._scalar_call,
    bc.ExternalFunctionCall: Interpreter._external_call,
}
