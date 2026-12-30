"""Lark grammar for the supported Perl subset.

The expression rules follow the precedence table in ``perldoc perlop`` one level per rule.
Perl's lexer is context-sensitive (``/`` may divide or open a regex, ``x`` may repeat or
name something), which maps onto Lark's *contextual* lexer: each parser state only offers
the terminals that are legal there. Terminals are written as a table of Python regexes so
they can be composed; all of them are word-bounded so ``$value`` can never lex as ``$val``
followed by ``ue``.

Shift/reduce conflicts resolve to *shift*, which is what gives list operators
(``join ',', @a``) and named unary operators (``length $x . 'y'``) Perl's greedy operands.
"""

from __future__ import annotations

import re
from functools import cache

from lark import Lark, Token, Transformer

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.ast import AstNode

NAMED_UNARY_FUNCTIONS = (
    "abs",
    "chr",
    "cos",
    "defined",
    "delete",
    "each",
    "exists",
    "exp",
    "getgrgid",
    "getpwuid",
    "hex",
    "int",
    "keys",
    "lc",
    "lcfirst",
    "length",
    "log",
    "oct",
    "ord",
    "pop",
    "pos",
    "ref",
    "scalar",
    "shift",
    "sin",
    "sqrt",
    "uc",
    "ucfirst",
    "values",
)

_WORD = r"[A-Za-z_]\w*"
_QUALIFIED = rf"{_WORD}(?:::\w+)*"
_NOT_CALL = r"\b(?!\s*\()"
_SPACE = r"(?:\s|#[^\n]*\n)*"
_QUOTED_KEY = r"(?:'[^']*'|\"[^\"]*\")"
# what makes Perl take a "{" for the start of a hash and not of a block
_FIRST_KEY = rf"(?:{_QUOTED_KEY}{_SPACE}(?:=>|,)|-?[\w.]+{_SPACE}=>|[A-Z_]\w*{_SPACE},)"


def _body(opening: str, closing: str) -> str:
    """Match quoted text up to an unescaped ``closing``, allowing one nesting level."""
    if opening == closing:
        return rf"(?:[^\{closing}\\]|\\[\s\S])*"
    plain = rf"[^\{opening}\{closing}\\]|\\[\s\S]"
    return rf"(?:{plain}|\{opening}(?:{plain})*\{closing})*"


_BRACKETS = (("{", "}"), ("(", ")"), ("[", "]"), ("<", ">"))
_SAME_DELIMITERS = ("/", "#", "|", "!", "%", "~", ",")


def _quoted(prefix: str, flags: str = "") -> str:
    """Quote-like operator with one body: ``qq{…}``, ``m/…/i``."""
    forms = [rf"\{o}{_body(o, c)}\{c}" for o, c in _BRACKETS]
    forms += [rf"\{d}{_body(d, d)}\{d}" for d in _SAME_DELIMITERS]
    return rf"{prefix}(?:{'|'.join(forms)}){flags}"


def _quoted_pair(prefix: str) -> str:
    """Quote-like operator with two bodies: ``s/…/…/g``, ``tr{…}{…}``."""
    forms = [rf"\{o}{_body(o, c)}\{c}\s*\{o}{_body(o, c)}\{c}" for o, c in _BRACKETS]
    forms += [rf"\{d}{_body(d, d)}\{d}{_body(d, d)}\{d}" for d in _SAME_DELIMITERS]
    return rf"{prefix}(?:{'|'.join(forms)})[a-z]*"


