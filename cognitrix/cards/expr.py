"""Zero-eval Pratt / recursive-descent expression evaluator for reactive cards.

Mirrors ``frontend/src/lib/cardExpr.ts`` 1:1 so backend validation, static
channel rendering (``to_markdown``), and browser/Tauri live evaluation produce
identical results under identical safety caps.

No ``eval``, ``exec``, ``compile``, ``getattr``, or user-supplied regular
expressions are used anywhere in this module.
"""
from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import Any

MAX_EXPR_LENGTH = 512
MAX_AST_DEPTH = 16
MAX_AST_NODES = 128
MAX_EVAL_STEPS = 2_000
MAX_OUTPUT_CHARS = 4_000
MAX_CONTAINER_DEPTH = 32
MAX_CONTAINER_ELEMENTS = 2_000

BLOCKED_KEYS = frozenset({
    '__proto__',
    'constructor',
    'prototype',
    '__class__',
    '__dict__',
    '__globals__',
    '__subclasses__',
    '__builtins__',
    '__import__',
    '__mro__',
    '__bases__',
    '__code__',
})

_SPECIAL_ROOTS = frozenset({'state', 'item', 'index'})
_FILTER_OPS = frozenset({'==', '!=', '<', '<=', '>', '>=', 'contains', 'in', 'startsWith', 'endsWith'})
_SORT_DIRS = frozenset({'asc', 'desc'})

_CURRENCY_SYMBOLS: dict[str, str] = {
    'USD': '$',
    'EUR': '€',
    'GBP': '£',
    'JPY': '¥',
    'CNY': '¥',
    'INR': '₹',
    'KRW': '₩',
    'CAD': 'CA$',
    'AUD': 'A$',
    'NZD': 'NZ$',
    'HKD': 'HK$',
    'SGD': 'S$',
    'BRL': 'R$',
    'MXN': 'MX$',
}

_STRING_ESCAPES: dict[str, str] = {
    '"': '"',
    "'": "'",
    '\\': '\\',
    'n': '\n',
    't': '\t',
    'r': '\r',
}


class ExprError(ValueError):
    """Invalid or unsafe card expression; message is readable for LLM self-repair."""


def _check_key(key: str, *, context: str = 'key') -> None:
    if key in BLOCKED_KEYS or key.startswith('__'):
        raise ExprError(f'blocked {context} "{key}" is not allowed')


def _check_field_path(field: str) -> list[str]:
    if not field:
        return []
    _check_key(field, context='field')
    parts = field.split('.')
    for part in parts:
        _check_key(part, context='field')
    return parts


def _is_number(val: Any) -> bool:
    if isinstance(val, bool) or not isinstance(val, int | float):
        return False
    try:
        return math.isfinite(val)
    except OverflowError:
        return False


def _truthy(val: Any) -> bool:
    if val is None:
        return False
    if isinstance(val, bool):
        return val
    if isinstance(val, int | float):
        return _is_number(val) and val != 0
    if isinstance(val, str | list | tuple | dict):
        return len(val) > 0
    return bool(val)


class _SerializeLimitReached(Exception):
    """Internal control flow for early stop in truncating bounded serialization."""


def bounded_serialize(
    val: Any,
    max_chars: int = MAX_OUTPUT_CHARS,
    *,
    abort_on_limit: bool = True,
    max_depth: int = MAX_CONTAINER_DEPTH,
) -> str:
    """Incrementally serialize ``val`` without exceeding ``max_chars``.

    When ``abort_on_limit`` is True, raises ``ExprError`` as soon as output
    would exceed ``max_chars`` (or container depth exceeds ``max_depth``).
    When False, stops immediately and returns the truncated prefix of at most
    ``max_chars`` characters.
    """
    limit = max(0, max_chars)

    if val is None:
        return ''
    if isinstance(val, bool):
        s = 'true' if val else 'false'
        if len(s) > limit:
            if abort_on_limit:
                raise ExprError(f'expression output exceeds maximum length ({limit} chars)')
            return s[:limit]
        return s
    if isinstance(val, str):
        if len(val) > limit:
            if abort_on_limit:
                raise ExprError(f'expression output exceeds maximum length ({limit} chars)')
            return val[:limit]
        return val
    if isinstance(val, int):
        if not _is_number(val):
            return ''
        s = str(val)
        if len(s) > limit:
            if abort_on_limit:
                raise ExprError(f'expression output exceeds maximum length ({limit} chars)')
            return s[:limit]
        return s
    if isinstance(val, float):
        if not math.isfinite(val):
            return ''
        if val == 0.0:
            s = '0'
        elif val.is_integer():
            s = str(int(val))
        else:
            s = str(val)
        if len(s) > limit:
            if abort_on_limit:
                raise ExprError(f'expression output exceeds maximum length ({limit} chars)')
            return s[:limit]
        return s

    if not isinstance(val, list | tuple | dict):
        s = str(val)
        if len(s) > limit:
            if abort_on_limit:
                raise ExprError(f'expression output exceeds maximum length ({limit} chars)')
            return s[:limit]
        return s

    parts: list[str] = []
    total = 0
    active: set[int] = set()

    def emit(chunk: str) -> None:
        nonlocal total
        if not chunk:
            return
        if total + len(chunk) > limit:
            if abort_on_limit:
                raise ExprError(f'expression output exceeds maximum length ({limit} chars)')
            rem = limit - total
            if rem > 0:
                parts.append(chunk[:rem])
                total += rem
            raise _SerializeLimitReached()
        parts.append(chunk)
        total += len(chunk)

    def write_json(v: Any, depth: int) -> None:
        if v is None:
            emit('null')
            return
        if isinstance(v, bool):
            emit('true' if v else 'false')
            return
        if isinstance(v, int):
            emit(str(v) if _is_number(v) else 'null')
            return
        if isinstance(v, float):
            if not math.isfinite(v):
                emit('null')
            elif v == 0.0:
                emit('0')
            elif v.is_integer():
                emit(str(int(v)))
            else:
                emit(str(v))
            return
        if isinstance(v, str):
            rem = limit - total
            if len(v) + 2 > rem:
                if abort_on_limit:
                    raise ExprError(f'expression output exceeds maximum length ({limit} chars)')
                emit(json.dumps(v[:max(0, rem)], ensure_ascii=False))
                return
            emit(json.dumps(v, ensure_ascii=False))
            return
        if isinstance(v, list | tuple):
            obj_id = id(v)
            if depth >= max_depth or obj_id in active:
                if abort_on_limit:
                    raise ExprError(f'container exceeds maximum nesting depth ({max_depth})')
                emit('null')
                return
            active.add(obj_id)
            try:
                emit('[')
                for idx, el in enumerate(v):
                    if idx > 0:
                        emit(',')
                    write_json(el, depth + 1)
                emit(']')
            finally:
                active.discard(obj_id)
            return
        if isinstance(v, dict):
            obj_id = id(v)
            if depth >= max_depth or obj_id in active:
                if abort_on_limit:
                    raise ExprError(f'container exceeds maximum nesting depth ({max_depth})')
                emit('null')
                return
            active.add(obj_id)
            try:
                emit('{')
                first = True
                for k, item_v in v.items():
                    if not isinstance(k, str) or k in BLOCKED_KEYS or k.startswith('__'):
                        continue
                    if not first:
                        emit(',')
                    first = False
                    write_json(k, depth + 1)
                    emit(':')
                    write_json(item_v, depth + 1)
                emit('}')
            finally:
                active.discard(obj_id)
            return
        emit('null')

    try:
        write_json(val, 0)
    except _SerializeLimitReached:
        pass
    return ''.join(parts)


