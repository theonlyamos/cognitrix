import { useSyncExternalStore } from 'react';
import type { HydrationPayload, VElementNode, VNode } from '@/components/ui-runtime/vdomTypes';
import { api } from '@/lib/api';
import { getCardOverrides, patchCardState } from '@/lib/cardStateStore';
import { QuickJsWorkerPool } from '@/lib/quickjsWorkerPool';

const MAX_REGISTERED_UI_BLOCKS = 200;
const MAX_STATE_MIRROR_KEYS = 64;

export interface UiBlockRecord {
  blockId: string;
  sessionId?: string;
  /** Originating turn/message scope (block ids restart every turn). */
  scope?: string;
  title?: string;
  source: string;
  rev: number;
  complete: boolean;
  fallbackMarkdown?: string;
  fallbackReason?: string;
  hydrations: Record<string, HydrationPayload>;
  stateSnapshot: Record<string, unknown>;
  lastVNode: VNode | null;
}

export interface UiBlockRecordInput {
  blockId: string;
  sessionId?: string;
  scope?: string;
  title?: string;
  source: string;
  rev?: number;
  complete?: boolean;
  fallbackMarkdown?: string;
  fallbackReason?: string;
  hydrations?: Record<string, HydrationPayload>;
  stateSnapshot?: Record<string, unknown>;
  lastVNode?: VNode | null;
  /** Set `false` to update the in-memory registry without dirtying `cardStateStore`. */
  persistState?: boolean;
}

export type UiBlockRuntimePatch = Partial<
  Pick<
    UiBlockRecord,
    | 'title'
    | 'source'
    | 'rev'
    | 'complete'
    | 'fallbackMarkdown'
    | 'fallbackReason'
    | 'hydrations'
    | 'stateSnapshot'
    | 'lastVNode'
  >
>;

const registry = new Map<string, UiBlockRecord>();
const listeners = new Set<() => void>();

let sharedPool: QuickJsWorkerPool | null = null;
let testPoolOverride: QuickJsWorkerPool | null = null;

function emit(): void {
  for (const listener of Array.from(listeners)) {
    listener();
  }
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

function isPlainRecord(value: unknown): value is Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false;
  const proto = Object.getPrototypeOf(value);
  return proto === Object.prototype || proto === null;
}

function cloneJsonRecord(raw: Record<string, unknown> | undefined): Record<string, unknown> {
  if (!isPlainRecord(raw)) return {};
  const out: Record<string, unknown> = {};
  for (const key of Object.keys(raw)) {
    if (key === '__proto__' || key === 'constructor' || key === 'prototype') continue;
    const val = raw[key];
    if (val !== undefined) out[key] = val;
  }
  return out;
}

function cloneHydrations(
  raw: Record<string, HydrationPayload> | undefined,
): Record<string, HydrationPayload> {
  if (!raw || typeof raw !== 'object') return {};
  const out: Record<string, HydrationPayload> = {};
  for (const key of Object.keys(raw)) {
    if (key === '__proto__' || key === 'constructor' || key === 'prototype') continue;
    const entry = raw[key];
    if (entry && typeof entry === 'object') {
      out[key] = entry;
    }
  }
  return out;
}

function shallowJsonEqual(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true;
  try {
    return JSON.stringify(a) === JSON.stringify(b);
  } catch {
    return false;
  }
}

function mirrorStateSnapshotToCardStore(
  sessionId: string | undefined,
  blockId: string,
  stateSnapshot: Record<string, unknown>,
  scope?: string,
): void {
  const keys = Object.keys(stateSnapshot);
  if (keys.length === 0) return;

  const storeCardId = uiBlockCardStateId(blockId, scope);
  const existing = getCardOverrides(sessionId, storeCardId);
  const delta: Record<string, unknown> = {};
  let changed = false;

  for (let i = 0; i < keys.length && i < MAX_STATE_MIRROR_KEYS; i += 1) {
    const k = keys[i];
    if (!k || k === '__proto__' || k === 'constructor' || k === 'prototype') continue;
    const nextVal = stateSnapshot[k];
    if (nextVal === undefined) continue;
    if (!Object.prototype.hasOwnProperty.call(existing, k) || !shallowJsonEqual(existing[k], nextVal)) {
      delta[k] = nextVal;
      changed = true;
    }
  }

  if (changed) {
    patchCardState(sessionId, storeCardId, delta);
  }
}

function enforceLruLimit(): void {
  while (registry.size > MAX_REGISTERED_UI_BLOCKS) {
    const oldestKey = registry.keys().next().value;
    if (oldestKey === undefined) break;
    registry.delete(oldestKey);
  }
}

