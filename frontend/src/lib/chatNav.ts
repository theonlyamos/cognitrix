import { useSyncExternalStore } from 'react';
import { noteServerChange } from '@/lib/serverChanges';

/**
 * What the chat page tells the app sidebar (and back), without one owning the
 * other: the sidebar lists every chat on every page, the chat page owns the
 * chat on screen.
 *
 * - The chat page publishes which chat is open and which are running.
 * - The sidebar changes chats (rename, pin, archive, delete) and says so with
 *   CHATS_EDITED, so the chat page re-reads its list.
 * - The chat page says its list moved on (a turn ended, a chat was made) with
 *   CHATS_STALE, so the sidebar re-reads its list.
 * Two event names, one per direction, so neither re-read starts the other.
 */
export interface ChatNavState {
  /** The chat open on the chat page, or null for a new chat or another page. */
  activeChatId: string | null;
  /** Chats with a turn still running that the chat page knows about. */
  runningIds: readonly string[];
}

export const CHATS_EDITED = 'cognitrix:chats-edited';
export const CHATS_STALE = 'cognitrix:chats-stale';

export interface ChatsEditedDetail {
  /** A chat that was deleted, so the chat page can leave it. */
  deletedId?: string;
}

let state: ChatNavState = { activeChatId: null, runningIds: [] };
const listeners = new Set<() => void>();

export function setChatNav(next: Partial<ChatNavState>) {
  const merged = { ...state, ...next };
  if (merged.activeChatId === state.activeChatId && sameIds(merged.runningIds, state.runningIds)) return;
  state = merged;
  listeners.forEach((fn) => fn());
}

const sameIds = (a: readonly string[], b: readonly string[]) =>
  a.length === b.length && a.every((id, i) => id === b[i]);

const subscribe = (fn: () => void) => {
  listeners.add(fn);
  return () => { listeners.delete(fn); };
};

export function useChatNav(): ChatNavState {
  return useSyncExternalStore(subscribe, () => state, () => state);
}

// Both also end any shared read of the chat list (lib/sharedGet.ts) first,
// so a part that re-reads on the event gets the current list.
export function chatsEdited(detail: ChatsEditedDetail = {}) {
  noteServerChange();
  window.dispatchEvent(new CustomEvent<ChatsEditedDetail>(CHATS_EDITED, { detail }));
}

export function chatsStale() {
  noteServerChange();
  window.dispatchEvent(new Event(CHATS_STALE));
}

/** True when a query string (e.g. `location.search`) is a pop-out thread window. */
export function isPopoutSearch(search: string | URLSearchParams): boolean {
  const params = typeof search === 'string' ? new URLSearchParams(search) : search;
  return params.get('popout') === '1';
}

/** Preserve `popout=1` on an in-app href when navigating inside a pop-out window. */
export function withPopout(href: string, popout: boolean): string {
  if (!popout) return href;
  const hashIdx = href.indexOf('#');
  const withoutHash = hashIdx >= 0 ? href.slice(0, hashIdx) : href;
  const hash = hashIdx >= 0 ? href.slice(hashIdx) : '';
  const queryIdx = withoutHash.indexOf('?');
  const path = queryIdx >= 0 ? withoutHash.slice(0, queryIdx) : withoutHash;
  const params = new URLSearchParams(queryIdx >= 0 ? withoutHash.slice(queryIdx + 1) : '');
  params.set('popout', '1');
  return `${path}?${params.toString()}${hash}`;
}

/** Where a chat lives: the chat screen, for one agent or for a team. */
export function chatHref(
  chat: { id: string; kind?: 'agent' | 'team'; team_id?: string | null },
  opts?: { popout?: boolean },
) {
  const base = chat.kind === 'team'
    ? `/home?team=${encodeURIComponent(chat.team_id || '')}&chat=${encodeURIComponent(chat.id)}`
    : `/home?chat=${encodeURIComponent(chat.id)}`;
  return withPopout(base, !!opts?.popout);
}

/** Extract `?chat=<id>` from a chat route href (e.g. `/home?chat=…` or `/home?team=…&chat=…`). */
export function chatIdFromHref(href?: string | null): string | null {
  if (!href) return null;
  const hashIdx = href.indexOf('#');
  const clean = hashIdx >= 0 ? href.slice(0, hashIdx) : href;
  const qIdx = clean.indexOf('?');
  if (qIdx < 0) return null;
  const pathname = clean.slice(0, qIdx);
  if (pathname && pathname !== '/home') return null;
  return new URLSearchParams(clean.slice(qIdx + 1)).get('chat') || null;
}

/** A new chat: with no target, with the last agent; else with that agent or team. */
export function newChatHref(target?: { kind: 'agent' | 'team'; id: string }, opts?: { popout?: boolean }) {
  const base = !target
    ? '/home?new=1'
    : target.kind === 'team'
      ? `/home?team=${encodeURIComponent(target.id)}`
      : `/home?new=${encodeURIComponent(`agent:${target.id}`)}`;
  return withPopout(base, !!opts?.popout);
}
