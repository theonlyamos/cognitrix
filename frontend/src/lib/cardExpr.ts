// Zero-eval Pratt expression parser and evaluator for Cognitrix Intelligent UI cards.
// Exact 1:1 mirror of cognitrix/cards/expr.py: zero eval, zero new Function, zero user regexes.

export const MAX_EXPR_LENGTH = 512;
export const MAX_AST_DEPTH = 16;
export const MAX_AST_NODES = 128;
export const MAX_EVAL_STEPS = 2_000;
export const MAX_OUTPUT_CHARS = 4_000;

export const BLOCKED_KEYS: ReadonlySet<string> = new Set([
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
]);

export class CardExprError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'CardExprError';
  }
}

export type ExprValue =
  | null
  | boolean
  | number
  | string
  | ExprValue[]
  | { [key: string]: ExprValue };

export interface ExprContext {
  state?: Record<string, unknown>;
  item?: unknown;
  index?: number;
}

export type UnaryOp = '-' | '+' | '!';
export type BinaryOp =
  | '||'
  | '&&'
  | '=='
  | '!='
  | '<'
  | '<='
  | '>'
  | '>='
  | '+'
  | '-'
  | '*'
  | '/'
  | '%';

export type ExprAst =
  | { kind: 'literal'; value: null | boolean | number | string }
  | { kind: 'ident'; name: string }
  | { kind: 'array'; elements: ExprAst[] }
  | { kind: 'unary'; op: UnaryOp; operand: ExprAst }
  | { kind: 'binary'; op: BinaryOp; left: ExprAst; right: ExprAst }
  | { kind: 'ternary'; condition: ExprAst; consequent: ExprAst; alternate: ExprAst }
  | { kind: 'member'; object: ExprAst; property: string }
  | { kind: 'index'; object: ExprAst; index: ExprAst }
  | { kind: 'call'; callee: string; args: ExprAst[] };

export interface ExprValidationResult {
  ok: boolean;
  error?: string;
  stateRefs: string[];
}

const maybeObjectHasOwn = (
  Object as unknown as { hasOwn?: (target: object, key: PropertyKey) => boolean }
).hasOwn;
const objectHasOwn: (target: object, key: PropertyKey) => boolean =
  typeof maybeObjectHasOwn === 'function'
    ? maybeObjectHasOwn
    : (target, key) => Object.prototype.hasOwnProperty.call(target, key);

export function isBlockedKey(key: string): boolean {
  return BLOCKED_KEYS.has(key) || key.startsWith('__');
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) return false;
  const proto = Object.getPrototypeOf(value);
  return proto === Object.prototype || proto === null;
}

function normalizeZero(n: number): number {
  return Object.is(n, -0) ? 0 : n;
}

function isFiniteNumber(v: unknown): v is number {
  return typeof v === 'number' && Number.isFinite(v);
}

function isDigit(code: number): boolean {
  return code >= 48 && code <= 57;
}

function isIdentStart(code: number): boolean {
  return (code >= 65 && code <= 90) || (code >= 97 && code <= 122) || code === 95;
}

function isIdentPart(code: number): boolean {
  return isIdentStart(code) || isDigit(code);
}

function isHexDigit(code: number): boolean {
  return (
    (code >= 48 && code <= 57) ||
    (code >= 65 && code <= 70) ||
    (code >= 97 && code <= 102)
  );
}

function isWhitespace(code: number): boolean {
  return code === 32 || code === 9 || code === 10 || code === 13;
}

function isIsoCurrencyCode(s: string): boolean {
  if (s.length !== 3) return false;
  for (let i = 0; i < 3; i += 1) {
    const code = s.charCodeAt(i);
    if (code < 65 || code > 90) return false;
  }
  return true;
}

// ---------------------------------------------------------------------------
// Lexer (hand-written character scanner, zero regexes)
// ---------------------------------------------------------------------------

type TokenKind = 'number' | 'string' | 'ident' | 'op' | 'punct' | 'eof';

interface Token {
  kind: TokenKind;
  value: string;
  numValue?: number;
  pos: number;
}

