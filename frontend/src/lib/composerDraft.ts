import { useSyncExternalStore } from 'react';

/**
 * The text in the chat page's message box, kept outside the page's state.
 *
 * The chat page is one very large component: when the box's text was its
 * state, every key press re-drew the whole page (transcript, side panel,
 * pickers), which made typing lag in long chats. Now only the box itself
 * re-draws on a key press; the page re-draws only when the box goes from
 * empty to not empty (the Send/Stop/mic buttons change) or back.
 */
export interface DraftStore {
  get: () => string;
  set: (next: string | ((current: string) => string)) => void;
  subscribe: (listener: () => void) => () => void;
}

export function createDraftStore(initial = ''): DraftStore {
  let value = initial;
  const listeners = new Set<() => void>();
  return {
    get: () => value,
    set: (next) => {
      const resolved = typeof next === 'function' ? next(value) : next;
      if (resolved === value) return;
      value = resolved;
      listeners.forEach((fn) => fn());
    },
    subscribe: (listener) => {
      listeners.add(listener);
      return () => { listeners.delete(listener); };
    },
  };
}

/** The whole text: for the box itself. */
export function useDraftText(store: DraftStore): string {
  return useSyncExternalStore(store.subscribe, store.get, store.get);
}

/** Whether there is anything but spaces: for the page around the box. */
export function useDraftHasText(store: DraftStore): boolean {
  const hasText = () => store.get().trim() !== '';
  return useSyncExternalStore(store.subscribe, hasText, hasText);
}
