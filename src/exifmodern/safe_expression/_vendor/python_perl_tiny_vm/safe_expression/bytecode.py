"""Typed register bytecode: value types, instructions, and programs.

Instructions are immutable records (:mod:`.records`) that read and write named registers. Temporaries are
called ``r0``, ``r1``, …; Perl variables keep readable names such as ``$x`` or ``@parts``.
Control flow is structured: instructions such as :class:`LazyTernary` or :class:`ForEach`
own nested instruction blocks, so there are no jumps.

:data:`BYTECODE_VERSION` changes whenever a stored program could be misread by a newer
VM. The VM refuses programs from another version, so stale caches fail loudly.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.records import dataclass, record

BYTECODE_VERSION = 4

type RegisterName = str
type InputName = str
type PositionName = str
type RuntimeContextNamespace = str
type NumericOperator = Literal["add", "sub", "mul", "div", "mod", "pow"]
type NumericUnaryOperator = Literal["neg", "pos", "bit_not"]
type BitwiseOperator = Literal[
    "bit_and", "bit_or", "bit_xor", "shift_left", "shift_right"
]
type UnaryNumericFunction = Literal["int", "log", "exp", "sqrt", "sin", "cos", "abs"]
type BinaryNumericFunction = Literal["atan2"]
type BinaryReadKind = Literal[
    "uint8", "int16", "uint16", "int32", "uint32", "float32", "float64"
]
type BinaryWriteKind = Literal["int16"]
type UnaryScalarFunction = Literal[
    "length",
    "chr",
    "defined",
    "hex",
    "getgrgid",
    "getpwuid",
    "oct",
    "is_int",
    "is_float",
    "decimal_point",
    "lc",
    "lcfirst",
    "ord",
    "ref",
    "to_float",
    "uc",
    "ucfirst",
]
type ComparisonOperator = Literal[
    "num_eq",
    "num_ne",
    "num_cmp",
    "lt",
    "le",
    "gt",
    "ge",
    "str_eq",
    "str_ne",
    "str_cmp",
    "str_lt",
    "str_le",
    "str_gt",
    "str_ge",
]
type ListEnd = Literal["first", "last"]
type LoopControlKind = Literal["next", "last"]
type ReferenceKind = Literal["array", "hash", "scalar"]
type ReferenceUse = Literal["read", "count", "touch", "loop", "change", "refer"]
type HashPart = Literal["pairs", "keys", "values"]

# --- values ------------------------------------------------------------------

type ScalarReferenceScalar = str | int | float | bool | None


@dataclass(frozen=True, slots=True)
class ScalarReferenceValue:
    """A Perl ``\\$scalar`` reference, as a caller gives it or gets it."""

    value: ScalarReferenceScalar


@dataclass(frozen=True, slots=True)
class ArrayReferenceValue:
    """A Perl ``\\@array`` reference, as a caller gives it or gets it."""

    values: list[VmScalar]


@dataclass(frozen=True, slots=True)
class HashReferenceEntry:
    key: str
    value: VmScalar


@dataclass(frozen=True, slots=True)
class HashReferenceValue:
    """A Perl ``\\%hash`` reference, as a caller gives it or gets it.

    A running program has classes of its own for references, which can change. See
    ``vm/containers.py``.
    """

    entries: tuple[HashReferenceEntry, ...]


type VmReference = ScalarReferenceValue | ArrayReferenceValue | HashReferenceValue
type VmScalar = ScalarReferenceScalar | VmReference
type VmValue = VmScalar | list[VmScalar]
type VmRegisters = dict[RegisterName, VmValue]
type VmInputs = dict[InputName, VmValue]


# --- loads, stores, moves ----------------------------------------------------


@record
class LoadConst:
    target: RegisterName
    value: VmValue


@record
class LoadInput:
    """Read a named input. A missing ``optional`` input leaves the register unset."""

    target: RegisterName
    name: InputName
    optional: bool = False


@record
class Move:
    target: RegisterName
    source: RegisterName


@record
class LoadCapture:
    """Read ``$&`` (group 0) or ``$1``… from the last successful match."""

    target: RegisterName
    group: int


@record
class MakeCell:
    """Put a scalar into a cell, which a variable and the references to it share.

    An ``optional`` source may be unset, as an input that the caller did not give.
    """

    target: RegisterName
    value: RegisterName
    optional: bool = False


@record
class LoadCell:
    target: RegisterName
    cell: RegisterName


@record
class StoreCell:
    cell: RegisterName
    value: RegisterName


@record
class StaticContextPathSegment:
    value: str


@record
class DynamicContextPathSegment:
    """``is_index`` marks a key in square brackets."""

    register: RegisterName
    is_index: bool = False


type ContextPathSegment = StaticContextPathSegment | DynamicContextPathSegment


@record
class LoadContextPath:
    target: RegisterName
    namespace: RuntimeContextNamespace
    segments: Sequence[ContextPathSegment]


@record
class LoadHashPath:
    """Read an element of a hash or array, through the references on the way to it.

    Perl makes the hashes and arrays that are missing on the way, also when it only reads. With
    ``vivifies``, ``source`` is the register of a variable, which gets a reference if it has no
    value. With ``creates``, a hash gets the last key too, as when a reference to it is taken.

    The instructions below that have a ``source`` and ``segments`` find an element the same way.
    """

    target: RegisterName
    source: RegisterName
    segments: Sequence[ContextPathSegment]
    vivifies: bool = False
    creates: bool = False


@record
class StoreElement:
    source: RegisterName
    segments: Sequence[ContextPathSegment]
    value: RegisterName
    vivifies: bool = False


@record
class DeleteElement:
    """``delete $h{key}``: ``target`` receives the value that the key had."""

    target: RegisterName
    source: RegisterName
    segments: Sequence[ContextPathSegment]
    vivifies: bool = False


@record
class ElementExists:
    target: RegisterName
    source: RegisterName
    segments: Sequence[ContextPathSegment]
    vivifies: bool = False


@record
class LoadContainer:
    """Follow a reference: ``target`` receives the array, hash or cell itself, not a copy.

    ``use`` says what is done with it, and what happens without a reference. ``"read"`` gives
    an empty array or hash, and ``"count"`` the number of items, or ``undef``. The others make
    what is missing: ``"touch"`` only to read it, ``"loop"`` for the items of a loop, and
    ``"change"`` to change it. Only ``"change"`` refuses a value that is not a reference,
    unless the element ``is_own``: in data of the program, such a value is always a mistake.
    """

    target: RegisterName
    source: RegisterName
    segments: Sequence[ContextPathSegment]
    kind: ReferenceKind
    use: ReferenceUse
    vivifies: bool = False
    is_own: bool = False


@record
class MakeHash:
    """Build a new hash from a flat list of keys and values."""

    target: RegisterName
    source: RegisterName


@record
class MakeArray:
    """Build a reference to a new array from a list."""

    target: RegisterName
    source: RegisterName


@record
class MakeArrayReference:
    """``\\@x``: the reference and the variable share the array."""

    target: RegisterName
    array: RegisterName


@record
class HashItems:
    """List the pairs, keys or values of a hash, in the order in which the keys were added."""

    target: RegisterName
    source: RegisterName
    part: HashPart


@record
class HashLength:
    """Count the keys. ``keys %h`` also makes ``each`` begin again, unlike ``scalar(%h)``."""

    target: RegisterName
    source: RegisterName
    restarts: bool = False


@record
class HashEach:
    """``each %h``: a list of the next key and value, or only the key, or nothing."""

    target: RegisterName
    source: RegisterName
    key_only: bool = False


@record
class HashAssign:
    """``%h = (...)``: replace what the hash has. References to it see the change."""

    hash: RegisterName
    values: RegisterName


@record
class SliceHash:
    """``@h{...}``, or ``delete @h{...}``. ``creates`` is as in :class:`ListSlice`."""

    target: RegisterName
    source: RegisterName
    keys: RegisterName
    deletes: bool = False
    creates: bool = False


@record
class StoreSlice:
    """``@h{...} = ...`` or ``@a[...] = ...``."""

    container: RegisterName
    keys: RegisterName
    values: RegisterName


@record
class StoreContextPath:
    target: RegisterName
    namespace: RuntimeContextNamespace
    segments: Sequence[ContextPathSegment]
    value: RegisterName
    deletes: bool = False


@record
class MakeScalarReference:
    target: RegisterName
    value: RegisterName


@record
class DereferenceScalar:
    target: RegisterName
    value: RegisterName


# --- operators ---------------------------------------------------------------


@record
class NumericBinary:
    target: RegisterName
    left: RegisterName
    operator: NumericOperator
    right: RegisterName


@record
class NumericUnary:
    target: RegisterName
    operator: NumericUnaryOperator
    value: RegisterName
    reused_operand: bool = False


@record
class Increment:
    """``++``. Perl's magical string increment is refused at run time."""

    target: RegisterName
    value: RegisterName


