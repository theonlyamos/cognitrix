import { useEffect, useRef, useState } from 'react';
import { Outlet, useLocation, useNavigate } from 'react-router-dom';
import Sidebar, { TOGGLE_SIDEBAR_EVENT } from '@/components/Sidebar';
import TitleBar from '@/components/TitleBar';
import CommandPalette from '@/components/CommandPalette';
import AppAlerts from '@/components/AppAlerts';
import { FileViewerHost } from '@/components/files/FileViewer';
import AssistantSetup from '@/components/AssistantSetup';
import WhatsNew from '@/components/WhatsNew';
import { ThreadDoneToast } from '@/components/ThreadDone';
import { NotificationsProvider } from '@/context/NotificationsContext';
import { isPopoutSearch, newChatHref } from '@/lib/chatNav';
import { isDesktop, onDesktopEvent, invokeDesktop } from '@/lib/desktop';
import { tr } from '@/lib/i18n';
import { CHILL_NEW_PATH, CHILL_PATH, getUiMode, isLandingPath, isModeSwitchKey } from '@/lib/uiMode';

/** Persistent shell: the sidebar (with every chat) and alerts mount once;
 *  pages swap through the Outlet. */
export default function AppLayout() {
  const { search } = useLocation();
  const popout = isPopoutSearch(search);
  return (
    <NotificationsProvider suppressBackground={popout}>
      <AppShell />
    </NotificationsProvider>
  );
}