def _to_str(val: Any, limit: int = MAX_OUTPUT_CHARS) -> str:
    return bounded_serialize(val, max_chars=limit, abort_on_limit=True)


def _check_output_len(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) > limit:
        raise ExprError(f'expression output exceeds maximum length ({limit} chars)')
    return text


def _normalize_zero(val: int | float) -> int | float:
    if isinstance(val, float) and val == 0.0:
        return 0.0
    return val


def _decimal_round(val: float, digits: int) -> Decimal | None:
    try:
        with localcontext() as dec_ctx:
            dec_ctx.prec = 60
            d = Decimal(str(val))
            if digits <= 0:
                quantum = Decimal(10) ** (-digits) if digits < 0 else Decimal(1)
            else:
                quantum = Decimal(1).scaleb(-digits)
            rounded = d.quantize(quantum, rounding=ROUND_HALF_UP)
            return Decimal(0) if rounded == 0 else rounded
    except (InvalidOperation, ValueError, OverflowError):
        return None


# ---------------------------------------------------------------------------
# Tokenizer (hand-written scanner; zero regexes)
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class _Token:
    kind: str  # NUMBER, STRING, IDENT, BOOL, NULL, OP, PUNC, EOF
    value: Any
    pos: int


_TWO_CHAR_OPS = frozenset({'||', '&&', '==', '!=', '<=', '>='})
_ONE_CHAR_OPS = frozenset({'+', '-', '*', '/', '%', '!', '<', '>', '?', ':'})
_PUNC_CHARS = frozenset({'(', ')', '[', ']', ',', '.'})


def _is_ascii_digit(ch: str) -> bool:
    return '0' <= ch <= '9'


def _is_ident_start(ch: str) -> bool:
    return ('A' <= ch <= 'Z') or ('a' <= ch <= 'z') or ch == '_'


def _is_ident_part(ch: str) -> bool:
    return _is_ident_start(ch) or _is_ascii_digit(ch)


def _tokenize(src: str) -> list[_Token]:
    if not isinstance(src, str):
        raise ExprError('expression must be a string')
    if len(src) > MAX_EXPR_LENGTH:
        raise ExprError(f'expression length {len(src)} exceeds maximum ({MAX_EXPR_LENGTH} chars)')

    tokens: list[_Token] = []
    n = len(src)
    i = 0

    while i < n:
        ch = src[i]

        if ch in ' \t\r\n':
            i += 1
            continue

        # Number literal: digits or leading dot followed by digit
        if _is_ascii_digit(ch) or (ch == '.' and i + 1 < n and _is_ascii_digit(src[i + 1])):
            start = i
            has_dot = False
            has_exp = False
            if ch == '.':
                has_dot = True
                i += 1
            while i < n and _is_ascii_digit(src[i]):
                i += 1
            if i < n and src[i] == '.' and not has_dot:
                has_dot = True
                i += 1
                frac_start = i
                while i < n and _is_ascii_digit(src[i]):
                    i += 1
                if i == frac_start:
                    raise ExprError(f'malformed number literal at position {start}')
            if i < n and src[i] in 'eE':
                has_exp = True
                i += 1
                if i < n and src[i] in '+-':
                    i += 1
                exp_start = i
                while i < n and _is_ascii_digit(src[i]):
                    i += 1
                if i == exp_start:
                    raise ExprError(f'invalid numeric exponent at position {start}')
            if i < n and src[i] == '.' and has_dot:
                raise ExprError(f'malformed number literal at position {start}')
            if i < n and _is_ident_start(src[i]):
                raise ExprError(f'unexpected character "{src[i]}" after number at position {i}')
            raw = src[start:i]
            try:
                val: int | float = float(raw) if (has_dot or has_exp) else int(raw)
            except (ValueError, OverflowError):
                raise ExprError(f'invalid number literal "{raw}" at position {start}')
            if not _is_number(val):
                raise ExprError(f'numeric literal "{raw}" is out of range (NaN/Inf not allowed)')
            tokens.append(_Token('NUMBER', val, start))
            continue

        # String literal
        if ch in ('"', "'"):
            quote = ch
            start = i
            i += 1
            chars: list[str] = []
            closed = False
            while i < n:
                c = src[i]
                if c == '\\':
                    i += 1
                    if i >= n:
                        raise ExprError(f'unterminated string escape at position {start}')
                    esc = src[i]
                    if esc not in _STRING_ESCAPES:
                        raise ExprError(f'unsupported escape sequence "\\{esc}" at position {i - 1}')
                    chars.append(_STRING_ESCAPES[esc])
                    i += 1
                elif c == quote:
                    closed = True
                    i += 1
                    break
                elif c in ('\n', '\r'):
                    raise ExprError(f'unterminated string literal at position {start}')
                else:
                    chars.append(c)
                    i += 1
            if not closed:
                raise ExprError(f'unterminated string literal starting at position {start}')
            tokens.append(_Token('STRING', ''.join(chars), start))
            continue

        # Identifier or keyword
        if _is_ident_start(ch):
            start = i
            i += 1
            while i < n and _is_ident_part(src[i]):
                i += 1
            word = src[start:i]
            if word == 'true':
                tokens.append(_Token('BOOL', True, start))
            elif word == 'false':
                tokens.append(_Token('BOOL', False, start))
            elif word == 'null':
                tokens.append(_Token('NULL', None, start))
            else:
                tokens.append(_Token('IDENT', word, start))
            continue

        # Common JS/Python mistakes with helpful error messages for LLM self-repair
        three = src[i:i + 3]
        if three == '===':
            raise ExprError(f'unsupported operator "===" at position {i}; use "==" instead')
        if three == '!==':
            raise ExprError(f'unsupported operator "!==" at position {i}; use "!=" instead')

        two = src[i:i + 2]
        if two in _TWO_CHAR_OPS:
            tokens.append(_Token('OP', two, i))
            i += 2
            continue
        if two == '??':
            raise ExprError(f'unsupported operator "??" at position {i}; use coalesce(a, b) instead')
        if two == '?.':
            raise ExprError(f'unsupported operator "?." at position {i}; "." is already null-safe')
        if two == '**':
            raise ExprError(f'unsupported operator "**" at position {i}')

        if ch in _ONE_CHAR_OPS:
            tokens.append(_Token('OP', ch, i))
            i += 1
            continue

        if ch in _PUNC_CHARS:
            tokens.append(_Token('PUNC', ch, i))
            i += 1
            continue

        if ch == '=':
            raise ExprError(f'assignment "=" is not allowed at position {i}; use "==" for comparison')

        raise ExprError(f'unexpected character "{ch}" at position {i}')

    tokens.append(_Token('EOF', None, n))
    return tokens


# ---------------------------------------------------------------------------
# AST nodes
# ---------------------------------------------------------------------------

class ExprNode:
    """Base class for all expression AST nodes."""


@dataclass(frozen=True, slots=True)
class LiteralNode(ExprNode):
    value: Any


@dataclass(frozen=True, slots=True)
class IdentNode(ExprNode):
    name: str


@dataclass(frozen=True, slots=True)
class ArrayNode(ExprNode):
    elements: tuple[ExprNode, ...]


@dataclass(frozen=True, slots=True)
class UnaryNode(ExprNode):
    op: str
    operand: ExprNode