function cleanScope(scope: string | null | undefined): string | undefined {
  if (typeof scope !== 'string') return undefined;
  const trimmed = scope.trim();
  return trimmed ? trimmed : undefined;
}

function cleanSessionId(sessionId: string | null | undefined): string | undefined {
  return typeof sessionId === 'string' && sessionId.trim() && sessionId.trim() !== 'local'
    ? sessionId.trim()
    : undefined;
}

/**
 * Canonical storage key for a live Phase 2 UI block in the Stage/host registry.
 *
 * Block ids restart every turn (`ui-block-1`...), so blocks are scoped by
 * their originating turn/message (`scope`) as well as the session. `/` never
 * appears in a session id, scope or block id, so scoped keys can't collide
 * with unscoped ones.
 */
export function uiBlockKey(
  sessionId: string | null | undefined,
  blockId: string,
  scope?: string | null,
): string {
  const session = sessionId && sessionId.trim() ? sessionId.trim() : 'local';
  const turn = cleanScope(scope);
  return turn ? `${session}:${turn}/${blockId}` : `${session}:${blockId}`;
}

const BACKEND_CARD_ID_SAFE_RE = /^[A-Za-z0-9_.:-]+$/;
const MAX_BACKEND_CARD_ID_LEN = 128;

function fnv1aPairHex(input: string): string {
  let h1 = 0x811c9dc5;
  let h2 = 0x050c5d1f;
  for (let i = 0; i < input.length; i += 1) {
    const c = input.charCodeAt(i);
    h1 ^= c;
    h1 = Math.imul(h1, 0x01000193) >>> 0;
    h2 ^= c ^ (i & 0xff);
    h2 = Math.imul(h2, 0x01000193) >>> 0;
  }
  return `${h1.toString(16).padStart(8, '0')}${h2.toString(16).padStart(8, '0')}`;
}

function sanitizeCardIdFragment(raw: string): string {
  return raw.replace(/[^A-Za-z0-9_.:-]+/g, '_');
}

/**
 * Namespaced `cardStateStore` ID for persisting live Phase 2 block state across
 * Stage pop-out & reloads.
 *
 * Always produces a single URL path segment matching backend `_validate_card_id`
 * (`^[A-Za-z0-9_.:-]{1,128}$`) without `/` so `/sessions/{id}/cards/{card_id}/state`
 * accepts scoped UI state writes. Scoped IDs use a length-prefixed `ui.s:` format
 * so scopes or block IDs containing `:` never collide with each other or with
 * unscoped `ui:<blockId>` IDs.
 */
export function uiBlockCardStateId(blockId: string, scope?: string | null): string {
  const cleanId = blockId.trim() || 'ui-block';
  const turn = cleanScope(scope);
  if (!turn) {
    if (BACKEND_CARD_ID_SAFE_RE.test(cleanId) && 3 + cleanId.length <= MAX_BACKEND_CARD_ID_LEN) {
      return `ui:${cleanId}`;
    }
    const digest = fnv1aPairHex(`\u0000${cleanId}`);
    const prefix = sanitizeCardIdFragment(cleanId).slice(0, MAX_BACKEND_CARD_ID_LEN - 6 - digest.length);
    return `ui.h:${prefix}:${digest}`;
  }

  if (BACKEND_CARD_ID_SAFE_RE.test(turn) && BACKEND_CARD_ID_SAFE_RE.test(cleanId)) {
    const candidate = `ui.s:${turn.length}.${turn}:${cleanId}`;
    if (candidate.length <= MAX_BACKEND_CARD_ID_LEN) {
      return candidate;
    }
  }

  const digest = fnv1aPairHex(`${turn}\u0000${cleanId}`);
  const safeTurn = sanitizeCardIdFragment(turn).slice(0, 48);
  const safeId = sanitizeCardIdFragment(cleanId).slice(0, 48);
  const prefix = `${safeTurn}.${safeId}`.slice(0, MAX_BACKEND_CARD_ID_LEN - 6 - digest.length);
  return `ui.h:${prefix}:${digest}`;
}

/** Read persisted user state overrides for a Phase 2 UI block from `cardStateStore`. */
export function getUiBlockPersistedState(
  sessionId: string | null | undefined,
  blockId: string,
  scope?: string | null,
): Record<string, unknown> {
  if (!blockId.trim()) return {};
  return getCardOverrides(sessionId, uiBlockCardStateId(blockId, scope));
}