function AppShell() {
  const [mobileNavOpen, setMobileNavOpen] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const { pathname, search } = useLocation();
  const navigate = useNavigate();
  const chill = pathname === CHILL_PATH;
  const popout = isPopoutSearch(search);
  const mainPath = (() => {
    if (!popout) return undefined;
    const params = new URLSearchParams(search);
    params.delete('popout');
    const qs = params.toString();
    return qs ? `${pathname}?${qs}` : pathname;
  })();

  // The app opens in chill mode when that's where the person left it.
  // Only once, when the app opens: never again on later page changes.
  const startRef = useRef<{ pathname: string; search: string } | null>({ pathname, search });
  useEffect(() => {
    const start = startRef.current;
    startRef.current = null;
    if (start && !popout && getUiMode() === 'chill' && isLandingPath(start.pathname, start.search)) navigate(CHILL_PATH, { replace: true });
  }, [navigate, popout]);

  // Ctrl+Shift+. switches to chill mode from any page, on a new chat. The
  // chat screens handle it themselves so the open chat comes along.
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (!isModeSwitchKey(event) || pathname === '/home' || pathname === CHILL_PATH) return;
      event.preventDefault();
      navigate(CHILL_NEW_PATH);
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [navigate, pathname]);

  // Ctrl/Cmd+K opens the command palette everywhere; Ctrl/Cmd+[ toggles the
  // chat & project column (Rail-Only Focus Mode); Ctrl/Cmd+N starts a new chat
  // in the desktop app; G D / G A / G P jump to Dashboard, Agents, Projects.
  useEffect(() => {
    let chordTimer: number | null = null;
    let gPending = false;
    const clearChord = () => {
      gPending = false;
      if (chordTimer !== null) {
        window.clearTimeout(chordTimer);
        chordTimer = null;
      }
    };
    const isEditable = (target: EventTarget | null): boolean => {
      if (!(target instanceof HTMLElement)) return false;
      if (target.isContentEditable) return true;
      const tag = target.tagName;
      return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT';
    };
    const onKey = (event: KeyboardEvent) => {
      if ((event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey) {
        const key = event.key.toLowerCase();
        if (key === 'k') {
          clearChord();
          event.preventDefault();
          setPaletteOpen((open) => !open);
        } else if (key === '[' && !chill && !popout && !isEditable(event.target) && !event.defaultPrevented) {
          clearChord();
          event.preventDefault();
          window.dispatchEvent(new Event(TOGGLE_SIDEBAR_EVENT));
        } else if (key === 'n' && isDesktop()) {
          clearChord();
          event.preventDefault();
          navigate(newChatHref(undefined, { popout }));
        }
        return;
      }

      if (event.defaultPrevented || chill || popout || paletteOpen || event.ctrlKey || event.metaKey || event.altKey || isEditable(event.target)) {
        if (gPending) clearChord();
        return;
      }
      const key = event.key.toLowerCase();
      if (gPending) {
        clearChord();
        if (key === 'd') {
          event.preventDefault();
          navigate('/dashboard');
        } else if (key === 'a') {
          event.preventDefault();
          navigate('/agents');
        } else if (key === 'p') {
          event.preventDefault();
          navigate('/projects');
        }
        return;
      }
      if (key === 'g' && !event.shiftKey && !event.repeat) {
        gPending = true;
        chordTimer = window.setTimeout(clearChord, 800);
      }
    };
    document.addEventListener('keydown', onKey);
    return () => {
      clearChord();
      document.removeEventListener('keydown', onKey);
    };
  }, [chill, navigate, paletteOpen, popout]);

  // The tray menu and quick ask ask the main window to open a page.
  useEffect(() => {
    if (popout) return;
    let stop: (() => void) | undefined;
    void onDesktopEvent<string>('navigate', (path) => {
      if (path === '/home' && window.location.pathname === '/home') window.location.reload();
      else navigate(path);
    }).then((fn) => (stop = fn));
    // A cognitrix:// link that opened the app before this page was up.
    void invokeDesktop<string | null>('take_pending_link').then((path) => {
      if (path && path.startsWith('/')) navigate(path);
    }).catch(() => {});
    return () => stop?.();
  }, [navigate, popout]);

  useEffect(() => {
    document.documentElement.classList.add('app-scroll-locked');
    return () => document.documentElement.classList.remove('app-scroll-locked');
  }, []);

  useEffect(() => {
    setMobileNavOpen(false);
  }, [pathname]);

  useEffect(() => {
    if (!mobileNavOpen) return;

    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setMobileNavOpen(false);
    };

    document.addEventListener('keydown', closeOnEscape);
    return () => document.removeEventListener('keydown', closeOnEscape);
  }, [mobileNavOpen]);

  return (
    <div className="flex h-dvh flex-col overflow-hidden bg-bg pt-safe pb-safe px-safe text-fg">
      <TitleBar popout={popout} mainPath={mainPath} />
      <AppAlerts />
      <FileViewerHost />
      <CommandPalette open={paletteOpen} onClose={() => setPaletteOpen(false)} />
      <AssistantSetup />
      <WhatsNew />
      <div className="flex min-h-0 flex-1 overflow-hidden">
      {!chill && !popout && (<>
      <button
        type="button"
        aria-label={tr('ui.appLayout.openNavigation')}
        aria-controls="primary-navigation"
        aria-expanded={mobileNavOpen}
        onClick={() => setMobileNavOpen(true)}
        className="fixed left-[calc(0.5rem+env(safe-area-inset-left,0px))] top-[calc(0.375rem+env(safe-area-inset-top,0px))] z-40 grid h-11 w-11 place-items-center rounded-lg text-fg md:hidden"
      >
        <svg
          aria-hidden="true"
          className="h-5 w-5"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          strokeWidth="2"
          strokeLinecap="round"
        >
          <path d="M4 7h16M4 12h16M4 17h16" />
        </svg>
      </button>
      {mobileNavOpen && (
        <button
          type="button"
          aria-label={tr('ui.appLayout.closeNavigation')}
          className="fixed inset-0 z-40 bg-bg/70 md:hidden"
          onClick={() => setMobileNavOpen(false)}
        />
      )}
      <Sidebar mobileOpen={mobileNavOpen} onNavigate={() => setMobileNavOpen(false)} onOpenSearch={() => setPaletteOpen(true)} />
      </>)}
      <main id="main-content" className="flex min-h-0 min-w-0 flex-1 flex-col">
        <Outlet />
      </main>
      {/* "Marked as done · Undo", from the chat header or a sidebar row. */}
      <ThreadDoneToast />
      </div>
    </div>
  );
}
