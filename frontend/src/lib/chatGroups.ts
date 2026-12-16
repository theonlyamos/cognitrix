/** Sorting the chat list into pinned, active, agent/team sections, snoozed,
 * settled, and archived groups. Kept apart from the page so it can be tested alone. */

export interface GroupableChat {
  id: string;
  kind?: 'agent' | 'team';
  agent_id?: string | null;
  team_id?: string | null;
  updated_at?: string | null;
  pinned?: boolean;
  archived?: boolean;
  snoozed_until?: string | null;
  settled?: boolean;
  settled_at?: string | null;
  running?: boolean;
}

export interface ChatGroup<T extends GroupableChat> {
  /** 'agent:<id>' or 'team:<id>'; also the key used to remember open/closed. */
  key: string;
  kind: 'agent' | 'team';
  id: string;
  chats: T[];
  /** Newest change of any chat in the group, pinned and archived included. */
  latest: string;
}

export interface GroupedChats<T extends GroupableChat> {
  pinned: T[];
  active: T[];
  groups: ChatGroup<T>[];
  snoozed: T[];
  settled: T[];
  archived: T[];
}

export const PINNED_KEY = 'pinned';
export const ACTIVE_KEY = 'active';
export const SNOOZED_KEY = 'snoozed';
export const SETTLED_KEY = 'settled';
export const ARCHIVED_KEY = 'archived';
/** Chats each section shows before "show more". */
export const GROUP_PREVIEW = 4;

export function groupKey(chat: GroupableChat): string {
  return chat.kind === 'team' ? `team:${chat.team_id || ''}` : `agent:${chat.agent_id || ''}`;
}

/** True when a thread has a snooze timestamp still in the future. */
export function isSnoozedChat(chat: Pick<GroupableChat, 'snoozed_until'>, nowMs = Date.now()): boolean {
  if (!chat.snoozed_until) return false;
  const wakeMs = Date.parse(chat.snoozed_until);
  return Number.isFinite(wakeMs) && wakeMs > nowMs;
}

/** Soonest future snooze wake-up timestamp (epoch ms) among active snoozed chats, or null. */
export function nextSnoozeWakeMs(
  chats: readonly Pick<GroupableChat, 'snoozed_until' | 'archived' | 'settled'>[],
  nowMs = Date.now(),
): number | null {
  let soonest: number | null = null;
  for (const chat of chats) {
    if (chat.archived || chat.settled || !chat.snoozed_until) continue;
    const wakeMs = Date.parse(chat.snoozed_until);
    if (!Number.isFinite(wakeMs) || wakeMs <= nowMs) continue;
    if (soonest === null || wakeMs < soonest) soonest = wakeMs;
  }
  return soonest;
}

/** Compact local label for a snooze wake-up time (e.g. "3:30 PM", "Thu 9:00 AM", "Dec 24"). */
export function formatSnoozeUntil(iso: string, nowMs = Date.now(), locale?: string): string {
  const wakeMs = Date.parse(iso);
  if (!Number.isFinite(wakeMs)) return '';
  const wake = new Date(wakeMs);
  const now = new Date(nowMs);
  const sameDay =
    wake.getFullYear() === now.getFullYear()
    && wake.getMonth() === now.getMonth()
    && wake.getDate() === now.getDate();
  if (sameDay) {
    return new Intl.DateTimeFormat(locale, { hour: 'numeric', minute: '2-digit' }).format(wake);
  }
  const diffDays = (wakeMs - nowMs) / 86_400_000;
  if (diffDays > 0 && diffDays < 6) {
    return new Intl.DateTimeFormat(locale, { weekday: 'short', hour: 'numeric', minute: '2-digit' }).format(wake);
  }
  return new Intl.DateTimeFormat(locale, { month: 'short', day: 'numeric' }).format(wake);
}

const newest = (chats: GroupableChat[]) =>
  chats.reduce((best, c) => (String(c.updated_at || '') > best ? String(c.updated_at || '') : best), '');

/**
 * Split chats (already sorted newest first) into thread groups.
 *
 * Precedence: Archived > Settled > Snoozed (until future wake-up) > Pinned > Active.
 * Expired snoozes automatically resurface into Pinned (if pinned) or Active.
 * While searching (`searching: true`), every match goes to its own agent's or
 * team's section so results read by who you talked to.
 */