/** Register or update a Phase 2 UI block record in-place and notify subscribers. */
export function registerUiBlock(input: UiBlockRecordInput): string {
  const blockId = input.blockId.trim() || 'ui-block';
  const sessionId = cleanSessionId(input.sessionId);
  const scope = cleanScope(input.scope);
  const key = uiBlockKey(sessionId, blockId, scope);
  const existing = registry.get(key);

  const nextStateSnapshot =
    input.stateSnapshot !== undefined
      ? cloneJsonRecord(input.stateSnapshot)
      : existing
        ? existing.stateSnapshot
        : getUiBlockPersistedState(sessionId, blockId, scope);

  const nextHydrations =
    input.hydrations !== undefined
      ? cloneHydrations(input.hydrations)
      : existing
        ? existing.hydrations
        : {};

  const nextRecord: UiBlockRecord = {
    blockId,
    ...(sessionId !== undefined ? { sessionId } : {}),
    ...(scope !== undefined ? { scope } : {}),
    ...(input.title !== undefined ? { title: input.title } : existing?.title !== undefined ? { title: existing.title } : {}),
    source: input.source,
    rev: input.rev ?? existing?.rev ?? 1,
    complete: input.complete ?? existing?.complete ?? false,
    ...(input.fallbackMarkdown !== undefined
      ? { fallbackMarkdown: input.fallbackMarkdown }
      : existing?.fallbackMarkdown !== undefined
        ? { fallbackMarkdown: existing.fallbackMarkdown }
        : {}),
    ...(input.fallbackReason !== undefined
      ? { fallbackReason: input.fallbackReason }
      : existing?.fallbackReason !== undefined
        ? { fallbackReason: existing.fallbackReason }
        : {}),
    hydrations: nextHydrations,
    stateSnapshot: nextStateSnapshot,
    lastVNode: input.lastVNode !== undefined ? input.lastVNode : (existing?.lastVNode ?? null),
  };

  if (existing && shallowJsonEqual(existing, nextRecord)) {
    return key;
  }

  if (registry.has(key)) {
    registry.delete(key);
  }
  registry.set(key, nextRecord);
  enforceLruLimit();

  if (input.stateSnapshot !== undefined && input.persistState !== false) {
    mirrorStateSnapshotToCardStore(sessionId, blockId, nextRecord.stateSnapshot, scope);
  }

  emit();
  return key;
}

/** Update runtime fields (`stateSnapshot`, `lastVNode`, `hydrations`, etc.) for a registered UI block. */
export function updateUiBlockRuntime(
  sessionId: string | null | undefined,
  blockId: string,
  patch: UiBlockRuntimePatch,
  scope?: string | null,
  options?: { persistState?: boolean },
): UiBlockRecord | undefined {
  if (!blockId.trim()) return undefined;
  const cleanSession = cleanSessionId(sessionId);
  const turn = cleanScope(scope);
  const key = uiBlockKey(cleanSession, blockId, turn);
  const existing = registry.get(key);

  const base: UiBlockRecord = existing ?? {
    blockId: blockId.trim(),
    ...(cleanSession !== undefined ? { sessionId: cleanSession } : {}),
    ...(turn !== undefined ? { scope: turn } : {}),
    source: patch.source ?? '',
    rev: patch.rev ?? 1,
    complete: patch.complete ?? false,
    hydrations: {},
    stateSnapshot: getUiBlockPersistedState(cleanSession, blockId, turn),
    lastVNode: null,
  };

  const nextStateSnapshot =
    patch.stateSnapshot !== undefined ? cloneJsonRecord(patch.stateSnapshot) : base.stateSnapshot;
  const nextHydrations =
    patch.hydrations !== undefined ? cloneHydrations(patch.hydrations) : base.hydrations;

  const nextRecord: UiBlockRecord = {
    ...base,
    ...(patch.title !== undefined ? { title: patch.title } : {}),
    ...(patch.source !== undefined ? { source: patch.source } : {}),
    ...(patch.rev !== undefined ? { rev: patch.rev } : {}),
    ...(patch.complete !== undefined ? { complete: patch.complete } : {}),
    ...(patch.fallbackMarkdown !== undefined ? { fallbackMarkdown: patch.fallbackMarkdown } : {}),
    ...(patch.fallbackReason !== undefined ? { fallbackReason: patch.fallbackReason } : {}),
    hydrations: nextHydrations,
    stateSnapshot: nextStateSnapshot,
    lastVNode: patch.lastVNode !== undefined ? patch.lastVNode : base.lastVNode,
  };

  if (existing && shallowJsonEqual(existing, nextRecord)) {
    return existing;
  }

  if (registry.has(key)) {
    registry.delete(key);
  }
  registry.set(key, nextRecord);
  enforceLruLimit();

  if (patch.stateSnapshot !== undefined && options?.persistState === true) {
    mirrorStateSnapshotToCardStore(cleanSession, blockId, nextRecord.stateSnapshot, turn);
  }

  emit();
  return nextRecord;
}