@record
class BitwiseBinary:
    """``& | ^ << >>``.

    Two strings combine character by character, unless Perl has already used one of them
    as a number. ``reused_operand`` marks operands that appear elsewhere in the program,
    where the VM cannot tell and so refuses strings.
    """

    target: RegisterName
    left: RegisterName
    operator: BitwiseOperator
    right: RegisterName
    reused_operand: bool = False


@record
class Compare:
    target: RegisterName
    left: RegisterName
    operator: ComparisonOperator
    right: RegisterName


@record
class TruthyNot:
    target: RegisterName
    value: RegisterName


@record
class StringConcat:
    target: RegisterName
    left: RegisterName
    right: RegisterName


@record
class StringRepeat:
    target: RegisterName
    value: RegisterName
    count: RegisterName


# --- control flow ------------------------------------------------------------


@record
class LazyTernary:
    target: RegisterName
    condition: RegisterName
    true_instructions: Sequence[VmInstruction]
    true_result: RegisterName
    false_instructions: Sequence[VmInstruction]
    false_result: RegisterName


@record
class LazyTruthyAnd:
    target: RegisterName
    left: RegisterName
    right_instructions: Sequence[VmInstruction]
    right_result: RegisterName


@record
class LazyTruthyOr:
    target: RegisterName
    left: RegisterName
    right_instructions: Sequence[VmInstruction]
    right_result: RegisterName


