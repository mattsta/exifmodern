"""Build the typed AST from Lark reductions.

The transformer runs while the parser reduces, so no intermediate parse tree is built and
deeply nested input cannot exhaust the Python stack here.
"""

from __future__ import annotations

import re

from lark import Token, Transformer, v_args

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.ast import (
    ArrayDereferenceExpression,
    ArrayLastIndex,
    ArrayLiteral,
    ArraySlice,
    ArrayVariable,
    Assignment,
    AstNode,
    BitwiseExpression,
    BitwiseSymbol,
    Block,
    CaptureReference,
    ComparisonExpression,
    ComparisonSymbol,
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
    NumericSymbol,
    NumericUnaryExpression,
    NumericUnarySymbol,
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
    ValInterpolatedString,
    ValReference,
    WhileStatement,
)
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.errors import SafeExpressionCompileError
from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.literals import (
    decode_escape,
    interpolated_parts,
    number_literal,
    pattern_parts,
    single_quoted_text,
    split_quote_like,
    unescape_delimiter,
)

type Path = tuple[AstNode, ...]
type DeclarationTarget = ScalarVariable | ArrayVariable | HashVariable | UndefLiteral

_NUMERIC_SYMBOLS: dict[str, NumericSymbol] = {
    "+": "+",
    "-": "-",
    "*": "*",
    "/": "/",
    "%": "%",
}
_UNARY_SYMBOLS: dict[str, NumericUnarySymbol] = {"-": "-", "+": "+", "~": "~"}
_BITWISE_SYMBOLS: dict[str, BitwiseSymbol] = {
    "&": "&",
    "|": "|",
    "^": "^",
    "<<": "<<",
    ">>": ">>",
}
_COMPARISON_SYMBOLS: dict[str, ComparisonSymbol] = {
    "==": "==",
    "!=": "!=",
    "<=>": "<=>",
    "<": "<",
    "<=": "<=",
    ">": ">",
    ">=": ">=",
    "eq": "eq",
    "ne": "ne",
    "cmp": "cmp",
    "lt": "lt",
    "le": "le",
    "gt": "gt",
    "ge": "ge",
}
_SPECIAL_SCALARS: dict[str, AstNode] = {
    "val": ValReference(None),
    "prt": PrtReference(None),
    "self": SelfReference(),
    "tag": TagReference(),
    "tagInfo": TagInfoReference(),
}


def _parse(source: str) -> AstNode:
    from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.facade import parse_safe_expression

    return parse_safe_expression(source)


def _interpolated(body: str) -> AstNode:
    parts = interpolated_parts(body, _parse)
    if not parts:
        return StringLiteral("")
    if len(parts) == 1 and isinstance(parts[0], StringLiteral):
        return parts[0]
    return ValInterpolatedString(parts)


# without an array, these two work on the arguments of the subroutine
_TAKE_ARGUMENTS = frozenset({"shift", "pop"})


def _items(node: AstNode | None) -> tuple[AstNode, ...]:
    if node is None:
        return ()
    return node.items if isinstance(node, ListExpression) else (node,)


def _call_name(token: Token) -> str:
    return str(token)[:-1].rstrip()


def _dereference_source(name: str) -> AstNode:
    return ValReference(None) if name == "val" else ScalarVariable(name)


def _one_key(key: AstNode) -> AstNode:
    if isinstance(key, ListExpression):
        raise SafeExpressionCompileError(
            "Several keys in one pair of braces are not supported."
        )
    return key


