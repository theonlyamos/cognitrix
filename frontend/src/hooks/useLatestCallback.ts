import { useCallback, useLayoutEffect, useRef } from 'react';

/**
 * A function that never changes identity but always runs the newest version
 * of `fn`. For handlers passed to memoized rows (the chat transcript), so a
 * re-render of the page doesn't re-draw every row. Call it from events, not
 * while rendering.
 */
// eslint-disable-next-line @typescript-eslint/no-explicit-any
export function useLatestCallback<T extends (...args: any[]) => any>(fn: T): T {
  const ref = useRef(fn);
  useLayoutEffect(() => { ref.current = fn; });
  return useCallback(((...args) => ref.current(...args)) as T, []);
}
