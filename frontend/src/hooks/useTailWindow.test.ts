import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AHEAD_PX, FIRST_ITEMS, STEP_ITEMS, useTailWindow } from './useTailWindow';

type Watcher = { callback: IntersectionObserverCallback; options?: IntersectionObserverInit; target: Element | null; disconnected: boolean };

describe('useTailWindow', () => {
  let watchers: Watcher[] = [];
  const live = () => watchers.filter((w) => !w.disconnected);
  /** The top of the list comes near (or is near when a watcher starts). */
  const near = (isIntersecting = true) => act(() => {
    for (const w of live()) w.callback([{ isIntersecting } as IntersectionObserverEntry], {} as IntersectionObserver);
  });

  beforeEach(() => {
    watchers = [];
    vi.stubGlobal('IntersectionObserver', class {
      private self: Watcher;
      constructor(callback: IntersectionObserverCallback, options?: IntersectionObserverInit) {
        this.self = { callback, options, target: null, disconnected: false };
        watchers.push(this.self);
      }
      observe(target: Element) { this.self.target = target; }
      disconnect() { this.self.disconnected = true; }
    });
  });
  afterEach(() => { vi.unstubAllGlobals(); });

  const open = (n: number, options: Parameters<typeof useTailWindow>[2] = {}) => {
    const hook = renderHook(({ length, key }) => useTailWindow(length, key, options), { initialProps: { length: n, key: 'chat' as string } });
    act(() => hook.result.current.topRef(document.createElement('div')));
    return hook;
  };

  it('shows a short list whole, and watches nothing', () => {
    const { result } = open(FIRST_ITEMS);
    expect(result.current.start).toBe(0);
    expect(live()).toHaveLength(0);
  });

  it('opens a long list from its end and leaves the rest off the page', () => {
    const { result } = open(500);
    expect(result.current.start).toBe(500 - FIRST_ITEMS);
    near(false);
    expect(result.current.start).toBe(500 - FIRST_ITEMS);
  });

  it('adds older items when the reader gets near the top, a step at a time', () => {
    const before = vi.fn();
    const scroller = document.createElement('div');
    const { result } = open(100, { beforeStep: before, root: () => scroller });
    expect(live()).toHaveLength(1);
    expect(live()[0].options).toMatchObject({ root: scroller, rootMargin: `${AHEAD_PX}px 0px 0px 0px` });
    near();
    expect(result.current.start).toBe(100 - FIRST_ITEMS - STEP_ITEMS);
    expect(before).toHaveBeenCalledTimes(1);
    // The list grew: a new watcher looks at the new top.
    expect(live()).toHaveLength(1);
    near(); near(); near();
    expect(result.current.start).toBe(0);
    expect(live()).toHaveLength(0);
  });

  it('adds a step when asked to (a button)', () => {
    const { result } = open(100);
    act(() => result.current.showEarlier());
    expect(result.current.start).toBe(100 - FIRST_ITEMS - STEP_ITEMS);
  });

  it('goes back to the newest items when collapsed', () => {
    const { result } = open(100);
    near(); near();
    expect(result.current.start).toBe(100 - FIRST_ITEMS - 2 * STEP_ITEMS);
    act(() => result.current.collapse());
    expect(result.current.start).toBe(100 - FIRST_ITEMS);
  });

  it('starts from the end again for another list, and when an empty one fills', () => {
    const { result, rerender } = open(100);
    near(); near(); near();
    expect(result.current.start).toBe(0);
    rerender({ length: 200, key: 'other' });
    expect(result.current.start).toBe(200 - FIRST_ITEMS);
    rerender({ length: 0, key: 'other' });
    rerender({ length: 80, key: 'other' });
    expect(result.current.start).toBe(80 - FIRST_ITEMS);
  });

  it('keeps what is shown when the list grows or reloads', () => {
    const { result, rerender } = open(100);
    near();
    expect(result.current.start).toBe(40);
    rerender({ length: 103, key: 'chat' });
    expect(result.current.start).toBe(40);
    // A list that got shorter never starts past its own end.
    rerender({ length: 50, key: 'chat' });
    expect(result.current.start).toBe(20);
  });

  it('does not ask the caller to keep its place when there is nothing older', () => {
    const before = vi.fn();
    const { result } = open(FIRST_ITEMS, { beforeStep: before });
    act(() => result.current.showEarlier());
    expect(before).not.toHaveBeenCalled();
    expect(result.current.start).toBe(0);
  });

  it('treats a NaN key as the same list on every render', () => {
    const { result, rerender } = renderHook(({ length, key }) => useTailWindow(length, key), { initialProps: { length: 100, key: Number.NaN } });
    act(() => result.current.topRef(document.createElement('div')));
    act(() => result.current.showEarlier());
    expect(result.current.start).toBe(100 - FIRST_ITEMS - STEP_ITEMS);
    rerender({ length: 101, key: Number.NaN });
    expect(result.current.start).toBe(100 - FIRST_ITEMS - STEP_ITEMS);
  });

  describe('where the page cannot watch scrolling', () => {
    beforeEach(() => { vi.unstubAllGlobals(); vi.stubGlobal('IntersectionObserver', undefined); vi.useFakeTimers(); });
    afterEach(() => { vi.useRealTimers(); });

    it('adds the rest a step at a time in free moments', () => {
      const { result } = renderHook(() => useTailWindow(100, 'chat'));
      expect(result.current.start).toBe(100 - FIRST_ITEMS);
      // Nothing is added before the list's top is on the page.
      act(() => { vi.advanceTimersByTime(1000); });
      expect(result.current.start).toBe(100 - FIRST_ITEMS);
      act(() => result.current.topRef(document.createElement('div')));
      for (let i = 0; i < 10; i++) act(() => { vi.advanceTimersByTime(200); });
      expect(result.current.start).toBe(0);
    });
  });
});
