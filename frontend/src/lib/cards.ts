// Agent cards: reactive layouts an agent shows with the Show Card tool (v1 & v2).
// The server checks the card (cognitrix/cards/spec.py) and sends its clean
// shape on the tool outcome; this file re-validates every field before render.

import { isBlockedKey } from '@/lib/cardExpr';
import { normalizeStageTarget, type StageTarget } from '@/lib/stage';

export type ExprRef = { $expr: string };
export type ExprOr<T> = T | ExprRef;

export function isExprRef(v: unknown): v is ExprRef {
  return (
    Boolean(v) &&
    typeof v === 'object' &&
    !Array.isArray(v) &&
    typeof (v as Record<string, unknown>).$expr === 'string' &&
    ((v as Record<string, unknown>).$expr as string).trim().length > 0
  );
}

export type CardTone = 'neutral' | 'good' | 'bad' | 'ok' | 'warn' | 'danger' | 'info';
export type CardCalloutTone = 'neutral' | 'info' | 'ok' | 'warn' | 'danger';
export type CardProgressTone = 'neutral' | 'info' | 'ok' | 'warn' | 'danger';
export type CardProgressStepStatus = 'pending' | 'active' | 'done' | 'error';
export type CardChartKind = 'bar' | 'line' | 'area' | 'pie' | 'scatter';
export type CardGap = 'xs' | 'sm' | 'md' | 'lg';
export type CardSurface = 'none' | 'subtle' | 'panel';
export type CardButtonKind = 'agent_message' | 'local' | 'stage' | 'copy' | 'link';

export type CardLocalOp =
  | { op: 'set'; key: string; value?: unknown; expr?: string }
  | { op: 'toggle'; key: string }
  | { op: 'inc'; key: string; delta?: number; min?: number; max?: number }
  | { op: 'reset'; keys?: string[] };

export interface CardRepeat {
  items: string | unknown[];
  keyExpr?: string;
  as?: string;
  template?: CardBlock;
}

export interface CardBlockBase {
  id?: string;
  visibleWhen?: string;
  repeat?: CardRepeat;
}

export interface CardField {
  label: ExprOr<string>;
  value: ExprOr<string>;
  unit?: ExprOr<string>;
  change?: ExprOr<string>;
  tone?: ExprOr<CardTone>;
  sparkline?: ExprOr<number[]>;
}

export interface CardButton {
  label: ExprOr<string>;
  kind?: CardButtonKind;
  action?: string;
  value?: ExprOr<string>;
  style?: 'default' | 'primary' | 'danger';
  url?: string;
  ops?: CardLocalOp[];
  includeState?: string[];
  repeatable?: boolean;
  copyText?: ExprOr<string>;
  stageTarget?: StageTarget;
}

export interface CardSeries {
  name: ExprOr<string>;
  values: ExprOr<number[]>;
}

export interface CardChartReferenceLine {
  value: ExprOr<number>;
  label?: ExprOr<string>;
}

export interface CardTabItem {
  id: string;
  label: ExprOr<string>;
  blocks: CardBlock[];
}

export interface CardProgressStep {
  label: ExprOr<string>;
  status: ExprOr<CardProgressStepStatus>;
  detail?: ExprOr<string>;
}

export interface CardSelectOption {
  value: string;
  label: string;
}

export type CardBlock =
  | (CardBlockBase & { type: 'text'; text: ExprOr<string> })
  | (CardBlockBase & { type: 'fields'; items: CardField[] })
  | (CardBlockBase & {
      type: 'table';
      title?: ExprOr<string>;
      columns: string[];
      columnKeys?: string[];
      rows: ExprOr<Array<Array<ExprOr<string>>>>;
      numeric?: boolean[];
      searchable?: boolean;
      sortable?: boolean;
      maxVisibleRows?: number;
      selectStateKey?: string;
    })
  | (CardBlockBase & {
      type: 'chart';
      kind: CardChartKind;
      title?: ExprOr<string>;
      unit?: ExprOr<string>;
      labels: ExprOr<string[]>;
      series: CardSeries[];
      referenceLine?: CardChartReferenceLine;
      selectStateKey?: string;
    })
  | (CardBlockBase & { type: 'image'; url: string; alt?: string; external?: boolean })
  | (CardBlockBase & { type: 'divider' })
  | (CardBlockBase & { type: 'actions'; buttons: CardButton[] })
  | (CardBlockBase & { type: 'section'; title?: ExprOr<string>; blocks: CardBlock[] })
  | (CardBlockBase & {
      type: 'stack';
      direction?: 'vertical' | 'horizontal';
      gap?: CardGap;
      surface?: CardSurface;
      divider?: boolean;
      blocks: CardBlock[];
    })
  | (CardBlockBase & {
      type: 'grid';
      cols?: 1 | 2 | 3 | 4 | 'auto';
      gap?: CardGap;
      minColWidth?: number;
      blocks: CardBlock[];
    })
  | (CardBlockBase & {
      type: 'tabs';
      variant?: 'underline' | 'pill';
      stateKey?: string;
      defaultTab?: string;
      tabs: CardTabItem[];
    })
  | (CardBlockBase & {
      type: 'diff';
      title?: ExprOr<string>;
      before: ExprOr<string>;
      after: ExprOr<string>;
      beforeLabel?: ExprOr<string>;
      afterLabel?: ExprOr<string>;
      language?: string;
      layout?: 'auto' | 'unified' | 'split';
      collapseUnchanged?: boolean;
    })
  | (CardBlockBase & {
      type: 'code';
      code: ExprOr<string>;
      language?: string;
      filename?: ExprOr<string>;
      highlightLines?: number[];
      showLineNumbers?: boolean;
      copyable?: boolean;
    })
  | (CardBlockBase & {
      type: 'callout';
      title?: ExprOr<string>;
      text: ExprOr<string>;
      tone?: ExprOr<CardCalloutTone>;
      collapsible?: boolean;
      defaultCollapsed?: boolean;
    })
  | (CardBlockBase & {
      type: 'progress';
      mode?: 'bar' | 'steps';
      label?: ExprOr<string>;
      value?: ExprOr<number>;
      max?: ExprOr<number>;
      tone?: ExprOr<CardProgressTone>;
      steps?: ExprOr<CardProgressStep[]>;
    })
  | (CardBlockBase & {
      type: 'slider';
      label: ExprOr<string>;
      stateKey: string;
      min: number;
      max: number;
      step?: number;
      unit?: string;
      format?: 'number' | 'currency' | 'percent';
      currency?: string;
      description?: ExprOr<string>;
      disabled?: boolean;
    })
  | (CardBlockBase & {
      type: 'toggle';
      label: ExprOr<string>;
      stateKey: string;
      description?: ExprOr<string>;
      disabled?: boolean;
    })
  | (CardBlockBase & {
      type: 'select';
      label: ExprOr<string>;
      stateKey: string;
      options: CardSelectOption[];
      variant?: 'auto' | 'segmented' | 'dropdown';
      description?: ExprOr<string>;
      disabled?: boolean;
    })
  | (CardBlockBase & {
      type: 'input';
      label: ExprOr<string>;
      stateKey: string;
      inputType?: 'text' | 'number' | 'search';
      placeholder?: string;
      unit?: string;
      min?: number;
      max?: number;
      step?: number;
      description?: ExprOr<string>;
      disabled?: boolean;
    })
  | (CardBlockBase & {
      type: 'embed';
      title: string;
      html: string;
      fallback: string;
      height?: number;
    })
  | (CardBlockBase & {
      type: 'repeat';
      items: string | unknown[];
      keyExpr?: string;
      as?: string;
      template: CardBlock;
    });

