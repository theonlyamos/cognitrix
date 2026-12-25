/** Sorting the chat list into pinned, active, agent/team sections, snoozed,
 * settled, and archived groups. Kept apart from the page so it can be tested alone. */
import { tr } from '@/lib/i18n';

/** Where a chat's last turn ran (Session.ran_on); null for chats from before it was recorded. */
export interface ChatRanOn {
  kind: 'server' | 'sandbox' | 'paired' | 'device';
  id?: string | null;
  name?: string | null;
  at?: string | null;
  /** A group device's OS as Python reports it ('Windows', 'Darwin', 'Linux'). */
  platform?: string | null;
  /** A group device's role; 'server' ones show as this server. */
  role?: 'server' | 'desktop' | null;
  /** A group device's shape, guessed from its battery: picks its icon. */
  form?: 'laptop' | 'desktop' | 'unknown' | null;
}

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
  ran_on?: ChatRanOn | null;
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

const SUB_MS_RE = /\.(\d+)/;

/** Sub-millisecond digits (4..9 after '.') normalized to 6 digits for tie-breaking. */
function subMsFraction(value?: string | null): number {
  if (!value) return 0;
  const match = SUB_MS_RE.exec(value);
  if (!match || match[1].length <= 3) return 0;
  return Number(match[1].slice(3, 9).padEnd(6, '0')) || 0;
}

/**
 * Parse a chat timestamp string into epoch milliseconds.
 * Safely handles naive ISO (`YYYY-MM-DDTHH:MM:SS`, treated as UTC), space-separated
 * SQLite strings (`YYYY-MM-DD HH:MM:SS`, treated as UTC), UTC `Z`, and explicit
 * numeric offsets (`+02:00` or `+0200`).
 * Returns 0 for missing or unparseable values.
 */
export function chatTimestampMs(value?: string | null): number {
  if (!value) return 0;
  const trimmed = value.trim();
  if (!trimmed) return 0;
  let normalized = trimmed.replace(/^(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})/, '$1T$2');
  normalized = normalized.replace(/([+-]\d{2})(\d{2})$/, '$1:$2');
  if (/^\d{4}-\d{2}-\d{2}T/.test(normalized) && !/([Zz]|[+-]\d{2}:\d{2})$/.test(normalized)) {
    normalized += 'Z';
  }
  const ms = Date.parse(normalized);
  return Number.isFinite(ms) ? ms : 0;
}

/** Descending instant comparator (newest first), with sub-millisecond tie-breaking. */
export function compareChatTimeDesc(a?: string | null, b?: string | null): number {
  const diff = chatTimestampMs(b) - chatTimestampMs(a);
  if (diff !== 0) return diff;
  return subMsFraction(b) - subMsFraction(a);
}

export type TimeBucket = 'today' | 'yesterday' | 'earlier';

/** Group a chat timestamp into local calendar day buckets: Today, Yesterday, Earlier. */
export function chatTimeBucket(value?: string | null, nowMs = Date.now()): TimeBucket {
  const ms = chatTimestampMs(value);
  if (ms <= 0) return 'earlier';
  const now = new Date(nowMs);
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  if (ms >= startOfToday) return 'today';
  const startOfYesterday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1).getTime();
  if (ms >= startOfYesterday) return 'yesterday';
  return 'earlier';
}

/** True when a thread has a snooze timestamp still in the future. */
export function isSnoozedChat(chat: Pick<GroupableChat, 'snoozed_until'>, nowMs = Date.now()): boolean {
  if (!chat.snoozed_until) return false;
  const wakeMs = chatTimestampMs(chat.snoozed_until);
  return wakeMs > nowMs;
}

/** Soonest future snooze wake-up timestamp (epoch ms) among active snoozed chats, or null. */
export function nextSnoozeWakeMs(
  chats: readonly Pick<GroupableChat, 'snoozed_until' | 'archived' | 'settled'>[],
  nowMs = Date.now(),
): number | null {
  let soonest: number | null = null;
  for (const chat of chats) {
    if (chat.archived || chat.settled || !chat.snoozed_until) continue;
    const wakeMs = chatTimestampMs(chat.snoozed_until);
    if (wakeMs <= nowMs) continue;
    if (soonest === null || wakeMs < soonest) soonest = wakeMs;
  }
  return soonest;
}

