import { describe, expect, it } from 'vitest';
import {
  BLOCKED_KEYS,
  CardExprError,
  MAX_AST_DEPTH,
  MAX_AST_NODES,
  MAX_EVAL_STEPS,
  MAX_EXPR_LENGTH,
  MAX_OUTPUT_CHARS,
  evaluateDerived,
  evaluateExpr,
  extractStateRefs,
  parseExpr,
  safeEvaluateExpr,
  validateExpr,
} from './cardExpr';

describe('cardExpr grammar and operators', () => {
  it('evaluates literals, strings with escapes, booleans, null, and arrays', () => {
    expect(evaluateExpr('42')).toBe(42);
    expect(evaluateExpr('3.14')).toBe(3.14);
    expect(evaluateExpr('.5')).toBe(0.5);
    expect(evaluateExpr('1.5e2')).toBe(150);
    expect(evaluateExpr('true')).toBe(true);
    expect(evaluateExpr('false')).toBe(false);
    expect(evaluateExpr('null')).toBeNull();
    expect(evaluateExpr('"hello\\n\\t\\"world\\"\\\\\\u0041"')).toBe('hello\n\t"world"\\A');
    expect(evaluateExpr("'it\\'s ok'")).toBe("it's ok");
    expect(evaluateExpr('[1, "two", true, null, [3]]')).toEqual([1, 'two', true, null, [3]]);
    expect(evaluateExpr('[]')).toEqual([]);
  });

  it('respects operator precedence, associativity, and parentheses', () => {
    expect(evaluateExpr('1 + 2 * 3')).toBe(7);
    expect(evaluateExpr('(1 + 2) * 3')).toBe(9);
    expect(evaluateExpr('10 - 3 - 2')).toBe(5);
    expect(evaluateExpr('20 / 4 / 2')).toBe(2.5);
    expect(evaluateExpr('17 % 5')).toBe(2);
    expect(evaluateExpr('-5 + 8')).toBe(3);
    expect(evaluateExpr('+5 * -2')).toBe(-10);
    expect(evaluateExpr('!false && true')).toBe(true);
    expect(evaluateExpr('false || true && false')).toBe(false);
    expect(evaluateExpr('false || (true && true)')).toBe(true);
  });

  it('handles division/modulo by zero and null numeric propagation', () => {
    expect(evaluateExpr('10 / 0')).toBeNull();
    expect(evaluateExpr('10 % 0')).toBeNull();
    expect(evaluateExpr('coalesce(a / 0 + 1, 0)', { a: 5 })).toBe(0);
    expect(evaluateExpr('null + 5')).toBeNull();
    expect(evaluateExpr('5 - null')).toBeNull();
    expect(evaluateExpr('5 * null')).toBeNull();
    expect(evaluateExpr('-null')).toBeNull();
    expect(evaluateExpr('+null')).toBeNull();
    expect(evaluateExpr('"prefix-" + null')).toBe('prefix-');
    expect(evaluateExpr('"count: " + 3')).toBe('count: 3');
  });

  it('handles ternary, short-circuiting, Python-style truthiness, and strict comparisons', () => {
    expect(evaluateExpr('score >= 90 ? "A" : score >= 80 ? "B" : "C"', { score: 85 })).toBe('B');
    expect(evaluateExpr('score >= 90 ? "A" : score >= 80 ? "B" : "C"', { score: 70 })).toBe('C');
    // Short-circuit avoids evaluating throwing branch
    expect(evaluateExpr('true || concat(big, big)', { big: 'a'.repeat(3000) })).toBe(true);
    expect(evaluateExpr('false && concat(big, big)', { big: 'a'.repeat(3000) })).toBe(false);
    // Python-style truthiness for empty arrays and objects
    expect(evaluateExpr('![]')).toBe(true);
    expect(evaluateExpr('![1]')).toBe(false);
    expect(evaluateExpr('!obj', { obj: {} })).toBe(true);
    expect(evaluateExpr('!obj', { obj: { a: 1 } })).toBe(false);
    expect(evaluateExpr('emptyArr || "fallback"', { emptyArr: [] })).toBe('fallback');
    // Strict comparisons without JS coercion
    expect(evaluateExpr('1 == "1"')).toBe(false);
    expect(evaluateExpr('1 != "1"')).toBe(true);
    expect(evaluateExpr('null == false')).toBe(false);
    expect(evaluateExpr('null < 1')).toBe(false);
    expect(evaluateExpr('"abc" < "abd"')).toBe(true);
    expect(evaluateExpr('[1, 2] == [1, 2]')).toBe(true);
  });

  it('resolves state, bare identifiers, item, index, member, and index access', () => {
    const state = {
      rate: 0.1,
      user: { profile: { name: 'Amos' } },
      items: [{ price: 10 }, { price: 25 }],
    };
    expect(evaluateExpr('state.rate * 100', state)).toBe(10);
    expect(evaluateExpr('rate * 100', state)).toBe(10);
    expect(evaluateExpr('state["user"].profile["name"]', state)).toBe('Amos');
    expect(evaluateExpr('items[1].price', state)).toBe(25);
    expect(evaluateExpr('items[99]', state)).toBeNull();
    expect(evaluateExpr('items[-1]', state)).toBeNull();
    expect(evaluateExpr('missing.nested.key', state)).toBeNull();
    expect(
      evaluateExpr('item.price * (1 + state.rate) + index', {
        state: { rate: 0.1 },
        item: { price: 20 },
        index: 2,
      }),
    ).toBeCloseTo(24);
    expect(
      evaluateExpr('item.price + index + rate', { rate: 1 }, { item: { price: 10 }, index: 3 }),
    ).toBe(14);
  });

  it('extracts state refs and validates allowed keys', () => {
    const refs = extractStateRefs('state.total + tax + state["discount"] + item.x + index + state.nested.deep');
    expect(refs).toEqual(['total', 'tax', 'discount', 'nested']);

    expect(validateExpr('a + b', ['a', 'b', 'c'])).toEqual({ ok: true, stateRefs: ['a', 'b'] });
    const badRef = validateExpr('a + secret', ['a', 'b']);
    expect(badRef.ok).toBe(false);
    expect(badRef.error).toContain('secret');

    const syntaxErr = validateExpr('1 + * 2');
    expect(syntaxErr.ok).toBe(false);
    expect(syntaxErr.error).toBeTruthy();
  });
});