@dataclass(frozen=True, slots=True)
class BinaryNode(ExprNode):
    op: str
    left: ExprNode
    right: ExprNode


@dataclass(frozen=True, slots=True)
class TernaryNode(ExprNode):
    cond: ExprNode
    then_expr: ExprNode
    else_expr: ExprNode


@dataclass(frozen=True, slots=True)
class MemberNode(ExprNode):
    target: ExprNode
    prop: str


@dataclass(frozen=True, slots=True)
class IndexNode(ExprNode):
    target: ExprNode
    index: ExprNode


@dataclass(frozen=True, slots=True)
class CallNode(ExprNode):
    name: str
    args: tuple[ExprNode, ...]


# ---------------------------------------------------------------------------
# Pratt parser
# ---------------------------------------------------------------------------

# Infix operator binding powers: (left_bp, right_bp)
_INFIX_BP: dict[str, tuple[int, int]] = {
    '||': (4, 5),
    '&&': (6, 7),
    '==': (8, 9),
    '!=': (8, 9),
    '<': (10, 11),
    '<=': (10, 11),
    '>': (10, 11),
    '>=': (10, 11),
    '+': (12, 13),
    '-': (12, 13),
    '*': (14, 15),
    '/': (14, 15),
    '%': (14, 15),
}
_TERNARY_LEFT_BP = 2
_TERNARY_RIGHT_BP = 1
_PREFIX_BP = 16
_POSTFIX_BP = 18


class _Parser:
    def __init__(self, tokens: list[_Token]) -> None:
        self._tokens = tokens
        self._pos = 0
        self._nodes = 0
        self._nesting = 0

    def _peek(self) -> _Token:
        return self._tokens[self._pos]

    def _advance(self) -> _Token:
        tok = self._tokens[self._pos]
        self._pos += 1
        return tok

    def _bump_node(self) -> None:
        self._nodes += 1
        if self._nodes > MAX_AST_NODES:
            raise ExprError(f'expression exceeds maximum AST node count ({MAX_AST_NODES})')

    def _enter_nesting(self) -> None:
        self._nesting += 1
        if self._nesting > MAX_AST_DEPTH:
            raise ExprError(f'expression exceeds maximum nesting depth ({MAX_AST_DEPTH})')

    def _exit_nesting(self) -> None:
        self._nesting -= 1

    def parse(self) -> ExprNode:
        if self._peek().kind == 'EOF':
            raise ExprError('expression is empty')
        node = self._parse_expr(0)
        if self._peek().kind != 'EOF':
            tok = self._peek()
            raise ExprError(f'unexpected token "{tok.value}" at position {tok.pos}')
        depth = _ast_depth(node)
        if depth > MAX_AST_DEPTH:
            raise ExprError(f'expression AST depth {depth} exceeds maximum ({MAX_AST_DEPTH})')
        return node

    def _parse_expr(self, min_bp: int) -> ExprNode:
        lhs = self._parse_prefix()

        while True:
            tok = self._peek()

            # Postfix member access: target.prop
            if tok.kind == 'PUNC' and tok.value == '.':
                if _POSTFIX_BP < min_bp:
                    break
                self._advance()
                prop_tok = self._peek()
                if prop_tok.kind != 'IDENT':
                    raise ExprError(f'expected property name after "." at position {prop_tok.pos}')
                self._advance()
                _check_key(prop_tok.value, context='property')
                self._bump_node()
                lhs = MemberNode(lhs, prop_tok.value)
                continue

            # Postfix subscript access: target[idx]
            if tok.kind == 'PUNC' and tok.value == '[':
                if _POSTFIX_BP < min_bp:
                    break
                self._advance()
                self._enter_nesting()
                try:
                    idx_node = self._parse_expr(0)
                finally:
                    self._exit_nesting()
                end_tok = self._peek()
                if not (end_tok.kind == 'PUNC' and end_tok.value == ']'):
                    raise ExprError(f'expected "]" at position {end_tok.pos}')
                self._advance()
                if isinstance(idx_node, LiteralNode) and isinstance(idx_node.value, str):
                    _check_key(idx_node.value, context='key')
                self._bump_node()
                lhs = IndexNode(lhs, idx_node)
                continue

            # Disallow arbitrary expression calls such as a.b() or (fn)()
            if tok.kind == 'PUNC' and tok.value == '(':
                raise ExprError(f'only direct built-in function calls are allowed (unexpected "(" at position {tok.pos})')

            # Ternary: cond ? then_expr : else_expr
            if tok.kind == 'OP' and tok.value == '?':
                if _TERNARY_LEFT_BP < min_bp:
                    break
                self._advance()
                self._enter_nesting()
                try:
                    then_expr = self._parse_expr(0)
                    colon = self._peek()
                    if not (colon.kind == 'OP' and colon.value == ':'):
                        raise ExprError(f'expected ":" in ternary expression at position {colon.pos}')
                    self._advance()
                    else_expr = self._parse_expr(_TERNARY_RIGHT_BP)
                finally:
                    self._exit_nesting()
                self._bump_node()
                lhs = TernaryNode(lhs, then_expr, else_expr)
                continue

            # Binary infix operators
            if tok.kind == 'OP' and tok.value in _INFIX_BP:
                l_bp, r_bp = _INFIX_BP[tok.value]
                if l_bp < min_bp:
                    break
                self._advance()
                self._enter_nesting()
                try:
                    rhs = self._parse_expr(r_bp)
                finally:
                    self._exit_nesting()
                self._bump_node()
                lhs = BinaryNode(tok.value, lhs, rhs)
                continue

            break

        return lhs

    def _parse_prefix(self) -> ExprNode:
        tok = self._peek()

        if tok.kind in ('NUMBER', 'STRING', 'BOOL', 'NULL'):
            self._advance()
            self._bump_node()
            return LiteralNode(tok.value)

        if tok.kind == 'OP' and tok.value in ('-', '+', '!'):
            self._advance()
            self._enter_nesting()
            try:
                operand = self._parse_expr(_PREFIX_BP)
            finally:
                self._exit_nesting()
            self._bump_node()
            return UnaryNode(tok.value, operand)

        if tok.kind == 'PUNC' and tok.value == '(':
            self._advance()
            self._enter_nesting()
            try:
                expr = self._parse_expr(0)
            finally:
                self._exit_nesting()
            close = self._peek()
            if not (close.kind == 'PUNC' and close.value == ')'):
                raise ExprError(f'expected ")" at position {close.pos}')
            self._advance()
            return expr

        if tok.kind == 'PUNC' and tok.value == '[':
            self._advance()
            elements: list[ExprNode] = []
            self._enter_nesting()
            try:
                if not (self._peek().kind == 'PUNC' and self._peek().value == ']'):
                    while True:
                        elements.append(self._parse_expr(0))
                        if self._peek().kind == 'PUNC' and self._peek().value == ',':
                            self._advance()
                            continue
                        break
            finally:
                self._exit_nesting()
            close = self._peek()
            if not (close.kind == 'PUNC' and close.value == ']'):
                raise ExprError(f'expected "]" at position {close.pos}')
            self._advance()
            self._bump_node()
            return ArrayNode(tuple(elements))

        if tok.kind == 'IDENT':
            self._advance()
            name = tok.value
            _check_key(name, context='identifier')
            if self._peek().kind == 'PUNC' and self._peek().value == '(':
                self._advance()
                args: list[ExprNode] = []
                self._enter_nesting()
                try:
                    if not (self._peek().kind == 'PUNC' and self._peek().value == ')'):
                        while True:
                            args.append(self._parse_expr(0))
                            if self._peek().kind == 'PUNC' and self._peek().value == ',':
                                self._advance()
                                continue
                            break
                finally:
                    self._exit_nesting()
                close = self._peek()
                if not (close.kind == 'PUNC' and close.value == ')'):
                    raise ExprError(f'expected ")" after arguments to "{name}" at position {close.pos}')
                self._advance()
                self._bump_node()
                return CallNode(name, tuple(args))
            self._bump_node()
            return IdentNode(name)

        if tok.kind == 'EOF':
            raise ExprError(f'unexpected end of expression at position {tok.pos}')
        raise ExprError(f'unexpected token "{tok.value}" at position {tok.pos}')