@record
class LazyDefinedOr:
    target: RegisterName
    left: RegisterName
    right_instructions: Sequence[VmInstruction]
    right_result: RegisterName


@record
class Branch:
    """Statement-level ``if``: runs one of two blocks and produces no value."""

    condition: RegisterName
    true_instructions: Sequence[VmInstruction]
    false_instructions: Sequence[VmInstruction] = ()


@record
class WhileLoop:
    condition_instructions: Sequence[VmInstruction]
    condition_result: RegisterName
    body_instructions: Sequence[VmInstruction]
    step_instructions: Sequence[VmInstruction] = ()


@record
class ForEach:
    """Iterate over ``source``.

    When the items are those of one array, ``array`` names its register. Then the item register
    stands for the element: :class:`StoreItem` changes the array, a new value of the element
    shows in the register, and items that the body adds are visited. ``indexes`` has the
    indexes of a slice such as ``@a[2,5]``.
    """

    source: RegisterName
    item_register: RegisterName
    body_instructions: Sequence[VmInstruction]
    array: RegisterName | None = None
    indexes: RegisterName | None = None


@record
class StoreItem:
    """Copy the item register of a loop to the element of the array that it stands for."""

    item_register: RegisterName


@record
class LoopControl:
    kind: LoopControlKind


@record
class Return:
    value: RegisterName


@record
class EvalBlock:
    """Perl ``eval { … }``: a runtime error inside the block yields ``undef``."""

    target: RegisterName
    instructions: Sequence[VmInstruction]
    result: RegisterName


@record
class Die:
    message: RegisterName


# --- lists -------------------------------------------------------------------


@record
class FlattenList:
    """Build a fresh list from registers, splicing in any that hold lists."""

    target: RegisterName
    values: Sequence[RegisterName]


@record
class RangeList:
    target: RegisterName
    start: RegisterName
    stop: RegisterName


@record
class ListRepeat:
    """``(1, 2) x 3`` in list context."""

    target: RegisterName
    value: RegisterName
    count: RegisterName


@record
class ListLength:
    target: RegisterName
    value: RegisterName


@record
class LoadIndex:
    target: RegisterName
    source: RegisterName
    index: int


@record
class LoadDynamicIndex:
    target: RegisterName
    source: RegisterName
    index: RegisterName


@record
class ListSlice:
    """Select ``indexes`` (a register holding a list) from ``source``.

    With ``creates``, the array gets the elements that are missing, as in a loop over them.
    """

    target: RegisterName
    source: RegisterName
    indexes: RegisterName
    creates: bool = False


@record
class ListTail:
    target: RegisterName
    source: RegisterName
    start: int


@record
class ListIndexSet:
    """Assign one element of an array register in place."""

    array: RegisterName
    index: RegisterName
    item: RegisterName


@record
class ListAssign:
    """``@x = (...)``: replace what the array has. References to it see the change."""

    array: RegisterName
    values: RegisterName


@record
class ListResize:
    """``$#x = last``: cut the array, or fill it with ``undef``."""

    array: RegisterName
    last: RegisterName


@record
class ListPush:
    """Append to an array register in place; ``target`` receives the new length."""

    target: RegisterName
    array: RegisterName
    values: Sequence[RegisterName]


