/**
 * Bridge to the Cognitrix desktop shell (Tauri). The same React app runs in a
 * browser, where every helper here is a harmless no-op, and inside the
 * desktop app, where the shell injects `__TAURI_INTERNALS__`.
 *
 * Commands are defined in desktop/src-tauri/src/lib.rs.
 */

export interface EngineStatus {
  status: 'starting' | 'running' | 'stopped' | 'failed';
  url: string | null;
  port: number;
  error: string | null;
  log_path: string;
  external: boolean;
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
  version: string;
}

export function isDesktop(): boolean {
  return typeof window !== 'undefined' && '__TAURI_INTERNALS__' in window;
}

async function core() {
  return import('@tauri-apps/api/core');
}

export async function invokeDesktop<T>(command: string, args?: Record<string, unknown>): Promise<T | null> {
  if (!isDesktop()) return null;
  const { invoke } = await core();
  return invoke<T>(command, args);
}

/** Listen for an event from the shell. Returns an unsubscribe function. */
export async function onDesktopEvent<T>(event: string, handler: (payload: T) => void): Promise<() => void> {
  if (!isDesktop()) return () => {};
  const { listen } = await import('@tauri-apps/api/event');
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
  /** Quick ask sizes its window to its content (CSS pixels); it stays docked above the taskbar. */
  fitQuickAsk: (height: number) => invokeDesktop<void>('fit_quick_ask', { height }),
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

export interface UpdateInfo {
  /** This build can update itself (a signed release build). */
  enabled: boolean;
  current: string;
  /** The newer version, when there is one. */
  available: string | null;
  notes: string | null;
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
  /** An approval's id: Windows shows Approve and Deny buttons, which the
   *  shell reports back as a `notification-action` event. */
  approval?: string;
}

/** Show a system notification: a native Windows toast in the desktop app,
 *  the browser's Notification API on the web (only if the person already
 *  allowed it). Resolves true when one was shown. */
export async function systemNotify({ title, body, href, urgent, tag, approval }: SystemNotice): Promise<boolean> {
  if (isDesktop()) {
    try {
      return Boolean(await desktop.notify(title, body, href, urgent, approval));
    } catch {
      return false;
    }
  }
  if (typeof Notification === 'undefined' || Notification.permission !== 'granted') return false;
  // Through the service worker where there is one: phones only show
  // notifications that way, it uses the same tag as a push for the same
  // event (so the browser shows one), and a click opens the page in the app
  // without reloading it (sw.js).
  try {
    const registration = 'serviceWorker' in navigator ? await navigator.serviceWorker.getRegistration('/') : undefined;
    if (registration?.active) {
      await registration.showNotification(title, {
        body,
        ...(tag ? { tag } : {}),
        icon: '/icons/icon-192.png',
        badge: '/icons/icon-192.png',
        requireInteraction: Boolean(urgent),
        data: { url: href && href.startsWith('/') && !href.startsWith('//') ? href : '/inbox', token: '' },
      });
      return true;
    }
  } catch {
    /* fall back to a page notification */
  }
  try {
    const n = new Notification(title, { body, ...(tag ? { tag } : {}) });
    if (href) {
      n.onclick = () => {
        window.focus();
        window.dispatchEvent(new CustomEvent('cognitrix:open', { detail: href }));
      };
    }
    return true;
  } catch {
    return false;  // Android Chrome refuses page notifications
  }
}