function tokenize(source: string): Token[] {
  if (typeof source !== 'string') {
    throw new CardExprError('Expression must be a string');
  }
  if (source.length > MAX_EXPR_LENGTH) {
    throw new CardExprError(`Expression exceeds maximum length of ${MAX_EXPR_LENGTH} characters`);
  }

  const tokens: Token[] = [];
  let i = 0;
  const len = source.length;

  while (i < len) {
    const code = source.charCodeAt(i);

    if (isWhitespace(code)) {
      i += 1;
      continue;
    }

    // Numbers: 123, 12.34, .5, 1e5, 1.5e-2
    if (isDigit(code) || (code === 46 && i + 1 < len && isDigit(source.charCodeAt(i + 1)))) {
      const start = i;
      let seenDot = false;
      while (i < len && isDigit(source.charCodeAt(i))) i += 1;
      if (i < len && source.charCodeAt(i) === 46) {
        seenDot = true;
        i += 1;
        if (i >= len || !isDigit(source.charCodeAt(i))) {
          throw new CardExprError(`Malformed number literal at position ${start}`);
        }
        while (i < len && isDigit(source.charCodeAt(i))) i += 1;
      }
      if (i < len && (source.charCodeAt(i) === 101 || source.charCodeAt(i) === 69)) {
        i += 1;
        if (i < len && (source.charCodeAt(i) === 43 || source.charCodeAt(i) === 45)) {
          i += 1;
        }
        if (i >= len || !isDigit(source.charCodeAt(i))) {
          throw new CardExprError(`Malformed exponent in number literal at position ${start}`);
        }
        while (i < len && isDigit(source.charCodeAt(i))) i += 1;
      }
      if (i < len && source.charCodeAt(i) === 46 && seenDot) {
        throw new CardExprError(`Malformed number literal at position ${start}`);
      }
      if (i < len && isIdentStart(source.charCodeAt(i))) {
        throw new CardExprError(`Invalid identifier immediately after number at position ${i}`);
      }
      const raw = source.slice(start, i);
      const numValue = Number(raw);
      if (!Number.isFinite(numValue)) {
        throw new CardExprError(`Number literal out of range at position ${start}`);
      }
      tokens.push({ kind: 'number', value: raw, numValue: normalizeZero(numValue), pos: start });
      continue;
    }

    // Strings: '...' or "..."
    if (code === 34 || code === 39) {
      const quote = code;
      const start = i;
      i += 1;
      let out = '';
      let closed = false;
      while (i < len) {
        const ch = source.charCodeAt(i);
        if (ch === quote) {
          i += 1;
          closed = true;
          break;
        }
        if (ch === 92) {
          i += 1;
          if (i >= len) throw new CardExprError(`Unterminated string escape at position ${start}`);
          const esc = source.charCodeAt(i);
          i += 1;
          switch (esc) {
            case 110: out += '\n'; break; // n
            case 114: out += '\r'; break; // r
            case 116: out += '\t'; break; // t
            case 92: out += '\\'; break;  // \
            case 39: out += "'"; break;   // '
            case 34: out += '"'; break;   // "
            case 47: out += '/'; break;   // /
            case 48: out += '\0'; break;  // 0
            case 117: {                   // uXXXX
              if (i + 4 > len) {
                throw new CardExprError(`Invalid unicode escape at position ${i - 2}`);
              }
              let hex = '';
              for (let h = 0; h < 4; h += 1) {
                const hc = source.charCodeAt(i + h);
                if (!isHexDigit(hc)) {
                  throw new CardExprError(`Invalid unicode escape at position ${i - 2}`);
                }
                hex += source[i + h];
              }
              out += String.fromCharCode(parseInt(hex, 16));
              i += 4;
              break;
            }
            default:
              throw new CardExprError(`Unsupported escape sequence "\\${source[i - 1]}" at position ${i - 2}`);
          }
          continue;
        }
        if (ch === 10 || ch === 13) {
          throw new CardExprError(`Unterminated string literal at position ${start}`);
        }
        out += source[i];
        i += 1;
      }
      if (!closed) {
        throw new CardExprError(`Unterminated string literal at position ${start}`);
      }
      tokens.push({ kind: 'string', value: out, pos: start });
      continue;
    }

    // Identifiers and keywords
    if (isIdentStart(code)) {
      const start = i;
      i += 1;
      while (i < len && isIdentPart(source.charCodeAt(i))) i += 1;
      tokens.push({ kind: 'ident', value: source.slice(start, i), pos: start });
      continue;
    }

    // Two-character operators
    const two = i + 1 < len ? source.slice(i, i + 2) : '';
    if (two === '||' || two === '&&' || two === '==' || two === '!=' || two === '<=' || two === '>=') {
      // Reject === / !== explicitly
      if ((two === '==' || two === '!=') && i + 2 < len && source.charCodeAt(i + 2) === 61) {
        throw new CardExprError(`Unsupported operator "${two}=" at position ${i}; use "${two}"`);
      }
      tokens.push({ kind: 'op', value: two, pos: i });
      i += 2;
      continue;
    }

    // Single-character operators
    const ch = source[i];
    if (ch === '+' || ch === '-' || ch === '*' || ch === '/' || ch === '%' || ch === '!' || ch === '<' || ch === '>') {
      tokens.push({ kind: 'op', value: ch, pos: i });
      i += 1;
      continue;
    }

    // Punctuation
    if (ch === '(' || ch === ')' || ch === '[' || ch === ']' || ch === '.' || ch === ',' || ch === '?' || ch === ':') {
      tokens.push({ kind: 'punct', value: ch, pos: i });
      i += 1;
      continue;
    }

    throw new CardExprError(`Unexpected character "${ch}" at position ${i}`);
  }

  tokens.push({ kind: 'eof', value: '', pos: len });
  return tokens;
}

// ---------------------------------------------------------------------------
// Built-in function table (null-prototype object)
// ---------------------------------------------------------------------------

class EvalState {
  steps = 0;

  step(count = 1): void {
    this.steps += count;
    if (this.steps > MAX_EVAL_STEPS) {
      throw new CardExprError(`Expression exceeded maximum evaluation steps (${MAX_EVAL_STEPS})`);
    }
  }
}

type BuiltinFn = (args: ExprValue[], ev: EvalState) => ExprValue;

function checkOutputLength(s: string): string {
  if (s.length > MAX_OUTPUT_CHARS) {
    throw new CardExprError(`Expression output exceeded maximum length of ${MAX_OUTPUT_CHARS} characters`);
  }
  return s;
}

function sanitizeValue(value: unknown, ev?: EvalState, depth = 0): ExprValue {
  if (value === null || value === undefined) return null;
  if (typeof value === 'boolean') return value;
  if (typeof value === 'number') return Number.isFinite(value) ? normalizeZero(value) : null;
  if (typeof value === 'string') return value;
  if (depth > 32) return null;
  if (Array.isArray(value)) {
    const out: ExprValue[] = [];
    for (let i = 0; i < value.length; i += 1) {
      if (ev) ev.step();
      out.push(sanitizeValue(value[i], ev, depth + 1));
    }
    return out;
  }
  if (isPlainObject(value)) {
    const out: { [key: string]: ExprValue } = {};
    for (const key of Object.keys(value)) {
      if (isBlockedKey(key)) continue;
      if (ev) ev.step();
      out[key] = sanitizeValue(value[key], ev, depth + 1);
    }
    return out;
  }
  return null;
}

function isTruthy(value: ExprValue): boolean {
  if (value === null || value === false || value === 0 || value === '') return false;
  if (typeof value === 'number') return !Number.isNaN(value) && value !== 0;
  if (Array.isArray(value)) return value.length > 0;
  if (isPlainObject(value)) return Object.keys(value).length > 0;
  return Boolean(value);
}

function valuesEqual(a: ExprValue, b: ExprValue, ev: EvalState): boolean {
  ev.step();
  if (a === b) return true;
  if (a === null || b === null) return false;
  if (typeof a !== typeof b) return false;
  if (Array.isArray(a) && Array.isArray(b)) {
    if (a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) {
      if (!valuesEqual(a[i], b[i], ev)) return false;
    }
    return true;
  }
  if (isPlainObject(a) && isPlainObject(b)) {
    const keysA = Object.keys(a);
    const keysB = Object.keys(b);
    if (keysA.length !== keysB.length) return false;
    for (const k of keysA) {
      if (!objectHasOwn(b, k)) return false;
      if (!valuesEqual(a[k], b[k], ev)) return false;
    }
    return true;
  }
  return false;
}

function compareOrder(a: ExprValue, b: ExprValue, op: '<' | '<=' | '>' | '>='): boolean {
  if (isFiniteNumber(a) && isFiniteNumber(b)) {
    switch (op) {
      case '<': return a < b;
      case '<=': return a <= b;
      case '>': return a > b;
      case '>=': return a >= b;
    }
  }
  if (typeof a === 'string' && typeof b === 'string') {
    switch (op) {
      case '<': return a < b;
      case '<=': return a <= b;
      case '>': return a > b;
      case '>=': return a >= b;
    }
  }
  return false;
}

