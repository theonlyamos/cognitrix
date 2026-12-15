/**
 * Terminals in the chat's drawer (backend: cognitrix/terminals,
 * /api/v1/terminals). A terminal runs where the chat works: this PC (desktop
 * app only), the sandbox, or a paired PC. Agents' background commands show
 * up as read-only "live" tabs.
 */
import { api } from '@/lib/api';
import { desktop, isDesktop } from '@/lib/desktop';
import type { WorkFolder } from '@/lib/folders';
import { websocketUrl } from '@/lib/sandbox';

export interface TerminalFolder {
  path: string;
  name: string;
}

export interface TerminalPlace {
  id: string;
  kind: 'this_pc' | 'sandbox';
  label: string;
  available: boolean;
  reason: string;
  folders: TerminalFolder[];
  platform?: string;
}

export interface TerminalPlaces {
  places: TerminalPlace[];
  default: string | null;
}

export interface TerminalInfo {
  id: string;
  chat: string | null;
  place: string;
  place_label: string;
  title: string;
  cwd: string;
  created: number;
  running: boolean;
  exit_code: number | null;
}

export interface AgentJob {
  key: string;
  title: string;
  agent: string;
  running: boolean;
  status: string;
  started: number;
  cwd: string;
  place: string;
}

export interface TerminalList {
  terminals: TerminalInfo[];
  jobs: AgentJob[];
}

/** A message on the terminal socket. */
export type TerminalFrame =
  | { t: 'hello'; d: string; terminal?: TerminalInfo; job?: string }
  | { t: 'out'; d: string }
  // This view fell behind: start over from everything shown so far.
  | { t: 'reset'; d: string }
  | { t: 'exit'; code: number | null }
  | { t: 'closed' };

/**
 * A new chat with no record yet, as its message box has it set: its
 * terminals are filed under `key` until the chat is saved (adoptDraft).
 */
export interface TerminalDraft {
  key: string;
  folders?: WorkFolder[] | null;
  computer?: string | null;
  run_in_sandbox?: boolean | null;
  project_id?: string | null;
}

/** A draft's key: only names it among the person's own terminals (the server checks whose they are). */
export function newDraftKey(): string {
  const bytes = new Uint8Array(9);
  try {
    crypto.getRandomValues(bytes);
  } catch {
    for (let i = 0; i < bytes.length; i += 1) bytes[i] = Math.floor(Math.random() * 256);
  }
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}

let appToken: Promise<string | null> | null = null;

/** In the desktop app: the header that shows a request comes from the app's own window. */
async function appHeaders(): Promise<Record<string, string>> {
  if (!isDesktop()) return {};
  appToken ??= desktop.terminalToken().catch(() => null);
  const token = await appToken;
  return token ? { 'X-Cognitrix-Desktop-Token': token } : {};
}

export async function loadPlaces(sessionId: string | null, agentId: string | null, draft?: TerminalDraft | null): Promise<TerminalPlaces> {
  const { data } = await api.get<TerminalPlaces>('/terminals/places', {
    params: {
      session_id: sessionId || undefined, agent_id: agentId || undefined,
      draft: !sessionId && draft ? JSON.stringify(draft) : undefined,
    },
    headers: await appHeaders(),
  });
  return data;
}

export async function listTerminals(sessionId: string | null, draftKey?: string | null): Promise<TerminalList> {
  const { data } = await api.get<TerminalList>('/terminals', {
    params: { session_id: sessionId || undefined, draft_key: !sessionId && draftKey ? draftKey : undefined },
    headers: await appHeaders(),
  });
  return data;
}

export async function openTerminal(body: {
  session_id: string | null; agent_id: string | null; draft?: TerminalDraft | null; place: string;
  folder?: string | null; cols: number; rows: number;
}): Promise<TerminalInfo> {
  const { data } = await api.post<TerminalInfo>('/terminals', { ...body, draft: body.session_id ? null : body.draft ?? null },
    { headers: await appHeaders() });
  return data;
}

/** A draft chat was saved: its terminals move to the chat. */
export async function adoptDraft(draftKey: string, sessionId: string): Promise<void> {
  await api.post('/terminals/adopt', { draft_key: draftKey, session_id: sessionId });
}

export async function closeTerminal(id: string): Promise<void> {
  await api.delete(`/terminals/${encodeURIComponent(id)}`, { headers: await appHeaders() });
}

/** The socket address for a terminal (a one-use ticket). */
export async function terminalSocket(id: string): Promise<string> {
  const { data } = await api.post<{ path: string }>(`/terminals/${encodeURIComponent(id)}/ticket`, undefined,
    { headers: await appHeaders() });
  return websocketUrl(data.path);
}

export async function jobSocket(sessionId: string, key: string): Promise<string> {
  const { data } = await api.post<{ path: string }>('/terminals/jobs/ticket', { session_id: sessionId, key });
  return websocketUrl(data.path);
}