def _ast_depth(node: ExprNode) -> int:
    if isinstance(node, LiteralNode | IdentNode):
        return 1
    if isinstance(node, UnaryNode):
        return 1 + _ast_depth(node.operand)
    if isinstance(node, BinaryNode):
        return 1 + max(_ast_depth(node.left), _ast_depth(node.right))
    if isinstance(node, TernaryNode):
        return 1 + max(_ast_depth(node.cond), _ast_depth(node.then_expr), _ast_depth(node.else_expr))
    if isinstance(node, MemberNode):
        return 1 + _ast_depth(node.target)
    if isinstance(node, IndexNode):
        return 1 + max(_ast_depth(node.target), _ast_depth(node.index))
    if isinstance(node, ArrayNode):
        if not node.elements:
            return 1
        return 1 + max(_ast_depth(el) for el in node.elements)
    if isinstance(node, CallNode):
        if not node.args:
            return 1
        return 1 + max(_ast_depth(arg) for arg in node.args)
    return 1


# ---------------------------------------------------------------------------
# Runtime evaluation context & comparison helpers
# ---------------------------------------------------------------------------

class _EvalContext:
    __slots__ = (
        'state',
        'item',
        'index',
        'steps',
        'max_steps',
        'max_output_chars',
        'container_elements',
        'max_container_elements',
    )

    def __init__(
        self,
        state: dict[str, Any],
        item: Any,
        index: int | None,
        *,
        max_steps: int = MAX_EVAL_STEPS,
        max_output_chars: int = MAX_OUTPUT_CHARS,
        max_container_elements: int = MAX_CONTAINER_ELEMENTS,
    ) -> None:
        self.state = state
        self.item = item
        self.index = index
        self.steps = 0
        self.max_steps = max_steps
        self.max_output_chars = max_output_chars
        self.container_elements = 0
        self.max_container_elements = max_container_elements

    def step(self, count: int = 1) -> None:
        self.steps += count
        if self.steps > self.max_steps:
            raise ExprError(f'expression exceeded maximum evaluation steps ({self.max_steps})')

    def account_element(self, count: int = 1) -> None:
        self.container_elements += count
        if self.container_elements > self.max_container_elements:
            raise ExprError(
                f'expression exceeded maximum container element count ({self.max_container_elements})'
            )


def _sanitize_value(val: Any, ctx: _EvalContext, depth: int = 0) -> Any:
    if val is None or isinstance(val, bool):
        return val
    if isinstance(val, int | float):
        return _normalize_zero(val) if _is_number(val) else None
    if isinstance(val, str):
        return val
    if isinstance(val, list | tuple):
        if depth >= MAX_CONTAINER_DEPTH:
            raise ExprError(f'container exceeds maximum nesting depth ({MAX_CONTAINER_DEPTH})')
        out_list: list[Any] = []
        for el in val:
            ctx.step()
            ctx.account_element()
            out_list.append(_sanitize_value(el, ctx, depth + 1))
        return out_list
    if isinstance(val, dict):
        if depth >= MAX_CONTAINER_DEPTH:
            raise ExprError(f'container exceeds maximum nesting depth ({MAX_CONTAINER_DEPTH})')
        out_dict: dict[str, Any] = {}
        for k, v in val.items():
            if not isinstance(k, str) or k in BLOCKED_KEYS or k.startswith('__'):
                continue
            ctx.step()
            ctx.account_element()
            out_dict[k] = _sanitize_value(v, ctx, depth + 1)
        return out_dict
    return None


def _equals(a: Any, b: Any, ctx: _EvalContext, depth: int = 0) -> bool:
    if depth > MAX_AST_DEPTH:
        return False
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a is b
    if _is_number(a) and _is_number(b):
        return float(a) == float(b)
    if isinstance(a, str) and isinstance(b, str):
        return a == b
    if isinstance(a, list | tuple) and isinstance(b, list | tuple):
        if len(a) != len(b):
            return False
        for x, y in zip(a, b, strict=True):
            ctx.step()
            if not _equals(x, y, ctx, depth + 1):
                return False
        return True
    if isinstance(a, dict) and isinstance(b, dict):
        if len(a) != len(b) or a.keys() != b.keys():
            return False
        for k in a:
            ctx.step()
            if not _equals(a[k], b[k], ctx, depth + 1):
                return False
        return True
    return False


def _compare_rel(op: str, a: Any, b: Any) -> bool:
    if _is_number(a) and _is_number(b):
        fa, fb = float(a), float(b)
        if op == '<':
            return fa < fb
        if op == '<=':
            return fa <= fb
        if op == '>':
            return fa > fb
        if op == '>=':
            return fa >= fb
    if isinstance(a, str) and isinstance(b, str):
        if op == '<':
            return a < b
        if op == '<=':
            return a <= b
        if op == '>':
            return a > b
        if op == '>=':
            return a >= b
    return False


def _get_field(obj: Any, parts: list[str]) -> Any:
    if not parts:
        return obj
    cur = obj
    if len(parts) > 1 and isinstance(cur, dict):
        full = '.'.join(parts)
        if full in cur:
            return cur[full]
    for part in parts:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
        if cur is None:
            return None
    return cur


# ---------------------------------------------------------------------------
# Pure built-in function table
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class _BuiltinSpec:
    fn: Callable[[list[Any], _EvalContext], Any]
    min_args: int
    max_args: int | None  # None = variadic


def _collect_numbers(args: list[Any], ctx: _EvalContext) -> list[int | float]:
    items = args[0] if (len(args) == 1 and isinstance(args[0], list | tuple)) else args
    nums: list[int | float] = []
    for el in items:
        ctx.step()
        if _is_number(el):
            nums.append(el)
    return nums


def _fn_sum(args: list[Any], ctx: _EvalContext) -> int | float | None:
    nums = _collect_numbers(args, ctx)
    total: int | float = 0
    for el in nums:
        try:
            total += el
        except OverflowError:
            return None
    if not _is_number(total):
        return None
    return _normalize_zero(total)


def _fn_avg(args: list[Any], ctx: _EvalContext) -> float | None:
    nums = _collect_numbers(args, ctx)
    if not nums:
        return None
    total = 0.0
    for el in nums:
        try:
            total += float(el)
        except OverflowError:
            return None
    try:
        res = total / len(nums)
    except OverflowError:
        return None
    return _normalize_zero(res) if _is_number(res) else None


def _fn_min(args: list[Any], ctx: _EvalContext) -> int | float | None:
    nums = _collect_numbers(args, ctx)
    return _normalize_zero(min(nums)) if nums else None


def _fn_max(args: list[Any], ctx: _EvalContext) -> int | float | None:
    nums = _collect_numbers(args, ctx)
    return _normalize_zero(max(nums)) if nums else None


