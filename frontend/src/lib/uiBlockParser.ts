/**
 * Pure parsing helpers for Phase 2 `cognitrix-ui` block metadata.
 *
 * Kept free of React/context imports so `lib/transcript` (and tests that
 * partially mock `@/context/SessionContext`) can use them safely.
 */
import type { HydrationPayload } from '@/components/ui-runtime/vdomTypes';

export interface UiBlockState {
  blockId: string;
  title?: string;
  source: string;
  rev: number;
  complete: boolean;
  fallbackMarkdown?: string;
  fallbackReason?: string;
  hydrations: Record<string, HydrationPayload>;
  /** Server turn that produced the block (block ids restart every turn). */
  turnId?: string;
}

/**
 * Stable registry/card-state scope for a UI block: the server turn id when the
 * block has one, else the message row id (older saved replies).
 */
export function uiBlockScope(
  block: Pick<UiBlockState, 'turnId'> | null | undefined,
  messageId?: string | null,
): string | undefined {
  const turnId = block?.turnId?.trim();
  if (turnId) return turnId;
  const rowId = typeof messageId === 'string' ? messageId.trim() : '';
  return rowId ? `msg-${rowId}` : undefined;
}

const SAFE_UI_BLOCK_ID_RE = /^[A-Za-z0-9_.:-]{1,64}$/;

function isPlainRecord(value: unknown): value is Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false;
  const proto = Object.getPrototypeOf(value);
  return proto === Object.prototype || proto === null;
}

/** Validate and normalize a Phase 2 UI block identifier. */
export function sanitizeUiBlockId(raw: unknown): string | null {
  if (typeof raw !== 'string') return null;
  const trimmed = raw.trim().slice(0, 64);
  if (!trimmed || trimmed.includes('..') || !SAFE_UI_BLOCK_ID_RE.test(trimmed)) return null;
  return trimmed;
}

export function normalizeHydrationPayload(raw: unknown, fallbackNodeId?: string): HydrationPayload | null {
  if (!isPlainRecord(raw)) return null;
  const rawNodeId =
    typeof raw.nodeId === 'string'
      ? raw.nodeId
      : typeof raw.node_id === 'string'
        ? raw.node_id
        : fallbackNodeId;
  const nodeId = typeof rawNodeId === 'string' ? rawNodeId.trim() : '';
  if (!nodeId || nodeId === '__proto__' || nodeId === 'constructor' || nodeId === 'prototype') {
    return null;
  }
  const status: HydrationPayload['status'] =
    raw.status === 'pending' || raw.status === 'ready' || raw.status === 'error'
      ? raw.status
      : 'ready';
  const data = isPlainRecord(raw.data) ? raw.data : undefined;
  const error =
    typeof raw.error === 'string'
      ? raw.error
      : status === 'error' && data && typeof data.error === 'string'
        ? data.error
        : undefined;
  return {
    nodeId,
    status,
    ...(data ? { data } : {}),
    ...(error !== undefined ? { error } : {}),
  };
}

function normalizeHydrationsMap(raw: unknown): Record<string, HydrationPayload> {
  if (!isPlainRecord(raw)) return {};
  const out: Record<string, HydrationPayload> = {};
  for (const [key, val] of Object.entries(raw)) {
    const payload = normalizeHydrationPayload(val, key);
    if (payload) out[payload.nodeId] = payload;
  }
  return out;
}

/** Parse persisted `ui_blocks` metadata from `reply_saved` or `session_messages` entries. */
export function parsePersistedUiBlocks(raw: unknown): Record<string, UiBlockState> | undefined {
  const entries: Array<[string | undefined, unknown]> = [];
  if (Array.isArray(raw)) {
    for (const item of raw) entries.push([undefined, item]);
  } else if (isPlainRecord(raw)) {
    for (const [key, item] of Object.entries(raw)) entries.push([key, item]);
  } else {
    return undefined;
  }

  const out: Record<string, UiBlockState> = {};
  for (const [keyId, item] of entries) {
    if (!isPlainRecord(item)) continue;
    const blockId = sanitizeUiBlockId(item.block_id ?? item.blockId ?? keyId);
    if (!blockId) continue;
    const title = typeof item.title === 'string' && item.title.trim() ? item.title.trim() : undefined;
    const source = typeof item.source === 'string' ? item.source : '';
    const rev =
      typeof item.rev === 'number' && Number.isFinite(item.rev) && item.rev > 0
        ? Math.trunc(item.rev)
        : 1;
    const complete = typeof item.complete === 'boolean' ? item.complete : true;
    const fallbackMarkdown =
      typeof item.markdown_fallback === 'string'
        ? item.markdown_fallback
        : typeof item.fallbackMarkdown === 'string'
          ? item.fallbackMarkdown
          : undefined;
    const status = typeof item.status === 'string' ? item.status.trim().toLowerCase() : '';
    const summary = typeof item.summary === 'string' ? item.summary.trim() : '';
    const explicitReason =
      typeof item.reason === 'string' && item.reason.trim()
        ? item.reason.trim()
        : typeof item.fallbackReason === 'string' && item.fallbackReason.trim()
          ? item.fallbackReason.trim()
          : '';
    const fallbackReason =
      explicitReason ||
      (status === 'fallback'
        ? summary.replace(/^(?:rejected|fallback):\s*/i, '').trim() || 'Interactive view unavailable.'
        : undefined);
    const hydrations = normalizeHydrationsMap(item.hydrated ?? item.hydrations);
    const turnId = sanitizeUiBlockId(item.turn_id ?? item.turnId) ?? undefined;

    out[blockId] = {
      blockId,
      ...(title !== undefined ? { title } : {}),
      source,
      rev,
      complete,
      ...(fallbackMarkdown !== undefined ? { fallbackMarkdown } : {}),
      ...(fallbackReason !== undefined ? { fallbackReason } : {}),
      hydrations,
      ...(turnId !== undefined ? { turnId } : {}),
    };
  }

  return Object.keys(out).length > 0 ? out : undefined;
}