function valueToString(v: ExprValue): string {
  if (v === null) return '';
  if (typeof v === 'string') return v;
  if (typeof v === 'number' || typeof v === 'boolean') return String(v);
  try {
    return JSON.stringify(v);
  } catch {
    return '';
  }
}

function collectNumbers(args: ExprValue[], ev: EvalState): number[] {
  const source: ExprValue[] = args.length === 1 && Array.isArray(args[0]) ? args[0] : args;
  const nums: number[] = [];
  for (let i = 0; i < source.length; i += 1) {
    ev.step();
    const item = source[i];
    if (isFiniteNumber(item)) nums.push(item);
  }
  return nums;
}

function roundNumber(n: number, digits: number): number {
  const d = Math.min(Math.max(Math.trunc(digits), -12), 12);
  const sign = n < 0 ? -1 : 1;
  const abs = Math.abs(n);
  if (d === 0) {
    return normalizeZero(sign * Math.round(abs));
  }
  if (d > 0) {
    const factor = 10 ** d;
    if (!Number.isFinite(factor) || factor === 0) return normalizeZero(n);
    const scaled = abs * factor;
    if (!Number.isFinite(scaled)) return normalizeZero(n);
    return normalizeZero((sign * Math.round(scaled + Number.EPSILON * Math.max(1, scaled))) / factor);
  }
  const divisor = 10 ** (-d);
  if (!Number.isFinite(divisor) || divisor === 0) return normalizeZero(n);
  const scaled = abs / divisor;
  return normalizeZero(sign * Math.round(scaled + Number.EPSILON * Math.max(1, scaled)) * divisor);
}

function readFieldPath(target: ExprValue, field: ExprValue, ev: EvalState): ExprValue {
  if (field === null || field === '') return target;
  if (typeof field !== 'string') {
    throw new CardExprError('Field name must be a string');
  }
  const segments = field.split('.');
  let current: ExprValue = target;
  for (let i = 0; i < segments.length; i += 1) {
    ev.step();
    const seg = segments[i];
    if (!seg) return null;
    if (isBlockedKey(seg)) {
      throw new CardExprError(`Access to blocked key "${seg}" is not allowed`);
    }
    if (isPlainObject(current) && objectHasOwn(current, seg)) {
      current = current[seg];
    } else {
      return null;
    }
  }
  return current;
}

function lenValue(val: ExprValue): number {
  if (val === null) return 0;
  if (typeof val === 'string' || Array.isArray(val)) return val.length;
  if (isPlainObject(val)) return Object.keys(val).length;
  return 0;
}