export interface Card {
  id: string;
  version?: 1 | 2;
  title: string;
  subtitle?: string;
  state?: Record<string, unknown>;
  derived?: Record<string, string>;
  blocks: CardBlock[];
}

const MAX_BLOCK_DEPTH = 4;
const MAX_IMAGE_DATA_BYTES = 1_000_000;
const MAX_STATE_KEYS = 64;
const MAX_STATE_DEPTH = 3;
const MAX_EXPR_CHARS = 512;
export const MAX_EMBED_HTML_BYTES = 128 * 1024;
const MAX_EMBED_HEIGHT = 560;
const MIN_EMBED_HEIGHT = 120;
const MAX_REPEAT_ITEMS = 50;
const MAX_BUTTON_STATE_JSON = 1024;

const DATA_IMAGE_RE = /^data:image\/(png|jpeg|gif|webp);base64,[A-Za-z0-9+/=\s]+$/i;
const SAFE_API_IMAGE_RE = /^\/api\/v1\/[^\s\\]+$/;
const SAFE_LINK_PREFIX_RE = /^(https?:\/\/|\/(?!\/))/;
const ACTION_ID_RE = /^[A-Za-z0-9_.:-]{1,64}$/;

const CHART_KINDS: ReadonlySet<string> = new Set(['bar', 'line', 'area', 'pie', 'scatter']);
const CARD_TONES: ReadonlySet<string> = new Set(['neutral', 'good', 'bad', 'ok', 'warn', 'danger', 'info']);
const CALLOUT_TONES: ReadonlySet<string> = new Set(['neutral', 'info', 'ok', 'warn', 'danger']);
const PROGRESS_TONES: ReadonlySet<string> = new Set(['neutral', 'info', 'ok', 'warn', 'danger']);
const STEP_STATUSES: ReadonlySet<string> = new Set(['pending', 'active', 'done', 'error']);
const GAPS: ReadonlySet<string> = new Set(['xs', 'sm', 'md', 'lg']);
const SURFACES: ReadonlySet<string> = new Set(['none', 'subtle', 'panel']);

const textEncoder = typeof TextEncoder !== 'undefined' ? new TextEncoder() : null;

function utf8ByteLength(text: string): number {
  if (textEncoder) return textEncoder.encode(text).length;
  let bytes = 0;
  for (let i = 0; i < text.length; i += 1) {
    const code = text.charCodeAt(i);
    if (code < 0x80) bytes += 1;
    else if (code < 0x800) bytes += 2;
    else if (code >= 0xd800 && code <= 0xdbff) {
      bytes += 4;
      i += 1;
    } else bytes += 3;
  }
  return bytes;
}

const isObj = (v: unknown): v is Record<string, unknown> => Boolean(v) && typeof v === 'object' && !Array.isArray(v);
const str = (v: unknown): string => (typeof v === 'string' ? v : typeof v === 'number' && Number.isFinite(v) ? String(v) : '');
const num = (v: unknown): number | undefined => (typeof v === 'number' && Number.isFinite(v) ? v : undefined);
const strList = (v: unknown): string[] => (Array.isArray(v) ? v.map(str) : []);

function hasControlChars(value: string): boolean {
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code < 0x20 || code === 0x7f) return true;
  }
  return false;
}

function exprOrStr(v: unknown): ExprOr<string> | undefined {
  if (isExprRef(v)) return { $expr: v.$expr.trim().slice(0, MAX_EXPR_CHARS) };
  const s = str(v);
  return s ? s : undefined;
}

function exprOrStrAllowEmpty(v: unknown): ExprOr<string> {
  if (isExprRef(v)) return { $expr: v.$expr.trim().slice(0, MAX_EXPR_CHARS) };
  return str(v);
}

function exprOrNum(v: unknown): ExprOr<number> | undefined {
  if (isExprRef(v)) return { $expr: v.$expr.trim().slice(0, MAX_EXPR_CHARS) };
  const n = num(v);
  return n !== undefined ? n : undefined;
}

function exprOrNumArray(v: unknown): ExprOr<number[]> | undefined {
  if (isExprRef(v)) return { $expr: v.$expr.trim().slice(0, MAX_EXPR_CHARS) };
  if (!Array.isArray(v)) return undefined;
  return v.map((n) => (typeof n === 'number' && Number.isFinite(n) ? n : 0));
}

function exprOrStrArray(v: unknown): ExprOr<string[]> | undefined {
  if (isExprRef(v)) return { $expr: v.$expr.trim().slice(0, MAX_EXPR_CHARS) };
  if (!Array.isArray(v)) return undefined;
  return v.map(str);
}

function normalizeTone(raw: unknown): ExprOr<CardTone> {
  if (isExprRef(raw)) return { $expr: raw.$expr.trim().slice(0, MAX_EXPR_CHARS) };
  const s = str(raw).toLowerCase();
  if (s === 'positive') return 'good';
  if (s === 'negative') return 'bad';
  return CARD_TONES.has(s) ? (s as CardTone) : 'neutral';
}

function normalizeCalloutTone(raw: unknown): ExprOr<CardCalloutTone> {
  if (isExprRef(raw)) return { $expr: raw.$expr.trim().slice(0, MAX_EXPR_CHARS) };
  const s = str(raw).toLowerCase();
  if (s === 'good' || s === 'success') return 'ok';
  if (s === 'warning') return 'warn';
  if (s === 'bad' || s === 'error') return 'danger';
  return CALLOUT_TONES.has(s) ? (s as CardCalloutTone) : 'neutral';
}

