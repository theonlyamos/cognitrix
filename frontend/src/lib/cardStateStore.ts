// Reactive two-layer external state store for Cognitrix Intelligent UI cards.
// Implements "User-Dirty Wins" merge over serverSeed + derived evaluation,
// bounded localStorage LRU persistence, legacy pressed-button migration, and
// debounced backend sync/hydration.

import { useCallback, useMemo, useSyncExternalStore } from 'react';
import { api } from '@/lib/api';
import { evaluateDerived, isBlockedKey, type ExprValue } from '@/lib/cardExpr';

export const CARD_STATE_STORAGE_KEY = 'cognitrix:card-state:v1';
export const LEGACY_PRESSED_STORAGE_KEY = 'cognitrix:card-pressed';

export const MAX_STORED_CARDS = 200;
export const MAX_STORED_BYTES = 256 * 1024;
export const MAX_CARD_KEYS = 64;
export const MAX_CARD_DEPTH = 3;
export const MAX_CARD_BYTES = 32 * 1024;
export const SYNC_DEBOUNCE_MS = 400;

interface StoredCardEntry {
  overrides: Record<string, ExprValue>;
  pressed?: string | null;
  legacy?: true;
  dirtyKeys?: string[];
  resetPending?: true;
  updatedAt: number;
}

interface PersistedStoreV1 {
  v: 1;
  cards: Record<string, StoredCardEntry>;
}

interface CardSnapshot {
  overrides: Record<string, ExprValue>;
  pressed: string | null;
}

export interface UseCardStateResult {
  state: Record<string, ExprValue>;
  overrides: Record<string, ExprValue>;
  pressed: string | null;
  setKey: (key: string, value: unknown) => void;
  patch: (updates: Record<string, unknown>) => void;
  reset: () => void;
  setPressed: (label: string | null) => void;
}

const EMPTY_OVERRIDES: Record<string, ExprValue> = Object.freeze({});
const EMPTY_SNAPSHOT: CardSnapshot = Object.freeze({
  overrides: EMPTY_OVERRIDES,
  pressed: null,
});

const maybeObjectHasOwn = (
  Object as unknown as { hasOwn?: (target: object, key: PropertyKey) => boolean }
).hasOwn;
const objectHasOwn: (target: object, key: PropertyKey) => boolean =
  typeof maybeObjectHasOwn === 'function'
    ? maybeObjectHasOwn
    : (target, key) => Object.prototype.hasOwnProperty.call(target, key);

function isPlainObject(value: unknown): value is Record<string, unknown> {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) return false;
  const proto = Object.getPrototypeOf(value);
  return proto === Object.prototype || proto === null;
}

const textEncoder = typeof TextEncoder !== 'undefined' ? new TextEncoder() : null;

