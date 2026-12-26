import { useEffect, useState } from 'react';
import { Outlet, useLocation, useNavigate } from 'react-router-dom';
import AmbientRail from '@/components/AmbientRail';
import Sidebar, { TOGGLE_SIDEBAR_EVENT } from '@/components/Sidebar';
import StagePane from '@/components/stage/StagePane';
import MobileStageSheet from '@/components/stage/MobileStageSheet';
import TitleBar from '@/components/TitleBar';
import CommandPalette from '@/components/CommandPalette';
import AppAlerts from '@/components/AppAlerts';
import { FileViewerHost } from '@/components/files/FileViewer';
import AssistantSetup from '@/components/AssistantSetup';
import WhatsNew from '@/components/WhatsNew';
import { ThreadDoneToast } from '@/components/ThreadDone';
import { ActiveViewProvider } from '@/context/ActiveViewContext';
import { NotificationsProvider } from '@/context/NotificationsContext';
import { StageProvider, useOptionalStage } from '@/context/StageContext';
import { isPopoutSearch, newChatHref } from '@/lib/chatNav';
import { isDesktop, onDesktopEvent, invokeDesktop } from '@/lib/desktop';
import { tr } from '@/lib/i18n';
import { CHILL_PATH, isModeSwitchKey, setShellMode, useShellMode, type ShellMode } from '@/lib/uiMode';
import { cn } from '@/lib/utils';

/** Persistent shell: the navigation rail/sidebar, Dynamic Stage, and alerts
 *  mount once; pages swap through the Outlet. */
export default function AppLayout() {
  const { search } = useLocation();
  const popout = isPopoutSearch(search);
  const shellMode = useShellMode();
  return (
    <NotificationsProvider suppressBackground={popout}>
      <StageProvider disabled={shellMode !== 'stage' || popout}>
        <ActiveViewProvider mirror={!popout}>
          <AppShell shellMode={shellMode} />
        </ActiveViewProvider>
      </StageProvider>
    </NotificationsProvider>
  );
}

function AppShell({ shellMode }: { shellMode: ShellMode }) {
  const [mobileNavOpen, setMobileNavOpen] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const { pathname, search } = useLocation();
  const navigate = useNavigate();
  const stage = useOptionalStage();
  const chill = pathname === CHILL_PATH;
  const popout = isPopoutSearch(search);
  const showStage = shellMode === 'stage' && !popout && pathname === '/home';
  const stageSplitActive = Boolean(
    showStage && stage?.isOpen && !stage.isMobileViewport && !stage.isTabletViewport,
  );
  const mainPath = (() => {
    if (!popout) return undefined;
    const params = new URLSearchParams(search);
    params.delete('popout');
    const qs = params.toString();
    return qs ? `${pathname}?${qs}` : pathname;
  })();

  // Global workspace shortcuts:
  // - Ctrl/Cmd+Shift+. toggles Dynamic Stage <-> Classic Dual-Rail
  // - Ctrl/Cmd+Shift+\ expands/restores open Stage
  // - Alt+ArrowLeft / Alt+ArrowRight navigates Stage history
  // - Ctrl/Cmd+K toggles CommandPalette
  // - Ctrl/Cmd+[ toggles the sidebar / threads drawer
  // - Ctrl/Cmd+N starts a new chat in desktop builds
  // - Escape closes the non-mobile Stage when no modal/menu/drawer is open
  // - G D / G A / G P / G I jump or summon Stage views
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
      if (isModeSwitchKey(event)) {
        if (!popout && !event.defaultPrevented) {
          clearChord();
          event.preventDefault();
          setShellMode(shellMode === 'stage' ? 'classic' : 'stage');
        }
        return;
      }

      if (
        (event.ctrlKey || event.metaKey) &&
        event.shiftKey &&
        !event.altKey &&
        (event.code === 'Backslash' || event.key === '\\' || event.key === '|')
      ) {
        if (
          shellMode === 'stage' &&
          !popout &&
          stage?.isOpen &&
          !event.defaultPrevented &&
          !isEditable(event.target)
        ) {
          clearChord();
          event.preventDefault();
          stage.toggleExpand();
        }
        return;
      }

      if (event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey) {
        if (
          shellMode === 'stage' &&
          !popout &&
          stage?.isOpen &&
          !event.defaultPrevented &&
          !isEditable(event.target)
        ) {
          if (event.key === 'ArrowLeft' && stage.canGoBack) {
            clearChord();
            event.preventDefault();
            stage.goBack();
          } else if (event.key === 'ArrowRight' && stage.canGoForward) {
            clearChord();
            event.preventDefault();
            stage.goForward();
          }
        }
        return;
      }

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

      if (event.key === 'Escape' && !event.ctrlKey && !event.metaKey && !event.altKey && !event.shiftKey) {
        clearChord();
        if (
          shellMode === 'stage' &&
          !popout &&
          stage?.isOpen &&
          !stage.isMobileViewport &&
          !mobileNavOpen &&
          !paletteOpen &&
          !event.defaultPrevented &&
          !isEditable(event.target) &&
          !document.querySelector('[role="dialog"]:not(#dynamic-stage), [role="menu"]')
        ) {
          event.preventDefault();
          stage.closeStage();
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
        const openInStage = shellMode === 'stage' && pathname === '/home' && stage !== null;
        if (key === 'd') {
          event.preventDefault();
          navigate('/dashboard');
        } else if (key === 'a') {
          event.preventDefault();
          if (openInStage) stage.openStage({ kind: 'agent' }, { source: 'user' });
          else navigate('/agents');
        } else if (key === 'p') {
          event.preventDefault();
          if (openInStage) stage.openStage({ kind: 'project' }, { source: 'user' });
          else navigate('/projects');
        } else if (key === 'i') {
          event.preventDefault();
          if (openInStage) stage.openStage({ kind: 'inbox' }, { source: 'user' });
          else navigate('/inbox');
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
  }, [chill, mobileNavOpen, navigate, paletteOpen, pathname, popout, shellMode, stage]);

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
      {shellMode === 'stage' ? (
        <AmbientRail
          mobileOpen={mobileNavOpen}
          onNavigate={() => setMobileNavOpen(false)}
          onOpenSearch={() => setPaletteOpen(true)}
          searchOpen={paletteOpen}
        />
      ) : (
        <Sidebar
          mobileOpen={mobileNavOpen}
          onNavigate={() => setMobileNavOpen(false)}
          onOpenSearch={() => setPaletteOpen(true)}
        />
      )}
      </>)}
      <main
        id="main-content"
        className={cn(
          'flex min-h-0 min-w-0 flex-1 flex-col',
          stageSplitActive && 'lg:min-w-[380px]',
        )}
      >
        <Outlet />
      </main>
      {showStage && (
        <>
          <StagePane popout={popout} />
          <MobileStageSheet />
        </>
      )}
      {/* "Marked as done · Undo", from the chat header or a sidebar row. */}
      <ThreadDoneToast />
      </div>
    </div>
  );
}
