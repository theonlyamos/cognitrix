import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Command,
  FolderKanban,
  MessageSquare,
  Mic,
  Network,
  Pin,
  PinOff,
  Plus,
  Square as StopIcon,
  X,
} from 'lucide-react';
import { Link, useLocation, useNavigate } from 'react-router-dom';
import AccountMenu from '@/components/AccountMenu';
import { InstallIconButton } from '@/components/InstallCognitrix';
import NotificationPopover from '@/components/NotificationPopover';
import { SIDEBAR_STATE_CHANGED_EVENT, TOGGLE_SIDEBAR_EVENT } from '@/components/Sidebar';
import SidebarChats from '@/components/SidebarChats';
import { BellIcon } from '@/components/TitleBar';
import { useOptionalNotifications } from '@/context/NotificationsContext';
import { useOptionalStage } from '@/context/StageContext';
import { useResource } from '@/hooks/useResource';
import { newChatHref, useChatNav } from '@/lib/chatNav';
import { tr, trn, useT } from '@/lib/i18n';
import { projectSwatch } from '@/lib/projects';
import { LIGHT } from '@/lib/sharedGet';
import { serializeStageToQuery, type StageTarget } from '@/lib/stage';
import { useRunningSwarms } from '@/lib/swarms';
import { cn } from '@/lib/utils';

export const TOGGLE_LIVE_VOICE_EVENT = 'cognitrix:toggle-live-voice';

export interface AmbientRailProps {
  mobileOpen?: boolean;
  onNavigate?: () => void;
  onOpenSearch?: () => void;
  searchOpen?: boolean;
}

interface RailProject {
  id: string;
  name: string;
  color?: string | null;
  pinned?: boolean;
  archived?: boolean;
}

const THREADS_PINNED_KEY = 'cognitrix.rail.threadsPinned';

function loadThreadsPinned(): boolean {
  try {
    return localStorage.getItem(THREADS_PINNED_KEY) === '1';
  } catch {
    return false;
  }
}

function focusHomeComposer(): void {
  const el =
    document.querySelector<HTMLTextAreaElement>('[data-testid="composer-box"] textarea') ??
    document.querySelector<HTMLTextAreaElement>('main textarea');
  el?.focus();
}

function isEditableElement(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  if (target.isContentEditable) return true;
  const tag = target.tagName;
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT';
}

const RAIL_BTN =
  'cx-rail-trigger relative grid h-[38px] w-[38px] flex-none place-items-center rounded-[10px] border border-transparent text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg';
const RAIL_BTN_ACTIVE = 'cx-rail-active border-line bg-panel text-fg shadow-[0_1px_2px_rgba(0,0,0,0.06)]';

/**
 * Option A 52px Ambient Pulse Rail:
 * - Desktop: fixed-width 52px icon rail with Brand/Home, Assistant Chat,
 *   Projects & Threads flyout (pinnable, embedding SidebarChats), Running Jobs
 *   & Swarms live popover, Inbox & Approvals bell, Summon/Omnibar trigger,
 *   top 4 active Project quick tiles, Install App, Live Voice Orb, and Account
 *   & Shell Menu.
 * - Mobile (<768px): slide-over drawer with SidebarChats above a touch-sized
 *   bottom dock.
 */
