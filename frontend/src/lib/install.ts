import { useSyncExternalStore } from 'react';
import { isDesktop } from '@/lib/desktop';

/**
 * Installing the web app (add to home screen / install as an app).
 *
 * Chrome, Edge, Samsung Internet and other Chromium browsers fire
 * `beforeinstallprompt` when the app can be installed; we keep that event and
 * show our own Install button, which opens the browser's install dialog.
 * Safari (iPhone, iPad, and Mac from Safari 17) has no such event: there the
 * button explains how to add it from the Share menu instead. Already
 * installed (running in its own window) or in the desktop app, nothing shows.
 */

interface BeforeInstallPromptEvent extends Event {
  prompt: () => Promise<void>;
  userChoice: Promise<{ outcome: 'accepted' | 'dismissed' }>;
}

/** available: the browser's dialog can be opened. manual: Safari, add it from Share. */
export type InstallState = 'available' | 'manual' | 'installed' | 'unsupported';

const DISMISS_KEY = 'cognitrix.install.dismissed';

let deferred: BeforeInstallPromptEvent | null = null;
let justInstalled = false;
let dismissed = readDismissed();
const listeners = new Set<() => void>();
let snapshot: { state: InstallState; dismissed: boolean } = { state: 'unsupported', dismissed };

function readDismissed(): boolean {
  try {
    return typeof localStorage !== 'undefined' && localStorage.getItem(DISMISS_KEY) === '1';
  } catch {
    return false;
  }
}

/** Running as the installed app, in its own window. */
export function isStandalone(): boolean {
  if (typeof window === 'undefined') return false;
  const nav = window.navigator as Navigator & { standalone?: boolean };
  if (nav.standalone) return true;
  const mq = (query: string) => typeof window.matchMedia === 'function' && window.matchMedia(query).matches;
  return mq('(display-mode: standalone)') || mq('(display-mode: minimal-ui)') || mq('(display-mode: window-controls-overlay)');
}

/**
 * How an Apple browser adds a site as an app, where it can:
 * - ios: a browser on iPhone/iPad (Safari, and the others since iOS 16.4) adds from Share.
 * - ios-embedded: a page inside another app (mail, chat, social apps) has no
 *   Share button for this; it has to be opened in Safari first.
 * - mac: Safari 17 or later (macOS Sonoma) has File > Add to Dock.
 * Older Safari on a Mac can't install a site, so it gets nothing.
 */
export type AppleInstall = 'ios' | 'ios-embedded' | 'mac';

export function appleInstall(): AppleInstall | null {
  if (typeof navigator === 'undefined') return null;
  const ua = navigator.userAgent;
  if (isIOS()) return /Safari\//.test(ua) ? 'ios' : 'ios-embedded';
  // Safari on a Mac: Safari in the UA without Chrome/Chromium/Edge/Firefox markers.
  if (/Macintosh/.test(ua) && /Safari\//.test(ua) && !/(Chrome|Chromium|CriOS|Edg|FxiOS|Firefox|OPR)\//.test(ua)) {
    const version = Number(/Version\/(\d+)/.exec(ua)?.[1] ?? 0);
    return version >= 17 ? 'mac' : null;
  }
  return null;
}

export function isIOS(): boolean {
  if (typeof navigator === 'undefined') return false;
  return /iPad|iPhone|iPod/.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
}

function computeState(): InstallState {
  if (typeof window === 'undefined' || isDesktop()) return 'unsupported';
  if (justInstalled || isStandalone()) return 'installed';
  if (deferred) return 'available';
  if (appleInstall()) return 'manual';
  return 'unsupported';
}

function emit() {
  const state = computeState();
  if (state !== snapshot.state || dismissed !== snapshot.dismissed) snapshot = { state, dismissed };
  listeners.forEach((fn) => fn());
}

/**
 * Start listening for the browser's install offer. Called once at start-up,
 * before React draws, because the event can fire before any component mounts.
 */
export function listenForInstall(): void {
  if (typeof window === 'undefined' || isDesktop()) return;
  window.addEventListener('beforeinstallprompt', (event) => {
    // Keep the browser's own mini bar quiet; our button opens the dialog.
    // Every screen has one: the sidebar (row, phone icon, account menu) and
    // chill mode's top bar.
    event.preventDefault();
    deferred = event as BeforeInstallPromptEvent;
    emit();
  });
  window.addEventListener('appinstalled', () => {
    deferred = null;
    justInstalled = true;
    emit();
  });
  if (typeof window.matchMedia === 'function') {
    window.matchMedia('(display-mode: standalone)').addEventListener?.('change', emit);
  }
  snapshot = { state: computeState(), dismissed };
}

function subscribe(fn: () => void) {
  listeners.add(fn);
  return () => { listeners.delete(fn); };
}

function getSnapshot() {
  const state = computeState();
  if (state !== snapshot.state || dismissed !== snapshot.dismissed) snapshot = { state, dismissed };
  return snapshot;
}

/** Open the browser's install dialog. Resolves to whether the person installed it. */
export async function promptInstall(): Promise<boolean> {
  const event = deferred;
  if (!event) return false;
  // The event can only be used once.
  deferred = null;
  try {
    await event.prompt();
    const choice = await event.userChoice;
    if (choice.outcome === 'accepted') justInstalled = true;
    return choice.outcome === 'accepted';
  } catch {
    return false;
  } finally {
    emit();
  }
}

/** Hide the sidebar's install offer (the account menu and Settings still have it). */
export function dismissInstall(): void {
  dismissed = true;
  try {
    localStorage.setItem(DISMISS_KEY, '1');
  } catch {
    /* ignore */
  }
  emit();
}

export function useInstall() {
  return useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
}

/** Test hook: forget everything. */
export function resetInstallForTests(): void {
  deferred = null;
  justInstalled = false;
  dismissed = readDismissed();
  snapshot = { state: computeState(), dismissed };
}

/** Test hook: pretend the browser offered an install. */
export function offerInstallForTests(event: Partial<BeforeInstallPromptEvent>): void {
  deferred = event as BeforeInstallPromptEvent;
  emit();
}
