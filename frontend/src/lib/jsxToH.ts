// Zero-eval pure-JS/TS tokenizer + recursive-descent JSX-to-h() compiler + streaming
// JSX auto-closer for Cognitrix Intelligent UI Phase 2.
// No backtracking/ReDoS regexes: all lexing and parsing is linear-time character scanning.

import { ALLOWED_UI_PRIMITIVES_SET, FORBIDDEN_PROPS } from './vdomProtocol';

export const MAX_UI_JSX_SOURCE_BYTES = 128_000;

export type CompileUiJsxErrorCode =
  | 'EMPTY_SOURCE'
  | 'SOURCE_TOO_LARGE'
  | 'DISALLOWED_TAG'
  | 'FORBIDDEN_PROP'
  | 'FORBIDDEN_IDENTIFIER'
  | 'FORBIDDEN_SYNTAX'
  | 'SYNTAX_ERROR';

export interface CompileUiJsxSuccess {
  ok: true;
  code: string;
  autoClosed: boolean;
}

export interface CompileUiJsxError {
  ok: false;
  code: CompileUiJsxErrorCode;
  message: string;
  recoverable: boolean;
}

export type CompileUiJsxResult = CompileUiJsxSuccess | CompileUiJsxError;

export const BANNED_IDENTIFIERS: ReadonlySet<string> = new Set([
  'eval',
  'Function',
  'fetch',
  'XMLHttpRequest',
  'WebSocket',
  'importScripts',
  '__proto__',
  'constructor',
  'prototype',
  'dangerouslySetInnerHTML',
]);

const FORBIDDEN_JSX_PROPS_STATIC: ReadonlySet<string> = new Set([
  'style',
  'className',
  'class',
  'dangerouslySetInnerHTML',
  'innerHTML',
  'outerHTML',
  'srcDoc',
  'srcdoc',
  '__proto__',
  'constructor',
  'prototype',
]);

const EXPR_START_KEYWORDS: ReadonlySet<string> = new Set([
  'return',
  'case',
  'throw',
  'in',
  'of',
  'typeof',
  'void',
  'delete',
  'new',
  'else',
  'do',
  'yield',
  'await',
]);

const EXPR_START_PUNCT = new Set([
  '(',
  '[',
  '{',
  ',',
  ';',
  ':',
  '?',
  '=',
  '=>',
  '!',
  '~',
  '+',
  '-',
  '*',
  '/',
  '%',
  '**',
  '&&',
  '||',
  '??',
  '&',
  '|',
  '^',
  '==',
  '!=',
  '===',
  '!==',
  '<',
  '<=',
  '>',
  '>=',
  '<<',
  '>>',
  '>>>',
  '+=',
  '-=',
  '*=',
  '/=',
  '%=',
  '&&=',
  '||=',
  '??=',
  '...',
]);

class CompileFailure extends Error {
  constructor(
    public readonly code: CompileUiJsxErrorCode,
    message: string,
    public readonly recoverable: boolean,
  ) {
    super(message);
    this.name = 'CompileFailure';
  }
}

function isWhitespace(ch: string): boolean {
  return ch === ' ' || ch === '\t' || ch === '\n' || ch === '\r' || ch === '\f' || ch === '\v';
}

function isIdentStart(code: number): boolean {
  return (
    (code >= 65 && code <= 90) ||
    (code >= 97 && code <= 122) ||
    code === 95 ||
    code === 36
  );
}

function isIdentPart(code: number): boolean {
  return isIdentStart(code) || (code >= 48 && code <= 57);
}

function isJsxIdentPart(code: number): boolean {
  return isIdentPart(code) || code === 45; // '-' for data-* detection
}

function isDigit(code: number): boolean {
  return code >= 48 && code <= 57;
}

const JSX_ENTITY_MAP: Readonly<Record<string, string>> = {
  '&amp;': '&',
  '&lt;': '<',
  '&gt;': '>',
  '&quot;': '"',
  '&#39;': "'",
  '&apos;': "'",
  '&nbsp;': '\u00a0',
};

