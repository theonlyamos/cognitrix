import { useCallback, useEffect, useLayoutEffect, useRef, useState, type CSSProperties } from 'react';
import {
  House as DashboardIcon, Bot as BotIcon, ListChecks as ListChecksIcon,
  LibraryBig as LibraryIcon, Mic as MicIcon, CreditCard as CardIcon, FolderKanban as ProjectsIcon,
  Plus as PlusIcon, MessagesSquare as BoardIcon, Search as SearchIcon, Swords as ArenaIcon,
  Network as SwarmsIcon, Ellipsis as MoreIcon, PanelLeftClose as PanelCloseIcon,
  PanelLeftOpen as PanelOpenIcon, Square as StopIcon, ExternalLink as ExternalLinkIcon, X as CloseIcon, type LucideIcon,
} from 'lucide-react';
import { Link, useLocation, useNavigate } from 'react-router-dom';
import { useOptionalNotifications } from '@/context/NotificationsContext';
import { InstallIconButton } from '@/components/InstallCognitrix';
import AccountMenu from '@/components/AccountMenu';
import { SidebarArtwork } from '@/components/ThemeArtwork';
import NotificationPopover from '@/components/NotificationPopover';
import SidebarChats from '@/components/SidebarChats';
import { BellIcon } from '@/components/TitleBar';
import { newChatHref } from '@/lib/chatNav';
import { useRunningSwarms } from '@/lib/swarms';
import { useT, type MessageKey, tr, trn } from '@/lib/i18n';
import { cn } from '@/lib/utils';

type NavItem = { path: string; label: MessageKey; icon: LucideIcon; badge?: MessageKey; shortcut?: string };

export const TOGGLE_SIDEBAR_EVENT = 'cognitrix:toggle-sidebar';
export const SIDEBAR_STATE_CHANGED_EVENT = 'cognitrix:sidebar-state-changed';

// Primary destinations on the permanent 52px left icon rail.
const NAV: NavItem[] = [
  { path: '/dashboard', label: 'nav.dashboard', icon: DashboardIcon, shortcut: 'G D' },
  { path: '/agents', label: 'nav.agents', icon: BotIcon, shortcut: 'G A' },
  { path: '/projects', label: 'nav.projects', icon: ProjectsIcon, shortcut: 'G P' },
];

// Secondary destinations anchored inside the More popover (two visual groups).
const MORE_TOP: NavItem[] = [
  { path: '/apps', label: 'nav.apps', icon: LibraryIcon },
  { path: '/tasks', label: 'nav.tasks', icon: ListChecksIcon },
  { path: '/arena', label: 'nav.arena', icon: ArenaIcon, badge: 'nav.new' },
  { path: '/board', label: 'nav.board', icon: BoardIcon },
];
const MORE_BOTTOM: NavItem[] = [
  { path: '/swarms', label: 'nav.swarms', icon: SwarmsIcon },
  { path: '/meetings', label: 'nav.meetings', icon: MicIcon },
  { path: '/payments', label: 'nav.payments', icon: CardIcon },
];
const MORE: NavItem[] = [...MORE_TOP, ...MORE_BOTTOM];

// Pages that hang under a main place, so that place stays lit.
const ALSO: Record<string, string[]> = {
  '/agents': ['/teams'],
  '/apps': ['/artifacts', '/knowledge'],
};

const COLLAPSED_KEY = 'sidebar.collapsed';

function loadCollapsed() {
  try {
    return localStorage.getItem(COLLAPSED_KEY) === '1';
  } catch {
    return false;
  }
}

interface SidebarProps {
  mobileOpen?: boolean;
  onNavigate?: () => void;
  /** Opens the Ctrl/Cmd+K search palette. */
  onOpenSearch?: () => void;
}

/**
 * Option A v3 Dual-Rail Workspace:
 * - Desktop: permanent 52px left icon rail (logo, primary nav, anchored More
 *   popover, bottom utility cluster) + collapsible 256px Chat & Project column
 *   (collapses to 52px Rail-Only Focus Mode with quick project-dot flyouts).
 * - Mobile: full-height slide-over drawer with the chat/project list above a
 *   touch-sized bottom navigation dock.
 */
