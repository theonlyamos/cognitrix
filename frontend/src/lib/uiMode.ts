import { useSyncExternalStore } from 'react';

// Chill mode or the full app (legacy), and Dynamic Stage vs Classic Dual-Rail
// shell mode: which one the person used last, so the app opens in it again.
// Kept per device.

export type UiMode = 'chill' | 'full';
export type ShellMode = 'stage' | 'classic';

const KEY = 'uiMode';
export const SHELL_MODE_STORAGE_KEY = 'shellMode';
export const SHELL_MODE_CHANGED_EVENT = 'cognitrix:shell-mode-changed';

export const CHILL_PATH = '/chill';

/** Chill mode on a new, empty chat: used when switching from a page that
 *  isn't a chat, so the last chat doesn't come back by surprise. */
export const CHILL_NEW_PATH = `${CHILL_PATH}?new=1`;

export function getUiMode(): UiMode {
  try {
    return localStorage.getItem(KEY) === 'chill' ? 'chill' : 'full';
  } catch {
    return 'full';
  }
}

export function setUiMode(mode: UiMode): void {
  try {
    localStorage.setItem(KEY, mode);
  } catch {
    /* not remembered */
  }
}

/** Return the active workspace shell mode, migrating legacy `uiMode` when unset. */
export function getShellMode(): ShellMode {
  try {
    const stored = localStorage.getItem(SHELL_MODE_STORAGE_KEY);
    if (stored === 'stage' || stored === 'classic') return stored;
    const legacy = localStorage.getItem(KEY);
    if (legacy === 'full') return 'classic';
    return 'stage';
  } catch {
    return 'stage';
  }
}

/** Persist the workspace shell mode and notify listeners in this tab. */
export function setShellMode(mode: ShellMode): void {
  try {
    localStorage.setItem(SHELL_MODE_STORAGE_KEY, mode);
  } catch {
    /* not remembered */
  }
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent(SHELL_MODE_CHANGED_EVENT, { detail: { mode } }));
  }
}

/** Subscribe to shell-mode updates in this tab and across browser tabs. */
export function subscribeShellMode(listener: () => void): () => void {
  if (typeof window === 'undefined') return () => {};
  const onChanged = () => listener();
  const onStorage = (event: StorageEvent) => {
    if (event.key === null || event.key === SHELL_MODE_STORAGE_KEY || event.key === KEY) {
      listener();
    }
  };
  window.addEventListener(SHELL_MODE_CHANGED_EVENT, onChanged);
  window.addEventListener('storage', onStorage);
  return () => {
    window.removeEventListener(SHELL_MODE_CHANGED_EVENT, onChanged);
    window.removeEventListener('storage', onStorage);
  };
}

/** Reactive hook backed by `useSyncExternalStore` for the active shell mode. */
export function useShellMode(): ShellMode {
  return useSyncExternalStore(subscribeShellMode, getShellMode, () => 'stage');
}

/** Ctrl+Shift+. (Cmd+Shift+. on a Mac) switches between the two. */
export function isModeSwitchKey(event: KeyboardEvent): boolean {
  return (event.ctrlKey || event.metaKey) && event.shiftKey && !event.altKey
    && (event.code === 'Period' || event.key === '>' || event.key === '.');
}

/** Pages the app opens on by itself; the remembered mode may replace them. */
export function isLandingPath(pathname: string, search: string): boolean {
  return (pathname === '/home' || pathname === '/dashboard') && !search;
}