function normalizeProgressTone(raw: unknown): ExprOr<CardProgressTone> {
  if (isExprRef(raw)) return { $expr: raw.$expr.trim().slice(0, MAX_EXPR_CHARS) };
  const s = str(raw).toLowerCase();
  if (s === 'good' || s === 'success') return 'ok';
  if (s === 'warning') return 'warn';
  if (s === 'bad' || s === 'error') return 'danger';
  return PROGRESS_TONES.has(s) ? (s as CardProgressTone) : 'neutral';
}

function normalizeStepStatus(raw: unknown): ExprOr<CardProgressStepStatus> {
  if (isExprRef(raw)) return { $expr: raw.$expr.trim().slice(0, MAX_EXPR_CHARS) };
  const s = str(raw).toLowerCase();
  if (s === 'complete' || s === 'completed' || s === 'ok') return 'done';
  if (s === 'running' || s === 'in_progress' || s === 'current') return 'active';
  if (s === 'failed' || s === 'danger') return 'error';
  return STEP_STATUSES.has(s) ? (s as CardProgressStepStatus) : 'pending';
}

/** Validate a CardButton link URL. Rejects protocol-relative `//evil.tld`, backslashes, and unsafe schemes. */
export function isSafeCardLinkUrl(raw: string): boolean {
  const url = raw.trim();
  if (!url || url.length > 2000 || hasControlChars(url) || /\s/.test(url) || url.includes('\\')) {
    return false;
  }
  if (!SAFE_LINK_PREFIX_RE.test(url)) return false;
  if (url.startsWith('/')) {
    // Reject protocol-relative `//` and `/\`
    return !url.startsWith('//') && !url.startsWith('/\\');
  }
  try {
    const parsed = new URL(url);
    return (parsed.protocol === 'http:' || parsed.protocol === 'https:') && Boolean(parsed.hostname);
  } catch {
    return false;
  }
}

/** Classify a Card image URL.
 *  - Safe raster `data:image/(png|jpeg|gif|webp);base64,` (<=1MB) and `/api/v1/...` -> `external: false`.
 *  - `https://` -> `external: true` (must render as zero-exfiltration click-to-load placeholder).
 *  - Rejects `http://`, `//`, `javascript:`, `data:image/svg+xml`, `data:text/html`, and invalid paths.
 */