/** Synchronously read a registered Phase 2 UI block record. */
export function getUiBlock(
  sessionId: string | null | undefined,
  blockId: string,
  scope?: string | null,
): UiBlockRecord | undefined {
  if (!blockId) return undefined;
  return registry.get(uiBlockKey(sessionId, blockId, scope));
}

/**
 * The most recently registered record for `(sessionId, blockId)` in any scope.
 * Used when a Stage target carries no scope (e.g. restored from a URL).
 */
export function findLatestUiBlock(
  sessionId: string | null | undefined,
  blockId: string,
): UiBlockRecord | undefined {
  if (!blockId) return undefined;
  const unscoped = registry.get(uiBlockKey(sessionId, blockId));
  const session = cleanSessionId(sessionId);
  let latest: UiBlockRecord | undefined;
  for (const record of registry.values()) {
    if (record.blockId === blockId && record.sessionId === session) latest = record;
  }
  return latest ?? unscoped;
}

/** Remove a single registered Phase 2 UI block record. */
export function unregisterUiBlock(
  sessionId: string | null | undefined,
  blockId: string,
  scope?: string | null,
): void {
  if (!blockId) return;
  const key = uiBlockKey(sessionId, blockId, scope);
  if (registry.delete(key)) {
    emit();
  }
}

/** Clear all registered Phase 2 UI block records. */
export function clearUiBlockRegistry(): void {
  if (registry.size === 0) return;
  registry.clear();
  emit();
}

/**
 * React hook subscribing to a single Phase 2 UI block record by
 * `(sessionId, blockId, scope)`. Without a scope it resolves the latest record
 * for the block id in the session (see `findLatestUiBlock`).
 */
export function useUiBlock(
  sessionId: string | null | undefined,
  blockId: string,
  scope?: string | null,
): UiBlockRecord | undefined {
  const turn = cleanScope(scope);
  const read = () => {
    if (!blockId) return undefined;
    return turn ? registry.get(uiBlockKey(sessionId, blockId, turn)) : findLatestUiBlock(sessionId, blockId);
  };
  return useSyncExternalStore(subscribe, read, read);
}

// ---------------------------------------------------------------------------
// Live state sync between hosts showing the same scoped block
// ---------------------------------------------------------------------------

/** A user-driven state change one live `VdomHost` published for its peers. */
export interface UiBlockStateSync {
  /** Publishing host instance; hosts ignore their own messages. */
  origin: string;
  /** Per-key monotonically increasing revision; stale messages are dropped. */
  revision: number;
  state: Record<string, unknown>;
}

const stateSyncListeners = new Map<string, Set<(message: UiBlockStateSync) => void>>();
const stateSyncRevisions = new Map<string, number>();

/**
 * Publish a state change from one live host to the other hosts mounted for the
 * same scoped block (inline and Stage pop-out). Returns the new revision.
 */
export function publishUiBlockState(
  sessionId: string | null | undefined,
  blockId: string,
  scope: string | null | undefined,
  origin: string,
  state: Record<string, unknown>,
): number {
  const key = uiBlockKey(cleanSessionId(sessionId), blockId, scope);
  const revision = (stateSyncRevisions.get(key) ?? 0) + 1;
  stateSyncRevisions.set(key, revision);
  const message: UiBlockStateSync = { origin, revision, state: cloneJsonRecord(state) };
  for (const listener of Array.from(stateSyncListeners.get(key) ?? [])) {
    listener(message);
  }
  return revision;
}

/** Subscribe a live host to peer state changes for a scoped block. */
export function subscribeUiBlockState(
  sessionId: string | null | undefined,
  blockId: string,
  scope: string | null | undefined,
  listener: (message: UiBlockStateSync) => void,
): () => void {
  const key = uiBlockKey(cleanSessionId(sessionId), blockId, scope);
  let set = stateSyncListeners.get(key);
  if (!set) {
    set = new Set();
    stateSyncListeners.set(key, set);
  }
  set.add(listener);
  return () => {
    const current = stateSyncListeners.get(key);
    if (!current) return;
    current.delete(listener);
    if (current.size === 0) stateSyncListeners.delete(key);
  };
}

