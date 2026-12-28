import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '@/lib/api';
import {
  CARD_STATE_STORAGE_KEY,
  LEGACY_PRESSED_STORAGE_KEY,
  MAX_CARD_BYTES,
  MAX_CARD_KEYS,
  MAX_STORED_BYTES,
  MAX_STORED_CARDS,
  SYNC_DEBOUNCE_MS,
  cardKey,
  clearCardStateStoreForTests,
  getCardOverrides,
  getPressedButton,
  hydrateSessionCardStates,
  migrateCardState,
  patchCardState,
  resetCardState,
  setCardStateKey,
  setPressedButton,
  useCardState,
} from './cardStateStore';

describe('cardStateStore', () => {
  beforeEach(() => {
    localStorage.clear();
    clearCardStateStoreForTests();
    vi.restoreAllMocks();
  });

  afterEach(() => {
    vi.useRealTimers();
    clearCardStateStoreForTests();
    localStorage.clear();
  });

  it('builds stable card keys with local fallback', () => {
    expect(cardKey('sess-1', 'card-a')).toBe('sess-1:card-a');
    expect(cardKey('', 'card-a')).toBe('local:card-a');
    expect(cardKey(null, 'card-a')).toBe('local:card-a');
    expect(cardKey(undefined, 'card-a')).toBe('local:card-a');
  });

  it('implements User-Dirty Wins merge across serverSeed updates and reactive derived state', () => {
    const derived = { total: 'price * qty', label: 'fmtCurrency(total)' };

    const { result, rerender } = renderHook(
      ({ seed }) => useCardState('local', 'calc-1', seed, derived),
      { initialProps: { seed: { price: 10, qty: 2, note: 'v1' } } },
    );

    expect(result.current.state).toEqual({
      price: 10,
      qty: 2,
      note: 'v1',
      total: 20,
      label: '$20.00',
    });

    // User edits qty -> becomes user override
    act(() => {
      result.current.setKey('qty', 5);
    });
    expect(result.current.overrides).toEqual({ qty: 5 });
    expect(result.current.state.total).toBe(50);
    expect(result.current.state.label).toBe('$50.00');

    // Streaming update changes serverSeed price, qty, and note:
    // non-dirty keys update (price, note), while user-dirty key (qty) WINS!
    rerender({ seed: { price: 12, qty: 1, note: 'v2' } });
    expect(result.current.state).toEqual({
      price: 12,
      qty: 5,
      note: 'v2',
      total: 60,
      label: '$60.00',
    });

    // Resetting clears user overrides and reverts to latest serverSeed
    act(() => {
      result.current.reset();
    });
    expect(result.current.overrides).toEqual({});
    expect(result.current.state).toEqual({
      price: 12,
      qty: 1,
      note: 'v2',
      total: 12,
      label: '$12.00',
    });
  });

  it('strips blocked keys and enforces per-card 64-key, depth-3, and 16 KB bounds', () => {
    const poisoned = JSON.parse('{"__proto__":{"polluted":true},"constructor":"bad","__secret":1,"ok":42}');
    patchCardState('local', 'sec', poisoned);
    expect(getCardOverrides('local', 'sec')).toEqual({ ok: 42 });
    expect(({} as Record<string, unknown>).polluted).toBeUndefined();

    // Depth 3 allowed, depth 4 dropped
    setCardStateKey('local', 'depth', 'nested', {
      lvl2: {
        lvl3: 'kept',
        tooDeep: { lvl4: 'dropped' },
      },
    });
    expect(getCardOverrides('local', 'depth')).toEqual({
      nested: { lvl2: { lvl3: 'kept' } },
    });

    // Max 64 keys per card
    const many: Record<string, number> = {};
    for (let i = 0; i < MAX_CARD_KEYS + 15; i += 1) {
      many[`k${i}`] = i;
    }
    patchCardState('local', 'many-keys', many);
    expect(Object.keys(getCardOverrides('local', 'many-keys')).length).toBe(MAX_CARD_KEYS);

    // Max 32 KB per card (aligned with backend MAX_STATE_BYTES = 32_768)
    expect(MAX_CARD_BYTES).toBe(32 * 1024);
    setCardStateKey('local', 'size-card', 'small', 'ok');
    setCardStateKey('local', 'size-card', 'huge', 'x'.repeat(MAX_CARD_BYTES + 100));
    expect(getCardOverrides('local', 'size-card')).toEqual({ small: 'ok' });
  });

  it('enforces localStorage LRU cap of 200 cards and 256 KB total bytes', () => {
    // 200 card cap
    for (let i = 0; i < MAX_STORED_CARDS + 25; i += 1) {
      setCardStateKey('local', `c-${i}`, 'v', i);
    }
    const rawCountBlob = JSON.parse(localStorage.getItem(CARD_STATE_STORAGE_KEY) || '{}') as {
      v: number;
      cards: Record<string, unknown>;
    };
    expect(rawCountBlob.v).toBe(1);
    expect(Object.keys(rawCountBlob.cards).length).toBe(MAX_STORED_CARDS);
    // Oldest cards evicted, newest retained
    expect(rawCountBlob.cards[cardKey('local', 'c-0')]).toBeUndefined();
    expect(rawCountBlob.cards[cardKey('local', 'c-24')]).toBeUndefined();
    expect(rawCountBlob.cards[cardKey('local', `c-${MAX_STORED_CARDS + 24}`)]).toBeDefined();

    // 256 KB total cap
    localStorage.clear();
    clearCardStateStoreForTests();
    const payload10k = 'a'.repeat(10_000);
    for (let i = 0; i < 40; i += 1) {
      setCardStateKey('local', `big-${i}`, 'blob', payload10k);
    }
    const rawBytesStr = localStorage.getItem(CARD_STATE_STORAGE_KEY) || '';
    const totalBytes = new TextEncoder().encode(rawBytesStr).length;
    expect(totalBytes).toBeLessThanOrEqual(MAX_STORED_BYTES);
    const parsedBytesBlob = JSON.parse(rawBytesStr) as { cards: Record<string, unknown> };
    expect(parsedBytesBlob.cards[cardKey('local', 'big-0')]).toBeUndefined();
    expect(parsedBytesBlob.cards[cardKey('local', 'big-39')]).toBeDefined();
  });

  it('migrates legacy cognitrix:card-pressed entries on read and persists new presses in v1', () => {
    localStorage.setItem(LEGACY_PRESSED_STORAGE_KEY, JSON.stringify({ legacy_card: 'Approve' }));

    expect(getPressedButton('sess-9', 'legacy_card')).toBe('Approve');

    // Reload store from v1 storage after removing legacy key -> migrated value survives!
    localStorage.removeItem(LEGACY_PRESSED_STORAGE_KEY);
    clearCardStateStoreForTests();
    expect(getPressedButton('sess-9', 'legacy_card')).toBe('Approve');

    // Hook exposes pressed and setPressed
    const { result } = renderHook(() => useCardState('sess-9', 'legacy_card'));
    expect(result.current.pressed).toBe('Approve');
    act(() => {
      result.current.setPressed('Confirmed');
    });
    expect(result.current.pressed).toBe('Confirmed');

    // Explicit clear removes pressed state even if legacy key existed
    localStorage.setItem(LEGACY_PRESSED_STORAGE_KEY, JSON.stringify({ legacy_card: 'Approve' }));
    act(() => {
      result.current.setPressed(null);
    });
    expect(getPressedButton('sess-9', 'legacy_card')).toBeNull();
  });

  it('debounces PATCH sync at 400ms and tolerates offline errors', async () => {
    vi.useFakeTimers();
    const patchSpy = vi.spyOn(api, 'patch').mockResolvedValue({ data: { ok: true } } as never);

    setCardStateKey('sess/1', 'card#1', 'a', 1);
    setCardStateKey('sess/1', 'card#1', 'b', 2);
    patchCardState('sess/1', 'card#1', { a: 3, c: 4 });

    // Not sent yet before 400ms
    await vi.advanceTimersByTimeAsync(SYNC_DEBOUNCE_MS - 50);
    expect(patchSpy).not.toHaveBeenCalled();

    // Fires once with collapsed latest overrides at 400ms
    await vi.advanceTimersByTimeAsync(50);
    expect(patchSpy).toHaveBeenCalledTimes(1);
    expect(patchSpy).toHaveBeenCalledWith(
      '/sessions/sess%2F1/cards/card%231/state',
      { state: { a: 3, b: 2, c: 4 } },
    );

    // Local sessions do not trigger network PATCH
    setCardStateKey('local', 'card-local', 'x', 1);
    setCardStateKey(null, 'card-local2', 'x', 1);
    await vi.advanceTimersByTimeAsync(SYNC_DEBOUNCE_MS + 50);
    expect(patchSpy).toHaveBeenCalledTimes(1);

    // Reset triggers debounced empty PATCH and handles offline rejection without throwing
    patchSpy.mockRejectedValueOnce(new Error('Network offline'));
    resetCardState('sess/1', 'card#1');
    await vi.advanceTimersByTimeAsync(SYNC_DEBOUNCE_MS);
    expect(patchSpy).toHaveBeenCalledTimes(2);
    expect(patchSpy).toHaveBeenLastCalledWith(
      '/sessions/sess%2F1/cards/card%231/state',
      { state: {} },
    );
  });

  it('hydrates remote session card states without clobbering locally dirty keys and survives offline', async () => {
    vi.useFakeTimers();
    const patchSpy = vi.spyOn(api, 'patch').mockResolvedValue({ data: {} } as never);
    const getSpy = vi.spyOn(api, 'get').mockResolvedValueOnce({
      data: {
        states: {
          c1: JSON.parse('{"localKey":"remote-stale","remoteOnly":"from-server","__proto__":{"bad":1}}'),
          c2: { tab: 'metrics' },
        },
      },
    } as never);

    // User already edited localKey on c1
    setCardStateKey('sess-h', 'c1', 'localKey', 'user-fresh');
    setPressedButton('sess-h', 'c1', 'Save');

    await hydrateSessionCardStates('sess-h');
    expect(getSpy).toHaveBeenCalledWith('/sessions/sess-h/cards/state');

    // User's dirty key preserved; remoteOnly merged in; c2 hydrated
    expect(getCardOverrides('sess-h', 'c1')).toEqual({
      localKey: 'user-fresh',
      remoteOnly: 'from-server',
    });
    expect(getPressedButton('sess-h', 'c1')).toBe('Save');
    expect(getCardOverrides('sess-h', 'c2')).toEqual({ tab: 'metrics' });

    // Hydration itself must NOT schedule a PATCH for c2
    await vi.advanceTimersByTimeAsync(SYNC_DEBOUNCE_MS + 50);
    expect(patchSpy).toHaveBeenCalledTimes(1);
    expect(patchSpy).toHaveBeenCalledWith(
      '/sessions/sess-h/cards/c1/state',
      { state: { localKey: 'user-fresh', remoteOnly: 'from-server' } },
    );

    // Offline hydration fails silently without throwing
    getSpy.mockRejectedValueOnce(new Error('503 Service Unavailable'));
    await expect(hydrateSessionCardStates('sess-h')).resolves.toBeUndefined();
  });

  it('guards resetPendingByCard and in-flight hydration with monotonic mutationVersion (FE-6)', async () => {
    vi.useFakeTimers();

    // 1. In-flight PATCH v1 resolving after resetCardState (v2) must NOT clear resetPendingByCard
    let resolvePatch1!: (val: unknown) => void;
    const patchSpy = vi
      .spyOn(api, 'patch')
      .mockImplementationOnce(
        () => new Promise((resolve) => { resolvePatch1 = resolve; }) as never,
      )
      .mockResolvedValue({ data: { ok: true } } as never);

    setCardStateKey('sess-race', 'c1', 'qty', 5);
    await vi.advanceTimersByTimeAsync(SYNC_DEBOUNCE_MS);
    expect(patchSpy).toHaveBeenCalledTimes(1);

    // User resets while PATCH #1 is still in flight
    resetCardState('sess-race', 'c1');
    expect(getCardOverrides('sess-race', 'c1')).toEqual({});

    // PATCH #1 resolves late — must NOT clear resetPendingByCard
    resolvePatch1({ data: { ok: true } });
    await Promise.resolve();
    await Promise.resolve();

    const getSpy = vi.spyOn(api, 'get').mockResolvedValueOnce({
      data: { states: { c1: { qty: 5 } } },
    } as never);
    await hydrateSessionCardStates('sess-race');
    expect(getCardOverrides('sess-race', 'c1')).toEqual({});

    // 2. Slow GET started before a local edit/reset must not clobber mutations made while GET was in flight
    let resolveSlowGet!: (val: unknown) => void;
    getSpy.mockImplementationOnce(
      () => new Promise((resolve) => { resolveSlowGet = resolve; }) as never,
    );
    const hydratePromise = hydrateSessionCardStates('sess-race');

    // Local mutation happens while GET is in flight
    setCardStateKey('sess-race', 'c2', 'mode', 'fresh');
    resolveSlowGet({ data: { states: { c2: { mode: 'stale', extra: 'stale' } } } });
    await hydratePromise;

    expect(getCardOverrides('sess-race', 'c2')).toEqual({ mode: 'fresh' });
  });

  it('keeps getCardSnapshot pure (no localStorage reads/writes during render) and allows server updates to non-dirty fields (FE-6)', async () => {
    // Seed stale localStorage before load (simulates reload with another device's older local cache)
    localStorage.setItem(
      CARD_STATE_STORAGE_KEY,
      JSON.stringify({
        v: 1,
        cards: {
          'sess-sync:c1': {
            overrides: { shared: 'stale-local', dirtyField: 'old-local' },
            updatedAt: 100,
          },
        },
      }),
    );
    localStorage.setItem(LEGACY_PRESSED_STORAGE_KEY, JSON.stringify({ leg1: 'Done' }));

    // Trigger one-time ensureLoaded via initial hook mount
    const { rerender } = renderHook(({ id }) => useCardState('sess-sync', id), {
      initialProps: { id: 'c1' },
    });

    // Subsequent renders of untouched cards must perform ZERO localStorage reads or writes
    const getItemSpy = vi.spyOn(Storage.prototype, 'getItem');
    const setItemSpy = vi.spyOn(Storage.prototype, 'setItem');
    rerender({ id: 'untouched-card' });
    rerender({ id: 'leg1' });
    expect(getItemSpy).not.toHaveBeenCalled();
    expect(setItemSpy).not.toHaveBeenCalled();
    getItemSpy.mockRestore();
    setItemSpy.mockRestore();

    // Mark only dirtyField locally; shared remains non-dirty from stale localStorage
    setCardStateKey('sess-sync', 'c1', 'dirtyField', 'user-new');
    vi.spyOn(api, 'get').mockResolvedValueOnce({
      data: {
        states: {
          c1: { shared: 'server-cross-device', dirtyField: 'server-old' },
        },
      },
    } as never);

    await hydrateSessionCardStates('sess-sync');
    expect(getCardOverrides('sess-sync', 'c1')).toEqual({
      shared: 'server-cross-device',
      dirtyField: 'user-new',
    });
  });

  it('migrates overrides and dirty keys across card IDs without clobbering existing target keys (FE-2)', async () => {
    setCardStateKey('sess-mig', 'tmp-stream-id', 'qty', 7);
    setCardStateKey('sess-mig', 'tmp-stream-id', 'shared', 'from-old');
    setCardStateKey('sess-mig', 'final-id', 'shared', 'keep-target');

    migrateCardState('sess-mig', 'tmp-stream-id', 'final-id');

    expect(getCardOverrides('sess-mig', 'tmp-stream-id')).toEqual({});
    expect(getCardOverrides('sess-mig', 'final-id')).toEqual({
      shared: 'keep-target',
      qty: 7,
    });

    // Migrated dirty key `qty` is still protected during hydration
    vi.spyOn(api, 'get').mockResolvedValueOnce({
      data: { states: { 'final-id': { qty: 1, serverKey: 'ok' } } },
    } as never);
    await hydrateSessionCardStates('sess-mig');
    expect(getCardOverrides('sess-mig', 'final-id')).toEqual({
      shared: 'keep-target',
      qty: 7,
      serverKey: 'ok',
    });
  });

  it('reconciles deleted cards and omitted non-dirty fields during hydration while preserving pending local edits', async () => {
    vi.useFakeTimers();

    // Seed localStorage with pre-existing cached state for two cards in sess-rec
    // plus an unrelated session that must not be touched.
    localStorage.setItem(
      CARD_STATE_STORAGE_KEY,
      JSON.stringify({
        v: 1,
        cards: {
          'sess-rec:c-reset': {
            overrides: { qty: 9 },
            pressed: 'Approved',
            updatedAt: 100,
          },
          'sess-rec:c-partial': {
            overrides: { keep: 'old', dropped: 'stale' },
            updatedAt: 101,
          },
          'other-sess:c-keep': {
            overrides: { qty: 4 },
            updatedAt: 102,
          },
        },
      }),
    );

    const { result } = renderHook(() => useCardState('sess-rec', 'c-reset', { qty: 1 }));
    expect(result.current.overrides).toEqual({ qty: 9 });
    expect(result.current.state.qty).toBe(9);
    expect(result.current.pressed).toBe('Approved');

    // 1. Server returns { states: {} } (another device reset all cards in sess-rec)
    const getSpy = vi.spyOn(api, 'get').mockResolvedValueOnce({
      data: { states: {} },
    } as never);

    await act(async () => {
      await hydrateSessionCardStates('sess-rec');
    });
    expect(getCardOverrides('sess-rec', 'c-reset')).toEqual({});
    expect(result.current.overrides).toEqual({});
    expect(result.current.state.qty).toBe(1);
    expect(result.current.pressed).toBe('Approved');
    expect(getCardOverrides('sess-rec', 'c-partial')).toEqual({});
    // Other session remains untouched
    expect(getCardOverrides('other-sess', 'c-keep')).toEqual({ qty: 4 });

    // 2. Partial server snapshot drops non-dirty omitted fields while keeping pending local dirty edits
    clearCardStateStoreForTests();
    localStorage.setItem(
      CARD_STATE_STORAGE_KEY,
      JSON.stringify({
        v: 1,
        cards: {
          'sess-rec:c-partial': {
            overrides: { keep: 'v1', dropped: 'stale', pendingLocal: 'old' },
            updatedAt: 200,
          },
        },
      }),
    );
    // Make a pending local edit to pendingLocal (not yet synced)
    setCardStateKey('sess-rec', 'c-partial', 'pendingLocal', 'fresh-local');
    getSpy.mockResolvedValueOnce({
      data: { states: { 'c-partial': { keep: 'v2' } } },
    } as never);
    await act(async () => {
      await hydrateSessionCardStates('sess-rec');
    });
    expect(getCardOverrides('sess-rec', 'c-partial')).toEqual({
      keep: 'v2',
      pendingLocal: 'fresh-local',
    });

    // 3. Once debounced PATCH completes, the synced key becomes reconcilable on a subsequent server reset
    const patchSpy = vi.spyOn(api, 'patch').mockResolvedValue({ data: { ok: true } } as never);
    await vi.advanceTimersByTimeAsync(SYNC_DEBOUNCE_MS);
    expect(patchSpy).toHaveBeenCalledTimes(1);

    getSpy.mockResolvedValueOnce({ data: { states: {} } } as never);
    await act(async () => {
      await hydrateSessionCardStates('sess-rec');
    });
    expect(getCardOverrides('sess-rec', 'c-partial')).toEqual({});

    // 4. Malformed non-object / invalid wrapper response does NOT wipe cached overrides
    setCardStateKey('sess-rec', 'c-safe', 'x', 42);
    await vi.advanceTimersByTimeAsync(SYNC_DEBOUNCE_MS);
    getSpy.mockResolvedValueOnce({ data: null } as never);
    await act(async () => {
      await hydrateSessionCardStates('sess-rec');
    });
    expect(getCardOverrides('sess-rec', 'c-safe')).toEqual({ x: 42 });

    getSpy.mockResolvedValueOnce({ data: { states: 'invalid' } } as never);
    await act(async () => {
      await hydrateSessionCardStates('sess-rec');
    });
    expect(getCardOverrides('sess-rec', 'c-safe')).toEqual({ x: 42 });
  });

  it('serializes per-card PATCH writes so slow requests cannot overwrite newer edits or resets', async () => {
    vi.useFakeTimers();
    const serverState: Record<string, Record<string, unknown>> = {};
    const pendingByCall: Array<{
      url: string;
      state: Record<string, unknown>;
      resolve: () => void;
      reject: (err: Error) => void;
    }> = [];

    const patchSpy = vi.spyOn(api, 'patch').mockImplementation((url, body) => {
      const state = { ...((body as { state: Record<string, unknown> }).state) };
      return new Promise((resolve, reject) => {
        pendingByCall.push({
          url: String(url),
          state,
          resolve: () => {
            const match = String(url).match(/\/cards\/([^/]+)\/state$/);
            if (match) {
              const cid = decodeURIComponent(match[1]);
              if (Object.keys(state).length === 0) {
                delete serverState[cid];
              } else {
                serverState[cid] = state;
              }
            }
            resolve({ data: { ok: true } } as never);
          },
          reject: (err: Error) => reject(err),
        });
      });
    });

    const getSpy = vi.spyOn(api, 'get').mockImplementation(async () => ({
      data: { states: { ...serverState } },
    }) as never);

    // 1. Edit qty=1 and let debounce start PATCH #1 (remains in flight > 400ms)
    setCardStateKey('sess-ser', 'c-1', 'qty', 1);
    await vi.advanceTimersByTimeAsync(SYNC_DEBOUNCE_MS);
    expect(patchSpy).toHaveBeenCalledTimes(1);
    expect(pendingByCall[0].state).toEqual({ qty: 1 });

    // 2. While PATCH #1 is still in flight, edit qty=2 and advance past debounce.
    // A second PATCH for c-1 must NOT start concurrently.
    setCardStateKey('sess-ser', 'c-1', 'qty', 2);
    await vi.advanceTimersByTimeAsync(SYNC_DEBOUNCE_MS);
    expect(patchSpy).toHaveBeenCalledTimes(1);

    // Unrelated card c-2 in the same session CAN still sync concurrently.
    setCardStateKey('sess-ser', 'c-2', 'flag', true);
    await vi.advanceTimersByTimeAsync(SYNC_DEBOUNCE_MS);
    expect(patchSpy).toHaveBeenCalledTimes(2);
    expect(pendingByCall[1].url).toContain('/cards/c-2/state');
    pendingByCall[1].resolve();
    await Promise.resolve();

    // 3. Another edit qty=3 while PATCH #1 is still in flight coalesces into the follow-up.
    setCardStateKey('sess-ser', 'c-1', 'qty', 3);
    await vi.advanceTimersByTimeAsync(SYNC_DEBOUNCE_MS);
    expect(patchSpy).toHaveBeenCalledTimes(2);

    // 4. PATCH #1 finishes -> follow-up PATCH for c-1 starts with latest { qty: 3 }
    pendingByCall[0].resolve();
    await vi.advanceTimersByTimeAsync(0);
    expect(patchSpy).toHaveBeenCalledTimes(3);
    expect(pendingByCall[2].url).toContain('/cards/c-1/state');
    expect(pendingByCall[2].state).toEqual({ qty: 3 });

    pendingByCall[2].resolve();
    await vi.advanceTimersByTimeAsync(0);
    expect(serverState['c-1']).toEqual({ qty: 3 });

    // Hydrating from server retains qty=3 (not clobbered back to qty=1)
    await act(async () => {
      await hydrateSessionCardStates('sess-ser');
    });
    expect(getCardOverrides('sess-ser', 'c-1')).toEqual({ qty: 3 });

    // 5. Reset while a PATCH is in flight also serializes so the earlier write cannot undo the reset
    setCardStateKey('sess-ser', 'c-1', 'qty', 4);
    await vi.advanceTimersByTimeAsync(SYNC_DEBOUNCE_MS);
    expect(patchSpy).toHaveBeenCalledTimes(4);
    expect(pendingByCall[3].state).toEqual({ qty: 4 });

    resetCardState('sess-ser', 'c-1');
    await vi.advanceTimersByTimeAsync(SYNC_DEBOUNCE_MS);
    expect(patchSpy).toHaveBeenCalledTimes(4);

    // Even if PATCH #4 rejects (network blip), the queued reset PATCH still runs
    pendingByCall[3].reject(new Error('timeout'));
    await vi.advanceTimersByTimeAsync(0);
    expect(patchSpy).toHaveBeenCalledTimes(5);
    expect(pendingByCall[4].state).toEqual({});

    pendingByCall[4].resolve();
    await vi.advanceTimersByTimeAsync(0);
    expect(serverState['c-1']).toBeUndefined();

    await act(async () => {
      await hydrateSessionCardStates('sess-ser');
    });
    expect(getCardOverrides('sess-ser', 'c-1')).toEqual({});
    expect(getSpy).toHaveBeenCalledTimes(2);
  });

  it('preserves pending PATCH payloads when LRU storage cap evicts earlier edited cards', async () => {
    vi.useFakeTimers();
    const sentByCard = new Map<string, Record<string, unknown>>();
    const patchSpy = vi.spyOn(api, 'patch').mockImplementation((url: string, body: unknown) => {
      const m = /\/cards\/([^/]+)\/state$/.exec(url);
      if (m) {
        sentByCard.set(decodeURIComponent(m[1]), (body as { state: Record<string, unknown> }).state);
      }
      return Promise.resolve({ data: { ok: true } }) as never;
    });

    const payload10k = 'z'.repeat(10_000);
    for (let i = 0; i < 40; i += 1) {
      setCardStateKey('sess-evict', `ev-${i}`, 'blob', `${i}:${payload10k}`);
    }

    // Storage cap evicted earliest cards from localStorage
    const persisted = JSON.parse(localStorage.getItem(CARD_STATE_STORAGE_KEY) || '{}') as {
      cards: Record<string, unknown>;
    };
    expect(persisted.cards[cardKey('sess-evict', 'ev-0')]).toBeUndefined();
    expect(persisted.cards[cardKey('sess-evict', 'ev-39')]).toBeDefined();

    // Advancing debounce must still sync the evicted cards' edits rather than sending `{}` (server reset)
    await vi.advanceTimersByTimeAsync(SYNC_DEBOUNCE_MS);
    expect(patchSpy).toHaveBeenCalledTimes(40);
    expect(sentByCard.get('ev-0')).toEqual({ blob: `0:${payload10k}` });
    expect(sentByCard.get('ev-5')).toEqual({ blob: `5:${payload10k}` });
    expect(sentByCard.get('ev-39')).toEqual({ blob: `39:${payload10k}` });
  });

  it('rejects stale hydration snapshots that overlapped an in-flight or pending PATCH write', async () => {
    vi.useFakeTimers();

    let resolvePatch!: () => void;
    const patchSpy = vi.spyOn(api, 'patch').mockImplementation(
      () =>
        new Promise((resolve) => {
          resolvePatch = () => resolve({ data: { ok: true } } as never);
        }) as never,
    );

    let resolveGet!: (val: unknown) => void;
    const getSpy = vi.spyOn(api, 'get').mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveGet = resolve;
        }) as never,
    );

    // 1. User sets qty=2 and debounced PATCH starts (still in flight)
    setCardStateKey('sess-race', 'c-race', 'qty', 2);
    await vi.advanceTimersByTimeAsync(SYNC_DEBOUNCE_MS);
    expect(patchSpy).toHaveBeenCalledTimes(1);

    // 2. Hydration starts while PATCH is still in flight (reads old server snapshot qty=1)
    const hydratePromise = hydrateSessionCardStates('sess-race');
    expect(getSpy).toHaveBeenCalledTimes(1);

    // 3. PATCH settles first (clearing dirtyKeysByCard)
    resolvePatch();
    await Promise.resolve();
    await Promise.resolve();

    // 4. Stale GET response arrives after PATCH completed -> MUST NOT overwrite qty=2 with qty=1
    resolveGet({ data: { states: { 'c-race': { qty: 1 } } } });
    await act(async () => {
      await hydratePromise;
    });
    expect(getCardOverrides('sess-race', 'c-race')).toEqual({ qty: 2 });

    // 5. A fresh hydration started AFTER PATCH settled reconciles normally
    getSpy.mockResolvedValueOnce({ data: { states: { 'c-race': { qty: 5 } } } } as never);
    await act(async () => {
      await hydrateSessionCardStates('sess-race');
    });
    expect(getCardOverrides('sess-race', 'c-race')).toEqual({ qty: 5 });
  });

  it('persists dirtyKeys across offline PATCH failure + reload, resumes sync on hydration, and clears metadata on ack', async () => {
    vi.useFakeTimers();

    const patchSpy = vi
      .spyOn(api, 'patch')
      .mockRejectedValueOnce(new Error('Network offline'))
      .mockResolvedValue({ data: { ok: true } } as never);

    // Local edits never persist remote sync metadata
    setCardStateKey('local', 'local-card', 'qty', 9);
    // Remote edit saves qty=2 and fails its PATCH while offline
    setCardStateKey('sess-offline', 'c-1', 'qty', 2);
    await vi.advanceTimersByTimeAsync(SYNC_DEBOUNCE_MS);
    expect(patchSpy).toHaveBeenCalledTimes(1);

    const beforeReload = JSON.parse(localStorage.getItem(CARD_STATE_STORAGE_KEY) || '{}') as {
      v: number;
      cards: Record<string, { overrides: Record<string, unknown>; dirtyKeys?: string[]; resetPending?: true }>;
    };
    expect(beforeReload.v).toBe(1);
    expect(beforeReload.cards['local:local-card']?.dirtyKeys).toBeUndefined();
    expect(beforeReload.cards['local:local-card']?.resetPending).toBeUndefined();
    expect(beforeReload.cards['sess-offline:c-1']).toMatchObject({
      overrides: { qty: 2 },
      dirtyKeys: ['qty'],
    });

    // Simulate page reload (in-memory store cleared, localStorage retained)
    clearCardStateStoreForTests();

    const getSpy = vi.spyOn(api, 'get').mockResolvedValueOnce({
      data: { states: { 'c-1': { qty: 1, serverOnly: 'from-server' } } },
    } as never);

    await hydrateSessionCardStates('sess-offline');

    // Local pending edit preserved, non-dirty server field merged, resumed PATCH sent merged state
    expect(getCardOverrides('sess-offline', 'c-1')).toEqual({
      qty: 2,
      serverOnly: 'from-server',
    });
    expect(patchSpy).toHaveBeenCalledTimes(2);
    expect(patchSpy).toHaveBeenLastCalledWith(
      '/sessions/sess-offline/cards/c-1/state',
      { state: { qty: 2, serverOnly: 'from-server' } },
    );

    // Persisted dirtyKeys cleared on PATCH ack
    const afterAck = JSON.parse(localStorage.getItem(CARD_STATE_STORAGE_KEY) || '{}') as {
      cards: Record<string, { overrides: Record<string, unknown>; dirtyKeys?: string[] }>;
    };
    expect(afterAck.cards['sess-offline:c-1']?.dirtyKeys).toBeUndefined();
    expect(afterAck.cards['sess-offline:c-1']?.overrides).toEqual({
      qty: 2,
      serverOnly: 'from-server',
    });

    // Subsequent hydration with newer server value updates cleanly
    getSpy.mockResolvedValueOnce({
      data: { states: { 'c-1': { qty: 3, serverOnly: 'from-server' } } },
    } as never);
    await hydrateSessionCardStates('sess-offline');
    expect(getCardOverrides('sess-offline', 'c-1')).toEqual({
      qty: 3,
      serverOnly: 'from-server',
    });
  });

  it('preserves unsent local edits on reload before debounce fires and resumes syncing on hydration', async () => {
    vi.useFakeTimers();

    const patchSpy = vi.spyOn(api, 'patch').mockResolvedValue({ data: { ok: true } } as never);

    setCardStateKey('sess-early-reload', 'c-1', 'qty', 2);
    // Reload BEFORE the 400ms debounce timer fires
    expect(patchSpy).not.toHaveBeenCalled();
    clearCardStateStoreForTests();

    vi.spyOn(api, 'get').mockResolvedValueOnce({
      data: { states: { 'c-1': { qty: 1 } } },
    } as never);

    await hydrateSessionCardStates('sess-early-reload');

    expect(getCardOverrides('sess-early-reload', 'c-1')).toEqual({ qty: 2 });
    expect(patchSpy).toHaveBeenCalledTimes(1);
    expect(patchSpy).toHaveBeenCalledWith(
      '/sessions/sess-early-reload/cards/c-1/state',
      { state: { qty: 2 } },
    );

    const afterAck = JSON.parse(localStorage.getItem(CARD_STATE_STORAGE_KEY) || '{}') as {
      cards: Record<string, { dirtyKeys?: string[] }>;
    };
    expect(afterAck.cards['sess-early-reload:c-1']?.dirtyKeys).toBeUndefined();
  });

  it('persists resetPending tombstone across offline failure/reload, resumes empty PATCH, and prunes tombstone on ack', async () => {
    vi.useFakeTimers();

    const patchSpy = vi
      .spyOn(api, 'patch')
      .mockResolvedValueOnce({ data: { ok: true } } as never)
      .mockRejectedValueOnce(new Error('Offline during reset'))
      .mockResolvedValue({ data: { ok: true } } as never);

    setCardStateKey('sess-reset', 'c-1', 'qty', 1);
    await vi.advanceTimersByTimeAsync(SYNC_DEBOUNCE_MS);
    expect(patchSpy).toHaveBeenCalledTimes(1);

    // Reset card while offline -> tombstone persisted with resetPending: true
    resetCardState('sess-reset', 'c-1');
    expect(getCardOverrides('sess-reset', 'c-1')).toEqual({});
    expect(getPressedButton('sess-reset', 'c-1')).toBeNull();
    await vi.advanceTimersByTimeAsync(SYNC_DEBOUNCE_MS);
    expect(patchSpy).toHaveBeenCalledTimes(2);
    expect(patchSpy).toHaveBeenLastCalledWith(
      '/sessions/sess-reset/cards/c-1/state',
      { state: {} },
    );

    const persistedTombstone = JSON.parse(localStorage.getItem(CARD_STATE_STORAGE_KEY) || '{}') as {
      cards: Record<string, { overrides: Record<string, unknown>; resetPending?: true; dirtyKeys?: string[] }>;
    };
    expect(persistedTombstone.cards['sess-reset:c-1']).toMatchObject({
      overrides: {},
      resetPending: true,
    });
    expect(persistedTombstone.cards['sess-reset:c-1']?.dirtyKeys).toBeUndefined();

    // Reload and hydrate stale server snapshot { qty: 1 } -> must NOT resurrect qty: 1
    clearCardStateStoreForTests();
    const getSpy = vi.spyOn(api, 'get').mockResolvedValueOnce({
      data: { states: { 'c-1': { qty: 1 } } },
    } as never);

    await hydrateSessionCardStates('sess-reset');

    expect(getCardOverrides('sess-reset', 'c-1')).toEqual({});
    expect(patchSpy).toHaveBeenCalledTimes(3);
    expect(patchSpy).toHaveBeenLastCalledWith(
      '/sessions/sess-reset/cards/c-1/state',
      { state: {} },
    );

    // Tombstone pruned from localStorage on ack
    const afterResetAck = JSON.parse(localStorage.getItem(CARD_STATE_STORAGE_KEY) || '{}') as {
      cards: Record<string, unknown>;
    };
    expect(afterResetAck.cards['sess-reset:c-1']).toBeUndefined();

    // Subsequent server state is accepted cleanly
    getSpy.mockResolvedValueOnce({
      data: { states: { 'c-1': { qty: 7 } } },
    } as never);
    await hydrateSessionCardStates('sess-reset');
    expect(getCardOverrides('sess-reset', 'c-1')).toEqual({ qty: 7 });
  });

  it('keeps dirtyKeys persisted across a second reload when the resumed PATCH also fails offline', async () => {
    vi.useFakeTimers();

    const patchSpy = vi
      .spyOn(api, 'patch')
      .mockRejectedValueOnce(new Error('Offline #1'))
      .mockRejectedValueOnce(new Error('Offline #2'))
      .mockResolvedValueOnce({ data: { ok: true } } as never);

    setCardStateKey('sess-retry', 'c-1', 'qty', 2);
    await vi.advanceTimersByTimeAsync(SYNC_DEBOUNCE_MS);
    expect(patchSpy).toHaveBeenCalledTimes(1);

    // Reload #1: GET returns stale server qty=1, resumed PATCH fails again
    clearCardStateStoreForTests();
    const getSpy = vi.spyOn(api, 'get').mockResolvedValue({
      data: { states: { 'c-1': { qty: 1 } } },
    } as never);

    await hydrateSessionCardStates('sess-retry');
    expect(getCardOverrides('sess-retry', 'c-1')).toEqual({ qty: 2 });
    expect(patchSpy).toHaveBeenCalledTimes(2);

    const afterFailedResume = JSON.parse(localStorage.getItem(CARD_STATE_STORAGE_KEY) || '{}') as {
      cards: Record<string, { overrides: Record<string, unknown>; dirtyKeys?: string[] }>;
    };
    expect(afterFailedResume.cards['sess-retry:c-1']).toMatchObject({
      overrides: { qty: 2 },
      dirtyKeys: ['qty'],
    });

    // Reload #2: dirtyKeys still protects qty=2 and retries PATCH -> succeeds
    clearCardStateStoreForTests();
    await hydrateSessionCardStates('sess-retry');
    expect(getCardOverrides('sess-retry', 'c-1')).toEqual({ qty: 2 });
    expect(patchSpy).toHaveBeenCalledTimes(3);

    const afterFinalAck = JSON.parse(localStorage.getItem(CARD_STATE_STORAGE_KEY) || '{}') as {
      cards: Record<string, { dirtyKeys?: string[] }>;
    };
    expect(afterFinalAck.cards['sess-retry:c-1']?.dirtyKeys).toBeUndefined();

    // Server update now applies cleanly
    getSpy.mockResolvedValueOnce({
      data: { states: { 'c-1': { qty: 4 } } },
    } as never);
    await hydrateSessionCardStates('sess-retry');
    expect(getCardOverrides('sess-retry', 'c-1')).toEqual({ qty: 4 });
  });

  it('acknowledges in-flight PATCH and clears dirtyKeys even when setPressedButton runs mid-flight', async () => {
    vi.useFakeTimers();

    let resolvePatch!: () => void;
    const patchSpy = vi.spyOn(api, 'patch').mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolvePatch = () => resolve({ data: { ok: true } } as never);
        }) as never,
    );

    // 1. Edit qty=2 and let debounced PATCH start
    setCardStateKey('sess-press', 'c-1', 'qty', 2);
    await vi.advanceTimersByTimeAsync(SYNC_DEBOUNCE_MS);
    expect(patchSpy).toHaveBeenCalledTimes(1);

    // 2. User presses an agent-message button while the PATCH is still in flight
    setPressedButton('sess-press', 'c-1', 'Approved');
    expect(getPressedButton('sess-press', 'c-1')).toBe('Approved');

    // 3. PATCH resolves -> must acknowledge and clear dirtyKeys without clobbering pressed
    resolvePatch();
    await Promise.resolve();
    await Promise.resolve();

    expect(getPressedButton('sess-press', 'c-1')).toBe('Approved');
    const persistedAfterAck = JSON.parse(localStorage.getItem(CARD_STATE_STORAGE_KEY) || '{}') as {
      cards: Record<string, { overrides: Record<string, unknown>; pressed?: string | null; dirtyKeys?: string[] }>;
    };
    expect(persistedAfterAck.cards['sess-press:c-1']?.dirtyKeys).toBeUndefined();
    expect(persistedAfterAck.cards['sess-press:c-1']?.pressed).toBe('Approved');

    // 4. Subsequent hydration with newer server qty=3 updates to 3 and keeps pressed intact
    vi.spyOn(api, 'get').mockResolvedValueOnce({
      data: { states: { 'c-1': { qty: 3 } } },
    } as never);
    await hydrateSessionCardStates('sess-press');

    expect(getCardOverrides('sess-press', 'c-1')).toEqual({ qty: 3 });
    expect(getPressedButton('sess-press', 'c-1')).toBe('Approved');
  });

  it('preserves pressed state set while hydrateSessionCardStates GET is in flight while merging server overrides', async () => {
    let resolveGet!: (val: unknown) => void;
    vi.spyOn(api, 'get').mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveGet = resolve;
        }) as never,
    );

    const hydratePromise = hydrateSessionCardStates('sess-press-get');

    // Button pressed while hydration GET is in flight
    setPressedButton('sess-press-get', 'c-1', 'Confirmed');
    expect(getPressedButton('sess-press-get', 'c-1')).toBe('Confirmed');

    // GET resolves with server overrides
    resolveGet({ data: { states: { 'c-1': { qty: 4, tab: 'details' } } } });
    await hydratePromise;

    expect(getCardOverrides('sess-press-get', 'c-1')).toEqual({ qty: 4, tab: 'details' });
    expect(getPressedButton('sess-press-get', 'c-1')).toBe('Confirmed');
  });
});