@v_args(inline=True)
class SafeExpressionAstTransformer(Transformer[Token, AstNode]):
    # --- programs and statements ---------------------------------------------

    def start(self, body: Block) -> AstNode:
        if not body.statements:
            raise SafeExpressionCompileError("The expression is empty.")
        if len(body.statements) == 1:
            return body.statements[0]
        return StatementProgram(body.statements[:-1], body.statements[-1])

    def body(self, *statements: AstNode | None) -> Block:
        return Block(tuple(item for item in statements if item is not None))

    def block(self, body: Block) -> Block:
        return body

    def value_block(self, body: Block) -> Block:
        return body

    def bare_block(self, body: Block) -> AstNode:
        return body

    def require_module(self, _keyword: Token, module: Token) -> AstNode:
        return RequiredModule(str(module))

    def if_modifier(self, body: AstNode, _if: Token, condition: AstNode) -> AstNode:
        return IfStatement(condition, Block((body,)))

    def unless_modifier(
        self, body: AstNode, _unless: Token, condition: AstNode
    ) -> AstNode:
        return IfStatement(TruthyNotExpression(condition), Block((body,)))

    def while_modifier(self, body: AstNode, _w: Token, condition: AstNode) -> AstNode:
        self._reject_do_while(body)
        return WhileStatement(condition, Block((body,)))

    def until_modifier(self, body: AstNode, _u: Token, condition: AstNode) -> AstNode:
        self._reject_do_while(body)
        return WhileStatement(
            TruthyNotExpression(condition), Block((body,)), is_until=True
        )

    def _reject_do_while(self, body: AstNode) -> None:
        if isinstance(body, EvalExpression) and not body.catches:
            raise SafeExpressionCompileError("do { } while loops are not supported.")

    def foreach_modifier(self, body: AstNode, _f: Token, source: AstNode) -> AstNode:
        return ForeachStatement(None, source, Block((body,)))

    def if_block(
        self,
        _if: Token,
        condition: AstNode,
        body: Block,
        otherwise: AstNode | None = None,
    ) -> AstNode:
        return IfStatement(condition, body, otherwise)

    def unless_block(
        self,
        _unless: Token,
        condition: AstNode,
        body: Block,
        otherwise: AstNode | None = None,
    ) -> AstNode:
        return IfStatement(TruthyNotExpression(condition), body, otherwise)

    def else_block(self, _else: Token, body: Block) -> AstNode:
        return body

    def while_block(self, _while: Token, condition: AstNode, body: Block) -> AstNode:
        return WhileStatement(condition, body)

    def for_block(
        self,
        _for: Token,
        start: AstNode | None,
        condition: AstNode | None,
        step: AstNode | None,
        body: Block,
    ) -> AstNode:
        loop = WhileStatement(condition or NumberLiteral(1), body, step)
        return loop if start is None else Block((start, loop))

    def until_block(self, _until: Token, condition: AstNode, body: Block) -> AstNode:
        return WhileStatement(TruthyNotExpression(condition), body, is_until=True)

    def foreach_block(self, _foreach: Token, source: AstNode, body: Block) -> AstNode:
        return ForeachStatement(None, source, body)

    def foreach_variable_block(
        self,
        _foreach: Token,
        _my: Token | None,
        variable: Token,
        source: AstNode,
        body: Block,
    ) -> AstNode:
        return ForeachStatement(str(variable)[1:], source, body)

    def return_expression(self, _return: Token, value: AstNode | None) -> AstNode:
        return ReturnExpression(value)

    def loop_control(self, keyword: Token) -> AstNode:
        return LoopControlExpression("next" if keyword == "next" else "last")

    # --- lists and assignment -------------------------------------------------

    def single_item(self, item: AstNode, _comma: Token) -> AstNode:
        return item

    def list_items(self, first: AstNode, _comma: Token, second: AstNode) -> AstNode:
        return ListExpression((first, second))

    def list_items_more(
        self, items: ListExpression, _comma: Token, item: AstNode
    ) -> AstNode:
        return ListExpression((*items.items, item))

    def list_expression(
        self, items: ListExpression, _comma: Token | None = None
    ) -> AstNode:
        return items

    def empty_list(self) -> AstNode:
        return ListExpression((), parenthesized=True)

    def parenthesized(self, value: AstNode) -> AstNode:
        if isinstance(value, ListExpression):
            return ListExpression(value.items, parenthesized=True)
        return value

    def list_slice(self, source: AstNode, indexes: AstNode) -> AstNode:
        return ListSliceExpression(source, indexes)

    def assignment(self, target: AstNode, operator: Token, value: AstNode) -> AstNode:
        return Assignment(target, str(operator)[:-1], value)

    def list_assignment(
        self, target: AstNode, operator: Token, value: AstNode
    ) -> AstNode:
        """``($x) = ...`` assigns the first item of a list, even with one target."""
        if operator == "=" and not isinstance(target, ListExpression):
            target = ListExpression((target,), parenthesized=True)
        return self.assignment(target, operator, value)

    def my_variable(self, _my: Token, name: Token) -> AstNode:
        return MyDeclaration((self.my_target(name),), is_list=False)

    def my_target(self, name: Token) -> DeclarationTarget:
        text = str(name)
        if text == "undef":
            return UndefLiteral()
        match text[0]:
            case "@":
                return ArrayVariable(text[1:])
            case "%":
                return HashVariable(text[1:])
            case _:
                return ScalarVariable(text[1:])

    def my_list(
        self, _my: Token, *targets: DeclarationTarget | Token | None
    ) -> AstNode:
        kept = tuple(
            target
            for target in targets
            if isinstance(
                target, (ScalarVariable, ArrayVariable, HashVariable, UndefLiteral)
            )
        )
        return MyDeclaration(kept, is_list=True)

    # --- operators ------------------------------------------------------------

    def ternary(self, condition: AstNode, yes: AstNode, no: AstNode) -> AstNode:
        return TernaryExpression(condition, yes, no)

    def range_expression(self, start: AstNode, _op: Token, stop: AstNode) -> AstNode:
        return RangeExpression(start, stop)

    def low_or(self, left: AstNode, operator: Token, right: AstNode) -> AstNode:
        if operator == "xor":
            return LogicalXorExpression(left, right)
        return TruthyOrExpression(left, right)

    def logical(self, left: AstNode, operator: Token, right: AstNode) -> AstNode:
        if operator == "//":
            return DefinedOrExpression(left, right)
        if operator == "||":
            return TruthyOrExpression(left, right)
        return TruthyAndExpression(left, right)

    def low_not(self, _not: Token, value: AstNode) -> AstNode:
        return TruthyNotExpression(value)

    def not_call(self, _not: Token, value: AstNode) -> AstNode:
        return TruthyNotExpression(value)

    def bitwise(self, left: AstNode, operator: Token, right: AstNode) -> AstNode:
        return BitwiseExpression(left, _BITWISE_SYMBOLS[operator], right)

    def comparison(self, left: AstNode, operator: Token, right: AstNode) -> AstNode:
        return ComparisonExpression(left, _COMPARISON_SYMBOLS[operator], right)

    def additive(self, left: AstNode, operator: Token, right: AstNode) -> AstNode:
        if operator == ".":
            return StringConcatExpression(left, right)
        return NumericExpression(left, _NUMERIC_SYMBOLS[operator], right)

    def multiplicative(self, left: AstNode, operator: Token, right: AstNode) -> AstNode:
        return NumericExpression(left, _NUMERIC_SYMBOLS[operator], right)

    def repeat(self, value: AstNode, _operator: Token, count: AstNode) -> AstNode:
        return StringRepeatExpression(value, count, isinstance(value, ListLiteral))

    def list_repeat(self, value: AstNode, _operator: Token, count: AstNode) -> AstNode:
        return StringRepeatExpression(value, count, parenthesized=True)

    def power(self, left: AstNode, _operator: Token, right: AstNode) -> AstNode:
        return NumericExpression(left, "**", right)

    def postfix_increment(self, target: AstNode, operator: Token) -> AstNode:
        return IncrementExpression(target, "+" if operator == "++" else "-", True)

    def prefix_increment(self, operator: Token, target: AstNode) -> AstNode:
        return IncrementExpression(target, "+" if operator == "++" else "-", False)

    def unary(self, operator: Token, value: AstNode) -> AstNode:
        if operator == "!":
            return TruthyNotExpression(value)
        if operator == "\\":
            return ScalarReferenceExpression(value)
        if operator == "-" and isinstance(value, NumberLiteral) and value.value != 0:
            return NumberLiteral(-value.value)
        return NumericUnaryExpression(_UNARY_SYMBOLS[operator], value)

    # --- patterns -------------------------------------------------------------

    def bind(self, value: AstNode, operator: Token, pattern: Token) -> AstNode:
        bound = self._bound_pattern(value, pattern)
        return TruthyNotExpression(bound) if operator == "!~" else bound

    def topic_pattern(self, pattern: Token) -> AstNode:
        if pattern.type in {"REGEX", "MATCH"}:
            return self._regex(pattern)
        return self._bound_pattern(CurrentItemReference(), pattern)

    def _regex(self, pattern: Token) -> RegexLiteral:
        quoted = split_quote_like(str(pattern), int(pattern.type == "MATCH"), 1)
        body = unescape_delimiter(quoted.bodies[0], quoted.delimiter)
        return RegexLiteral(body, quoted.flags, pattern_parts(body, _parse))

    def _bound_pattern(self, target: AstNode, pattern: Token) -> AstNode:
        if pattern.type == "SUBSTITUTE":
            return self._substitution(target, pattern)
        if pattern.type == "TRANSLITERATE":
            return self._transliteration(target, pattern)
        return RegexMatchExpression(target, self._regex(pattern))

    def _substitution(self, target: AstNode, pattern: Token) -> AstNode:
        quoted = split_quote_like(str(pattern), 1, 2)
        search, replacement = quoted.bodies
        search = unescape_delimiter(search, quoted.delimiter)
        flags = quoted.flags
        if flags.count("e") > 1:
            raise SafeExpressionCompileError("s///ee is not supported.")
        return SubstitutionExpression(
            target=target,
            regex=RegexLiteral(
                search,
                "".join(flag for flag in flags if flag not in "ger"),
                pattern_parts(search, _parse),
            ),
            replacement=(
                _parse(replacement) if "e" in flags else _interpolated(replacement)
            ),
            replace_all="g" in flags,
            return_copy="r" in flags,
        )

    def _transliteration(self, target: AstNode, pattern: Token) -> AstNode:
        text = str(pattern)
        quoted = split_quote_like(text, 2 if text.startswith("tr") else 1, 2)
        if set(quoted.flags) - set("cdsr"):
            raise SafeExpressionCompileError(f"Unsupported tr flags: {quoted.flags}")
        search, replacement = (_transliteration_set(body) for body in quoted.bodies)
        return TransliterationExpression(target, search, replacement, quoted.flags)

    # --- literals -------------------------------------------------------------

    def number(self, text: Token) -> AstNode:
        return NumberLiteral(number_literal(str(text)))

    def double_string(self, text: Token) -> AstNode:
        return _interpolated(str(text)[1:-1])

    def single_string(self, text: Token) -> AstNode:
        return StringLiteral(single_quoted_text(str(text)[1:-1]))

    def qq_string(self, text: Token) -> AstNode:
        return _interpolated(split_quote_like(str(text), 2, 1).bodies[0])

    def q_string(self, text: Token) -> AstNode:
        quoted = split_quote_like(str(text), 1, 1)
        return StringLiteral(single_quoted_text(quoted.bodies[0], quoted.delimiter))

    def qw_list(self, text: Token) -> AstNode:
        return ListLiteral(tuple(split_quote_like(str(text), 2, 1).bodies[0].split()))

    def undef(self, _token: Token) -> AstNode:
        return UndefLiteral()

    # --- variables ------------------------------------------------------------

    def undef_variable(self, _undef: Token, name: Token) -> AstNode:
        return Assignment(self.scalar_variable(name), "", UndefLiteral())

    def undef_element(self, _undef: Token, name: Token, path: Path) -> AstNode:
        return Assignment(self.hash_element(name, path), "", UndefLiteral())

    def undef_referenced(self, _undef: Token, name: Token, path: Path) -> AstNode:
        return Assignment(self.deref_variable(name, path), "", UndefLiteral())

    def undef_container(self, _undef: Token, container: AstNode) -> AstNode:
        return FunctionCall("undef", (container,))

    def topic(self, _token: Token) -> AstNode:
        return CurrentItemReference()

    def capture(self, token: Token) -> AstNode:
        text = re.sub(r"[${}\s]", "", token)
        return CaptureReference(0 if text == "&" else int(text))

    def os_name(self, _token: Token) -> AstNode:
        return SystemOsReference()

    def scalar_variable(self, token: Token) -> AstNode:
        name = str(token)[1:]
        return _SPECIAL_SCALARS.get(name) or ScalarVariable(name)

    def array_variable(self, token: Token) -> AstNode:
        return ArrayVariable(str(token)[1:])

    def array_last(self, token: Token) -> AstNode:
        return ArrayLastIndex(str(token)[2:])

    def referenced_last(self, token: Token) -> AstNode:
        return ReferencedLastIndex(_dereference_source(str(token)[3:]))

    def braced_referenced_last(self, reference: AstNode) -> AstNode:
        return ReferencedLastIndex(reference)

    def element(self, token: Token, index: AstNode) -> AstNode:
        name = str(token)[1:]
        if isinstance(index, NumberLiteral) and isinstance(index.value, int):
            if name == "val":
                return ValReference(index.value)
            if name == "prt":
                return PrtReference(index.value)
        return ElementReference(name, index)

    def element_path(
        self, token: Token, index: AstNode, *rest: Token | Path
    ) -> AstNode:
        path = next(key for key in rest if not isinstance(key, Token))
        return HashPathReference(self.element(token, index), path)

    def hash_element(self, token: Token, path: Path) -> AstNode:
        return HashPathReference(HashVariable(str(token)[1:]), path)

    def hash_variable(self, token: Token) -> AstNode:
        return HashVariable(str(token)[1:])

    def hash_deref(self, token: Token) -> AstNode:
        return HashDereferenceExpression(_dereference_source(str(token)[2:]))

    def braced_hash_deref(self, _open: Token, reference: AstNode) -> AstNode:
        return HashDereferenceExpression(reference)

    def slice_keys(self, keys: AstNode) -> AstNode:
        return keys

    def hash_slice(self, token: Token, keys: AstNode) -> AstNode:
        return HashSlice(HashVariable(str(token)[1:]), keys)

    def referenced_hash_slice(self, token: Token, keys: AstNode) -> AstNode:
        return self.braced_hash_slice(_dereference_source(str(token)[2:]), keys)

    def braced_hash_slice(self, reference: AstNode, keys: AstNode) -> AstNode:
        return HashSlice(HashDereferenceExpression(reference), keys)

    def static_hash_path(self, token: Token) -> Path:
        return (self.static_key(token),)

    def dynamic_hash_path(self, key: AstNode) -> Path:
        return (_one_key(key),)

    def hash_path_more(self, path: Path, *rest: AstNode | Token) -> Path:
        return (*path, *(key for key in rest if not isinstance(key, Token)))

    def hash_literal(self, _open: Token, items: AstNode | None) -> AstNode:
        return HashLiteral(_items(items))

    def hash_literal_path(
        self, _open: Token, items: AstNode | None, _arrow: Token, path: Path
    ) -> AstNode:
        return HashPathReference(HashLiteral(_items(items)), path)

    def array_literal(self, items: AstNode | None) -> AstNode:
        return ArrayLiteral(_items(items))

    def fat_key(self, token: Token) -> AstNode:
        return StringLiteral(str(token))

    def array_slice(self, token: Token, indexes: AstNode) -> AstNode:
        return ArraySlice(str(token)[1:], indexes)

    def referenced_slice(self, token: Token, indexes: AstNode) -> AstNode:
        return ReferencedArraySlice(_dereference_source(str(token)[2:]), indexes)

    def braced_referenced_slice(self, reference: AstNode, indexes: AstNode) -> AstNode:
        return ReferencedArraySlice(reference, indexes)

    def package_variable(self, token: Token, path: Path | None) -> AstNode:
        return ContextReference(str(token), path or ())

    def deref_variable(self, token: Token, path: Path | None) -> AstNode:
        name = str(token)[2:]
        if path is None:
            return ScalarDereferenceExpression(_dereference_source(name))
        return self._path_reference(name, path)

    def arrow_path(self, token: Token, _arrow: Token, path: Path) -> AstNode:
        return self._path_reference(str(token)[1:], path)

    def _path_reference(self, name: str, path: Path) -> AstNode:
        if name == "self":
            return ContextReference("$$self", path)
        return HashPathReference(_dereference_source(name), path)

    def array_deref(self, token: Token) -> AstNode:
        return ArrayDereferenceExpression(_dereference_source(str(token)[2:]))

    def braced_deref(self, value: AstNode, path: Path | None) -> AstNode:
        if isinstance(value, ContextReference) and value.path and path is not None:
            return ContextReference(value.namespace, value.path + path)
        if path is not None:
            return HashPathReference(value, path)
        return ScalarDereferenceExpression(value)

    def braced_array_deref(self, value: AstNode) -> AstNode:
        return ArrayDereferenceExpression(value)

    def static_key(self, token: Token) -> AstNode:
        return StringLiteral(str(token)[1:-1].strip())

    def dynamic_key(self, key: AstNode) -> AstNode:
        return _one_key(key)

    def index_key(self, index: AstNode) -> AstNode:
        return IndexKey(index)

    def path(self, *children: AstNode | Token | Path) -> Path:
        keys: list[AstNode] = []
        for child in children:
            if isinstance(child, tuple):
                keys.extend(child)
            elif not isinstance(child, Token):
                keys.append(child)
        return tuple(keys)

    # --- calls ----------------------------------------------------------------

    def call(self, name: Token, arguments: AstNode | None) -> AstNode:
        items = _items(arguments)
        if not items and _call_name(name) in _TAKE_ARGUMENTS:
            items = (ArrayVariable("_"),)
        return FunctionCall(_call_name(name), items)

    def method_call(
        self, receiver: Token, _arrow: Token, name: Token, arguments: AstNode | None
    ) -> AstNode:
        if receiver != "$self":
            raise SafeExpressionCompileError(
                f"Method calls are only supported on $self, not {receiver}."
            )
        return FunctionCall(_call_name(name), _items(arguments))

    def unary_call(self, name: Token, argument: AstNode | None = None) -> AstNode:
        if argument is None:
            is_for_arguments = str(name) in _TAKE_ARGUMENTS
            argument = (
                ArrayVariable("_") if is_for_arguments else CurrentItemReference()
            )
        return FunctionCall(str(name), (argument,))

    def list_operator(self, name: Token, arguments: AstNode | None = None) -> AstNode:
        return FunctionCall(str(name), _items(arguments))

    def sort_block(self, _keyword: Token, order: Block, source: AstNode) -> AstNode:
        return SortExpression(_first_as_hash(order), source)

    def map_block(self, keyword: Token, body: Block, source: AstNode) -> AstNode:
        return self._map_or_grep(keyword, _first_as_hash(body), source)

    def map_expression(
        self, keyword: Token, expression: AstNode, _comma: Token, source: AstNode
    ) -> AstNode:
        return self._map_or_grep(keyword, expression, source)

    def _map_or_grep(
        self, keyword: Token, expression: AstNode, source: AstNode
    ) -> AstNode:
        if keyword.startswith("map"):
            return MapExpression(expression, source)
        return GrepExpression(expression, source)

    def block_expression(self, keyword: Token, body: Block) -> AstNode:
        return EvalExpression(body, catches=str(keyword) == "eval")