/**
 * Shared lazy QuickJS-WASM worker pool singleton.
 * Only instantiates `new QuickJsWorkerPool()` when a Phase 2 UI block mounts.
 */
export function getSharedQuickJsWorkerPool(): QuickJsWorkerPool {
  if (testPoolOverride) {
    return testPoolOverride;
  }
  if (!sharedPool) {
    sharedPool = new QuickJsWorkerPool();
  }
  return sharedPool;
}

/** Override the shared QuickJS worker pool in tests (`null` clears the override). */
export function setSharedQuickJsWorkerPoolForTest(pool: QuickJsWorkerPool | null): void {
  testPoolOverride = pool;
}

/** Reset registry entries, test pool override, and dispose any shared pool instance. */
export function resetUiBlockRegistryForTest(): void {
  testPoolOverride = null;
  if (sharedPool) {
    sharedPool.dispose();
    sharedPool = null;
  }
  stateSyncListeners.clear();
  stateSyncRevisions.clear();
  if (registry.size > 0) {
    registry.clear();
    emit();
  }
}

// ---------------------------------------------------------------------------
// Clean Markdown Snapshot & Artifact Publishing Bridge
// ---------------------------------------------------------------------------

function escapeCell(raw: string): string {
  return raw.replace(/\\/g, '\\\\').replace(/\|/g, '\\|').replace(/\r?\n/g, ' ').trim();
}