function createBuiltins(): Record<string, BuiltinFn> {
  const table: Record<string, BuiltinFn> = Object.create(null) as Record<string, BuiltinFn>;

  table.sum = (args, ev) => {
    const nums = collectNumbers(args, ev);
    let total = 0;
    for (let i = 0; i < nums.length; i += 1) total += nums[i];
    return Number.isFinite(total) ? normalizeZero(total) : null;
  };

  table.avg = (args, ev) => {
    const nums = collectNumbers(args, ev);
    if (nums.length === 0) return null;
    let total = 0;
    for (let i = 0; i < nums.length; i += 1) total += nums[i];
    const res = total / nums.length;
    return Number.isFinite(res) ? normalizeZero(res) : null;
  };

  table.min = (args, ev) => {
    const nums = collectNumbers(args, ev);
    if (nums.length === 0) return null;
    let best = nums[0];
    for (let i = 1; i < nums.length; i += 1) {
      if (nums[i] < best) best = nums[i];
    }
    return normalizeZero(best);
  };

  table.max = (args, ev) => {
    const nums = collectNumbers(args, ev);
    if (nums.length === 0) return null;
    let best = nums[0];
    for (let i = 1; i < nums.length; i += 1) {
      if (nums[i] > best) best = nums[i];
    }
    return normalizeZero(best);
  };

  table.round = (args) => {
    const n = args[0] ?? null;
    if (!isFiniteNumber(n)) return null;
    const digits = args.length > 1 && isFiniteNumber(args[1]) ? args[1] : 0;
    return roundNumber(n, digits);
  };

  table.floor = (args) => {
    const n = args[0] ?? null;
    return isFiniteNumber(n) ? normalizeZero(Math.floor(n)) : null;
  };

  table.ceil = (args) => {
    const n = args[0] ?? null;
    return isFiniteNumber(n) ? normalizeZero(Math.ceil(n)) : null;
  };

  table.abs = (args) => {
    const n = args[0] ?? null;
    return isFiniteNumber(n) ? normalizeZero(Math.abs(n)) : null;
  };

  table.clamp = (args) => {
    const n = args[0] ?? null;
    const lo = args[1] ?? null;
    const hi = args[2] ?? null;
    if (!isFiniteNumber(n) || !isFiniteNumber(lo) || !isFiniteNumber(hi)) return null;
    const low = lo <= hi ? lo : hi;
    const high = lo <= hi ? hi : lo;
    return normalizeZero(Math.min(high, Math.max(low, n)));
  };

  table.len = (args) => lenValue(args[0] ?? null);

  table.count = (args) => lenValue(args[0] ?? null);

  table.pluck = (args, ev) => {
    const arr = args[0] ?? null;
    const field = args[1] ?? null;
    if (typeof field !== 'string') {
      throw new CardExprError('pluck() requires a string field name');
    }
    // Validate blocked segments even on empty arrays
    for (const seg of field.split('.')) {
      if (seg && isBlockedKey(seg)) {
        throw new CardExprError(`Access to blocked key "${seg}" is not allowed`);
      }
    }
    if (!Array.isArray(arr)) return [];
    const out: ExprValue[] = [];
    for (let i = 0; i < arr.length; i += 1) {
      ev.step();
      out.push(readFieldPath(arr[i], field, ev));
    }
    return out;
  };

  table.filter = (args, ev) => {
    const arr = args[0] ?? null;
    const field = args[1] ?? null;
    const op = args[2] ?? null;
    const target = args[3] ?? null;

    if (typeof op !== 'string') {
      throw new CardExprError('filter() requires a string operator');
    }
    if (typeof field === 'string') {
      for (const seg of field.split('.')) {
        if (seg && isBlockedKey(seg)) {
          throw new CardExprError(`Access to blocked key "${seg}" is not allowed`);
        }
      }
    } else if (field !== null) {
      throw new CardExprError('filter() field must be a string or null');
    }

    const validOps = new Set(['==', '!=', '<', '<=', '>', '>=', 'contains', 'in', 'startsWith', 'endsWith']);
    if (!validOps.has(op)) {
      throw new CardExprError(`Unsupported filter operator "${op}"`);
    }
    if (!Array.isArray(arr)) return [];

    const out: ExprValue[] = [];
    for (let i = 0; i < arr.length; i += 1) {
      ev.step();
      const entry = arr[i];
      const fieldVal = readFieldPath(entry, field, ev);
      let matched = false;
      switch (op) {
        case '==':
          matched = valuesEqual(fieldVal, target, ev);
          break;
        case '!=':
          matched = !valuesEqual(fieldVal, target, ev);
          break;
        case '<':
        case '<=':
        case '>':
        case '>=':
          matched = compareOrder(fieldVal, target, op);
          break;
        case 'contains':
          if (Array.isArray(fieldVal)) {
            for (let j = 0; j < fieldVal.length; j += 1) {
              if (valuesEqual(fieldVal[j], target, ev)) {
                matched = true;
                break;
              }
            }
          } else if (typeof fieldVal === 'string') {
            matched = target !== null && target !== undefined && fieldVal.includes(valueToString(target));
          } else if (isPlainObject(fieldVal) && typeof target === 'string' && !isBlockedKey(target)) {
            matched = objectHasOwn(fieldVal, target);
          }
          break;
        case 'in':
          if (Array.isArray(target)) {
            for (let j = 0; j < target.length; j += 1) {
              if (valuesEqual(fieldVal, target[j], ev)) {
                matched = true;
                break;
              }
            }
          } else if (typeof target === 'string' && typeof fieldVal === 'string') {
            matched = target.includes(fieldVal);
          }
          break;
        case 'startsWith':
          matched = typeof fieldVal === 'string' && typeof target === 'string' && fieldVal.startsWith(target);
          break;
        case 'endsWith':
          matched = typeof fieldVal === 'string' && typeof target === 'string' && fieldVal.endsWith(target);
          break;
      }
      if (matched) out.push(entry);
    }
    return out;
  };

  table.sortBy = (args, ev) => {
    const arr = args[0] ?? null;
    const field = args[1] ?? null;
    const dirRaw = args.length > 2 ? args[2] : 'asc';

    if (typeof field === 'string') {
      for (const seg of field.split('.')) {
        if (seg && isBlockedKey(seg)) {
          throw new CardExprError(`Access to blocked key "${seg}" is not allowed`);
        }
      }
    } else if (field !== null) {
      throw new CardExprError('sortBy() field must be a string or null');
    }

    const dir = typeof dirRaw === 'string' ? dirRaw.toLowerCase() : 'asc';
    if (dir !== 'asc' && dir !== 'desc') {
      throw new CardExprError(`sortBy() direction must be "asc" or "desc", got "${String(dirRaw)}"`);
    }

    if (!Array.isArray(arr)) return [];

    // Pre-extract sort keys with original index for stability and bounded step counting
    const decorated = arr.map((item, idx) => {
      ev.step();
      return { item, key: readFieldPath(item, field, ev), idx };
    });

    const mult = dir === 'desc' ? -1 : 1;
    decorated.sort((a, b) => {
      ev.step();
      const ka = a.key;
      const kb = b.key;
      if (ka === null && kb === null) return a.idx - b.idx;
      if (ka === null) return 1;
      if (kb === null) return -1;
      if (isFiniteNumber(ka) && isFiniteNumber(kb)) {
        if (ka !== kb) return (ka - kb) * mult;
        return a.idx - b.idx;
      }
      if (typeof ka === 'string' && typeof kb === 'string') {
        if (ka !== kb) return (ka < kb ? -1 : 1) * mult;
        return a.idx - b.idx;
      }
      if (typeof ka === 'boolean' && typeof kb === 'boolean') {
        if (ka !== kb) return ((ka ? 1 : 0) - (kb ? 1 : 0)) * mult;
        return a.idx - b.idx;
      }
      const sa = valueToString(ka);
      const sb = valueToString(kb);
      if (sa !== sb) return (sa < sb ? -1 : 1) * mult;
      return a.idx - b.idx;
    });

    return decorated.map((d) => d.item);
  };

  table.lower = (args) => {
    const val = args[0] ?? null;
    return checkOutputLength(valueToString(val).toLowerCase());
  };

  table.upper = (args) => {
    const val = args[0] ?? null;
    return checkOutputLength(valueToString(val).toUpperCase());
  };

  table.trim = (args) => {
    const val = args[0] ?? null;
    return checkOutputLength(valueToString(val).trim());
  };

  table.concat = (args, ev) => {
    let out = '';
    for (let i = 0; i < args.length; i += 1) {
      ev.step();
      const arg = args[i];
      if (Array.isArray(arg)) {
        for (let j = 0; j < arg.length; j += 1) {
          ev.step();
          out += valueToString(arg[j]);
          checkOutputLength(out);
        }
      } else {
        out += valueToString(arg);
        checkOutputLength(out);
      }
    }
    return out;
  };

  table.contains = (args, ev) => {
    const haystack = args[0] ?? null;
    const needle = args[1] ?? null;
    if (Array.isArray(haystack)) {
      for (let i = 0; i < haystack.length; i += 1) {
        if (valuesEqual(haystack[i], needle, ev)) return true;
      }
      return false;
    }
    if (typeof haystack === 'string') {
      if (needle === null || needle === undefined) return false;
      return haystack.includes(valueToString(needle));
    }
    if (isPlainObject(haystack) && typeof needle === 'string' && !isBlockedKey(needle)) {
      return objectHasOwn(haystack, needle);
    }
    return false;
  };

  table.startsWith = (args) => {
    const s = args[0] ?? null;
    const prefix = args[1] ?? null;
    return typeof s === 'string' && typeof prefix === 'string' && s.startsWith(prefix);
  };

  table.endsWith = (args) => {
    const s = args[0] ?? null;
    const suffix = args[1] ?? null;
    return typeof s === 'string' && typeof suffix === 'string' && s.endsWith(suffix);
  };

  table.fmtCurrency = (args) => {
    const n = args[0] ?? null;
    if (!isFiniteNumber(n)) return '';
    const rawCur = args.length > 1 && typeof args[1] === 'string' ? args[1].trim().toUpperCase() : 'USD';
    const currency = isIsoCurrencyCode(rawCur) ? rawCur : 'USD';
    const digits = args.length > 2 && isFiniteNumber(args[2])
      ? Math.min(Math.max(Math.trunc(args[2]), 0), 6)
      : 2;
    try {
      return checkOutputLength(
        new Intl.NumberFormat('en-US', {
          style: 'currency',
          currency,
          minimumFractionDigits: digits,
          maximumFractionDigits: digits,
        }).format(n),
      );
    } catch {
      return checkOutputLength(`${currency} ${n.toFixed(digits)}`);
    }
  };

  table.fmtPercent = (args) => {
    const n = args[0] ?? null;
    if (!isFiniteNumber(n)) return '';
    const digits = args.length > 1 && isFiniteNumber(args[1])
      ? Math.min(Math.max(Math.trunc(args[1]), 0), 6)
      : 1;
    const pct = roundNumber(n * 100, digits);
    return checkOutputLength(`${pct.toFixed(digits)}%`);
  };

  table.fmtNumber = (args) => {
    const n = args[0] ?? null;
    if (!isFiniteNumber(n)) return '';
    if (args.length > 1 && isFiniteNumber(args[1])) {
      const digits = Math.min(Math.max(Math.trunc(args[1]), 0), 10);
      return checkOutputLength(
        new Intl.NumberFormat('en-US', {
          minimumFractionDigits: digits,
          maximumFractionDigits: digits,
        }).format(n),
      );
    }
    return checkOutputLength(
      new Intl.NumberFormat('en-US', {
        maximumFractionDigits: 4,
      }).format(n),
    );
  };

  table.fmtCompact = (args) => {
    const n = args[0] ?? null;
    if (!isFiniteNumber(n)) return '';
    return checkOutputLength(
      new Intl.NumberFormat('en-US', {
        notation: 'compact',
        maximumFractionDigits: 1,
      }).format(n),
    );
  };

  table.coalesce = (args, ev) => {
    for (let i = 0; i < args.length; i += 1) {
      ev.step();
      if (args[i] !== null) return args[i];
    }
    return null;
  };

  return table;
}

