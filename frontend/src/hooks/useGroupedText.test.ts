import { act, renderHook } from '@testing-library/react';
import { StrictMode, createElement, useLayoutEffect, type ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { STREAM_FLUSH_MS, useGroupedText } from './useGroupedText';

describe('useGroupedText', () => {
  beforeEach(() => { vi.useFakeTimers(); vi.setSystemTime(new Date('2026-12-15T12:00:00Z')); });
  afterEach(() => { vi.useRealTimers(); });

  const open = () => {
    const apply = vi.fn();
    const hook = renderHook(() => useGroupedText(apply));
    return { apply, hook };
  };

  it('puts the first words on the page at once', () => {
    const { apply, hook } = open();
    act(() => hook.result.current.add('Hello'));
    expect(apply).toHaveBeenCalledTimes(1);
    expect(apply).toHaveBeenCalledWith('Hello');
  });

  it('groups words that follow quickly and applies them once the wait is over', () => {
    const { apply, hook } = open();
    act(() => hook.result.current.add('A'));
    act(() => { hook.result.current.add('B'); hook.result.current.add('C'); });
    expect(apply).toHaveBeenCalledTimes(1);
    act(() => { vi.advanceTimersByTime(STREAM_FLUSH_MS - 1); });
    expect(apply).toHaveBeenCalledTimes(1);
    act(() => { vi.advanceTimersByTime(1); });
    expect(apply).toHaveBeenCalledTimes(2);
    expect(apply).toHaveBeenLastCalledWith('BC');
  });

  it('flush() applies what is waiting now, and only once', () => {
    const { apply, hook } = open();
    act(() => { hook.result.current.add('A'); hook.result.current.add('B'); });
    act(() => hook.result.current.flush());
    expect(apply).toHaveBeenLastCalledWith('B');
    act(() => { vi.advanceTimersByTime(STREAM_FLUSH_MS * 2); });
    expect(apply).toHaveBeenCalledTimes(2);
    act(() => hook.result.current.flush());
    expect(apply).toHaveBeenCalledTimes(2);
  });

  it('clear() drops what is waiting without applying it, and later words still flow', () => {
    const { apply, hook } = open();
    act(() => { hook.result.current.add('A'); hook.result.current.add('stale'); });
    act(() => hook.result.current.clear());
    act(() => { vi.advanceTimersByTime(STREAM_FLUSH_MS * 2); });
    expect(apply).toHaveBeenCalledTimes(1);
    expect(apply).not.toHaveBeenCalledWith('stale');
    act(() => hook.result.current.add('fresh'));
    expect(apply).toHaveBeenLastCalledWith('fresh');
  });

  it('ignores empty text', () => {
    const { apply, hook } = open();
    act(() => hook.result.current.add(''));
    expect(apply).not.toHaveBeenCalled();
    act(() => hook.result.current.add('A'));
    act(() => hook.result.current.add(''));
    act(() => { vi.advanceTimersByTime(STREAM_FLUSH_MS * 2); });
    expect(apply).toHaveBeenCalledTimes(1);
  });

  it('keeps working after StrictMode unmounts and mounts it again with a timer pending', () => {
    const apply = vi.fn();
    const wrapper = ({ children }: { children: ReactNode }) => createElement(StrictMode, null, children);
    // Words arrive while mounting, so a timer is pending when StrictMode
    // tears the effects down and runs them again.
    const hook = renderHook(() => {
      const words = useGroupedText(apply);
      const { add } = words;
      useLayoutEffect(() => { add('A'); add('B'); }, [add]);
      return words;
    }, { wrapper });
    apply.mockClear();
    act(() => { vi.advanceTimersByTime(STREAM_FLUSH_MS * 2); });
    act(() => hook.result.current.add('later'));
    act(() => { vi.advanceTimersByTime(STREAM_FLUSH_MS * 2); });
    expect(apply.mock.calls.map(([text]) => text).join('')).toContain('later');
  });

  it('drops waiting words on unmount', () => {
    const { apply, hook } = open();
    act(() => { hook.result.current.add('A'); hook.result.current.add('B'); });
    hook.unmount();
    act(() => { vi.advanceTimersByTime(STREAM_FLUSH_MS * 2); });
    expect(apply).toHaveBeenCalledTimes(1);
  });
});
