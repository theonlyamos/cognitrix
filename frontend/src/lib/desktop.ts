/**
 * Bridge to the Cognitrix desktop shell (Tauri). The same React app runs in a
 * browser, where every helper here is a harmless no-op, and inside the
 * desktop app, where the shell injects `__TAURI_INTERNALS__`.
 *
 * Commands are defined in desktop/src-tauri/src/lib.rs.
 */

export const RELEASES_URL = 'https://github.com/theonlyamos/cognitrix/releases';

export interface EngineStatus {
  status: 'starting' | 'running' | 'stopped' | 'failed';
  url: string | null;
  port: number;
  error: string | null;
  log_path: string;
  external: boolean;
}

export interface ForegroundWindow {
  window_id: number;
  app: string;
  title: string;
}

export interface QuickAskOpenPayload {
  mode?: string;
  target?: ForegroundWindow | null;
}

export interface DesktopSettings {
  close_to_tray: boolean;
  notify_desktop: boolean;
  start_with_windows: boolean;
  /** Draw a pointer where agents click and type in other apps (desktop app 0.6+). */
  agent_cursor?: boolean;
  working_folder: string;
  data_folder: string;
  quick_ask_shortcut: string;
  quick_ask_computer_shortcut?: string;
  version: string;
}

const THREAD_ID_RE = /^[A-Za-z0-9_-]{1,128}$/;

/** Strict validation for thread/team ids before building a Tauri window label or URL. */
export function isValidThreadId(id: string): boolean {
  return THREAD_ID_RE.test(id);
}

export function isDesktop(): boolean {
  return typeof window !== 'undefined' && '__TAURI_INTERNALS__' in window;
}

let coreMod: Promise<typeof import('@tauri-apps/api/core')> | null = null;
function core() {
  return (coreMod ??= import('@tauri-apps/api/core'));
}

let eventMod: Promise<typeof import('@tauri-apps/api/event')> | null = null;
function eventApi() {
  return (eventMod ??= import('@tauri-apps/api/event'));
}

export async function invokeDesktop<T>(command: string, args?: Record<string, unknown>): Promise<T | null> {
  if (!isDesktop()) return null;
  const { invoke } = await core();
  return invoke<T>(command, args);
}

/** Listen for an event from the shell. Returns an unsubscribe function. */
export async function onDesktopEvent<T>(event: string, handler: (payload: T) => void): Promise<() => void> {
  if (!isDesktop()) return () => {};
  const { listen } = await eventApi();
  return listen<T>(event, (e) => handler(e.payload));
}

export async function windowAction(action: 'minimize' | 'toggleMaximize' | 'close' | 'hide') {
  if (!isDesktop()) return;
  const { getCurrentWindow } = await import('@tauri-apps/api/window');
  const win = getCurrentWindow();
  if (action === 'minimize') await win.minimize();
  else if (action === 'toggleMaximize') await win.toggleMaximize();
  else if (action === 'hide') await win.hide();
  else await win.close();
}

