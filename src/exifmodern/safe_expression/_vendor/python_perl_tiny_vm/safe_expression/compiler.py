"""Generate register bytecode from the AST.

:class:`CodeGenerator` is a single mutable emitter. Nested blocks (branches, loop bodies,
``map`` bodies) swap in a fresh instruction list through :meth:`CodeGenerator._nested`, so
the registry, variable scopes, and register counter are always shared.

Perl evaluates every expression in a *context*. ``"scalar"`` and ``"list"`` are Perl's own;
``"result"`` is used for the program's final value: list-valued expressions stay lists,
while matches yield a boolean and ``reverse $string`` reverses the string. A caller that wants
what ``scalar(...)`` gives compiles the program in scalar context instead.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Container, Iterable, Iterator, Sequence
from contextlib import contextmanager
from typing import Literal

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.external_functions import (
    ExternalFunctionSignature,
    FunctionRegistry,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.analysis import (
    LIST_NODES,
    VariableUses,
    assignable_variable,
    assigned_variables,
    fills_own_source,
    history_name,
    holder,
    is_list_valued,
    loop_variable,
    refers_to_variables,
    reject_empty_pattern,
    removes_from,
    split_regex,
    static_string,
    transliteration_modifies,
    value_sources,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.ast import (
    ArrayDereferenceExpression,
    ArrayLastIndex,
    ArrayLiteral,
    ArraySlice,
    ArrayVariable,
    Assignment,
    AstNode,
    BitwiseExpression,
    Block,
    CaptureReference,
    ComparisonExpression,
    Computed,
    ContextReference,
    CurrentItemReference,
    DefinedOrExpression,
    ElementReference,
    EvalExpression,
    ForeachStatement,
    FunctionCall,
    GrepExpression,
    HashDereferenceExpression,
    HashLiteral,
    HashPathReference,
    HashSlice,
    HashVariable,
    IfStatement,
    IncrementExpression,
    IndexKey,
    ListExpression,
    ListLiteral,
    ListSliceExpression,
    LogicalXorExpression,
    LoopControlExpression,
    MapExpression,
    MyDeclaration,
    NumberLiteral,
    NumericExpression,
    NumericUnaryExpression,
    PrtReference,
    RangeExpression,
    ReferencedArraySlice,
    ReferencedLastIndex,
    RegexLiteral,
    RegexMatchExpression,
    RequiredModule,
    ReturnExpression,
    ScalarDereferenceExpression,
    ScalarReferenceExpression,
    ScalarVariable,
    SelfReference,
    SortExpression,
    StatementProgram,
    StringConcatExpression,
    StringLiteral,
    StringRepeatExpression,
    SubstitutionExpression,
    SystemOsReference,
    TagInfoReference,
    TagReference,
    TernaryExpression,
    TransliterationExpression,
    TruthyAndExpression,
    TruthyNotExpression,
    TruthyOrExpression,
    UndefLiteral,
    UnitSuffixExpression,
    ValInterpolatedString,
    ValReference,
    WhileStatement,
    walk,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.builtins import BUILTIN_FUNCTIONS
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    BinaryNumericCall,
    BinaryReadKind,
    BitwiseBinary,
    BitwiseOperator,
    Branch,
    Compare,
    ComparisonOperator,
    ContextPathSegment,
    DeleteElement,
    DereferenceScalar,
    Die,
    DynamicContextPathSegment,
    ElementExists,
    EvalBlock,
    ExternalCallArgument,
    ExternalFunctionCall,
    ExternalScalarArgument,
    ExternalVariadicArgument,
    FlattenList,
    ForEach,
    GrepList,
    HashAssign,
    HashEach,
    HashItems,
    HashLength,
    HashPart,
    Increment,
    InterpolateString,
    InterpolationLiteral,
    InterpolationSegment,
    InterpolationValue,
    JoinString,
    LazyDefinedOr,
    LazyTernary,
    LazyTruthyAnd,
    LazyTruthyOr,
    ListAssign,
    ListIndexSet,
    ListLength,
    ListPush,
    ListRemove,
    ListRepeat,
    ListResize,
    ListSlice,
    ListTail,
    LoadCapture,
    LoadCell,
    LoadConst,
    LoadContainer,
    LoadContextPath,
    LoadDynamicIndex,
    LoadHashPath,
    LoadIndex,
    LoadInput,
    LoadMatchPosition,
    LoopControl,
    MakeArray,
    MakeArrayReference,
    MakeCell,
    MakeHash,
    MakeScalarReference,
    MapList,
    Move,
    NumericBinary,
    NumericOperator,
    NumericUnary,
    PackBinary,
    PackBinaryValue,
    PositionName,
    RangeList,
    ReadBinaryValue,
    ReferenceKind,
    ReferenceUse,
    RegexMatch,
    RegexMatchList,
    RegexSubstitute,
    RegisterName,
    Return,
    ReverseList,
    ReverseString,
    SafeExpressionProgram,
    SliceHash,
    SortByBlock,
    SortList,
    SpliceList,
    SplitString,
    Sprintf,
    StaticContextPathSegment,
    StoreCell,
    StoreContextPath,
    StoreElement,
    StoreItem,
    StoreMatchPosition,
    StoreSlice,
    StringConcat,
    StringIndex,
    StringRepeat,
    Substr,
    Transliterate,
    TruthyNot,
    UnaryNumericCall,
    UnaryNumericFunction,
    UnaryScalarCall,
    UnaryScalarFunction,
    UnpackBinary,
    VmInstruction,
    VmValue,
    WhileLoop,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.errors import SafeExpressionCompileError
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.pack_template import (
    TemplatePart,
    parse_pack_template,
    produces_single_value,
    template_codes,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.regex_translation import (
    translate_regex,
)

type Context = Literal["scalar", "list", "result", "void"]
type Code = list[VmInstruction]
# where an element is: a register, the keys from there, and whether the register is that of a
# variable, which gets a reference if it has no value
type Place = tuple[RegisterName, tuple[ContextPathSegment, ...], bool]

# Variables callers may supply as inputs: Perl variable -> input name. The VM falls back
# from "@val" to "$val", so callers need only one name for a list.
_INPUT_VARIABLES = {
    "$val": "$val",
    "@val": "@val",
    "$prt": "$prt",
    "@prt": "@prt",
    "@raw": "@raw",
    "%val": "%val",
    "$count": "$count",
    "$format": "$format",
    "$index": "$index",
    "$valPt": "$valPt",
    "$tagInfo": "$tagInfo",
    "$byte_order": "$byte_order",
}
_NUMERIC_OPERATORS: dict[str, NumericOperator] = {
    "+": "add",
    "-": "sub",
    "*": "mul",
    "/": "div",
    "%": "mod",
    "**": "pow",
}
_BITWISE_OPERATORS: dict[str, BitwiseOperator] = {
    "&": "bit_and",
    "|": "bit_or",
    "^": "bit_xor",
    "<<": "shift_left",
    ">>": "shift_right",
}
_COMPARISON_OPERATORS: dict[str, ComparisonOperator] = {
    "==": "num_eq",
    "!=": "num_ne",
    "<=>": "num_cmp",
    "<": "lt",
    "<=": "le",
    ">": "gt",
    ">=": "ge",
    "eq": "str_eq",
    "ne": "str_ne",
    "cmp": "str_cmp",
    "lt": "str_lt",
    "le": "str_le",
    "gt": "str_gt",
    "ge": "str_ge",
}
_NUMERIC_FUNCTIONS: dict[str, UnaryNumericFunction] = {
    "abs": "abs",
    "cos": "cos",
    "exp": "exp",
    "int": "int",
    "log": "log",
    "sin": "sin",
    "sqrt": "sqrt",
}
_SCALAR_FUNCTIONS: dict[str, UnaryScalarFunction] = {
    "chr": "chr",
    "defined": "defined",
    "getgrgid": "getgrgid",
    "getpwuid": "getpwuid",
    "hex": "hex",
    "IsInt": "is_int",
    "lc": "lc",
    "lcfirst": "lcfirst",
    "length": "length",
    "oct": "oct",
    "ord": "ord",
    "ref": "ref",
    "uc": "uc",
    "ucfirst": "ucfirst",
}
_BINARY_READS: dict[str, BinaryReadKind] = {
    "Get8u": "uint8",
    "Get16s": "int16",
    "Get16u": "uint16",
    "Get32s": "int32",
    "Get32u": "uint32",
    "GetFloat": "float32",
    "GetDouble": "float64",
}
_SCALAR_VARIABLES = (ScalarVariable, ValReference, PrtReference, CurrentItemReference)
_WHOLE_INPUTS: dict[type, str] = {
    SelfReference: "$self",
    TagReference: "$tag",
    TagInfoReference: "$tagInfo",
}


_PLAIN_TARGETS = (*_SCALAR_VARIABLES, ArrayVariable, HashVariable, UndefLiteral)
_SLICES = (ArraySlice, ReferencedArraySlice, HashSlice)
_LIST_TARGETS = (
    ArrayVariable,
    ArrayDereferenceExpression,
    HashVariable,
    HashDereferenceExpression,
    *_SLICES,
)


class _AllVariables(Container[str]):
    """Says of every variable that it may change."""

    def __contains__(self, name: object) -> bool:
        return True


class CodeGenerator:
    """Compile one AST. Instances are single-use."""

    def __init__(
        self,
        registry: FunctionRegistry,
        variables: Iterable[str] = (),
        *,
        is_scalar: bool = False,
    ) -> None:
        self._registry = registry
        # what the value of the program, or of the eval block around a return, is for
        self._returned: Context = "scalar" if is_scalar else "result"
        self._inputs = dict(_INPUT_VARIABLES)
        for name in variables:
            self._inputs[f"${name}"] = f"${name}"
            self._inputs[f"@{name}"] = f"@{name}"
            self._inputs[f"%{name}"] = f"%{name}"
        self._code: Code = []
        self._scope: dict[str, RegisterName] = {}
        self._next_register = 0
        self._loop_depth = 0
        # the register for the value of a loop that is the last statement, and its depth
        self._loop_result: tuple[RegisterName, int] | None = None
        self._uses: VariableUses
        # registers of loop variables that stand for the items of an array
        self._aliases: set[RegisterName] = set()
        # those of them for which the VM knows the array, so that they can change its items
        self._items: set[RegisterName] = set()
        # registers of variables that share their value with references, in a cell
        self._cells: set[RegisterName] = set()
        self._writable_inputs: dict[str, None] = {}
        self._implicit_variables: dict[str, None] = {}

    def compile(self, node: AstNode) -> SafeExpressionProgram:
        self._uses = VariableUses(node)
        if self._uses.in_cells & self._uses.with_position:
            raise SafeExpressionCompileError(
                "pos of a variable is not supported if a reference to it may change it."
            )
        result = self._tail(node, self._returned, returns_here=True)
        prologue: Code = [
            LoadInput(name, name, optional=True) for name in self._writable_inputs
        ]
        prologue += [
            LoadConst(name, None if name[0] == "$" else [])
            for name in self._implicit_variables
        ]
        for name in self._implicit_variables:
            if name[0] == "%":
                prologue.append(MakeHash(name, name))
        for name in (*self._writable_inputs, *self._implicit_variables):
            if name in self._cells:
                prologue.append(MakeCell(name, name, optional=True))
        return SafeExpressionProgram((*prologue, *self._code), result)

    # --- emission -------------------------------------------------------------

    def _temp(self) -> RegisterName:
        register = f"r{self._next_register}"
        self._next_register += 1
        return register

    def _emit(self, instruction: VmInstruction) -> None:
        self._code.append(instruction)

    @contextmanager
    def _nested(self) -> Iterator[Code]:
        """Collect instructions into a separate block with its own lexical scope."""
        outer_code, outer_scope = self._code, self._scope
        self._code, self._scope = [], dict(outer_scope)
        try:
            yield self._code
        finally:
            self._code, self._scope = outer_code, outer_scope

    def _constant(self, value: VmValue) -> RegisterName:
        target = self._temp()
        self._emit(LoadConst(target, value))
        return target

    def _flatten(self, nodes: Sequence[AstNode]) -> RegisterName:
        changed: Container[str] = ()
        if any(isinstance(node, ArrayVariable) for node in nodes[:-1]):
            changed = assigned_variables(ListExpression(tuple(nodes[1:])))
        values: list[RegisterName] = []
        for node in nodes:
            register = self._expression(node, "list")
            if isinstance(node, ArrayVariable) and f"@{node.name}" in changed:
                # a later part of the list may change it, as in (@x, shift @x)
                copy = self._temp()
                self._emit(Move(copy, register))
                register = copy
            values.append(register)
        target = self._temp()
        self._emit(FlattenList(target, tuple(values)))
        return target

    def _scalar(self, node: AstNode) -> RegisterName:
        return self._expression(node, "scalar")

    def _length_if_scalar(
        self, register: RegisterName, context: Context
    ) -> RegisterName:
        if context != "scalar":
            return register
        target = self._temp()
        self._emit(ListLength(target, register))
        return target

    def _last_if_scalar(self, register: RegisterName, context: Context) -> RegisterName:
        if context != "scalar":
            return register
        target = self._temp()
        self._emit(LoadIndex(target, register, -1))
        return target

    # --- variables ------------------------------------------------------------

    def _variable(self, key: str) -> RegisterName:
        """Return a register with the value of a variable, loading it if it is an input."""
        register = self._home(key)
        if register not in self._cells:
            return register
        target = self._temp()
        self._emit(LoadCell(target, register))
        return target

    def _home(self, key: str) -> RegisterName:
        """Return the register of a variable, or a temporary one for an input that stays."""
        if key in self._scope:
            return self._scope[key]
        uses = self._uses
        input_name = self._inputs.get(key)
        if input_name is None:
            # the arguments of a subroutine can only come from outside
            if key not in uses.assigned or key == "@_":
                raise SafeExpressionCompileError(f"Unknown variable: {key}")
            self._implicit_variables[key] = None
            if key in uses.in_cells:
                self._cells.add(key)
            return key
        if key in uses.assigned or key in uses.referenced or key in uses.in_cells:
            self._writable_inputs[input_name] = None
            if key in uses.in_cells:
                self._cells.add(input_name)
            return input_name
        target = self._temp()
        self._emit(LoadInput(target, input_name))
        return target

    def _declare(self, key: str) -> RegisterName:
        register = f"{key}.{self._next_register}"
        self._next_register += 1
        self._scope[key] = register
        self._forget_position(key)
        return register

    def _declare_scalar(self, key: str, value: RegisterName) -> RegisterName:
        """Make a new variable. Each time that ``my`` runs, references get another one."""
        register = self._declare(key)
        if key in self._uses.in_cells:
            self._cells.add(register)
            self._emit(MakeCell(register, value))
        else:
            self._emit(Move(register, value))
        return register

    def _declare_item(self, key: str, source: AstNode, *, is_known: bool) -> str:
        """Make the variable of a loop, which stands for items that ``source`` may refer to."""
        if key in self._uses.in_cells:
            raise SafeExpressionCompileError(
                f"A reference to {key} would be one to an item of the loop, which may change."
            )
        register = self._declare(key)
        if refers_to_variables(source):
            self._aliases.add(register)
            if is_known:
                self._items.add(register)
        return register

    def _topic(self) -> RegisterName:
        known = self._scope.keys() | self._uses.assigned | self._inputs.keys()
        if "$_" not in known:
            raise SafeExpressionCompileError(
                "$_ is only set inside map, grep, or foreach, or by assignment."
            )
        return self._variable("$_")

    def _indexed(self, array: RegisterName, index: AstNode) -> RegisterName:
        if isinstance(index, NumberLiteral) and isinstance(index.value, int):
            target = self._temp()
            self._emit(LoadIndex(target, array, index.value))
            return target
        index_register = self._scalar(index)
        target = self._temp()
        self._emit(LoadDynamicIndex(target, array, index_register))
        return target

    def _path_segments(self, path: Sequence[AstNode]) -> tuple[ContextPathSegment, ...]:
        return tuple(map(self._path_segment, path))

    def _path_segment(self, key: AstNode) -> ContextPathSegment:
        if isinstance(key, StringLiteral):
            return StaticContextPathSegment(key.value)
        if isinstance(key, IndexKey):
            return DynamicContextPathSegment(self._scalar(key.value), is_index=True)
        return DynamicContextPathSegment(self._scalar(key))

    # --- references -----------------------------------------------------------

    def _place(self, node: AstNode) -> Place:
        """Find an element, or a variable that may hold a reference."""
        match node:
            case HashVariable(name):
                return self._home(f"%{name}"), (), False
            case ElementReference(name, index):
                array = self._home(f"@{name}")
                return array, self._path_segments((IndexKey(index),)), False
            case ValReference(int(number)):
                return self._place(ElementReference("val", NumberLiteral(number)))
            case PrtReference(int(number)):
                return self._place(ElementReference("prt", NumberLiteral(number)))
            case HashPathReference(source, path):
                register, segments, vivifies = self._place(source)
                return register, (*segments, *self._path_segments(path)), vivifies
        key = assignable_variable(node)
        if key is None or not isinstance(node, _SCALAR_VARIABLES):
            return self._scalar(node), (), False
        register = self._topic() if key == "$_" else self._home(key)
        if register in self._cells:
            return self._variable(key), (), False
        is_other_item = register in self._aliases and register not in self._items
        return register, (), register[0] == "$" and not is_other_item

    def _container(self, node: AstNode, use: ReferenceUse) -> RegisterName:
        """Return a register with the array, hash or cell of a node itself, not a copy."""
        kind: ReferenceKind
        match node:
            case ArrayVariable(name):
                return self._home(f"@{name}")
            case HashVariable(name):
                return self._home(f"%{name}")
            case (
                ArrayDereferenceExpression(reference)
                | ReferencedLastIndex(reference)
                | ReferencedArraySlice(reference, _)
            ):
                kind = "array"
            case HashDereferenceExpression(reference):
                kind = "hash"
            case ScalarDereferenceExpression(reference):
                kind = "scalar"
            case _:
                raise SafeExpressionCompileError(
                    f"This needs an array or a hash, not {type(node).__name__}."
                )
        if isinstance(reference, ContextReference) and use in {"change", "refer"}:
            reference = self._context_container(reference, kind)
        register, segments, vivifies = self._place(reference)
        target = self._temp()
        # an array that the program declared, and not one of its inputs
        is_own = bool(segments) and register[0] == "@" and "." in register
        self._emit(
            LoadContainer(target, register, segments, kind, use, vivifies, is_own)
        )
        return target

    def _context_container(
        self, field: ContextReference, kind: ReferenceKind
    ) -> AstNode:
        """Return the reference in a field of ``$self``, which gets one if it has none."""
        field = self._fixed(field, ())
        value, is_defined = self._scalar(field), self._temp()
        self._emit(UnaryScalarCall(is_defined, "defined", value))
        with self._nested() as code:
            nothing, new = self._flatten(()), self._temp()
            if kind == "scalar":
                raise SafeExpressionCompileError(
                    "A scalar cannot be changed through a field of $self."
                )
            self._emit((MakeArray if kind == "array" else MakeHash)(new, nothing))
            self._store(field, new)
            self._emit(Move(value, new))
        self._emit(Branch(is_defined, (), tuple(code)))
        return Computed(value)

    def _fixed[N: AstNode](self, target: N, changed: Container[str]) -> N:
        """Compute the keys of a target that is read and then assigned, so that they run once.

        A plain variable is only copied if it is among those ``changed`` before the end.
        """

        def once(key: AstNode) -> AstNode:
            if isinstance(key, IndexKey):
                return IndexKey(once(key.value))
            if isinstance(key, (NumberLiteral, StringLiteral, Computed)):
                return key
            name = assignable_variable(key) or ""
            if name[:1] == "$" and name not in changed:
                return key
            register = self._scalar(key)
            if register[0] == "$":
                copy = self._temp()
                self._emit(Move(copy, register))
                register = copy
            return Computed(register)

        fixed: AstNode = target
        match target:
            case ElementReference(name, index):
                fixed = ElementReference(name, once(index))
            case HashPathReference(source, path):
                if not isinstance(source, (HashVariable, *_SCALAR_VARIABLES)):
                    is_element = isinstance(source, ElementReference)
                    source = (
                        self._fixed(source, changed) if is_element else once(source)
                    )
                fixed = HashPathReference(source, tuple(map(once, path)))
            case ContextReference(namespace, path):
                fixed = ContextReference(namespace, tuple(map(once, path)))
        return fixed  # type: ignore[return-value]

    def _reference(self, node: ScalarReferenceExpression) -> RegisterName:
        """Take a reference. See :class:`VariableUses` for when it may be a copy."""
        value = node.value
        if isinstance(value, ListExpression):
            if any(map(is_list_valued, value.items)):
                raise SafeExpressionCompileError(
                    "References to the items of a list are only supported for scalars."
                )
            return self._flatten([ScalarReferenceExpression(i) for i in value.items])
        if id(node) in self._uses.refused:
            raise SafeExpressionCompileError(
                "A reference to an element is not supported if the element may change."
            )
        target = self._temp()
        match value:
            case MyDeclaration((ScalarVariable() | ArrayVariable() | HashVariable(),)):
                self._bare_declaration(value)
                return self._reference(ScalarReferenceExpression(value.targets[0]))
            case ArrayVariable():
                array = self._container(value, "change")
                self._emit(MakeArrayReference(target, array))
                return target
            case (
                HashVariable()
                | HashDereferenceExpression()
                | ArrayDereferenceExpression()
            ):
                return self._container(value, "refer")
            case ScalarDereferenceExpression() if (
                self._uses.in_cells or self._uses.changes_by_scalar_reference
            ):
                return self._container(value, "refer")
            case _ if holder(value) is not None:
                source = self._element(value)
            case _ if is_list_valued(value):
                raise SafeExpressionCompileError(
                    "References to the items of a list are not supported."
                )
            case NumberLiteral() | StringLiteral() | UndefLiteral() if (
                self._uses.changes_by_scalar_reference
            ):
                raise SafeExpressionCompileError(
                    "A reference to a constant is not supported where the program changes "
                    "scalars through references."
                )
            case _:
                key = assignable_variable(value)
                if isinstance(value, _SCALAR_VARIABLES) and key is not None:
                    home = self._home(key) if key[0] == "$" else ""
                    if home in self._cells:
                        return home
                source = self._expression(value, "list")
        self._emit(MakeScalarReference(target, source))
        return target

    def _path_value(self, node: HashPathReference) -> RegisterName:
        register, segments, vivifies = self._place(node)
        target = self._temp()
        self._emit(LoadHashPath(target, register, segments, vivifies))
        return target

    # --- statements -----------------------------------------------------------

    def _statement(self, node: AstNode) -> None:
        match node:
            case RequiredModule():
                pass
            case FunctionCall(name="warn") if not self._hears_warnings:
                pass
            case RegexMatchExpression() | RegexLiteral():
                self._scalar(node)
            case IfStatement(condition, body, otherwise):
                condition_register = self._scalar(condition)
                with self._nested() as true_code:
                    self._statement(body)
                with self._nested() as false_code:
                    if otherwise is not None:
                        self._statement(otherwise)
                self._emit(
                    Branch(condition_register, tuple(true_code), tuple(false_code))
                )
            case WhileStatement(condition, body, step, is_until):
                with self._nested() as condition_code:
                    condition_register = self._condition_of_loop(
                        condition, is_until=is_until
                    )
                    # what the condition declares is known in the body
                    scope = self._scope
                self._loop_depth += 1
                with self._nested() as body_code:
                    self._scope = dict(scope)
                    self._statement(body)
                self._loop_depth -= 1
                with self._nested() as step_code:
                    self._scope = dict(scope)
                    if step is not None:
                        self._statement(step)
                self._emit(
                    WhileLoop(
                        tuple(condition_code),
                        condition_register,
                        tuple(body_code),
                        tuple(step_code),
                    )
                )
            case ForeachStatement():
                self._foreach(node)
            case Block(statements):
                outer_scope = dict(self._scope)
                for statement in statements:
                    self._statement(statement)
                self._scope = outer_scope
            case StatementProgram(statements, expression):
                for statement in (*statements, expression):
                    self._statement(statement)
            case Assignment():
                self._assignment(node, "void")
            case _:
                self._expression(node, "result")

    def _tail(
        self, node: AstNode, context: Context, *, returns_here: bool
    ) -> RegisterName:
        """Compile the last statement of a block and return the block's value.

        ``returns_here`` says that returning from this block and falling off its end are
        the same thing, so a trailing ``return`` needs no instruction of its own.
        """
        match node:
            case Block(statements) | StatementProgram(statements):
                if isinstance(node, StatementProgram):
                    statements = (*statements, node.expression)
                if not statements:
                    return self._constant(None)
                for statement in statements[:-1]:
                    self._statement(statement)
                return self._tail(statements[-1], context, returns_here=returns_here)
            case IfStatement(condition, body, otherwise):
                condition_register = self._scalar(condition)
                target = self._temp()
                with self._nested() as true_code:
                    value = self._tail(body, context, returns_here=returns_here)
                    self._emit(Move(target, value))
                with self._nested() as false_code:
                    value = condition_register
                    if otherwise is not None:
                        value = self._tail(
                            otherwise, context, returns_here=returns_here
                        )
                    self._emit(Move(target, value))
                self._emit(
                    Branch(condition_register, tuple(true_code), tuple(false_code))
                )
                return target
            case ReturnExpression(value_node) if returns_here:
                if value_node is None:
                    return self._constant(None)
                return self._expression(value_node, self._returned)
            case RequiredModule():
                return self._constant(1)
            case WhileStatement() | ForeachStatement():
                return self._loop_value(node)
            case ListExpression(_, parenthesized=False) if context == "result":
                return self._scalar(node)
            case _:
                return self._expression(node, context)

    def _loop_value(self, node: WhileStatement | ForeachStatement) -> RegisterName:
        """Compile a loop that is the last statement, and return what Perl returns then.

        That is an empty text for ``foreach``, the last value of the condition for ``while``, and
        nothing after ``last``.
        """
        result = self._temp()
        start = "" if isinstance(node, ForeachStatement) else None
        self._emit(Move(result, self._constant(start)))
        outer, self._loop_result = self._loop_result, (result, self._loop_depth + 1)
        self._statement(node)
        self._loop_result = outer
        return result

    def _condition_of_loop(self, condition: AstNode, *, is_until: bool) -> RegisterName:
        """Compile the condition of ``while``, and keep its value if the loop returns it."""
        condition = _loop_condition(condition)
        result, depth = self._loop_result or ("", 0)
        if depth != self._loop_depth + 1:
            return self._scalar(condition)
        if is_until and isinstance(condition, TruthyNotExpression):
            value = self._scalar(condition.value)
            self._emit(Move(result, value))
            return self._scalar(TruthyNotExpression(Computed(value)))
        value = self._scalar(condition)
        self._emit(Move(result, value))
        return value

    def _foreach(self, node: ForeachStatement) -> None:
        key, source = loop_variable(node), node.source
        modifies_items = key in assigned_variables(node.body)
        if modifies_items and _single_variable(source) is not None:
            self._foreach_variable(node, key)
            return
        array: RegisterName | None = None
        indexes: RegisterName | None = None
        match source:
            case ArrayVariable() | ArrayDereferenceExpression():
                items = array = self._looped_array(source)
            case ArraySlice(_, index_node) | ReferencedArraySlice(_, index_node):
                array = self._looped_array(source)
                items = indexes = self._flatten((index_node,))
            case _:
                if modifies_items and refers_to_variables(source):
                    raise SafeExpressionCompileError(
                        "foreach may only modify the items of one array or slice, or one "
                        "variable."
                    )
                items = self._looped_items(source)
        self._loop_depth += 1
        with self._nested() as body_code:
            item = self._declare_item(key, source, is_known=array is not None)
            self._statement(node.body)
        self._loop_depth -= 1
        self._emit(ForEach(items, item, tuple(body_code), array, indexes))

    def _foreach_variable(self, node: ForeachStatement, key: str) -> None:
        """``for ($x) { s/a/b/ }``: in the body, both names are one variable."""
        outer_scope = dict(self._scope)
        if isinstance(node.source, Assignment):
            self._assignment(node.source, "void")
        name = _single_variable(node.source) or ""
        if {name, key} & (self._uses.with_position | self._uses.in_cells):
            raise SafeExpressionCompileError(
                f"pos of {key}, and references to it, are not supported while it is {name}."
            )
        once, register = self._constant([None]), self._home(name)
        self._loop_depth += 1
        with self._nested() as body_code:
            self._scope[key] = register
            self._statement(node.body)
        self._loop_depth -= 1
        self._emit(ForEach(once, self._temp(), tuple(body_code)))
        self._scope = outer_scope

    def _looped_array(self, source: AstNode) -> RegisterName:
        """Return the array whose items the variable of a loop stands for."""
        if isinstance(source, ArraySlice):
            source = ArrayVariable(source.name)
        return self._container(source, "loop")

    @staticmethod
    def _refuse_arguments(name: str) -> None:
        """Refuse to change an item of ``@_``, which Perl also changes for the caller."""
        if name == "_":
            raise SafeExpressionCompileError(
                "An argument of a subroutine cannot be changed for the caller."
            )

    def _looped_items(self, source: AstNode) -> RegisterName:
        """Make the list for a loop. Perl creates the elements that are named in it."""
        items = source.items if isinstance(source, ListExpression) else (source,)
        registers: list[RegisterName] = []
        for item in items:
            if holder(item) is not None:
                registers.append(self._element(item))
            elif isinstance(item, ArrayDereferenceExpression):
                registers.append(self._container(item, "touch"))
            elif isinstance(item, _SLICES):
                registers.append(self._slice_of(item, creates=True))
            else:
                registers.append(self._expression(item, "list"))
        target = self._temp()
        self._emit(FlattenList(target, tuple(registers)))
        return target

    # --- expressions ----------------------------------------------------------

    def _expression(self, node: AstNode, context: Context) -> RegisterName:
        match node:
            case NumberLiteral(value) | StringLiteral(value):
                return self._constant(value)
            case UndefLiteral():
                return self._constant(None)
            case ListLiteral(values):
                return self._last_if_scalar(self._constant(list(values)), context)
            case ListExpression(items):
                if context == "scalar" and items:
                    for item in items[:-1]:
                        self._expression(item, "scalar")
                    return self._scalar(items[-1])
                return self._last_if_scalar(self._flatten(items), context)
            case ValInterpolatedString(parts):
                return self._interpolate(parts)
            case UnitSuffixExpression(value_node, suffix):
                return self._interpolate((value_node, StringLiteral(f" {suffix}")))
            case RegexLiteral():
                return self._match(CurrentItemReference(), node, context)
            case RegexMatchExpression(value_node, regex):
                return self._match(value_node, regex, context)
            case SubstitutionExpression():
                return self._substitute(node)
            case TransliterationExpression():
                return self._transliterate(node)
            case StringRepeatExpression(value_node, count, parenthesized=True) if (
                context == "list"
                or (context == "result" and is_list_valued(value_node))
            ):
                repeated = self._flatten((value_node,))
                times = self._scalar(count)
                target = self._temp()
                self._emit(ListRepeat(target, repeated, times))
                return target
            case (
                NumericExpression()
                | NumericUnaryExpression()
                | BitwiseExpression()
                | ComparisonExpression()
                | StringConcatExpression()
                | StringRepeatExpression()
                | TruthyNotExpression()
                | LogicalXorExpression()
            ):
                return self._operator(node)
            case (
                TruthyAndExpression()
                | TruthyOrExpression()
                | DefinedOrExpression()
                | TernaryExpression()
            ):
                return self._lazy_operator(node, context)
            case RangeExpression(start, stop):
                if context == "scalar":
                    raise SafeExpressionCompileError(
                        "The flip-flop operator is not supported."
                    )
                start_register, stop_register = self._scalar(start), self._scalar(stop)
                target = self._temp()
                self._emit(RangeList(target, start_register, stop_register))
                return target
            case Assignment():
                return self._assignment(node, context)
            case IncrementExpression():
                return self._increment(node)
            case MyDeclaration():
                return self._bare_declaration(node)
            case FunctionCall():
                return self._call(node, context)
            case MapExpression() | GrepExpression():
                return self._map_or_grep(node, context)
            case SortExpression():
                return self._sort_by_block(node, context)
            case EvalExpression(body, catches):
                return self._block_value(body, context, catches=catches)
            case ReturnExpression(value):
                register = (
                    self._constant(None)
                    if value is None
                    else self._expression(value, self._returned)
                )
                self._emit(Return(register))
                return register
            case LoopControlExpression(kind):
                if self._loop_depth == 0:
                    raise SafeExpressionCompileError(f"{kind} outside of a loop.")
                if kind == "last" and self._loop_result is not None:
                    result, depth = self._loop_result
                    if depth == self._loop_depth:
                        self._emit(Move(result, self._constant(None)))
                self._emit(LoopControl(kind))
                return self._constant(None)
            case (
                Block()
                | StatementProgram()
                | IfStatement()
                | WhileStatement()
                | ForeachStatement()
                | RequiredModule()
            ):
                return self._tail(node, context, returns_here=False)
            case _:
                return self._variable_expression(node, context)

    def _variable_expression(self, node: AstNode, context: Context) -> RegisterName:
        match node:
            case ValReference(index):
                if index is None:
                    return self._variable("$val")
                return self._indexed(self._variable("@val"), NumberLiteral(index))
            case PrtReference(index):
                if index is None:
                    return self._variable("$prt")
                return self._indexed(self._variable("@prt"), NumberLiteral(index))
            case ScalarVariable(name):
                return self._variable(f"${name}")
            case CurrentItemReference():
                return self._topic()
            case ElementReference(name, index_node):
                return self._indexed(self._variable(f"@{name}"), index_node)
            case ArrayVariable(name):
                return self._length_if_scalar(self._variable(f"@{name}"), context)
            case HashVariable(name):
                source_register, target = self._home(f"%{name}"), self._temp()
                if context == "scalar":
                    self._emit(HashLength(target, source_register))
                else:
                    self._emit(HashItems(target, source_register, "pairs"))
                return target
            case HashDereferenceExpression():
                if context == "scalar":
                    return self._container(node, "count")
                source_register, target = self._container(node, "read"), self._temp()
                self._emit(HashItems(target, source_register, "pairs"))
                return target
            case HashSlice() | ArraySlice() | ReferencedArraySlice():
                return self._last_if_scalar(self._slice_of(node), context)
            case HashLiteral(items):
                values, target = self._flatten(items), self._temp()
                self._emit(MakeHash(target, values))
                return target
            case ArrayLiteral(items):
                values, target = self._flatten(items), self._temp()
                self._emit(MakeArray(target, values))
                return target
            case ArrayLastIndex() | ReferencedLastIndex():
                if isinstance(node, ArrayLastIndex):
                    source_register = self._variable(f"@{node.name}")
                else:
                    source_register = self._container(node, "touch")
                length = self._length_if_scalar(source_register, "scalar")
                one, target = self._constant(1), self._temp()
                self._emit(NumericBinary(target, length, "sub", one))
                return target
            case ListSliceExpression(source, indexes):
                values, index_register = (
                    self._flatten((part,)) for part in (source, indexes)
                )
                target = self._temp()
                self._emit(ListSlice(target, values, index_register))
                return self._last_if_scalar(target, context)
            case CaptureReference(group):
                target = self._temp()
                self._emit(LoadCapture(target, group))
                return target
            case SystemOsReference():
                target = self._temp()
                self._emit(LoadInput(target, "$^O"))
                return target
            case ContextReference(namespace, path):
                target = self._temp()
                if not path:
                    self._emit(LoadContextPath(target, namespace, ()))
                    return target
                segments = self._path_segments(path)
                self._emit(LoadContextPath(target, namespace, segments))
                return target
            case HashPathReference():
                return self._path_value(node)
            case ScalarReferenceExpression():
                return self._reference(node)
            case Computed(register):
                return register
            case ScalarDereferenceExpression(value):
                source_register = self._scalar(value)
                target = self._temp()
                self._emit(DereferenceScalar(target, source_register))
                return target
            case ArrayDereferenceExpression():
                if context == "scalar":
                    return self._container(node, "count")
                source_register, target = self._container(node, "read"), self._temp()
                self._emit(FlattenList(target, (source_register,)))
                return target
            case SelfReference() | TagReference() | TagInfoReference():
                name = _WHOLE_INPUTS[type(node)]
                if name in self._scope:
                    return self._variable(name)
                raise SafeExpressionCompileError(
                    "$self, $tag, and $tagInfo may only be passed to registered "
                    "functions or dereferenced."
                )
            case _:
                raise SafeExpressionCompileError(
                    f"Unsupported expression: {type(node).__name__}"
                )

    def _slice_of(
        self,
        node: HashSlice | ArraySlice | ReferencedArraySlice,
        *,
        creates: bool = False,
    ) -> RegisterName:
        """Return the elements of a slice. For a loop, Perl creates those that are missing."""
        use: ReferenceUse = "loop" if creates else "touch"
        target = self._temp()
        if isinstance(node, HashSlice):
            source = self._container(node.source, use)
            keys = self._flatten((node.keys,))
            self._emit(SliceHash(target, source, keys, creates=creates))
            return target
        if isinstance(node, ArraySlice):
            source = self._home(f"@{node.name}")
        else:
            source = self._container(node, use)
        indexes = self._flatten((node.indexes,))
        self._emit(ListSlice(target, source, indexes, creates))
        return target

    def _interpolate(self, parts: Sequence[AstNode]) -> RegisterName:
        segments: list[InterpolationSegment] = []
        for part in parts:
            if isinstance(part, StringLiteral):
                segments.append(InterpolationLiteral(part.value))
            elif isinstance(part, LIST_NODES):
                segments.append(InterpolationValue(self._join(" ", (part,))))
            else:
                segments.append(InterpolationValue(self._scalar(part)))
        target = self._temp()
        self._emit(InterpolateString(target, tuple(segments)))
        return target

    def _join(self, separator: str, nodes: Sequence[AstNode]) -> RegisterName:
        separator_register = self._constant(separator)
        values = self._flatten(nodes)
        target = self._temp()
        self._emit(JoinString(target, separator_register, values))
        return target

    def _operator(self, node: AstNode) -> RegisterName:
        match node:
            case NumericUnaryExpression("+", value):
                return self._scalar(value)
            case NumericUnaryExpression(symbol, value):
                register, target = self._scalar(value), self._temp()
                if symbol == "-":
                    self._emit(NumericUnary(target, "neg", register))
                else:
                    reused = self._reads_elsewhere(value)
                    self._emit(NumericUnary(target, "bit_not", register, reused))
                return target
            case TruthyNotExpression(value):
                register, target = self._scalar(value), self._temp()
                self._emit(TruthyNot(target, register))
                return target
            case LogicalXorExpression(left, right):
                negated = [
                    self._operator(TruthyNotExpression(x)) for x in (left, right)
                ]
                target = self._temp()
                self._emit(Compare(target, negated[0], "num_ne", negated[1]))
                return target
            case StringRepeatExpression(value, count):
                return self._binary("x", self._scalar(value), self._scalar(count))
            case StringConcatExpression(left, right):
                return self._binary(".", self._scalar(left), self._scalar(right))
            case BitwiseExpression(left, symbol, right):
                reused = self._reads_elsewhere(left, right)
                operands = self._scalar(left), self._scalar(right)
                target = self._temp()
                self._emit(
                    BitwiseBinary(
                        target,
                        operands[0],
                        _BITWISE_OPERATORS[symbol],
                        operands[1],
                        reused,
                    )
                )
                return target
            case NumericExpression(left, symbol, right) | ComparisonExpression(
                left, symbol, right
            ):
                return self._binary(symbol, self._scalar(left), self._scalar(right))
            case _:
                raise SafeExpressionCompileError("Unsupported operator.")

    def _reads_elsewhere(self, *operands: AstNode) -> bool:
        """Whether the program reads any operand variable outside these operands."""
        sources = [leaf for operand in operands for leaf in value_sources(operand)]
        here = Counter(filter(None, map(history_name, sources)))
        return any(self._uses.reads[name] > count for name, count in here.items())

    def _binary(
        self, symbol: str, left: RegisterName, right: RegisterName
    ) -> RegisterName:
        target = self._temp()
        if symbol == ".":
            self._emit(StringConcat(target, left, right))
        elif symbol == "x":
            self._emit(StringRepeat(target, left, right))
        elif symbol in _NUMERIC_OPERATORS:
            self._emit(NumericBinary(target, left, _NUMERIC_OPERATORS[symbol], right))
        elif symbol in _BITWISE_OPERATORS:
            # Compound assignment reads a variable that was certainly used before.
            operator = _BITWISE_OPERATORS[symbol]
            self._emit(BitwiseBinary(target, left, operator, right, True))
        elif symbol in _COMPARISON_OPERATORS:
            self._emit(Compare(target, left, _COMPARISON_OPERATORS[symbol], right))
        else:
            raise SafeExpressionCompileError(f"Unsupported operator: {symbol}")
        return target

    def _lazy_operator(self, node: AstNode, context: Context) -> RegisterName:
        if isinstance(node, TernaryExpression):
            condition = self._scalar(node.condition)
            with self._nested() as true_code:
                true_result = self._expression(node.true_expression, context)
            with self._nested() as false_code:
                false_result = self._expression(node.false_expression, context)
            target = self._temp()
            self._emit(
                LazyTernary(
                    target,
                    condition,
                    tuple(true_code),
                    true_result,
                    tuple(false_code),
                    false_result,
                )
            )
            return target
        assert isinstance(
            node, (TruthyAndExpression, TruthyOrExpression, DefinedOrExpression)
        )
        left = self._scalar(node.left)
        with self._nested() as right_code:
            right = self._expression(node.right, context)
        target = self._temp()
        code = tuple(right_code)
        if isinstance(node, TruthyAndExpression):
            self._emit(LazyTruthyAnd(target, left, code, right))
        elif isinstance(node, TruthyOrExpression):
            self._emit(LazyTruthyOr(target, left, code, right))
        else:
            self._emit(LazyDefinedOr(target, left, code, right))
        return target

    def _block_value(
        self, body: Block, context: Context, *, catches: bool
    ) -> RegisterName:
        if not catches:
            outer_scope = dict(self._scope)
            result = self._tail(body, context, returns_here=False)
            self._scope = outer_scope
            return result
        outer = self._loop_depth, self._returned, self._loop_result
        self._loop_depth, self._returned, self._loop_result = 0, context, None
        with self._nested() as code:
            result = self._tail(body, context, returns_here=True)
        self._loop_depth, self._returned, self._loop_result = outer
        target = self._temp()
        self._emit(EvalBlock(target, tuple(code), result))
        return target

    def _map_or_grep(
        self, node: MapExpression | GrepExpression, context: Context
    ) -> RegisterName:
        source_node, array = node.source, None
        if isinstance(source_node, (ArrayVariable, ArrayDereferenceExpression)):
            source = array = self._looped_array(source_node)
        elif "$_" in assigned_variables(node.expression) and refers_to_variables(
            source_node
        ):
            raise SafeExpressionCompileError(
                "map and grep may only modify $_ if it is an item of one array."
            )
        else:
            source = self._looped_items(source_node)
        is_map = isinstance(node, MapExpression)
        outer = self._loop_depth, self._loop_result
        self._loop_depth, self._loop_result = 0, None
        with self._nested() as code:
            item = self._declare_item("$_", source_node, is_known=array is not None)
            result = self._expression(node.expression, "list" if is_map else "scalar")
        self._loop_depth, self._loop_result = outer
        target = self._temp()
        instruction = MapList if is_map else GrepList
        self._emit(instruction(target, source, item, tuple(code), result, array))
        return self._length_if_scalar(target, context)

    def _sort_by_block(self, node: SortExpression, context: Context) -> RegisterName:
        if context == "scalar":
            raise SafeExpressionCompileError("sort needs list context.")
        operands = {"$a", "$b"}
        if operands & self._scope.keys():
            raise SafeExpressionCompileError("my $a or my $b hides those of sort.")
        if operands & assigned_variables(node.order) or any(
            isinstance(inner, (ReturnExpression, LoopControlExpression))
            for inner in walk(node.order)
        ):
            raise SafeExpressionCompileError("The block of sort may only compare.")
        source = self._flatten((node.source,))
        with self._nested() as code:
            left, right = self._declare("$a"), self._declare("$b")
            self._aliases |= {left, right}
            order = self._scalar(node.order)
        target = self._temp()
        self._emit(SortByBlock(target, source, left, right, tuple(code), order))
        return target

    # --- patterns -------------------------------------------------------------

    def _match(
        self, value: AstNode, regex: RegexLiteral, context: Context
    ) -> RegisterName:
        find_all = "g" in regex.flags
        if find_all and context == "result":
            raise SafeExpressionCompileError(
                "The result of m//g depends on the context: assign it to a list, or use "
                "scalar()."
            )
        is_list = context == "list"
        position = None
        if find_all and not (is_list and self._cannot_have_position(value)):
            position = self._position(value)
        source = self._scalar(value)
        pattern, flags, register = self._pattern(
            RegexLiteral(regex.pattern, regex.flags.replace("g", ""), regex.parts)
        )
        target = self._temp()
        if is_list:
            self._emit(
                RegexMatchList(
                    target, source, pattern, flags, find_all, register, position
                )
            )
        else:
            self._emit(RegexMatch(target, source, pattern, flags, register, position))
        return target

    def _pattern(self, regex: RegexLiteral) -> tuple[str, str, RegisterName | None]:
        """Return a translated pattern with its flags, or the register that has the pattern."""
        reject_empty_pattern(regex)
        if regex.parts:
            # what is around the variables has to be possible with a letter in their place
            texts = (
                p.value if isinstance(p, StringLiteral) else "x" for p in regex.parts
            )
            flags = translate_regex("".join(texts), regex.flags).flags
            return "", flags, self._interpolate(regex.parts)
        translated = translate_regex(regex.pattern, regex.flags)
        return translated.pattern, translated.flags, None

    def _cannot_have_position(self, node: AstNode) -> bool:
        """Whether nothing in the program can set ``pos`` of this value."""
        key = assignable_variable(node) or "@"
        return key[0] != "$" or self._scope.get(key) in self._aliases

    def _position(self, node: AstNode) -> PositionName:
        """Return the name under which the VM keeps ``pos`` of a scalar variable."""
        key = assignable_variable(node)
        if key is None or key[0] != "$":
            raise SafeExpressionCompileError(
                "pos, and m//g in scalar context, need a scalar variable."
            )
        if key == "$_":
            self._topic()  # refuses one that nothing sets
        register = self._scope.get(key, key)
        if register in self._aliases:
            raise SafeExpressionCompileError(
                f"pos of {key} would belong to an item of the array; copy it first."
            )
        return register

    def _forget_position(self, key: str) -> None:
        """A variable that gets a value has no position any more."""
        if key in self._uses.with_position:
            self._emit(StoreMatchPosition(self._scope.get(key, key)))

    def _substitute(self, node: SubstitutionExpression) -> RegisterName:
        place = self._fixed(node.target, assigned_variables(node.replacement))
        if node.return_copy:
            source = self._scalar(place)
        else:
            source = self._changing(place, always=True)
        pattern, flags, register = self._pattern(node.regex)
        with self._nested() as code:
            replacement = self._scalar(node.replacement)
        target, count = self._temp(), self._temp()
        self._emit(
            RegexSubstitute(
                target,
                count,
                source,
                pattern,
                tuple(code),
                replacement,
                flags,
                node.replace_all,
                register,
            )
        )
        if node.return_copy:
            return target
        with self._nested() as store_code:
            self._store(place, target)
        self._emit(Branch(count, tuple(store_code)))
        return count

    def _transliterate(self, node: TransliterationExpression) -> RegisterName:
        place = self._fixed(node.target, ())
        source = self._scalar(place)
        target, count = self._temp(), self._temp()
        self._emit(
            Transliterate(
                target,
                count,
                source,
                node.search,
                node.replacement,
                complement="c" in node.flags,
                delete="d" in node.flags,
                squeeze="s" in node.flags,
            )
        )
        if "r" in node.flags:
            text = self._temp()
            self._emit(InterpolateString(text, (InterpolationValue(target),)))
            return text
        if transliteration_modifies(node):
            self._store(place, target)
        return count

    # --- assignment -----------------------------------------------------------

    def _bare_declaration(self, node: MyDeclaration) -> RegisterName:
        register = self._constant(None)
        for target in node.targets:
            if isinstance(target, ScalarVariable):
                self._declare_scalar(f"${target.name}", register)
            elif isinstance(target, ArrayVariable):
                self._emit(LoadConst(self._declare(f"@{target.name}"), []))
            elif isinstance(target, HashVariable):
                self._emit(
                    MakeHash(self._declare(f"%{target.name}"), self._flatten(()))
                )
        return register

    def _assignment(self, node: Assignment, context: Context) -> RegisterName:
        target = node.target
        if node.operator:
            return self._compound_assignment(target, node.operator, node.value)
        items: Sequence[AstNode]
        match target:
            case ListExpression(items):
                is_list = True
            case MyDeclaration(items, is_list):
                is_list = is_list or not isinstance(items[0], ScalarVariable)
            case _:
                items = (target,)
                is_list = isinstance(target, _LIST_TARGETS)
        if not is_list:
            return self._store(target, self._scalar(node.value))
        if any(fills_own_source(item, node.value) for item in items):
            raise SafeExpressionCompileError(
                "A list cannot be assigned through an element that may be in the list."
            )
        values = self._flatten((node.value,))
        declares = isinstance(target, MyDeclaration)
        items = self._assign_list(items, values, declares=declares)
        if context == "void":
            return values
        if context == "scalar":
            return self._length_if_scalar(values, context)
        # in a list, the value is what the targets have now
        return self._flatten(items)

    def _assign_list(
        self, items: Sequence[AstNode], values: RegisterName, *, declares: bool
    ) -> Sequence[AstNode]:
        """Assign to each target, and return the targets with keys that are computed."""
        if not all(isinstance(item, _PLAIN_TARGETS) for item in items):
            # Perl finds all targets before it assigns to the first
            items = [
                self._located(item) if len(items) > 1 else self._fixed(item, ())
                for item in items
            ]
        first = 0
        for position, item in enumerate(items):
            if isinstance(item, UndefLiteral):
                continue
            if isinstance(item, _SLICES) and position != len(items) - 1:
                raise SafeExpressionCompileError(
                    "A slice can only be the last target of an assignment."
                )
            if isinstance(item, _LIST_TARGETS):
                rest = values
                if position > first:
                    rest = self._temp()
                    self._emit(ListTail(rest, values, position - first))
                self._assign_rest(item, rest, declares=declares)
                # nothing is left for the targets after it
                values, first = self._constant([]), position + 1
                continue
            value = self._temp()
            self._emit(LoadIndex(value, values, position - first))
            if declares and isinstance(item, ScalarVariable):
                self._declare_scalar(f"${item.name}", value)
            else:
                self._store(item, value)
        return items

    def _located(self, target: AstNode) -> AstNode:
        """Follow the references to a target now, as an earlier target may replace them."""
        match target:
            case ArrayDereferenceExpression():
                return ArrayDereferenceExpression(self._referred(target))
            case HashDereferenceExpression():
                return HashDereferenceExpression(self._referred(target))
            case HashSlice(HashDereferenceExpression() as source, keys):
                located = HashDereferenceExpression(self._referred(source))
                return HashSlice(located, Computed(self._flatten((keys,))))
            case ReferencedArraySlice(_, indexes):
                located_array = self._referred(target)
                return ReferencedArraySlice(
                    located_array, Computed(self._flatten((indexes,)))
                )
            case HashSlice(source, keys):
                return HashSlice(source, Computed(self._flatten((keys,))))
            case ArraySlice(name, indexes):
                return ArraySlice(name, Computed(self._flatten((indexes,))))
        container = holder(target)
        if isinstance(target, HashPathReference) and not isinstance(
            container, (HashVariable, type(None))
        ):
            reference = self._referred(container)
            target = HashPathReference(reference, target.path[-1:])
        target = self._fixed(target, _AllVariables())
        if isinstance(
            container, (ArrayVariable, ArrayDereferenceExpression)
        ) and not _is_from_start(target):
            self._element(target)  # fails now if there is no such place
        return target

    def _referred(self, node: AstNode) -> Computed:
        return Computed(self._container(node, "refer"))

    def _assign_rest(
        self, item: AstNode, values: RegisterName, *, declares: bool
    ) -> None:
        """Assign a list to an array, a hash or a slice."""
        match item:
            case ArrayVariable(name) if declares:
                self._emit(Move(self._declare(f"@{name}"), values))
            case HashVariable(name) if declares:
                self._emit(MakeHash(self._declare(f"%{name}"), values))
            case ArrayVariable() | ArrayDereferenceExpression():
                self._emit(ListAssign(self._container(item, "change"), values))
            case HashVariable() | HashDereferenceExpression():
                self._emit(HashAssign(self._container(item, "change"), values))
            case HashSlice(source, keys):
                container = self._container(source, "change")
                key_register = self._flatten((keys,))
                self._emit(StoreSlice(container, key_register, values))
            case ArraySlice(_, indexes) | ReferencedArraySlice(_, indexes):
                array: AstNode = item
                if isinstance(item, ArraySlice):
                    array = ArrayVariable(item.name)
                container = self._container(array, "change")
                key_register = self._flatten((indexes,))
                self._emit(StoreSlice(container, key_register, values))
            case _:
                raise SafeExpressionCompileError("Unsupported assignment to a list.")

    def _compound_assignment(
        self, target: AstNode, operator: str, value: AstNode
    ) -> RegisterName:
        if removes_from(value, holder(target)):
            raise SafeExpressionCompileError(
                "The value may take the element away to which it is assigned."
            )
        changed = assigned_variables(value)
        target = self._located(target) if changed else self._fixed(target, ())
        current = self._changing(target, always=operator in {"&&", "||", "//"})
        if operator not in {"||", "&&", "//"}:
            result = self._binary(operator, current, self._scalar(value))
            return self._store(target, result)
        condition = current
        if operator == "//":
            condition = self._temp()
            self._emit(UnaryScalarCall(condition, "defined", current))
        with self._nested() as code:
            self._store(target, self._scalar(value))
        if operator == "&&":
            self._emit(Branch(condition, tuple(code)))
        else:
            self._emit(Branch(condition, (), tuple(code)))
        return self._scalar(target)

    def _changing(self, target: AstNode, *, always: bool) -> RegisterName:
        """Read a target that is about to change. Perl creates the element first.

        For an array, that only shows if nothing is assigned in the end, or ``always``.
        """
        if isinstance(target, HashPathReference) or (always and holder(target)):
            return self._element(target)
        return self._scalar(target)

    def _element(self, node: AstNode) -> RegisterName:
        """Read an element, and create it if there is none."""
        register, segments, vivifies = self._place(node)
        target = self._temp()
        self._emit(LoadHashPath(target, register, segments, vivifies, creates=True))
        return target

    def _increment(self, node: IncrementExpression) -> RegisterName:
        target = self._fixed(node.target, ())
        current = self._scalar(target)
        old_value, new_value = self._temp(), self._temp()
        if node.operator == "+":
            self._emit(Increment(new_value, current))
        else:
            one = self._constant(1)
            self._emit(NumericBinary(new_value, current, "sub", one))
        if node.returns_old_value:
            # The old value is returned unchanged, except that undef++ is 0.
            with self._nested() as code:
                nothing = self._constant(0 if node.operator == "+" else None)
            self._emit(LazyDefinedOr(old_value, current, tuple(code), nothing))
        self._store(target, new_value)
        return old_value if node.returns_old_value else new_value

    def _store(self, target: AstNode, value: RegisterName) -> RegisterName:
        """Assign a scalar to an lvalue and return a register holding the new value."""
        match target:
            case ValReference(None):
                register = self._home("$val")
            case PrtReference(None):
                register = self._home("$prt")
            case ScalarVariable(name):
                register = self._home(f"${name}")
            case MyDeclaration((ScalarVariable(name),), False):
                return self._declare_scalar(f"${name}", value)
            case CurrentItemReference():
                register = self._topic()
            case Assignment(MyDeclaration((ScalarVariable() as declared,), False)):
                # (my $x = $y) =~ s/...//: the variable already has its value
                return self._store(declared, value)
            case Assignment(assigned):
                return self._store(assigned, value)
            case ValReference(index) if index is not None:
                return self._store_element("val", NumberLiteral(index), value)
            case PrtReference(index) if index is not None:
                return self._store_element("prt", NumberLiteral(index), value)
            case ElementReference(name, index_node):
                return self._store_element(name, index_node, value)
            case ContextReference(namespace, path):
                segments = self._path_segments(path)
                stored = self._temp()
                self._emit(StoreContextPath(stored, namespace, segments, value))
                return stored
            case HashPathReference():
                register, segments, vivifies = self._place(target)
                self._emit(StoreElement(register, segments, value, vivifies))
                return value
            case ScalarDereferenceExpression():
                self._emit(StoreCell(self._container(target, "change"), value))
                return value
            case ReferencedLastIndex():
                self._emit(ListResize(self._container(target, "change"), value))
                return self._scalar(target)
            case ArrayLastIndex(name):
                self._emit(ListResize(self._variable(f"@{name}"), value))
                return self._scalar(target)
            case FunctionCall("pos", (variable,)):
                position, text = self._position(variable), self._scalar(variable)
                self._emit(StoreMatchPosition(position, text, value))
                return self._scalar(target)
            case _:
                raise SafeExpressionCompileError(
                    f"Cannot assign to this expression: {type(target).__name__}"
                )
        if register in self._cells:
            self._emit(StoreCell(register, value))
            return value
        self._emit(Move(register, value))
        if register in self._items:
            self._emit(StoreItem(register))
        if value != register:  # Perl does nothing for $x = $x
            self._forget_position(assignable_variable(target) or "")
        return register

    def _store_element(
        self, name: str, index: AstNode, value: RegisterName
    ) -> RegisterName:
        self._refuse_arguments(name)
        array, index_register = self._home(f"@{name}"), self._scalar(index)
        self._emit(ListIndexSet(array, index_register, value))
        return value

    # --- function calls -------------------------------------------------------

    def _call(self, node: FunctionCall, context: Context) -> RegisterName:
        arity = BUILTIN_FUNCTIONS.get(node.name)
        if arity is None or (node.name == "warn" and self._hears_warnings):
            return self._external_call(node, context)
        if not arity.accepts(len(node.arguments)):
            raise SafeExpressionCompileError(
                f"{node.name} expects {arity} argument(s), got {len(node.arguments)}."
            )
        if node.name in _NUMERIC_FUNCTIONS:
            value, target = self._scalar(node.arguments[0]), self._temp()
            self._emit(UnaryNumericCall(target, _NUMERIC_FUNCTIONS[node.name], value))
            return target
        if node.name == "defined" and isinstance(node.arguments[0], LIST_NODES):
            raise SafeExpressionCompileError("defined needs a scalar.")
        if node.name in _SCALAR_FUNCTIONS:
            value, target = self._scalar(node.arguments[0]), self._temp()
            self._emit(UnaryScalarCall(target, _SCALAR_FUNCTIONS[node.name], value))
            return target
        if node.name in _BINARY_READS:
            return self._binary_read(_BINARY_READS[node.name], node.arguments)
        if node.name in BUILTIN_FUNCTIONS and node.name[0].isupper():
            return self._extension_call(node.name, node.arguments)
        if node.name in {"push", "pop", "shift", "splice", "unshift"}:
            return self._array_call(node.name, node.arguments, context)
        return self._string_or_list_call(node.name, node.arguments, context)

    def _string_or_list_call(
        self, name: str, arguments: Sequence[AstNode], context: Context
    ) -> RegisterName:
        match name:
            case "scalar":
                return self._scalar(arguments[0])
            case "undef":
                if arguments and isinstance(arguments[0], _LIST_TARGETS):
                    self._assign_rest(arguments[0], self._flatten(()), declares=False)
                elif arguments:
                    self._store(arguments[0], self._constant(None))
                return self._constant(None)
            case "exists":
                return self._exists(arguments[0])
            case "keys" | "values" | "each":
                return self._hash_call(name, arguments[0], context)
            case "pos":
                position, target = self._position(arguments[0]), self._temp()
                self._emit(LoadMatchPosition(target, position))
                return target
            case "delete":
                return self._delete(arguments[0], context)
            case "warn":
                return self._constant(True)
            case "die":
                message = self._join("", arguments)
                self._emit(Die(message))
                return message
            case "atan2":
                left, right = (self._scalar(argument) for argument in arguments)
                target = self._temp()
                self._emit(BinaryNumericCall(target, "atan2", left, right))
                return target
            case "join":
                separator = self._scalar(arguments[0])
                values, target = self._flatten(arguments[1:]), self._temp()
                self._emit(JoinString(target, separator, values))
                return target
            case "local":
                if not isinstance(arguments[0], CurrentItemReference):
                    raise SafeExpressionCompileError("local is only supported for $_.")
                # each program has a $_ of its own, so there is nothing to restore
                return self._store(arguments[0], self._constant(None))
            case "sort":
                if context == "scalar":
                    raise SafeExpressionCompileError("sort needs list context.")
                values, target = self._flatten(arguments), self._temp()
                self._emit(SortList(target, values))
                return target
            case "reverse":
                return self._reverse(arguments, context)
            case "split":
                return self._split(arguments, context)
            case "sprintf":
                return self._sprintf(arguments)
            case "substr":
                registers = [self._scalar(argument) for argument in arguments]
                length = registers[2] if len(registers) == 3 else None
                target = self._temp()
                self._emit(Substr(target, registers[0], registers[1], length))
                return target
            case "index" | "rindex":
                registers = [self._scalar(argument) for argument in arguments]
                start = registers[2] if len(registers) == 3 else None
                target = self._temp()
                self._emit(
                    StringIndex(
                        target, registers[0], registers[1], start, name == "rindex"
                    )
                )
                return target
            case "pack":
                template, _items = self._pack_template(arguments[0])
                template_register = None if template else self._scalar(arguments[0])
                values, target = self._flatten(arguments[1:]), self._temp()
                self._emit(PackBinary(target, template, (values,), template_register))
                return target
            case "unpack":
                return self._unpack(arguments, context)
            case _:
                raise SafeExpressionCompileError(f"Unsupported function: {name}")

    def _exists(self, element: AstNode) -> RegisterName:
        if not isinstance(element, HashPathReference) or isinstance(
            element.path[-1], IndexKey
        ):
            raise SafeExpressionCompileError(
                "exists is only supported for an element of a hash."
            )
        register, segments, vivifies = self._place(element)
        target = self._temp()
        self._emit(ElementExists(target, register, segments, vivifies))
        return target

    def _hash_call(self, name: str, source: AstNode, context: Context) -> RegisterName:
        """``keys``, ``values`` and ``each``."""
        if not isinstance(source, (HashVariable, HashDereferenceExpression)):
            raise SafeExpressionCompileError(f"{name} needs a hash.")
        register, target = self._container(source, "touch"), self._temp()
        if name == "each":
            self._emit(HashEach(target, register, key_only=context == "scalar"))
        elif context == "scalar":
            self._emit(HashLength(target, register, restarts=True))
        else:
            part: HashPart = "keys" if name == "keys" else "values"
            self._emit(HashItems(target, register, part))
        return target

    def _delete(self, field: AstNode, context: Context) -> RegisterName:
        """Remove a field of ``$self`` or of a hash, and return the value that it had."""
        match field:
            case HashPathReference(_, path) if not isinstance(path[-1], IndexKey):
                register, segments, vivifies = self._place(field)
                target = self._temp()
                self._emit(DeleteElement(target, register, segments, vivifies))
                return target
            case HashSlice(source, keys):
                register = self._container(source, "change")
                key_register, target = self._flatten((keys,)), self._temp()
                self._emit(SliceHash(target, register, key_register, deletes=True))
                return self._last_if_scalar(target, context)
            case ContextReference("$$self", path) if path:
                segments = self._path_segments(path)
                value, nothing, target = (self._temp() for _ in range(3))
                self._emit(LoadContextPath(value, "$$self", segments))
                self._emit(LoadConst(nothing, None))
                self._emit(
                    StoreContextPath(target, "$$self", segments, nothing, deletes=True)
                )
                return value
            case _:
                raise SafeExpressionCompileError(
                    "delete is only supported for elements of a hash and fields of $self."
                )

    def _reverse(self, arguments: Sequence[AstNode], context: Context) -> RegisterName:
        reverses_string = context == "scalar" or (
            context == "result" and not any(map(is_list_valued, arguments))
        )
        if reverses_string:
            text, target = self._join("", arguments), self._temp()
            self._emit(ReverseString(target, text))
            return target
        values, target = self._flatten(arguments), self._temp()
        self._emit(ReverseList(target, values))
        return target

    def _split(self, arguments: Sequence[AstNode], context: Context) -> RegisterName:
        regex = split_regex(arguments[0])
        value = self._scalar(arguments[1]) if len(arguments) > 1 else self._topic()
        limit = self._scalar(arguments[2]) if len(arguments) == 3 else None
        target = self._temp()
        self._emit(
            SplitString(
                target,
                None if regex is None else regex.pattern,
                value,
                limit,
                "" if regex is None else regex.flags,
            )
        )
        return self._length_if_scalar(target, context)

    def _sprintf(self, arguments: Sequence[AstNode]) -> RegisterName:
        template = static_string(arguments[0])
        template_register = None if template is not None else self._scalar(arguments[0])
        values, target = self._flatten(arguments[1:]), self._temp()
        self._emit(Sprintf(target, template or "", (values,), template_register))
        return target

    def _pack_template(self, node: AstNode) -> tuple[str, tuple[TemplatePart, ...]]:
        """Return a constant template, or nothing if it is known only at run time."""
        template = static_string(node)
        if template is None:
            return "", ()
        try:
            return template, parse_pack_template(template)
        except ValueError as error:
            raise SafeExpressionCompileError(str(error)) from error

    def _unpack(self, arguments: Sequence[AstNode], context: Context) -> RegisterName:
        template, items = self._pack_template(arguments[0])
        if any(code in "UW" for code in template_codes(items)):
            raise SafeExpressionCompileError("unpack does not support U or W.")
        template_register = None if template else self._scalar(arguments[0])
        value, unpacked = self._scalar(arguments[1]), self._temp()
        self._emit(UnpackBinary(unpacked, template, value, template_register))
        if context != "scalar" and not produces_single_value(items):
            return unpacked
        target = self._temp()
        self._emit(LoadIndex(target, unpacked, 0))
        return target

    def _array_call(
        self, name: str, arguments: Sequence[AstNode], context: Context
    ) -> RegisterName:
        source = arguments[0]
        if not isinstance(source, (ArrayVariable, ArrayDereferenceExpression)):
            raise SafeExpressionCompileError(f"{name} needs an array.")
        array = self._container(source, "change")
        if name == "push":
            values, target = self._flatten(arguments[1:]), self._temp()
            self._emit(ListPush(target, array, (values,)))
            return target
        if name == "unshift":
            values = self._flatten((*arguments[1:], Computed(array)))
            self._emit(ListAssign(array, values))
            return self._length_if_scalar(array, "scalar")
        if name == "splice":
            start = self._scalar(arguments[1])
            length = self._scalar(arguments[2]) if len(arguments) == 3 else None
            target = self._temp()
            self._emit(SpliceList(target, array, start, length))
            return self._last_if_scalar(target, context)
        target = self._temp()
        self._emit(ListRemove(target, array, "first" if name == "shift" else "last"))
        return target

    def _binary_read(
        self, kind: BinaryReadKind, arguments: Sequence[AstNode]
    ) -> RegisterName:
        value, offset = (self._scalar(argument) for argument in arguments)
        byte_order = None if kind == "uint8" else self._variable("$byte_order")
        target = self._temp()
        self._emit(ReadBinaryValue(target, value, offset, kind, byte_order))
        return target

    def _set_byte_order(self, name: AstNode) -> RegisterName:
        """Change the order if the name is one of Big..., MM, Little... or II, or return 0."""
        register, wanted = self._variable("$byte_order"), ScalarVariable("_wanted")
        # held by a name that no program can use
        self._scope["$_wanted"] = self._scalar(name)

        def is_one(short: str, long: str) -> AstNode:
            # not a match, because that would change $1
            size = NumberLiteral(len(long))
            start = FunctionCall("substr", (wanted, NumberLiteral(0), size))
            return TruthyOrExpression(
                ComparisonExpression(wanted, "eq", StringLiteral(short)),
                ComparisonExpression(
                    FunctionCall("lc", (start,)), "eq", StringLiteral(long)
                ),
            )

        is_big, is_little = is_one("MM", "big"), is_one("II", "little")
        current = ScalarVariable("byte_order")
        chosen = TernaryExpression(is_little, StringLiteral("II"), current)
        chosen = TernaryExpression(is_big, StringLiteral("MM"), chosen)
        self._emit(Move(register, self._expression(chosen, "scalar")))
        known = TernaryExpression(
            TruthyOrExpression(is_big, is_little), NumberLiteral(1), NumberLiteral(0)
        )
        return self._expression(known, "scalar")

    def _extension_call(self, name: str, arguments: Sequence[AstNode]) -> RegisterName:
        match name:
            case "IsFloat":
                return self._is_float(arguments[0])
            case "ToFloat":
                registers = [self._to_float(argument) for argument in arguments]
                return registers[-1]
            case "GetByteOrder":
                return self._variable("$byte_order")
            case "SetByteOrder":
                return self._set_byte_order(arguments[0])
            case "ToggleByteOrder":
                register = self._variable("$byte_order")
                toggled = self._expression(
                    TernaryExpression(
                        ComparisonExpression(
                            ScalarVariable("byte_order"), "eq", StringLiteral("II")
                        ),
                        StringLiteral("MM"),
                        StringLiteral("II"),
                    ),
                    "scalar",
                )
                self._emit(Move(register, toggled))
                return register
            case "Set16s":
                value = self._scalar(arguments[0])
                byte_order, target = self._variable("$byte_order"), self._temp()
                self._emit(PackBinaryValue(target, value, "int16", byte_order))
                return target
            case _:
                raise SafeExpressionCompileError(f"Unsupported function: {name}")

    def _is_float(self, argument: AstNode) -> RegisterName:
        """``IsFloat`` also rewrites a decimal comma in the variable it is given."""
        value, target = self._scalar(argument), self._temp()
        self._emit(UnaryScalarCall(target, "is_float", value))
        if assignable_variable(argument) is not None:
            with self._nested() as code:
                normalized = self._temp()
                self._emit(UnaryScalarCall(normalized, "decimal_point", value))
                self._store(argument, normalized)
            self._emit(Branch(target, tuple(code)))
        return target

    def _to_float(self, argument: AstNode) -> RegisterName:
        """``ToFloat`` converts its arguments in place and returns the last one."""
        if isinstance(argument, ArrayVariable):
            array = self._home(f"@{argument.name}")
            values = self._flatten((argument,))
            item, converted, target = (self._temp() for _ in range(3))
            conversion = UnaryScalarCall(converted, "to_float", item)
            self._emit(MapList(target, values, item, (conversion,), converted))
            self._emit(ListAssign(array, target))
            last = self._temp()
            self._emit(LoadIndex(last, array, -1))
            return last
        value, target = self._scalar(argument), self._temp()
        self._emit(UnaryScalarCall(target, "to_float", value))
        if assignable_variable(argument) is not None:
            was_defined = self._temp()
            self._emit(UnaryScalarCall(was_defined, "defined", value))
            with self._nested() as code:
                self._store(argument, target)
            self._emit(Branch(was_defined, tuple(code)))
        return target

    @property
    def _hears_warnings(self) -> bool:
        """Whether the host registered a function for the messages of ``warn``."""
        return self._registry.signature_or_none("warn") is not None

    def _external_call(self, node: FunctionCall, context: Context) -> RegisterName:
        signature = self._registry.signature_or_none(node.name)
        if signature is None:
            raise SafeExpressionCompileError(
                f"Unsupported function: {node.name} (not built in, not registered)"
            )
        arguments = tuple(self._external_argument(item) for item in node.arguments)
        _check_external_arity(signature, arguments)
        arguments += tuple(
            ExternalScalarArgument(self._implicit_input(name))
            for name in signature.implicit_inputs
        )
        target = self._temp()
        self._emit(ExternalFunctionCall(target, signature.vm_function, arguments))
        if signature.kind == "list":
            return self._last_if_scalar(target, context)
        return target

    def _implicit_input(self, name: str) -> RegisterName:
        if name in self._inputs:
            return self._variable(name)
        target = self._temp()
        self._emit(LoadInput(target, name))
        return target

    def _external_argument(self, node: AstNode) -> ExternalCallArgument:
        input_name = _WHOLE_INPUTS.get(type(node))
        if input_name is not None and input_name not in self._scope:
            target = self._temp()
            self._emit(LoadInput(target, input_name))
            return ExternalScalarArgument(target)
        if is_list_valued(node) or self._calls_list_function(node):
            return ExternalVariadicArgument(self._flatten((node,)))
        return ExternalScalarArgument(self._scalar(node))

    def _calls_list_function(self, node: AstNode) -> bool:
        if not isinstance(node, FunctionCall):
            return False
        signature = self._registry.signature_or_none(node.name)
        return signature is not None and signature.kind == "list"


def _is_from_start(element: AstNode) -> bool:
    """Whether the index of an element is a number from 0 on."""
    match element:
        case (
            ElementReference(_, NumberLiteral(index))
            | ValReference(index)
            | PrtReference(index)
            | HashPathReference(_, (*_, IndexKey(NumberLiteral(index))))
        ):
            return index is not None and index >= 0
        case _:
            return False


def _single_variable(source: AstNode) -> str | None:
    """Return the variable that ``for ($x)`` or ``for (my $x = ...)`` goes over."""
    if isinstance(source, Assignment) and not source.operator:
        source = source.target
        if isinstance(source, MyDeclaration) and not source.is_list:
            source = source.targets[0]
    name = assignable_variable(source)
    return name if name is not None and name[0] == "$" else None


def _loop_condition(condition: AstNode) -> AstNode:
    """Perl tests whether there is a key, not whether the key is true."""
    match condition:
        case Assignment(ListExpression() | MyDeclaration(_, True), _, _):
            return condition
        case Assignment(_, "", FunctionCall("each")):
            return FunctionCall("defined", (condition,))
        case FunctionCall("each"):
            raise SafeExpressionCompileError(
                "each as a condition needs a variable for the key."
            )
        case _:
            return condition


def _check_external_arity(
    signature: ExternalFunctionSignature, arguments: Sequence[ExternalCallArgument]
) -> None:
    """Check what is knowable now; the VM re-checks once lists are expanded."""
    fixed = sum(isinstance(item, ExternalScalarArgument) for item in arguments)
    is_open_ended = fixed != len(arguments)
    if fixed > signature.maximum_arguments or (
        not is_open_ended and fixed < signature.minimum_arguments
    ):
        raise SafeExpressionCompileError(
            f"{signature.perl_name} expects {signature.minimum_arguments} to "
            f"{signature.maximum_arguments} argument(s), got {len(arguments)}."
        )