const BUILTINS = createBuiltins();

// ---------------------------------------------------------------------------
// Pratt Parser
// ---------------------------------------------------------------------------

const BINARY_PRECEDENCE: Record<BinaryOp, number> = {
  '||': 1,
  '&&': 2,
  '==': 3,
  '!=': 3,
  '<': 4,
  '<=': 4,
  '>': 4,
  '>=': 4,
  '+': 5,
  '-': 5,
  '*': 6,
  '/': 6,
  '%': 6,
};

function isBinaryOp(value: string): value is BinaryOp {
  return objectHasOwn(BINARY_PRECEDENCE, value);
}

class Parser {
  private pos = 0;
  private nodeCount = 0;

  constructor(private readonly tokens: Token[]) {}

  parse(): ExprAst {
    if (this.peek().kind === 'eof') {
      throw new CardExprError('Empty expression');
    }
    const ast = this.parseTernary(1);
    if (this.peek().kind !== 'eof') {
      const extra = this.peek();
      throw new CardExprError(`Unexpected token "${extra.value}" at position ${extra.pos}`);
    }
    this.verifyTreeDepth(ast, 1);
    return ast;
  }

  private peek(): Token {
    return this.tokens[this.pos];
  }

  private advance(): Token {
    const tok = this.tokens[this.pos];
    if (this.pos < this.tokens.length - 1) this.pos += 1;
    return tok;
  }

  private checkDepth(depth: number): void {
    if (depth > MAX_AST_DEPTH) {
      throw new CardExprError(`Expression exceeds maximum AST depth of ${MAX_AST_DEPTH}`);
    }
  }

  private alloc<T extends ExprAst>(node: T): T {
    this.nodeCount += 1;
    if (this.nodeCount > MAX_AST_NODES) {
      throw new CardExprError(`Expression exceeds maximum AST node count of ${MAX_AST_NODES}`);
    }
    return node;
  }

  private verifyTreeDepth(node: ExprAst, depth: number): void {
    this.checkDepth(depth);
    switch (node.kind) {
      case 'literal':
      case 'ident':
        return;
      case 'array':
        for (const el of node.elements) this.verifyTreeDepth(el, depth + 1);
        return;
      case 'unary':
        this.verifyTreeDepth(node.operand, depth + 1);
        return;
      case 'binary':
        this.verifyTreeDepth(node.left, depth + 1);
        this.verifyTreeDepth(node.right, depth + 1);
        return;
      case 'ternary':
        this.verifyTreeDepth(node.condition, depth + 1);
        this.verifyTreeDepth(node.consequent, depth + 1);
        this.verifyTreeDepth(node.alternate, depth + 1);
        return;
      case 'member':
        this.verifyTreeDepth(node.object, depth + 1);
        return;
      case 'index':
        this.verifyTreeDepth(node.object, depth + 1);
        this.verifyTreeDepth(node.index, depth + 1);
        return;
      case 'call':
        for (const arg of node.args) this.verifyTreeDepth(arg, depth + 1);
        return;
    }
  }

  private parseTernary(depth: number): ExprAst {
    this.checkDepth(depth);
    const condition = this.parseBinary(1, depth);
    if (this.peek().kind === 'punct' && this.peek().value === '?') {
      this.advance();
      const consequent = this.parseTernary(depth + 1);
      const colon = this.peek();
      if (colon.kind !== 'punct' || colon.value !== ':') {
        throw new CardExprError(`Expected ":" in ternary expression at position ${colon.pos}`);
      }
      this.advance();
      const alternate = this.parseTernary(depth + 1);
      return this.alloc({ kind: 'ternary', condition, consequent, alternate });
    }
    return condition;
  }

  private parseBinary(minPrec: number, depth: number): ExprAst {
    this.checkDepth(depth);
    let left = this.parseUnary(depth);

    while (true) {
      const tok = this.peek();
      if (tok.kind !== 'op' || !isBinaryOp(tok.value)) break;
      const prec = BINARY_PRECEDENCE[tok.value];
      if (prec < minPrec) break;
      this.advance();
      const right = this.parseBinary(prec + 1, depth + 1);
      left = this.alloc({ kind: 'binary', op: tok.value, left, right });
    }

    return left;
  }

  private parseUnary(depth: number): ExprAst {
    this.checkDepth(depth);
    const tok = this.peek();
    if (tok.kind === 'op' && (tok.value === '-' || tok.value === '+' || tok.value === '!')) {
      this.advance();
      const operand = this.parseUnary(depth + 1);
      return this.alloc({ kind: 'unary', op: tok.value, operand });
    }
    return this.parsePostfix(depth);
  }