# name -> (priority, pattern). Higher priority wins when several terminals are legal.
_TERMINALS: dict[str, tuple[int, str]] = {
    # keywords
    "MY": (9, r"my\b"),
    "REQUIRE": (9, r"(?:require|use)\b"),
    "RETURN": (9, r"return\b"),
    "LOOP_CONTROL": (9, r"(?:next|last)\b"),
    "IF": (9, r"if\b"),
    "UNLESS": (9, r"unless\b"),
    "WHILE": (9, r"while\b"),
    "UNTIL": (9, r"until\b"),
    "FOREACH": (9, r"for(?:each)?\b"),
    "ELSIF": (9, r"elsif\b"),
    "ELSE": (9, r"else\b"),
    "BLOCK_KEYWORD": (9, r"(?:eval|do)\b(?=\s*\{)"),
    "MAP_WORD": (9, rf"(?:map|grep){_NOT_CALL}"),
    "MAP_OPEN": (9, r"(?:map|grep)\s*\("),
    "SORT_WORD": (9, r"sort\b(?=\s*\{)"),
    "SORT_OPEN": (9, r"sort\s*\((?=\s*\{)"),
    "UNDEF": (9, rf"undef{_NOT_CALL}"),
    "NOT_WORD": (9, rf"not{_NOT_CALL}"),
    "NOT_OPEN": (9, r"not\s*\("),
    # quote-like
    "QW": (8, _quoted(r"qw\s*")),
    "QQ_STRING": (8, _quoted(r"qq\s*")),
    "Q_STRING": (8, _quoted(r"q\s*")),
    "MATCH": (8, _quoted("m", "[a-z]*")),
    "SUBSTITUTE": (8, _quoted_pair("s")),
    "TRANSLITERATE": (8, _quoted_pair("(?:tr|y)")),
    "REGEX": (8, rf"/{_body('/', '/')}/[a-z]*"),
    "DOUBLE_STRING": (8, rf'"{_body('"', '"')}"'),
    "SINGLE_STRING": (8, rf"'{_body("'", "'")}'"),
    # names and variables
    "NAMED_UNARY": (7, rf"(?:{'|'.join(NAMED_UNARY_FUNCTIONS)}){_NOT_CALL}"),
    "CALL_OPEN": (6, rf"{_QUALIFIED}\s*\("),
    "BAREWORD": (5, rf"{_QUALIFIED}\b(?!\s*\()(?!::)"),
    "KEY_BRACE": (9, rf"\{{\s*{_WORD}\s*\}}"),
    # a word before "=>" is a string, and "{" before such a pair opens a hash, not a block
    "FAT_KEY": (10, rf"{_WORD}(?={_SPACE}=>)"),
    "HASH_OPEN": (10, rf"\{{(?={_SPACE}(?:\}}|{_FIRST_KEY}))"),
    # any other "{" is a hash only where no block can stand, as in Perl
    "HASH_BRACE": (-1, r"\{"),
    "HASH_VARIABLE": (9, rf"%{_WORD}\b(?!::)"),
    "HASH_DEREF": (9, rf"%\${_WORD}\b(?!::)"),
    "HASH_BRACE_DEREF": (9, r"%\{"),
    "TOPIC": (9, r"\$_\b(?!\s*[\[{])"),
    "PACKAGE_VARIABLE": (9, rf"\${_WORD}(?:::\w+)+"),
    "DEREF_VARIABLE": (9, rf"\$\${_WORD}\b(?!::)"),
    "ARRAY_LAST": (9, rf"\$\#{_WORD}\b"),
    "REFERENCED_LAST": (9, rf"\$\#\${_WORD}\b"),
    "OS_NAME": (9, r"\$\^O\b"),
    "CAPTURE": (9, r"\$(?:[1-9]\d*|&|\{\s*(?:[1-9]\d*|&)\s*\})"),
    "SCALAR_VARIABLE": (8, rf"\${_WORD}\b(?!::)"),
    "ARRAY_DEREF": (9, rf"@\${_WORD}\b"),
    "ARRAY_VARIABLE": (8, rf"@{_WORD}\b(?!::)"),
    "NUMBER": (
        8,
        r"(?:0[xX][0-9a-fA-F_]+|0[bB][01_]+"
        r"|(?:\d[\d_]*(?:\.(?!\.)[\d_]*)?|\.\d[\d_]*)(?:[eE][+-]?\d+)?)",
    ),
    # operators; compound assignment outranks the operators it starts with
    "ASSIGN_OP": (9, r"(?:\*\*|\|\||&&|//|<<|>>|[-+*/.%x&|^])?=(?![=~>])"),
    "LOW_OR": (8, r"(?:or|xor)\b"),
    "LOW_AND": (8, r"and\b"),
    "COMMA": (8, r",|=>"),
    "RANGE": (8, r"\.\.(?!\.)"),
    "OR_OP": (8, r"\|\||//"),
    "AND_OP": (8, r"&&"),
    "BIT_OR_OP": (7, r"\||\^"),
    "BIT_AND_OP": (7, r"&"),
    "EQUALITY_OP": (8, r"<=>|==|!=|(?:eq|ne|cmp)\b"),
    "RELATIONAL_OP": (6, r"<=|>=|<|>|(?:lt|gt|le|ge)\b"),
    "SHIFT_OP": (7, r"<<|>>"),
    "ADD_OP": (6, r"[-+.]"),
    "MULTIPLY_OP": (6, r"[*/%]"),
    "REPEAT_OP": (6, r"x(?![A-Za-z_])"),
    "POWER_OP": (7, r"\*\*"),
    "INCREMENT": (8, r"\+\+|--"),
    "BIND_OP": (8, r"=~|!~"),
    "UNARY_OP": (6, r"[-+~!\\]"),
    "ARROW": (9, r"->"),
}

