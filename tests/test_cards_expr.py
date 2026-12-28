"""Unit tests for the zero-eval reactive card expression evaluator."""
from __future__ import annotations

import ast
import inspect
from types import SimpleNamespace

import pytest

from cognitrix.cards import expr as expr_mod
from cognitrix.cards.expr import (
    BLOCKED_KEYS,
    BUILTIN_FUNCTIONS,
    MAX_AST_DEPTH,
    MAX_AST_NODES,
    MAX_EVAL_STEPS,
    MAX_EXPR_LENGTH,
    MAX_OUTPUT_CHARS,
    ExprError,
    evaluate_derived,
    evaluate_expr,
    extract_state_refs,
    parse_expr,
    validate_expr,
)


# ---------------------------------------------------------------------------
# Constants, security posture & literals
# ---------------------------------------------------------------------------

def test_exported_constants_and_error_type():
    assert MAX_EXPR_LENGTH == 512
    assert MAX_AST_DEPTH == 16
    assert MAX_AST_NODES == 128
    assert MAX_EVAL_STEPS == 2_000
    assert MAX_OUTPUT_CHARS == 4_000
    assert issubclass(ExprError, ValueError)
    expected_blocked = {
        '__proto__', 'constructor', 'prototype', '__class__', '__dict__',
        '__globals__', '__subclasses__', '__builtins__', '__import__',
        '__mro__', '__bases__', '__code__',
    }
    assert expected_blocked.issubset(BLOCKED_KEYS)
    assert len(BUILTIN_FUNCTIONS) == 26


def test_module_uses_zero_eval_exec_compile_getattr_or_regex():
    source = inspect.getsource(expr_mod)
    tree = ast.parse(source)
    forbidden_calls = {'eval', 'exec', 'compile', 'getattr', '__import__'}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in forbidden_calls
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name != 're'
        if isinstance(node, ast.ImportFrom):
            assert node.module != 're'


def test_literals_numbers_strings_booleans_null_arrays():
    assert evaluate_expr('0') == 0
    assert evaluate_expr('42') == 42
    assert evaluate_expr('3.14') == 3.14
    assert evaluate_expr('.5') == 0.5
    assert evaluate_expr('1.5e2') == 150.0
    assert evaluate_expr('2e-1') == 0.2
    assert evaluate_expr('true') is True
    assert evaluate_expr('false') is False
    assert evaluate_expr('null') is None
    assert evaluate_expr('[]') == []
    assert evaluate_expr('[1, "two", true, null, [3, 4]]') == [1, 'two', True, None, [3, 4]]
    assert evaluate_expr(r'"a\"b\\c\nd\te"') == 'a"b\\c\nd\te'
    assert evaluate_expr(r"'it\'s\tok'") == "it's\tok"


def test_invalid_literals_and_syntax_errors():
    for bad in [
        '',
        '   ',
        '1e400',
        '1' + '0' * 400,
        '1.',
        '1. + 2',
        '1.2.3',
        '1e',
        '12abc',
        '[1, 2,]',
        'max(1, 2,)',
        '$foo',
        'a$b',
        'café',
        '"line1\nline2"',
        "'line1\rline2'",
        '"unterminated',
        "'unterminated",
        r'"bad\xescape"',
        '(1 + 2',
        '1 + 2)',
        '1 === 1',
        '1 !== 2',
        'a = 1',
        'a ?? b',
        'a?.b',
        '2 ** 3',
        'a.b()',
        '(sum)([1])',
        'a.',
        'a[0',
        'a ? 1',
        '@foo',
    ]:
        with pytest.raises(ExprError):
            parse_expr(bad)


def test_non_finite_runtime_arithmetic_becomes_none():
    assert evaluate_expr('1e308 * 10') is None
    assert evaluate_expr('a + 1', {'a': float('nan')}) is None
    assert evaluate_expr('a + 1', {'a': float('inf')}) is None
    assert evaluate_expr('a + 1', {'a': 10 ** 400}) is None
    assert evaluate_expr('a * b', {'a': 10 ** 200, 'b': 10 ** 200}) is None
    assert evaluate_expr('a + b', {'a': 10 ** 308, 'b': 10 ** 308}) is None
    assert evaluate_expr('a / b', {'a': 10 ** 308, 'b': 1e-10}) is None
    assert evaluate_expr('sum([a, b])', {'a': 10 ** 308, 'b': 10 ** 308}) is None