function utf8ByteLength(text: string): number {
  if (textEncoder) return textEncoder.encode(text).length;
  // Fallback when TextEncoder is unavailable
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

function sanitizeValue(value: unknown, depth: number): ExprValue | undefined {
  if (value === null) return null;
  if (value === undefined) return undefined;
  if (typeof value === 'boolean') return value;
  if (typeof value === 'number') return Number.isFinite(value) ? (Object.is(value, -0) ? 0 : value) : null;
  if (typeof value === 'string') return value;

  if (depth >= MAX_CARD_DEPTH) return undefined;

  if (Array.isArray(value)) {
    const out: ExprValue[] = [];
    for (let i = 0; i < value.length; i += 1) {
      const cleaned = sanitizeValue(value[i], depth + 1);
      out.push(cleaned === undefined ? null : cleaned);
    }
    return out;
  }

  if (isPlainObject(value)) {
    const out: { [key: string]: ExprValue } = {};
    for (const key of Object.keys(value)) {
      if (isBlockedKey(key)) continue;
      const cleaned = sanitizeValue(value[key], depth + 1);
      if (cleaned !== undefined) {
        out[key] = cleaned;
      }
    }
    return out;
  }

  return undefined;
}

function sanitizeStateObject(input: unknown): Record<string, ExprValue> {
  if (!isPlainObject(input)) return {};
  const out: Record<string, ExprValue> = {};
  let count = 0;

  for (const key of Object.keys(input)) {
    if (count >= MAX_CARD_KEYS) break;
    if (isBlockedKey(key)) continue;
    const cleaned = sanitizeValue(input[key], 1);
    if (cleaned === undefined) continue;
    out[key] = cleaned;
    const size = utf8ByteLength(JSON.stringify(out));
    if (size > MAX_CARD_BYTES) {
      delete out[key];
      continue;
    }
    count += 1;
  }

  return out;
}

function fitsCardBounds(overrides: Record<string, ExprValue>): boolean {
  if (Object.keys(overrides).length > MAX_CARD_KEYS) return false;
  return utf8ByteLength(JSON.stringify(overrides)) <= MAX_CARD_BYTES;
}

// ---------------------------------------------------------------------------
// Module-level External Store State
// ---------------------------------------------------------------------------

const entries = new Map<string, StoredCardEntry>();
const snapshots = new Map<string, CardSnapshot>();
const listenersByKey = new Map<string, Set<() => void>>();
const dirtyKeysByCard = new Map<string, Set<string>>();
const resetPendingByCard = new Set<string>();
const stateMutationVersion = new Map<string, number>();
const pressedMutationVersion = new Map<string, number>();
const syncTimers = new Map<string, ReturnType<typeof setTimeout>>();
const syncInFlight = new Set<string>();
const syncQueued = new Map<string, { sessionId: string; cardId: string }>();
const evictedPendingPayloads = new Map<string, Record<string, ExprValue>>();

let storageLoaded = false;
let lastTimestamp = 0;
let storeGeneration = 0;

function bumpStateMutationVersion(key: string): number {
  const next = (stateMutationVersion.get(key) ?? 0) + 1;
  stateMutationVersion.set(key, next);
  return next;
}

function getStateMutationVersion(key: string): number {
  return stateMutationVersion.get(key) ?? 0;
}

function bumpPressedMutationVersion(key: string): number {
  const next = (pressedMutationVersion.get(key) ?? 0) + 1;
  pressedMutationVersion.set(key, next);
  return next;
}

function isRemoteKey(key: string): boolean {
  const sep = key.indexOf(':');
  return sep > 0 && key.slice(0, sep).trim().length > 0 && !key.startsWith('local:');
}

function hasPendingRemoteSync(key: string): boolean {
  return (
    isRemoteKey(key) &&
    (resetPendingByCard.has(key) || (dirtyKeysByCard.get(key)?.size ?? 0) > 0)
  );
}

function nextTimestamp(): number {
  const now = Date.now();
  lastTimestamp = now > lastTimestamp ? now : lastTimestamp + 1;
  return lastTimestamp;
}

function safeStorageGet(key: string): string | null {
  try {
    if (typeof localStorage === 'undefined') return null;
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function safeStorageSet(key: string, value: string): void {
  try {
    if (typeof localStorage === 'undefined') return;
    localStorage.setItem(key, value);
  } catch {
    // Storage disabled or quota exceeded; in-memory state remains authoritative.
  }
}

function readLegacyPressedMap(): Record<string, string> {
  const raw = safeStorageGet(LEGACY_PRESSED_STORAGE_KEY);
  if (!raw) return {};
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!isPlainObject(parsed)) return {};
    const out: Record<string, string> = {};
    for (const k of Object.keys(parsed)) {
      if (isBlockedKey(k)) continue;
      const v = parsed[k];
      if (typeof v === 'string' && v.length > 0) {
        out[k] = v;
      }
    }
    return out;
  } catch {
    return {};
  }
}

function ensureLoaded(): void {
  if (storageLoaded) return;
  storageLoaded = true;

  const raw = safeStorageGet(CARD_STATE_STORAGE_KEY);
  if (raw) {
    try {
      const parsed: unknown = JSON.parse(raw);
      if (isPlainObject(parsed) && parsed.v === 1 && isPlainObject(parsed.cards)) {
        const cards = parsed.cards;
        for (const key of Object.keys(cards)) {
          if (isBlockedKey(key)) continue;
          const item = cards[key];
          if (!isPlainObject(item)) continue;
          const remote = isRemoteKey(key);
          const resetPending = remote && item.resetPending === true;
          let dirtyKeys: string[] = [];
          if (remote && !resetPending && Array.isArray(item.dirtyKeys)) {
            const seen = new Set<string>();
            for (const rawKey of item.dirtyKeys) {
              if (seen.size >= MAX_CARD_KEYS) break;
              if (typeof rawKey !== 'string' || rawKey.length === 0 || isBlockedKey(rawKey)) {
                continue;
              }
              seen.add(rawKey);
            }
            dirtyKeys = Array.from(seen);
          }

          const overrides = resetPending ? {} : sanitizeStateObject(item.overrides);
          const pressed =
            typeof item.pressed === 'string'
              ? item.pressed
              : item.pressed === null
                ? null
                : undefined;
          const updatedAt =
            typeof item.updatedAt === 'number' && Number.isFinite(item.updatedAt)
              ? item.updatedAt
              : nextTimestamp();
          if (updatedAt > lastTimestamp) lastTimestamp = updatedAt;

          const hasPendingMeta = resetPending || dirtyKeys.length > 0;
          if (Object.keys(overrides).length > 0 || pressed !== undefined || hasPendingMeta) {
            const entry: StoredCardEntry = { overrides, updatedAt };
            if (pressed !== undefined) entry.pressed = pressed;
            if (item.legacy === true) entry.legacy = true;
            entries.set(key, entry);
            updateSnapshot(key, entry);
            if (resetPending) {
              resetPendingByCard.add(key);
            } else if (dirtyKeys.length > 0) {
              dirtyKeysByCard.set(key, new Set(dirtyKeys));
            }
          }
        }
      }
    } catch {
      // Corrupt persisted blob: start clean in memory.
    }
  }

  // One-time migration from legacy 'cognitrix:card-pressed' so getCardSnapshot stays 100% pure.
  const legacyMap = readLegacyPressedMap();
  let migratedLegacy = false;
  for (const legacyKey of Object.keys(legacyMap)) {
    const label = legacyMap[legacyKey];
    if (!label) continue;
    if (legacyKey.includes(':')) {
      const existing = entries.get(legacyKey);
      if (!existing) {
        const migrated: StoredCardEntry = {
          overrides: {},
          pressed: label,
          updatedAt: nextTimestamp(),
        };
        entries.set(legacyKey, migrated);
        updateSnapshot(legacyKey, migrated);
        migratedLegacy = true;
      } else if (existing.pressed === undefined) {
        const updated: StoredCardEntry = { ...existing, pressed: label };
        entries.set(legacyKey, updated);
        updateSnapshot(legacyKey, updated);
        migratedLegacy = true;
      }
    } else {
      const localKey = cardKey('local', legacyKey);
      const existing = entries.get(localKey);
      if (!existing) {
        const migrated: StoredCardEntry = {
          overrides: {},
          pressed: label,
          legacy: true,
          updatedAt: nextTimestamp(),
        };
        entries.set(localKey, migrated);
        updateSnapshot(localKey, migrated);
        migratedLegacy = true;
      } else if (existing.pressed === undefined) {
        const updated: StoredCardEntry = { ...existing, pressed: label, legacy: true };
        entries.set(localKey, updated);
        updateSnapshot(localKey, updated);
        migratedLegacy = true;
      }
    }
  }
  if (migratedLegacy) {
    pruneAndPersist();
  }
}

function updateSnapshot(key: string, entry: StoredCardEntry | undefined): void {
  if (!entry) {
    snapshots.delete(key);
    return;
  }
  const hasOverrides = Object.keys(entry.overrides).length > 0;
  const pressed = entry.pressed ?? null;
  if (!hasOverrides && pressed === null) {
    snapshots.delete(key);
    return;
  }
  const overrides = hasOverrides ? { ...entry.overrides } : EMPTY_OVERRIDES;
  snapshots.set(key, Object.freeze({ overrides, pressed }));
}

function notifyKey(key: string): void {
  const listeners = listenersByKey.get(key);
  if (!listeners) return;
  for (const listener of listeners) {
    listener();
  }
}

function evictCachedEntry(evictKey: string): void {
  const evicted = entries.get(evictKey);
  const hasActiveSync =
    syncTimers.has(evictKey) || syncInFlight.has(evictKey) || syncQueued.has(evictKey);
  if (
    evicted &&
    (syncTimers.has(evictKey) || syncQueued.has(evictKey)) &&
    !resetPendingByCard.has(evictKey)
  ) {
    evictedPendingPayloads.set(evictKey, { ...evicted.overrides });
  }
  entries.delete(evictKey);
  snapshots.delete(evictKey);
  if (!hasActiveSync) {
    dirtyKeysByCard.delete(evictKey);
    resetPendingByCard.delete(evictKey);
  }
}

function pruneAndPersist(): void {
  // Drop completely empty entries unless they carry pending remote sync metadata
  for (const [key, entry] of entries) {
    if (
      Object.keys(entry.overrides).length === 0 &&
      (entry.pressed === undefined || entry.pressed === null) &&
      !hasPendingRemoteSync(key)
    ) {
      entries.delete(key);
      snapshots.delete(key);
    }
  }

  // Enforce MAX_STORED_CARDS by evicting oldest updatedAt
  if (entries.size > MAX_STORED_CARDS) {
    const sorted = Array.from(entries.entries()).sort((a, b) => a[1].updatedAt - b[1].updatedAt);
    const toRemove = sorted.length - MAX_STORED_CARDS;
    for (let i = 0; i < toRemove; i += 1) {
      evictCachedEntry(sorted[i][0]);
    }
  }

  // Build payload and enforce MAX_STORED_BYTES via oldest updatedAt eviction
  const sortedAsc = Array.from(entries.entries()).sort((a, b) => a[1].updatedAt - b[1].updatedAt);
  const cardsObj: Record<string, StoredCardEntry> = {};
  for (const [k, v] of sortedAsc) {
    const serializedEntry: StoredCardEntry = {
      overrides: v.overrides,
      updatedAt: v.updatedAt,
    };
    if (v.pressed !== undefined) serializedEntry.pressed = v.pressed;
    if (v.legacy === true) serializedEntry.legacy = true;
    if (isRemoteKey(k)) {
      if (resetPendingByCard.has(k)) {
        serializedEntry.resetPending = true;
      } else {
        const dirty = dirtyKeysByCard.get(k);
        if (dirty && dirty.size > 0) {
          serializedEntry.dirtyKeys = Array.from(dirty);
        }
      }
    }
    cardsObj[k] = serializedEntry;
  }

  const payload: PersistedStoreV1 = { v: 1, cards: cardsObj };
  let serialized = JSON.stringify(payload);
  let idx = 0;

  while (utf8ByteLength(serialized) > MAX_STORED_BYTES && idx < sortedAsc.length) {
    const evictKey = sortedAsc[idx][0];
    delete cardsObj[evictKey];
    evictCachedEntry(evictKey);
    idx += 1;
    serialized = JSON.stringify(payload);
  }

  safeStorageSet(CARD_STATE_STORAGE_KEY, serialized);
}

function isRemoteSession(sessionId: string | null | undefined): sessionId is string {
  return typeof sessionId === 'string' && sessionId.trim().length > 0 && sessionId !== 'local';
}

async function flushServerSync(sessionId: string, cardId: string): Promise<void> {
  const key = cardKey(sessionId, cardId);

  // Serialize writes per card so a slow in-flight PATCH cannot finish after a
  // newer edit or reset and overwrite the latest snapshot on the server.
  if (syncInFlight.has(key)) {
    syncQueued.set(key, { sessionId, cardId });
    return;
  }

  syncQueued.delete(key);
  syncInFlight.add(key);

  const generation = storeGeneration;
  const versionAtSend = getStateMutationVersion(key);
  const entry = entries.get(key);
  const evictedPayload = evictedPendingPayloads.get(key);
  const statePayload = entry
    ? { ...entry.overrides }
    : evictedPayload
      ? { ...evictedPayload }
      : {};
  const url = `/sessions/${encodeURIComponent(sessionId)}/cards/${encodeURIComponent(cardId)}/state`;

  try {
    await api.patch(url, { state: statePayload });
    if (generation !== storeGeneration) return;
    if (getStateMutationVersion(key) === versionAtSend) {
      resetPendingByCard.delete(key);
      dirtyKeysByCard.delete(key);
      evictedPendingPayloads.delete(key);
      // Invalidate any hydrateSessionCardStates() snapshot that started before
      // this write settled, so an overlapping stale GET cannot clobber it.
      bumpStateMutationVersion(key);
      pruneAndPersist();
    }
  } catch {
    // Offline or backend unavailable: local overrides and pending metadata
    // remain persisted in localStorage. If the entry was already evicted from
    // local storage while this sync was in flight, drop its stale pending
    // metadata so a later hydration cannot send an empty payload and wipe the server.
    if (generation === storeGeneration && getStateMutationVersion(key) === versionAtSend) {
      evictedPendingPayloads.delete(key);
      if (!entries.has(key)) {
        dirtyKeysByCard.delete(key);
        resetPendingByCard.delete(key);
      }
    }
  } finally {
    if (generation === storeGeneration) {
      syncInFlight.delete(key);
      const queued = syncQueued.get(key);
      if (queued) {
        syncQueued.delete(key);
        if (!syncTimers.has(key)) {
          void flushServerSync(queued.sessionId, queued.cardId);
        }
      }
    }
  }
}

function scheduleServerSync(sessionId: string | null | undefined, cardId: string): void {
  if (!isRemoteSession(sessionId)) return;
  const key = cardKey(sessionId, cardId);
  const existing = syncTimers.get(key);
  if (existing !== undefined) {
    clearTimeout(existing);
  }
  syncQueued.delete(key);

  const timer = setTimeout(() => {
    syncTimers.delete(key);
    void flushServerSync(sessionId, cardId);
  }, SYNC_DEBOUNCE_MS);

  syncTimers.set(key, timer);
}

function subscribeCard(key: string, listener: () => void): () => void {
  let set = listenersByKey.get(key);
  if (!set) {
    set = new Set();
    listenersByKey.set(key, set);
  }
  set.add(listener);
  return () => {
    const current = listenersByKey.get(key);
    if (!current) return;
    current.delete(listener);
    if (current.size === 0) {
      listenersByKey.delete(key);
    }
  };
}

export function subscribeCardState(
  sessionId: string | null | undefined,
  cardId: string,
  listener: () => void,
): () => void {
  return subscribeCard(cardKey(sessionId, cardId), listener);
}

function getCardSnapshot(sessionId: string | null | undefined, cardId: string): CardSnapshot {
  ensureLoaded();
  const key = cardKey(sessionId, cardId);
  const existing = snapshots.get(key);
  if (existing) return existing;

  // Pure in-memory lookup for bare-cardId legacy pressed entries migrated once in ensureLoaded().
  if (sessionId && sessionId !== 'local') {
    const localKey = cardKey('local', cardId);
    const localEntry = entries.get(localKey);
    if (localEntry?.legacy && localEntry.pressed) {
      return snapshots.get(localKey) ?? EMPTY_SNAPSHOT;
    }
  }

  return EMPTY_SNAPSHOT;
}

// ---------------------------------------------------------------------------
// Public Store API
// ---------------------------------------------------------------------------

export function cardKey(sessionId: string | null | undefined, cardId: string): string {
  return `${sessionId || 'local'}:${cardId}`;
}

export function getCardOverrides(
  sessionId: string | null | undefined,
  cardId: string,
): Record<string, ExprValue> {
  ensureLoaded();
  const entry = entries.get(cardKey(sessionId, cardId));
  return entry ? { ...entry.overrides } : {};
}

export function setCardStateKey(
  sessionId: string | null | undefined,
  cardId: string,
  stateKey: string,
  value: unknown,
): void {
  ensureLoaded();
  if (!stateKey || isBlockedKey(stateKey)) return;

  const key = cardKey(sessionId, cardId);
  const prev = entries.get(key);
  const nextOverrides: Record<string, ExprValue> = prev ? { ...prev.overrides } : {};

  if (value === undefined) {
    delete nextOverrides[stateKey];
  } else {
    const cleaned = sanitizeValue(value, 1);
    if (cleaned === undefined) return;
    nextOverrides[stateKey] = cleaned;
  }

  if (!fitsCardBounds(nextOverrides)) return;

  const updated: StoredCardEntry = {
    overrides: nextOverrides,
    updatedAt: nextTimestamp(),
    ...(prev?.pressed !== undefined ? { pressed: prev.pressed } : {}),
  };
  entries.set(key, updated);
  updateSnapshot(key, updated);

  let dirty = dirtyKeysByCard.get(key);
  if (!dirty) {
    dirty = new Set();
    dirtyKeysByCard.set(key, dirty);
  }
  dirty.add(stateKey);
  resetPendingByCard.delete(key);
  evictedPendingPayloads.delete(key);
  bumpStateMutationVersion(key);

  pruneAndPersist();
  notifyKey(key);
  scheduleServerSync(sessionId, cardId);
}

export function patchCardState(
  sessionId: string | null | undefined,
  cardId: string,
  updates: Record<string, unknown>,
): void {
  ensureLoaded();
  if (!isPlainObject(updates)) return;

  const key = cardKey(sessionId, cardId);
  const prev = entries.get(key);
  const nextOverrides: Record<string, ExprValue> = prev ? { ...prev.overrides } : {};
  const touched: string[] = [];

  for (const field of Object.keys(updates)) {
    if (!field || isBlockedKey(field)) continue;
    const rawVal = updates[field];
    const hadPrev = objectHasOwn(nextOverrides, field);
    const prevVal = nextOverrides[field];

    if (rawVal === undefined) {
      delete nextOverrides[field];
      touched.push(field);
      continue;
    }

    const cleaned = sanitizeValue(rawVal, 1);
    if (cleaned === undefined) continue;
    nextOverrides[field] = cleaned;
    if (!fitsCardBounds(nextOverrides)) {
      if (hadPrev) nextOverrides[field] = prevVal;
      else delete nextOverrides[field];
      continue;
    }
    touched.push(field);
  }

  if (touched.length === 0) return;

  const updated: StoredCardEntry = {
    overrides: nextOverrides,
    updatedAt: nextTimestamp(),
    ...(prev?.pressed !== undefined ? { pressed: prev.pressed } : {}),
  };
  entries.set(key, updated);
  updateSnapshot(key, updated);

  let dirty = dirtyKeysByCard.get(key);
  if (!dirty) {
    dirty = new Set();
    dirtyKeysByCard.set(key, dirty);
  }
  for (const field of touched) dirty.add(field);
  resetPendingByCard.delete(key);
  evictedPendingPayloads.delete(key);
  bumpStateMutationVersion(key);

  pruneAndPersist();
  notifyKey(key);
  scheduleServerSync(sessionId, cardId);
}

export function resetCardState(
  sessionId: string | null | undefined,
  cardId: string,
): void {
  ensureLoaded();
  const key = cardKey(sessionId, cardId);
  const prev = entries.get(key);
  const remote = isRemoteSession(sessionId);

  if (prev?.pressed !== undefined && prev.pressed !== null) {
    const updated: StoredCardEntry = {
      overrides: {},
      pressed: prev.pressed,
      updatedAt: nextTimestamp(),
    };
    entries.set(key, updated);
    updateSnapshot(key, updated);
  } else if (remote) {
    entries.set(key, {
      overrides: {},
      updatedAt: nextTimestamp(),
    });
    snapshots.delete(key);
  } else {
    entries.delete(key);
    snapshots.delete(key);
  }

  dirtyKeysByCard.delete(key);
  evictedPendingPayloads.delete(key);
  if (remote) {
    resetPendingByCard.add(key);
  } else {
    resetPendingByCard.delete(key);
  }
  bumpStateMutationVersion(key);

  pruneAndPersist();
  notifyKey(key);
  scheduleServerSync(sessionId, cardId);
}

/** Migrate overrides, pressed state, and dirty keys from a temporary streaming
 *  card ID to a final resolved card ID without clobbering existing keys on toCardId. */
export function migrateCardState(
  sessionId: string | null | undefined,
  fromCardId: string,
  toCardId: string,
): void {
  ensureLoaded();
  if (!fromCardId || !toCardId || fromCardId === toCardId) return;

  const fromKey = cardKey(sessionId, fromCardId);
  const toKey = cardKey(sessionId, toCardId);

  const pendingTimer = syncTimers.get(fromKey);
  if (pendingTimer !== undefined) {
    clearTimeout(pendingTimer);
    syncTimers.delete(fromKey);
  }
  syncQueued.delete(fromKey);

  const fromEntry = entries.get(fromKey);
  const fromEvicted = evictedPendingPayloads.get(fromKey);
  const fromOverrides = fromEntry?.overrides ?? fromEvicted;
  const fromDirty = dirtyKeysByCard.get(fromKey);
  const fromResetPending = resetPendingByCard.has(fromKey);

  if (!fromEntry && !fromEvicted && !fromDirty && !fromResetPending) return;

  const toEntry = entries.get(toKey);
  const nextOverrides: Record<string, ExprValue> = toEntry ? { ...toEntry.overrides } : {};
  let movedOverrides = false;

  if (fromOverrides) {
    for (const field of Object.keys(fromOverrides)) {
      if (isBlockedKey(field) || objectHasOwn(nextOverrides, field)) continue;
      nextOverrides[field] = fromOverrides[field];
      if (!fitsCardBounds(nextOverrides)) {
        delete nextOverrides[field];
        continue;
      }
      movedOverrides = true;
    }
  }

  const nextPressed =
    toEntry?.pressed !== undefined && toEntry.pressed !== null
      ? toEntry.pressed
      : fromEntry?.pressed;

  const remote = isRemoteSession(sessionId);
  let migratedDirty = false;
  if (fromDirty && fromDirty.size > 0) {
    let toDirty = dirtyKeysByCard.get(toKey);
    if (!toDirty) {
      toDirty = new Set();
      dirtyKeysByCard.set(toKey, toDirty);
    }
    for (const field of fromDirty) {
      if (!toEntry || !objectHasOwn(toEntry.overrides, field)) {
        toDirty.add(field);
        migratedDirty = true;
      }
    }
    if (toDirty.size === 0) {
      dirtyKeysByCard.delete(toKey);
    }
  }

  const migrateResetPending =
    fromResetPending && !toEntry && Object.keys(nextOverrides).length === 0;

  if (migrateResetPending && remote) {
    resetPendingByCard.add(toKey);
  }

  if (Object.keys(nextOverrides).length > 0 || (nextPressed !== undefined && nextPressed !== null)) {
    const updated: StoredCardEntry = {
      overrides: nextOverrides,
      updatedAt: nextTimestamp(),
      ...(nextPressed !== undefined ? { pressed: nextPressed } : {}),
    };
    entries.set(toKey, updated);
    updateSnapshot(toKey, updated);
  } else if (remote && (migrateResetPending || migratedDirty)) {
    entries.set(toKey, {
      overrides: {},
      updatedAt: nextTimestamp(),
    });
    snapshots.delete(toKey);
  }

  entries.delete(fromKey);
  snapshots.delete(fromKey);
  dirtyKeysByCard.delete(fromKey);
  resetPendingByCard.delete(fromKey);
  evictedPendingPayloads.delete(fromKey);
  evictedPendingPayloads.delete(toKey);
  bumpStateMutationVersion(fromKey);
  bumpStateMutationVersion(toKey);

  pruneAndPersist();
  notifyKey(fromKey);
  notifyKey(toKey);

  if (movedOverrides || migratedDirty || (fromResetPending && !toEntry)) {
    scheduleServerSync(sessionId, toCardId);
  }
}

export function getPressedButton(
  sessionId: string | null | undefined,
  cardId: string,
): string | null {
  return getCardSnapshot(sessionId, cardId).pressed;
}

export function setPressedButton(
  sessionId: string | null | undefined,
  cardId: string,
  label: string | null,
): void {
  ensureLoaded();
  const key = cardKey(sessionId, cardId);
  const prev = entries.get(key);
  const normalized = typeof label === 'string' && label.length > 0 ? label : null;

  const updated: StoredCardEntry = {
    overrides: prev ? { ...prev.overrides } : {},
    pressed: normalized,
    updatedAt: nextTimestamp(),
  };

  if (Object.keys(updated.overrides).length === 0 && normalized === null) {
    if (hasPendingRemoteSync(key)) {
      entries.set(key, {
        overrides: {},
        updatedAt: nextTimestamp(),
      });
    } else {
      entries.delete(key);
    }
    snapshots.delete(key);
  } else {
    entries.set(key, updated);
    updateSnapshot(key, updated);
  }

  // If clearing a pressed state, also remove any legacy entry so it cannot resurrect on read
  if (normalized === null) {
    if (sessionId && sessionId !== 'local') {
      const localKey = cardKey('local', cardId);
      const localEntry = entries.get(localKey);
      if (localEntry?.legacy) {
        if (Object.keys(localEntry.overrides).length === 0) {
          entries.delete(localKey);
          snapshots.delete(localKey);
        } else {
          const clearedLocal: StoredCardEntry = {
            overrides: localEntry.overrides,
            updatedAt: nextTimestamp(),
          };
          entries.set(localKey, clearedLocal);
          updateSnapshot(localKey, clearedLocal);
        }
        notifyKey(localKey);
      }
    }
    const legacy = readLegacyPressedMap();
    let legacyChanged = false;
    if (objectHasOwn(legacy, key)) {
      delete legacy[key];
      legacyChanged = true;
    }
    if (objectHasOwn(legacy, cardId)) {
      delete legacy[cardId];
      legacyChanged = true;
    }
    if (legacyChanged) {
      safeStorageSet(LEGACY_PRESSED_STORAGE_KEY, JSON.stringify(legacy));
    }
  }

  bumpPressedMutationVersion(key);
  pruneAndPersist();
  notifyKey(key);
}

function extractHydratedCardStates(data: unknown): Map<string, Record<string, unknown>> | null {
  if (!isPlainObject(data)) return null;
  const result = new Map<string, Record<string, unknown>>();

  // Shape 1: { items: [{ card_id, state }] }
  if (objectHasOwn(data, 'items')) {
    if (!Array.isArray(data.items)) return null;
    for (const item of data.items) {
      if (!isPlainObject(item)) continue;
      const cid = typeof item.card_id === 'string' ? item.card_id : typeof item.cardId === 'string' ? item.cardId : '';
      if (cid && !isBlockedKey(cid) && isPlainObject(item.state)) {
        result.set(cid, item.state);
      }
    }
    return result;
  }

  // Shape 2: { states: { [cardId]: stateObj } }, { card_states: ... }, or { cards: ... }
  let mapSource: Record<string, unknown>;
  if (objectHasOwn(data, 'states')) {
    if (!isPlainObject(data.states)) return null;
    mapSource = data.states;
  } else if (objectHasOwn(data, 'card_states')) {
    if (!isPlainObject(data.card_states)) return null;
    mapSource = data.card_states;
  } else if (objectHasOwn(data, 'cards')) {
    if (!isPlainObject(data.cards)) return null;
    mapSource = data.cards;
  } else {
    mapSource = data;
  }

  for (const cid of Object.keys(mapSource)) {
    if (isBlockedKey(cid)) continue;
    const raw = mapSource[cid];
    if (!isPlainObject(raw)) continue;
    // Unwrap `{ state: { ... } }` if backend includes metadata alongside state
    if (
      objectHasOwn(raw, 'state') &&
      isPlainObject(raw.state) &&
      Object.keys(raw).every((k) => k === 'state' || k === 'updated_at' || k === 'updatedAt' || k === 'card_id' || k === 'cardId')
    ) {
      result.set(cid, raw.state);
    } else {
      result.set(cid, raw);
    }
  }

  return result;
}

export async function hydrateSessionCardStates(sessionId: string): Promise<void> {
  ensureLoaded();
  if (!isRemoteSession(sessionId)) return;

  const generation = storeGeneration;
  const versionSnapshot = new Map(stateMutationVersion);

  let data: unknown;
  try {
    const response = await api.get(`/sessions/${encodeURIComponent(sessionId)}/cards/state`);
    data = response.data;
  } catch {
    // Resilient when offline or backend route is unavailable
    return;
  }

  if (generation !== storeGeneration) return;

  const remoteByCardId = extractHydratedCardStates(data);
  if (remoteByCardId === null) return;

  const sessionPrefix = `${sessionId}:`;
  const targetKeys = new Map<string, Record<string, unknown> | undefined>();

  // Include all cards currently cached for this session so cards reset/deleted
  // on another device have their non-dirty cached overrides reconciled away.
  for (const existingKey of entries.keys()) {
    if (existingKey.startsWith(sessionPrefix)) {
      targetKeys.set(existingKey, undefined);
    }
  }
  for (const [cid, rawRemote] of remoteByCardId) {
    targetKeys.set(cardKey(sessionId, cid), rawRemote);
  }

  const changedKeys: string[] = [];

  for (const [key, rawRemote] of targetKeys) {
    // Do not clobber a card that was locally reset while reset PATCH is pending,
    // has an evicted pending write awaiting sync, or was mutated while GET was in flight.
    if (resetPendingByCard.has(key) || evictedPendingPayloads.has(key)) continue;
    if (getStateMutationVersion(key) !== (versionSnapshot.get(key) ?? 0)) continue;

    const remoteClean = rawRemote ? sanitizeStateObject(rawRemote) : {};
    const prev = entries.get(key);
    const dirty = dirtyKeysByCard.get(key);
    const merged: Record<string, ExprValue> = prev ? { ...prev.overrides } : {};
    let changed = false;

    // Remove cached non-dirty overrides that are absent from the server snapshot
    // (e.g., card reset or field cleared on another device).
    for (const field of Object.keys(merged)) {
      if (dirty?.has(field)) continue;
      if (!objectHasOwn(remoteClean, field)) {
        delete merged[field];
        changed = true;
      }
    }

    for (const field of Object.keys(remoteClean)) {
      // Never clobber locally dirty keys edited in this session,
      // but allow server values to update non-dirty fields (cross-device sync).
      if (dirty?.has(field)) continue;
      const nextVal = remoteClean[field];
      const hadPrev = objectHasOwn(merged, field);
      const prevVal = merged[field];
      if (hadPrev && JSON.stringify(prevVal) === JSON.stringify(nextVal)) continue;

      merged[field] = nextVal;
      if (!fitsCardBounds(merged)) {
        if (hadPrev) merged[field] = prevVal;
        else delete merged[field];
        continue;
      }
      changed = true;
    }

    if (changed) {
      if (
        Object.keys(merged).length === 0 &&
        (prev?.pressed === undefined || prev.pressed === null) &&
        !hasPendingRemoteSync(key)
      ) {
        entries.delete(key);
        snapshots.delete(key);
      } else {
        const updated: StoredCardEntry = {
          overrides: merged,
          updatedAt: prev?.updatedAt ?? nextTimestamp(),
          ...(prev?.pressed !== undefined ? { pressed: prev.pressed } : {}),
        };
        entries.set(key, updated);
        updateSnapshot(key, updated);
      }
      changedKeys.push(key);
    }
  }

  if (changedKeys.length > 0) {
    pruneAndPersist();
    for (const key of changedKeys) {
      notifyKey(key);
    }
  }

  // Resume syncing any pending edits or resets restored from localStorage (or
  // left over after an earlier offline failure) that have no active sync.
  const pendingCardIds: string[] = [];
  const seenPending = new Set<string>();
  const collectPending = (key: string) => {
    if (!key.startsWith(sessionPrefix) || seenPending.has(key)) return;
    if (syncTimers.has(key) || syncInFlight.has(key) || syncQueued.has(key)) return;
    const cid = key.slice(sessionPrefix.length);
    if (!cid) return;
    seenPending.add(key);
    pendingCardIds.push(cid);
  };
  for (const [key, dirty] of dirtyKeysByCard) {
    if (dirty.size > 0 && entries.has(key)) {
      collectPending(key);
    }
  }
  for (const key of resetPendingByCard) {
    collectPending(key);
  }

  if (pendingCardIds.length > 0) {
    await Promise.all(pendingCardIds.map((cid) => flushServerSync(sessionId, cid)));
  }
}

export function clearCardStateStoreForTests(): void {
  for (const timer of syncTimers.values()) {
    clearTimeout(timer);
  }
  syncTimers.clear();
  syncInFlight.clear();
  syncQueued.clear();
  evictedPendingPayloads.clear();
  storeGeneration += 1;
  entries.clear();
  snapshots.clear();
  listenersByKey.clear();
  dirtyKeysByCard.clear();
  resetPendingByCard.clear();
  stateMutationVersion.clear();
  pressedMutationVersion.clear();
  storageLoaded = false;
  lastTimestamp = 0;
}

// ---------------------------------------------------------------------------
// React 18 Hook
// ---------------------------------------------------------------------------

export function useCardState(
  sessionId: string | null | undefined,
  cardId: string,
  serverSeed?: Record<string, unknown>,
  derived?: Record<string, string>,
): UseCardStateResult {
  const key = cardKey(sessionId, cardId);

  const subscribe = useCallback(
    (onStoreChange: () => void) => subscribeCard(key, onStoreChange),
    [key],
  );

  const getSnapshot = useCallback(
    () => getCardSnapshot(sessionId, cardId),
    [sessionId, cardId],
  );

  const snapshot = useSyncExternalStore(subscribe, getSnapshot, () => EMPTY_SNAPSHOT);

  const sanitizedSeed = useMemo(() => sanitizeStateObject(serverSeed), [serverSeed]);
  const seedKey = useMemo(() => JSON.stringify(sanitizedSeed), [sanitizedSeed]);
  const derivedKey = useMemo(() => (derived ? JSON.stringify(derived) : ''), [derived]);

  const state = useMemo(() => {
    const base: Record<string, ExprValue> = { ...sanitizedSeed, ...snapshot.overrides };
    return evaluateDerived(base, derived);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [snapshot.overrides, seedKey, derivedKey]);

  const setKey = useCallback(
    (stateKey: string, value: unknown) => {
      setCardStateKey(sessionId, cardId, stateKey, value);
    },
    [sessionId, cardId],
  );

  const patch = useCallback(
    (updates: Record<string, unknown>) => {
      patchCardState(sessionId, cardId, updates);
    },
    [sessionId, cardId],
  );

  const reset = useCallback(() => {
    resetCardState(sessionId, cardId);
  }, [sessionId, cardId]);

  const setPressed = useCallback(
    (label: string | null) => {
      setPressedButton(sessionId, cardId, label);
    },
    [sessionId, cardId],
  );

  return {
    state,
    overrides: snapshot.overrides,
    pressed: snapshot.pressed,
    setKey,
    patch,
    reset,
    setPressed,
  };
}