def _fn_round(args: list[Any], ctx: _EvalContext) -> int | float | None:
    x = args[0]
    if not _is_number(x):
        return None
    digits = 0
    if len(args) == 2 and args[1] is not None:
        if not _is_number(args[1]):
            return None
        digits = max(-12, min(12, int(args[1])))
    try:
        rounded = _decimal_round(float(x), digits)
    except OverflowError:
        return None
    if rounded is None:
        return None
    if digits <= 0:
        res_int = int(rounded)
        return res_int if _is_number(res_int) else None
    try:
        res = float(rounded)
    except OverflowError:
        return None
    return _normalize_zero(res) if _is_number(res) else None


def _fn_floor(args: list[Any], ctx: _EvalContext) -> int | None:
    x = args[0]
    if not _is_number(x):
        return None
    try:
        res = math.floor(x)
    except OverflowError:
        return None
    return res if _is_number(res) else None


def _fn_ceil(args: list[Any], ctx: _EvalContext) -> int | None:
    x = args[0]
    if not _is_number(x):
        return None
    try:
        res = math.ceil(x)
    except OverflowError:
        return None
    return res if _is_number(res) else None


def _fn_abs(args: list[Any], ctx: _EvalContext) -> int | float | None:
    x = args[0]
    if not _is_number(x):
        return None
    res = abs(x)
    return _normalize_zero(res) if _is_number(res) else None


def _fn_clamp(args: list[Any], ctx: _EvalContext) -> int | float | None:
    x, lo, hi = args
    if not (_is_number(x) and _is_number(lo) and _is_number(hi)):
        return None
    if lo > hi:
        lo, hi = hi, lo
    if x < lo:
        return lo
    if x > hi:
        return hi
    return x


def _fn_len(args: list[Any], ctx: _EvalContext) -> int:
    x = args[0]
    if x is None:
        return 0
    if isinstance(x, str | list | tuple | dict):
        return len(x)
    return 0


def _fn_pluck(args: list[Any], ctx: _EvalContext) -> list[Any]:
    arr, field = args
    if not isinstance(field, str):
        return []
    parts = _check_field_path(field)
    if not isinstance(arr, list | tuple):
        return []
    out: list[Any] = []
    for el in arr:
        ctx.step()
        out.append(_get_field(el, parts))
    return out


def _fn_filter(args: list[Any], ctx: _EvalContext) -> list[Any]:
    arr, field, op, val = args
    if not isinstance(op, str) or op not in _FILTER_OPS:
        raise ExprError(f'unsupported filter operator "{op}"')
    parts: list[str] = []
    if field is not None:
        if not isinstance(field, str):
            return []
        parts = _check_field_path(field)
    if not isinstance(arr, list | tuple):
        return []

    out: list[Any] = []
    for el in arr:
        ctx.step()
        lhs = _get_field(el, parts)
        matched = False
        if op == '==':
            matched = _equals(lhs, val, ctx)
        elif op == '!=':
            matched = not _equals(lhs, val, ctx)
        elif op in ('<', '<=', '>', '>='):
            matched = _compare_rel(op, lhs, val)
        elif op == 'contains':
            matched = _contains_impl(lhs, val, ctx)
        elif op == 'in':
            matched = _contains_impl(val, lhs, ctx)
        elif op == 'startsWith':
            matched = isinstance(lhs, str) and isinstance(val, str) and lhs.startswith(val)
        elif op == 'endsWith':
            matched = isinstance(lhs, str) and isinstance(val, str) and lhs.endswith(val)
        if matched:
            out.append(el)
    return out


def _fn_sort_by(args: list[Any], ctx: _EvalContext) -> list[Any]:
    arr = args[0]
    field = args[1]
    direction = 'asc'
    if len(args) == 3 and args[2] is not None:
        if not isinstance(args[2], str) or args[2].lower() not in _SORT_DIRS:
            raise ExprError(f'sortBy direction must be "asc" or "desc", got "{args[2]}"')
        direction = args[2].lower()

    parts: list[str] = []
    if field is not None:
        if not isinstance(field, str):
            return list(arr) if isinstance(arr, list | tuple) else []
        parts = _check_field_path(field)
    if not isinstance(arr, list | tuple):
        return []

    non_null: list[tuple[tuple[int, Any], Any]] = []
    nulls: list[Any] = []
    for el in arr:
        ctx.step()
        val = _get_field(el, parts)
        if val is None:
            nulls.append(el)
        elif _is_number(val):
            non_null.append(((0, float(val)), el))
        elif isinstance(val, str):
            non_null.append(((1, val), el))
        elif isinstance(val, bool):
            non_null.append(((2, int(val)), el))
        else:
            non_null.append(((3, _to_str(val, ctx.max_output_chars)), el))

    if len(non_null) > 1:
        ctx.step(len(non_null))

    if direction == 'desc':
        # Sort by key descending while preserving original order for equal keys (stable).
        non_null.sort(key=lambda t: t[0], reverse=True)
    else:
        non_null.sort(key=lambda t: t[0])

    return [t[1] for t in non_null] + nulls


def _fn_lower(args: list[Any], ctx: _EvalContext) -> str:
    return _check_output_len(_to_str(args[0], ctx.max_output_chars).lower(), ctx.max_output_chars)


def _fn_upper(args: list[Any], ctx: _EvalContext) -> str:
    return _check_output_len(_to_str(args[0], ctx.max_output_chars).upper(), ctx.max_output_chars)


def _fn_trim(args: list[Any], ctx: _EvalContext) -> str:
    return _check_output_len(_to_str(args[0], ctx.max_output_chars).strip(), ctx.max_output_chars)


def _fn_concat(args: list[Any], ctx: _EvalContext) -> str:
    parts: list[str] = []
    total = 0
    for arg in args:
        ctx.step()
        if isinstance(arg, list | tuple):
            for el in arg:
                ctx.step()
                s = _to_str(el, ctx.max_output_chars - total)
                total += len(s)
                if total > ctx.max_output_chars:
                    raise ExprError(f'expression output exceeds maximum length ({ctx.max_output_chars} chars)')
                parts.append(s)
        else:
            s = _to_str(arg, ctx.max_output_chars - total)
            total += len(s)
            if total > ctx.max_output_chars:
                raise ExprError(f'expression output exceeds maximum length ({ctx.max_output_chars} chars)')
            parts.append(s)
    return ''.join(parts)


def _contains_impl(a: Any, b: Any, ctx: _EvalContext) -> bool:
    if isinstance(a, str):
        if b is None:
            return False
        return _to_str(b, ctx.max_output_chars) in a
    if isinstance(a, list | tuple):
        for el in a:
            ctx.step()
            if _equals(el, b, ctx):
                return True
        return False
    if isinstance(a, dict) and isinstance(b, str):
        _check_key(b, context='key')
        return b in a
    return False


def _fn_contains(args: list[Any], ctx: _EvalContext) -> bool:
    return _contains_impl(args[0], args[1], ctx)


def _fn_starts_with(args: list[Any], ctx: _EvalContext) -> bool:
    s, p = args
    return isinstance(s, str) and isinstance(p, str) and s.startswith(p)


def _fn_ends_with(args: list[Any], ctx: _EvalContext) -> bool:
    s, p = args
    return isinstance(s, str) and isinstance(p, str) and s.endswith(p)


