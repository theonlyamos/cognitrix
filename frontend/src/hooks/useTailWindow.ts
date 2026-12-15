import { useCallback, useEffect, useRef, useState } from 'react';

/** How many of the newest items a long list opens with. */
export const FIRST_ITEMS = 30;
/** How many older items are added each time the reader gets near the top. */
export const STEP_ITEMS = 30;
/** Older items are added once the reader is within this many pixels of the first one shown. */
export const AHEAD_PX = 1500;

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

const canWatch = () => typeof IntersectionObserver === 'function';

export interface TailWindow {
  /** The index to render from. */
  start: number;
  /** Add the next older step now (a "Show earlier messages" button). */
  showEarlier: () => void;
  /** Go back to only the newest items (the reader has returned to the end). */
  collapse: () => void;
  /** Put this on an element just above the first item shown: older items are added as it comes near. */
  topRef: (node: HTMLElement | null) => void;
}

/**
 * Keep only the end of a long list on the page, and add older items as the
 * reader scrolls up to them.
 *
 * A chat with hundreds of messages used to be built whole: every message
 * formatted and laid out, tens of thousands of page elements held in memory
 * and gone over on every redraw, although the reader only ever looks at the
 * last few. With this the newest FIRST_ITEMS are shown; when the reader
 * scrolls to within AHEAD_PX of the first of them (or presses a button the
 * caller puts there) the next STEP_ITEMS are added above, and so on.
 *
 * `resetKey` names the list (the chat's id). The list starts from its end
 * again when the key changes or when it goes from empty to filled; a list
 * that only grows or reloads (a reply arriving, a turn ending) keeps what it
 * already shows. `collapse()` drops back to the newest items.
 *
 * `beforeStep` runs just before older items are added, for a caller that
 * keeps the reader's place while the list grows above them. `root` is the
 * scrolling element the list sits in.
 *
 * Where the page cannot watch scrolling (no IntersectionObserver) the older
 * items are added a step at a time in the page's free moments, so the whole
 * list is there shortly after it opens.
 */
export function useTailWindow(
  length: number,
  resetKey: unknown,
  { beforeStep, root }: { beforeStep?: () => void; root?: () => HTMLElement | null } = {},
): TailWindow {
  const [state, setState] = useState(() => ({ key: resetKey, length, start: begin(length) }));
  let current = state;
  if (!Object.is(state.key, resetKey) || (state.length === 0 && length > 0)) {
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
  const rootRef = useRef(root);
  rootRef.current = root;
  const startRef = useRef(start);
  startRef.current = start;

  const showEarlier = useCallback(() => {
    // Nothing older to add: the caller has no place to keep.
    if (startRef.current === 0) return;
    beforeStepRef.current?.();
    setState((s) => (s.start > 0 ? { ...s, start: Math.max(0, s.start - STEP_ITEMS) } : s));
  }, []);

  const collapse = useCallback(() => {
    setState((s) => (s.start < begin(s.length) ? { ...s, start: begin(s.length) } : s));
  }, []);

  const [top, setTop] = useState<HTMLElement | null>(null);
  const topRef = useCallback((node: HTMLElement | null) => setTop(node), []);

  useEffect(() => {
    if (start === 0) return;
    // Nothing is shown above the list (yet): there is no top to come near.
    if (!top) return;
    if (!canWatch()) return whenFree(showEarlier);
    // A new watcher each time the list grows: it reports straight away
    // whether the (new) top is still near, so short items keep being added
    // until there is enough above the reader.
    const watcher = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) showEarlier();
    }, { root: rootRef.current?.() ?? null, rootMargin: `${AHEAD_PX}px 0px 0px 0px` });
    watcher.observe(top);
    return () => watcher.disconnect();
  }, [start, top, showEarlier, resetKey]);

  return { start, showEarlier, collapse, topRef };
}