export default function AmbientRail({
  mobileOpen = false,
  onNavigate,
  onOpenSearch,
  searchOpen = false,
}: AmbientRailProps) {
  const location = useLocation();
  const navigate = useNavigate();
  const t = useT();
  const notifications = useOptionalNotifications();
  const stage = useOptionalStage();
  const { runningIds } = useChatNav();

  const waiting = notifications?.inbox.length ?? 0;
  const unread = notifications?.unread ?? 0;
  const badgeCount = waiting > 0 ? waiting : unread;

  const [threadsPinned, setThreadsPinned] = useState(loadThreadsPinned);
  const threadsPinnedRef = useRef(threadsPinned);
  threadsPinnedRef.current = threadsPinned;
  const [threadsOpen, setThreadsOpen] = useState(loadThreadsPinned);
  const threadsBtnRef = useRef<HTMLButtonElement>(null);
  const threadsPopRef = useRef<HTMLDivElement>(null);

  const [swarmsOpen, setSwarmsOpen] = useState(false);
  const swarmsBtnRef = useRef<HTMLButtonElement>(null);
  const swarmsPopRef = useRef<HTMLDivElement>(null);
  const [swarmsStoppingAll, setSwarmsStoppingAll] = useState(false);
  const [swarmsStoppingIds, setSwarmsStoppingIds] = useState<Set<string>>(() => new Set());

  const [bellOpen, setBellOpen] = useState(false);
  const bellBtnRef = useRef<HTMLButtonElement>(null);

  const { swarms, loading: swarmsLoading, stopOne: stopSwarmOne, stopAll: stopSwarmsAll } = useRunningSwarms(swarmsOpen);
  const { data: projectsData } = useResource<{ projects?: RailProject[] } | RailProject[]>('/projects', LIGHT);

  const quickProjects = useMemo(() => {
    const raw = Array.isArray(projectsData) ? projectsData : projectsData?.projects ?? [];
    return raw
      .filter((p): p is RailProject => Boolean(p?.id && !p.archived))
      .sort((a, b) => Number(Boolean(b.pinned)) - Number(Boolean(a.pinned)))
      .slice(0, 4);
  }, [projectsData]);

  const isHome = location.pathname === '/home';
  const hasLiveActivity = swarms.length > 0 || runningIds.length > 0;

  // Close transient popovers on navigation.
  useEffect(() => setBellOpen(false), [location.pathname]);
  useEffect(() => setSwarmsOpen(false), [location.pathname, location.search]);

  const summonStage = useCallback(
    (target: StageTarget, fallbackRoute: string) => {
      if (stage) {
        stage.openStage(target, { source: 'user' });
        if (location.pathname !== '/home') {
          const serialized = serializeStageToQuery(target);
          const qs = new URLSearchParams({ stage: serialized.stage });
          if (serialized.stage_sub) qs.set('stage_sub', serialized.stage_sub);
          navigate(`/home?${qs.toString()}`);
        }
        return;
      }
      navigate(fallbackRoute);
    },
    [stage, location.pathname, navigate],
  );

  const toggleThreads = useCallback(() => {
    setBellOpen(false);
    setSwarmsOpen(false);
    setThreadsOpen((open) => !open);
  }, []);

  const toggleThreadsPinned = useCallback(() => {
    const next = !threadsPinnedRef.current;
    threadsPinnedRef.current = next;
    try {
      localStorage.setItem(THREADS_PINNED_KEY, next ? '1' : '0');
    } catch {
      /* ignore */
    }
    setThreadsPinned(next);
    if (typeof window !== 'undefined') {
      window.dispatchEvent(new Event(SIDEBAR_STATE_CHANGED_EVENT));
    }
  }, []);

  // Listen for Cmd/Ctrl+[ shortcut from AppLayout.
  useEffect(() => {
    window.addEventListener(TOGGLE_SIDEBAR_EVENT, toggleThreads);
    return () => window.removeEventListener(TOGGLE_SIDEBAR_EVENT, toggleThreads);
  }, [toggleThreads]);

  // Unpinned Threads flyout dismisses on outside click or Escape.
  useEffect(() => {
    if (!threadsOpen || threadsPinned) return;
    const onDown = (event: MouseEvent) => {
      const target = event.target as HTMLElement | null;
      if (!target) return;
      if (threadsPopRef.current?.contains(target) || threadsBtnRef.current?.contains(target)) return;
      if (target.closest('[role="menu"], [role="dialog"][aria-modal="true"]')) return;
      setThreadsOpen(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented) return;
      event.preventDefault();
      setThreadsOpen(false);
      threadsBtnRef.current?.focus();
    };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [threadsOpen, threadsPinned]);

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

  const triggerLiveVoice = useCallback(() => {
    setBellOpen(false);
    setSwarmsOpen(false);
    if (!threadsPinned) setThreadsOpen(false);
    onNavigate?.();
    if (location.pathname === '/home') {
      window.dispatchEvent(new CustomEvent(TOGGLE_LIVE_VOICE_EVENT));
    } else {
      navigate('/home?voice=1');
    }
  }, [location.pathname, navigate, onNavigate, threadsPinned]);

  // Alt+V toggles Live Voice outside editable inputs.
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.repeat) return;
      if (!event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
      if (event.key.toLowerCase() !== 'v' && event.code !== 'KeyV') return;
      if (isEditableElement(event.target)) return;
      event.preventDefault();
      triggerLiveVoice();
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [triggerLiveVoice]);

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

  const handleHomeLinkClick = (event: React.MouseEvent<HTMLAnchorElement>) => {
    setBellOpen(false);
    setSwarmsOpen(false);
    if (!threadsPinned) setThreadsOpen(false);
    if (isHome) {
      event.preventDefault();
      focusHomeComposer();
    }
    onNavigate?.();
  };

  const swarmsActive =
    swarmsOpen ||
    location.pathname.startsWith('/swarms') ||
    Boolean(stage?.isOpen && stage.activeTarget?.kind === 'swarm');

  const inboxActive =
    bellOpen ||
    location.pathname.startsWith('/inbox') ||
    Boolean(stage?.isOpen && stage.activeTarget?.kind === 'inbox');

  const bellAriaLabel = notifications
    ? waiting
      ? `${t('nav.inbox')}: ${waiting} ${t('nav.waiting')}`
      : unread
        ? tr('ui.sidebar.tUnreadNew', { t: t('nav.inbox'), unread })
        : t('nav.inbox')
    : t('nav.inbox');

  const swarmsAriaLabel =
    swarms.length > 0
      ? trn(swarms.length, 'ui.sidebar.activeSwarmsCount_one', 'ui.sidebar.activeSwarmsCount_other')
      : tr('ui.sidebar.activeSwarms');

  return (
    <>
      {/* ── Desktop 52px Ambient Pulse Rail (no transform on desktop so tooltips & fixed popovers never clip) ── */}
      <aside
        id={mobileOpen ? undefined : 'primary-navigation'}
        data-testid="ambient-rail"
        aria-label={tr('ui.sidebar.primaryNavigation')}
        className="cx-rail-surface hidden h-full w-[52px] flex-none flex-col items-center gap-1 border-r border-line bg-[var(--rail-bg)] py-2.5 md:relative md:z-auto md:flex md:transform-none"
      >
        {/* 1. Brand / Home */}
        <Link
          to="/home"
          onClick={handleHomeLinkClick}
          aria-label={tr('ui.sidebar.cognitrixHome')}
          className="cx-rail-trigger relative mb-1.5 grid h-8 w-8 flex-none place-items-center rounded-[9px] bg-accent text-accent-foreground shadow-[0_1px_2px_rgba(0,0,0,0.12)]"
        >
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <path d="M13 2 4 14h7l-1 8 9-12h-7z" />
          </svg>
          <span aria-hidden="true" className="cx-rail-tip">
            <span>{tr('ui.sidebar.cognitrix')}</span>
          </span>
        </Link>

        {/* Primary rail controls */}
        <nav aria-label={tr('ui.sidebar.main')} className="flex flex-none flex-col items-center gap-1">
          {/* 2. Assistant Chat */}
          <Link
            to="/home"
            // i18n-ignore
            aria-label="Assistant Chat"
            aria-current={isHome ? 'page' : undefined}
            onClick={handleHomeLinkClick}
            className={cn(RAIL_BTN, isHome && RAIL_BTN_ACTIVE)}
          >
            <MessageSquare className="h-[17px] w-[17px] flex-none" strokeWidth={1.9} aria-hidden="true" />
            {!isHome && hasLiveActivity && (
              <span
                aria-hidden="true"
                data-testid="assistant-live-dot"
                className="absolute right-1.5 top-1.5 h-1.5 w-1.5 rounded-full bg-accent"
              />
            )}
            <span aria-hidden="true" className="cx-rail-tip">
              {/* i18n-ignore */}
              <span>Assistant Chat</span>
              <kbd className="cx-rail-tip-kbd">G H</kbd>
            </span>
          </Link>

          {/* 3. Projects & Threads */}
          <div className="relative flex-none">
            <button
              ref={threadsBtnRef}
              type="button"
              onClick={toggleThreads}
              aria-label={tr('ui.sidebar.projectsAndChats')}
              aria-haspopup="dialog"
              aria-expanded={threadsOpen}
              className={cn(RAIL_BTN, threadsOpen && RAIL_BTN_ACTIVE)}
            >
              <FolderKanban className="h-[17px] w-[17px] flex-none" strokeWidth={1.9} aria-hidden="true" />
              {(waiting > 0 || swarms.length > 0) && (
                <span
                  aria-hidden="true"
                  data-testid="threads-pulse-dot"
                  className={cn(
                    'absolute right-1.5 top-1.5 h-2 w-2 animate-pulse rounded-full border border-panel',
                    waiting > 0 ? 'bg-warn' : 'bg-accent',
                  )}
                />
              )}
              <span aria-hidden="true" className="cx-rail-tip">
                <span>{tr('ui.sidebar.projectsAndChats')}</span>
                <kbd className="cx-rail-tip-kbd">⌘[</kbd>
              </span>
            </button>

            {threadsOpen && !mobileOpen && (
              <div
                ref={threadsPopRef}
                role="dialog"
                data-testid="threads-flyout"
                aria-label={tr('ui.sidebar.projectsAndChats')}
                className="animate-rise fixed bottom-2 left-[58px] top-2 z-50 flex w-[300px] flex-col overflow-hidden rounded-xl border border-line bg-panel text-fg shadow-panel"
              >
                <div className="flex flex-none items-center gap-1.5 border-b border-line px-2.5 py-2">
                  <button
                    type="button"
                    onClick={() => {
                      if (!threadsPinned) setThreadsOpen(false);
                      onNavigate?.();
                      navigate(newChatHref());
                    }}
                    className="flex h-8 min-w-0 flex-1 items-center gap-1.5 rounded-lg border border-line bg-bg px-2.5 text-[12.5px] font-semibold text-fg transition-colors hover:border-fg-dim hover:bg-panel-2"
                  >
                    <Plus className="h-3.5 w-3.5 flex-none" strokeWidth={2.3} aria-hidden="true" />
                    <span className="min-w-0 flex-1 truncate text-left">{t('nav.newChat')}</span>
                  </button>
                  <button
                    type="button"
                    onClick={toggleThreadsPinned}
                    aria-pressed={threadsPinned}
                    // i18n-ignore
                    aria-label={threadsPinned ? 'Unpin drawer' : 'Pin drawer'}
                    // i18n-ignore
                    title={threadsPinned ? 'Unpin drawer' : 'Pin drawer'}
                    className={cn(
                      'grid h-8 w-8 flex-none place-items-center rounded-lg text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg',
                      threadsPinned && 'bg-panel-2 text-accent-ink',
                    )}
                  >
                    {threadsPinned ? (
                      <PinOff className="h-[15px] w-[15px]" strokeWidth={1.9} aria-hidden="true" />
                    ) : (
                      <Pin className="h-[15px] w-[15px]" strokeWidth={1.9} aria-hidden="true" />
                    )}
                  </button>
                  <button
                    type="button"
                    onClick={() => setThreadsOpen(false)}
                    aria-label={tr('ui.sidebar.closeDrawer')}
                    className="grid h-8 w-8 flex-none place-items-center rounded-lg text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg"
                  >
                    <X className="h-4 w-4" strokeWidth={2.1} aria-hidden="true" />
                  </button>
                </div>
                <div className="relative flex min-h-0 flex-1 flex-col overflow-hidden">
                  <SidebarChats
                    collapsed={false}
                    onExpand={() => {}}
                    onNavigate={() => {
                      if (!threadsPinned) setThreadsOpen(false);
                      onNavigate?.();
                    }}
                  />
                </div>
              </div>
            )}
          </div>

          {/* 4. Running Jobs & Swarms */}
          <div className="relative flex-none">
            <button
              ref={swarmsBtnRef}
              type="button"
              onClick={() => {
                setBellOpen(false);
                if (!threadsPinned) setThreadsOpen(false);
                if (swarms.length > 0) {
                  setSwarmsOpen((open) => !open);
                } else {
                  setSwarmsOpen(false);
                  onNavigate?.();
                  summonStage({ kind: 'swarm' }, '/swarms');
                }
              }}
              aria-label={swarmsAriaLabel}
              aria-haspopup={swarms.length > 0 ? 'dialog' : undefined}
              aria-expanded={swarms.length > 0 ? swarmsOpen : undefined}
              className={cn(RAIL_BTN, swarmsActive && RAIL_BTN_ACTIVE)}
            >
              {swarms.length > 0 && (
                <span
                  aria-hidden="true"
                  data-testid="swarms-pulse-ring"
                  className="pointer-events-none absolute inset-0 animate-pulse rounded-[10px] ring-2 ring-accent/50"
                />
              )}
              <Network className="h-[17px] w-[17px] flex-none" strokeWidth={1.9} aria-hidden="true" />
              {swarms.length > 0 && (
                <span
                  aria-hidden="true"
                  data-testid="swarms-badge"
                  className="absolute right-0.5 top-1 grid h-4 min-w-4 place-items-center rounded-full border border-panel bg-accent px-1 font-mono text-[9.5px] font-bold text-accent-foreground"
                >
                  {swarms.length > 9 ? '9+' : swarms.length}
                </span>
              )}
              <span aria-hidden="true" className="cx-rail-tip">
                <span>{tr('ui.sidebar.activeSwarms')}</span>
                {swarms.length > 0 && <kbd className="cx-rail-tip-kbd">{tr('ui.sidebar.nLive', { n: swarms.length })}</kbd>}
              </span>
            </button>

            {swarmsOpen && (
              <div
                ref={swarmsPopRef}
                role="dialog"
                data-testid="swarms-popover"
                aria-label={tr('ui.runningSwarmsDrawer.activeSwarms')}
                className="animate-rise fixed left-[58px] top-28 z-50 w-[290px] max-w-[calc(100vw-70px)] rounded-xl border border-line bg-panel p-2.5 text-fg shadow-panel"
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
                  ) : swarms.length === 0 ? (
                    <p className="py-4 text-center text-[12px] text-fg-dim">{tr('ui.runningSwarmsDrawer.noActiveSwarms')}</p>
                  ) : (
                    swarms.map((swarm) => {
                      const l = swarm.ledger;
                      const ended = l.done + l.failed + l.stopped;
                      const pct = l.total ? Math.round((ended / l.total) * 100) : 0;
                      const stopping = swarmsStoppingAll || swarmsStoppingIds.has(swarm.id);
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
                              className="inline-flex flex-none items-center rounded border border-danger/40 px-1.5 py-0.5 text-[10.5px] font-medium text-danger-ink hover:bg-danger/10 disabled:opacity-45"
                            >
                              {stopping ? tr('ui.runningSwarmsDrawer.stopping') : tr('ui.runningSwarmsDrawer.stop')}
                            </button>
                          </div>
                          <div className="mt-1.5 h-1 overflow-hidden rounded-full bg-panel-2">
                            <div className="h-full rounded-full bg-accent transition-all" style={{ width: `${pct}%` }} />
                          </div>
                          <div className="mt-1.5 flex items-center justify-between gap-2">
                            <button
                              type="button"
                              onClick={() => {
                                setSwarmsOpen(false);
                                onNavigate?.();
                                summonStage({ kind: 'swarm', id: swarm.id }, `/swarms?swarm=${encodeURIComponent(swarm.id)}`);
                              }}
                              className="inline-flex items-center text-[11px] font-medium text-accent-ink hover:underline"
                            >
                              {/* i18n-ignore */}
                              Open in Stage
                            </button>
                          </div>
                        </div>
                      );
                    })
                  )}
                </div>
                <div className="mt-2 flex items-center justify-between border-t border-line pt-2">
                  <button
                    type="button"
                    onClick={() => {
                      setSwarmsOpen(false);
                      onNavigate?.();
                      summonStage({ kind: 'swarm' }, '/swarms');
                    }}
                    className="inline-flex items-center text-[11.5px] font-medium text-accent-ink hover:underline"
                  >
                    {tr('ui.sidebar.openSwarms')}
                  </button>
                  <button
                    type="button"
                    disabled={swarmsStoppingAll || swarms.length === 0}
                    onClick={() => void handleStopAll()}
                    className="inline-flex items-center gap-1 rounded-md border border-danger/40 px-2 py-0.5 text-[11px] font-medium text-danger-ink hover:bg-danger/10 disabled:opacity-45"
                  >
                    <StopIcon className="h-2.5 w-2.5 fill-current" aria-hidden="true" />
                    <span>{swarmsStoppingAll ? tr('ui.runningSwarmsDrawer.stopping') : tr('ui.runningSwarmsDrawer.stopAll')}</span>
                  </button>
                </div>
              </div>
            )}
          </div>

          {/* 5. Inbox & Approvals */}
          <div className="relative flex-none">
            <button
              ref={bellBtnRef}
              type="button"
              aria-label={bellAriaLabel}
              title={t('nav.inbox')}
              aria-haspopup={notifications ? 'dialog' : undefined}
              aria-expanded={notifications ? bellOpen : undefined}
              onClick={(event) => {
                setSwarmsOpen(false);
                if (!threadsPinned) setThreadsOpen(false);
                if (event.shiftKey || !notifications) {
                  setBellOpen(false);
                  onNavigate?.();
                  summonStage({ kind: 'inbox' }, '/inbox');
                  return;
                }
                setBellOpen((open) => !open);
              }}
              className={cn(RAIL_BTN, inboxActive && RAIL_BTN_ACTIVE)}
            >
              <BellIcon />
              {notifications && badgeCount > 0 && (
                <span
                  aria-hidden="true"
                  data-testid="inbox-badge"
                  className={cn(
                    'absolute right-0.5 top-1 grid h-4 min-w-4 place-items-center rounded-full border border-panel px-1 font-mono text-[9.5px] font-bold',
                    waiting > 0 ? 'bg-warn text-warn-foreground' : 'bg-accent text-accent-foreground',
                  )}
                >
                  {badgeCount > 9 ? '9+' : badgeCount}
                </span>
              )}
              <span aria-hidden="true" className="cx-rail-tip">
                <span>{tr('ui.sidebar.inboxAndApprovals')}</span>
                {notifications && badgeCount > 0 && <kbd className="cx-rail-tip-kbd">{badgeCount}</kbd>}
              </span>
            </button>
            {notifications && bellOpen && (
              <NotificationPopover placement="sidebar" triggerRef={bellBtnRef} onClose={() => setBellOpen(false)} />
            )}
          </div>

          {/* 6. Summon / Omnibar */}
          <button
            type="button"
            onClick={() => {
              setBellOpen(false);
              setSwarmsOpen(false);
              onOpenSearch?.();
            }}
            aria-label={t('nav.search')}
            aria-expanded={searchOpen}
            title={tr('ui.sidebar.tCtrlK', { t: t('nav.search') })}
            className={cn(
              RAIL_BTN,
              searchOpen && 'border-accent-ink bg-panel-2 text-fg',
            )}
          >
            <Command className="h-[17px] w-[17px] flex-none" strokeWidth={1.9} aria-hidden="true" />
            <span aria-hidden="true" className="cx-rail-tip">
              <span>{t('nav.search')}</span>
              <kbd className="cx-rail-tip-kbd">⌘K</kbd>
            </span>
          </button>
        </nav>

        {/* Divider + Project Quick Tiles */}
        {quickProjects.length > 0 && (
          <>
            <span aria-hidden="true" className="my-1 h-px w-6 flex-none bg-line" />
            <div data-testid="project-quick-tiles" className="flex flex-none flex-col items-center gap-1">
              {quickProjects.map((project) => {
                const active =
                  location.pathname === `/projects/${project.id}` ||
                  Boolean(stage?.isOpen && stage.activeTarget?.kind === 'project' && stage.activeTarget.id === project.id);
                return (
                  <button
                    key={project.id}
                    type="button"
                    data-testid={`project-tile-${project.id}`}
                    aria-label={project.name}
                    onClick={() => {
                      setBellOpen(false);
                      setSwarmsOpen(false);
                      if (!threadsPinned) setThreadsOpen(false);
                      onNavigate?.();
                      summonStage({ kind: 'project', id: project.id }, `/projects/${encodeURIComponent(project.id)}`);
                    }}
                    className={cn(RAIL_BTN, active && RAIL_BTN_ACTIVE)}
                  >
                    <span
                      aria-hidden="true"
                      className="grid h-[26px] w-[26px] place-items-center rounded-[8px] border border-line bg-panel"
                    >
                      <span
                        className="h-2 w-2 rounded-full"
                        style={{ backgroundColor: projectSwatch({ color: project.color ?? null }) }}
                      />
                    </span>
                    <span aria-hidden="true" className="cx-rail-tip">
                      <span>{project.name}</span>
                    </span>
                  </button>
                );
              })}
            </div>
          </>
        )}

        <span aria-hidden="true" className="flex-1" />

        {/* Bottom Utility Cluster: 7. Install App, 8. Live Voice Orb, 9. Account & Shell Menu */}
        <div className="flex flex-none flex-col items-center gap-1.5">
          <InstallIconButton
            onNavigate={onNavigate}
            className="grid h-[38px] w-[38px] flex-none place-items-center rounded-[10px] text-accent-ink transition-colors hover:bg-panel-2"
          />

          {/* 8. Live Voice Orb */}
          <button
            type="button"
            onClick={triggerLiveVoice}
            // i18n-ignore
            aria-label="Live Voice"
            className="cx-rail-trigger chill-orb relative grid h-[34px] w-[34px] flex-none place-items-center rounded-full border border-line text-fg transition-transform hover:scale-105"
          >
            <Mic className="relative z-10 h-[15px] w-[15px]" strokeWidth={2} aria-hidden="true" />
            <span aria-hidden="true" className="cx-rail-tip">
              {/* i18n-ignore */}
              <span>Live Voice</span>
              <kbd className="cx-rail-tip-kbd">Alt+V</kbd>
            </span>
          </button>

          {/* 9. Account & Shell Menu */}
          <div className="mt-0.5 flex-none">
            <AccountMenu collapsed rail onNavigate={onNavigate} />
          </div>
        </div>
      </aside>

      {/* ── Mobile (<768px) Slide-Over Drawer ── */}
      {mobileOpen && (
        <aside
          id="primary-navigation"
          data-testid="ambient-mobile-drawer"
          aria-label={tr('ui.sidebar.primaryNavigation')}
          className="fixed inset-y-0 left-0 z-50 flex w-[min(88vw,336px)] flex-col border-r border-line bg-panel pb-safe pt-safe md:hidden"
        >
          <div className="flex flex-none items-center gap-1.5 border-b border-line px-2.5 py-2">
            <button
              type="button"
              onClick={() => {
                onNavigate?.();
                navigate(newChatHref());
              }}
              className="flex min-h-11 min-w-0 flex-1 items-center gap-1.5 rounded-lg border border-line bg-bg px-2.5 text-[13.5px] font-semibold text-fg transition-colors hover:border-fg-dim hover:bg-panel-2"
            >
              <Plus className="h-3.5 w-3.5 flex-none" strokeWidth={2.3} aria-hidden="true" />
              <span className="min-w-0 flex-1 truncate text-left">{t('nav.newChat')}</span>
            </button>
            {onNavigate && (
              <button
                type="button"
                onClick={onNavigate}
                aria-label={tr('ui.sidebar.closeDrawer')}
                className="grid h-11 w-11 flex-none place-items-center rounded-lg text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg"
              >
                <X className="h-4 w-4" strokeWidth={2.2} aria-hidden="true" />
              </button>
            )}
          </div>

          <div data-testid="ambient-mobile-scroll" className="relative flex min-h-0 flex-1 flex-col overflow-hidden">
            <SidebarChats collapsed={false} onExpand={() => {}} onNavigate={onNavigate} />
          </div>

          <div data-testid="ambient-mobile-dock" className="flex-none border-t border-line bg-panel">
            <div className="flex items-center justify-between gap-1 border-b border-line px-2 py-1">
              <div className="min-w-0 flex-1">
                <AccountMenu collapsed={false} onNavigate={onNavigate} />
              </div>
              <InstallIconButton
                onNavigate={onNavigate}
                className="grid h-11 w-11 flex-none place-items-center rounded-[10px] text-accent-ink transition-colors hover:bg-panel-2"
              />
            </div>
            <nav aria-label={tr('ui.sidebar.main')} className="grid grid-cols-5 gap-0.5 px-1.5 py-1">
              <Link
                to="/home"
                onClick={handleHomeLinkClick}
                aria-current={isHome ? 'page' : undefined}
                className={cn(
                  'relative flex min-h-11 flex-col items-center justify-center gap-0.5 rounded-[10px] text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg',
                  isHome && 'bg-panel-2 text-fg',
                )}
              >
                <MessageSquare className="h-[17px] w-[17px] flex-none" strokeWidth={1.9} aria-hidden="true" />
                <span className="text-[10px] font-semibold leading-none">{t('nav.dashboard')}</span>
              </Link>
              <button
                type="button"
                onClick={() => {
                  onNavigate?.();
                  summonStage({ kind: 'swarm' }, '/swarms');
                }}
                className="relative flex min-h-11 flex-col items-center justify-center gap-0.5 rounded-[10px] text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg"
              >
                <Network className="h-[17px] w-[17px] flex-none" strokeWidth={1.9} aria-hidden="true" />
                <span className="text-[10px] font-semibold leading-none">{t('nav.swarms')}</span>
                {swarms.length > 0 && (
                  <span
                    aria-hidden="true"
                    className="absolute right-1.5 top-1 grid h-4 min-w-4 place-items-center rounded-full border border-panel bg-accent px-1 font-mono text-[9.5px] font-bold text-accent-foreground"
                  >
                    {swarms.length > 9 ? '9+' : swarms.length}
                  </span>
                )}
              </button>
              <button
                type="button"
                onClick={() => {
                  onNavigate?.();
                  summonStage({ kind: 'inbox' }, '/inbox');
                }}
                className="relative flex min-h-11 flex-col items-center justify-center gap-0.5 rounded-[10px] text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg"
              >
                <BellIcon />
                <span className="text-[10px] font-semibold leading-none">{t('nav.inbox')}</span>
                {notifications && badgeCount > 0 && (
                  <span
                    aria-hidden="true"
                    className={cn(
                      'absolute right-1.5 top-1 grid h-4 min-w-4 place-items-center rounded-full border border-panel px-1 font-mono text-[9.5px] font-bold',
                      waiting > 0 ? 'bg-warn text-warn-foreground' : 'bg-accent text-accent-foreground',
                    )}
                  >
                    {badgeCount > 9 ? '9+' : badgeCount}
                  </span>
                )}
              </button>
              <button
                type="button"
                onClick={() => {
                  onNavigate?.();
                  onOpenSearch?.();
                }}
                className={cn(
                  'flex min-h-11 flex-col items-center justify-center gap-0.5 rounded-[10px] text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg',
                  searchOpen && 'bg-panel-2 text-fg',
                )}
              >
                <Command className="h-[17px] w-[17px] flex-none" strokeWidth={1.9} aria-hidden="true" />
                <span className="text-[10px] font-semibold leading-none">{t('nav.search')}</span>
              </button>
              <button
                type="button"
                onClick={triggerLiveVoice}
                className="flex min-h-11 flex-col items-center justify-center gap-0.5 rounded-[10px] text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg"
              >
                <Mic className="h-[17px] w-[17px] flex-none" strokeWidth={1.9} aria-hidden="true" />
                <span className="text-[10px] font-semibold leading-none">{t('settings.section.voice')}</span>
              </button>
            </nav>
          </div>
        </aside>
      )}
    </>
  );
}