def _fn_fmt_currency(args: list[Any], ctx: _EvalContext) -> str:
    n = args[0]
    if not _is_number(n):
        return ''
    currency = 'USD'
    if len(args) >= 2 and args[1] is not None:
        currency = _to_str(args[1], ctx.max_output_chars).strip().upper() or 'USD'
    digits = 2
    if len(args) >= 3 and args[2] is not None:
        if not _is_number(args[2]):
            return ''
        digits = max(0, min(10, int(args[2])))

    rounded = _decimal_round(float(n), digits)
    if rounded is None:
        return ''
    negative = rounded < 0
    abs_val = -rounded if negative else rounded
    num_str = f'{abs_val:,.{digits}f}'
    sym = _CURRENCY_SYMBOLS.get(currency)
    prefix = '-' if negative else ''
    if sym is not None:
        return _check_output_len(f'{prefix}{sym}{num_str}', ctx.max_output_chars)
    return _check_output_len(f'{prefix}{currency} {num_str}', ctx.max_output_chars)


def _fn_fmt_percent(args: list[Any], ctx: _EvalContext) -> str:
    n = args[0]
    if not _is_number(n):
        return ''
    digits = 1
    if len(args) >= 2 and args[1] is not None:
        if not _is_number(args[1]):
            return ''
        digits = max(0, min(10, int(args[1])))
    scaled = float(n) * 100.0
    if not math.isfinite(scaled):
        return ''
    rounded = _decimal_round(scaled, digits)
    if rounded is None:
        return ''
    return _check_output_len(f'{rounded:.{digits}f}%', ctx.max_output_chars)


def _fn_fmt_number(args: list[Any], ctx: _EvalContext) -> str:
    n = args[0]
    if not _is_number(n):
        return ''
    if len(args) >= 2 and args[1] is not None:
        if not _is_number(args[1]):
            return ''
        digits = max(0, min(10, int(args[1])))
        rounded = _decimal_round(float(n), digits)
        if rounded is None:
            return ''
        return _check_output_len(f'{rounded:,.{digits}f}', ctx.max_output_chars)

    if isinstance(n, int):
        return _check_output_len(f'{n:,}', ctx.max_output_chars)
    if n == 0.0:
        return '0'
    if n.is_integer():
        return _check_output_len(f'{int(n):,}', ctx.max_output_chars)
    rounded = _decimal_round(float(n), 4)
    if rounded is None:
        return ''
    text = f'{rounded:,.4f}'.rstrip('0').rstrip('.')
    if text in ('-0', ''):
        text = '0'
    return _check_output_len(text, ctx.max_output_chars)


def _fn_fmt_compact(args: list[Any], ctx: _EvalContext) -> str:
    n = args[0]
    if not _is_number(n):
        return ''
    val = float(n)
    if val == 0.0:
        return '0'
    sign = '-' if val < 0 else ''
    a = abs(val)

    tiers = (
        (1e12, 'T'),
        (1e9, 'B'),
        (1e6, 'M'),
        (1e3, 'K'),
    )
    for idx, (threshold, suffix) in enumerate(tiers):
        if a >= threshold:
            scaled = _decimal_round(a / threshold, 1)
            if scaled is None:
                return ''
            # Promote e.g. 999_950 -> 1000.0K => 1M
            if scaled >= 1000 and idx > 0:
                next_threshold, next_suffix = tiers[idx - 1]
                scaled = _decimal_round(a / next_threshold, 1)
                if scaled is None:
                    return ''
                suffix = next_suffix
            s = f'{scaled:.1f}'.rstrip('0').rstrip('.')
            return _check_output_len(f'{sign}{s}{suffix}', ctx.max_output_chars)

    rounded = _decimal_round(a, 1)
    if rounded is None:
        return ''
    if rounded >= 1000:
        return _check_output_len(f'{sign}1K', ctx.max_output_chars)
    s = f'{rounded:.1f}'.rstrip('0').rstrip('.')
    if s == '0':
        return '0'
    return _check_output_len(f'{sign}{s}', ctx.max_output_chars)


def _fn_coalesce(args: list[Any], ctx: _EvalContext) -> Any:
    for arg in args:
        ctx.step()
        if arg is not None:
            return arg
    return None


BUILTIN_FUNCTIONS: dict[str, _BuiltinSpec] = {
    # Math
    'sum': _BuiltinSpec(_fn_sum, 1, None),
    'avg': _BuiltinSpec(_fn_avg, 1, None),
    'min': _BuiltinSpec(_fn_min, 1, None),
    'max': _BuiltinSpec(_fn_max, 1, None),
    'round': _BuiltinSpec(_fn_round, 1, 2),
    'floor': _BuiltinSpec(_fn_floor, 1, 1),
    'ceil': _BuiltinSpec(_fn_ceil, 1, 1),
    'abs': _BuiltinSpec(_fn_abs, 1, 1),
    'clamp': _BuiltinSpec(_fn_clamp, 3, 3),
    # Collection
    'len': _BuiltinSpec(_fn_len, 1, 1),
    'count': _BuiltinSpec(_fn_len, 1, 1),
    'pluck': _BuiltinSpec(_fn_pluck, 2, 2),
    'filter': _BuiltinSpec(_fn_filter, 4, 4),
    'sortBy': _BuiltinSpec(_fn_sort_by, 2, 3),
    # String
    'lower': _BuiltinSpec(_fn_lower, 1, 1),
    'upper': _BuiltinSpec(_fn_upper, 1, 1),
    'trim': _BuiltinSpec(_fn_trim, 1, 1),
    'concat': _BuiltinSpec(_fn_concat, 0, None),
    'contains': _BuiltinSpec(_fn_contains, 2, 2),
    'startsWith': _BuiltinSpec(_fn_starts_with, 2, 2),
    'endsWith': _BuiltinSpec(_fn_ends_with, 2, 2),
    # Formatting
    'fmtCurrency': _BuiltinSpec(_fn_fmt_currency, 1, 3),
    'fmtPercent': _BuiltinSpec(_fn_fmt_percent, 1, 2),
    'fmtNumber': _BuiltinSpec(_fn_fmt_number, 1, 2),
    'fmtCompact': _BuiltinSpec(_fn_fmt_compact, 1, 1),
    'coalesce': _BuiltinSpec(_fn_coalesce, 0, None),
}


# ---------------------------------------------------------------------------
# AST evaluation
# ---------------------------------------------------------------------------

