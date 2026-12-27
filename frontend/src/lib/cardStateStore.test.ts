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

    // Max 16 KB per card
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
});