function formatSnapshotValue(value: unknown): string {
  if (value === null || value === undefined) return '—';
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

function asStr(value: unknown, fallback = ''): string {
  if (typeof value === 'string') return value;
  if (typeof value === 'number' && Number.isFinite(value)) return String(value);
  return fallback;
}

function asNonEmptyStr(value: unknown): string | undefined {
  const s = asStr(value, '');
  return s.length > 0 ? s : undefined;
}

function collectNodeText(children: VNode[] | undefined, depth = 0): string {
  if (!Array.isArray(children) || depth > 4) return '';
  const parts: string[] = [];
  for (const child of children) {
    if (child.kind === 'text') {
      parts.push(child.text);
    } else if (child.kind === 'fragment') {
      const nested = collectNodeText(child.children, depth + 1);
      if (nested) parts.push(nested);
    }
  }
  return parts.join('');
}

function isVNode(value: unknown): value is VNode {
  if (!isPlainRecord(value)) return false;
  return value.kind === 'element' || value.kind === 'text' || value.kind === 'fragment';
}

function renderVElementToMarkdown(
  node: VElementNode,
  hydrations: Record<string, HydrationPayload>,
  headingDepth: number,
): string {
  const props = isPlainRecord(node.props) ? node.props : {};
  const headingPrefix = '#'.repeat(Math.min(6, Math.max(2, headingDepth)));

  switch (node.tag) {
    case 'Stack':
    case 'Grid': {
      return node.children
        .map((child) => renderVNodeToMarkdown(child, hydrations, headingDepth))
        .filter(Boolean)
        .join('\n\n');
    }

    case 'Tabs': {
      const rawTabs = Array.isArray(props.tabs) ? props.tabs : [];
      const childByKey = new Map<string, VNode>();
      for (const child of node.children) {
        if (child.kind !== 'text' && child.key) {
          childByKey.set(child.key, child);
        }
      }
      const sections: string[] = [];
      rawTabs.forEach((rawTab, idx) => {
        if (typeof rawTab === 'string') {
          const child = childByKey.get(rawTab) ?? node.children[idx];
          const body = child ? renderVNodeToMarkdown(child, hydrations, headingDepth + 1) : '';
          if (body) sections.push(`${headingPrefix} ${rawTab}\n\n${body}`);
          return;
        }
        if (!isPlainRecord(rawTab)) return;
        const id = asNonEmptyStr(rawTab.id ?? rawTab.value) ?? `tab-${idx}`;
        const label = asStr(rawTab.label ?? rawTab.title, id);
        let body = '';
        if (typeof rawTab.content === 'string') {
          body = rawTab.content;
        } else if (Array.isArray(rawTab.content)) {
          body = rawTab.content
            .map((entry) => {
              if (typeof entry === 'string') return entry.trim();
              if (typeof entry === 'number' && Number.isFinite(entry)) return String(entry);
              if (isVNode(entry)) return renderVNodeToMarkdown(entry, hydrations, headingDepth + 1);
              return '';
            })
            .filter(Boolean)
            .join('\n\n');
        } else if (isVNode(rawTab.content)) {
          body = renderVNodeToMarkdown(rawTab.content, hydrations, headingDepth + 1);
        } else {
          const child = childByKey.get(id) ?? node.children[idx];
          body = child ? renderVNodeToMarkdown(child, hydrations, headingDepth + 1) : '';
        }
        if (body) sections.push(`${headingPrefix} ${label}\n\n${body}`);
      });
      return sections.join('\n\n');
    }

    case 'Metric': {
      const label = asStr(props.label, 'Metric');
      const value = asStr(props.value, '—');
      const unit = asStr(props.unit, '');
      const change = asStr(props.change ?? props.delta, '');
      const unitPart = unit ? ` ${unit}` : '';
      const changePart = change ? ` (${change})` : '';
      return `- **${label}:** ${value}${unitPart}${changePart}`;
    }

    case 'Chart': {
      const inlineLabels = Array.isArray(props.labels) ? props.labels.map((l) => asStr(l, '')) : [];
      const inlineSeries = Array.isArray(props.series) ? props.series.filter(isPlainRecord) : [];
      const hasInlineData = inlineLabels.length > 0 || inlineSeries.length > 0;
      const sourceId = asNonEmptyStr(props.source);

      let mergedProps: Record<string, unknown> = props;
      if (sourceId && !hasInlineData) {
        const hydration = hydrations[sourceId];
        if (hydration?.status === 'ready' && isPlainRecord(hydration.data)) {
          const rawData = hydration.data;
          const nestedData = isPlainRecord(rawData.data) ? rawData.data : null;
          const nestedDataChart =
            nestedData && isPlainRecord(nestedData.chart) ? nestedData.chart : null;
          const topChart = isPlainRecord(rawData.chart) ? rawData.chart : null;

          const hydratedBase: Record<string, unknown> = {};
          const assignDefined = (
            src: Record<string, unknown> | null,
            skipKeys?: ReadonlySet<string>,
          ) => {
            if (!src) return;
            for (const [k, v] of Object.entries(src)) {
              if (skipKeys?.has(k) || v === undefined || v === null) continue;
              hydratedBase[k] = v;
            }
          };

          // Match PrimitiveRenderer's tool-data envelope & nested chart unwrapping order.
          assignDefined(nestedData, new Set(['chart']));
          assignDefined(nestedDataChart);
          assignDefined(topChart);
          assignDefined(rawData, new Set(['chart', 'data']));

          mergedProps = { ...hydratedBase };
          for (const [k, v] of Object.entries(props)) {
            if (v === undefined || v === null) continue;
            if (typeof v === 'string' && v.trim() === '') continue;
            if ((k === 'labels' || k === 'series') && Array.isArray(v) && v.length === 0) continue;
            mergedProps[k] = v;
          }
        }
      }

      const title = asStr(mergedProps.title, '');
      const unit = asStr(mergedProps.unit, '');
      const labels = Array.isArray(mergedProps.labels) ? mergedProps.labels.map((l) => asStr(l, '')) : [];
      const rawSeries = Array.isArray(mergedProps.series) ? mergedProps.series : [];
      const series = rawSeries
        .filter(isPlainRecord)
        .map((s) => ({
          name: asStr(s.name, 'Value') || 'Value',
          values: Array.isArray(s.values) ? s.values : [],
        }));
      const parts: string[] = [];
      const chartTitle = [title, unit].filter(Boolean).join(' · ');
      if (chartTitle) parts.push(`${headingPrefix} ${chartTitle}`);
      if (labels.length > 0 && series.length > 0) {
        const headers = ['Label', ...series.map((s) => s.name)];
        const header = `| ${headers.map(escapeCell).join(' | ')} |`;
        const sep = `| --- | ${series.map(() => '---:').join(' | ')} |`;
        const rows = labels.map((label, rIdx) => {
          const vals = series.map((s) => {
            const v = s.values[rIdx];
            if (typeof v === 'number' && Number.isFinite(v)) return String(v);
            if (typeof v === 'string' && v.trim() !== '') {
              const n = Number(v);
              if (Number.isFinite(n)) return String(n);
            }
            return '0';
          });
          return `| ${[escapeCell(label), ...vals].join(' | ')} |`;
        });
        parts.push([header, sep, ...rows].join('\n'));
      }
      return parts.join('\n\n');
    }

    case 'Table': {
      const rawCols = Array.isArray(props.columns) ? props.columns : [];
      const columns: string[] = [];
      const columnKeys: string[] = [];
      for (const col of rawCols) {
        if (isPlainRecord(col)) {
          const key = asStr(col.key ?? col.id ?? col.label ?? col.header, '');
          const label = asStr(col.label ?? col.header ?? key, '');
          if (label) {
            columns.push(label);
            columnKeys.push(key || label);
          }
        } else {
          const label = asStr(col, '');
          if (label) {
            columns.push(label);
            columnKeys.push(label);
          }
        }
      }
      if (columns.length === 0) return '';
      const numeric = Array.isArray(props.numeric) ? props.numeric.map(Boolean) : [];
      const rawRows = Array.isArray(props.rows) ? props.rows : [];
      const rows: string[][] = [];
      for (const row of rawRows) {
        if (Array.isArray(row)) {
          rows.push(columns.map((_, idx) => asStr(row[idx], '')));
        } else if (isPlainRecord(row)) {
          rows.push(
            columnKeys.map((k, idx) =>
              asStr(
                Object.prototype.hasOwnProperty.call(row, k) ? row[k] : row[columns[idx]],
                '',
              ),
            ),
          );
        }
      }
      const parts: string[] = [];
      const title = asStr(props.title, '');
      if (title) parts.push(`${headingPrefix} ${title}`);
      const header = `| ${columns.map(escapeCell).join(' | ')} |`;
      const sep = `| ${columns.map((_, idx) => (numeric[idx] ? '---:' : '---')).join(' | ')} |`;
      const bodyRows = rows.map((r) => `| ${r.map(escapeCell).join(' | ')} |`);
      parts.push([header, sep, ...bodyRows].join('\n'));
      return parts.join('\n\n');
    }

    case 'Diff': {
      const parts: string[] = [];
      const title = asStr(props.title, '');
      if (title) parts.push(`${headingPrefix} ${title}`);
      const before = asStr(props.before, '').split('\n').map((l) => `- ${l}`);
      const after = asStr(props.after, '').split('\n').map((l) => `+ ${l}`);
      parts.push(`\`\`\`diff\n${[...before, ...after].join('\n')}\n\`\`\``);
      return parts.join('\n\n');
    }

    case 'Code': {
      const parts: string[] = [];
      const filename = asStr(props.filename, '');
      if (filename) parts.push(`**${filename}**`);
      const lang = asStr(props.language, '');
      const code = asStr(props.code, '') || collectNodeText(node.children);
      parts.push(`\`\`\`${lang}\n${code}\n\`\`\``);
      return parts.join('\n\n');
    }

    case 'Callout': {
      const title = asStr(props.title, '');
      const text = asStr(props.text, '') || collectNodeText(node.children);
      const header = title ? `> **${title}**\n> ` : '> ';
      return `${header}${text.replace(/\n/g, '\n> ')}`;
    }

    case 'Progress': {
      const label = asStr(props.label, 'Progress') || 'Progress';
      const steps = Array.isArray(props.steps) ? props.steps : [];
      if (props.mode === 'steps' || (steps.length > 0 && props.value === undefined)) {
        const lines = steps
          .filter(isPlainRecord)
          .map((s) => {
            const sLabel = asStr(s.label, '');
            const status = asStr(s.status, 'pending');
            const detail = asStr(s.detail, '');
            return `- [${status === 'done' ? 'x' : ' '}] **${sLabel}** (${status})${detail ? ` — ${detail}` : ''}`;
          });
        return [`**${label}**`, ...lines].join('\n');
      }
      const val = typeof props.value === 'number' && Number.isFinite(props.value) ? props.value : 0;
      const max =
        typeof props.max === 'number' && Number.isFinite(props.max) && props.max > 0 ? props.max : 100;
      const pct = Math.round((Math.max(0, Math.min(max, val)) / max) * 100);
      return `**${label}:** ${pct}% (${val}/${max})`;
    }

    case 'Slider':
    case 'Select':
    case 'Input': {
      const label = asStr(props.label, asStr(props.controlId, node.tag));
      return `- **${label}:** ${formatSnapshotValue(props.value)}`;
    }

    case 'Toggle': {
      const label = asStr(props.label, asStr(props.controlId, 'Toggle'));
      const val = typeof props.checked === 'boolean' ? props.checked : props.value;
      return `- **${label}:** ${formatSnapshotValue(val)}`;
    }

    case 'ActionBar': {
      const rawButtons = Array.isArray(props.buttons)
        ? props.buttons
        : Array.isArray(props.actions)
          ? props.actions
          : [];
      const links = rawButtons
        .filter(isPlainRecord)
        .filter((b) => typeof b.url === 'string' && b.url.trim().length > 0)
        .map((b) => `- [${asStr(b.label, 'Link')}](${String(b.url).trim()})`);
      return links.join('\n');
    }

    case 'Embed': {
      const title = asStr(props.title, 'Embed');
      const fallback = asStr(props.fallback, '');
      return fallback ? `${headingPrefix} ${title}\n\n${fallback}` : `${headingPrefix} ${title}`;
    }

    case 'ArtifactImage': {
      const nodeId =
        asNonEmptyStr(props.artifactId) ??
        asNonEmptyStr(props.nodeId) ??
        asNonEmptyStr(props.id) ??
        asNonEmptyStr(props.fileId) ??
        (typeof node.key === 'string' && node.key.trim().length > 0 ? node.key.trim() : '');
      const hydration = nodeId ? hydrations[nodeId] : undefined;
      const data = hydration?.status === 'ready' && isPlainRecord(hydration.data) ? hydration.data : {};
      const url = asStr(data.url ?? data.src, '');
      const alt = asStr(props.alt ?? data.alt ?? data.title, 'Artifact image');
      return url ? `![${alt}](${url})` : `[Image: ${alt}]`;
    }

    case 'FilePreview': {
      const nodeId =
        asNonEmptyStr(props.fileId) ??
        asNonEmptyStr(props.artifactId) ??
        asNonEmptyStr(props.nodeId) ??
        asNonEmptyStr(props.id) ??
        (typeof node.key === 'string' && node.key.trim().length > 0 ? node.key.trim() : '');
      const hydration = nodeId ? hydrations[nodeId] : undefined;
      const data = hydration?.status === 'ready' && isPlainRecord(hydration.data) ? hydration.data : {};
      const filename = asStr(data.filename ?? data.name ?? props.filename, 'File');
      const url = asStr(data.url ?? data.downloadUrl, '');
      return url ? `- [${filename}](${url})` : `- **File:** ${filename}`;
    }

    default:
      return '';
  }
}

function renderVNodeToMarkdown(
  node: VNode | null | undefined,
  hydrations: Record<string, HydrationPayload>,
  headingDepth = 2,
): string {
  if (!node) return '';
  if (node.kind === 'text') return node.text.trim();
  if (node.kind === 'fragment') {
    return node.children
      .map((c) => renderVNodeToMarkdown(c, hydrations, headingDepth))
      .filter(Boolean)
      .join('\n\n');
  }
  return renderVElementToMarkdown(node, hydrations, headingDepth);
}

/** Render a Phase 2 UI block record (and optional live state snapshot) as self-contained Markdown. */
export function renderUiBlockToMarkdown(
  record: UiBlockRecord,
  stateSnapshot?: Record<string, unknown>,
): string {
  const parts: string[] = [];
  const title = record.title?.trim() || 'Interactive View';
  parts.push(`# ${title}`);

  const renderedVdom = renderVNodeToMarkdown(record.lastVNode, record.hydrations, 2);
  if (renderedVdom) {
    parts.push(renderedVdom);
  } else if (record.fallbackMarkdown?.trim()) {
    parts.push(record.fallbackMarkdown.trim());
  } else if (record.source.trim()) {
    parts.push(`\`\`\`tsx\n${record.source.trim()}\n\`\`\``);
  }

  const effectiveState = stateSnapshot ?? record.stateSnapshot;
  if (effectiveState && Object.keys(effectiveState).length > 0) {
    const rows = Object.entries(effectiveState).map(
      ([key, value]) => `| ${escapeCell(key)} | ${escapeCell(formatSnapshotValue(value))} |`,
    );
    parts.push(['## Current State', '', '| Key | Value |', '| --- | --- |', ...rows].join('\n'));
  }

  return `${parts.join('\n\n')}\n`;
}

/** Snapshot a live Phase 2 UI block (plus optional stateSnapshot) as a Markdown artifact page. */
export async function saveUiBlockAsArtifact(
  record: UiBlockRecord,
  stateSnapshot?: Record<string, unknown>,
): Promise<{ id: string; title: string }> {
  const title = record.title?.trim() || 'Interactive View';
  const content = renderUiBlockToMarkdown(record, stateSnapshot);
  const { data } = await api.post<{ id: string; title?: string }>('/artifact-pages', {
    title,
    format: 'markdown',
    content,
  });
  return {
    id: String(data.id),
    title: data.title?.trim() || title,
  };
}