def _first_as_hash(body: Block) -> Block:
    """Read ``map { { ... } }`` as Perl does: the second brace always begins a hash."""
    first = body.statements[0] if body.statements else None
    if not isinstance(first, Block):
        return body
    if len(body.statements) > 1 or len(first.statements) != 1:
        raise SafeExpressionCompileError(
            "Perl reads the second brace as the start of a hash, not of a block."
        )
    return Block((HashLiteral(_items(first.statements[0])),))


def _transliteration_set(body: str) -> str:
    """Decode escapes and expand ``a-z`` ranges in a ``tr`` character list."""
    characters: list[tuple[str, bool]] = []
    index = 0
    while index < len(body):
        if body[index] == "\\":
            text, index = decode_escape(body, index)
            characters.append((text, True))
        else:
            characters.append((body[index], False))
            index += 1
    expanded: list[str] = []
    position = 0
    while position < len(characters):
        start = characters[position][0]
        if position + 2 >= len(characters) or characters[position + 1] != ("-", False):
            expanded.append(start)
            position += 1
            continue
        stop = characters[position + 2][0]
        if ord(stop) < ord(start):
            raise SafeExpressionCompileError(f"Invalid tr range: {start}-{stop}")
        expanded.extend(chr(code) for code in range(ord(start), ord(stop) + 1))
        position += 3
    return "".join(expanded)
