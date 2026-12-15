import { api } from '@/lib/api';
import { forgetCount, forgetSharedAnswers, serverChanges } from '@/lib/serverChanges';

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
 * - An answer belongs to the sign-in it was read with.
 */

/** How long an answer may be shared with parts that ask for the same thing. */
export const SHARE_MS = 2000;

/** Lists kept after they are read, so a page that shows one again starts with
 *  it on screen while the server is asked for the current one. */
const KEPT_PATHS = new Set(['/agents', '/teams', '/sessions/chats', '/tasks', '/projects', '/apps', '/automations']);

/** Query values sent with a read, e.g. `{ light: true }`. */
export type GetParams = Record<string, string | number | boolean>;

/** The agents list without each agent's tool definitions and prompt: what a
 *  picker, a sidebar or a name look-up needs, at a fiftieth of the size. */
export const LIGHT: GetParams = Object.freeze({ light: true });

/** One name for a read: the same path with other query values is another read. */
function keyOf(path: string, params?: GetParams): string {
  if (!params) return path;
  const query = Object.keys(params).sort().map((name) => `${name}=${String(params[name])}`).join('&');
  return query ? `${path}?${query}` : path;
}

type Entry = { at: number; change: number; era: number; token: string | null; pending?: Promise<unknown>; data?: unknown; settled: boolean };

const entries = new Map<string, Entry>();

const token = () => { try { return localStorage.getItem('token'); } catch { return null; } };

function ask<T>(path: string, params?: GetParams): Promise<T> {
  const key = keyOf(path, params);
  const entry: Entry = { at: Date.now(), change: serverChanges(), era: forgetCount(), token: token(), settled: false };
  const pending = (params ? api.get<T>(path, { params }) : api.get<T>(path)).then((res) => {
    entry.data = res.data;
    entry.settled = true;
    entry.at = Date.now();
    entry.pending = undefined;
    return res.data;
  }, (error) => {
    if (entries.get(key) === entry) entries.delete(key);
    throw error;
  });
  entry.pending = pending;
  entries.set(key, entry);
  return pending;
}

/** The answer to GET `path`: one being read right now or read a moment ago, otherwise a new read. */
export function sharedGet<T>(path: string, params?: GetParams): Promise<T> {
  const entry = entries.get(keyOf(path, params));
  if (entry && entry.change === serverChanges() && entry.token === token()) {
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
  if (!KEPT_PATHS.has(path)) return undefined;
  const entry = entries.get(keyOf(path, params));
  return entry && entry.settled && entry.era === forgetCount() && entry.token === token() ? (entry.data as T) : undefined;
}

/** Forget everything (signing out, and between tests). */
export function resetSharedGets(): void {
  entries.clear();
  forgetSharedAnswers();
}