# ---------------------------------------------------------------------------
# Identifiers, member access, indexing & no-getattr isolation
# ---------------------------------------------------------------------------

def test_identifiers_and_member_index_access():
    state = {
        'price': 25,
        'user': {'name': 'Ada', 'tags': ['pro', 'beta']},
        'matrix': [[10, 20], [30, 40]],
        'tupleVal': ('x', 'y'),
    }
    assert evaluate_expr('price', state) == 25
    assert evaluate_expr('state.price', state) == 25
    assert evaluate_expr("state['price']", state) == 25
    assert evaluate_expr('user.name', state) == 'Ada'
    assert evaluate_expr('user.missing.deep', state) is None
    assert evaluate_expr('user.tags[0]', state) == 'pro'
    assert evaluate_expr('user.tags[1.0]', state) == 'beta'
    assert evaluate_expr('user.tags[5]', state) is None
    assert evaluate_expr('user.tags[-1]', state) is None  # bounds-checked like JS
    assert evaluate_expr('user.tags[true]', state) is None
    assert evaluate_expr('matrix[1][0]', state) == 30
    assert evaluate_expr('tupleVal[1]', state) == 'y'
    assert evaluate_expr('missing', state) is None
    assert evaluate_expr('item.label + ":" + index', state, item={'label': 'Row'}, index=2) == 'Row:2'


def test_member_and_index_only_work_on_dict_list_tuple():
    obj = SimpleNamespace(secret='top-secret', method=lambda: 'pwned')
    state = {'obj': obj, 'text': 'hello', 'num': 123}
    assert evaluate_expr('obj.secret', state) is None
    assert evaluate_expr("obj['secret']", state) is None
    assert evaluate_expr('text[0]', state) is None
    assert evaluate_expr('text.upper', state) is None
    assert evaluate_expr('num.real', state) is None


# ---------------------------------------------------------------------------
# Operators, precedence, short-circuit, div-by-zero & null propagation
# ---------------------------------------------------------------------------

def test_operator_precedence_and_associativity():
    assert evaluate_expr('1 + 2 * 3') == 7
    assert evaluate_expr('(1 + 2) * 3') == 9
    assert evaluate_expr('10 - 3 - 2') == 5
    assert evaluate_expr('20 / 4 / 2') == 2.5
    assert evaluate_expr('-2 * 3') == -6
    assert evaluate_expr('--5') == 5
    assert evaluate_expr('-+4') == -4
    assert evaluate_expr('!false && true') is True
    assert evaluate_expr('false && false || true') is True
    assert evaluate_expr('true || false && false') is True
    assert evaluate_expr('1 + 2 == 3 && 4 > 2') is True
    assert evaluate_expr('false ? 1 : true ? 2 : 3') == 2
    assert evaluate_expr('true ? (false ? 1 : 2) : 3') == 2
    assert evaluate_expr('-a.b', {'a': {'b': 7}}) == -7
    assert evaluate_expr('!a[0]', {'a': [0]}) is True


def test_arithmetic_div_mod_by_zero_and_null_propagation():
    assert evaluate_expr('10 / 0') is None
    assert evaluate_expr('10 % 0') is None
    assert evaluate_expr('7 % 3') == 1
    assert evaluate_expr('-7 % 3') == -1  # matches JS % truncation toward zero
    assert evaluate_expr('null + 1') is None
    assert evaluate_expr('1 - null') is None
    assert evaluate_expr('null * 5') is None
    assert evaluate_expr('null / 2') is None
    assert evaluate_expr('null % 2') is None
    assert evaluate_expr('-null') is None
    assert evaluate_expr('+null') is None
    assert evaluate_expr('true + 1') is None
    assert evaluate_expr('coalesce(a / 0 + 1, 0)', {'a': 10}) == 0


def test_string_concat_with_plus():
    assert evaluate_expr('"hi " + "there"') == 'hi there'
    assert evaluate_expr('"count=" + 3') == 'count=3'
    assert evaluate_expr('3 + " items"') == '3 items'
    assert evaluate_expr('"v=" + 2.0') == 'v=2'
    assert evaluate_expr('"ok=" + true') == 'ok=true'
    assert evaluate_expr('"empty=" + null') == 'empty='
    assert evaluate_expr('null + "!"') == '!'