/** Compact local label for a snooze wake-up time (e.g. "3:30 PM", "Thu 9:00 AM", "Dec 24"). */
export function formatSnoozeUntil(iso: string, nowMs = Date.now(), locale?: string): string {
  const wakeMs = chatTimestampMs(iso);
  if (wakeMs <= 0) return '';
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
  chats.reduce((best, c) => {
    const ts = c.updated_at || '';
    if (!ts) return best;
    if (!best) return ts;
    return compareChatTimeDesc(best, ts) > 0 ? ts : best;
  }, '');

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
  snoozed.sort((a, b) => chatTimestampMs(a.snoozed_until) - chatTimestampMs(b.snoozed_until));
  // Settled threads read most-recently-settled first.
  settled.sort((a, b) =>
    compareChatTimeDesc(a.settled_at || a.updated_at, b.settled_at || b.updated_at));
  // A section is ordered by its newest active or pinned chat, so archiving,
  // settling or snoozing an old chat never jumps an agent section to the top,
  // while an agent you just used stays near the top even if its latest chat is pinned.
  const visible = new Map<string, T[]>();
  for (const chat of [...pinned, ...active]) {
    const key = groupKey(chat);
    const list = visible.get(key);
    if (list) list.push(chat);
    else visible.set(key, [chat]);
  }
  const groups = [...byKey.entries()].map(([key, list]) => {
    const first = list[0];
    return {
      key,
      kind: first.kind === 'team' ? 'team' as const : 'agent' as const,
      id: String((first.kind === 'team' ? first.team_id : first.agent_id) || ''),
      chats: list,
      latest: newest(visible.get(key) || list),
    };
  });
  groups.sort((a, b) => compareChatTimeDesc(a.latest, b.latest));
  return { pinned, active, groups, snoozed, settled, archived };
}

// ── By device ──

export type DeviceKind = ChatRanOn['kind'] | 'older';

export interface DeviceGroup<T extends GroupableChat> {
  /** 'device:server', 'device:sandbox', 'device:paired:<id>', 'device:device:<id>' or 'device:older'. */
  key: string;
  kind: DeviceKind;
  id: string;
  name: string;
  /** The newest chat's record of the device's shape and OS, for its icon and tooltip. */
  form?: ChatRanOn['form'];
  platform?: string | null;
  chats: T[];
  latest: string;
}

export interface GroupedByDevice<T extends GroupableChat> extends Omit<GroupedChats<T>, 'groups'> {
  groups: DeviceGroup<T>[];
}

/** Chats with no recorded device: a collapsed "Older chats" section. */
export const OLDER_DEVICE_KEY = 'device:older';
const DEVICE_KINDS: readonly ChatRanOn['kind'][] = ['server', 'sandbox', 'paired', 'device'];
/** Section order: this server, paired PCs, other devices, Sandbox, then Older chats. */
const DEVICE_ORDER: Record<DeviceKind, number> = { server: 0, paired: 1, device: 2, sandbox: 3, older: 4 };

/** A chat's recorded device, or null when it has none (or one this app doesn't know). */
export function chatDevice(chat: Pick<GroupableChat, 'ran_on'>): ChatRanOn | null {
  const ran = chat.ran_on;
  return ran && DEVICE_KINDS.includes(ran.kind) ? ran : null;
}

export function deviceKey(chat: Pick<GroupableChat, 'ran_on'>): string {
  const ran = chatDevice(chat);
  if (!ran) return OLDER_DEVICE_KEY;
  if (ran.kind === 'server' || ran.kind === 'sandbox') return `device:${ran.kind}`;
  return `device:${ran.kind}:${ran.id || ran.name || ''}`;
}