  private parsePostfix(depth: number): ExprAst {
    this.checkDepth(depth);
    let expr = this.parsePrimary(depth);

    while (true) {
      const tok = this.peek();
      if (tok.kind === 'punct' && tok.value === '.') {
        this.advance();
        const propTok = this.peek();
        if (propTok.kind !== 'ident') {
          throw new CardExprError(`Expected property identifier after "." at position ${propTok.pos}`);
        }
        this.advance();
        if (isBlockedKey(propTok.value)) {
          throw new CardExprError(`Access to blocked key "${propTok.value}" is not allowed`);
        }
        expr = this.alloc({ kind: 'member', object: expr, property: propTok.value });
        continue;
      }

      if (tok.kind === 'punct' && tok.value === '[') {
        this.advance();
        const indexExpr = this.parseTernary(depth + 1);
        const close = this.peek();
        if (close.kind !== 'punct' || close.value !== ']') {
          throw new CardExprError(`Expected "]" at position ${close.pos}`);
        }
        this.advance();
        if (indexExpr.kind === 'literal' && typeof indexExpr.value === 'string' && isBlockedKey(indexExpr.value)) {
          throw new CardExprError(`Access to blocked key "${indexExpr.value}" is not allowed`);
        }
        expr = this.alloc({ kind: 'index', object: expr, index: indexExpr });
        continue;
      }

      if (tok.kind === 'punct' && tok.value === '(') {
        throw new CardExprError(`Arbitrary function calls are not allowed at position ${tok.pos}`);
      }

      break;
    }

    return expr;
  }

  private parsePrimary(depth: number): ExprAst {
    this.checkDepth(depth);
    const tok = this.peek();

    if (tok.kind === 'number') {
      this.advance();
      return this.alloc({ kind: 'literal', value: tok.numValue ?? Number(tok.value) });
    }

    if (tok.kind === 'string') {
      this.advance();
      return this.alloc({ kind: 'literal', value: tok.value });
    }

    if (tok.kind === 'ident') {
      this.advance();
      if (tok.value === 'true') return this.alloc({ kind: 'literal', value: true });
      if (tok.value === 'false') return this.alloc({ kind: 'literal', value: false });
      if (tok.value === 'null') return this.alloc({ kind: 'literal', value: null });

      if (isBlockedKey(tok.value)) {
        throw new CardExprError(`Access to blocked key "${tok.value}" is not allowed`);
      }

      // Built-in function call
      if (this.peek().kind === 'punct' && this.peek().value === '(') {
        if (!objectHasOwn(BUILTINS, tok.value)) {
          throw new CardExprError(`Unknown function "${tok.value}"`);
        }
        this.advance(); // consume '('
        const args: ExprAst[] = [];
        if (!(this.peek().kind === 'punct' && this.peek().value === ')')) {
          while (true) {
            args.push(this.parseTernary(depth + 1));
            if (this.peek().kind === 'punct' && this.peek().value === ',') {
              this.advance();
              continue;
            }
            break;
          }
        }
        const close = this.peek();
        if (close.kind !== 'punct' || close.value !== ')') {
          throw new CardExprError(`Expected ")" after function arguments at position ${close.pos}`);
        }
        this.advance();
        return this.alloc({ kind: 'call', callee: tok.value, args });
      }

      return this.alloc({ kind: 'ident', name: tok.value });
    }

    if (tok.kind === 'punct' && tok.value === '(') {
      this.advance();
      const inner = this.parseTernary(depth + 1);
      const close = this.peek();
      if (close.kind !== 'punct' || close.value !== ')') {
        throw new CardExprError(`Expected ")" at position ${close.pos}`);
      }
      this.advance();
      return inner;
    }

    if (tok.kind === 'punct' && tok.value === '[') {
      this.advance();
      const elements: ExprAst[] = [];
      if (!(this.peek().kind === 'punct' && this.peek().value === ']')) {
        while (true) {
          elements.push(this.parseTernary(depth + 1));
          if (this.peek().kind === 'punct' && this.peek().value === ',') {
            this.advance();
            continue;
          }
          break;
        }
      }
      const close = this.peek();
      if (close.kind !== 'punct' || close.value !== ']') {
        throw new CardExprError(`Expected "]" at position ${close.pos}`);
      }
      this.advance();
      return this.alloc({ kind: 'array', elements });
    }

    throw new CardExprError(`Unexpected token "${tok.value || 'EOF'}" at position ${tok.pos}`);
  }
}

// ---------------------------------------------------------------------------
// Public Parsing, Inspection, and Validation API
// ---------------------------------------------------------------------------

export function parseExpr(source: string): ExprAst {
  const tokens = tokenize(source);
  return new Parser(tokens).parse();
}

export function extractStateRefs(exprOrAst: string | ExprAst): string[] {
  const ast = typeof exprOrAst === 'string' ? parseExpr(exprOrAst) : exprOrAst;
  const seen = new Set<string>();
  const refs: string[] = [];

  const addRef = (key: string) => {
    if (!seen.has(key)) {
      seen.add(key);
      refs.push(key);
    }
  };

  const visit = (node: ExprAst): void => {
    switch (node.kind) {
      case 'literal':
        return;
      case 'ident':
        if (node.name !== 'state' && node.name !== 'item' && node.name !== 'index') {
          addRef(node.name);
        }
        return;
      case 'member':
        if (node.object.kind === 'ident' && node.object.name === 'state') {
          addRef(node.property);
          return;
        }
        visit(node.object);
        return;
      case 'index':
        if (
          node.object.kind === 'ident' &&
          node.object.name === 'state' &&
          node.index.kind === 'literal' &&
          typeof node.index.value === 'string'
        ) {
          addRef(node.index.value);
          return;
        }
        visit(node.object);
        visit(node.index);
        return;
      case 'array':
        for (const el of node.elements) visit(el);
        return;
      case 'unary':
        visit(node.operand);
        return;
      case 'binary':
        visit(node.left);
        visit(node.right);
        return;
      case 'ternary':
        visit(node.condition);
        visit(node.consequent);
        visit(node.alternate);
        return;
      case 'call':
        for (const arg of node.args) visit(arg);
        return;
    }
  };

  visit(ast);
  return refs;
}

export function validateExpr(source: string, allowedKeys?: Iterable<string>): ExprValidationResult {
  try {
    const ast = parseExpr(source);
    const stateRefs = extractStateRefs(ast);
    if (allowedKeys !== undefined) {
      const allowed = new Set(allowedKeys);
      for (const ref of stateRefs) {
        if (!allowed.has(ref)) {
          return {
            ok: false,
            error: `Unknown state reference "${ref}"`,
            stateRefs,
          };
        }
      }
    }
    return { ok: true, stateRefs };
  } catch (err) {
    return {
      ok: false,
      error: err instanceof Error ? err.message : String(err),
      stateRefs: [],
    };
  }
}