def test_equality_relational_and_python_truthiness():
    assert evaluate_expr('1 == 1.0') is True
    assert evaluate_expr('true == 1') is False
    assert evaluate_expr('false == 0') is False
    assert evaluate_expr('null == null') is True
    assert evaluate_expr('null == false') is False
    assert evaluate_expr('[1, 2] == [1, 2]') is True
    assert evaluate_expr('[1, 2] != [1, 3]') is True
    assert evaluate_expr('1 < 2 && 2 <= 2 && 3 > 2 && 3 >= 3') is True
    assert evaluate_expr('"2026-01-01" < "2026-12-31"') is True
    assert evaluate_expr('null < 5') is False
    assert evaluate_expr('"a" < 5') is False
    # Python-style truthiness: [] and {} are falsy
    assert evaluate_expr('![]') is True
    assert evaluate_expr('!emptyObj', {'emptyObj': {}}) is True
    assert evaluate_expr('!""') is True
    assert evaluate_expr('!0') is True
    assert evaluate_expr('!null') is True
    assert evaluate_expr('![1]') is False
    assert evaluate_expr('!obj', {'obj': {'a': 1}}) is False


def test_short_circuit_evaluation():
    huge = list(range(MAX_EVAL_STEPS + 500))
    # Confirm unguarded sum(huge) exceeds MAX_EVAL_STEPS
    with pytest.raises(ExprError, match='maximum evaluation steps'):
        evaluate_expr('sum(huge)', {'huge': huge})

    # Short-circuit skips evaluating the expensive branch completely
    assert evaluate_expr('true || sum(huge)', {'huge': huge}) is True
    assert evaluate_expr('false && sum(huge)', {'huge': huge}) is False
    assert evaluate_expr('flag ? 42 : sum(huge)', {'flag': True, 'huge': huge}) == 42
    assert evaluate_expr('flag ? sum(huge) : 99', {'flag': False, 'huge': huge}) == 99
    assert evaluate_expr('name || "Anonymous"', {'name': ''}) == 'Anonymous'
    assert evaluate_expr('name || "Anonymous"', {'name': 'Amos'}) == 'Amos'


# ---------------------------------------------------------------------------
# All 26 built-in functions
# ---------------------------------------------------------------------------

def test_math_builtins():
    assert evaluate_expr('sum([1, 2, 3.5, null, "x"])') == 6.5
    assert evaluate_expr('sum(1, 2, 3)') == 6
    assert evaluate_expr('sum([])') == 0
    assert evaluate_expr('sum(null)') == 0

    assert evaluate_expr('avg([2, 4, 6])') == 4.0
    assert evaluate_expr('avg(1, 2, 3)') == 2.0
    assert evaluate_expr('avg([2, null, 6])') == 4.0
    assert evaluate_expr('avg([])') is None
    assert evaluate_expr('avg(null)') is None

    assert evaluate_expr('min(5, 2, 8)') == 2
    assert evaluate_expr('min([5, 2, 8, null])') == 2
    assert evaluate_expr('min([])') is None

    assert evaluate_expr('max(5, 2, 8)') == 8
    assert evaluate_expr('max([5, 2, 8, null])') == 8
    assert evaluate_expr('max([])') is None

    assert evaluate_expr('round(2.5)') == 3
    assert evaluate_expr('round(2.4)') == 2
    assert evaluate_expr('round(3.14159, 2)') == 3.14
    assert evaluate_expr('round(1.005, 2)') == 1.01
    assert evaluate_expr('round(null)') is None

    assert evaluate_expr('floor(3.9)') == 3
    assert evaluate_expr('floor(-1.2)') == -2
    assert evaluate_expr('floor(null)') is None

    assert evaluate_expr('ceil(3.1)') == 4
    assert evaluate_expr('ceil(-1.8)') == -1
    assert evaluate_expr('ceil(null)') is None

    assert evaluate_expr('abs(-7.5)') == 7.5
    assert evaluate_expr('abs(7)') == 7
    assert evaluate_expr('abs(null)') is None

    assert evaluate_expr('clamp(15, 0, 10)') == 10
    assert evaluate_expr('clamp(-5, 0, 10)') == 0
    assert evaluate_expr('clamp(5, 0, 10)') == 5
    assert evaluate_expr('clamp(null, 0, 10)') is None


