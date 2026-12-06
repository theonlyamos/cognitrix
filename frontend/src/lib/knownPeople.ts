/** The people who signed in on this browser before: the sign-in page shows them
 *  as "Who's here?" so picking yourself fills in your email. Kept only here. */
export interface KnownPerson {
  name: string;
  email: string;
}

const KEY = 'cognitrix.knownPeople';
const MAX = 6;

export function knownPeople(): KnownPerson[] {
  try {
    const list = JSON.parse(localStorage.getItem(KEY) || '[]');
    return Array.isArray(list)
      ? list.filter((p) => p && typeof p.email === 'string' && p.email).map((p) => ({ name: String(p.name || ''), email: String(p.email) })).slice(0, MAX)
      : [];
  } catch {
    return [];
  }
}

export function rememberPerson(person: { name?: unknown; email?: unknown } | null | undefined): void {
  const email = typeof person?.email === 'string' ? person.email : '';
  if (!email) return;
  const name = typeof person?.name === 'string' ? person.name : '';
  try {
    const rest = knownPeople().filter((p) => p.email.toLowerCase() !== email.toLowerCase());
    localStorage.setItem(KEY, JSON.stringify([{ name, email }, ...rest].slice(0, MAX)));
  } catch { /* storage off: nothing to remember */ }
}

export function forgetPerson(email: string): void {
  try {
    localStorage.setItem(KEY, JSON.stringify(knownPeople().filter((p) => p.email !== email)));
  } catch { /* nothing kept */ }
}

/** Set when someone signs out of the desktop app, so it doesn't open straight back
 *  in. Kept in localStorage like the token, so every window of the app (Quick Ask
 *  too) sees it; the next sign-in clears it. */
const SIGNED_OUT = 'cognitrix.signedOut';
export const markSignedOut = () => { try { localStorage.setItem(SIGNED_OUT, '1'); } catch { /* ignore */ } };
export const clearSignedOut = () => { try { localStorage.removeItem(SIGNED_OUT); } catch { /* ignore */ } };
export const signedOutHere = () => { try { return localStorage.getItem(SIGNED_OUT) === '1'; } catch { return false; } };

/** Initials for a person's round badge. */
export function initials(name: string, email: string): string {
  const words = (name || email.split('@')[0] || '?').trim().split(/\s+/).filter(Boolean);
  return ((words[0]?.[0] ?? '?') + (words.length > 1 ? words[words.length - 1][0] : '')).toUpperCase();
}