// ---------------------------------------------------------------------------
// Evaluator
// ---------------------------------------------------------------------------

interface ResolvedContext {
  state: Record<string, unknown>;
  hasItem: boolean;
  item: unknown;
  hasIndex: boolean;
  index: number | undefined;
}

function resolveContext(
  stateOrContext: Record<string, unknown> | ExprContext | undefined,
  options?: { item?: unknown; index?: number },
): ResolvedContext {
  if (!isPlainObject(stateOrContext)) {
    return {
      state: {},
      hasItem: options !== undefined && objectHasOwn(options, 'item'),
      item: options?.item,
      hasIndex: options !== undefined && objectHasOwn(options, 'index'),
      index: options?.index,
    };
  }

  if (options !== undefined) {
    return {
      state: stateOrContext,
      hasItem: objectHasOwn(options, 'item'),
      item: options.item,
      hasIndex: objectHasOwn(options, 'index'),
      index: options.index,
    };
  }

  // Unwrap ExprContext shape `{ state: { ... }, item?, index? }` when unambiguous
  const keys = Object.keys(stateOrContext);
  const allContextKeys = keys.length > 0 && keys.every((k) => k === 'state' || k === 'item' || k === 'index');
  if (allContextKeys && objectHasOwn(stateOrContext, 'state') && isPlainObject(stateOrContext.state)) {
    return {
      state: stateOrContext.state,
      hasItem: objectHasOwn(stateOrContext, 'item'),
      item: stateOrContext.item,
      hasIndex: objectHasOwn(stateOrContext, 'index'),
      index: typeof stateOrContext.index === 'number' ? stateOrContext.index : undefined,
    };
  }

  return {
    state: stateOrContext,
    hasItem: false,
    item: undefined,
    hasIndex: false,
    index: undefined,
  };
}

function evalNode(node: ExprAst, ctx: ResolvedContext, ev: EvalState): ExprValue {
  ev.step();

  switch (node.kind) {
    case 'literal':
      return node.value;

    case 'ident': {
      const { name } = node;
      if (isBlockedKey(name)) {
        throw new CardExprError(`Access to blocked key "${name}" is not allowed`);
      }
      if (name === 'state') {
        return sanitizeValue(ctx.state, ev);
      }
      if (name === 'item') {
        if (ctx.hasItem) return sanitizeValue(ctx.item, ev);
        return objectHasOwn(ctx.state, 'item') ? sanitizeValue(ctx.state.item, ev) : null;
      }
      if (name === 'index') {
        if (ctx.hasIndex) return isFiniteNumber(ctx.index) ? normalizeZero(ctx.index) : null;
        return objectHasOwn(ctx.state, 'index') ? sanitizeValue(ctx.state.index, ev) : null;
      }
      return objectHasOwn(ctx.state, name) ? sanitizeValue(ctx.state[name], ev) : null;
    }

    case 'array': {
      const out: ExprValue[] = [];
      for (let i = 0; i < node.elements.length; i += 1) {
        out.push(evalNode(node.elements[i], ctx, ev));
      }
      return out;
    }

    case 'unary': {
      const val = evalNode(node.operand, ctx, ev);
      switch (node.op) {
        case '!':
          return !isTruthy(val);
        case '-':
          return isFiniteNumber(val) ? normalizeZero(-val) : null;
        case '+':
          return isFiniteNumber(val) ? normalizeZero(val) : null;
      }
      return null;
    }

    case 'binary': {
      // Short-circuit logical ops
      if (node.op === '||') {
        const left = evalNode(node.left, ctx, ev);
        return isTruthy(left) ? left : evalNode(node.right, ctx, ev);
      }
      if (node.op === '&&') {
        const left = evalNode(node.left, ctx, ev);
        return !isTruthy(left) ? left : evalNode(node.right, ctx, ev);
      }

      const left = evalNode(node.left, ctx, ev);
      const right = evalNode(node.right, ctx, ev);

      switch (node.op) {
        case '==':
          return valuesEqual(left, right, ev);
        case '!=':
          return !valuesEqual(left, right, ev);
        case '<':
        case '<=':
        case '>':
        case '>=':
          return compareOrder(left, right, node.op);
        case '+':
          if (typeof left === 'string' || typeof right === 'string') {
            return checkOutputLength(valueToString(left) + valueToString(right));
          }
          if (isFiniteNumber(left) && isFiniteNumber(right)) {
            const sum = left + right;
            return Number.isFinite(sum) ? normalizeZero(sum) : null;
          }
          return null;
        case '-':
          if (isFiniteNumber(left) && isFiniteNumber(right)) {
            const diff = left - right;
            return Number.isFinite(diff) ? normalizeZero(diff) : null;
          }
          return null;
        case '*':
          if (isFiniteNumber(left) && isFiniteNumber(right)) {
            const prod = left * right;
            return Number.isFinite(prod) ? normalizeZero(prod) : null;
          }
          return null;
        case '/':
          if (isFiniteNumber(left) && isFiniteNumber(right)) {
            if (right === 0) return null;
            const quot = left / right;
            return Number.isFinite(quot) ? normalizeZero(quot) : null;
          }
          return null;
        case '%':
          if (isFiniteNumber(left) && isFiniteNumber(right)) {
            if (right === 0) return null;
            const rem = left % right;
            return Number.isFinite(rem) ? normalizeZero(rem) : null;
          }
          return null;
      }
      return null;
    }

    case 'ternary': {
      const cond = evalNode(node.condition, ctx, ev);
      return isTruthy(cond)
        ? evalNode(node.consequent, ctx, ev)
        : evalNode(node.alternate, ctx, ev);
    }

    case 'member': {
      if (isBlockedKey(node.property)) {
        throw new CardExprError(`Access to blocked key "${node.property}" is not allowed`);
      }
      // Fast path for `state.prop` so we don't sanitize the entire state object on every access
      if (node.object.kind === 'ident' && node.object.name === 'state') {
        return objectHasOwn(ctx.state, node.property)
          ? sanitizeValue(ctx.state[node.property], ev)
          : null;
      }
      const target = evalNode(node.object, ctx, ev);
      if (isPlainObject(target) && objectHasOwn(target, node.property)) {
        return target[node.property];
      }
      return null;
    }

    case 'index': {
      const idx = evalNode(node.index, ctx, ev);
      if (typeof idx === 'string' && isBlockedKey(idx)) {
        throw new CardExprError(`Access to blocked key "${idx}" is not allowed`);
      }
      // Fast path for `state['key']`
      if (
        node.object.kind === 'ident' &&
        node.object.name === 'state' &&
        (typeof idx === 'string' || isFiniteNumber(idx))
      ) {
        const key = String(idx);
        if (isBlockedKey(key)) {
          throw new CardExprError(`Access to blocked key "${key}" is not allowed`);
        }
        return objectHasOwn(ctx.state, key) ? sanitizeValue(ctx.state[key], ev) : null;
      }

      const target = evalNode(node.object, ctx, ev);
      if (Array.isArray(target)) {
        if (isFiniteNumber(idx) && Number.isInteger(idx) && idx >= 0 && idx < target.length) {
          return target[idx];
        }
        return null;
      }
      if (isPlainObject(target) && (typeof idx === 'string' || isFiniteNumber(idx))) {
        const key = String(idx);
        if (isBlockedKey(key)) {
          throw new CardExprError(`Access to blocked key "${key}" is not allowed`);
        }
        return objectHasOwn(target, key) ? target[key] : null;
      }
      return null;
    }

    case 'call': {
      if (!objectHasOwn(BUILTINS, node.callee)) {
        throw new CardExprError(`Unknown function "${node.callee}"`);
      }
      const fn = BUILTINS[node.callee];
      const args: ExprValue[] = [];
      for (let i = 0; i < node.args.length; i += 1) {
        args.push(evalNode(node.args[i], ctx, ev));
      }
      return fn(args, ev);
    }
  }
}

