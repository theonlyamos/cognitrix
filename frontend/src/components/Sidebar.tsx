import { useCallback, useEffect, useRef, useState } from 'react';
import {
  House as DashboardIcon, Bot as BotIcon, ListChecks as ListChecksIcon,
  LibraryBig as LibraryIcon, Mic as MicIcon, CreditCard as CardIcon, FolderKanban as ProjectsIcon,
  Plus as PlusIcon, MessagesSquare as BoardIcon, Search as SearchIcon, Swords as ArenaIcon, Network as SwarmsIcon, Ellipsis as MoreIcon, PanelLeft as PanelLeftIcon, type LucideIcon,
} from 'lucide-react';
import { Link, useLocation, useNavigate } from 'react-router-dom';
import { useOptionalNotifications } from '@/context/NotificationsContext';
import { InstallIconButton, InstallOffer } from '@/components/InstallCognitrix';
import AccountMenu from '@/components/AccountMenu';
import { SidebarArtwork } from '@/components/ThemeArtwork';
import NotificationPopover from '@/components/NotificationPopover';
import RunningSwarmsDrawer from '@/components/RunningSwarmsDrawer';
import SidebarChats from '@/components/SidebarChats';
import { BellIcon } from '@/components/TitleBar';
import { newChatHref } from '@/lib/chatNav';
import { useRunningSwarms } from '@/lib/swarms';
import { useT, type MessageKey, tr, trn } from '@/lib/i18n';
import { cn } from '@/lib/utils';

type NavItem = { path: string; label: MessageKey; icon: LucideIcon; badge?: MessageKey };

// The everyday places. Chats are the list below, so there is no Chat item;
// the inbox is the bell at the bottom, next to the account.
const NAV: NavItem[] = [
  { path: '/dashboard', label: 'nav.dashboard', icon: DashboardIcon },
  { path: '/agents', label: 'nav.agents', icon: BotIcon },
  { path: '/projects', label: 'nav.projects', icon: ProjectsIcon },
  { path: '/apps', label: 'nav.apps', icon: LibraryIcon },
  { path: '/tasks', label: 'nav.tasks', icon: ListChecksIcon },
  { path: '/arena', label: 'nav.arena', icon: ArenaIcon, badge: 'nav.new' },
];
// Behind "More".
const MORE: NavItem[] = [
  { path: '/board', label: 'nav.board', icon: BoardIcon },
  { path: '/swarms', label: 'nav.swarms', icon: SwarmsIcon },
  { path: '/meetings', label: 'nav.meetings', icon: MicIcon },
  { path: '/payments', label: 'nav.payments', icon: CardIcon },
];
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
  /** Opens the Ctrl K search. */
  onOpenSearch?: () => void;
}

/**
 * The one sidebar: New chat, search, the main places, every chat, and the
 * account. Collapsed (wide screens), it is a rail of icons and agent
 * thumbnails; on a phone it is a drawer.
 */
