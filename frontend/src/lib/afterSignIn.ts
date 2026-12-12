// Where to go after signing in, when a signed-out person opened a link such as
// an app's /apps/open/<slug> or one of the installed app's shortcuts (New
// chat, Inbox, Tasks; see manifest.webmanifest). Only paths inside this site
// are kept.
const KEY = 'cognitrix.afterSignIn';

/** The installed app's shortcuts, by path (their query, such as ?new=1, is kept). */
const SHORTCUT_PATHS = new Set(['/home', '/inbox', '/tasks']);

export function keptAfterSignIn(path: string): boolean {
  if (!path.startsWith('/') || path.startsWith('//')) return false;
  if (path.startsWith('/apps/open/')) return true;
  return SHORTCUT_PATHS.has(path.split(/[?#]/)[0]);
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
    return path.startsWith('/') && !path.startsWith('//') ? path : fallback;
  } catch {
    return fallback;
  }
}
