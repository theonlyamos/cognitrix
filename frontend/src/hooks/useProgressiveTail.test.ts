import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { FIRST_ITEMS, STEP_ITEMS, useProgressiveTail } from './useProgressiveTail';

describe('useProgressiveTail', () => {
  beforeEach(() => { vi.useFakeTimers(); });
  afterEach(() => { vi.useRealTimers(); });

  const step = () => act(() => { vi.advanceTimersByTime(20); });

  it('shows a short list whole, at once', () => {
    const { result } = renderHook(() => useProgressiveTail(FIRST_ITEMS, 'chat'));
    expect(result.current).toBe(0);
  });

  it('opens a long list from its end and adds the rest a step at a time', () => {
    const before = vi.fn();
    const { result } = renderHook(() => useProgressiveTail(100, 'chat', before));
    expect(result.current).toBe(100 - FIRST_ITEMS);
    step();
    expect(result.current).toBe(100 - FIRST_ITEMS - STEP_ITEMS);
    expect(before).toHaveBeenCalledTimes(1);
    for (let i = 0; i < 10; i++) step();
    expect(result.current).toBe(0);
    const calls = before.mock.calls.length;
    step();
    expect(before).toHaveBeenCalledTimes(calls); // nothing left to add
  });

  it('starts from the end again for another list, and when an empty one fills', () => {
    const { result, rerender } = renderHook(({ n, key }) => useProgressiveTail(n, key), { initialProps: { n: 100, key: 'a' } });
    for (let i = 0; i < 10; i++) step();
    expect(result.current).toBe(0);
    rerender({ n: 200, key: 'b' });
    expect(result.current).toBe(200 - FIRST_ITEMS);
    rerender({ n: 0, key: 'b' });
    rerender({ n: 80, key: 'b' });
    expect(result.current).toBe(80 - FIRST_ITEMS);
  });

  it('keeps what is shown when the same list grows or reloads', () => {
    const { result, rerender } = renderHook(({ n }) => useProgressiveTail(n, 'chat'), { initialProps: { n: 100 } });
    rerender({ n: 101 }); // a reply arrives while older messages are still being added
    expect(result.current).toBe(100 - FIRST_ITEMS);
    for (let i = 0; i < 10; i++) step();
    expect(result.current).toBe(0);
    rerender({ n: 140 }); // the chat reloads after a turn: nothing is taken away
    expect(result.current).toBe(0);
  });

  it('never points past the end when the list gets shorter', () => {
    const { result, rerender } = renderHook(({ n }) => useProgressiveTail(n, 'chat'), { initialProps: { n: 100 } });
    rerender({ n: 40 });
    expect(result.current).toBe(40 - FIRST_ITEMS);
  });
});