describe('cardExpr built-in helpers', () => {
  const rows = [
    { name: 'Beta', amount: 20, tags: ['ops', 'q1'], meta: { region: 'US' } },
    { name: 'Alpha', amount: 50, tags: ['sales'], meta: { region: 'EU' } },
    { name: 'Gamma', amount: 10, tags: ['ops'], meta: { region: 'US' } },
    { name: 'Delta', amount: null, tags: [], meta: { region: 'APAC' } },
  ];

  it('supports numeric aggregation and rounding helpers', () => {
    expect(evaluateExpr('sum([1, 2, 3, null])')).toBe(6);
    expect(evaluateExpr('sum(1, 2, 3)')).toBe(6);
    expect(evaluateExpr('sum([])')).toBe(0);
    expect(evaluateExpr('avg([10, 20, 30])')).toBe(20);
    expect(evaluateExpr('avg([])')).toBeNull();
    expect(evaluateExpr('min([5, -2, 9])')).toBe(-2);
    expect(evaluateExpr('min([])')).toBeNull();
    expect(evaluateExpr('max([5, -2, 9])')).toBe(9);
    expect(evaluateExpr('max([])')).toBeNull();
    expect(evaluateExpr('round(3.14159, 2)')).toBe(3.14);
    expect(evaluateExpr('round(1.005, 2)')).toBe(1.01);
    expect(evaluateExpr('round(-1.005, 2)')).toBe(-1.01);
    expect(evaluateExpr('round(2.5)')).toBe(3);
    expect(evaluateExpr('round(-2.5)')).toBe(-3);
    expect(evaluateExpr('round(-0.5)')).toBe(-1);
    expect(Object.is(evaluateExpr('round(-0.001, 2)'), 0)).toBe(true);
    expect(evaluateExpr('round(15, -1)')).toBe(20);
    expect(evaluateExpr('round(-15, -1)')).toBe(-20);
    expect(evaluateExpr('round(3.6)')).toBe(4);
    expect(evaluateExpr('floor(3.9)')).toBe(3);
    expect(evaluateExpr('ceil(3.1)')).toBe(4);
    expect(evaluateExpr('abs(-42)')).toBe(42);
    expect(evaluateExpr('clamp(15, 0, 10)')).toBe(10);
    expect(evaluateExpr('clamp(-5, 0, 10)')).toBe(0);
    expect(evaluateExpr('clamp(5, 10, 0)')).toBe(5);
  });

  it('supports collection helpers: len, count, pluck, filter, sortBy', () => {
    expect(evaluateExpr('len(rows)', { rows })).toBe(4);
    expect(evaluateExpr('count(rows)', { rows })).toBe(4);
    expect(evaluateExpr('count(null)')).toBe(0);
    expect(evaluateExpr('len("abc")')).toBe(3);
    expect(evaluateExpr('len(obj)', { obj: { a: 1, b: 2 } })).toBe(2);

    expect(evaluateExpr('pluck(rows, "name")', { rows })).toEqual(['Beta', 'Alpha', 'Gamma', 'Delta']);
    expect(evaluateExpr('pluck(rows, "meta.region")', { rows })).toEqual(['US', 'EU', 'US', 'APAC']);
    expect(evaluateExpr('sum(pluck(rows, "amount"))', { rows })).toBe(80);

    expect(
      evaluateExpr('pluck(filter(rows, "meta.region", "==", "US"), "name")', { rows }),
    ).toEqual(['Beta', 'Gamma']);
    expect(
      evaluateExpr('pluck(filter(rows, "amount", ">=", 20), "name")', { rows }),
    ).toEqual(['Beta', 'Alpha']);
    expect(
      evaluateExpr('pluck(filter(rows, "tags", "contains", "ops"), "name")', { rows }),
    ).toEqual(['Beta', 'Gamma']);
    expect(
      evaluateExpr('pluck(filter(rows, "name", "in", ["Alpha", "Delta"]), "name")', { rows }),
    ).toEqual(['Alpha', 'Delta']);
    expect(
      evaluateExpr('pluck(filter(rows, "name", "startsWith", "G"), "name")', { rows }),
    ).toEqual(['Gamma']);
    expect(
      evaluateExpr('pluck(filter(rows, "name", "endsWith", "ta"), "name")', { rows }),
    ).toEqual(['Beta', 'Delta']);

    // sortBy ascending/descending with nulls last and non-mutating
    expect(evaluateExpr('pluck(sortBy(rows, "amount", "asc"), "name")', { rows })).toEqual([
      'Gamma',
      'Beta',
      'Alpha',
      'Delta',
    ]);
    expect(evaluateExpr('pluck(sortBy(rows, "amount", "desc"), "name")', { rows })).toEqual([
      'Alpha',
      'Beta',
      'Gamma',
      'Delta',
    ]);
    expect(rows[0].name).toBe('Beta');
  });

  it('supports string, formatting, and coalesce helpers', () => {
    expect(evaluateExpr('lower("HeLLo")')).toBe('hello');
    expect(evaluateExpr('upper("HeLLo")')).toBe('HELLO');
    expect(evaluateExpr('trim("  hi  ")')).toBe('hi');
    expect(evaluateExpr('concat("a", "-", 2, null)')).toBe('a-2');
    expect(evaluateExpr('contains("hello world", "world")')).toBe(true);
    expect(evaluateExpr('contains("hello world", null)')).toBe(false);
    expect(evaluateExpr('filter(rows, "name", "contains", null)', { rows })).toEqual([]);
    expect(evaluateExpr('contains(obj, "a")', { obj: { a: 1 } })).toBe(true);
    expect(evaluateExpr('contains(obj, "b")', { obj: { a: 1 } })).toBe(false);
    expect(evaluateExpr('contains(obj, "toString")', { obj: { a: 1 } })).toBe(false);
    expect(evaluateExpr('contains(obj, "__proto__")', { obj: { a: 1 } })).toBe(false);
    expect(
      evaluateExpr('pluck(filter(rows, "meta", "contains", "region"), "name")', { rows }),
    ).toEqual(['Beta', 'Alpha', 'Gamma', 'Delta']);
    expect(evaluateExpr('contains([1, 2, 3], 2)')).toBe(true);
    expect(evaluateExpr('contains([1, 2, 3], 4)')).toBe(false);
    expect(evaluateExpr('startsWith("cognitrix", "cog")')).toBe(true);
    expect(evaluateExpr('endsWith("cognitrix", "trix")')).toBe(true);

    expect(evaluateExpr('fmtCurrency(1234.5)')).toBe('$1,234.50');
    expect(evaluateExpr('fmtCurrency(1234.5, "EUR", 0)')).toBe('€1,235');
    expect(evaluateExpr('fmtCurrency(null)')).toBe('');
    expect(evaluateExpr('fmtPercent(0.125, 1)')).toBe('12.5%');
    expect(evaluateExpr('fmtPercent(0.125)')).toBe('12.5%');
    expect(evaluateExpr('fmtPercent(null)')).toBe('');
    expect(evaluateExpr('fmtNumber(12345.678, 2)')).toBe('12,345.68');
    expect(evaluateExpr('fmtNumber(12345.678)')).toBe('12,345.678');
    expect(evaluateExpr('fmtCompact(1500)')).toBe('1.5K');
    expect(evaluateExpr('fmtCompact(null)')).toBe('');

    expect(evaluateExpr('coalesce(null, missing, 0, "later")', {})).toBe(0);
    expect(evaluateExpr('coalesce(null, false, true)')).toBe(false);
    expect(evaluateExpr('coalesce(null, null)')).toBeNull();
  });
});