def test_collection_builtins():
    rows = [
        {'id': 1, 'name': 'Alpha', 'region': 'US', 'rev': 120, 'tags': ['core', 'new']},
        {'id': 2, 'name': 'Beta', 'region': 'EMEA', 'rev': 80, 'tags': ['legacy']},
        {'id': 3, 'name': 'Gamma', 'region': 'US', 'rev': 200, 'tags': ['core']},
        {'id': 4, 'name': 'Delta', 'region': 'APAC', 'rev': None, 'tags': []},
    ]
    state = {'rows': rows}

    # len & count (aliases)
    assert evaluate_expr('len(rows)', state) == 4
    assert evaluate_expr('count(rows)', state) == 4
    assert evaluate_expr('len("abc")') == 3
    assert evaluate_expr('count("abc")') == 3
    assert evaluate_expr('len(obj)', {'obj': {'a': 1, 'b': 2}}) == 2
    assert evaluate_expr('count(null)') == 0
    assert evaluate_expr('len(null)') == 0

    # pluck
    assert evaluate_expr("pluck(rows, 'name')", state) == ['Alpha', 'Beta', 'Gamma', 'Delta']
    assert evaluate_expr("sum(pluck(rows, 'rev'))", state) == 400
    assert evaluate_expr("pluck(nested, 'meta.score')", {'nested': [{'meta': {'score': 9}}, {}]}) == [9, None]

    # filter: all operators
    assert evaluate_expr("pluck(filter(rows, 'region', '==', 'US'), 'id')", state) == [1, 3]
    assert evaluate_expr("pluck(filter(rows, 'region', '!=', 'US'), 'id')", state) == [2, 4]
    assert evaluate_expr("pluck(filter(rows, 'rev', '>', 100), 'id')", state) == [1, 3]
    assert evaluate_expr("pluck(filter(rows, 'rev', '>=', 120), 'id')", state) == [1, 3]
    assert evaluate_expr("pluck(filter(rows, 'rev', '<', 120), 'id')", state) == [2]
    assert evaluate_expr("pluck(filter(rows, 'rev', '<=', 120), 'id')", state) == [1, 2]
    assert evaluate_expr("pluck(filter(rows, 'tags', 'contains', 'core'), 'id')", state) == [1, 3]
    assert evaluate_expr("pluck(filter(rows, 'name', 'contains', 'mm'), 'id')", state) == [3]
    assert evaluate_expr("pluck(filter(rows, 'region', 'in', ['US', 'APAC']), 'id')", state) == [1, 3, 4]
    assert evaluate_expr("pluck(filter(rows, 'name', 'startsWith', 'Al'), 'id')", state) == [1]
    assert evaluate_expr("pluck(filter(rows, 'name', 'endsWith', 'ta'), 'id')", state) == [2, 4]

    with pytest.raises(ExprError, match='unsupported filter operator'):
        evaluate_expr("filter(rows, 'name', 'regex', '.*')", state)

    # sortBy (asc, desc, nulls last, non-mutating)
    assert evaluate_expr("pluck(sortBy(rows, 'rev'), 'id')", state) == [2, 1, 3, 4]
    assert evaluate_expr("pluck(sortBy(rows, 'rev', 'asc'), 'id')", state) == [2, 1, 3, 4]
    assert evaluate_expr("pluck(sortBy(rows, 'rev', 'desc'), 'id')", state) == [3, 1, 2, 4]
    assert evaluate_expr("pluck(sortBy(rows, 'name', 'asc'), 'name')", state) == ['Alpha', 'Beta', 'Delta', 'Gamma']
    assert [r['id'] for r in rows] == [1, 2, 3, 4]  # original list untouched

    with pytest.raises(ExprError, match='sortBy direction'):
        evaluate_expr("sortBy(rows, 'rev', 'sideways')", state)