def _eval_node(node: ExprNode, ctx: _EvalContext) -> Any:
    ctx.step()

    if isinstance(node, LiteralNode):
        return node.value

    if isinstance(node, IdentNode):
        name = node.name
        if name == 'state':
            return _sanitize_value(ctx.state, ctx)
        if name == 'item':
            return _sanitize_value(ctx.item, ctx)
        if name == 'index':
            return _normalize_zero(ctx.index) if _is_number(ctx.index) else None
        _check_key(name, context='identifier')
        return _sanitize_value(ctx.state.get(name), ctx)

    if isinstance(node, ArrayNode):
        out_arr: list[Any] = []
        for el in node.elements:
            val = _eval_node(el, ctx)
            ctx.account_element()
            out_arr.append(val)
        return out_arr

    if isinstance(node, MemberNode):
        _check_key(node.prop, context='property')
        # Fast path for `state.prop` so we don't sanitize unrelated keys in state
        if isinstance(node.target, IdentNode) and node.target.name == 'state':
            return _sanitize_value(ctx.state.get(node.prop), ctx)
        target = _eval_node(node.target, ctx)
        if isinstance(target, dict):
            return target.get(node.prop)
        return None

    if isinstance(node, IndexNode):
        # Fast path for `state[idx]`
        if isinstance(node.target, IdentNode) and node.target.name == 'state':
            idx = _eval_node(node.index, ctx)
            if isinstance(idx, str):
                _check_key(idx, context='key')
                return _sanitize_value(ctx.state.get(idx), ctx)
            return None
        target = _eval_node(node.target, ctx)
        idx = _eval_node(node.index, ctx)
        if isinstance(idx, str):
            _check_key(idx, context='key')
        if target is None:
            return None
        if isinstance(target, dict):
            if isinstance(idx, str):
                return target.get(idx)
            if isinstance(idx, int) and not isinstance(idx, bool):
                return target.get(idx)
            return None
        if isinstance(target, list | tuple):
            if isinstance(idx, bool):
                return None
            if isinstance(idx, int):
                i = idx
            elif isinstance(idx, float) and math.isfinite(idx) and idx.is_integer():
                i = int(idx)
            else:
                return None
            if 0 <= i < len(target):
                return target[i]
            return None
        return None

    if isinstance(node, UnaryNode):
        val = _eval_node(node.operand, ctx)
        if node.op == '!':
            return not _truthy(val)
        if node.op == '-':
            if _is_number(val):
                return _normalize_zero(-val)
            return None
        if node.op == '+':
            if _is_number(val):
                return _normalize_zero(+val)
            return None
        raise ExprError(f'unknown unary operator "{node.op}"')

    if isinstance(node, TernaryNode):
        cond_val = _eval_node(node.cond, ctx)
        if _truthy(cond_val):
            return _eval_node(node.then_expr, ctx)
        return _eval_node(node.else_expr, ctx)

    if isinstance(node, BinaryNode):
        op = node.op
        if op == '||':
            lhs = _eval_node(node.left, ctx)
            return lhs if _truthy(lhs) else _eval_node(node.right, ctx)
        if op == '&&':
            lhs = _eval_node(node.left, ctx)
            return _eval_node(node.right, ctx) if _truthy(lhs) else lhs

        lhs = _eval_node(node.left, ctx)
        rhs = _eval_node(node.right, ctx)

        if op == '==':
            return _equals(lhs, rhs, ctx)
        if op == '!=':
            return not _equals(lhs, rhs, ctx)
        if op in ('<', '<=', '>', '>='):
            return _compare_rel(op, lhs, rhs)

        if op == '+':
            if isinstance(lhs, str) or isinstance(rhs, str):
                sa = _to_str(lhs, ctx.max_output_chars)
                sb = _to_str(rhs, ctx.max_output_chars - len(sa))
                if len(sa) + len(sb) > ctx.max_output_chars:
                    raise ExprError(f'expression output exceeds maximum length ({ctx.max_output_chars} chars)')
                return sa + sb
            if _is_number(lhs) and _is_number(rhs):
                try:
                    res = lhs + rhs
                except OverflowError:
                    return None
                return _normalize_zero(res) if _is_number(res) else None
            return None

        if op == '-':
            if _is_number(lhs) and _is_number(rhs):
                try:
                    res = lhs - rhs
                except OverflowError:
                    return None
                return _normalize_zero(res) if _is_number(res) else None
            return None

        if op == '*':
            if _is_number(lhs) and _is_number(rhs):
                try:
                    res = lhs * rhs
                except OverflowError:
                    return None
                return _normalize_zero(res) if _is_number(res) else None
            return None

        if op == '/':
            if _is_number(lhs) and _is_number(rhs):
                if rhs == 0:
                    return None
                try:
                    res = lhs / rhs
                except OverflowError:
                    return None
                return _normalize_zero(res) if _is_number(res) else None
            return None

        if op == '%':
            if _is_number(lhs) and _is_number(rhs):
                if rhs == 0:
                    return None
                try:
                    rem = math.fmod(float(lhs), float(rhs))
                except OverflowError:
                    return None
                if not _is_number(rem):
                    return None
                if rem == 0.0:
                    return 0 if (isinstance(lhs, int) and isinstance(rhs, int)) else 0.0
                if isinstance(lhs, int) and isinstance(rhs, int):
                    try:
                        return int(rem)
                    except OverflowError:
                        return None
                return rem
            return None

        if op == '**':
            if _is_number(lhs) and _is_number(rhs):
                try:
                    res = math.pow(float(lhs), float(rhs))
                except (OverflowError, ValueError):
                    return None
                return _normalize_zero(res) if _is_number(res) else None
            return None

        raise ExprError(f'unknown binary operator "{op}"')

    if isinstance(node, CallNode):
        spec = BUILTIN_FUNCTIONS.get(node.name)
        if spec is None:
            raise ExprError(f'unknown function "{node.name}"')
        argc = len(node.args)
        if argc < spec.min_args or (spec.max_args is not None and argc > spec.max_args):
            expected = (
                f'at least {spec.min_args}'
                if spec.max_args is None
                else (str(spec.min_args) if spec.min_args == spec.max_args else f'{spec.min_args}..{spec.max_args}')
            )
            raise ExprError(f'function "{node.name}" expects {expected} argument(s), got {argc}')
        eval_args = [_eval_node(arg, ctx) for arg in node.args]
        return spec.fn(eval_args, ctx)

    raise ExprError(f'unsupported AST node: {type(node).__name__}')


# ---------------------------------------------------------------------------
# AST inspection & validation helpers
# ---------------------------------------------------------------------------