describe('cardExpr security, prototype blocking, and DoS bounds', () => {
  it('blocks all BLOCKED_KEYS and __* identifiers/properties statically and dynamically', () => {
    for (const key of BLOCKED_KEYS) {
      expect(() => parseExpr(key)).toThrow(CardExprError);
      expect(() => parseExpr(`state.${key}`)).toThrow(CardExprError);
      expect(() => parseExpr(`state["${key}"]`)).toThrow(CardExprError);
      expect(() => evaluateExpr('state[k]', { k: key })).toThrow(CardExprError);
    }

    expect(() => parseExpr('__custom')).toThrow(CardExprError);
    expect(() => parseExpr('obj.__secret')).toThrow(CardExprError);
    expect(() => parseExpr('obj["__secret"]')).toThrow(CardExprError);
    expect(() => evaluateExpr('obj[k]', { obj: { a: 1 }, k: '__secret' })).toThrow(CardExprError);
    expect(() => evaluateExpr('pluck(rows, "__proto__")', { rows: [{ a: 1 }] })).toThrow(CardExprError);
    expect(() => evaluateExpr('filter(rows, "a.__class__", "==", 1)', { rows: [] })).toThrow(CardExprError);
    expect(() => evaluateExpr('sortBy(rows, "constructor")', { rows: [] })).toThrow(CardExprError);
  });

  it('prevents Object.prototype traversal and arbitrary function calls', () => {
    // Inherited properties like toString / valueOf / hasOwnProperty return null (not functions)
    expect(evaluateExpr('obj.toString', { obj: { a: 1 } })).toBeNull();
    expect(evaluateExpr('obj.valueOf', { obj: { a: 1 } })).toBeNull();
    expect(evaluateExpr('obj.hasOwnProperty', { obj: { a: 1 } })).toBeNull();
    expect(evaluateExpr('state.toString', { a: 1 })).toBeNull();

    // Unknown built-ins & prototype methods on builtin table rejected
    expect(() => parseExpr('toString()')).toThrow(CardExprError);
    expect(() => parseExpr('eval("1+1")')).toThrow(CardExprError);
    expect(() => parseExpr('Function("return 1")')).toThrow(CardExprError);
    expect(() => parseExpr('state.fn()')).toThrow(CardExprError);
    expect(() => parseExpr('(sum)(1, 2)')).toThrow(CardExprError);
    expect(() => parseExpr('a = 1')).toThrow(CardExprError);
    expect(() => parseExpr('1; 2')).toThrow(CardExprError);
  });

  it('enforces MAX_EXPR_LENGTH, MAX_AST_DEPTH, MAX_AST_NODES, MAX_EVAL_STEPS, and MAX_OUTPUT_CHARS', () => {
    expect(() => parseExpr('1'.repeat(MAX_EXPR_LENGTH + 1))).toThrow(CardExprError);

    const deepParens = '('.repeat(MAX_AST_DEPTH + 1) + '1' + ')'.repeat(MAX_AST_DEPTH + 1);
    expect(() => parseExpr(deepParens)).toThrow(CardExprError);

    const deepChain = Array.from({ length: MAX_AST_DEPTH + 2 }, () => '1').join('+');
    expect(() => parseExpr(deepChain)).toThrow(CardExprError);

    const manyNodes = '[' + Array.from({ length: MAX_AST_NODES + 1 }, () => '1').join(',') + ']';
    expect(() => parseExpr(manyNodes)).toThrow(CardExprError);

    const hugeArr = Array.from({ length: MAX_EVAL_STEPS + 10 }, (_, i) => i);
    expect(() => evaluateExpr('sum(arr)', { arr: hugeArr })).toThrow(CardExprError);

    const chunk = 'x'.repeat(2_500);
    expect(() => evaluateExpr('a + b', { a: chunk, b: chunk })).toThrow(CardExprError);
    expect(() => evaluateExpr('concat(a, b)', { a: chunk, b: chunk })).toThrow(CardExprError);
    expect(MAX_OUTPUT_CHARS).toBe(4_000);
  });

  it('supports evaluateDerived topological order, cycle resilience, and safeEvaluateExpr', () => {
    const base = { price: 100, qty: 3, taxRate: 0.1 };
    const result = evaluateDerived(base, {
      grandTotal: 'subtotal + tax',
      tax: 'subtotal * taxRate',
      subtotal: 'price * qty',
      label: 'fmtCurrency(grandTotal)',
      badExpr: '1 + * 2',
      cycleA: 'cycleB + 1',
      cycleB: 'cycleA + 1',
      afterCycle: 'coalesce(cycleA, 99)',
    });

    // Does not mutate base
    expect(Object.keys(base)).toEqual(['price', 'qty', 'taxRate']);
    expect(result.subtotal).toBe(300);
    expect(result.tax).toBe(30);
    expect(result.grandTotal).toBe(330);
    expect(result.label).toBe('$330.00');
    expect(result.badExpr).toBeNull();
    expect(result.cycleA).toBeNull();
    expect(result.cycleB).toBeNull();
    expect(result.afterCycle).toBe(99);

    expect(safeEvaluateExpr('1 + * 2', {}, 'fallback')).toBe('fallback');
    expect(safeEvaluateExpr('1 / 0', {}, 'fallback')).toBeNull();
    expect(safeEvaluateExpr('a + 1', { a: 4 }, 0)).toBe(5);
  });
});
