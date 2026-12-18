// Where to go after signing in, when a signed-out person opened a link such as
// an app's /apps/open/<slug> or one of the installed app's shortcuts (New
// chat, Inbox, Tasks; see manifest.webmanifest) or a notification's page (a
// task, the board, meetings, payments, settings). Only paths inside this
// site are kept.
import { safeAppPath } from '@/lib/desktop';

const KEY = 'cognitrix.afterSignIn';

/** The installed app's shortcuts, by path (their query, such as ?new=1, is kept). */
const SHORTCUT_PATHS = new Set(['/home', '/inbox', '/tasks', '/board', '/meetings', '/payments']);
/** Pages a notification or a shared link may point into. */
const KEPT_PREFIXES = ['/apps/open/', '/tasks/', '/settings/'];

export function keptAfterSignIn(path: string): boolean {
  if (typeof path !== 'string' || !path.startsWith('/')) return false;
  const safe = safeAppPath(path);
  if (safe === null) return false;
  const pathname = safe.split(/[?#]/)[0];
  if (KEPT_PREFIXES.some((prefix) => pathname.startsWith(prefix) && pathname.length > prefix.length)) return true;
  return SHORTCUT_PATHS.has(pathname);
}

export function rememberAfterSignIn(path: string): void {
  if (!keptAfterSignIn(path)) return;
  try {
    sessionStorage.setItem(KEY, path);
  } catch {
    /* storage off: they land on the dashboard */
  }
}

export function takeAfterSignIn(fallback = '/dashboard'): string {
  try {
    const path = sessionStorage.getItem(KEY) || '';
    sessionStorage.removeItem(KEY);
    return keptAfterSignIn(path) ? (safeAppPath(path) ?? fallback) : fallback;
  } catch {
    return fallback;
  }
}