export async function stopJob(sessionId: string, key: string): Promise<void> {
  await api.post('/terminals/jobs/stop', { session_id: sessionId, key });
}

/** The last part of a folder path, for a short tab or chip label. */
export function folderName(path: string): string {
  const parts = path.replace(/[\\/]+$/, '').split(/[\\/]/);
  return parts[parts.length - 1] || path;
}

/** Cmd+F or Ctrl+Shift+F opens terminal scrollback search (leaving plain Ctrl+F for shell readline). */
export function isTerminalFindShortcut(
  event: Pick<KeyboardEvent, 'key' | 'ctrlKey' | 'metaKey' | 'shiftKey' | 'altKey'>,
): boolean {
  return (
    !event.altKey &&
    event.key.toLowerCase() === 'f' &&
    ((event.metaKey && !event.ctrlKey) || (event.ctrlKey && event.shiftKey))
  );
}

const OPEN_KEY = 'cognitrix.terminal.open';
const HEIGHT_KEY = 'cognitrix.terminal.height';

/** Whether the drawer was open in a chat (per chat, this browser only). */
export function loadDrawerOpen(chat: string): boolean {
  try {
    const all = JSON.parse(localStorage.getItem(OPEN_KEY) || '{}') as Record<string, boolean>;
    return Boolean(all[chat]);
  } catch {
    return false;
  }
}

export function saveDrawerOpen(chat: string, open: boolean): void {
  try {
    const all = JSON.parse(localStorage.getItem(OPEN_KEY) || '{}') as Record<string, boolean>;
    if (open) all[chat] = true;
    else delete all[chat];
    const keys = Object.keys(all);
    // Keep the list short: the most recent 50 chats.
    for (const key of keys.slice(0, Math.max(0, keys.length - 50))) delete all[key];
    localStorage.setItem(OPEN_KEY, JSON.stringify(all));
  } catch {
    /* storage may be off */
  }
}

export function loadDrawerHeight(): number {
  try {
    const value = Number(localStorage.getItem(HEIGHT_KEY));
    return Number.isFinite(value) && value >= 140 ? value : 320;
  } catch {
    return 320;
  }
}

export function saveDrawerHeight(height: number): void {
  try {
    localStorage.setItem(HEIGHT_KEY, String(Math.round(height)));
  } catch {
    /* storage may be off */
  }
}

/** The terminal's colours from the app's theme tokens. */
export function terminalTheme(): Record<string, string> {
  const css = getComputedStyle(document.documentElement);
  const pick = (name: string, fallback: string) => css.getPropertyValue(name).trim() || fallback;
  const background = pick('--bg', '#0b0c0e');
  const foreground = pick('--fg', '#f4f4f2');
  const dark = luminance(background) < 0.5;
  return {
    background,
    foreground,
    cursor: foreground,
    cursorAccent: background,
    selectionBackground: dark ? 'rgba(198, 242, 78, 0.32)' : 'rgba(110, 150, 0, 0.28)',
    black: dark ? '#1c1f23' : '#16181a',
    red: dark ? '#ff7a6b' : '#c23528',
    green: dark ? '#9fdc5a' : '#3f7d20',
    yellow: dark ? '#ffcf7a' : '#a15c00',
    blue: dark ? '#7cc4ff' : '#1f6f8b',
    magenta: dark ? '#b48cff' : '#6b46c1',
    cyan: dark ? '#6fd6d0' : '#11737a',
    white: dark ? '#d8d9d5' : '#5a5f5c',
    brightBlack: dark ? '#6c716d' : '#7a7f7b',
    brightRed: dark ? '#ff9a8d' : '#d64545',
    brightGreen: dark ? '#c6f24e' : '#4e6b00',
    brightYellow: dark ? '#ffe0a3' : '#b86e00',
    brightBlue: dark ? '#a6d8ff' : '#2a86a8',
    brightMagenta: dark ? '#cdb3ff' : '#7f5ad6',
    brightCyan: dark ? '#9ae8e3' : '#178a92',
    brightWhite: dark ? '#f4f4f2' : '#16181a',
  };
}

function luminance(color: string): number {
  const hex = color.startsWith('#') ? color.slice(1) : '';
  if (hex.length !== 6 && hex.length !== 3) {
    const m = color.match(/(\d+)[ ,]+(\d+)[ ,]+(\d+)/);
    if (!m) return 0;
    return (0.299 * Number(m[1]) + 0.587 * Number(m[2]) + 0.114 * Number(m[3])) / 255;
  }
  const full = hex.length === 3 ? hex.split('').map((c) => c + c).join('') : hex;
  const n = parseInt(full, 16);
  return (0.299 * ((n >> 16) & 255) + 0.587 * ((n >> 8) & 255) + 0.114 * (n & 255)) / 255;
}