def test_string_builtins():
    assert evaluate_expr('lower("HeLLo")') == 'hello'
    assert evaluate_expr('lower(null)') == ''
    assert evaluate_expr('upper("HeLLo")') == 'HELLO'
    assert evaluate_expr('trim("  hi\\t\\n ")') == 'hi'
    assert evaluate_expr('concat("A", "-", 1, null, "!")') == 'A-1!'
    assert evaluate_expr('concat(["a", "b"])') == 'ab'
    assert evaluate_expr('concat()') == ''
    assert evaluate_expr('contains("hello world", "world")') is True
    assert evaluate_expr('contains("hello world", null)') is False
    assert evaluate_expr('contains("hello world", "xyz")') is False
    assert evaluate_expr('contains([1, 2, 3], 2)') is True
    assert evaluate_expr('contains([1, 2, 3], 9)') is False
    assert evaluate_expr('contains(obj, "k")', {'obj': {'k': 1}}) is True
    assert evaluate_expr('startsWith("cognitrix", "cog")') is True
    assert evaluate_expr('startsWith("cognitrix", "x")') is False
    assert evaluate_expr('endsWith("cognitrix", "trix")') is True
    assert evaluate_expr('endsWith("cognitrix", "cog")') is False
    assert evaluate_expr('startsWith(null, "a")') is False


def test_formatting_and_coalesce_builtins():
    assert evaluate_expr('fmtCurrency(1234.5)') == '$1,234.50'
    assert evaluate_expr('fmtCurrency(-1234.5)') == '-$1,234.50'
    assert evaluate_expr('fmtCurrency(1234.5, "EUR", 2)') == '€1,234.50'
    assert evaluate_expr('fmtCurrency(1234.5, "GBP", 2)') == '£1,234.50'
    assert evaluate_expr('fmtCurrency(1234, "JPY", 0)') == '¥1,234'
    assert evaluate_expr('fmtCurrency(100, "SEK", 2)') == 'SEK 100.00'
    assert evaluate_expr('fmtCurrency(null)') == ''
    assert evaluate_expr('fmtCurrency("nope")') == ''

    assert evaluate_expr('fmtPercent(0.125)') == '12.5%'
    assert evaluate_expr('fmtPercent(0.125, 2)') == '12.50%'
    assert evaluate_expr('fmtPercent(0.125, 0)') == '13%'
    assert evaluate_expr('fmtPercent(-0.05, 1)') == '-5.0%'
    assert evaluate_expr('fmtPercent(null)') == ''

    assert evaluate_expr('fmtNumber(1234567)') == '1,234,567'
    assert evaluate_expr('fmtNumber(1234.5)') == '1,234.5'
    assert evaluate_expr('fmtNumber(1.123456)') == '1.1235'
    assert evaluate_expr('fmtNumber(1234.567, 2)') == '1,234.57'
    assert evaluate_expr('fmtNumber(1234.5, 0)') == '1,235'
    assert evaluate_expr('fmtNumber(null)') == ''

    assert evaluate_expr('fmtCompact(1500)') == '1.5K'
    assert evaluate_expr('fmtCompact(12500)') == '12.5K'
    assert evaluate_expr('fmtCompact(1500000)') == '1.5M'
    assert evaluate_expr('fmtCompact(2000000000)') == '2B'
    assert evaluate_expr('fmtCompact(3500000000000)') == '3.5T'
    assert evaluate_expr('fmtCompact(-12500)') == '-12.5K'
    assert evaluate_expr('fmtCompact(950)') == '950'
    assert evaluate_expr('fmtCompact(999950)') == '1M'
    assert evaluate_expr('fmtCompact(0)') == '0'
    assert evaluate_expr('fmtCompact(null)') == ''

    assert evaluate_expr('coalesce(null, null, 0, 5)') == 0
    assert evaluate_expr('coalesce(null, false, true)') is False
    assert evaluate_expr('coalesce(null, "", "x")') == ''
    assert evaluate_expr('coalesce(null, "fallback")') == 'fallback'
    assert evaluate_expr('coalesce(null, null)') is None


# ---------------------------------------------------------------------------
# extract_state_refs & validate_expr
# ---------------------------------------------------------------------------