export const desktop = {
  engineStatus: () => invokeDesktop<EngineStatus>('engine_status'),
  restartEngine: () => invokeDesktop<void>('restart_engine'),
  openFolder: (kind: 'logs' | 'data' | 'working') => invokeDesktop<void>('open_folder', { kind }),
  openExternal: (url: string) => invokeDesktop<void>('open_external', { url }),
  /** An app from the Apps page in a window of its own (brought forward if already open). */
  openAppWindow: (slug: string, title: string) => invokeDesktop<void>('open_app_window', { slug, title }),
  /** Pop a chat thread out into its own native desktop window (focuses existing window if open). */
  openThreadWindow: (sessionId: string, opts?: { title?: string; teamId?: string | null }) => {
    if (!isValidThreadId(sessionId)) return Promise.reject(new Error('Invalid thread id'));
    const teamId = opts?.teamId ?? null;
    if (teamId !== null && !isValidThreadId(teamId)) return Promise.reject(new Error('Invalid team id'));
    return invokeDesktop<void>('open_thread_window', {
      sessionId,
      title: opts?.title ?? null,
      teamId,
    });
  },
  /** Apps installed on this computer (Start menu / Applications / apps menu shortcuts). */
  listInstalledApps: () => invokeDesktop<InstalledApp[]>('list_installed_apps'),
  /** `icon` is a 256 x 256 PNG (see makeAppIcon). Reinstalling updates the shortcut. */
  installApp: (slug: string, title: string, icon: Uint8Array, desktopShortcut: boolean) =>
    invokeDesktop<InstalledApp>('install_app', { slug, title, icon: Array.from(icon), desktop: desktopShortcut }),
  uninstallApp: (slug: string) => invokeDesktop<void>('uninstall_app', { slug }),
  setAppTrayAllowed: (slug: string, allowed: boolean) => invokeDesktop<InstalledApp>('set_app_tray_allowed', { slug, allowed }),
  setAppTray: (slug: string, tray: AppTray | null) => invokeDesktop<InstalledApp>('set_app_tray', { slug, tray }),
  /** A notification from an app; clicking it opens the app's window. */
  appNotify: (slug: string, appTitle: string, title: string, body: string) =>
    invokeDesktop<boolean>('app_notify', { slug, appTitle, title, body }),
  getSettings: () => invokeDesktop<DesktopSettings>('get_desktop_settings'),
  /** The token the app started its engine with: terminals on this PC need it (desktop app 0.7.1+). */
  terminalToken: () => invokeDesktop<string | null>('terminal_token'),
  setSettings: (patch: Partial<Pick<DesktopSettings, 'close_to_tray' | 'notify_desktop' | 'start_with_windows' | 'agent_cursor'>>) =>
    invokeDesktop<DesktopSettings>('set_desktop_settings', { patch }),
  pickWorkingFolder: () => invokeDesktop<string | null>('pick_working_folder'),
  /** Native notification; clicking it opens `path` in the main window.
   *  Resolves true when one was shown. */
  notify: (title: string, body: string, path?: string, urgent?: boolean, approval?: string) =>
    invokeDesktop<boolean>('desktop_notify', { title, body, path: path ?? null, urgent: urgent ?? false, approval: approval ?? null }),
  /** Rejects with the reason when the OS won't show it. */
  testNotification: () => invokeDesktop<void>('test_notification'),
  showMain: (path?: string) => invokeDesktop<void>('show_main_window', { path: path ?? null }),
  /** The sign-in token the shell keeps in the OS keychain, so it survives
   *  restarts and port changes (localStorage is per origin). */
  getSavedSession: () => invokeDesktop<string | null>('get_saved_session'),
  saveSession: (token: string) => invokeDesktop<void>('save_session', { token }),
  clearSession: () => invokeDesktop<void>('clear_session'),
  hideQuickAsk: () => invokeDesktop<void>('hide_quick_ask'),
  /** Hide quick ask and optionally restore OS focus to `windowId`. */
  hideQuickAskAndFocus: (windowId?: number | null) =>
    invokeDesktop<boolean>('hide_quick_ask_and_focus', { windowId: windowId ?? null }),
  /** Consume any pending quick-ask-open payload stored while `/quick` loaded. */
  takeQuickAskOpen: () => invokeDesktop<QuickAskOpenPayload | null>('take_quick_ask_open'),
  /** Keep the desktop shell's Computer Mode flag aligned with in-window toggles. */
  setQuickAskMode: (computerMode: boolean) =>
    invokeDesktop<void>('set_quick_ask_mode', { computerMode }),
  /** Quick ask sizes its window to its content (CSS pixels); it stays docked above the taskbar. */
  fitQuickAsk: (height: number) => invokeDesktop<void>('fit_quick_ask', { height }),
  /** Current auto-update state from the desktop shell (older shells: null). */
  updateStatus: () => invokeDesktop<UpdateStatus | null>('update_status').catch(() => null),
  /** Clears a persisted update error in the desktop shell (older shells: null). */
  dismissUpdateError: () => invokeDesktop<UpdateStatus | null>('dismiss_update_error').catch(() => null),
  checkForUpdate: () => invokeDesktop<UpdateInfo>('check_for_update'),
  /** Downloads, installs and restarts the app. Rejects with the reason.
   *  Progress arrives as `update-progress` events (UpdateProgress | null). */
  installUpdate: () => invokeDesktop<void>('install_update'),
  /** The update being downloaded or installed right now, if any (older shells: null). */
  updateProgress: () => invokeDesktop<UpdateProgress | null>('update_progress').catch(() => null),
};

export interface InstalledApp {
  slug: string;
  title: string;
  desktop_shortcut: boolean;
  tray_allowed: boolean;
  tray_asked: boolean;
  installed_at: number;
  /** Where the shortcut is, for the person: "Start menu › Cognitrix Apps". */
  place: string;
}

export interface AppTray {
  tooltip: string;
  title: string;
  items: { id: string; label: string }[];
}

export type UpdatePhase = 'idle' | 'checking' | 'downloading' | 'ready' | 'installing' | 'error';

export interface UpdateStatus {
  enabled: boolean;
  current: string;
  phase: UpdatePhase;
  version: string | null;
  notes: string | null;
  downloaded: number;
  total: number | null;
  error: string | null;
}