export default function Sidebar({ mobileOpen = false, onNavigate, onOpenSearch }: SidebarProps) {
  const location = useLocation();
  const navigate = useNavigate();
  const t = useT();
  const notifications = useOptionalNotifications();
  const waiting = notifications?.inbox.length ?? 0;
  const [collapsed, setCollapsed] = useState(loadCollapsed);
  const collapsedRef = useRef(collapsed);
  collapsedRef.current = collapsed;
  const [focusRailSlot, setFocusRailSlot] = useState<HTMLDivElement | null>(null);

  const under = (path: string) => location.pathname === path || location.pathname.startsWith(`${path}/`);
  const isActive = (path: string) => under(path) || (ALSO[path] ?? []).some(under);
  const activeMoreItem = MORE.find((item) => isActive(item.path)) ?? null;
  const moreActive = activeMoreItem !== null;

  const [moreOpen, setMoreOpen] = useState(false);
  const moreBtnRef = useRef<HTMLButtonElement>(null);
  const morePopRef = useRef<HTMLDivElement>(null);
  const [moreStyle, setMoreStyle] = useState<CSSProperties>({});

  const [bellOpen, setBellOpen] = useState(false);
  const bellBtnRef = useRef<HTMLButtonElement>(null);
  const [swarmsOpen, setSwarmsOpen] = useState(false);
  const swarmsBtnRef = useRef<HTMLButtonElement>(null);
  const swarmsPopRef = useRef<HTMLDivElement>(null);
  const [swarmsStoppingAll, setSwarmsStoppingAll] = useState(false);
  const [swarmsStoppingIds, setSwarmsStoppingIds] = useState<Set<string>>(() => new Set());
  const closeSwarms = useCallback(() => setSwarmsOpen(false), []);
  const { swarms, loading: swarmsLoading, stopOne: stopSwarmOne, stopAll: stopSwarmsAll } = useRunningSwarms(swarmsOpen);

  useEffect(() => setMoreOpen(false), [location.pathname]);
  useEffect(() => setBellOpen(false), [location.pathname]);
  useEffect(() => setSwarmsOpen(false), [location.pathname, location.search]);

  const toggle = useCallback(() => {
    const next = !collapsedRef.current;
    collapsedRef.current = next;
    try {
      localStorage.setItem(COLLAPSED_KEY, next ? '1' : '0');
    } catch {
      /* ignore */
    }
    setCollapsed(next);
    if (typeof window !== 'undefined') {
      window.dispatchEvent(new Event(SIDEBAR_STATE_CHANGED_EVENT));
    }
  }, []);

  // Listen for Cmd/Ctrl+[ shortcut from AppLayout.
  useEffect(() => {
    window.addEventListener(TOGGLE_SIDEBAR_EVENT, toggle);
    return () => window.removeEventListener(TOGGLE_SIDEBAR_EVENT, toggle);
  }, [toggle]);

  // Anchor the More popover next to the More rail button on desktop, or above the bottom dock on phone.
  useLayoutEffect(() => {
    if (!moreOpen) return;
    const place = () => {
      const rect = moreBtnRef.current?.getBoundingClientRect();
      if (!rect) return;
      if (window.innerWidth >= 768) {
        const estimatedHeight = 250;
        const top = Math.max(10, Math.min(rect.top - 8, window.innerHeight - estimatedHeight - 12));
        setMoreStyle({ left: rect.right + 10, top });
      } else {
        setMoreStyle({ left: 12, bottom: Math.max(66, window.innerHeight - rect.top + 8) });
      }
    };
    place();
    window.addEventListener('resize', place);
    return () => window.removeEventListener('resize', place);
  }, [moreOpen]);

  // Dismiss More popover on outside click or Escape.
  useEffect(() => {
    if (!moreOpen) return;
    const onDown = (event: MouseEvent) => {
      const target = event.target as Node;
      if (morePopRef.current?.contains(target) || moreBtnRef.current?.contains(target)) return;
      setMoreOpen(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      setMoreOpen(false);
      moreBtnRef.current?.focus();
    };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [moreOpen]);

  // Dismiss Running Swarms popover on outside click or Escape.
  useEffect(() => {
    if (!swarmsOpen) return;
    const onDown = (event: MouseEvent) => {
      const target = event.target as Node;
      if (swarmsPopRef.current?.contains(target) || swarmsBtnRef.current?.contains(target)) return;
      setSwarmsOpen(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      setSwarmsOpen(false);
      swarmsBtnRef.current?.focus();
    };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [swarmsOpen]);

  const handleStopOne = async (swarmId: string) => {
    setSwarmsStoppingIds((prev) => new Set(prev).add(swarmId));
    try {
      await stopSwarmOne(swarmId);
    } finally {
      setSwarmsStoppingIds((prev) => {
        const next = new Set(prev);
        next.delete(swarmId);
        return next;
      });
    }
  };

  const handleStopAll = async () => {
    setSwarmsStoppingAll(true);
    try {
      await stopSwarmsAll();
    } finally {
      setSwarmsStoppingAll(false);
    }
  };

  // Focus Mode applies on desktop when collapsed (never collapses the mobile drawer).
  const isFocusRail = collapsed && !mobileOpen;

  const railNavLink = (item: NavItem, extraClass?: string) => {
    const active = isActive(item.path);
    const Icon = item.icon;
    const label = t(item.label);
    return (
      <Link
        key={item.path}
        to={item.path}
        aria-label={label}
        aria-current={active ? 'page' : undefined}
        onClick={() => { setMoreOpen(false); onNavigate?.(); }}
        className={cn(
          'cx-rail-trigger relative flex h-12 min-h-11 w-full flex-col items-center justify-center gap-0.5 rounded-[10px] border border-transparent text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg md:h-[38px] md:min-h-0 md:w-[38px] md:flex-none md:gap-0',
          active && 'cx-rail-active border-line bg-panel text-fg shadow-[0_1px_2px_rgba(0,0,0,0.06)]',
          extraClass,
        )}
      >
        <Icon className="h-[17px] w-[17px] flex-none" strokeWidth={1.9} aria-hidden="true" />
        <span className="text-[10px] font-semibold leading-none md:sr-only">{label}</span>
        <span aria-hidden="true" className="cx-rail-tip">
          <span>{label}</span>
          {item.shortcut && <kbd className="cx-rail-tip-kbd">{item.shortcut}</kbd>}
        </span>
      </Link>
    );
  };

  const morePopoverLink = (item: NavItem) => {
    const active = isActive(item.path);
    const Icon = item.icon;
    const label = t(item.label);
    return (
      <Link
        key={item.path}
        to={item.path}
        aria-current={active ? 'page' : undefined}
        onClick={() => { setMoreOpen(false); onNavigate?.(); }}
        className={cn(
          'flex min-h-11 items-center gap-2 rounded-lg px-2 text-left text-[12.5px] font-medium transition-colors hover:bg-panel-2 md:min-h-0 md:h-[34px]',
          active ? 'bg-panel-2 font-semibold text-fg' : 'text-fg',
        )}
      >
        <Icon className="h-[15px] w-[15px] flex-none text-fg-dim" strokeWidth={1.9} aria-hidden="true" />
        <span className="min-w-0 flex-1 truncate">{label}</span>
        {item.badge && (
          <span className="flex-none rounded-full bg-accent px-1.5 py-px text-[9.5px] font-bold text-accent-foreground">
            {t(item.badge)}
          </span>
        )}
      </Link>
    );
  };

  // On wide screens the sidebar must not have a transform: a transform makes
  // the aside a stacking context and the containing block of its `fixed`
  // popovers (More popover, Running Swarms popover, Focus Mode flyouts,
  // inbox popover), so page content later in the DOM would sit on top of them.
  // md:transform-none, not md:translate-x-0.
  return (
    <aside
      id="primary-navigation"
      aria-label={tr('ui.sidebar.primaryNavigation')}
      data-mobile-open={mobileOpen}
      data-collapsed={collapsed}
      className={cn(
        'fixed inset-y-0 left-0 z-50 flex h-dvh w-[min(88vw,336px)] flex-none flex-col border-r border-line bg-panel pb-safe pl-safe pt-safe transition-transform duration-200 md:visible md:relative md:z-auto md:h-full md:flex-row md:p-0 md:transform-none md:transition-[width]',
        mobileOpen ? 'visible translate-x-0' : 'invisible -translate-x-full',
        collapsed ? 'md:w-[52px]' : 'md:w-[308px]',
      )}
    >
      {/* ── 1. Permanent 52px Left Icon Rail (desktop) / 5-Item Bottom Nav Rail Dock (mobile drawer) ── */}
      <div
        data-testid="app-rail"
        className="cx-rail-surface order-2 flex flex-none flex-col border-t border-line md:order-1 md:h-full md:w-[52px] md:items-center md:gap-1 md:border-r md:border-t-0 md:px-0 md:py-2.5"
      >
        {/* Brand logo (desktop rail top) */}
        <Link
          to="/dashboard"
          onClick={onNavigate}
          aria-label={tr('ui.sidebar.cognitrixHome')}
          className="cx-rail-trigger relative hidden h-8 min-h-11 w-8 flex-none place-items-center rounded-[9px] bg-accent text-accent-foreground shadow-[0_1px_2px_rgba(0,0,0,0.12)] md:order-1 md:mb-1.5 md:grid md:min-h-0"
        >
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <path d="M13 2 4 14h7l-1 8 9-12h-7z" />
          </svg>
          <span aria-hidden="true" className="cx-rail-tip">
            <span>{tr('ui.sidebar.cognitrix')}</span>
          </span>
        </Link>

        {/* Rail-Only Focus Mode top controls (Expand, New chat, Search) */}
        {isFocusRail && (
          <div className="hidden flex-none flex-col items-center gap-1 md:order-2 md:flex" data-testid="focus-rail-actions">
            <button
              type="button"
              onClick={toggle}
              aria-label={t('nav.expandSidebar')}
              aria-expanded={false}
              title={tr('ui.sidebar.shortcutTitle', { label: t('nav.expandSidebar'), key: '⌘[' })}
              className="cx-rail-trigger relative grid h-[38px] w-[38px] flex-none place-items-center rounded-[10px] border border-transparent text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg"
            >
              <PanelOpenIcon className="h-[16px] w-[16px]" strokeWidth={1.9} aria-hidden="true" />
              <span aria-hidden="true" className="cx-rail-tip">
                <span>{tr('ui.sidebar.expandList')}</span>
                <kbd className="cx-rail-tip-kbd">⌘[</kbd>
              </span>
            </button>
            <button
              type="button"
              onClick={() => { onNavigate?.(); navigate(newChatHref()); }}
              aria-label={t('nav.newChat')}
              title={tr('ui.sidebar.shortcutTitle', { label: t('nav.newChat'), key: '⌘N' })}
              className="cx-rail-trigger relative grid h-[38px] w-[38px] flex-none place-items-center rounded-[10px] border border-transparent text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg"
            >
              <PlusIcon className="h-[16px] w-[16px]" strokeWidth={2.2} aria-hidden="true" />
              <span aria-hidden="true" className="cx-rail-tip">
                <span>{t('nav.newChat')}</span>
                <kbd className="cx-rail-tip-kbd">⌘N</kbd>
              </span>
            </button>
            <button
              type="button"
              onClick={() => { onNavigate?.(); onOpenSearch?.(); }}
              aria-label={t('nav.search')}
              title={tr('ui.sidebar.tCtrlK', { t: t('nav.search') })}
              className="cx-rail-trigger relative grid h-[38px] w-[38px] flex-none place-items-center rounded-[10px] border border-transparent text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg"
            >
              <SearchIcon className="h-[15px] w-[15px]" strokeWidth={2} aria-hidden="true" />
              <span aria-hidden="true" className="cx-rail-tip">
                <span>{t('nav.search')}</span>
                <kbd className="cx-rail-tip-kbd">⌘K</kbd>
              </span>
            </button>
            <span aria-hidden="true" className="my-1 h-px w-6 flex-none bg-line" />
          </div>
        )}

        {/* Mobile 5-item bottom nav rail dock (Home, Agents, Projects, More, Inbox); unwraps into desktop rail via md:contents */}
        <div data-testid="mobile-nav-dock" className="order-2 grid grid-cols-5 gap-0.5 px-1.5 py-1 md:contents">
          {/* Primary navigation + anchored More popover */}
          <nav
            aria-label={tr('ui.sidebar.main')}
            className="relative col-span-4 grid grid-cols-4 gap-0.5 md:order-3 md:flex md:flex-none md:flex-col md:items-center md:gap-1"
          >
            {NAV.map((item) => railNavLink(item))}
            {activeMoreItem && !moreOpen && railNavLink(activeMoreItem, 'hidden md:flex')}
            <button
              ref={moreBtnRef}
              type="button"
              aria-label={t('nav.more')}
              aria-haspopup="dialog"
              aria-expanded={moreOpen}
              onClick={() => { setSwarmsOpen(false); setBellOpen(false); setMoreOpen((v) => !v); }}
              className={cn(
                'cx-rail-trigger relative flex h-12 min-h-11 w-full flex-col items-center justify-center gap-0.5 rounded-[10px] border border-transparent text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg md:h-[38px] md:min-h-0 md:w-[38px] md:flex-none md:gap-0',
                moreOpen && 'cx-rail-active border-line bg-panel text-fg shadow-[0_1px_2px_rgba(0,0,0,0.06)]',
                !moreOpen && moreActive && 'border-line bg-panel text-fg shadow-[0_1px_2px_rgba(0,0,0,0.06)] md:border-transparent md:bg-transparent md:text-fg-dim md:shadow-none',
              )}
            >
              <MoreIcon className="h-[17px] w-[17px] flex-none" strokeWidth={1.9} aria-hidden="true" />
              <span className="text-[10px] font-semibold leading-none md:sr-only">{t('nav.more')}</span>
              <span aria-hidden="true" className="cx-rail-tip">
                <span>{t('nav.more')}</span>
                <kbd className="cx-rail-tip-kbd">{tr('ui.sidebar.appsAndTasks')}</kbd>
              </span>
            </button>

            {moreOpen && (
              <div
                ref={morePopRef}
                role="dialog"
                aria-label={tr('ui.sidebar.moreTools')}
                style={moreStyle}
                className="animate-rise fixed z-50 w-[248px] max-w-[calc(100vw-24px)] rounded-xl border border-line bg-panel p-2 text-fg shadow-panel"
              >
                <div className="mb-1.5 flex items-center justify-between border-b border-line px-1.5 pb-1.5 text-[10.5px] font-bold uppercase tracking-[0.06em] text-fg-dim">
                  <span>{t('nav.more')}</span>
                </div>
                <div className="grid grid-cols-2 gap-0.5">
                  {MORE_TOP.map(morePopoverLink)}
                </div>
                <div className="mx-1 my-1.5 h-px bg-line" />
                <div className="grid grid-cols-2 gap-0.5">
                  {MORE_BOTTOM.map(morePopoverLink)}
                </div>
              </div>
            )}
          </nav>

          {/* 5th dock item on mobile / Inbox bell on desktop bottom cluster */}
          <div className={cn('relative col-span-1 flex md:order-6 md:flex-none', !notifications && 'md:hidden')}>
            <button
              ref={bellBtnRef}
              type="button"
              aria-label={notifications
                ? (waiting ? `${t('nav.inbox')}: ${waiting} ${t('nav.waiting')}` : notifications.unread ? tr('ui.sidebar.tUnreadNew', { t: t('nav.inbox'), unread: notifications.unread }) : t('nav.inbox'))
                : t('nav.inbox')}
              title={t('nav.inbox')}
              aria-expanded={notifications ? bellOpen : undefined}
              aria-haspopup={notifications ? 'dialog' : undefined}
              aria-current={!notifications && isActive('/inbox') ? 'page' : undefined}
              onClick={() => {
                setMoreOpen(false);
                setSwarmsOpen(false);
                if (notifications) setBellOpen((open) => !open);
                else { onNavigate?.(); navigate('/inbox'); }
              }}
              className={cn(
                'cx-rail-trigger relative flex h-12 min-h-11 w-full flex-col items-center justify-center gap-0.5 rounded-[10px] border border-transparent text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg md:h-[38px] md:min-h-0 md:w-[38px] md:gap-0',
                (bellOpen || isActive('/inbox')) && 'cx-rail-active border-line bg-panel text-fg shadow-[0_1px_2px_rgba(0,0,0,0.06)]',
              )}
            >
              <BellIcon />
              <span className="text-[10px] font-semibold leading-none md:sr-only">{t('nav.inbox')}</span>
              {notifications && (waiting > 0 || notifications.unread > 0) && (
                <span
                  aria-hidden="true"
                  className={cn(
                    'absolute right-2 top-1 grid h-4 min-w-4 place-items-center rounded-full border border-panel px-1 font-mono text-[9.5px] font-bold md:right-0.5',
                    waiting > 0 ? 'bg-warn text-warn-foreground' : 'bg-accent text-accent-foreground',
                  )}
                >
                  {(waiting || notifications.unread) > 9 ? '9+' : waiting || notifications.unread}
                </span>
              )}
              <span aria-hidden="true" className="cx-rail-tip">
                <span>{tr('ui.sidebar.inboxAndApprovals')}</span>
                {notifications && (waiting > 0 || notifications.unread > 0) && (
                  <kbd className="cx-rail-tip-kbd">{waiting || notifications.unread}</kbd>
                )}
              </span>
            </button>
            {notifications && bellOpen && <NotificationPopover placement="sidebar" triggerRef={bellBtnRef} onClose={() => setBellOpen(false)} />}
          </div>
        </div>

        {/* Focus Mode slot for quick project-dot flyouts & chat rail */}
        {isFocusRail ? (
          <>
            <span aria-hidden="true" className="my-1 hidden h-px w-6 flex-none bg-line md:order-4 md:block" />
            <div
              ref={setFocusRailSlot}
              data-testid="focus-rail-slot"
              className="hidden min-h-0 w-full flex-1 flex-col items-center md:order-4 md:flex"
            />
          </>
        ) : (
          <span aria-hidden="true" className="hidden md:order-4 md:block md:flex-1" />
        )}

        {/* Mobile utility row above the 5-item dock / Desktop bottom utility cluster */}
        <div className="order-1 flex items-center justify-between gap-1 border-b border-line px-2 py-1 md:contents">
          <div className="min-w-0 flex-1 md:order-7 md:mt-0.5 md:flex-none">
            <AccountMenu collapsed rail onNavigate={onNavigate} />
          </div>

          <div className="flex flex-none items-center gap-1 md:contents">
            <InstallIconButton
              onNavigate={onNavigate}
              className="grid h-11 w-11 flex-none place-items-center rounded-[10px] text-accent-ink transition-colors hover:bg-panel-2 md:order-5 md:h-[38px] md:w-[38px]"
            />

            {swarms.length > 0 && (
              <div className="relative flex-none md:order-5">
                <button
                  ref={swarmsBtnRef}
                  type="button"
                  onClick={() => { setMoreOpen(false); setBellOpen(false); setSwarmsOpen((open) => !open); }}
                  aria-haspopup="dialog"
                  aria-expanded={swarmsOpen}
                  aria-label={trn(swarms.length, 'ui.sidebar.activeSwarmsCount_one', 'ui.sidebar.activeSwarmsCount_other')}
                  title={trn(swarms.length, 'ui.sidebar.activeSwarmsTitle_one', 'ui.sidebar.activeSwarmsTitle_other')}
                  className={cn(
                    'cx-rail-trigger relative grid min-h-11 min-w-11 place-items-center rounded-[10px] border border-transparent text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg md:h-[38px] md:min-h-0 md:min-w-0 md:w-[38px]',
                    swarmsOpen && 'border-line bg-panel text-fg shadow-[0_1px_2px_rgba(0,0,0,0.06)]',
                  )}
                >
                  <SwarmsIcon className="h-[17px] w-[17px]" strokeWidth={1.9} aria-hidden="true" />
                  <span
                    aria-hidden="true"
                    className="absolute right-0.5 top-1 grid h-4 min-w-4 place-items-center rounded-full border border-panel bg-accent px-1 font-mono text-[9.5px] font-bold text-accent-foreground"
                  >
                    {swarms.length > 9 ? '9+' : swarms.length}
                  </span>
                  <span aria-hidden="true" className="cx-rail-tip">
                    <span>{tr('ui.sidebar.activeSwarms')}</span>
                    <kbd className="cx-rail-tip-kbd">{tr('ui.sidebar.nLive', { n: swarms.length })}</kbd>
                  </span>
                </button>

                {swarmsOpen && (
                  <div
                    ref={swarmsPopRef}
                    role="dialog"
                    aria-label={tr('ui.runningSwarmsDrawer.activeSwarms')}
                    className="animate-rise fixed bottom-[calc(7.25rem+env(safe-area-inset-bottom,0px))] left-3 z-50 w-[280px] max-w-[calc(100vw-24px)] rounded-xl border border-line bg-panel p-2.5 text-fg shadow-panel md:bottom-14 md:left-[58px]"
                  >
                    <div className="mb-2 flex items-center justify-between border-b border-line pb-2">
                      <span className="text-[11px] font-bold uppercase tracking-[0.06em] text-fg-dim">
                        {tr('ui.runningSwarmsDrawer.activeSwarms')}
                      </span>
                      <span className="inline-flex items-center gap-1 rounded-full border border-accent-ink/30 bg-accent/20 px-2 py-0.5 font-mono text-[10px] font-bold text-accent-ink">
                        <span aria-hidden="true">●</span>
                        {trn(swarms.length, 'ui.sidebar.countActive_one', 'ui.sidebar.countActive_other')}
                      </span>
                    </div>
                    <div className="max-h-[260px] space-y-1.5 overflow-y-auto [scrollbar-width:thin]">
                      {swarmsLoading && swarms.length === 0 ? (
                        <p className="py-4 text-center text-[12px] text-fg-dim">{tr('ui.runningSwarmsDrawer.loadingActiveSwarms')}</p>
                      ) : (
                        swarms.map((swarm) => {
                          const l = swarm.ledger;
                          const ended = l.done + l.failed + l.stopped;
                          const pct = l.total ? Math.round((ended / l.total) * 100) : 0;
                          const stopping = swarmsStoppingAll || swarmsStoppingIds.has(swarm.id);
                          const parentHref = swarm.task_id
                            ? `/tasks/${encodeURIComponent(swarm.task_id)}`
                            : swarm.session_id
                              ? `/home?chat=${encodeURIComponent(swarm.session_id)}`
                              : null;
                          return (
                            <div key={swarm.id} className="rounded-lg border border-line bg-bg p-2 text-[12px]">
                              <div className="flex items-start justify-between gap-2">
                                <div className="min-w-0 flex-1">
                                  <div className="truncate font-semibold text-fg">
                                    {swarm.title || tr('ui.runningSwarmsDrawer.swarm')}
                                  </div>
                                  <div className="mt-0.5 flex items-center gap-1 font-mono text-[10.5px] text-fg-dim">
                                    {swarm.agent_name && <span className="truncate">{swarm.agent_name}</span>}
                                    {swarm.agent_name && <span aria-hidden="true">·</span>}
                                    <span>{ended}/{l.total}</span>
                                  </div>
                                </div>
                                <button
                                  type="button"
                                  disabled={stopping}
                                  onClick={() => void handleStopOne(swarm.id)}
                                  aria-label={tr('ui.runningSwarmsDrawer.stopName', { name: swarm.title || tr('ui.runningSwarmsDrawer.swarmLower') })}
                                  className="inline-flex min-h-11 flex-none items-center rounded border border-danger/40 px-2.5 text-[11px] font-medium text-danger-ink hover:bg-danger/10 disabled:opacity-45 md:min-h-0 md:px-1.5 md:py-0.5 md:text-[10.5px]"
                                >
                                  {stopping ? tr('ui.runningSwarmsDrawer.stopping') : tr('ui.runningSwarmsDrawer.stop')}
                                </button>
                              </div>
                              <div className="mt-1.5 h-1 overflow-hidden rounded-full bg-panel-2">
                                <div className="h-full rounded-full bg-accent transition-all" style={{ width: `${pct}%` }} />
                              </div>
                              {parentHref && (
                                <Link
                                  to={parentHref}
                                  onClick={() => { closeSwarms(); onNavigate?.(); }}
                                  className="mt-1.5 inline-flex min-h-11 items-center gap-1 text-[11px] font-medium text-accent-ink hover:underline md:min-h-0"
                                >
                                  <span>{swarm.task_id ? tr('ui.runningSwarmsDrawer.openTask') : tr('ui.runningSwarmsDrawer.openParentChat')}</span>
                                  <ExternalLinkIcon className="h-3 w-3" aria-hidden="true" />
                                </Link>
                              )}
                            </div>
                          );
                        })
                      )}
                    </div>
                    <div className="mt-2 flex items-center justify-between border-t border-line pt-2">
                      <Link
                        to="/swarms"
                        onClick={() => { closeSwarms(); onNavigate?.(); }}
                        className="inline-flex min-h-11 items-center text-[11.5px] font-medium text-accent-ink hover:underline md:min-h-0"
                      >
                        {tr('ui.sidebar.openSwarms')}
                      </Link>
                      <button
                        type="button"
                        disabled={swarmsStoppingAll}
                        onClick={() => void handleStopAll()}
                        className="inline-flex min-h-11 items-center gap-1 rounded-md border border-danger/40 px-2.5 text-[11px] font-medium text-danger-ink hover:bg-danger/10 disabled:opacity-45 md:min-h-0 md:px-2 md:py-0.5"
                      >
                        <StopIcon className="h-2.5 w-2.5 fill-current" aria-hidden="true" />
                        <span>{swarmsStoppingAll ? tr('ui.runningSwarmsDrawer.stopping') : tr('ui.runningSwarmsDrawer.stopAll')}</span>
                      </button>
                    </div>
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      </div>

      {/* ── 2. Collapsible 256px Chat & Project Column (desktop) / Drawer Body (mobile) ── */}
      <div
        data-testid="sidebar-column"
        aria-label={tr('ui.sidebar.projectsAndChats')}
        className={cn(
          'relative order-1 flex min-h-0 flex-1 flex-col bg-panel md:order-2 md:w-[256px] md:flex-none',
          collapsed && 'md:hidden',
        )}
      >
        <SidebarArtwork className={collapsed ? 'md:hidden' : undefined} />

        {/* Compact top bar: + New chat, Search ⌘K, Collapse ⌘[ (desktop) / Close × (mobile drawer) */}
        {!isFocusRail && (
          <div className="relative flex flex-none items-center gap-1.5 border-b border-line px-2.5 py-2">
            <button
              type="button"
              onClick={() => { onNavigate?.(); navigate(newChatHref()); }}
              className="flex min-h-11 min-w-0 flex-1 items-center gap-1.5 rounded-lg border border-line bg-bg px-2.5 text-[13.5px] font-semibold text-fg transition-colors hover:border-fg-dim hover:bg-panel-2 md:h-8 md:min-h-0 md:text-[12.5px]"
            >
              <PlusIcon className="h-3.5 w-3.5 flex-none" strokeWidth={2.3} aria-hidden="true" />
              <span className="min-w-0 flex-1 truncate text-left">{t('nav.newChat')}</span>
            </button>
            <button
              type="button"
              onClick={() => { onNavigate?.(); onOpenSearch?.(); }}
              aria-label={t('nav.search')}
              title={tr('ui.sidebar.tCtrlK', { t: t('nav.search') })}
              className="flex min-h-11 min-w-11 flex-none items-center justify-center gap-1 rounded-lg border border-line bg-bg px-2 text-[10.5px] text-fg-dim transition-colors hover:border-fg-dim hover:text-fg md:h-8 md:min-h-0 md:min-w-0"
            >
              <SearchIcon className="h-3.5 w-3.5 flex-none" strokeWidth={2} aria-hidden="true" />
              <kbd className="hidden font-mono text-[10px] md:inline">⌘K</kbd>
            </button>
            {onNavigate && (
              <button
                type="button"
                onClick={onNavigate}
                aria-label={tr('ui.sidebar.closeDrawer')}
                className="grid h-11 w-11 flex-none place-items-center rounded-lg text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg md:hidden"
              >
                <CloseIcon className="h-4 w-4" strokeWidth={2.2} aria-hidden="true" />
              </button>
            )}
            <button
              type="button"
              onClick={toggle}
              aria-label={t('nav.collapseSidebar')}
              aria-expanded={!collapsed}
              title={tr('ui.sidebar.shortcutTitle', { label: t('nav.collapseSidebar'), key: '⌘[' })}
              className="hidden h-8 w-8 flex-none place-items-center rounded-lg text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg md:grid"
            >
              <PanelCloseIcon className="h-[15px] w-[15px]" strokeWidth={1.9} aria-hidden="true" />
            </button>
          </div>
        )}

        {/* Chat & Project list (portals its focus rail into the 52px rail when collapsed) */}
        <div data-testid="sidebar-scroll" className="relative flex min-h-0 flex-1 flex-col overflow-hidden">
          <SidebarChats
            collapsed={collapsed}
            onExpand={toggle}
            onNavigate={onNavigate}
            railSlot={isFocusRail ? focusRailSlot : null}
          />
        </div>
      </div>
    </aside>
  );
}