/** What to call a device: its own name for a PC or group device, else the kind's name. */
export function deviceLabel(ran: ChatRanOn | null | undefined): string {
  if (!ran || !DEVICE_KINDS.includes(ran.kind)) return tr('ui.chatDevices.olderChats');
  if (ran.kind === 'server') return tr('ui.chatDevices.thisServer');
  if (ran.kind === 'sandbox') return tr('ui.chatDevices.sandbox');
  if (ran.name) return ran.name;
  return ran.kind === 'paired' ? tr('ui.chatDevices.pairedComputer') : tr('ui.chatDevices.anotherDevice');
}

export type DeviceIconName = 'server' | 'laptop' | 'monitor' | 'cloud' | 'history';

/** A device's icon: the server, a laptop, a monitor (a desktop, a paired PC
 * or a device whose shape isn't known), the sandbox's cloud, or not recorded. */
export function deviceIconName(kind: DeviceKind, form?: string | null): DeviceIconName {
  if (kind === 'server') return 'server';
  if (kind === 'sandbox') return 'cloud';
  if (kind === 'older') return 'history';
  return kind === 'device' && form === 'laptop' ? 'laptop' : 'monitor';
}

/** The OS name to show for a recorded platform, or '' when it isn't one of the three. */
export function platformName(platform?: string | null): string {
  const p = (platform || '').toLowerCase();
  if (p === 'windows' || p.startsWith('win')) return 'Windows';
  if (p === 'darwin' || p === 'macos' || p === 'mac') return 'macOS';
  if (p === 'linux') return 'Linux';
  return '';
}

/** A device's name with its OS after it, when known: for tooltips and screen readers only. */
export function deviceNameWithOs(name: string, platform?: string | null): string {
  const os = platformName(platform);
  return os ? tr('ui.chatDevices.nameOs', { name, os }) : name;
}

/** Short chip code for off-server runs (`SBX` / `PC`); empty for server or older. */
export function deviceChipCode(kind: DeviceKind): string {
  if (kind === 'sandbox') return 'SBX';
  if (kind === 'paired' || kind === 'device') return 'PC';
  return '';
}

/**
 * Like groupChats, but the sections are the devices chats last ran on.
 * Pinned, snoozed, settled and archived chats are split off exactly as there.
 */
export function groupChatsByDevice<T extends GroupableChat>(
  chats: T[],
  opts: { searching?: boolean; nowMs?: number } = {},
): GroupedByDevice<T> {
  const { pinned, active, snoozed, settled, archived } = groupChats(chats, opts);
  const byKey = new Map<string, T[]>();
  for (const chat of active) {
    const key = deviceKey(chat);
    const list = byKey.get(key);
    if (list) list.push(chat);
    else byKey.set(key, [chat]);
  }
  const visible = new Map<string, T[]>();
  for (const chat of [...pinned, ...active]) {
    const key = deviceKey(chat);
    const list = visible.get(key);
    if (list) list.push(chat);
    else visible.set(key, [chat]);
  }
  const groups = [...byKey.entries()].map(([key, list]) => {
    // The newest chat names the device: a PC renamed since keeps one section.
    const ran = chatDevice(list[0]);
    const kind: DeviceKind = ran ? ran.kind : 'older';
    return {
      key,
      kind,
      id: ran ? String(ran.id || '') : '',
      name: deviceLabel(ran),
      form: ran?.form ?? null,
      platform: ran?.platform ?? null,
      chats: list,
      latest: newest(visible.get(key) || list),
    };
  });
  groups.sort((a, b) => DEVICE_ORDER[a.kind] - DEVICE_ORDER[b.kind] || compareChatTimeDesc(a.latest, b.latest));
  return { pinned, active, groups, snoozed, settled, archived };
}

/** Sections that start closed; for them, being in the saved set means opened. */
const CLOSED_BY_DEFAULT = new Set([OLDER_DEVICE_KEY]);

/** Whether a section is open, given the saved set of toggled sections. */
export function isSectionOpen(closed: Set<string>, key: string): boolean {
  return CLOSED_BY_DEFAULT.has(key) ? closed.has(key) : !closed.has(key);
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