_RULES = r"""
start: body
body: _terminated* simple?
_terminated: ";" | simple ";" | compound
block: "{" body "}"
value_block: "{" body "}"

?simple: expr
       | expr IF expr                  -> if_modifier
       | expr UNLESS expr              -> unless_modifier
       | expr WHILE expr               -> while_modifier
       | expr UNTIL expr               -> until_modifier
       | expr FOREACH expr             -> foreach_modifier

?compound: block                                        -> bare_block
         | IF "(" expr ")" block [otherwise]              -> if_block
         | UNLESS "(" expr ")" block [otherwise]          -> unless_block
         | WHILE "(" expr ")" block                       -> while_block
         | UNTIL "(" expr ")" block                       -> until_block
         | FOREACH "(" expr ")" block                     -> foreach_block
         | FOREACH "(" [expr] ";" [expr] ";" [expr] ")" block -> for_block
         | FOREACH [MY] SCALAR_VARIABLE "(" expr ")" block -> foreach_variable_block
?otherwise: ELSIF "(" expr ")" block [otherwise]          -> if_block
          | ELSE block                                    -> else_block

?expr: low_and | expr LOW_OR low_and                      -> low_or
?low_and: low_not | low_and LOW_AND low_not               -> logical
?low_not: comma | NOT_WORD low_not                        -> low_not

?comma: assign
      | assign COMMA                                      -> single_item
      | list_items                                        -> list_expression
      | list_items COMMA                                  -> list_expression
list_items: assign COMMA assign
          | list_items COMMA assign                       -> list_items_more

?assign: ternary
       | ternary ASSIGN_OP assign                         -> assignment
       | parenthesized ASSIGN_OP assign                   -> list_assignment
?ternary: range | range "?" assign ":" assign             -> ternary
?range: logical_or | logical_or RANGE logical_or          -> range_expression
?logical_or: logical_and | logical_or OR_OP logical_and   -> logical
?logical_and: bit_or | logical_and AND_OP bit_or          -> logical
?bit_or: bit_and | bit_or BIT_OR_OP bit_and               -> bitwise
?bit_and: equality | bit_and BIT_AND_OP equality          -> bitwise
?equality: relational
         | relational EQUALITY_OP relational              -> comparison
?relational: shift | shift RELATIONAL_OP shift            -> comparison
?shift: additive | shift SHIFT_OP additive                -> bitwise
?additive: multiplicative
         | additive ADD_OP multiplicative                 -> additive
?multiplicative: binding
               | multiplicative MULTIPLY_OP binding       -> multiplicative
               | multiplicative REPEAT_OP binding         -> repeat
               | parenthesized REPEAT_OP binding          -> list_repeat
?binding: unary | unary BIND_OP pattern                   -> bind
?unary: power | UNARY_OP unary                            -> unary
?power: increment | increment POWER_OP unary              -> power
?increment: atom
          | atom INCREMENT                                -> postfix_increment
          | INCREMENT atom                                -> prefix_increment

?pattern: REGEX | MATCH | SUBSTITUTE | TRANSLITERATE

?atom: NUMBER                                             -> number
     | DOUBLE_STRING                                      -> double_string
     | SINGLE_STRING                                      -> single_string
     | QQ_STRING                                          -> qq_string
     | Q_STRING                                           -> q_string
     | QW                                                 -> qw_list
     | pattern                                            -> topic_pattern
     | UNDEF                                              -> undef
     | UNDEF SCALAR_VARIABLE                              -> undef_variable
     | UNDEF SCALAR_VARIABLE hash_path                    -> undef_element
     | UNDEF DEREF_VARIABLE path                          -> undef_referenced
     | UNDEF undefined                                    -> undef_container
     | TOPIC                                              -> topic
     | CAPTURE                                            -> capture
     | OS_NAME                                            -> os_name
     | REQUIRE BAREWORD                                   -> require_module
     | REQUIRE SINGLE_STRING                              -> require_module
     | REQUIRE DOUBLE_STRING                              -> require_module
     | HASH_VARIABLE                                      -> hash_variable
     | HASH_DEREF                                         -> hash_deref
     | HASH_BRACE_DEREF expr ";"? "}"                     -> braced_hash_deref
     | SCALAR_VARIABLE                                    -> scalar_variable
     | ARRAY_VARIABLE                                     -> array_variable
     | ARRAY_LAST                                         -> array_last
     | REFERENCED_LAST                                    -> referenced_last
     | "$#{" expr ";"? "}"                                -> braced_referenced_last
     | PACKAGE_VARIABLE [path]                            -> package_variable
     | DEREF_VARIABLE [path]                              -> deref_variable
     | ARRAY_DEREF                                        -> array_deref
     | "${" expr ";"? "}" [path]                         -> braced_deref
     | "@{" expr ";"? "}"                                -> braced_array_deref
     | ARRAY_DEREF "[" expr "]"                           -> referenced_slice
     | "@{" expr ";"? "}" "[" expr "]"                   -> braced_referenced_slice
     | ARRAY_VARIABLE slice_keys                          -> hash_slice
     | ARRAY_DEREF slice_keys                             -> referenced_hash_slice
     | "@{" expr ";"? "}" slice_keys                     -> braced_hash_slice
     | SCALAR_VARIABLE "[" expr "]"                       -> element
     | SCALAR_VARIABLE "[" expr "]" path                  -> element_path
     | SCALAR_VARIABLE "[" expr "]" ARROW path            -> element_path
     | SCALAR_VARIABLE hash_path                          -> hash_element
     | HASH_OPEN [expr] "}"                               -> hash_literal
     | HASH_OPEN [expr] "}" ARROW path                    -> hash_literal_path
     | HASH_BRACE [expr] "}"                              -> hash_literal
     | HASH_BRACE [expr] "}" ARROW path                   -> hash_literal_path
     | "[" [expr] "]"                                     -> array_literal
     | FAT_KEY                                            -> fat_key
     | MY HASH_VARIABLE                                   -> my_variable
     | ARRAY_VARIABLE "[" expr "]"                        -> array_slice
     | SCALAR_VARIABLE ARROW path                         -> arrow_path
     | SCALAR_VARIABLE ARROW CALL_OPEN [expr] ")"         -> method_call
     | MY SCALAR_VARIABLE                                 -> my_variable
     | MY ARRAY_VARIABLE                                  -> my_variable
     | MY "(" my_target (COMMA my_target)* [COMMA] ")"    -> my_list
     | "(" ")"                                            -> empty_list
     | parenthesized
     | "(" expr ")" "[" expr "]"                          -> list_slice
     | CALL_OPEN [expr] ")"                               -> call
     | NOT_OPEN expr ")"                                  -> not_call
     | NAMED_UNARY                                        -> unary_call
     | NAMED_UNARY shift                                  -> unary_call
     | BAREWORD                                           -> list_operator
     | BAREWORD comma                                     -> list_operator
     | MAP_WORD block comma                               -> map_block
     | MAP_WORD assign COMMA comma                        -> map_expression
     | MAP_OPEN block comma ")"                           -> map_block
     | MAP_OPEN assign COMMA comma ")"                    -> map_expression
     | SORT_WORD block comma                              -> sort_block
     | SORT_OPEN block comma ")"                          -> sort_block
     | BLOCK_KEYWORD value_block                                -> block_expression
     | RETURN [comma]                                     -> return_expression
     | LOOP_CONTROL                                       -> loop_control

parenthesized: "(" expr ")"
my_target: SCALAR_VARIABLE | ARRAY_VARIABLE | HASH_VARIABLE | UNDEF
?undefined: ARRAY_VARIABLE                                -> array_variable
          | HASH_VARIABLE                                 -> hash_variable
          | ARRAY_DEREF                                   -> array_deref
          | HASH_DEREF                                    -> hash_deref
          | "@{" expr ";"? "}"                            -> braced_array_deref
          | HASH_BRACE_DEREF expr ";"? "}"                -> braced_hash_deref
slice_keys: KEY_BRACE                                     -> static_key
          | "{" expr "}"                                  -> slice_keys
hash_path: KEY_BRACE                                      -> static_hash_path
         | "{" expr "}"                                   -> dynamic_hash_path
         | hash_path path_key                             -> hash_path_more
         | hash_path ARROW path_key                       -> hash_path_more
path: path_key | path path_key | path ARROW path_key
?path_key: KEY_BRACE                                      -> static_key
         | "{" expr "}"                                   -> dynamic_key
         | "[" expr "]"                                   -> index_key

%ignore /\s+/
%ignore /#[^\n]*/
"""


def _escape_slashes(pattern: str) -> str:
    """Escape bare ``/`` characters, which delimit regexes in Lark's syntax."""
    return re.sub(r"(\\.)|/", lambda match: match[1] or r"\/", pattern)


def _terminal_definitions() -> str:
    return "\n".join(
        f"{name}.{priority}: /{_escape_slashes(pattern)}/"
        for name, (priority, pattern) in _TERMINALS.items()
    )


SAFE_EXPRESSION_GRAMMAR = f"{_RULES}\n{_terminal_definitions()}\n"


@cache
def expression_parser() -> Lark:
    """Return the shared parser. It is built on first use and is safe across threads."""
    from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.parser_tables import load_parser
    from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.transformer import (
        SafeExpressionAstTransformer,
    )

    transformer = SafeExpressionAstTransformer()
    return load_parser(transformer) or build_parser(transformer)


def build_parser(transformer: Transformer[Token, AstNode] | None = None) -> Lark:
    """Build the parser from the grammar. This takes a tenth of a second or more."""
    return Lark(
        SAFE_EXPRESSION_GRAMMAR,
        parser="lalr",
        lexer="contextual",
        maybe_placeholders=True,
        transformer=transformer,
    )