def test_extract_state_refs():
    refs = extract_state_refs(
        "fmtCurrency(sum(pluck(filter(state.items, 'region', '==', region), 'price')) * (1 - state['discount']) + item.fee + index)"
    )
    assert refs == {'items', 'region', 'discount'}
    assert extract_state_refs('items[selectedIdx].name') == {'items', 'selectedIdx'}
    assert extract_state_refs('state[dynKey]') == {'dynKey'}
    assert extract_state_refs('state.item + 1') == {'item'}


def test_validate_expr_rules():
    # Valid with known keys
    ast_node = validate_expr('price * qty', known_state_keys={'price', 'qty'})
    assert ast_node is not None

    # Unknown state key
    with pytest.raises(ExprError, match='unknown state key'):
        validate_expr('price * missing', known_state_keys={'price'})

    # Empty known_state_keys rejects any state reference
    with pytest.raises(ExprError, match='unknown state key'):
        validate_expr('price', known_state_keys=set())

    # Unknown function
    with pytest.raises(ExprError, match='unknown function'):
        validate_expr('evilFn(1)')

    # Wrong arity
    with pytest.raises(ExprError, match='expects 3 argument'):
        validate_expr('clamp(1, 2)')
    with pytest.raises(ExprError, match='expects 1 argument'):
        validate_expr('abs(1, 2)')

    # item / index forbidden unless allow_item=True
    with pytest.raises(ExprError, match='only allowed inside repeat'):
        validate_expr('item.name', allow_item=False)
    with pytest.raises(ExprError, match='only allowed inside repeat'):
        validate_expr('index + 1', allow_item=False)

    assert validate_expr('item.name + index', known_state_keys=set(), allow_item=True) is not None
    # state.item is a regular state key, not repeat `item`
    assert validate_expr('state.item', known_state_keys={'item'}, allow_item=False) is not None

    # Static validation of literal filter op / sortBy dir
    with pytest.raises(ExprError, match='unsupported filter operator'):
        validate_expr("filter(items, 'x', 'match', '.*')")
    with pytest.raises(ExprError, match='sortBy direction'):
        validate_expr("sortBy(items, 'x', 'random')")


# ---------------------------------------------------------------------------
# evaluate_derived
# ---------------------------------------------------------------------------

def test_evaluate_derived_declaration_and_topological_order():
    state = {'price': 100, 'qty': 3, 'taxRate': 0.1}
    derived = {
        'subtotal': 'price * qty',
        'tax': 'subtotal * taxRate',
        'total': 'subtotal + tax',
        'label': 'fmtCurrency(total)',
    }
    out = evaluate_derived(state, derived)
    assert out == {
        'price': 100,
        'qty': 3,
        'taxRate': 0.1,
        'subtotal': 300,
        'tax': 30.0,
        'total': 330.0,
        'label': '$330.00',
    }
    # Does not mutate caller's state
    assert state == {'price': 100, 'qty': 3, 'taxRate': 0.1}

    # Out-of-order dependency still resolves cleanly
    out2 = evaluate_derived(
        {'price': 50, 'qty': 2},
        {'total': 'subtotal + 5', 'subtotal': 'price * qty'},
    )
    assert out2['subtotal'] == 100
    assert out2['total'] == 105


def test_evaluate_derived_rejects_cycles_and_bad_keys():
    # Direct self-cycle
    with pytest.raises(ExprError, match='cyclic derived'):
        evaluate_derived({'a': 1}, {'a': 'a + 1'})

    # Two-node cycle
    with pytest.raises(ExprError, match='cyclic derived'):
        evaluate_derived({}, {'a': 'b + 1', 'b': 'a + 1'})

    # Three-node cycle with unrelated valid key
    with pytest.raises(ExprError, match='cyclic derived'):
        evaluate_derived({'x': 1}, {'ok': 'x + 1', 'a': 'b + 1', 'b': 'c + 1', 'c': 'a + 1'})

    # Blocked derived key
    with pytest.raises(ExprError, match='blocked'):
        evaluate_derived({}, {'__proto__': '1'})
    with pytest.raises(ExprError, match='blocked'):
        evaluate_derived({}, {'constructor': '1'})

    # Reserved derived key
    with pytest.raises(ExprError, match='reserved'):
        evaluate_derived({}, {'state': '1'})

    # item/index disallowed in derived
    with pytest.raises(ExprError, match='only allowed inside repeat'):
        evaluate_derived({}, {'bad': 'item.x'})