export function groupChats<T extends GroupableChat>(
  chats: T[],
  { searching = false, nowMs = Date.now() }: { searching?: boolean; nowMs?: number } = {},
): GroupedChats<T> {
  const pinned: T[] = [];
  const active: T[] = [];
  const snoozed: T[] = [];
  const settled: T[] = [];
  const archived: T[] = [];
  const byKey = new Map<string, T[]>();
  for (const chat of chats) {
    if (!searching && chat.archived) {
      archived.push(chat);
      continue;
    }
    if (!searching && chat.settled) {
      settled.push(chat);
      continue;
    }
    if (!searching && isSnoozedChat(chat, nowMs)) {
      snoozed.push(chat);
      continue;
    }
    if (!searching && chat.pinned) {
      pinned.push(chat);
      continue;
    }
    active.push(chat);
    const key = groupKey(chat);
    const list = byKey.get(key);
    if (list) list.push(chat);
    else byKey.set(key, [chat]);
  }
  // Snoozed threads read soonest-to-wake first.
  snoozed.sort((a, b) => Date.parse(a.snoozed_until || '') - Date.parse(b.snoozed_until || ''));
  // Settled threads read most-recently-settled first.
  settled.sort((a, b) =>
    String(b.settled_at || b.updated_at || '').localeCompare(String(a.settled_at || a.updated_at || '')));
  // A section is ordered by its newest chat, counting pinned ones too, so an
  // agent you just used stays near the top even if its latest chat is pinned.
  const all = new Map<string, T[]>();
  for (const chat of chats) {
    const key = groupKey(chat);
    all.set(key, [...(all.get(key) || []), chat]);
  }
  const groups = [...byKey.entries()].map(([key, list]) => {
    const first = list[0];
    return {
      key,
      kind: first.kind === 'team' ? 'team' as const : 'agent' as const,
      id: String((first.kind === 'team' ? first.team_id : first.agent_id) || ''),
      chats: list,
      latest: newest(all.get(key) || list),
    };
  });
  groups.sort((a, b) => b.latest.localeCompare(a.latest));
  return { pinned, active, groups, snoozed, settled, archived };
}

const STORE = 'chatList.closedSections';

/** Which sections are closed. The archive starts closed; others start open. */
export function loadClosedSections(): Set<string> {
  try {
    const raw = localStorage.getItem(STORE);
    if (raw) {
      const value = JSON.parse(raw);
      if (Array.isArray(value)) return new Set(value.filter((v) => typeof v === 'string'));
    }
  } catch {
    // Storage blocked or bad JSON: fall back to the defaults.
  }
  return new Set([ARCHIVED_KEY]);
}

export function saveClosedSections(closed: Set<string>) {
  try {
    localStorage.setItem(STORE, JSON.stringify([...closed]));
  } catch {
    // Not remembered this time; nothing else depends on it.
  }
}

const WIDTH_STORE = 'chatList.width';
export const PANEL_MIN = 240;
export const PANEL_MAX = 520;
export const PANEL_DEFAULT = 280;

export const clampPanelWidth = (width: number) =>
  Math.round(Math.min(PANEL_MAX, Math.max(PANEL_MIN, width)));

export function loadPanelWidth(): number {
  try {
    const value = Number(localStorage.getItem(WIDTH_STORE));
    if (Number.isFinite(value) && value > 0) return clampPanelWidth(value);
  } catch {
    // ignore
  }
  return PANEL_DEFAULT;
}

export function savePanelWidth(width: number) {
  try {
    localStorage.setItem(WIDTH_STORE, String(clampPanelWidth(width)));
  } catch {
    // ignore
  }
}

const MINI_STORE = 'chatList.mini';
/** Width of the minimized list: a rail of agent and team thumbnails. */
export const RAIL_WIDTH = 64;
/** Dragging the list this far below its smallest width minimizes it. */
export const MINI_SNAP = 70;

/** Whether the chat list is minimized to thumbnails. */
export function loadListMini(): boolean {
  try {
    return localStorage.getItem(MINI_STORE) === '1';
  } catch {
    return false;
  }
}

export function saveListMini(mini: boolean) {
  try {
    localStorage.setItem(MINI_STORE, mini ? '1' : '0');
  } catch {
    // ignore
  }
}