export function classifyCardImageUrl(raw: string): { ok: true; url: string; external: boolean } | { ok: false } {
  const url = raw.trim();
  if (!url || hasControlChars(url)) return { ok: false };

  if (url.toLowerCase().startsWith('data:')) {
    if (url.length <= MAX_IMAGE_DATA_BYTES && DATA_IMAGE_RE.test(url)) {
      return { ok: true, url, external: false };
    }
    return { ok: false };
  }

  if (url.startsWith('/')) {
    if (url.includes('//') || !SAFE_API_IMAGE_RE.test(url)) return { ok: false };
    const pathOnly = url.split(/[?#]/)[0];
    if (!SAFE_API_IMAGE_RE.test(pathOnly)) return { ok: false };
    let decoded = pathOnly;
    for (let round = 0; round < 5; round += 1) {
      if (decoded.includes('//') || decoded.includes('\\') || hasControlChars(decoded)) {
        return { ok: false };
      }
      if (decoded.split('/').some((seg) => seg === '..')) return { ok: false };
      let next: string;
      try {
        next = decodeURIComponent(decoded);
      } catch {
        return { ok: false };
      }
      if (next === decoded) break;
      decoded = next;
    }
    if (decoded.includes('//') || decoded.includes('\\') || hasControlChars(decoded)) {
      return { ok: false };
    }
    if (decoded.split('/').some((seg) => seg === '..')) return { ok: false };
    try {
      if (decodeURIComponent(decoded) !== decoded) return { ok: false };
    } catch {
      return { ok: false };
    }
    return { ok: true, url, external: false };
  }

  if (url.startsWith('https://')) {
    if (/\s/.test(url) || url.includes('\\')) return { ok: false };
    try {
      const parsed = new URL(url);
      if (parsed.protocol === 'https:' && parsed.hostname) {
        return { ok: true, url, external: true };
      }
    } catch {
      return { ok: false };
    }
  }

  return { ok: false };
}

function sanitizeStateKey(raw: unknown): string | null {
  const key = str(raw).trim();
  if (!key || key.length > 64 || isBlockedKey(key)) return null;
  return key;
}

function sanitizeStateValue(value: unknown, depth: number): unknown {
  if (value === null) return null;
  if (typeof value === 'boolean' || typeof value === 'string') return value;
  if (typeof value === 'number') return Number.isFinite(value) ? value : null;
  if (depth >= MAX_STATE_DEPTH) return undefined;
  if (Array.isArray(value)) {
    const out: unknown[] = [];
    for (let i = 0; i < value.length; i += 1) {
      const cleaned = sanitizeStateValue(value[i], depth + 1);
      out.push(cleaned === undefined ? null : cleaned);
    }
    return out;
  }
  if (isObj(value)) {
    const out: Record<string, unknown> = {};
    for (const k of Object.keys(value)) {
      if (isBlockedKey(k)) continue;
      const cleaned = sanitizeStateValue(value[k], depth + 1);
      if (cleaned !== undefined) out[k] = cleaned;
    }
    return out;
  }
  return undefined;
}

function parseStateObject(raw: unknown): Record<string, unknown> | undefined {
  if (!isObj(raw)) return undefined;
  const out: Record<string, unknown> = {};
  let count = 0;
  for (const key of Object.keys(raw)) {
    if (count >= MAX_STATE_KEYS) break;
    if (!key || isBlockedKey(key)) continue;
    const cleaned = sanitizeStateValue(raw[key], 1);
    if (cleaned !== undefined) {
      out[key] = cleaned;
      count += 1;
    }
  }
  return count > 0 ? out : undefined;
}

function parseDerivedObject(raw: unknown): Record<string, string> | undefined {
  if (!isObj(raw)) return undefined;
  const out: Record<string, string> = {};
  let count = 0;
  for (const key of Object.keys(raw)) {
    if (count >= MAX_STATE_KEYS) break;
    if (!key || isBlockedKey(key)) continue;
    const val = raw[key];
    const expr = isExprRef(val) ? val.$expr.trim() : typeof val === 'string' ? val.trim() : '';
    if (expr && expr.length <= MAX_EXPR_CHARS) {
      out[key] = expr;
      count += 1;
    }
  }
  return count > 0 ? out : undefined;
}

function parseVisibleWhen(raw: unknown): string | undefined {
  if (isExprRef(raw)) return raw.$expr.trim().slice(0, MAX_EXPR_CHARS) || undefined;
  if (typeof raw === 'string') {
    const trimmed = raw.trim();
    return trimmed ? trimmed.slice(0, MAX_EXPR_CHARS) : undefined;
  }
  return undefined;
}

function parseRepeatItems(rawItems: unknown): string | unknown[] | undefined {
  if (isExprRef(rawItems)) {
    const expr = rawItems.$expr.trim().slice(0, MAX_EXPR_CHARS);
    return expr || undefined;
  }
  if (typeof rawItems === 'string') {
    const expr = rawItems.trim().slice(0, MAX_EXPR_CHARS);
    return expr || undefined;
  }
  if (Array.isArray(rawItems)) {
    return rawItems.slice(0, MAX_REPEAT_ITEMS).map((entry) => {
      const cleaned = sanitizeStateValue(entry, 1);
      return cleaned === undefined ? null : cleaned;
    });
  }
  return undefined;
}

function parseRepeat(raw: unknown, depth: number): CardRepeat | undefined {
  if (typeof raw === 'string') {
    const items = raw.trim().slice(0, MAX_EXPR_CHARS);
    return items ? { items } : undefined;
  }
  if (!isObj(raw)) return undefined;
  const rawItems = raw.items ?? raw.expr ?? raw.source ?? raw.each;
  const items = parseRepeatItems(rawItems);
  if (items === undefined) return undefined;
  const keyExpr = parseVisibleWhen(raw.keyExpr);
  const asAlias = str(raw.as).trim();
  const template = raw.template !== undefined && depth < MAX_BLOCK_DEPTH ? parseBlock(raw.template, depth + 1) : null;
  return {
    items,
    ...(keyExpr ? { keyExpr } : {}),
    ...(asAlias && !isBlockedKey(asAlias) ? { as: asAlias.slice(0, 32) } : {}),
    ...(template ? { template } : {}),
  };
}

function parseLocalOp(raw: unknown): CardLocalOp | null {
  if (!isObj(raw)) return null;
  const op = str(raw.op).trim().toLowerCase();
  if (op === 'reset') {
    const keys = Array.isArray(raw.keys)
      ? raw.keys.map((k) => sanitizeStateKey(k)).filter((k): k is string => k !== null)
      : undefined;
    return keys && keys.length > 0 ? { op: 'reset', keys } : { op: 'reset' };
  }
  const key = sanitizeStateKey(raw.key);
  if (!key) return null;
  if (op === 'toggle') {
    return { op: 'toggle', key };
  }
  if (op === 'inc' || op === 'increment') {
    const delta = num(raw.delta ?? raw.by);
    const min = num(raw.min);
    const max = num(raw.max);
    return {
      op: 'inc',
      key,
      ...(delta !== undefined ? { delta } : {}),
      ...(min !== undefined ? { min } : {}),
      ...(max !== undefined ? { max } : {}),
    };
  }
  if (op === 'set') {
    const expr = parseVisibleWhen(raw.expr);
    if (expr) return { op: 'set', key, expr };
    if (isExprRef(raw.value)) return { op: 'set', key, value: { $expr: raw.value.$expr.trim().slice(0, MAX_EXPR_CHARS) } };
    const cleaned = sanitizeStateValue(raw.value, 1);
    return { op: 'set', key, value: cleaned === undefined ? null : cleaned };
  }
  return null;
}

function parseButton(raw: unknown): CardButton | null {
  if (!isObj(raw)) return null;
  const label = exprOrStr(raw.label);
  if (!label) return null;

  const rawKind = str(raw.kind).trim().toLowerCase();
  const rawUrl = str(raw.url).trim();
  const styleRaw = str(raw.style).trim().toLowerCase();
  const style = (['primary', 'danger'].includes(styleRaw) ? styleRaw : 'default') as CardButton['style'];

  // Link button (explicit kind='link' or url provided)
  if (rawKind === 'link' || rawUrl) {
    if (!isSafeCardLinkUrl(rawUrl)) return null;
    return { label, ...(rawKind === 'link' ? { kind: 'link' } : {}), url: rawUrl };
  }

  // Local state mutation button
  if (rawKind === 'local' || (Array.isArray(raw.ops) && raw.ops.length > 0)) {
    const ops = (Array.isArray(raw.ops) ? raw.ops : [])
      .map(parseLocalOp)
      .filter((o): o is CardLocalOp => o !== null);
    if (ops.length === 0) return null;
    return { label, kind: 'local', ops, style };
  }

  // Stage pop-out button
  if (rawKind === 'stage') {
    if (raw.stageTarget !== undefined && raw.stageTarget !== null) {
      const normalized = normalizeStageTarget(raw.stageTarget);
      if (!normalized) return null;
      return { label, kind: 'stage', style, stageTarget: normalized };
    }
    return { label, kind: 'stage', style };
  }

  // Copy button
  if (rawKind === 'copy') {
    const copyText = exprOrStr(raw.copyText ?? raw.value);
    return { label, kind: 'copy', style, ...(copyText ? { copyText } : {}) };
  }

  // Default: agent_message button (100% v1 compatible)
  const rawAction = str(raw.action).trim();
  const action = rawAction && ACTION_ID_RE.test(rawAction) ? rawAction : 'button';
  const value = exprOrStr(raw.value);
  const includeState = Array.isArray(raw.includeState)
    ? raw.includeState
        .map((k) => sanitizeStateKey(k))
        .filter((k): k is string => k !== null)
        .slice(0, 32)
    : undefined;
  const repeatable = raw.repeatable === true ? true : undefined;

  return {
    label,
    ...(rawKind === 'agent_message' ? { kind: 'agent_message' } : {}),
    action,
    ...(value ? { value } : {}),
    style,
    ...(includeState && includeState.length > 0 ? { includeState } : {}),
    ...(repeatable ? { repeatable } : {}),
  };
}

function parseBaseMeta(raw: Record<string, unknown>, depth: number): CardBlockBase {
  const id = str(raw.id).trim();
  const visibleWhen = parseVisibleWhen(raw.visibleWhen);
  const repeat = raw.type !== 'repeat' ? parseRepeat(raw.repeat, depth) : undefined;
  return {
    ...(id && id.length <= 64 ? { id } : {}),
    ...(visibleWhen ? { visibleWhen } : {}),
    ...(repeat ? { repeat } : {}),
  };
}

function parseBlock(raw: unknown, depth = 0): CardBlock | null {
  if (!isObj(raw)) return null;
  const meta = parseBaseMeta(raw, depth);
  const type = str(raw.type).trim().toLowerCase();

  switch (type) {
    case 'text': {
      const text = exprOrStr(raw.text);
      return text ? { ...meta, type: 'text', text } : null;
    }

    case 'fields': {
      const rawItems = Array.isArray(raw.items) ? raw.items : [];
      const items: CardField[] = [];
      for (const f of rawItems) {
        if (!isObj(f)) continue;
        const label = exprOrStr(f.label);
        if (!label) continue;
        const value = exprOrStrAllowEmpty(f.value);
        const unit = exprOrStr(f.unit);
        const change = exprOrStr(f.change ?? f.delta);
        const tone = normalizeTone(f.tone);
        const sparkline = exprOrNumArray(f.sparkline);
        items.push({
          label,
          value,
          ...(unit ? { unit } : {}),
          ...(change ? { change } : {}),
          tone,
          ...(sparkline !== undefined ? { sparkline } : {}),
        });
      }
      return items.length ? { ...meta, type: 'fields', items } : null;
    }

    case 'table': {
      const rawCols = Array.isArray(raw.columns) ? raw.columns : [];
      const columns: string[] = [];
      const columnKeys: string[] = [];
      let hasDistinctKeys = false;
      for (const c of rawCols) {
        if (isObj(c)) {
          const key = str(c.key ?? c.id ?? c.label ?? c.header);
          const label = str(c.label ?? c.header ?? key);
          if (!label) continue;
          columns.push(label);
          columnKeys.push(key || label);
          if (key && key !== label) hasDistinctKeys = true;
        } else {
          const label = str(c);
          if (!label) continue;
          columns.push(label);
          columnKeys.push(label);
        }
      }
      if (!columns.length) return null;

      let rows: ExprOr<Array<Array<ExprOr<string>>>>;
      if (isExprRef(raw.rows)) {
        rows = { $expr: raw.rows.$expr.trim().slice(0, MAX_EXPR_CHARS) };
      } else {
        const rawRows = Array.isArray(raw.rows) ? raw.rows : [];
        rows = rawRows
          .map((r) => (Array.isArray(r) ? r.map(exprOrStrAllowEmpty) : null))
          .filter((r): r is Array<ExprOr<string>> => r !== null && r.length === columns.length);
      }

      const explicitColumnKeys = Array.isArray(raw.columnKeys) ? strList(raw.columnKeys) : undefined;
      const numeric = Array.isArray(raw.numeric) ? raw.numeric.map(Boolean) : undefined;
      const title = exprOrStr(raw.title);
      const searchable = typeof raw.searchable === 'boolean' ? raw.searchable : undefined;
      const sortable = typeof raw.sortable === 'boolean' ? raw.sortable : undefined;
      const maxVisibleRows = num(raw.maxVisibleRows);
      const selectStateKey = sanitizeStateKey(raw.selectStateKey);

      return {
        ...meta,
        type: 'table',
        columns,
        ...(explicitColumnKeys && explicitColumnKeys.length === columns.length
          ? { columnKeys: explicitColumnKeys }
          : hasDistinctKeys
            ? { columnKeys }
            : {}),
        rows,
        ...(numeric ? { numeric } : {}),
        ...(title ? { title } : {}),
        ...(searchable !== undefined ? { searchable } : {}),
        ...(sortable !== undefined ? { sortable } : {}),
        ...(maxVisibleRows !== undefined && maxVisibleRows > 0 ? { maxVisibleRows: Math.trunc(maxVisibleRows) } : {}),
        ...(selectStateKey ? { selectStateKey } : {}),
      };
    }

    case 'chart': {
      const kind = str(raw.kind).toLowerCase();
      if (!CHART_KINDS.has(kind)) return null;
      const labels = exprOrStrArray(raw.labels);
      if (!labels || (Array.isArray(labels) && labels.length === 0)) return null;

      const rawSeries = Array.isArray(raw.series) ? raw.series : [];
      const series: CardSeries[] = [];
      for (const s of rawSeries) {
        if (!isObj(s)) continue;
        const values = exprOrNumArray(s.values);
        if (!values) continue;
        if (Array.isArray(labels) && Array.isArray(values) && values.length !== labels.length) {
          continue;
        }
        series.push({
          name: exprOrStrAllowEmpty(s.name),
          values,
        });
      }
      if (!series.length) return null;

      let referenceLine: CardChartReferenceLine | undefined;
      if (isObj(raw.referenceLine)) {
        const refVal = exprOrNum(raw.referenceLine.value);
        if (refVal !== undefined) {
          const refLabel = exprOrStr(raw.referenceLine.label);
          referenceLine = { value: refVal, ...(refLabel ? { label: refLabel } : {}) };
        }
      }
      const title = exprOrStr(raw.title);
      const unit = exprOrStr(raw.unit);
      const selectStateKey = sanitizeStateKey(raw.selectStateKey);

      return {
        ...meta,
        type: 'chart',
        kind: kind as CardChartKind,
        labels,
        series,
        ...(title ? { title } : {}),
        ...(unit ? { unit } : {}),
        ...(referenceLine ? { referenceLine } : {}),
        ...(selectStateKey ? { selectStateKey } : {}),
      };
    }

    case 'image': {
      const classified = classifyCardImageUrl(str(raw.url));
      if (!classified.ok) return null;
      return {
        ...meta,
        type: 'image',
        url: classified.url,
        alt: str(raw.alt),
        external: classified.external,
      };
    }

    case 'divider':
      return { ...meta, type: 'divider' };

    case 'actions': {
      const buttons = (Array.isArray(raw.buttons) ? raw.buttons : [])
        .map(parseButton)
        .filter((b): b is CardButton => b !== null);
      return buttons.length ? { ...meta, type: 'actions', buttons } : null;
    }

    case 'section': {
      if (depth >= MAX_BLOCK_DEPTH) return null;
      const rawChildren = Array.isArray(raw.blocks) ? raw.blocks : Array.isArray(raw.children) ? raw.children : [];
      const blocks = rawChildren
        .map((b) => parseBlock(b, depth + 1))
        .filter((b): b is CardBlock => b !== null);
      const title = exprOrStr(raw.title);
      return blocks.length || title ? { ...meta, type: 'section', blocks, ...(title ? { title } : {}) } : null;
    }

    case 'stack': {
      if (depth >= MAX_BLOCK_DEPTH) return null;
      const rawChildren = Array.isArray(raw.blocks) ? raw.blocks : Array.isArray(raw.children) ? raw.children : [];
      const blocks = rawChildren
        .map((b) => parseBlock(b, depth + 1))
        .filter((b): b is CardBlock => b !== null);
      if (!blocks.length) return null;
      const dir = str(raw.direction).toLowerCase();
      const gap = str(raw.gap).toLowerCase();
      const surface = str(raw.surface).toLowerCase();
      return {
        ...meta,
        type: 'stack',
        ...(dir === 'horizontal' || dir === 'vertical' ? { direction: dir } : {}),
        ...(GAPS.has(gap) ? { gap: gap as CardGap } : {}),
        ...(SURFACES.has(surface) ? { surface: surface as CardSurface } : {}),
        ...(raw.divider === true ? { divider: true } : {}),
        blocks,
      };
    }

    case 'grid': {
      if (depth >= MAX_BLOCK_DEPTH) return null;
      const rawChildren = Array.isArray(raw.blocks) ? raw.blocks : Array.isArray(raw.children) ? raw.children : [];
      const blocks = rawChildren
        .map((b) => parseBlock(b, depth + 1))
        .filter((b): b is CardBlock => b !== null);
      if (!blocks.length) return null;
      const rawCols = raw.cols;
      const cols: 1 | 2 | 3 | 4 | 'auto' | undefined =
        rawCols === 'auto'
          ? 'auto'
          : rawCols === 1 || rawCols === 2 || rawCols === 3 || rawCols === 4
            ? rawCols
            : undefined;
      const gap = str(raw.gap).toLowerCase();
      const minColWidth = num(raw.minColWidth);
      return {
        ...meta,
        type: 'grid',
        ...(cols !== undefined ? { cols } : {}),
        ...(GAPS.has(gap) ? { gap: gap as CardGap } : {}),
        ...(minColWidth !== undefined && minColWidth >= 80 && minColWidth <= 640 ? { minColWidth: Math.round(minColWidth) } : {}),
        blocks,
      };
    }

    case 'tabs': {
      if (depth >= MAX_BLOCK_DEPTH) return null;
      const rawTabs = Array.isArray(raw.tabs) ? raw.tabs : Array.isArray(raw.items) ? raw.items : [];
      const tabs: CardTabItem[] = [];
      for (let i = 0; i < rawTabs.length; i += 1) {
        const t = rawTabs[i];
        if (!isObj(t)) continue;
        const label = exprOrStr(t.label ?? t.title);
        if (!label) continue;
        const rawChildren = Array.isArray(t.blocks) ? t.blocks : Array.isArray(t.children) ? t.children : [];
        const blocks = rawChildren
          .map((b) => parseBlock(b, depth + 1))
          .filter((b): b is CardBlock => b !== null);
        const tabId = str(t.id ?? t.value).trim() || `tab_${i}`;
        tabs.push({ id: tabId, label, blocks });
      }
      if (!tabs.length) return null;
      const variant = str(raw.variant).toLowerCase();
      const stateKey = sanitizeStateKey(raw.stateKey);
      const defaultTab = str(raw.defaultTab ?? raw.activeTab).trim();
      return {
        ...meta,
        type: 'tabs',
        ...(variant === 'pill' || variant === 'underline' ? { variant } : {}),
        ...(stateKey ? { stateKey } : {}),
        ...(defaultTab ? { defaultTab } : {}),
        tabs,
      };
    }

    case 'diff': {
      const before = exprOrStrAllowEmpty(raw.before ?? raw.old);
      const after = exprOrStrAllowEmpty(raw.after ?? raw.new);
      const title = exprOrStr(raw.title ?? raw.filename);
      const beforeLabel = exprOrStr(raw.beforeLabel);
      const afterLabel = exprOrStr(raw.afterLabel);
      const language = str(raw.language).trim();
      const layout = str(raw.layout).toLowerCase();
      return {
        ...meta,
        type: 'diff',
        ...(title ? { title } : {}),
        before,
        after,
        ...(beforeLabel ? { beforeLabel } : {}),
        ...(afterLabel ? { afterLabel } : {}),
        ...(language ? { language } : {}),
        ...(layout === 'auto' || layout === 'unified' || layout === 'split' ? { layout } : {}),
        ...(typeof raw.collapseUnchanged === 'boolean' ? { collapseUnchanged: raw.collapseUnchanged } : {}),
      };
    }

    case 'code': {
      const code = exprOrStrAllowEmpty(raw.code);
      if (!isExprRef(code) && !code) return null;
      const language = str(raw.language).trim();
      const filename = exprOrStr(raw.filename);
      const highlightLines = Array.isArray(raw.highlightLines)
        ? raw.highlightLines.filter((n): n is number => typeof n === 'number' && Number.isInteger(n) && n > 0)
        : undefined;
      return {
        ...meta,
        type: 'code',
        code,
        ...(language ? { language } : {}),
        ...(filename ? { filename } : {}),
        ...(highlightLines && highlightLines.length > 0 ? { highlightLines } : {}),
        ...(typeof raw.showLineNumbers === 'boolean' ? { showLineNumbers: raw.showLineNumbers } : {}),
        ...(typeof raw.copyable === 'boolean' ? { copyable: raw.copyable } : {}),
      };
    }

    case 'callout': {
      const text = exprOrStr(raw.text ?? raw.body);
      if (!text) return null;
      const title = exprOrStr(raw.title);
      const tone = normalizeCalloutTone(raw.tone);
      return {
        ...meta,
        type: 'callout',
        ...(title ? { title } : {}),
        text,
        tone,
        ...(typeof raw.collapsible === 'boolean' ? { collapsible: raw.collapsible } : {}),
        ...(typeof raw.defaultCollapsed === 'boolean' ? { defaultCollapsed: raw.defaultCollapsed } : {}),
      };
    }

    case 'progress': {
      const mode = str(raw.mode).toLowerCase();
      const label = exprOrStr(raw.label);
      const value = exprOrNum(raw.value);
      const max = exprOrNum(raw.max);
      const tone = normalizeProgressTone(raw.tone);
      let steps: ExprOr<CardProgressStep[]> | undefined;
      if (isExprRef(raw.steps)) {
        steps = { $expr: raw.steps.$expr.trim().slice(0, MAX_EXPR_CHARS) };
      } else if (Array.isArray(raw.steps)) {
        const parsedSteps = raw.steps
          .map((s): CardProgressStep | null => {
            if (typeof s === 'string' && s.trim()) {
              return { label: s.trim(), status: 'pending' };
            }
            if (!isObj(s)) return null;
            const stepLabel = exprOrStr(s.label ?? s.title ?? s.name);
            if (!stepLabel) return null;
            const detail = exprOrStr(s.detail ?? s.description);
            return {
              label: stepLabel,
              status: normalizeStepStatus(s.status),
              ...(detail ? { detail } : {}),
            };
          })
          .filter((s): s is CardProgressStep => s !== null);
        if (parsedSteps.length > 0) steps = parsedSteps;
      }
      const hasSteps = Boolean(steps && (isExprRef(steps) || steps.length > 0));
      if (mode === 'steps' && !hasSteps) return null;
      if (value === undefined && !hasSteps) return null;
      return {
        ...meta,
        type: 'progress',
        ...(mode === 'bar' || mode === 'steps' ? { mode } : {}),
        ...(label ? { label } : {}),
        ...(value !== undefined ? { value } : {}),
        ...(max !== undefined ? { max } : {}),
        tone,
        ...(hasSteps && steps ? { steps } : {}),
      };
    }

    case 'slider': {
      const label = exprOrStr(raw.label);
      const stateKey = sanitizeStateKey(raw.stateKey);
      const min = num(raw.min);
      const max = num(raw.max);
      if (!label || !stateKey || min === undefined || max === undefined || max <= min) return null;
      const step = num(raw.step);
      const unit = str(raw.unit).trim();
      const format = str(raw.format).toLowerCase();
      const currency = str(raw.currency).trim().toUpperCase();
      const description = exprOrStr(raw.description);
      return {
        ...meta,
        type: 'slider',
        label,
        stateKey,
        min,
        max,
        ...(step !== undefined && step > 0 ? { step } : {}),
        ...(unit ? { unit } : {}),
        ...(format === 'number' || format === 'currency' || format === 'percent' ? { format } : {}),
        ...(currency && /^[A-Z]{3}$/.test(currency) ? { currency } : {}),
        ...(description ? { description } : {}),
        ...(typeof raw.disabled === 'boolean' ? { disabled: raw.disabled } : {}),
      };
    }

    case 'toggle': {
      const label = exprOrStr(raw.label);
      const stateKey = sanitizeStateKey(raw.stateKey);
      if (!label || !stateKey) return null;
      const description = exprOrStr(raw.description);
      return {
        ...meta,
        type: 'toggle',
        label,
        stateKey,
        ...(description ? { description } : {}),
        ...(typeof raw.disabled === 'boolean' ? { disabled: raw.disabled } : {}),
      };
    }

    case 'select': {
      const label = exprOrStr(raw.label);
      const stateKey = sanitizeStateKey(raw.stateKey);
      if (!label || !stateKey || !Array.isArray(raw.options)) return null;
      const options: CardSelectOption[] = [];
      for (const opt of raw.options) {
        if (typeof opt === 'string' || typeof opt === 'number') {
          const val = String(opt);
          options.push({ value: val, label: val });
        } else if (isObj(opt)) {
          const val = str(opt.value);
          const optLabel = str(opt.label) || val;
          if (val !== '' || optLabel !== '') {
            options.push({ value: val, label: optLabel });
          }
        }
      }
      if (!options.length) return null;
      const variant = str(raw.variant).toLowerCase();
      const description = exprOrStr(raw.description);
      return {
        ...meta,
        type: 'select',
        label,
        stateKey,
        options,
        ...(variant === 'auto' || variant === 'segmented' || variant === 'dropdown' ? { variant } : {}),
        ...(description ? { description } : {}),
        ...(typeof raw.disabled === 'boolean' ? { disabled: raw.disabled } : {}),
      };
    }

    case 'input': {
      const label = exprOrStr(raw.label);
      const stateKey = sanitizeStateKey(raw.stateKey);
      if (!label || !stateKey) return null;
      const inputType = str(raw.inputType).toLowerCase();
      const placeholder = str(raw.placeholder);
      const unit = str(raw.unit).trim();
      const min = num(raw.min);
      const max = num(raw.max);
      const step = num(raw.step);
      const description = exprOrStr(raw.description);
      return {
        ...meta,
        type: 'input',
        label,
        stateKey,
        ...(inputType === 'text' || inputType === 'number' || inputType === 'search' ? { inputType } : {}),
        ...(placeholder ? { placeholder } : {}),
        ...(unit ? { unit } : {}),
        ...(min !== undefined ? { min } : {}),
        ...(max !== undefined ? { max } : {}),
        ...(step !== undefined && step > 0 ? { step } : {}),
        ...(description ? { description } : {}),
        ...(typeof raw.disabled === 'boolean' ? { disabled: raw.disabled } : {}),
      };
    }

    case 'embed': {
      const title = str(raw.title).trim();
      const html = typeof raw.html === 'string' ? raw.html : '';
      const fallback = str(raw.fallback).trim();
      if (!title || !html || !fallback || utf8ByteLength(html) > MAX_EMBED_HTML_BYTES) return null;
      const rawHeight = num(raw.height);
      const height =
        rawHeight !== undefined
          ? Math.min(MAX_EMBED_HEIGHT, Math.max(MIN_EMBED_HEIGHT, Math.round(rawHeight)))
          : undefined;
      return {
        ...meta,
        type: 'embed',
        title,
        html,
        fallback,
        ...(height !== undefined ? { height } : {}),
      };
    }

    case 'repeat': {
      if (depth >= MAX_BLOCK_DEPTH) return null;
      const rawItems = raw.items ?? raw.expr ?? raw.source ?? raw.each;
      const items = parseRepeatItems(rawItems);
      if (items === undefined) return null;
      const template = parseBlock(raw.template, depth + 1);
      if (!template) return null;
      const keyExpr = parseVisibleWhen(raw.keyExpr);
      const asAlias = str(raw.as).trim();
      return {
        ...meta,
        type: 'repeat',
        items,
        ...(keyExpr ? { keyExpr } : {}),
        ...(asAlias && !isBlockedKey(asAlias) ? { as: asAlias.slice(0, 32) } : {}),
        template,
      };
    }

    default:
      return null;
  }
}

/** A card from a tool outcome, or null when it isn't one. */
export function parseCard(value: unknown): Card | null {
  if (!isObj(value) || !Array.isArray(value.blocks)) return null;
  const blocks = value.blocks
    .map((b) => parseBlock(b, 0))
    .filter((b): b is CardBlock => b !== null);
  const title = str(value.title);
  if (!title && !blocks.length) return null;
  const subtitle = str(value.subtitle);
  const version = value.version === 2 ? 2 : value.version === 1 ? 1 : undefined;
  const state = parseStateObject(value.state);
  const derived = parseDerivedObject(value.derived);
  return {
    id: str(value.id) || 'card',
    ...(version !== undefined ? { version } : {}),
    title,
    ...(subtitle ? { subtitle } : {}),
    ...(state ? { state } : {}),
    ...(derived ? { derived } : {}),
    blocks,
  };
}

function collapseInlineText(raw: string): string {
  return raw.replace(/[\r\n]+/g, ' ').trim();
}

/** What the agent is told when a button is pressed (matches the server's
 *  cognitrix.cards.button_message). Includes allowlisted `includeState` keys as `, state: {...}`. */
export function buttonMessage(
  card: Card,
  button: CardButton,
  state?: Record<string, unknown>,
): string {
  const rawAction = (button.action || 'button').trim();
  const action = ACTION_ID_RE.test(rawAction) ? rawAction : 'button';
  const rawLabel = isExprRef(button.label) ? action : button.label;
  const label = collapseInlineText(rawLabel).slice(0, 60) || action.slice(0, 60) || 'button';
  const title = collapseInlineText(card.title || 'card').slice(0, 200) || 'card';
  const valueStr = button.value && !isExprRef(button.value) ? collapseInlineText(button.value) : '';

  const parts: string[] = [];
  if (valueStr) {
    parts.push(`value: ${valueStr}`);
  }
  if (button.includeState && button.includeState.length > 0 && state && isObj(state)) {
    const trimmed: Record<string, unknown> = {};
    let lastValidJson = '';
    for (const key of button.includeState) {
      if (!key || isBlockedKey(key)) continue;
      if (!Object.prototype.hasOwnProperty.call(state, key) || state[key] === undefined) continue;
      const candidate = { ...trimmed, [key]: state[key] };
      try {
        const serialized = JSON.stringify(candidate);
        if (serialized && serialized.length <= MAX_BUTTON_STATE_JSON) {
          trimmed[key] = state[key];
          lastValidJson = serialized;
        } else {
          break;
        }
      } catch {
        break;
      }
    }
    if (lastValidJson) {
      parts.push(`state: ${lastValidJson}`);
    }
  }
  const extra = parts.length > 0 ? `, ${parts.join(', ')}` : '';
  return `[Pressed "${label}" on card "${title}" (action: ${action}${extra})]`;
}

const PRESS_PREFIX = '[Pressed "';
const PRESS_ON_CARD = '" on card "';
const PRESS_ACTION_SEP = '" (action: ';
const PRESS_SUFFIX = ')]';

export interface ParsedPress {
  label: string;
  card: string;
  action: string;
  state?: Record<string, unknown>;
}

/** A button-press message, shown in the chat as a small line, or null.
 *  Linear single-pass parser: avoids regex backtracking and prevents `value` from spoofing `state`. */
export function parsePress(text: string): ParsedPress | null {
  const s = text.trim();
  if (!s.startsWith(PRESS_PREFIX) || !s.endsWith(PRESS_SUFFIX)) return null;

  const labelStart = PRESS_PREFIX.length;
  const onCardIdx = s.indexOf(PRESS_ON_CARD, labelStart);
  if (onCardIdx === -1) return null;
  const label = s.slice(labelStart, onCardIdx);
  if (label.length < 1 || label.length > 60 || label.includes('\n') || label.includes('\r')) {
    return null;
  }

  const cardStart = onCardIdx + PRESS_ON_CARD.length;
  const actionSepIdx = s.indexOf(PRESS_ACTION_SEP, cardStart);
  if (actionSepIdx === -1) return null;
  const card = s.slice(cardStart, actionSepIdx);
  if (card.length > 200 || card.includes('\n') || card.includes('\r')) {
    return null;
  }

  const bodyStart = actionSepIdx + PRESS_ACTION_SEP.length;
  const bodyEnd = s.length - PRESS_SUFFIX.length;
  if (bodyStart >= bodyEnd) return null;

  const commaIdx = s.indexOf(',', bodyStart);
  const actionEnd = commaIdx === -1 || commaIdx > bodyEnd ? bodyEnd : commaIdx;
  const action = s.slice(bodyStart, actionEnd);
  if (!ACTION_ID_RE.test(action)) return null;

  const result: ParsedPress = { label, card, action };
  if (actionEnd === bodyEnd) return result;

  const tail = s.slice(actionEnd, bodyEnd);
  if (tail.startsWith(', state: ')) {
    const stateRaw = tail.slice(', state: '.length);
    if (!stateRaw.startsWith('{') || !stateRaw.endsWith('}')) return null;
    try {
      const parsed: unknown = JSON.parse(stateRaw);
      const clean = parseStateObject(parsed);
      if (clean) result.state = clean;
    } catch {
      // Malformed state JSON: still recognize the button press header
    }
    return result;
  }

  if (tail.startsWith(', value: ')) {
    // Value is opaque text; do not scan inside it for `, state:` (prevents value->state spoofing).
    if (tail.includes('\n') || tail.includes('\r')) return null;
    return result;
  }

  return null;
}

const ACTION_EVENT = 'cognitrix:card-action';

/** Ask the open chat to send a card press. Returns null when no chat is
 *  listening, otherwise whether the message was sent. */
export function requestCardAction(text: string): Promise<boolean> | null {
  const detail: { text: string; result?: Promise<boolean> } = { text };
  const event = new CustomEvent(ACTION_EVENT, { detail, cancelable: true });
  if (window.dispatchEvent(event)) return null;
  return detail.result ?? Promise.resolve(true);
}

export function onCardAction(handler: (text: string) => boolean | Promise<boolean>): () => void {
  const listener = (event: Event) => {
    const detail = (event as CustomEvent<{ text?: string; result?: Promise<boolean> }>).detail;
    if (!detail?.text) return;
    event.preventDefault();
    detail.result = Promise.resolve(handler(detail.text)).then((ok) => ok !== false, () => false);
  };
  window.addEventListener(ACTION_EVENT, listener);
  return () => window.removeEventListener(ACTION_EVENT, listener);
}