# ---------------------------------------------------------------------------
# Prototype & dunder blocking
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('key', sorted(BLOCKED_KEYS) + ['__custom__', '__init__'])
def test_blocked_keys_rejected_everywhere(key: str):
    with pytest.raises(ExprError, match='blocked'):
        parse_expr(key)
    with pytest.raises(ExprError, match='blocked'):
        parse_expr(f'state.{key}')
    with pytest.raises(ExprError, match='blocked'):
        parse_expr(f'state["{key}"]')
    with pytest.raises(ExprError, match='blocked'):
        evaluate_expr('state[k]', {'k': key})
    with pytest.raises(ExprError, match='blocked'):
        evaluate_expr(f'pluck(rows, "{key}")', {'rows': [{}]})
    with pytest.raises(ExprError, match='blocked'):
        evaluate_expr(f'filter(rows, "{key}", "==", 1)', {'rows': [{}]})
    with pytest.raises(ExprError, match='blocked'):
        evaluate_expr(f'sortBy(rows, "{key}")', {'rows': [{}]})


def test_blocked_keys_stripped_from_input_state():
    res = evaluate_expr('len(state)', {'a': 1, '__proto__': {'admin': True}, 'constructor': 99})
    assert res == 1
    out = evaluate_derived({'a': 1, '__proto__': {'admin': True}}, {'b': 'a + 1'})
    assert '__proto__' not in out and out == {'a': 1, 'b': 2}


# ---------------------------------------------------------------------------
# DoS caps
# ---------------------------------------------------------------------------

def test_dos_cap_max_expr_length():
    ok = '1' + (' ' * (MAX_EXPR_LENGTH - 1))
    assert evaluate_expr(ok) == 1
    too_long = '1' + (' ' * MAX_EXPR_LENGTH)
    with pytest.raises(ExprError, match='exceeds maximum'):
        parse_expr(too_long)


def test_dos_cap_max_ast_depth():
    # Deep parentheses
    deep_parens = '(' * (MAX_AST_DEPTH + 1) + '1' + ')' * (MAX_AST_DEPTH + 1)
    with pytest.raises(ExprError, match='depth'):
        parse_expr(deep_parens)

    # Deep nested arrays
    deep_arrays = '[' * (MAX_AST_DEPTH + 1) + '1' + ']' * (MAX_AST_DEPTH + 1)
    with pytest.raises(ExprError, match='depth'):
        parse_expr(deep_arrays)

    # Deep left-associative binary chain
    deep_chain = ' + '.join(['1'] * (MAX_AST_DEPTH + 2))
    with pytest.raises(ExprError, match='depth'):
        parse_expr(deep_chain)


def test_dos_cap_max_ast_nodes():
    # Flat array with 128 elements => 129 AST nodes (> MAX_AST_NODES = 128)
    many = '[' + ','.join(['1'] * MAX_AST_NODES) + ']'
    assert len(many) <= MAX_EXPR_LENGTH
    with pytest.raises(ExprError, match='AST node count'):
        parse_expr(many)


def test_dos_cap_max_eval_steps():
    big = [{'v': i} for i in range(MAX_EVAL_STEPS + 50)]
    with pytest.raises(ExprError, match='maximum evaluation steps'):
        evaluate_expr("filter(big, 'v', '>', 0)", {'big': big})
    with pytest.raises(ExprError, match='maximum evaluation steps'):
        evaluate_expr("sortBy(big, 'v')", {'big': big})


def test_dos_cap_max_output_chars():
    chunk = 'a' * 1_500
    assert len(evaluate_expr('a + a', {'a': chunk})) == 3_000
    with pytest.raises(ExprError, match='maximum length'):
        evaluate_expr('a + a + a', {'a': chunk})
    with pytest.raises(ExprError, match='maximum length'):
        evaluate_expr('concat(a, a, a)', {'a': chunk})
    # Pre-existing over-cap string returned directly is also rejected
    with pytest.raises(ExprError, match='maximum length'):
        evaluate_expr('s', {'s': 'x' * (MAX_OUTPUT_CHARS + 1)})