export interface UpdateInfo {
  /** This build can update itself (a signed release build). */
  enabled: boolean;
  current: string;
  /** The newer version, when there is one. */
  available: string | null;
  notes: string | null;
  /** True when the update has already been downloaded and verified in the background. */
  downloaded?: boolean;
}

export interface UpdateProgress {
  phase: 'downloading' | 'installing';
  version: string;
  /** Bytes downloaded so far. */
  downloaded: number;
  /** The download's size, when the server says it. */
  total: number | null;
}

export interface SystemNotice {
  title: string;
  body: string;
  /** In-app route to open when the notification is clicked. */
  href?: string;
  /** Approvals and questions: stays on screen until the person acts. */
  urgent?: boolean;
  /** Browser notifications with the same tag replace each other. */
  tag?: string;
  /** Sound and show again even though one with this tag is already up
   *  (a new reply in the same chat, a task that finished again). */
  renotify?: boolean;
  /** An approval's id: Windows shows Approve and Deny buttons, which the
   *  shell reports back as a `notification-action` event. */
  approval?: string;
}

/** A page of this site, as path + query + hash, or null. Refuses other
 *  origins, "//host", backslashes and control characters (some browsers
 *  read "/\\host" as another site). */
export function safeAppPath(url: unknown): string | null {
  // eslint-disable-next-line no-control-regex -- control characters are what it refuses
  if (typeof url !== 'string' || !url || /[\x00-\x1f\x7f\\]/.test(url) || url.startsWith('//')) return null;
  if (typeof window === 'undefined') return null;
  try {
    const origin = window.location.origin;
    const parsed = new URL(url, origin);
    if (parsed.origin !== origin) return null;
    return `${parsed.pathname}${parsed.search}${parsed.hash}`;
  } catch {
    return null;
  }
}

/** Tags for one item (an approval, a question, an alert, an offer, a skill):
 *  shown once, not replaced by a repeat of the same item. */
const ONE_PER_ITEM = /^(approval|question|note|offer|skill)-/;
const ICON = '/icons/icon-192.png';
const BADGE = '/icons/badge-monochrome.png';

/** Show a system notification: a native Windows toast in the desktop app,
 *  the browser's Notification API on the web (only if the person already
 *  allowed it). Resolves true when one was shown (or the same one already is). */
export async function systemNotify({ title, body, href, urgent, tag, renotify, approval }: SystemNotice): Promise<boolean> {
  if (isDesktop()) {
    try {
      return Boolean(await desktop.notify(title, body, href, urgent, approval));
    } catch {
      return false;
    }
  }
  if (typeof Notification === 'undefined' || Notification.permission !== 'granted') return false;
  const url = safeAppPath(href) ?? '/inbox';
  const key = tag ? tag.slice(0, 60) : '';
  // Through the service worker where there is one: phones only show
  // notifications that way, it uses the same tag as a push for the same
  // event (so the browser shows one), and a click opens the page in the app
  // without reloading it (sw.js).
  try {
    const registration = 'serviceWorker' in navigator ? await navigator.serviceWorker.getRegistration('/') : undefined;
    if (registration?.active) {
      if (key) {
        // The push for this item may be up already, with Approve and Deny
        // buttons: replacing it with this plainer one would lose them.
        const shown = await registration.getNotifications({ tag: key }).catch(() => [] as Notification[]);
        const keep = shown.some((n) => {
          const data = (n.data ?? {}) as { token?: string };
          const actions = (n as Notification & { actions?: readonly unknown[] }).actions;
          return (actions?.length ?? 0) > 0 || Boolean(data.token) || (ONE_PER_ITEM.test(key) && !renotify);
        });
        if (keep) return true;
      }
      await registration.showNotification(title, {
        body,
        ...(key ? { tag: key, renotify: Boolean(renotify) } : {}),
        icon: ICON,
        badge: BADGE,
        requireInteraction: Boolean(urgent),
        data: { url, token: '' },
      } as NotificationOptions);
      return true;
    }
  } catch {
    /* fall back to a page notification */
  }
  try {
    const n = new Notification(title, {
      body,
      ...(key ? { tag: key, renotify: Boolean(renotify) } : {}),
      icon: ICON,
      requireInteraction: Boolean(urgent),
    } as NotificationOptions);
    if (href) {
      n.onclick = () => {
        window.focus();
        window.dispatchEvent(new CustomEvent('cognitrix:open', { detail: url }));
      };
    }
    return true;
  } catch {
    return false;  // Android Chrome refuses page notifications
  }
}