def _collect_refs_and_validate(
    node: ExprNode,
    refs: set[str],
    *,
    check_semantics: bool,
    allow_item: bool,
) -> None:
    if isinstance(node, LiteralNode):
        return

    if isinstance(node, IdentNode):
        name = node.name
        if name == 'state':
            return
        if name in ('item', 'index'):
            if check_semantics and not allow_item:
                raise ExprError(f'identifier "{name}" is only allowed inside repeat expressions')
            return
        refs.add(name)
        return

    if isinstance(node, MemberNode):
        if isinstance(node.target, IdentNode) and node.target.name == 'state':
            refs.add(node.prop)
            return
        _collect_refs_and_validate(node.target, refs, check_semantics=check_semantics, allow_item=allow_item)
        return

    if isinstance(node, IndexNode):
        if isinstance(node.target, IdentNode) and node.target.name == 'state':
            if isinstance(node.index, LiteralNode) and isinstance(node.index.value, str):
                refs.add(node.index.value)
            else:
                _collect_refs_and_validate(node.index, refs, check_semantics=check_semantics, allow_item=allow_item)
            return
        _collect_refs_and_validate(node.target, refs, check_semantics=check_semantics, allow_item=allow_item)
        _collect_refs_and_validate(node.index, refs, check_semantics=check_semantics, allow_item=allow_item)
        return

    if isinstance(node, UnaryNode):
        _collect_refs_and_validate(node.operand, refs, check_semantics=check_semantics, allow_item=allow_item)
        return

    if isinstance(node, BinaryNode):
        _collect_refs_and_validate(node.left, refs, check_semantics=check_semantics, allow_item=allow_item)
        _collect_refs_and_validate(node.right, refs, check_semantics=check_semantics, allow_item=allow_item)
        return

    if isinstance(node, TernaryNode):
        _collect_refs_and_validate(node.cond, refs, check_semantics=check_semantics, allow_item=allow_item)
        _collect_refs_and_validate(node.then_expr, refs, check_semantics=check_semantics, allow_item=allow_item)
        _collect_refs_and_validate(node.else_expr, refs, check_semantics=check_semantics, allow_item=allow_item)
        return

    if isinstance(node, ArrayNode):
        for el in node.elements:
            _collect_refs_and_validate(el, refs, check_semantics=check_semantics, allow_item=allow_item)
        return

    if isinstance(node, CallNode):
        if check_semantics:
            spec = BUILTIN_FUNCTIONS.get(node.name)
            if spec is None:
                raise ExprError(f'unknown function "{node.name}"')
            argc = len(node.args)
            if argc < spec.min_args or (spec.max_args is not None and argc > spec.max_args):
                expected = (
                    f'at least {spec.min_args}'
                    if spec.max_args is None
                    else (
                        str(spec.min_args)
                        if spec.min_args == spec.max_args
                        else f'{spec.min_args}..{spec.max_args}'
                    )
                )
                raise ExprError(f'function "{node.name}" expects {expected} argument(s), got {argc}')
            if node.name in ('pluck', 'filter', 'sortBy') and len(node.args) >= 2:
                field_arg = node.args[1]
                if isinstance(field_arg, LiteralNode) and isinstance(field_arg.value, str):
                    _check_field_path(field_arg.value)
            if node.name == 'filter' and len(node.args) >= 3:
                op_arg = node.args[2]
                if isinstance(op_arg, LiteralNode) and (
                    not isinstance(op_arg.value, str) or op_arg.value not in _FILTER_OPS
                ):
                    raise ExprError(f'unsupported filter operator "{op_arg.value}"')
            if node.name == 'sortBy' and len(node.args) >= 3:
                dir_arg = node.args[2]
                if isinstance(dir_arg, LiteralNode) and dir_arg.value is not None and (
                    not isinstance(dir_arg.value, str) or dir_arg.value.lower() not in _SORT_DIRS
                ):
                    raise ExprError(f'sortBy direction must be "asc" or "desc", got "{dir_arg.value}"')
        for arg in node.args:
            _collect_refs_and_validate(arg, refs, check_semantics=check_semantics, allow_item=allow_item)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def parse_expr(src: str) -> ExprNode:
    """Parse ``src`` into a validated, bounded AST without executing it."""
    tokens = _tokenize(src)
    return _Parser(tokens).parse()


def extract_state_refs(src: str | ExprNode) -> set[str]:
    """Return the set of top-level ``state`` keys referenced by ``src``."""
    ast = src if isinstance(src, ExprNode) else parse_expr(src)
    refs: set[str] = set()
    _collect_refs_and_validate(ast, refs, check_semantics=False, allow_item=True)
    return refs


def validate_expr(
    src: str,
    known_state_keys: set[str] | None = None,
    allow_item: bool = False,
) -> ExprNode:
    """Parse and statically validate ``src``, returning its AST.

    Validates built-in function names & arity, ``item``/``index`` usage (only
    when ``allow_item=True``), blocked keys, and state key references (when
    ``known_state_keys`` is provided).
    """
    ast = parse_expr(src)
    refs: set[str] = set()
    _collect_refs_and_validate(ast, refs, check_semantics=True, allow_item=allow_item)
    if known_state_keys is not None:
        unknown = sorted(k for k in refs if k not in known_state_keys)
        if unknown:
            avail = ', '.join(sorted(known_state_keys)) or '(none)'
            raise ExprError(f'unknown state key(s): {", ".join(unknown)}; available: {avail}')
    return ast


def evaluate_expr(
    src: str | ExprNode,
    state: dict[str, Any] | None = None,
    *,
    item: Any = None,
    index: int | None = None,
) -> Any:
    """Evaluate ``src`` against ``state`` (and optional ``item``/``index``).

    Enforces ``MAX_EVAL_STEPS`` and ``MAX_OUTPUT_CHARS`` as well as blocked-key
    protection on all member/index accesses.
    """
    ast = src if isinstance(src, ExprNode) else parse_expr(src)
    safe_state: dict[str, Any] = {}
    if isinstance(state, dict):
        for k, v in state.items():
            if isinstance(k, str) and k not in BLOCKED_KEYS and not k.startswith('__'):
                safe_state[k] = v
    ctx = _EvalContext(safe_state, item, index)
    result = _eval_node(ast, ctx)
    if isinstance(result, str):
        _check_output_len(result, ctx.max_output_chars)
    return result


def evaluate_derived(state: dict[str, Any], derived: dict[str, str]) -> dict[str, Any]:
    """Compute derived fields without mutating ``state`` and return the merged state.

    Evaluates derived keys in topological dependency order (preserving
    declaration order for independent keys) and raises ``ExprError`` if any
    cycle or invalid derived key/expression is detected.
    """
    effective: dict[str, Any] = {}
    if isinstance(state, dict):
        for k, v in state.items():
            if isinstance(k, str) and k not in BLOCKED_KEYS and not k.startswith('__'):
                effective[k] = v

    if not derived:
        return effective

    order_index: dict[str, int] = {}
    parsed: dict[str, ExprNode] = {}
    for idx, (key, expr_src) in enumerate(derived.items()):
        if not isinstance(key, str) or not key:
            raise ExprError('derived key must be a non-empty string')
        _check_key(key, context='derived key')
        if key in _SPECIAL_ROOTS:
            raise ExprError(f'derived key "{key}" cannot shadow reserved identifier')
        order_index[key] = idx
        parsed[key] = validate_expr(expr_src, known_state_keys=None, allow_item=False)

    derived_keys = set(parsed.keys())
    dependents: dict[str, list[str]] = {k: [] for k in parsed}
    in_degree: dict[str, int] = {}

    for key, ast in parsed.items():
        key_deps = extract_state_refs(ast) & derived_keys
        if key in key_deps:
            raise ExprError(f'cyclic derived expression: "{key}" references itself')
        in_degree[key] = len(key_deps)
        for dep in key_deps:
            dependents[dep].append(key)

    # Kahn's topological sort breaking ties by declaration order.
    ready = sorted((k for k, deg in in_degree.items() if deg == 0), key=order_index.__getitem__)
    eval_order: list[str] = []
    while ready:
        cur = ready.pop(0)
        eval_order.append(cur)
        for nxt in dependents[cur]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                ready.append(nxt)
                ready.sort(key=order_index.__getitem__)

    if len(eval_order) != len(parsed):
        cycle_keys = [k for k in parsed if in_degree[k] > 0]
        raise ExprError(f'cyclic derived expressions detected: {", ".join(cycle_keys)}')

    shared_ctx = _EvalContext(effective, None, None)
    for key in eval_order:
        result = _eval_node(parsed[key], shared_ctx)
        if isinstance(result, str):
            _check_output_len(result, shared_ctx.max_output_chars)
        effective[key] = result

    return effective


__all__ = [
    'BLOCKED_KEYS',
    'BUILTIN_FUNCTIONS',
    'ExprError',
    'ExprNode',
    'MAX_AST_DEPTH',
    'MAX_AST_NODES',
    'MAX_CONTAINER_DEPTH',
    'MAX_CONTAINER_ELEMENTS',
    'MAX_EVAL_STEPS',
    'MAX_EXPR_LENGTH',
    'MAX_OUTPUT_CHARS',
    'bounded_serialize',
    'evaluate_derived',
    'evaluate_expr',
    'extract_state_refs',
    'parse_expr',
    'validate_expr',
]
