import { api } from '@/lib/api';
import { CHATS_EDITED, CHATS_STALE } from '@/lib/chatNav';
import { AGENTS_CHANGED_EVENT } from '@/lib/providers';
import { forgetCount, forgetSharedAnswers, noteServerChange, serverChanges } from '@/lib/serverChanges';

/**
 * One answer for the same question asked several times at once.
 *
 * A page is made of parts that each ask the server for what they show, and
 * several ask for the same thing: opening a chat read the agents list (most
 * of a megabyte) three times and the chat list four times within a second.
 * `sharedGet` gives everyone who asks within a short moment the same answer.
 *
 * What keeps it correct:
 * - Any change sent to the server (anything but a GET) ends the moment: an
 *   answer from before a change is never handed out after it.
 * - Only reads made when a part first appears share; a refresh someone asked
 *   for (`freshGet`) always goes to the server.
 * - An answer belongs to the sign-in it was read with; with no sign-in (or no
 *   storage) nothing is shared or kept.
 * - Agents or chats changed elsewhere in the app (AGENTS_CHANGED_EVENT,
 *   CHATS_EDITED, CHATS_STALE) end the moment too.
 */

/** How long an answer may be shared with parts that ask for the same thing. */
export const SHARE_MS = 2000;

/** Lists kept after they are read, so a page that shows one again starts with
 *  it on screen while the server is asked for the current one. */
const KEPT_PATHS = new Set(['/agents', '/teams', '/sessions/chats', '/tasks', '/projects', '/apps', '/automations']);

/** At most this many reads are remembered; the oldest go first. */
export const MAX_ENTRIES = 100;

/** A path without any query string written into it. */
const basePath = (path: string) => {
  const at = path.indexOf('?');
  return at === -1 ? path : path.slice(0, at);
};

const isKept = (path: string) => KEPT_PATHS.has(basePath(path));

/** Query values sent with a read, e.g. `{ light: true }`. */
export type GetParams = Record<string, string | number | boolean>;

/** The agents list without each agent's tool definitions and prompt: what a
 *  picker, a sidebar or a name look-up needs, at a fiftieth of the size. */
export const LIGHT: GetParams = Object.freeze({ light: true });

/** One name for a read: the same path with other query values is another read. */
function keyOf(path: string, params?: GetParams): string {
  if (!params) return path;
  const query = Object.keys(params).sort()
    .map((name) => `${encodeURIComponent(name)}=${encodeURIComponent(String(params[name]))}`).join('&');
  if (!query) return path;
  return `${path}${path.includes('?') ? '&' : '?'}${query}`;
}

type Entry = {
  at: number; change: number; era: number; token: string; kept: boolean;
  pending?: Promise<unknown>; data?: unknown; settled: boolean;
};

const entries = new Map<string, Entry>();

const token = () => { try { return localStorage.getItem('token'); } catch { return null; } };

// Agents or chats changed somewhere in the app: reads from before are not handed out again.
if (typeof window !== 'undefined') {
  for (const name of [AGENTS_CHANGED_EVENT, CHATS_EDITED, CHATS_STALE]) window.addEventListener(name, noteServerChange);
}

/** Before a read is added: drop reads that can't be handed out any more (from
 *  before signing out, or a one-off read past its moment), then the oldest
 *  until there is room under the cap. Kept lists stay (a handful of paths)
 *  until signing out. */
function sweep(now: number): void {
  const era = forgetCount();
  for (const [key, entry] of entries) {
    if (entry.era !== era || (entry.settled && !entry.kept && now - entry.at > SHARE_MS)) entries.delete(key);
  }
  for (const key of entries.keys()) {
    if (entries.size < MAX_ENTRIES) break; // room for the read about to be added
    entries.delete(key);
  }
}

/** In development, freeze shared answers so a part that changes one in place
 *  (and so changes it for every other part) fails loudly instead. */
const guard = (data: unknown) => (import.meta.env.DEV && data !== null && typeof data === 'object' ? Object.freeze(data) : data);

const read = <T,>(path: string, params?: GetParams) =>
  (params ? api.get<T>(path, { params }) : api.get<T>(path)).then((res) => res.data);

function ask<T>(path: string, params?: GetParams): Promise<T> {
  const signedIn = token();
  // No sign-in to tie an answer to: read, but share nothing.
  if (signedIn === null) return read<T>(path, params);
  const key = keyOf(path, params);
  const now = Date.now();
  sweep(now);
  const entry: Entry = { at: now, change: serverChanges(), era: forgetCount(), token: signedIn, kept: isKept(path), settled: false };
  const pending = read<T>(path, params).then((data) => {
    entry.data = guard(data);
    entry.settled = true;
    entry.at = Date.now();
    entry.pending = undefined;
    return entry.data as T;
  }, (error) => {
    if (entries.get(key) === entry) entries.delete(key);
    throw error;
  });
  entry.pending = pending;
  entries.delete(key); // newest last, so the cap drops the oldest
  entries.set(key, entry);
  return pending;
}

/** The answer to GET `path`: one being read right now or read a moment ago, otherwise a new read. */
export function sharedGet<T>(path: string, params?: GetParams): Promise<T> {
  const signedIn = token();
  const entry = signedIn === null ? undefined : entries.get(keyOf(path, params));
  if (entry && entry.change === serverChanges() && entry.token === signedIn) {
    if (entry.pending) return entry.pending as Promise<T>;
    if (entry.settled && Date.now() - entry.at <= SHARE_MS) return Promise.resolve(entry.data as T);
  }
  return ask<T>(path, params);
}

/** Always asks the server (a refresh), and lets parts that appear right after share the answer. */
export function freshGet<T>(path: string, params?: GetParams): Promise<T> {
  return ask<T>(path, params);
}

/** A kept list read earlier with this sign-in, however old, or undefined. */
export function keptAnswer<T>(path: string, params?: GetParams): T | undefined {
  const signedIn = token();
  if (signedIn === null || !isKept(path)) return undefined;
  const entry = entries.get(keyOf(path, params));
  return entry && entry.settled && entry.era === forgetCount() && entry.token === signedIn ? (entry.data as T) : undefined;
}

/** Forget everything (signing out, and between tests). */
export function resetSharedGets(): void {
  entries.clear();
  forgetSharedAnswers();
}

/** How many reads are remembered (for tests). */
export function sharedGetCount(): number {
  return entries.size;
}
