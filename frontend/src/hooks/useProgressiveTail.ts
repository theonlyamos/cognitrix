import { useEffect, useRef, useState } from 'react';

/** How many of the newest items are shown at once when a long list opens. */
export const FIRST_ITEMS = 30;
/** How many older items are added per step after that. */
export const STEP_ITEMS = 20;

const begin = (length: number) => Math.max(0, length - FIRST_ITEMS);

type Idle = { requestIdleCallback?: (run: () => void, options?: { timeout: number }) => number; cancelIdleCallback?: (id: number) => void };

/** Run soon, when the page has a free moment (or shortly anyway). Returns how to cancel. */
function whenFree(run: () => void): () => void {
  const w = window as unknown as Idle;
  if (typeof w.requestIdleCallback === 'function') {
    const id = w.requestIdleCallback(run, { timeout: 120 });
    return () => w.cancelIdleCallback?.(id);
  }
  const id = window.setTimeout(run, 16);
  return () => window.clearTimeout(id);
}

/**
 * Open a long list from its end: the index to render from.
 *
 * A chat with hundreds of messages used to build every message (markdown,
 * code colouring) before showing anything, which froze the page for about a
 * second. With this the newest FIRST_ITEMS show at once and the older ones
 * are added above them, a step at a time, in the moments the page is free.
 * A second or so later the whole list is there, so searching the page and
 * scrolling up work as before.
 *
 * `resetKey` names the list (the chat's id). The list starts from its end
 * again when the key changes or when it goes from empty to filled; a list
 * that only grows or reloads (a reply arriving, a turn ending) keeps what it
 * already shows.
 *
 * `beforeStep` runs just before older items are added, for a caller that
 * keeps the reader's place while the list grows above them.
 */
export function useProgressiveTail(length: number, resetKey: unknown, beforeStep?: () => void): number {
  const [state, setState] = useState(() => ({ key: resetKey, length, start: begin(length) }));
  let current = state;
  if (state.key !== resetKey || (state.length === 0 && length > 0)) {
    current = { key: resetKey, length, start: begin(length) };
  } else if (state.length !== length) {
    current = { key: resetKey, length, start: Math.min(state.start, begin(length)) };
  }
  // Adjusting state while rendering: React renders again straight away with
  // it, before anything is shown, so the long list is never built whole.
  if (current !== state) setState(current);

  const { start } = current;
  const beforeStepRef = useRef(beforeStep);
  beforeStepRef.current = beforeStep;
  useEffect(() => {
    if (start === 0) return;
    return whenFree(() => {
      beforeStepRef.current?.();
      setState((s) => (s.key === resetKey && s.start > 0 ? { ...s, start: Math.max(0, s.start - STEP_ITEMS) } : s));
    });
  }, [start, resetKey]);

  return start;
}