export default function Sidebar({ mobileOpen = false, onNavigate, onOpenSearch }: SidebarProps) {
  const location = useLocation();
  const navigate = useNavigate();
  const t = useT();
  const notifications = useOptionalNotifications();
  const waiting = notifications?.inbox.length ?? 0;
  const [collapsed, setCollapsed] = useState(loadCollapsed);
  const under = (path: string) => location.pathname === path || location.pathname.startsWith(`${path}/`);
  const isActive = (path: string) => under(path) || (ALSO[path] ?? []).some(under);
  const moreActive = MORE.some((item) => isActive(item.path));
  const [moreOpen, setMoreOpen] = useState(moreActive);
  const moreList = useRef<HTMLDivElement>(null);
  const [bellOpen, setBellOpen] = useState(false);
  const [swarmsOpen, setSwarmsOpen] = useState(false);
  const closeSwarms = useCallback(() => setSwarmsOpen(false), []);
  const { swarms, loading: swarmsLoading, stopOne: stopSwarmOne, stopAll: stopSwarmsAll } = useRunningSwarms(swarmsOpen);
  useEffect(() => { if (moreActive) setMoreOpen(true); }, [moreActive]);
  useEffect(() => setBellOpen(false), [location.pathname]);
  useEffect(() => setSwarmsOpen(false), [location.pathname, location.search]);

  const toggle = () =>
    setCollapsed((c) => {
      const next = !c;
      try {
        localStorage.setItem(COLLAPSED_KEY, next ? '1' : '0');
      } catch {
        /* ignore */
      }
      return next;
    });
  // Only wide screens collapse; the phone drawer is always full.
  const slim = (cls: string) => (collapsed ? cls : '');

  const link = (item: NavItem) => {
    const active = isActive(item.path);
    const Icon = item.icon;
    const label = t(item.label);
    return (
      <Link
        key={item.path}
        to={item.path}
        aria-current={active ? 'page' : undefined}
        onClick={onNavigate}
        title={collapsed ? label : undefined}
        className={cn(
          'relative flex min-h-11 items-center gap-3 rounded-lg px-2.5 text-[14px] transition-colors md:min-h-[34px]',
          slim('md:justify-center md:px-0'),
          active ? 'bg-panel-2 font-medium text-fg' : 'text-fg/85 hover:bg-panel-2 hover:text-fg',
        )}
      >
        <span className="relative flex-none">
          <Icon className="h-[17px] w-[17px]" strokeWidth={1.9} aria-hidden="true" />
        </span>
        <span className={cn('flex-1 truncate', slim('md:sr-only'))}>{label}</span>
        {item.badge && (
          <span className={cn('flex-none rounded-full bg-accent px-1.5 py-px text-[10.5px] font-semibold text-accent-foreground', slim('md:hidden'))}>
            {t(item.badge)}
          </span>
        )}
      </Link>
    );
  };

  // On wide screens the sidebar must not have a transform: a transform makes
  // the aside a stacking context and the containing block of its `fixed`
  // popovers (the collapsed rail's chat flyout, the inbox popover), so page
  // content later in the DOM, such as the chat transcript, would sit on top
  // of them and take their clicks. md:transform-none, not md:translate-x-0.
  return (
    <aside
      id="primary-navigation"
      aria-label={tr('ui.sidebar.primaryNavigation')}
      data-mobile-open={mobileOpen}
      data-collapsed={collapsed}
      className={cn(
        'fixed inset-y-0 left-0 z-50 flex h-dvh w-[min(88vw,300px)] flex-none flex-col border-r border-line bg-panel pb-safe pl-safe pt-safe transition-transform duration-200 md:visible md:p-0 md:relative md:z-auto md:h-full md:transform-none md:transition-[width]',
        mobileOpen ? 'visible translate-x-0' : 'invisible -translate-x-full',
        collapsed ? 'md:w-16' : 'md:w-[264px]',
      )}
    >
      {/* The theme's drawing, fading out under the first items */}
      <SidebarArtwork className={slim('md:hidden')} />

      {/* Brand and collapse */}
      <div className={cn('relative flex flex-none items-center gap-2.5 px-3.5 pb-2 pt-3.5', slim('md:flex-col md:gap-2 md:px-0'))}>
        <Link to="/dashboard" onClick={onNavigate} aria-label={tr('ui.sidebar.cognitrixHome')} className="flex min-h-11 min-w-0 flex-1 items-center gap-2.5 md:min-h-0">
          <span className="grid h-7 w-7 flex-none place-items-center rounded-lg bg-accent text-accent-foreground">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M13 2 4 14h7l-1 8 9-12h-7z" /></svg>
          </span>
          <span className={cn('truncate text-[16px] font-semibold tracking-[-0.01em]', slim('md:hidden'))}>{tr('ui.sidebar.cognitrix')}</span>
        </Link>
        <button
          type="button"
          onClick={toggle}
          aria-label={collapsed ? t('nav.expandSidebar') : t('nav.collapseSidebar')}
          aria-expanded={!collapsed}
          title={collapsed ? t('nav.expandSidebar') : t('nav.collapseSidebar')}
          className="hidden h-8 w-8 flex-none place-items-center rounded-lg text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg md:grid"
        >
          <PanelLeftIcon className="h-[17px] w-[17px]" strokeWidth={1.9} aria-hidden="true" />
        </button>
      </div>

      {/* Everything between the brand and the account row scrolls as one when
          the screen is short (a small phone, a phone turned sideways, More
          open), so no menu item is ever out of reach. The chat list keeps a
          usable height of its own and scrolls inside that. */}
      <div data-testid="sidebar-scroll" className="relative flex min-h-0 flex-1 flex-col overflow-y-auto overscroll-contain [scrollbar-width:thin]">
      {/* New chat and search */}
      <div className={cn('relative flex flex-none flex-col gap-1 px-2.5', slim('md:items-center md:px-0'))}>
        <button
          type="button"
          onClick={() => { onNavigate?.(); navigate(newChatHref()); }}
          title={collapsed ? t('nav.newChat') : undefined}
          className={cn(
            'flex min-h-11 items-center gap-2.5 rounded-xl border border-line bg-bg px-3 text-[14px] font-medium transition-colors hover:border-fg-dim md:min-h-10',
            slim('md:h-10 md:w-10 md:justify-center md:px-0'),
          )}
        >
          <PlusIcon className="h-4 w-4 flex-none" strokeWidth={2.2} aria-hidden="true" />
          <span className={cn('flex-1 text-left', slim('md:sr-only'))}>{t('nav.newChat')}</span>
        </button>
        <button
          type="button"
          onClick={() => { onNavigate?.(); onOpenSearch?.(); }}
          title={collapsed ? tr('ui.sidebar.tCtrlK', { t: t('nav.search') }) : undefined}
          className={cn(
            'flex min-h-11 items-center gap-2.5 rounded-lg px-3 text-[14px] text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg md:min-h-9',
            slim('md:h-10 md:w-10 md:justify-center md:px-0'),
          )}
        >
          <SearchIcon className="h-4 w-4 flex-none" strokeWidth={1.9} aria-hidden="true" />
          <span className={cn('flex-1 text-left', slim('md:sr-only'))}>{t('nav.search')}</span>
          <kbd className={cn('hidden rounded border border-line px-1.5 font-mono text-[10.5px] md:inline', slim('md:!hidden'))}>Ctrl K</kbd>
        </button>
      </div>

      {/* The main places */}
      <nav aria-label={tr('ui.sidebar.main')} className={cn('relative flex flex-none flex-col gap-px px-2.5 pt-2', slim('md:px-3'))}>
        {NAV.map(link)}
        <button
          type="button"
          aria-expanded={moreOpen}
          onClick={() => {
            const opening = !moreOpen;
            setMoreOpen(opening);
            // On a short screen the opened items can land below the fold: bring them into view.
            if (opening) {
              // Smooth unless the computer or Settings > Appearance asks for less motion.
              const still = document.documentElement.classList.contains('reduce-motion')
                || !!window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
              requestAnimationFrame(() => moreList.current?.scrollIntoView?.({ block: 'nearest', behavior: still ? 'auto' : 'smooth' }));
            }
          }}
          title={collapsed ? t('nav.more') : undefined}
          className={cn(
            'flex min-h-11 items-center gap-3 rounded-lg px-2.5 text-[14px] text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg md:min-h-[34px]',
            slim('md:justify-center md:px-0'),
          )}
        >
          <MoreIcon className="h-[17px] w-[17px] flex-none" strokeWidth={1.9} aria-hidden="true" />
          <span className={cn('flex-1 text-left', slim('md:sr-only'))}>{t('nav.more')}</span>
          <svg aria-hidden width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round" className={cn('flex-none transition-transform', !moreOpen && '-rotate-90', slim('md:hidden'))}><path d="m6 9 6 6 6-6" /></svg>
        </button>
        {moreOpen && (
          <div ref={moreList} className={cn('flex flex-col gap-px pl-3', slim('md:pl-0'))}>
            {MORE.map(link)}
          </div>
        )}
      </nav>

      {collapsed && <span aria-hidden className="mx-auto my-2 hidden h-px w-7 flex-none bg-line md:block" />}

      {/* Every chat (the phone drawer always shows the full list) */}
      <div className={cn('relative flex min-h-[220px] flex-1 flex-col px-2', slim('md:min-h-0 md:px-0'))}>
        <SidebarChats collapsed={collapsed} onExpand={toggle} onNavigate={onNavigate} />
      </div>
      </div>

      {/* Install as an app (browsers only, until installed or closed) */}
      <InstallOffer collapsed={collapsed} onNavigate={onNavigate} />

      {/* Active swarms indicator */}
      {swarms.length > 0 && (
        <div className={cn('relative flex-none px-2 pb-2', slim('md:flex md:justify-center md:px-0'))}>
          <button
            type="button"
            onClick={() => setSwarmsOpen((open) => !open)}
            aria-haspopup="dialog"
            aria-expanded={swarmsOpen}
            aria-label={trn(swarms.length, 'ui.sidebar.activeSwarmsCount_one', 'ui.sidebar.activeSwarmsCount_other')}
            title={collapsed ? trn(swarms.length, 'ui.sidebar.activeSwarmsTitle_one', 'ui.sidebar.activeSwarmsTitle_other') : undefined}
            className={cn(
              'relative flex min-h-11 w-full items-center gap-2 rounded-lg border border-accent/35 bg-accent/10 px-2.5 text-[12.5px] font-medium text-fg transition-colors hover:bg-accent/15 md:min-h-8',
              slim('md:h-9 md:w-9 md:justify-center md:px-0'),
            )}
          >
            <span className="relative flex flex-none items-center justify-center">
              <span aria-hidden="true" className="h-2 w-2 rounded-full bg-accent motion-safe:animate-pulse" />
            </span>
            <span className={cn('flex-1 truncate text-left', slim('md:sr-only'))}>{tr('ui.sidebar.activeSwarms')}</span>
            <span className={cn('flex-none rounded-full bg-accent px-1.5 py-px font-mono text-[10.5px] font-semibold text-accent-foreground', slim('md:hidden'))}>
              {trn(swarms.length, 'ui.sidebar.countActive_one', 'ui.sidebar.countActive_other')}
            </span>
            <span aria-hidden="true" className={cn('hidden', slim('md:grid md:absolute md:-right-1 md:-top-1 md:h-4 md:min-w-4 md:place-items-center md:rounded-full md:bg-accent md:px-0.5 md:font-mono md:text-[9px] md:font-semibold md:text-accent-foreground'))}>
              {swarms.length > 9 ? '9+' : swarms.length}
            </span>
          </button>
        </div>
      )}

      <RunningSwarmsDrawer
        open={swarmsOpen}
        onClose={closeSwarms}
        swarms={swarms}
        loading={swarmsLoading}
        onStopOne={stopSwarmOne}
        onStopAll={stopSwarmsAll}
        onNavigate={onNavigate}
      />

      {/* Account and notifications */}
      <div className={cn('relative flex flex-none items-center gap-1 border-t border-line p-2', slim('md:flex-col-reverse md:px-0'))}>
        <div className={cn('min-w-0 flex-1', slim('md:flex-none'))}>
          <AccountMenu collapsed={collapsed} onNavigate={onNavigate} />
        </div>
        <InstallIconButton onNavigate={onNavigate} />
        {notifications && (
          <div className="relative flex-none">
            <button
              type="button"
              aria-label={waiting ? `${t('nav.inbox')}: ${waiting} ${t('nav.waiting')}` : notifications.unread ? tr('ui.sidebar.tUnreadNew', { t: t('nav.inbox'), unread: notifications.unread }) : t('nav.inbox')}
              title={t('nav.inbox')}
              aria-expanded={bellOpen}
              aria-haspopup="dialog"
              onClick={() => setBellOpen((open) => !open)}
              className={cn('relative grid h-11 w-11 place-items-center rounded-lg text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg md:h-9 md:w-9', bellOpen && 'bg-panel-2 text-fg')}
            >
              <BellIcon />
              {(waiting > 0 || notifications.unread > 0) && (
                <span className={cn('absolute right-1 top-1 grid h-3.5 min-w-3.5 place-items-center rounded-full px-0.5 text-[9px] font-semibold', waiting > 0 ? 'bg-warn text-bg' : 'bg-accent text-accent-foreground')}>
                  {(waiting || notifications.unread) > 9 ? '9+' : waiting || notifications.unread}
                </span>
              )}
            </button>
            {bellOpen && <NotificationPopover placement="sidebar" onClose={() => setBellOpen(false)} />}
          </div>
        )}
      </div>
    </aside>
  );
}