@record
class ListRemove:
    """``shift`` / ``pop``: remove one element from an array register in place."""

    target: RegisterName
    array: RegisterName
    end: ListEnd


@record
class SpliceList:
    """Remove a run of elements from an array register in place."""

    target: RegisterName
    array: RegisterName
    start: RegisterName
    length: RegisterName | None = None


@record
class SortList:
    """Sort as text, which is what ``sort`` does without a block."""

    target: RegisterName
    source: RegisterName


@record
class SortByBlock:
    """``sort { ... } list``: the block compares the values of two registers."""

    target: RegisterName
    source: RegisterName
    left_register: RegisterName
    right_register: RegisterName
    order_instructions: Sequence[VmInstruction]
    order_result: RegisterName


@record
class ReverseList:
    target: RegisterName
    value: RegisterName


@record
class MapList:
    """``array`` is as in :class:`ForEach`, but only the items of the beginning count."""

    target: RegisterName
    value: RegisterName
    item_register: RegisterName
    item_instructions: Sequence[VmInstruction]
    item_result: RegisterName
    array: RegisterName | None = None


@record
class GrepList:
    target: RegisterName
    value: RegisterName
    item_register: RegisterName
    item_instructions: Sequence[VmInstruction]
    item_result: RegisterName
    array: RegisterName | None = None


# --- strings -----------------------------------------------------------------


@record
class InterpolationLiteral:
    text: str


@record
class InterpolationValue:
    value: RegisterName


type InterpolationSegment = InterpolationLiteral | InterpolationValue


@record
class InterpolateString:
    target: RegisterName
    segments: Sequence[InterpolationSegment]


@record
class JoinString:
    target: RegisterName
    separator: RegisterName
    value: RegisterName


@record
class SplitString:
    """Split on a translated regex; ``pattern=None`` is Perl's ``split ' '``."""

    target: RegisterName
    pattern: str | None
    value: RegisterName
    limit: RegisterName | None = None
    flags: str = ""


@record
class ReverseString:
    target: RegisterName
    value: RegisterName


@record
class Substr:
    target: RegisterName
    value: RegisterName
    start: RegisterName
    length: RegisterName | None


@record
class StringIndex:
    target: RegisterName
    value: RegisterName
    needle: RegisterName
    start: RegisterName | None = None
    from_end: bool = False


@record
class Sprintf:
    """Format ``values``. ``template_register`` overrides ``template`` when set."""

    target: RegisterName
    template: str
    values: Sequence[RegisterName]
    template_register: RegisterName | None = None


# --- regular expressions -----------------------------------------------------


@record
class RegexMatch:
    """Match a pattern already translated to Python syntax; sets the captures.

    A pattern with variables is in ``pattern_register`` instead, in Perl's syntax. With a
    ``position``, which belongs to one variable, the search starts there and moves it: this is
    ``m//g`` in scalar context.
    """

    target: RegisterName
    value: RegisterName
    pattern: str
    flags: str = ""
    pattern_register: RegisterName | None = None
    position: PositionName | None = None


@record
class RegexMatchList:
    """List-context match: the captures, or every match when ``find_all`` is set.

    ``pattern_register`` and ``position`` are as in :class:`RegexMatch`.
    """

    target: RegisterName
    value: RegisterName
    pattern: str
    flags: str = ""
    find_all: bool = False
    pattern_register: RegisterName | None = None
    position: PositionName | None = None


@record
class LoadMatchPosition:
    """``pos($x)``: where the next ``m//g`` starts, or ``undef``."""

    target: RegisterName
    position: PositionName


@record
class StoreMatchPosition:
    """``pos($x) = value``, or forget the position because the text has changed."""

    position: PositionName
    text: RegisterName | None = None
    value: RegisterName | None = None


@record
class RegexSubstitute:
    """``s///``: ``target`` receives the new text, ``count`` the replacement count.

    The replacement block runs once per match with the captures set for that match.
    """

    target: RegisterName
    count: RegisterName
    value: RegisterName
    pattern: str
    replacement_instructions: Sequence[VmInstruction]
    replacement_result: RegisterName
    flags: str = ""
    replace_all: bool = False
    pattern_register: RegisterName | None = None


@record
class Transliterate:
    """``tr///``: ``target`` receives the new text, ``count`` the characters matched."""

    target: RegisterName
    count: RegisterName
    value: RegisterName
    search: str
    replacement: str
    complement: bool = False
    delete: bool = False
    squeeze: bool = False


# --- binary data -------------------------------------------------------------