export function evaluateExpr(
  exprOrAst: string | ExprAst,
  stateOrContext: Record<string, unknown> | ExprContext = {},
  options?: { item?: unknown; index?: number },
): ExprValue {
  const ast = typeof exprOrAst === 'string' ? parseExpr(exprOrAst) : exprOrAst;
  const ctx = resolveContext(stateOrContext, options);
  const ev = new EvalState();
  const result = evalNode(ast, ctx, ev);
  if (typeof result === 'string') {
    checkOutputLength(result);
  }
  return result;
}

export function safeEvaluateExpr(
  exprOrAst: string | ExprAst,
  stateOrContext: Record<string, unknown> | ExprContext = {},
  fallback: ExprValue = null,
  options?: { item?: unknown; index?: number },
): ExprValue {
  try {
    return evaluateExpr(exprOrAst, stateOrContext, options);
  } catch {
    return fallback;
  }
}

export function evaluateDerived(
  state: Record<string, unknown>,
  derived?: Record<string, string> | null,
): Record<string, ExprValue> {
  const effective: Record<string, ExprValue> = {};
  if (isPlainObject(state)) {
    for (const key of Object.keys(state)) {
      if (isBlockedKey(key)) continue;
      effective[key] = sanitizeValue(state[key]);
    }
  }

  if (!derived || !isPlainObject(derived)) {
    return effective;
  }

  const derivedKeys = Object.keys(derived).filter((k) => !isBlockedKey(k));
  if (derivedKeys.length === 0) return effective;

  const derivedSet = new Set(derivedKeys);
  const parsedAsts = new Map<string, ExprAst>();
  const deps = new Map<string, string[]>();

  for (const key of derivedKeys) {
    const rawExpr = derived[key];
    if (typeof rawExpr !== 'string') {
      effective[key] = null;
      continue;
    }
    try {
      const ast = parseExpr(rawExpr);
      parsedAsts.set(key, ast);
      const refs = extractStateRefs(ast).filter((ref) => derivedSet.has(ref));
      deps.set(key, refs);
    } catch {
      effective[key] = null;
    }
  }

  // Topological sort (Kahn's algorithm) preserving insertion order for independent keys
  const inDegree = new Map<string, number>();
  const dependents = new Map<string, string[]>();
  const validKeys = derivedKeys.filter((k) => parsedAsts.has(k));

  for (const key of validKeys) {
    inDegree.set(key, 0);
    dependents.set(key, []);
  }

  for (const key of validKeys) {
    const keyDeps = deps.get(key) ?? [];
    for (const dep of keyDeps) {
      if (!parsedAsts.has(dep)) continue;
      inDegree.set(key, (inDegree.get(key) ?? 0) + 1);
      dependents.get(dep)!.push(key);
    }
  }

  const order: string[] = [];
  const queue: string[] = [];
  for (const key of validKeys) {
    if ((inDegree.get(key) ?? 0) === 0) queue.push(key);
  }

  while (queue.length > 0) {
    const current = queue.shift()!;
    order.push(current);
    for (const next of dependents.get(current) ?? []) {
      const deg = (inDegree.get(next) ?? 1) - 1;
      inDegree.set(next, deg);
      if (deg === 0) queue.push(next);
    }
  }

  // Any remaining validKeys are in cycles or blocked by a cycle: evaluate cyclic keys to null
  const orderedSet = new Set(order);
  const remaining: string[] = [];
  for (const key of validKeys) {
    if (!orderedSet.has(key)) {
      effective[key] = null;
      remaining.push(key);
    }
  }

  // Evaluate acyclic keys in topological order
  for (const key of order) {
    const ast = parsedAsts.get(key)!;
    try {
      effective[key] = evaluateExpr(ast, effective);
    } catch {
      effective[key] = null;
    }
  }

  // If a key wasn't itself in a cycle (only depended on a cyclic key), re-check non-cyclic dependents
  // Note: marking keys that depend on a cycle as null (or letting them see null) — let's resolve
  // non-self-cyclic keys that only depended on already-nulled cyclic keys cleanly.
  if (remaining.length > 0) {
    const isInCycle = (start: string): boolean => {
      const visited = new Set<string>();
      const stack = [...(deps.get(start) ?? [])];
      while (stack.length > 0) {
        const cur = stack.pop()!;
        if (cur === start) return true;
        if (visited.has(cur)) continue;
        visited.add(cur);
        for (const nxt of deps.get(cur) ?? []) {
          if (parsedAsts.has(nxt)) stack.push(nxt);
        }
      }
      return false;
    };

    const nonCyclic = remaining.filter((k) => !isInCycle(k));
    // Evaluate non-cyclic keys whose dependencies are now resolved (cyclic deps are null)
    const pending = new Set(nonCyclic);
    let progressed = true;
    while (progressed && pending.size > 0) {
      progressed = false;
      for (const key of nonCyclic) {
        if (!pending.has(key)) continue;
        const keyDeps = deps.get(key) ?? [];
        if (keyDeps.every((d) => !pending.has(d))) {
          try {
            effective[key] = evaluateExpr(parsedAsts.get(key)!, effective);
          } catch {
            effective[key] = null;
          }
          pending.delete(key);
          progressed = true;
        }
      }
    }
  }

  return effective;
}
