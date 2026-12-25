import { useSyncExternalStore } from 'react';
import { api, errorMessage } from '@/lib/api';
import { chatsEdited, chatsStale } from '@/lib/chatNav';
import { tr } from '@/lib/i18n';

/**
 * Marking a thread done and reopening it, from the chat header or a sidebar
 * row. The server keeps the name `settled` (POST …/settle and …/reopen); the
 * screen says "Done". After marking a thread done, a toast offers Undo for
 * TOAST_MS; it lives here so the header and the sidebar share one.
 */

/** A chat that can be marked done: a one-to-one chat or a team chat. */
export interface DoneTarget {
  id: string;
  kind?: 'agent' | 'team';
  team_id?: string | null;
  pinned?: boolean;
}

/**
 * Whether the open chat gets the header's Done button: a saved one-to-one
 * chat. Task and run chats, team (group) chats, Arena contenders' chats,
 * archived and incognito chats can't be marked done, so the button is hidden.
 * Task and run chats aren't in the chat list, so they arrive as undefined.
 */
export function canMarkDone(
  chat: { kind?: string; archived?: boolean; started_by?: unknown } | null | undefined,
  opts: { incognito?: boolean } = {},
): boolean {
  if (!chat || opts.incognito) return false;
  const arena = (chat.started_by as { arena_id?: unknown } | null | undefined)?.arena_id;
  return chat.kind === 'agent' && !chat.archived && !arena;
}

/** How long the "Marked as done · Undo" toast stays. */
export const TOAST_MS = 6_000;

export const threadEndpoint = (chat: DoneTarget, action: 'settle' | 'reopen' | 'pin') => (
  chat.kind === 'team'
    ? `/teams/${encodeURIComponent(chat.team_id || '')}/chats/${encodeURIComponent(chat.id)}/${action}`
    : `/sessions/${encodeURIComponent(chat.id)}/${action}`
);

export interface DoneToast {
  /** Bumped for every toast, so a new one restarts the timer. */
  seq: number;
  chat: DoneTarget;
  /** The chat was pinned: marking it done removed the pin. */
  unpinned: boolean;
  /** Set when the change failed (e.g. the chat started working). */
  error?: string;
}

let toast: DoneToast | null = null;
let seq = 0;
const listeners = new Set<() => void>();
const emit = () => listeners.forEach((fn) => fn());

function showToast(next: Omit<DoneToast, 'seq'>) {
  seq += 1;
  toast = { ...next, seq };
  emit();
}

export function dismissDoneToast(which?: number) {
  if (!toast || (which !== undefined && toast.seq !== which)) return;
  toast = null;
  emit();
}

const subscribe = (fn: () => void) => {
  listeners.add(fn);
  return () => { listeners.delete(fn); };
};

export function useDoneToast(): DoneToast | null {
  return useSyncExternalStore(subscribe, () => toast, () => toast);
}

/** Mark a chat done, then show "Marked as done · Undo". */
export async function markThreadDone(chat: DoneTarget): Promise<boolean> {
  try {
    await api.post(threadEndpoint(chat, 'settle'));
    showToast({ chat, unpinned: !!chat.pinned });
    return true;
  } catch (err) {
    showToast({ chat, unpinned: false, error: errorMessage(err, tr('ui.threadDone.couldNotMarkDone')) });
    return false;
  } finally {
    chatsEdited();
    chatsStale();
  }
}

/** Reopen a done chat (from Reopen, or Undo on the toast, which also puts
 * back a pin that marking it done removed). */
export async function reopenThread(chat: DoneTarget, opts: { repin?: boolean } = {}): Promise<boolean> {
  try {
    await api.post(threadEndpoint(chat, 'reopen'));
    if (opts.repin) await api.post(threadEndpoint(chat, 'pin'), { pinned: true });
    return true;
  } catch {
    // The list is re-read below and shows what was actually saved.
    return false;
  } finally {
    chatsEdited();
    chatsStale();
  }
}