@record
class PackBinary:
    target: RegisterName
    template: str
    values: Sequence[RegisterName]
    template_register: RegisterName | None = None


@record
class UnpackBinary:
    target: RegisterName
    template: str
    value: RegisterName
    template_register: RegisterName | None = None


@record
class ReadBinaryValue:
    target: RegisterName
    value: RegisterName
    offset: RegisterName
    kind: BinaryReadKind
    byte_order: RegisterName | None = None


@record
class PackBinaryValue:
    target: RegisterName
    value: RegisterName
    kind: BinaryWriteKind
    byte_order: RegisterName


# --- function calls ----------------------------------------------------------


@record
class UnaryNumericCall:
    target: RegisterName
    function: UnaryNumericFunction
    value: RegisterName


@record
class BinaryNumericCall:
    target: RegisterName
    function: BinaryNumericFunction
    left: RegisterName
    right: RegisterName


@record
class UnaryScalarCall:
    target: RegisterName
    function: UnaryScalarFunction
    value: RegisterName


@record
class ExternalScalarArgument:
    value: RegisterName


@record
class ExternalVariadicArgument:
    value: RegisterName


type ExternalCallArgument = ExternalScalarArgument | ExternalVariadicArgument


@record
class ExternalFunctionCall:
    target: RegisterName
    function: str
    values: Sequence[ExternalCallArgument]


type VmInstruction = (
    LoadConst
    | LoadInput
    | Move
    | LoadCapture
    | LoadContextPath
    | LoadHashPath
    | StoreElement
    | DeleteElement
    | ElementExists
    | LoadContainer
    | MakeCell
    | LoadCell
    | StoreCell
    | MakeHash
    | MakeArray
    | MakeArrayReference
    | HashItems
    | HashLength
    | HashEach
    | HashAssign
    | SliceHash
    | StoreSlice
    | StoreContextPath
    | MakeScalarReference
    | DereferenceScalar
    | NumericBinary
    | NumericUnary
    | Increment
    | BitwiseBinary
    | Compare
    | TruthyNot
    | StringConcat
    | StringRepeat
    | LazyTernary
    | LazyTruthyAnd
    | LazyTruthyOr
    | LazyDefinedOr
    | Branch
    | WhileLoop
    | ForEach
    | StoreItem
    | LoopControl
    | Return
    | EvalBlock
    | Die
    | FlattenList
    | RangeList
    | ListRepeat
    | ListLength
    | LoadIndex
    | LoadDynamicIndex
    | ListSlice
    | ListTail
    | ListIndexSet
    | ListAssign
    | ListResize
    | ListPush
    | ListRemove
    | SpliceList
    | SortList
    | SortByBlock
    | ReverseList
    | MapList
    | GrepList
    | InterpolateString
    | JoinString
    | SplitString
    | ReverseString
    | Substr
    | StringIndex
    | Sprintf
    | RegexMatch
    | RegexMatchList
    | LoadMatchPosition
    | StoreMatchPosition
    | RegexSubstitute
    | Transliterate
    | PackBinary
    | UnpackBinary
    | ReadBinaryValue
    | PackBinaryValue
    | UnaryNumericCall
    | BinaryNumericCall
    | UnaryScalarCall
    | ExternalFunctionCall
)


# --- programs and results ----------------------------------------------------


@dataclass(frozen=True, slots=True)
class SafeExpressionProgram:
    """A compiled expression. Immutable, picklable, and safe to share across threads."""

    instructions: Sequence[VmInstruction]
    result: RegisterName
    version: int = BYTECODE_VERSION


@dataclass(frozen=True, slots=True)
class ContextUpdate:
    """One ``$$self{Field} = …`` style write, reported to the caller as data.

    After ``delete $$self{Field}``, the value is ``None`` and ``is_deleted`` is set.
    """

    namespace: RuntimeContextNamespace
    path: list[str]
    value: VmValue
    is_deleted: bool = False


@dataclass(frozen=True, slots=True)
class FoundTagUpdate:
    name: str
    value: VmValue


@dataclass(frozen=True, slots=True)
class SafeExpressionResult:
    """The value of a program plus every side effect it asked for."""

    value: VmValue
    context_updates: list[ContextUpdate]
    found_tags: list[FoundTagUpdate]


def context_path_input_name(
    namespace: RuntimeContextNamespace, segments: Sequence[str]
) -> InputName:
    """Return the input-dict key for a context path: ``$$self{A}{B}``."""
    return namespace + "".join(f"{{{segment}}}" for segment in segments)