function decodeJsxEntities(text: string): string {
  return text.replace(
    /&(?:amp|lt|gt|quot|#39|apos|nbsp);/g,
    (entity) => JSX_ENTITY_MAP[entity] ?? entity,
  );
}

const UNSAFE_JS_LITERAL_CHARS: Readonly<Record<string, string>> = {
  '<': '\\u003c',
  '>': '\\u003e',
  '/': '\\u002f',
  '\u2028': '\\u2028',
  '\u2029': '\\u2029',
};

/**
 * Serializes a string into a safe JS string literal, additionally escaping
 * `<`, `>`, `/`, U+2028, and U+2029 so generated code cannot break out of
 * script contexts or JS string literals.
 */
function serializeJsStringLiteral(value: string): string {
  return JSON.stringify(value).replace(
    /[<>/\u2028\u2029]/g,
    (ch) => UNSAFE_JS_LITERAL_CHARS[ch] ?? ch,
  );
}

/** React/JSX whitespace normalization for text nodes between tags. */
function normalizeJsxText(raw: string): string {
  if (!raw.includes('\n') && !raw.includes('\r')) {
    return decodeJsxEntities(raw);
  }
  const lines = raw.split(/\r\n|\r|\n/);
  let lastNonEmpty = -1;
  for (let i = 0; i < lines.length; i += 1) {
    if (lines[i].trim().length > 0) lastNonEmpty = i;
  }
  if (lastNonEmpty === -1) return '';
  const parts: string[] = [];
  for (let i = 0; i < lines.length; i += 1) {
    let line = lines[i].replace(/\t/g, ' ');
    if (i > 0) line = line.trimStart();
    if (i < lines.length - 1) line = line.trimEnd();
    if (line.length > 0) parts.push(line);
  }
  return decodeJsxEntities(parts.join(' '));
}

function isUpperStart(name: string): boolean {
  if (!name) return false;
  const c = name.charCodeAt(0);
  return c >= 65 && c <= 90;
}

/**
 * Best-effort linear-time streaming JSX auto-closer.
 * Repairs unclosed comments, quotes, trailing partial tags, JSX elements, and
 * JS delimiters so mid-stream chunks can compile incrementally.
 */
export function autoCloseJsx(source: string): { text: string; autoClosed: boolean } {
  type Frame =
    | { kind: 'paren' }
    | { kind: 'bracket' }
    | { kind: 'brace' }
    | { kind: 'jsx_expr'; exprStart: number }
    | { kind: 'jsx_tag'; tag: string; isFragment: boolean };

  const stack: Frame[] = [];
  let i = 0;
  const n = source.length;
  let exprStart = true;
  let autoClosed = false;
  let out = source;

  function peekTagLooksLikeJsx(pos: number): boolean {
    if (pos >= n || source[pos] !== '<') return false;
    const next = source[pos + 1];
    if (next === '>') return true;
    if (!next || !isIdentStart(next.charCodeAt(0))) return false;
    // Scan tag name
    let j = pos + 1;
    while (j < n && isJsxIdentPart(source.charCodeAt(j))) j += 1;
    if (j >= n) return true; // truncated mid-tag name at EOF
    const after = source[j];
    return isWhitespace(after) || after === '>' || after === '/';
  }

  function inJsxChildren(): boolean {
    return stack.length > 0 && stack[stack.length - 1].kind === 'jsx_tag';
  }

  while (i < n) {
    if (inJsxChildren()) {
      const ch = source[i];
      if (ch === '{') {
        stack.push({ kind: 'jsx_expr', exprStart: i });
        exprStart = true;
        i += 1;
        continue;
      }
      if (ch === '<') {
        if (i + 1 >= n) {
          // Trailing dangling '<'
          out = source.slice(0, i);
          autoClosed = true;
          break;
        }
        if (source[i + 1] === '/') {
          // Closing tag </Tag> or </>
          const closeStart = i;
          i += 2;
          while (i < n && isWhitespace(source[i])) i += 1;
          let closeTag = '';
          while (i < n && isJsxIdentPart(source.charCodeAt(i))) {
            closeTag += source[i];
            i += 1;
          }
          while (i < n && isWhitespace(source[i])) i += 1;
          if (i >= n || source[i] !== '>') {
            // Truncated closing tag at EOF: drop partial closing tag and auto-close stack
            out = source.slice(0, closeStart);
            autoClosed = true;
            break;
          }
          i += 1; // consume '>'
          const top = stack[stack.length - 1];
          if (top && top.kind === 'jsx_tag' && top.tag === closeTag) {
            stack.pop();
          } else {
            // Pop matching tag if found above
            for (let k = stack.length - 1; k >= 0; k -= 1) {
              const f = stack[k];
              if (f.kind === 'jsx_tag' && f.tag === closeTag) {
                stack.splice(k);
                break;
              }
            }
          }
          exprStart = false;
          continue;
        }
        if (source[i + 1] === '>') {
          stack.push({ kind: 'jsx_tag', tag: '', isFragment: true });
          i += 2;
          continue;
        }
        if (isIdentStart(source.charCodeAt(i + 1))) {
          const opened = scanOpeningTag(i);
          if (opened.truncated) {
            out = opened.repairedPrefix;
            autoClosed = true;
            break;
          }
          i = opened.nextPos;
          if (!opened.selfClosing) {
            stack.push({ kind: 'jsx_tag', tag: opened.tag, isFragment: false });
          }
          exprStart = false;
          continue;
        }
      }
      i += 1;
      continue;
    }

    // JS mode
    const ch = source[i];
    if (isWhitespace(ch)) {
      i += 1;
      continue;
    }

    // Comments
    if (ch === '/' && source[i + 1] === '/') {
      i += 2;
      while (i < n && source[i] !== '\n') i += 1;
      continue;
    }
    if (ch === '/' && source[i + 1] === '*') {
      i += 2;
      let closed = false;
      while (i + 1 < n) {
        if (source[i] === '*' && source[i + 1] === '/') {
          i += 2;
          closed = true;
          break;
        }
        i += 1;
      }
      if (!closed) {
        out = source + '*/';
        autoClosed = true;
        break;
      }
      continue;
    }

    // Strings
    if (ch === '"' || ch === "'") {
      const quote = ch;
      i += 1;
      let closed = false;
      while (i < n) {
        if (source[i] === '\\') {
          i += 2;
          continue;
        }
        if (source[i] === quote) {
          i += 1;
          closed = true;
          break;
        }
        i += 1;
      }
      if (!closed) {
        out = source + quote;
        autoClosed = true;
        break;
      }
      exprStart = false;
      continue;
    }

    // Template literal
    if (ch === '`') {
      i += 1;
      let closed = false;
      while (i < n) {
        if (source[i] === '\\') {
          i += 2;
          continue;
        }
        if (source[i] === '`') {
          i += 1;
          closed = true;
          break;
        }
        if (source[i] === '$' && source[i + 1] === '{') {
          // Track nested brace simply by closing template if EOF inside
          i += 2;
          let depth = 1;
          while (i < n && depth > 0) {
            if (source[i] === '{') depth += 1;
            else if (source[i] === '}') depth -= 1;
            i += 1;
          }
          continue;
        }
        i += 1;
      }
      if (!closed) {
        out = source + '`';
        autoClosed = true;
        break;
      }
      exprStart = false;
      continue;
    }

    // Regex literal
    if (ch === '/' && exprStart) {
      i += 1;
      let inClass = false;
      let closed = false;
      while (i < n) {
        if (source[i] === '\\') {
          i += 2;
          continue;
        }
        if (source[i] === '[') inClass = true;
        else if (source[i] === ']') inClass = false;
        else if (source[i] === '/' && !inClass) {
          i += 1;
          while (i < n && isIdentPart(source.charCodeAt(i))) i += 1;
          closed = true;
          break;
        }
        i += 1;
      }
      if (!closed) {
        out = source + '/';
        autoClosed = true;
        break;
      }
      exprStart = false;
      continue;
    }

    // JSX start in expression position
    if (ch === '<' && exprStart && peekTagLooksLikeJsx(i)) {
      if (source[i + 1] === '>') {
        stack.push({ kind: 'jsx_tag', tag: '', isFragment: true });
        i += 2;
        continue;
      }
      const opened = scanOpeningTag(i);
      if (opened.truncated) {
        out = opened.repairedPrefix;
        autoClosed = true;
        break;
      }
      i = opened.nextPos;
      if (!opened.selfClosing) {
        stack.push({ kind: 'jsx_tag', tag: opened.tag, isFragment: false });
      }
      exprStart = false;
      continue;
    }

    // Delimiters
    if (ch === '(') {
      stack.push({ kind: 'paren' });
      exprStart = true;
      i += 1;
      continue;
    }
    if (ch === ')') {
      if (stack.length > 0 && stack[stack.length - 1].kind === 'paren') stack.pop();
      exprStart = false;
      i += 1;
      continue;
    }
    if (ch === '[') {
      stack.push({ kind: 'bracket' });
      exprStart = true;
      i += 1;
      continue;
    }
    if (ch === ']') {
      if (stack.length > 0 && stack[stack.length - 1].kind === 'bracket') stack.pop();
      exprStart = false;
      i += 1;
      continue;
    }
    if (ch === '{') {
      stack.push({ kind: 'brace' });
      exprStart = true;
      i += 1;
      continue;
    }
    if (ch === '}') {
      const top = stack[stack.length - 1];
      if (top && (top.kind === 'brace' || top.kind === 'jsx_expr')) {
        stack.pop();
      }
      exprStart = false;
      i += 1;
      continue;
    }

    // Identifiers / keywords
    if (isIdentStart(ch.charCodeAt(0))) {
      const start = i;
      i += 1;
      while (i < n && isIdentPart(source.charCodeAt(i))) i += 1;
      const word = source.slice(start, i);
      exprStart = EXPR_START_KEYWORDS.has(word);
      continue;
    }

    // Numbers
    if (isDigit(ch.charCodeAt(0))) {
      i += 1;
      while (i < n && (isIdentPart(source.charCodeAt(i)) || source[i] === '.')) i += 1;
      exprStart = false;
      continue;
    }

    // Multi-char operators
    const two = source.slice(i, i + 2);
    const three = source.slice(i, i + 3);
    if (three === '===' || three === '!==' || three === '>>>' || three === '...' || three === '&&=' || three === '||=' || three === '??=') {
      exprStart = EXPR_START_PUNCT.has(three);
      i += 3;
      continue;
    }
    if (two === '=>' || two === '&&' || two === '||' || two === '??' || two === '==' || two === '!=' || two === '<=' || two === '>=' || two === '++' || two === '--' || two === '+=' || two === '-=' || two === '*=' || two === '/=' || two === '%=' || two === '**' || two === '<<' || two === '>>') {
      exprStart = two !== '++' && two !== '--';
      i += 2;
      continue;
    }

    exprStart = EXPR_START_PUNCT.has(ch);
    i += 1;
  }

  function scanOpeningTag(
    startPos: number,
  ):
    | { truncated: false; tag: string; selfClosing: boolean; nextPos: number }
    | { truncated: true; repairedPrefix: string } {
    let p = startPos + 1;
    const tagStart = p;
    while (p < n && isJsxIdentPart(source.charCodeAt(p))) p += 1;
    const tag = source.slice(tagStart, p);
    if (!tag) {
      return { truncated: true, repairedPrefix: source.slice(0, startPos) };
    }
    if (p >= n) {
      // Tag name reached EOF — drop incomplete tag if not a known complete primitive
      if (ALLOWED_UI_PRIMITIVES_SET.has(tag) || tag === 'Fragment') {
        return { truncated: true, repairedPrefix: source.slice(0, p) + ' />' };
      }
      return { truncated: true, repairedPrefix: source.slice(0, startPos) };
    }

    let lastSafePos = p;
    while (p < n) {
      while (p < n && isWhitespace(source[p])) p += 1;
      if (p >= n) {
        return { truncated: true, repairedPrefix: source.slice(0, lastSafePos) + ' />' };
      }
      if (source[p] === '/' && source[p + 1] === '>') {
        return { truncated: false, tag, selfClosing: true, nextPos: p + 2 };
      }
      if (source[p] === '/' && p + 1 >= n) {
        return { truncated: true, repairedPrefix: source.slice(0, lastSafePos) + ' />' };
      }
      if (source[p] === '>') {
        return { truncated: false, tag, selfClosing: false, nextPos: p + 1 };
      }
      // Spread prop `{...x}`
      if (source[p] === '{') {
        const balanced = skipBalancedBraces(p);
        if (balanced === -1) {
          return { truncated: true, repairedPrefix: source.slice(0, lastSafePos) + ' />' };
        }
        p = balanced;
        lastSafePos = p;
        continue;
      }
      // Attribute name
      if (!isIdentStart(source.charCodeAt(p))) {
        return { truncated: true, repairedPrefix: source.slice(0, lastSafePos) + ' />' };
      }
      while (p < n && isJsxIdentPart(source.charCodeAt(p))) p += 1;
      const afterName = p;
      while (p < n && isWhitespace(source[p])) p += 1;
      if (p >= n) {
        // Incomplete trailing attribute name — drop back to lastSafePos so we don't emit bogus boolean prop
        return { truncated: true, repairedPrefix: source.slice(0, lastSafePos) + ' />' };
      }
      if (source[p] !== '=') {
        // Complete boolean prop
        lastSafePos = afterName;
        continue;
      }
      p += 1; // consume '='
      while (p < n && isWhitespace(source[p])) p += 1;
      if (p >= n) {
        return { truncated: true, repairedPrefix: source.slice(0, lastSafePos) + ' />' };
      }
      if (source[p] === '"' || source[p] === "'") {
        const quote = source[p];
        p += 1;
        let closed = false;
        while (p < n) {
          if (source[p] === '\\') {
            p += 2;
            continue;
          }
          if (source[p] === quote) {
            p += 1;
            closed = true;
            break;
          }
          p += 1;
        }
        if (!closed) {
          // Close the string literal cleanly and close the tag as self-closing
          return { truncated: true, repairedPrefix: source + quote + ' />' };
        }
        lastSafePos = p;
        continue;
      }
      if (source[p] === '{') {
        const balanced = skipBalancedBraces(p);
        if (balanced === -1) {
          return { truncated: true, repairedPrefix: source.slice(0, lastSafePos) + ' />' };
        }
        p = balanced;
        lastSafePos = p;
        continue;
      }
      return { truncated: true, repairedPrefix: source.slice(0, lastSafePos) + ' />' };
    }
    return { truncated: true, repairedPrefix: source.slice(0, lastSafePos) + ' />' };
  }

  function skipBalancedBraces(openPos: number): number {
    let p = openPos + 1;
    let depth = 1;
    while (p < n && depth > 0) {
      const c = source[p];
      if (c === '"' || c === "'" || c === '`') {
        const q = c;
        p += 1;
        while (p < n) {
          if (source[p] === '\\') {
            p += 2;
            continue;
          }
          if (source[p] === q) {
            p += 1;
            break;
          }
          p += 1;
        }
        continue;
      }
      if (c === '/' && source[p + 1] === '/') {
        p += 2;
        while (p < n && source[p] !== '\n') p += 1;
        continue;
      }
      if (c === '/' && source[p + 1] === '*') {
        p += 2;
        while (p + 1 < n && !(source[p] === '*' && source[p + 1] === '/')) p += 1;
        p += 2;
        continue;
      }
      if (c === '{') depth += 1;
      else if (c === '}') depth -= 1;
      p += 1;
    }
    return depth === 0 ? p : -1;
  }

  if (stack.length > 0) {
    autoClosed = true;
    const suffix: string[] = [];
    for (let k = stack.length - 1; k >= 0; k -= 1) {
      const frame = stack[k];
      if (frame.kind === 'jsx_expr') {
        // If the trailing JSX expression is empty or incomplete, strip it from `out` if it's at the end
        const trimmedTail = out.slice(frame.exprStart + 1).trim();
        if (trimmedTail.length === 0) {
          out = out.slice(0, frame.exprStart);
        } else {
          suffix.push('}');
        }
      } else if (frame.kind === 'paren') {
        suffix.push(')');
      } else if (frame.kind === 'bracket') {
        suffix.push(']');
      } else if (frame.kind === 'brace') {
        suffix.push('}');
      } else if (frame.kind === 'jsx_tag') {
        suffix.push(frame.isFragment ? '</>' : `</${frame.tag}>`);
      }
    }
    out += suffix.join('');
  }

  return { text: out, autoClosed };
}

/** Collects locally declared capitalized component identifiers (`function Foo` / `const Foo =`). */
function collectLocalComponentNames(src: string): Set<string> {
  const names = new Set<string>();
  const n = src.length;
  let i = 0;

  while (i < n) {
    const ch = src[i];
    if (ch === '"' || ch === "'" || ch === '`') {
      const q = ch;
      i += 1;
      while (i < n) {
        if (src[i] === '\\') {
          i += 2;
          continue;
        }
        if (src[i] === q) {
          i += 1;
          break;
        }
        i += 1;
      }
      continue;
    }
    if (ch === '/' && src[i + 1] === '/') {
      while (i < n && src[i] !== '\n') i += 1;
      continue;
    }
    if (ch === '/' && src[i + 1] === '*') {
      i += 2;
      while (i + 1 < n && !(src[i] === '*' && src[i + 1] === '/')) i += 1;
      i += 2;
      continue;
    }
    if (isIdentStart(ch.charCodeAt(0))) {
      const start = i;
      i += 1;
      while (i < n && isIdentPart(src.charCodeAt(i))) i += 1;
      const word = src.slice(start, i);
      if (word === 'function' || word === 'const' || word === 'let' || word === 'var') {
        let j = i;
        while (j < n && isWhitespace(src[j])) j += 1;
        if (j < n && isIdentStart(src.charCodeAt(j))) {
          const nameStart = j;
          j += 1;
          while (j < n && isIdentPart(src.charCodeAt(j))) j += 1;
          const declName = src.slice(nameStart, j);
          if (isUpperStart(declName)) {
            names.add(declName);
          }
        }
      }
      continue;
    }
    i += 1;
  }

  return names;
}

const STATEMENT_START_KEYWORDS: ReadonlySet<string> = new Set([
  'const',
  'let',
  'var',
  'return',
  'if',
  'for',
  'while',
  'do',
  'switch',
  'try',
  'throw',
  'function',
]);

/**
 * Scans top-level JS/JSX tokens (outside nested braces/parens/brackets, strings,
 * template literals, and comments) to detect whether the source is a bare
 * component body (e.g. `const [rate, setRate] = useState(5); return (...);`)
 * and to collect top-level callable component declarations.
 */
function skipJsWsAndComments(src: string, start: number): number {
  const n = src.length;
  let i = start;
  while (i < n) {
    if (isWhitespace(src[i])) {
      i += 1;
      continue;
    }
    if (src[i] === '/' && src[i + 1] === '/') {
      i += 2;
      while (i < n && src[i] !== '\n') i += 1;
      continue;
    }
    if (src[i] === '/' && src[i + 1] === '*') {
      i += 2;
      while (i + 1 < n && !(src[i] === '*' && src[i + 1] === '/')) i += 1;
      i = Math.min(n, i + 2);
      continue;
    }
    break;
  }
  return i;
}

function skipBalancedParens(src: string, openPos: number): number {
  const n = src.length;
  if (src[openPos] !== '(') return -1;
  let i = openPos + 1;
  let parenDepth = 1;
  let braceDepth = 0;
  let bracketDepth = 0;
  const templateBraceDepths: number[] = [];
  let inTemplateLiteral = false;

  while (i < n && parenDepth > 0) {
    if (inTemplateLiteral) {
      const ch = src[i];
      if (ch === '\\') {
        i += 2;
        continue;
      }
      if (ch === '`') {
        inTemplateLiteral = false;
        i += 1;
        continue;
      }
      if (ch === '$' && src[i + 1] === '{') {
        inTemplateLiteral = false;
        braceDepth += 1;
        templateBraceDepths.push(braceDepth);
        i += 2;
        continue;
      }
      i += 1;
      continue;
    }

    const ch = src[i];
    if (ch === '/' && src[i + 1] === '/') {
      while (i < n && src[i] !== '\n') i += 1;
      continue;
    }
    if (ch === '/' && src[i + 1] === '*') {
      i += 2;
      while (i + 1 < n && !(src[i] === '*' && src[i + 1] === '/')) i += 1;
      i = Math.min(n, i + 2);
      continue;
    }
    if (ch === '"' || ch === "'") {
      const q = ch;
      i += 1;
      while (i < n) {
        if (src[i] === '\\') {
          i += 2;
          continue;
        }
        if (src[i] === q) {
          i += 1;
          break;
        }
        i += 1;
      }
      continue;
    }
    if (ch === '`') {
      inTemplateLiteral = true;
      i += 1;
      continue;
    }
    if (ch === '{') {
      braceDepth += 1;
      i += 1;
      continue;
    }
    if (ch === '}') {
      if (
        templateBraceDepths.length > 0 &&
        templateBraceDepths[templateBraceDepths.length - 1] === braceDepth
      ) {
        templateBraceDepths.pop();
        braceDepth = Math.max(0, braceDepth - 1);
        inTemplateLiteral = true;
      } else {
        braceDepth = Math.max(0, braceDepth - 1);
      }
      i += 1;
      continue;
    }
    if (ch === '[') {
      bracketDepth += 1;
      i += 1;
      continue;
    }
    if (ch === ']') {
      bracketDepth = Math.max(0, bracketDepth - 1);
      i += 1;
      continue;
    }
    if (ch === '(') {
      parenDepth += 1;
      i += 1;
      continue;
    }
    if (ch === ')') {
      parenDepth -= 1;
      i += 1;
      continue;
    }
    i += 1;
  }

  return parenDepth === 0 && braceDepth === 0 && bracketDepth === 0 && !inTemplateLiteral ? i : -1;
}

function isSimpleAliasTerminator(src: string, pos: number): boolean {
  const n = src.length;
  let i = pos;
  let sawNewline = false;
  while (i < n) {
    const ch = src[i];
    if (ch === '\n' || ch === '\r') {
      sawNewline = true;
      i += 1;
      continue;
    }
    if (isWhitespace(ch)) {
      i += 1;
      continue;
    }
    if (ch === '/' && src[i + 1] === '/') {
      while (i < n && src[i] !== '\n') i += 1;
      continue;
    }
    if (ch === '/' && src[i + 1] === '*') {
      i += 2;
      while (i + 1 < n && !(src[i] === '*' && src[i + 1] === '/')) {
        if (src[i] === '\n' || src[i] === '\r') sawNewline = true;
        i += 1;
      }
      i = Math.min(n, i + 2);
      continue;
    }
    break;
  }
  if (i >= n) return true;
  const next = src[i];
  if (next === ';' || next === ',' || next === ')') return true;
  if (!sawNewline) return false;
  return !(
    next === '.' ||
    next === '(' ||
    next === '[' ||
    next === '?' ||
    next === '+' ||
    next === '-' ||
    next === '*' ||
    next === '/' ||
    next === '&' ||
    next === '|' ||
    next === '='
  );
}

function isCallableOrComponentAliasRhs(
  src: string,
  start: number,
  knownTopLevelComponents: ReadonlySet<string>,
  depth = 0,
): boolean {
  if (depth > 8) return false;
  const n = src.length;
  const p = skipJsWsAndComments(src, start);
  if (p >= n) return false;

  if (src[p] === '(') {
    const closeEnd = skipBalancedParens(src, p);
    if (closeEnd === -1) return false;
    const afterParen = skipJsWsAndComments(src, closeEnd);
    if (src[afterParen] === '=' && src[afterParen + 1] === '>') {
      return true;
    }
    if (isSimpleAliasTerminator(src, closeEnd)) {
      return isCallableOrComponentAliasRhs(src, p + 1, knownTopLevelComponents, depth + 1);
    }
    return false;
  }

  if (isIdentStart(src.charCodeAt(p))) {
    let end = p + 1;
    while (end < n && isIdentPart(src.charCodeAt(end))) end += 1;
    const ident = src.slice(p, end);
    if (ident === 'function') {
      return true;
    }
    const afterIdent = skipJsWsAndComments(src, end);
    if (ident === 'async' && afterIdent < n) {
      if (src[afterIdent] === '(') {
        const closeEnd = skipBalancedParens(src, afterIdent);
        if (closeEnd !== -1) {
          const afterAsyncParen = skipJsWsAndComments(src, closeEnd);
          if (src[afterAsyncParen] === '=' && src[afterAsyncParen + 1] === '>') {
            return true;
          }
        }
      } else if (isIdentStart(src.charCodeAt(afterIdent))) {
        let nextEnd = afterIdent + 1;
        while (nextEnd < n && isIdentPart(src.charCodeAt(nextEnd))) nextEnd += 1;
        const nextIdent = src.slice(afterIdent, nextEnd);
        if (nextIdent === 'function') return true;
        const afterNextIdent = skipJsWsAndComments(src, nextEnd);
        if (src[afterNextIdent] === '=' && src[afterNextIdent + 1] === '>') {
          return true;
        }
      }
    }
    if (src[afterIdent] === '=' && src[afterIdent + 1] === '>') {
      return true;
    }
    if (knownTopLevelComponents.has(ident) && isSimpleAliasTerminator(src, end)) {
      return true;
    }
  }

  return false;
}

function analyzeTopLevelBody(src: string): {
  hasTopLevelReturn: boolean;
  startsWithStatement: boolean;
  topLevelComponents: string[];
} {
  const n = src.length;
  let i = 0;
  let braceDepth = 0;
  let parenDepth = 0;
  let bracketDepth = 0;
  const templateBraceDepths: number[] = [];
  let inTemplateLiteral = false;
  let seenFirstToken = false;
  let startsWithStatement = false;
  let hasTopLevelReturn = false;
  let prevWasDot = false;
  let prevTopLevelChar = '';
  const topLevelComponents: string[] = [];
  const topLevelComponentSet = new Set<string>();

  while (i < n) {
    if (inTemplateLiteral) {
      const ch = src[i];
      if (ch === '\\') {
        i += 2;
        continue;
      }
      if (ch === '`') {
        inTemplateLiteral = false;
        if (braceDepth === 0 && parenDepth === 0 && bracketDepth === 0) {
          prevTopLevelChar = '`';
        }
        i += 1;
        continue;
      }
      if (ch === '$' && src[i + 1] === '{') {
        inTemplateLiteral = false;
        braceDepth += 1;
        templateBraceDepths.push(braceDepth);
        i += 2;
        continue;
      }
      i += 1;
      continue;
    }

    const ch = src[i];
    if (isWhitespace(ch)) {
      i += 1;
      continue;
    }
    if (ch === '/' && src[i + 1] === '/') {
      while (i < n && src[i] !== '\n') i += 1;
      continue;
    }
    if (ch === '/' && src[i + 1] === '*') {
      i += 2;
      while (i + 1 < n && !(src[i] === '*' && src[i + 1] === '/')) i += 1;
      i = Math.min(n, i + 2);
      continue;
    }
    if (ch === '"' || ch === "'") {
      seenFirstToken = true;
      prevWasDot = false;
      if (braceDepth === 0 && parenDepth === 0 && bracketDepth === 0) {
        prevTopLevelChar = ch;
      }
      const q = ch;
      i += 1;
      while (i < n) {
        if (src[i] === '\\') {
          i += 2;
          continue;
        }
        if (src[i] === q) {
          i += 1;
          break;
        }
        i += 1;
      }
      continue;
    }
    if (ch === '`') {
      seenFirstToken = true;
      prevWasDot = false;
      inTemplateLiteral = true;
      i += 1;
      continue;
    }
    if (ch === '{') {
      seenFirstToken = true;
      prevWasDot = false;
      braceDepth += 1;
      i += 1;
      continue;
    }
    if (ch === '}') {
      seenFirstToken = true;
      prevWasDot = false;
      if (
        templateBraceDepths.length > 0 &&
        templateBraceDepths[templateBraceDepths.length - 1] === braceDepth
      ) {
        templateBraceDepths.pop();
        braceDepth = Math.max(0, braceDepth - 1);
        inTemplateLiteral = true;
      } else {
        braceDepth = Math.max(0, braceDepth - 1);
        if (braceDepth === 0 && parenDepth === 0 && bracketDepth === 0) {
          prevTopLevelChar = '}';
        }
      }
      i += 1;
      continue;
    }
    if (ch === '(') {
      seenFirstToken = true;
      prevWasDot = false;
      parenDepth += 1;
      i += 1;
      continue;
    }
    if (ch === ')') {
      seenFirstToken = true;
      prevWasDot = false;
      parenDepth = Math.max(0, parenDepth - 1);
      if (braceDepth === 0 && parenDepth === 0 && bracketDepth === 0) {
        prevTopLevelChar = ')';
      }
      i += 1;
      continue;
    }
    if (ch === '[') {
      seenFirstToken = true;
      prevWasDot = false;
      bracketDepth += 1;
      i += 1;
      continue;
    }
    if (ch === ']') {
      seenFirstToken = true;
      prevWasDot = false;
      bracketDepth = Math.max(0, bracketDepth - 1);
      if (braceDepth === 0 && parenDepth === 0 && bracketDepth === 0) {
        prevTopLevelChar = ']';
      }
      i += 1;
      continue;
    }
    if (isIdentStart(ch.charCodeAt(0))) {
      const start = i;
      i += 1;
      while (i < n && isIdentPart(src.charCodeAt(i))) i += 1;
      const word = src.slice(start, i);
      const atTopLevel = braceDepth === 0 && parenDepth === 0 && bracketDepth === 0;
      if (!seenFirstToken) {
        seenFirstToken = true;
        if (atTopLevel && STATEMENT_START_KEYWORDS.has(word)) {
          startsWithStatement = true;
        }
      }
      if (atTopLevel && !prevWasDot && word === 'return') {
        hasTopLevelReturn = true;
      }
      const isExprFunctionPrefix =
        prevTopLevelChar === '=' ||
        prevTopLevelChar === ',' ||
        prevTopLevelChar === ':' ||
        prevTopLevelChar === '?' ||
        prevTopLevelChar === '!' ||
        prevTopLevelChar === '+' ||
        prevTopLevelChar === '-' ||
        prevTopLevelChar === '&' ||
        prevTopLevelChar === '|';
      if (atTopLevel && !prevWasDot && !isExprFunctionPrefix && word === 'function') {
        const p = skipJsWsAndComments(src, i);
        if (p < n && isIdentStart(src.charCodeAt(p))) {
          let nameEnd = p + 1;
          while (nameEnd < n && isIdentPart(src.charCodeAt(nameEnd))) nameEnd += 1;
          const declName = src.slice(p, nameEnd);
          if (isUpperStart(declName) && !topLevelComponentSet.has(declName)) {
            topLevelComponentSet.add(declName);
            topLevelComponents.push(declName);
          }
        }
      } else if (
        atTopLevel &&
        !prevWasDot &&
        (word === 'const' || word === 'let' || word === 'var')
      ) {
        const p = skipJsWsAndComments(src, i);
        if (p < n && isIdentStart(src.charCodeAt(p))) {
          let nameEnd = p + 1;
          while (nameEnd < n && isIdentPart(src.charCodeAt(nameEnd))) nameEnd += 1;
          const declName = src.slice(p, nameEnd);
          if (isUpperStart(declName)) {
            const eqPos = skipJsWsAndComments(src, nameEnd);
            if (
              eqPos < n &&
              src[eqPos] === '=' &&
              src[eqPos + 1] !== '=' &&
              src[eqPos + 1] !== '>' &&
              isCallableOrComponentAliasRhs(src, eqPos + 1, topLevelComponentSet) &&
              !topLevelComponentSet.has(declName)
            ) {
              topLevelComponentSet.add(declName);
              topLevelComponents.push(declName);
            }
          }
        }
      }
      prevWasDot = false;
      if (atTopLevel && word !== 'async') {
        prevTopLevelChar = '';
      }
      continue;
    }

    seenFirstToken = true;
    prevWasDot = ch === '.';
    if (braceDepth === 0 && parenDepth === 0 && bracketDepth === 0) {
      prevTopLevelChar = ch;
    }
    i += 1;
  }

  return { hasTopLevelReturn, startsWithStatement, topLevelComponents };
}

class JsxCompiler {
  private pos = 0;
  private readonly len: number;
  private readonly localComponents: Set<string>;
  private hasExportDefault = false;
  private exportedFnName: string | null = null;
  private lastTokenWasDot = false;
  private lastTokenWasOpenBracket = false;

  constructor(private readonly src: string) {
    this.len = src.length;
    this.localComponents = collectLocalComponentNames(src);
  }

  public compile(): string {
    const trimmed = this.src.trim();
    if (!trimmed) {
      throw new CompileFailure('EMPTY_SOURCE', 'UI JSX source is empty.', true);
    }

    // Bare JSX root: `<Stack>...</Stack>` or `<>...</>`
    if (trimmed.startsWith('<')) {
      this.skipWs();
      const expr = this.parseJsxElement();
      this.skipWsAndComments();
      if (this.pos < this.len) {
        // Could be semicolon after bare JSX
        if (this.src[this.pos] === ';') {
          this.pos += 1;
          this.skipWsAndComments();
        }
      }
      if (this.pos < this.len) {
        throw new CompileFailure('SYNTAX_ERROR', 'Unexpected trailing tokens after JSX root.', true);
      }
      return `const __ui_default__ = () => (${expr});`;
    }

    const compiledBody = this.transformJsSegment(null);

    if (this.hasExportDefault) {
      if (this.exportedFnName) {
        return `${compiledBody}\nconst __ui_default__ = ${this.exportedFnName};`;
      }
      return compiledBody;
    }

    const bodyInfo = analyzeTopLevelBody(compiledBody);

    // Component-body syntax advertised by PHASE2_UI_PROMPT:
    // `const [rate, setRate] = useState(5); return (<Stack>...</Stack>);`
    if (bodyInfo.hasTopLevelReturn) {
      return `const __ui_default__ = () => {\n${compiledBody}\n};`;
    }

    // Check if there is a top-level capitalized callable component declaration (e.g. `function App() {}`)
    if (bodyInfo.topLevelComponents.length > 0) {
      const candidate = bodyInfo.topLevelComponents.includes('App')
        ? 'App'
        : bodyInfo.topLevelComponents[bodyInfo.topLevelComponents.length - 1];
      return `${compiledBody}\nconst __ui_default__ = ${candidate};`;
    }

    // Mid-stream or statement-only component body (e.g. `const [rate, setRate] = useState(5);`)
    if (bodyInfo.startsWithStatement) {
      return `const __ui_default__ = () => {\n${compiledBody}\n};`;
    }

    // Otherwise treat as a bare expression (e.g. `() => <Stack />` or `(<Stack />)`)
    const exprBody = compiledBody.trimEnd().replace(/;+$/, '');
    return `const __ui_default__ = (function(){ const __v = (${exprBody}); return typeof __v === 'function' ? __v : () => __v; })();`;
  }

  private skipWs(): void {
    while (this.pos < this.len && isWhitespace(this.src[this.pos])) {
      this.pos += 1;
    }
  }

  private skipWsAndComments(): void {
    while (this.pos < this.len) {
      if (isWhitespace(this.src[this.pos])) {
        this.pos += 1;
        continue;
      }
      if (this.src[this.pos] === '/' && this.src[this.pos + 1] === '/') {
        this.pos += 2;
        while (this.pos < this.len && this.src[this.pos] !== '\n') this.pos += 1;
        continue;
      }
      if (this.src[this.pos] === '/' && this.src[this.pos + 1] === '*') {
        this.pos += 2;
        while (this.pos + 1 < this.len && !(this.src[this.pos] === '*' && this.src[this.pos + 1] === '/')) {
          this.pos += 1;
        }
        this.pos = Math.min(this.len, this.pos + 2);
        continue;
      }
      break;
    }
  }

  private peekJsxStart(): boolean {
    if (this.pos >= this.len || this.src[this.pos] !== '<') return false;
    const next = this.src[this.pos + 1];
    if (next === '>') return true;
    if (!next || !isIdentStart(next.charCodeAt(0))) return false;
    let j = this.pos + 1;
    while (j < this.len && isJsxIdentPart(this.src.charCodeAt(j))) j += 1;
    if (j >= this.len) return false;
    const after = this.src[j];
    return isWhitespace(after) || after === '>' || after === '/';
  }

  private checkBannedIdentifier(word: string, nextNonWsChar: string | undefined): void {
    if (word === 'import' && nextNonWsChar === '(') {
      throw new CompileFailure('FORBIDDEN_SYNTAX', 'Dynamic import() is forbidden in UI blocks.', false);
    }
    if (BANNED_IDENTIFIERS.has(word)) {
      throw new CompileFailure(
        'FORBIDDEN_IDENTIFIER',
        `Forbidden identifier "${word}" is not permitted in UI blocks.`,
        false,
      );
    }
  }

  private checkBannedStringKey(rawLiteral: string): void {
    if (!this.lastTokenWasOpenBracket) return;
    let unquoted = rawLiteral.slice(1, -1);
    try {
      if (rawLiteral[0] === '"') {
        unquoted = JSON.parse(rawLiteral);
      }
    } catch {
      // Keep raw slice
    }
    if (
      unquoted === '__proto__' ||
      unquoted === 'constructor' ||
      unquoted === 'prototype' ||
      unquoted === 'dangerouslySetInnerHTML'
    ) {
      throw new CompileFailure(
        'FORBIDDEN_IDENTIFIER',
        `Forbidden computed property "${unquoted}" is not permitted in UI blocks.`,
        false,
      );
    }
  }

  /**
   * Transforms a JS code segment until `stopAtBraceDepth === 0` (when `stopOnClosingBrace` is true)
   * or EOF (when `stopOnClosingBrace` is null).
   */
  private transformJsSegment(stopOnClosingBrace: boolean | null): string {
    const out: string[] = [];
    let braceDepth = 0;
    let exprStart = true;

    while (this.pos < this.len) {
      const ch = this.src[this.pos];

      // Whitespace
      if (isWhitespace(ch)) {
        const start = this.pos;
        while (this.pos < this.len && isWhitespace(this.src[this.pos])) this.pos += 1;
        out.push(this.src.slice(start, this.pos));
        continue;
      }

      // Line comment
      if (ch === '/' && this.src[this.pos + 1] === '/') {
        const start = this.pos;
        this.pos += 2;
        while (this.pos < this.len && this.src[this.pos] !== '\n') this.pos += 1;
        out.push(this.src.slice(start, this.pos));
        continue;
      }

      // Block comment
      if (ch === '/' && this.src[this.pos + 1] === '*') {
        const start = this.pos;
        this.pos += 2;
        let closed = false;
        while (this.pos + 1 < this.len) {
          if (this.src[this.pos] === '*' && this.src[this.pos + 1] === '/') {
            this.pos += 2;
            closed = true;
            break;
          }
          this.pos += 1;
        }
        if (!closed) {
          throw new CompileFailure('SYNTAX_ERROR', 'Unterminated block comment.', true);
        }
        out.push(this.src.slice(start, this.pos));
        continue;
      }

      // String literal
      if (ch === '"' || ch === "'") {
        const lit = this.readStringLiteral();
        this.checkBannedStringKey(lit);
        out.push(lit);
        exprStart = false;
        this.lastTokenWasDot = false;
        this.lastTokenWasOpenBracket = false;
        continue;
      }

      // Template literal (recursively transforms `${...}` expressions!)
      if (ch === '`') {
        out.push(this.transformTemplateLiteral());
        exprStart = false;
        this.lastTokenWasDot = false;
        this.lastTokenWasOpenBracket = false;
        continue;
      }

      // Regex literal
      if (ch === '/' && exprStart) {
        out.push(this.readRegexLiteral());
        exprStart = false;
        this.lastTokenWasDot = false;
        this.lastTokenWasOpenBracket = false;
        continue;
      }

      // JSX element in expression position
      if (ch === '<' && exprStart && this.peekJsxStart()) {
        out.push(this.parseJsxElement());
        exprStart = false;
        this.lastTokenWasDot = false;
        this.lastTokenWasOpenBracket = false;
        continue;
      }

      // Braces
      if (ch === '{') {
        braceDepth += 1;
        out.push('{');
        this.pos += 1;
        exprStart = true;
        this.lastTokenWasDot = false;
        this.lastTokenWasOpenBracket = false;
        continue;
      }
      if (ch === '}') {
        if (stopOnClosingBrace && braceDepth === 0) {
          return out.join('');
        }
        if (braceDepth > 0) braceDepth -= 1;
        out.push('}');
        this.pos += 1;
        exprStart = false;
        this.lastTokenWasDot = false;
        this.lastTokenWasOpenBracket = false;
        continue;
      }

      // Identifiers & keywords
      if (isIdentStart(ch.charCodeAt(0))) {
        const start = this.pos;
        this.pos += 1;
        while (this.pos < this.len && isIdentPart(this.src.charCodeAt(this.pos))) {
          this.pos += 1;
        }
        const word = this.src.slice(start, this.pos);

        // Look ahead past whitespace for `(` or `default`
        let la = this.pos;
        while (la < this.len && isWhitespace(this.src[la])) la += 1;
        const nextChar = la < this.len ? this.src[la] : undefined;

        this.checkBannedIdentifier(word, nextChar);

        // Rewrite top-level `export default`
        if (
          stopOnClosingBrace === null &&
          braceDepth === 0 &&
          !this.lastTokenWasDot &&
          word === 'export'
        ) {
          const savedPos = this.pos;
          this.skipWsAndComments();
          if (this.matchKeyword('default')) {
            this.hasExportDefault = true;
            this.skipWsAndComments();
            // Check `export default function Name(...)`
            if (this.peekKeyword('function')) {
              const fnKeywordEnd = this.pos + 'function'.length;
              let k = fnKeywordEnd;
              while (k < this.len && isWhitespace(this.src[k])) k += 1;
              if (k < this.len && isIdentStart(this.src.charCodeAt(k))) {
                const nameStart = k;
                while (k < this.len && isIdentPart(this.src.charCodeAt(k))) k += 1;
                this.exportedFnName = this.src.slice(nameStart, k);
                // Keep `function Name(...)` as-is; compile() appends `const __ui_default__ = Name;`
                exprStart = true;
                this.lastTokenWasDot = false;
                this.lastTokenWasOpenBracket = false;
                continue;
              }
            }
            out.push('const __ui_default__ = ');
            exprStart = true;
            this.lastTokenWasDot = false;
            this.lastTokenWasOpenBracket = false;
            continue;
          }
          this.pos = savedPos;
        }

        // Static `import` statements are disallowed (no module loader in sandbox)
        if (
          stopOnClosingBrace === null &&
          braceDepth === 0 &&
          !this.lastTokenWasDot &&
          word === 'import'
        ) {
          throw new CompileFailure('FORBIDDEN_SYNTAX', 'import declarations are not supported in UI blocks.', false);
        }

        out.push(word);
        exprStart = EXPR_START_KEYWORDS.has(word);
        this.lastTokenWasDot = false;
        this.lastTokenWasOpenBracket = false;
        continue;
      }

      // Numbers
      if (isDigit(ch.charCodeAt(0))) {
        const start = this.pos;
        this.pos += 1;
        while (this.pos < this.len && (isIdentPart(this.src.charCodeAt(this.pos)) || this.src[this.pos] === '.')) {
          this.pos += 1;
        }
        out.push(this.src.slice(start, this.pos));
        exprStart = false;
        this.lastTokenWasDot = false;
        this.lastTokenWasOpenBracket = false;
        continue;
      }

      // Punctuation / operators
      const three = this.src.slice(this.pos, this.pos + 3);
      if (
        three === '===' ||
        three === '!==' ||
        three === '>>>' ||
        three === '...' ||
        three === '&&=' ||
        three === '||=' ||
        three === '??='
      ) {
        out.push(three);
        this.pos += 3;
        exprStart = EXPR_START_PUNCT.has(three);
        this.lastTokenWasDot = false;
        this.lastTokenWasOpenBracket = false;
        continue;
      }

      const two = this.src.slice(this.pos, this.pos + 2);
      if (
        two === '=>' ||
        two === '&&' ||
        two === '||' ||
        two === '??' ||
        two === '==' ||
        two === '!=' ||
        two === '<=' ||
        two === '>=' ||
        two === '++' ||
        two === '--' ||
        two === '+=' ||
        two === '-=' ||
        two === '*=' ||
        two === '/=' ||
        two === '%=' ||
        two === '**' ||
        two === '<<' ||
        two === '>>' ||
        two === '?.'
      ) {
        out.push(two);
        this.pos += 2;
        exprStart = two !== '++' && two !== '--' && two !== '?.';
        this.lastTokenWasDot = two === '?.';
        this.lastTokenWasOpenBracket = false;
        continue;
      }

      out.push(ch);
      this.pos += 1;
      exprStart = EXPR_START_PUNCT.has(ch);
      this.lastTokenWasDot = ch === '.';
      this.lastTokenWasOpenBracket = ch === '[';
    }

    if (stopOnClosingBrace) {
      throw new CompileFailure('SYNTAX_ERROR', 'Expected closing "}" for JSX expression.', true);
    }

    return out.join('');
  }

  private peekKeyword(kw: string): boolean {
    if (!this.src.startsWith(kw, this.pos)) return false;
    const afterPos = this.pos + kw.length;
    if (afterPos < this.len && isIdentPart(this.src.charCodeAt(afterPos))) return false;
    return true;
  }

  private matchKeyword(kw: string): boolean {
    if (!this.peekKeyword(kw)) return false;
    this.pos += kw.length;
    return true;
  }

  private readStringLiteral(): string {
    const quote = this.src[this.pos];
    const start = this.pos;
    this.pos += 1;
    while (this.pos < this.len) {
      const c = this.src[this.pos];
      if (c === '\\') {
        this.pos += 2;
        continue;
      }
      if (c === quote) {
        this.pos += 1;
        return this.src.slice(start, this.pos);
      }
      this.pos += 1;
    }
    throw new CompileFailure('SYNTAX_ERROR', 'Unterminated string literal.', true);
  }

  private transformTemplateLiteral(): string {
    const out: string[] = ['`'];
    this.pos += 1; // consume opening `
    while (this.pos < this.len) {
      const c = this.src[this.pos];
      if (c === '\\') {
        out.push(this.src.slice(this.pos, this.pos + 2));
        this.pos += 2;
        continue;
      }
      if (c === '`') {
        out.push('`');
        this.pos += 1;
        return out.join('');
      }
      if (c === '$' && this.src[this.pos + 1] === '{') {
        out.push('${');
        this.pos += 2;
        out.push(this.transformJsSegment(true));
        if (this.pos >= this.len || this.src[this.pos] !== '}') {
          throw new CompileFailure('SYNTAX_ERROR', 'Unterminated template expression.', true);
        }
        out.push('}');
        this.pos += 1;
        continue;
      }
      out.push(c);
      this.pos += 1;
    }
    throw new CompileFailure('SYNTAX_ERROR', 'Unterminated template literal.', true);
  }

  private readRegexLiteral(): string {
    const start = this.pos;
    this.pos += 1; // consume opening /
    let inClass = false;
    while (this.pos < this.len) {
      const c = this.src[this.pos];
      if (c === '\\') {
        this.pos += 2;
        continue;
      }
      if (c === '[') inClass = true;
      else if (c === ']') inClass = false;
      else if (c === '/' && !inClass) {
        this.pos += 1;
        while (this.pos < this.len && isIdentPart(this.src.charCodeAt(this.pos))) {
          this.pos += 1;
        }
        return this.src.slice(start, this.pos);
      }
      this.pos += 1;
    }
    throw new CompileFailure('SYNTAX_ERROR', 'Unterminated regular expression literal.', true);
  }

  private parseJsxElement(): string {
    if (this.src[this.pos] !== '<') {
      throw new CompileFailure('SYNTAX_ERROR', 'Expected "<" to start JSX element.', true);
    }
    this.pos += 1; // consume '<'

    // Shorthand fragment <>...</>
    if (this.src[this.pos] === '>') {
      this.pos += 1;
      const children = this.parseJsxChildren('');
      return children.length > 0 ? `h(Fragment, null, ${children.join(', ')})` : 'h(Fragment, null)';
    }

    // Tag name
    const tagStart = this.pos;
    if (this.pos >= this.len || !isIdentStart(this.src.charCodeAt(this.pos))) {
      throw new CompileFailure('SYNTAX_ERROR', 'Expected JSX tag name.', true);
    }
    while (this.pos < this.len && isJsxIdentPart(this.src.charCodeAt(this.pos))) {
      this.pos += 1;
    }
    const tag = this.src.slice(tagStart, this.pos);

    // Reject member-expression tags like <Foo.Bar>
    if (this.src[this.pos] === '.') {
      throw new CompileFailure('DISALLOWED_TAG', `Member JSX tag "${tag}..." is not allowed.`, false);
    }

    // Validate tag against allowlist + Fragment + local capitalized components
    const isPrimitive = ALLOWED_UI_PRIMITIVES_SET.has(tag);
    const isFragment = tag === 'Fragment';
    const isLocalComp = isUpperStart(tag) && this.localComponents.has(tag);

    if (!isPrimitive && !isFragment && !isLocalComp) {
      throw new CompileFailure(
        'DISALLOWED_TAG',
        `Disallowed JSX tag <${tag}>. Only Cognitrix UI primitives and Fragment are allowed.`,
        false,
      );
    }

    // Parse attributes
    const propEntries: string[] = [];
    let selfClosing = false;

    while (this.pos < this.len) {
      this.skipWs();
      if (this.pos >= this.len) {
        throw new CompileFailure('SYNTAX_ERROR', `Unterminated opening tag <${tag}>.`, true);
      }
      if (this.src[this.pos] === '/' && this.src[this.pos + 1] === '>') {
        this.pos += 2;
        selfClosing = true;
        break;
      }
      if (this.src[this.pos] === '>') {
        this.pos += 1;
        break;
      }

      // Spread prop `{...expr}`
      if (this.src[this.pos] === '{') {
        this.pos += 1;
        this.skipWs();
        if (this.src.slice(this.pos, this.pos + 3) !== '...') {
          throw new CompileFailure('SYNTAX_ERROR', 'Expected spread operator "..." inside JSX prop brace.', true);
        }
        this.pos += 3;
        const spreadExpr = this.transformJsSegment(true).trim();
        if (this.pos >= this.len || this.src[this.pos] !== '}') {
          throw new CompileFailure('SYNTAX_ERROR', 'Unterminated spread prop.', true);
        }
        this.pos += 1;
        propEntries.push(`...(${spreadExpr})`);
        continue;
      }

      // Attribute name
      if (!isIdentStart(this.src.charCodeAt(this.pos))) {
        throw new CompileFailure('SYNTAX_ERROR', `Unexpected character "${this.src[this.pos]}" in <${tag}> attributes.`, true);
      }
      const attrStart = this.pos;
      while (this.pos < this.len && isJsxIdentPart(this.src.charCodeAt(this.pos))) {
        this.pos += 1;
      }
      const attrName = this.src.slice(attrStart, this.pos);
      const attrLower = attrName.toLowerCase();

      // Allow `id` on ArtifactImage/FilePreview so validateVNodeTree() can normalize it
      // into `props.nodeId` (and strip `id`). All other primitives still reject `id`.
      const isMediaHydrationId =
        attrName === 'id' && (tag === 'ArtifactImage' || tag === 'FilePreview');

      if (
        !isMediaHydrationId &&
        (FORBIDDEN_JSX_PROPS_STATIC.has(attrName) ||
          FORBIDDEN_JSX_PROPS_STATIC.has(attrLower) ||
          FORBIDDEN_PROPS.has(attrName) ||
          attrLower.startsWith('data-'))
      ) {
        throw new CompileFailure(
          'FORBIDDEN_PROP',
          `Forbidden JSX prop "${attrName}" on <${tag}>.`,
          false,
        );
      }

      this.skipWs();
      let valueExpr = 'true';
      let isStringAttr = false;

      if (this.src[this.pos] === '=') {
        this.pos += 1;
        this.skipWs();
        if (this.pos >= this.len) {
          throw new CompileFailure('SYNTAX_ERROR', `Expected value for prop "${attrName}".`, true);
        }
        if (this.src[this.pos] === '"' || this.src[this.pos] === "'") {
          const lit = this.readStringLiteral();
          isStringAttr = true;
          // Decode JSX HTML entities inside string attributes if needed and re-serialize safely
          const rawInner = lit.slice(1, -1);
          valueExpr = serializeJsStringLiteral(decodeJsxEntities(rawInner));
        } else if (this.src[this.pos] === '{') {
          this.pos += 1;
          const inner = this.transformJsSegment(true).trim();
          if (this.pos >= this.len || this.src[this.pos] !== '}') {
            throw new CompileFailure('SYNTAX_ERROR', `Unterminated expression for prop "${attrName}".`, true);
          }
          this.pos += 1;
          if (!inner) {
            throw new CompileFailure('SYNTAX_ERROR', `Empty JSX expression for prop "${attrName}".`, true);
          }
          valueExpr = `(${inner})`;
        } else {
          throw new CompileFailure('SYNTAX_ERROR', `Expected string or "{...}" for prop "${attrName}".`, true);
        }
      }

      // Reject inline string `on*` handlers (e.g. `onClick="alert(1)"`)
      if (attrLower.length > 2 && attrLower.startsWith('on') && isStringAttr) {
        throw new CompileFailure(
          'FORBIDDEN_PROP',
          `Inline string event handler "${attrName}" is forbidden.`,
          false,
        );
      }

      propEntries.push(`${serializeJsStringLiteral(attrName)}: ${valueExpr}`);
    }

    const propsCode = propEntries.length > 0 ? `{ ${propEntries.join(', ')} }` : 'null';
    const tagArg = isFragment ? 'Fragment' : isPrimitive ? serializeJsStringLiteral(tag) : tag;

    if (selfClosing) {
      return `h(${tagArg}, ${propsCode})`;
    }

    const children = this.parseJsxChildren(isFragment ? 'Fragment' : tag);
    return children.length > 0
      ? `h(${tagArg}, ${propsCode}, ${children.join(', ')})`
      : `h(${tagArg}, ${propsCode})`;
  }

  private parseJsxChildren(expectedTag: string): string[] {
    const children: string[] = [];

    while (this.pos < this.len) {
      const ch = this.src[this.pos];

      if (ch === '<') {
        if (this.src[this.pos + 1] === '/') {
          this.pos += 2;
          this.skipWs();
          const closeStart = this.pos;
          while (this.pos < this.len && isJsxIdentPart(this.src.charCodeAt(this.pos))) {
            this.pos += 1;
          }
          const closeTag = this.src.slice(closeStart, this.pos);
          this.skipWs();
          if (this.src[this.pos] !== '>') {
            throw new CompileFailure('SYNTAX_ERROR', `Expected ">" in closing tag </${closeTag}>.`, true);
          }
          this.pos += 1;
          if (closeTag !== expectedTag) {
            throw new CompileFailure(
              'SYNTAX_ERROR',
              `Mismatched closing tag </${closeTag}>; expected </${expectedTag}>.`,
              true,
            );
          }
          return children;
        }
        children.push(this.parseJsxElement());
        continue;
      }

      if (ch === '{') {
        this.pos += 1;
        const inner = this.transformJsSegment(true);
        if (this.pos >= this.len || this.src[this.pos] !== '}') {
          throw new CompileFailure('SYNTAX_ERROR', 'Unterminated JSX child expression.', true);
        }
        this.pos += 1;
        const stripped = stripComments(inner).trim();
        if (stripped.length > 0) {
          children.push(`(${inner.trim()})`);
        }
        continue;
      }

      // Raw JSX text until next '<' or '{'
      const textStart = this.pos;
      while (this.pos < this.len && this.src[this.pos] !== '<' && this.src[this.pos] !== '{') {
        this.pos += 1;
      }
      const normalized = normalizeJsxText(this.src.slice(textStart, this.pos));
      if (normalized.length > 0) {
        children.push(serializeJsStringLiteral(normalized));
      }
    }

    throw new CompileFailure('SYNTAX_ERROR', `Unclosed JSX tag <${expectedTag || ''}>.`, true);
  }
}

function stripComments(code: string): string {
  const out: string[] = [];
  let i = 0;
  const n = code.length;
  while (i < n) {
    const c = code[i];
    if (c === '"' || c === "'" || c === '`') {
      const q = c;
      const start = i;
      i += 1;
      while (i < n) {
        if (code[i] === '\\') {
          i += 2;
          continue;
        }
        if (code[i] === q) {
          i += 1;
          break;
        }
        i += 1;
      }
      out.push(code.slice(start, i));
      continue;
    }
    if (c === '/' && code[i + 1] === '/') {
      i += 2;
      while (i < n && code[i] !== '\n') i += 1;
      continue;
    }
    if (c === '/' && code[i + 1] === '*') {
      i += 2;
      while (i + 1 < n && !(code[i] === '*' && code[i + 1] === '/')) i += 1;
      i += 2;
      continue;
    }
    out.push(c);
    i += 1;
  }
  return out.join('');
}

/**
 * Compiles streamed or complete Cognitrix UI JSX into pure ES2020 JS calling `h()` and `Fragment`.
 * Performs streaming auto-close first, then strict static validation and recursive-descent JSX lowering.
 */
export function compileUiJsx(
  source: string,
  options?: { autoClose?: boolean },
): CompileUiJsxResult {
  if (typeof source !== 'string' || source.trim().length === 0) {
    return { ok: false, code: 'EMPTY_SOURCE', message: 'UI JSX source is empty.', recoverable: true };
  }
  if (source.length > MAX_UI_JSX_SOURCE_BYTES) {
    return {
      ok: false,
      code: 'SOURCE_TOO_LARGE',
      message: `UI JSX source exceeds ${MAX_UI_JSX_SOURCE_BYTES} characters.`,
      recoverable: false,
    };
  }

  const shouldAutoClose = options?.autoClose !== false;
  const closed = shouldAutoClose ? autoCloseJsx(source) : { text: source, autoClosed: false };

  try {
    const compiler = new JsxCompiler(closed.text);
    const code = compiler.compile();
    return { ok: true, code, autoClosed: closed.autoClosed };
  } catch (err) {
    if (err instanceof CompileFailure) {
      return {
        ok: false,
        code: err.code,
        message: err.message,
        recoverable: err.recoverable,
      };
    }
    return {
      ok: false,
      code: 'SYNTAX_ERROR',
      message: err instanceof Error ? err.message : String(err),
      recoverable: true,
    };
  }
}
