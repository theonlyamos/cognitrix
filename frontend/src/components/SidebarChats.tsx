import { useCallback, useEffect, useMemo, useRef, useState, type KeyboardEvent as ReactKeyboardEvent } from 'react';
import { createPortal } from 'react-dom';
import { useLocation, useNavigate } from 'react-router-dom';
import {
  Check, ChevronDown, Clock, Cloud, History, Laptop, Monitor, Pin as PinIcon, Plus, RotateCcw, Server,
} from 'lucide-react';
import { api, errorMessage } from '@/lib/api';
import { useResource } from '@/hooks/useResource';
import { LIGHT } from '@/lib/sharedGet';
import { usePolling } from '@/hooks/usePolling';
import { useOptionalNotifications } from '@/context/NotificationsContext';
import { AgentBadge } from '@/components/StartChat';
import { ChatRowMenu } from '@/components/ChatRowMenu';
import { ShareChatDialog } from '@/components/sharing/ShareChatDialog';
import { SnoozeChatDialog, type SnoozePayload } from '@/components/SnoozeChatDialog';
import { MoveToProjectDialog } from '@/components/projects/ProjectForm';
import { sharedChatHref, type SharedChatRow } from '@/lib/sharedChats';
import { ChatRail, type RailChat, type RailGroup } from '@/components/ChatRail';
import { desktop, isDesktop } from '@/lib/desktop';
import { exportChat } from '@/lib/chatExport';
import { newProjectChatHref, projectSwatch } from '@/lib/projects';
import {
  ARCHIVED_KEY, GROUP_PREVIEW, SETTLED_KEY, SNOOZED_KEY, chatDevice, chatTimeBucket, chatTimestampMs,
  compareChatTimeDesc, deviceChipCode, deviceIconName, deviceKey, deviceLabel, deviceNameWithOs,
  formatSnoozeUntil, groupChats, groupChatsByDevice, groupKey, isSectionOpen, isSnoozedChat,
  loadClosedSections, nextSnoozeWakeMs, saveClosedSections, type ChatRanOn, type DeviceIconName, type DeviceKind,
} from '@/lib/chatGroups';
import {
  CHATS_STALE, chatHref, chatsEdited, isPopoutSearch, newChatHref, useChatNav, withPopout,
} from '@/lib/chatNav';
import type { AgentAvatar } from '@/lib/agentAvatar';
import { markThreadDone, reopenThread } from '@/lib/threadDone';
import { cn } from '@/lib/utils';
import { dateLocale, tr } from '@/lib/i18n';

/** One row of the chat list: a chat with an agent or a team. */
export interface SidebarChat {
  id: string;
  title: string;
  kind: 'agent' | 'team';
  agent_id: string | null;
  team_id: string | null;
  updated_at?: string;
  datetime?: string;
  message_count?: number;
  pinned?: boolean;
  archived?: boolean;
  snoozed_until?: string | null;
  settled?: boolean;
  settled_at?: string | null;
  running?: boolean;
  waiting?: boolean;
  unread?: boolean;
  /** The project the chat is in (projects are managed on the Projects page). */
  project_id?: string | null;
  started_by?: { agent_id: string; agent_name: string } | null;
  /** Where the chat's last turn ran; null for chats from before that was recorded. */
  ran_on?: ChatRanOn | null;
}

interface Named { id: string; name: string; avatar?: AgentAvatar | null }
interface SidebarProject {
  id: string;
  name: string;
  color?: string | null;
  agents?: string[];
  pinned?: boolean;
  archived?: boolean;
}

export type ChatListMode = 'recent' | 'agent' | 'device';
export type ChatListFilter = 'all' | 'projects' | 'unread';
const MODES: readonly ChatListMode[] = ['recent', 'agent', 'device'];
const MODE_KEY = 'chatList.mode';
/** Chats the Earlier bucket shows before "Show more". */
const RECENT_PREVIEW = 25;
/** How often the list asks whether any chat was added or changed elsewhere. */
const VERSION_POLL_MS = 4_000;
/** How often the sidebar clock ticks to keep relative timestamps ("Now", "18m", "2h") fresh. */
const CLOCK_TICK_MS = 60_000;

export function loadChatListMode(): ChatListMode {
  try {
    const saved = localStorage.getItem(MODE_KEY);
    return MODES.find((m) => m === saved) ?? 'recent';
  } catch {
    return 'recent';
  }
}

function saveChatListMode(mode: ChatListMode) {
  try {
    localStorage.setItem(MODE_KEY, mode);
  } catch {
    /* ignore */
  }
}

const modeLabel = (mode: ChatListMode) =>
  mode === 'agent' ? tr('ui.sidebarChats.byAgent') : mode === 'device' ? tr('ui.sidebarChats.byDevice') : tr('ui.sidebarChats.recent');

const DEVICE_ICONS: Record<DeviceIconName, typeof Server> = {
  server: Server, laptop: Laptop, monitor: Monitor, cloud: Cloud, history: History,
};

/** Compact timestamp for resting rows ("Now", "18m", "2h", "1d", "Dec 22"). */
function fmtShortTime(iso: string | null | undefined, nowMs: number): string {
  const ms = chatTimestampMs(iso);
  if (ms <= 0) return '';
  const secs = Math.max(0, Math.floor((nowMs - ms) / 1000));
  if (secs < 60) return tr('ui.sidebarChats.now');
  if (secs < 3600) return `${Math.floor(secs / 60)}m`;
  if (secs < 86_400) return `${Math.floor(secs / 3600)}h`;
  if (secs < 7 * 86_400) return `${Math.floor(secs / 86_400)}d`;
  return new Intl.DateTimeFormat(dateLocale(), { month: 'short', day: 'numeric' }).format(new Date(ms));
}

/** Extract `?chat=<id>` from a notification href when present. */
function chatIdFromHref(href?: string): string | null {
  if (!href) return null;
  const qIdx = href.indexOf('?');
  if (qIdx < 0) return null;
  return new URLSearchParams(href.slice(qIdx + 1)).get('chat') || null;
}

/** A device's icon: server, laptop, monitor (desktop, paired PC or shape unknown), sandbox (cloud), or not recorded. */
export function DeviceIcon({ kind, form, size = 12 }: { kind: DeviceKind; form?: string | null; size?: number }) {
  const name = deviceIconName(kind, form);
  const Icon = DEVICE_ICONS[name];
  return <Icon aria-hidden data-device-icon={name} width={size} height={size} className="flex-none" strokeWidth={2} />;
}

/** The "Recent ▾" menu that picks how the list is laid out. */
function ChatListModeMenu({ mode, onPick }: { mode: ChatListMode; onPick: (mode: ChatListMode) => void }) {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const items = useRef<(HTMLButtonElement | null)[]>([]);

  const close = useCallback((focusTrigger: boolean) => {
    setOpen(false);
    if (focusTrigger) trigger.current?.focus();
  }, []);
  useEffect(() => {
    if (!open) return;
    items.current[MODES.indexOf(mode)]?.focus();
    const onDown = (event: MouseEvent) => {
      if (!root.current?.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener('mousedown', onDown);
    return () => document.removeEventListener('mousedown', onDown);
    // Focus the checked item only when the menu opens.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const onMenuKey = (event: ReactKeyboardEvent) => {
    const at = items.current.findIndex((el) => el === document.activeElement);
    const move = (to: number) => { event.preventDefault(); items.current[(to + MODES.length) % MODES.length]?.focus(); };
    if (event.key === 'ArrowDown') move(at + 1);
    else if (event.key === 'ArrowUp') move(at - 1);
    else if (event.key === 'Home') move(0);
    else if (event.key === 'End') move(MODES.length - 1);
    else if (event.key === 'Escape') { event.preventDefault(); close(true); }
    else if (event.key === 'Tab') close(false);
  };

  return (
    <div ref={root} className="relative flex-none">
      <button
        ref={trigger}
        type="button"
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={tr('ui.sidebarChats.listChatsByMode', { mode: modeLabel(mode) })}
        onClick={() => setOpen((v) => !v)}
        onKeyDown={(e) => { if (e.key === 'ArrowDown' || e.key === 'ArrowUp') { e.preventDefault(); setOpen(true); } }}
        className={cn(
          'flex min-h-11 items-center gap-1 rounded-[6px] border border-line bg-bg pl-2.5 pr-2 text-[12px] font-semibold text-fg transition-colors hover:border-fg-dim md:min-h-[24px] md:pl-2 md:pr-1.5 md:text-[11px]',
          open && 'ring-2 ring-accent',
        )}
      >
        <span>{modeLabel(mode)}</span>
        <ChevronDown aria-hidden width={11} height={11} strokeWidth={2.6} />
      </button>
      {open && (
        <div role="menu" aria-label={tr('ui.sidebarChats.listChatsBy')} onKeyDown={onMenuKey}
          className="absolute right-0 top-full z-30 mt-1 flex w-40 flex-col rounded-[10px] border border-line bg-panel p-1 shadow-[0_12px_32px_rgba(0,0,0,0.18)]">
          {MODES.map((m, i) => (
            <button
              key={m}
              ref={(el) => { items.current[i] = el; }}
              type="button"
              role="menuitemradio"
              aria-checked={mode === m}
              tabIndex={-1}
              onClick={() => { onPick(m); close(true); }}
              className={cn('flex min-h-11 items-center gap-2 rounded-[7px] px-2.5 text-left text-[12.5px] text-fg hover:bg-panel-2 focus:bg-panel-2 focus:outline-none md:min-h-[30px]', mode === m && 'font-semibold')}
            >
              {m === 'recent' ? <Clock aria-hidden className="h-3.5 w-3.5 flex-none" />
                : m === 'agent' ? <svg aria-hidden width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" className="flex-none"><circle cx="12" cy="8" r="3.6" /><path d="M5 20a7 7 0 0 1 14 0" /></svg>
                  : <Monitor aria-hidden className="h-3.5 w-3.5 flex-none" />}
              <span className="min-w-0 flex-1 truncate">{modeLabel(m)}</span>
              {mode === m && <Check aria-hidden className="h-3.5 w-3.5 flex-none text-accent-ink" />}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

interface SidebarChatsProps {
  /** The sidebar is in 52px Rail-Only Focus Mode: show project-dot & agent/device flyouts. */
  collapsed: boolean;
  /** Widen the sidebar again (from the rail). */
  onExpand: () => void;
  /** Called after choosing a chat (closes the phone drawer). */
  onNavigate?: () => void;
  /** Optional portal slot inside the 52px left icon rail when collapsed on desktop. */
  railSlot?: HTMLElement | null;
}

/** How long after a failed read of the agents or teams their unknown chats are looked up again. */
const STRANGER_RETRY_MS = 15_000;

/**
 * Option A v3 Chat & Project Column:
 * - Quick filter strip (All / Projects / Unread with live count) + Recent ▾ mode menu.
 * - Expandable project accordions with 1-click chat switching and inline hover + to start a project chat.
 * - Chronological Pinned, Running / Waiting (● Run / ▲ Wait), Today, Yesterday, Earlier sections.
 * - Uncluttered resting rows with off-server-only device chips (PC / SBX) and gradient-backed
 *   absolute hover quick-actions (✓ Done, Pin, ⋯ More) that never shift text.
 * - Compact bottom buckets strip (Snoozed / Done / Archived).
 */
export default function SidebarChats({ collapsed, onExpand, onNavigate, railSlot = null }: SidebarChatsProps) {
  const navigate = useNavigate();
  const notifications = useOptionalNotifications();
  const { activeChatId, runningIds } = useChatNav();
  const { data: chatsData, refetch } = useResource<SidebarChat[]>('/sessions/chats');
  const { data: agentsData, error: agentsError, refetch: refetchAgents } = useResource<Named[]>('/agents', LIGHT);
  const { data: teamsData, error: teamsError, refetch: refetchTeams } = useResource<Named[]>('/teams');
  const { data: projectsData, refetch: refetchProjects } = useResource<{ projects?: SidebarProject[] }>('/projects');

  const projects = useMemo(
    () => (projectsData?.projects ?? []).filter((p) => p.id && !p.archived),
    [projectsData],
  );
  const projectById = useMemo(() => new Map(projects.map((p) => [p.id, p])), [projects]);
  const projectName = (id?: string | null) => (id ? projectById.get(id)?.name : undefined);

  const [mode, setMode] = useState<ChatListMode>(loadChatListMode);
  const [filter, setFilter] = useState<ChatListFilter>('all');
  const [closed, setClosed] = useState<Set<string>>(loadClosedSections);
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [showAll, setShowAll] = useState(false);
  const [renaming, setRenaming] = useState<{ id: string; title: string } | null>(null);
  const [openBucket, setOpenBucket] = useState<'snoozed' | 'settled' | 'archived' | null>(null);
  const [snoozing, setSnoozing] = useState<SidebarChat | null>(null);
  const [sharing, setSharing] = useState<{ id: string; title: string } | null>(null);
  const [moving, setMoving] = useState<{ id: string; title: string; project: string | null } | null>(null);
  const [nowMs, setNowMs] = useState(() => Date.now());

  // Chats other people shared with me (sessions/sharing.py).
  const location = useLocation();
  const { data: sharedData, refetch: refetchShared } = useResource<SharedChatRow[]>('/shared-chats');
  usePolling(() => { if (!document.hidden) void refetchShared({ silent: true }); }, 30_000, true);
  const shared = sharedData || [];

  // Agents, teams, and projects too: one made since the sidebar mounted owns new chats.
  const reread = useCallback(() => {
    void refetch({ silent: true });
    void refetchAgents({ silent: true });
    void refetchTeams({ silent: true });
    void refetchProjects({ silent: true });
  }, [refetch, refetchAgents, refetchTeams, refetchProjects]);
  useEffect(() => {
    window.addEventListener(CHATS_STALE, reread);
    return () => window.removeEventListener(CHATS_STALE, reread);
  }, [reread]);

  const agentById = useMemo(() => new Map((agentsData || []).filter((a) => a.id).map((a) => [a.id, a])), [agentsData]);
  const teamById = useMemo(() => new Map((teamsData || []).filter((t) => t.id).map((t) => [t.id, t])), [teamsData]);
  const running = useMemo(() => new Set(runningIds), [runningIds]);
  const isRunning = useCallback((c: SidebarChat) => !!c.running || running.has(c.id), [running]);

  const waitingChatIds = useMemo(() => {
    const ids = new Set<string>();
    for (const item of notifications?.inbox ?? []) {
      if ((item.kind === 'approval' || item.kind === 'question') && item.session_id) {
        ids.add(item.session_id);
      }
    }
    return ids;
  }, [notifications?.inbox]);

  const unreadChatIds = useMemo(() => {
    const ids = new Set<string>();
    for (const n of notifications?.notifications ?? []) {
      if (n.read) continue;
      const cid = chatIdFromHref(n.href);
      if (cid) ids.add(cid);
    }
    return ids;
  }, [notifications?.notifications]);

  const isWaiting = useCallback((c: SidebarChat) => !!c.waiting || waitingChatIds.has(c.id), [waitingChatIds]);
  const isUnread = useCallback(
    (c: SidebarChat) => c.id !== activeChatId && (!!c.unread || unreadChatIds.has(c.id) || isWaiting(c)),
    [activeChatId, unreadChatIds, isWaiting],
  );

  // Instant-based epoch-ms sorting (safe for naive, Z, offset, and space-separated ISO strings).
  const chats = useMemo(() => {
    const rows = (chatsData || []).filter((c) =>
      c.kind === 'team' ? !!c.team_id && teamById.has(c.team_id) : !!c.agent_id && agentById.has(c.agent_id),
    );
    return rows.sort((a, b) =>
      Number(!!b.pinned) - Number(!!a.pinned)
      || compareChatTimeDesc(a.updated_at, b.updated_at));
  }, [chatsData, agentById, teamById]);

  // Keep the list fresh while anything is running somewhere.
  const anyRunning = chats.some(isRunning);
  useEffect(() => {
    if (!anyRunning) return;
    const timer = window.setInterval(() => {
      if (!document.hidden) void refetch({ silent: true });
    }, 4_000);
    return () => window.clearInterval(timer);
  }, [anyRunning, refetch]);

  // A chat with an agent or team this sidebar hasn't heard of: read them again, once per stranger.
  const strangersRef = useRef<Set<string>>(new Set());
  const [strangerRetry, setStrangerRetry] = useState(0);
  useEffect(() => {
    if (!chatsData || !agentsData || !teamsData) return;
    let agentsMissing = false;
    let teamsMissing = false;
    for (const chat of chatsData) {
      const kind = chat.kind === 'team' ? 'team' : 'agent';
      const owner = kind === 'team' ? chat.team_id : chat.agent_id;
      const key = `${kind}:${owner}`;
      if (!owner || (kind === 'team' ? teamById : agentById).has(owner) || strangersRef.current.has(key)) continue;
      strangersRef.current.add(key);
      if (kind === 'team') teamsMissing = true; else agentsMissing = true;
    }
    if (agentsMissing) void refetchAgents({ silent: true });
    if (teamsMissing) void refetchTeams({ silent: true });
  }, [chatsData, agentsData, teamsData, agentById, teamById, refetchAgents, refetchTeams, strangerRetry]);

  useEffect(() => {
    const failed = [agentsError ? 'agent:' : null, teamsError ? 'team:' : null].filter((x): x is string => !!x);
    if (!failed.length) return;
    const timer = window.setTimeout(() => {
      for (const key of [...strangersRef.current]) {
        if (failed.some((prefix) => key.startsWith(prefix))) strangersRef.current.delete(key);
      }
      setStrangerRetry((n) => n + 1);
    }, STRANGER_RETRY_MS);
    return () => window.clearTimeout(timer);
  }, [agentsError, teamsError]);

  // Chats made somewhere else show up without a reload: poll the cheap version
  // token and refresh through useResource's refetch so its latestRef sequence
  // guard prevents any older in-flight poll from overwriting a newer fetch.
  const versionRef = useRef<string | null>(null);
  const versionInFlightRef = useRef(false);
  const checkVersion = useCallback(async () => {
    if (typeof document !== 'undefined' && document.hidden) return;
    if (versionInFlightRef.current) return;
    versionInFlightRef.current = true;
    try {
      const { data } = await api.get<{ version?: string }>('/sessions/chats/version');
      const next = data?.version;
      if (!next) return;
      const previous = versionRef.current;
      if (previous === next) return;
      if (previous !== null) {
        // Advance versionRef only once refetch succeeds, so a failed re-read
        // retries on the next tick.
        void refetchAgents({ silent: true });
        void refetchTeams({ silent: true });
        void refetchProjects({ silent: true });
        await refetch({ silent: true, throwOnError: true });
      }
      versionRef.current = next;
    } catch {
      /* signed out or engine restarting: try again on the next tick */
    } finally {
      versionInFlightRef.current = false;
    }
  }, [refetch, refetchAgents, refetchTeams, refetchProjects]);
  useEffect(() => { void checkVersion(); }, [checkVersion]);
  usePolling(checkVersion, VERSION_POLL_MS, true);

  // Advance the clock every minute (and at local midnight if sooner, plus when
  // returning to a backgrounded tab) so relative timestamps ("Now", "18m",
  // "2h") and chronological day buckets (Today / Yesterday / Earlier) stay
  // fresh without remounting or depending on snoozed threads.
  useEffect(() => {
    let timer: number | undefined;
    const clear = () => {
      if (timer !== undefined) {
        window.clearTimeout(timer);
        timer = undefined;
      }
    };
    const schedule = () => {
      clear();
      if (document.hidden) return;
      const now = Date.now();
      const d = new Date(now);
      const nextMidnight = new Date(d.getFullYear(), d.getMonth(), d.getDate() + 1).getTime();
      const untilMidnight = Math.max(100, nextMidnight - now + 50);
      const delay = Math.min(CLOCK_TICK_MS, untilMidnight);
      timer = window.setTimeout(() => {
        if (!document.hidden) {
          setNowMs(Date.now());
          schedule();
        }
      }, delay);
    };
    schedule();
    const onVisible = () => {
      if (document.hidden) {
        clear();
      } else {
        setNowMs(Date.now());
        schedule();
      }
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      clear();
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, []);

  // Automatically resurface snoozed threads when their wake-up time passes.
  const nextWakeMs = useMemo(() => nextSnoozeWakeMs(chats, nowMs), [chats, nowMs]);
  useEffect(() => {
    if (nextWakeMs === null) return;
    const delay = Math.min(Math.max(100, nextWakeMs - Date.now() + 50), 2_147_483_647);
    const timer = window.setTimeout(() => setNowMs(Date.now()), delay);
    return () => window.clearTimeout(timer);
  }, [nextWakeMs]);

  const grouped = useMemo(() => groupChats(chats, { nowMs }), [chats, nowMs]);
  const byDevice = useMemo(() => groupChatsByDevice(chats, { nowMs }), [chats, nowMs]);

  // Derived Option A v3 slices for Recent mode.
  const activeUnread = useMemo(
    () => [...grouped.pinned, ...grouped.active].filter(isUnread),
    [grouped.pinned, grouped.active, isUnread],
  );
  const unreadCount = activeUnread.length;

  const liveChats = useMemo(
    () => grouped.active.filter((c) => isRunning(c) || isWaiting(c)),
    [grouped.active, isRunning, isWaiting],
  );
  const liveIds = useMemo(() => new Set(liveChats.map((c) => c.id)), [liveChats]);

  // Project groups for expandable project accordions.
  const projectAccordions = useMemo(() => {
    const chatsByProject = new Map<string, SidebarChat[]>();
    const source = filter === 'projects'
      ? [...grouped.pinned, ...grouped.active]
      : grouped.active.filter((c) => !liveIds.has(c.id));
    for (const c of source) {
      if (!c.project_id || !projectById.has(c.project_id)) continue;
      const list = chatsByProject.get(c.project_id);
      if (list) list.push(c);
      else chatsByProject.set(c.project_id, [c]);
    }
    const list = projects
      .filter((p) => filter === 'projects' || (chatsByProject.get(p.id)?.length ?? 0) > 0)
      .map((p) => {
        const pChats = chatsByProject.get(p.id) ?? [];
        const latest = pChats[0]?.updated_at || '';
        return { project: p, chats: pChats, latest };
      });
    list.sort((a, b) =>
      Number(!!b.project.pinned) - Number(!!a.project.pinned)
      || compareChatTimeDesc(a.latest, b.latest)
      || a.project.name.localeCompare(b.project.name));
    return list;
  }, [filter, grouped.pinned, grouped.active, liveIds, projectById, projects]);

  const accordionProjectIds = useMemo(
    () => new Set(projectAccordions.map((a) => a.project.id)),
    [projectAccordions],
  );

  // General (non-project, non-live) active chats grouped into Today, Yesterday, Earlier.
  const generalActive = useMemo(
    () => grouped.active.filter((c) => !liveIds.has(c.id) && !(c.project_id && accordionProjectIds.has(c.project_id))),
    [grouped.active, liveIds, accordionProjectIds],
  );
  const chronological = useMemo(() => {
    const today: SidebarChat[] = [];
    const yesterday: SidebarChat[] = [];
    const earlier: SidebarChat[] = [];
    for (const c of generalActive) {
      const bucket = chatTimeBucket(c.updated_at, nowMs);
      if (bucket === 'today') today.push(c);
      else if (bucket === 'yesterday') yesterday.push(c);
      else earlier.push(c);
    }
    return { today, yesterday, earlier };
  }, [generalActive, nowMs]);

  const nameOf = (c: SidebarChat) =>
    (c.kind === 'team' ? teamById.get(c.team_id || '')?.name : agentById.get(c.agent_id || '')?.name) || '?';
  const avatarOf = (c: SidebarChat) => (c.kind === 'team' ? undefined : agentById.get(c.agent_id || '')?.avatar);

  const popout = isPopoutSearch(location.search);
  const open = (c: SidebarChat) => {
    onNavigate?.();
    navigate(chatHref(c, { popout }));
  };
  const startWith = (target: { kind: 'agent' | 'team'; id: string }) => {
    onNavigate?.();
    navigate(newChatHref(target, { popout }));
  };
  const startInProject = (project: SidebarProject) => {
    onNavigate?.();
    navigate(withPopout(newProjectChatHref({ id: project.id, agents: project.agents ?? [] }), popout));
  };

  const pickMode = (next: ChatListMode) => {
    setMode(next);
    setFilter('all');
    saveChatListMode(next);
  };
  const toggleSection = (key: string) => {
    setClosed((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      saveClosedSections(next);
      return next;
    });
  };
  const toggleBucket = (bucket: 'snoozed' | 'settled' | 'archived') => {
    setOpenBucket((prev) => (prev === bucket ? null : bucket));
  };

  // ── Row actions ──
  const chatEndpoint = (c: SidebarChat, suffix = '') => (
    c.kind === 'team'
      ? `/teams/${encodeURIComponent(c.team_id || '')}/chats/${encodeURIComponent(c.id)}${suffix}`
      : `/sessions/${encodeURIComponent(c.id)}${suffix}`
  );
  const update = async (c: SidebarChat, changes: { title?: string; pinned?: boolean; archived?: boolean }) => {
    try {
      await api.patch(chatEndpoint(c), changes);
    } catch {
      // The list is re-read below and shows what was actually saved.
    }
    reread();
    chatsEdited();
  };
  const snoozeChat = async (c: SidebarChat, payload: SnoozePayload) => {
    await api.post(chatEndpoint(c, '/snooze'), payload);
    setNowMs(Date.now());
    reread();
    chatsEdited();
  };
  const unsnoozeChat = async (c: SidebarChat) => {
    try {
      await api.delete(chatEndpoint(c, '/snooze'));
    } catch {
      // The list is re-read below and shows what was actually saved.
    }
    setNowMs(Date.now());
    reread();
    chatsEdited();
  };
  const settleChat = async (c: SidebarChat) => {
    await markThreadDone(c);
  };
  const reopenChat = async (c: SidebarChat) => {
    await reopenThread(c);
  };
  const popOutChat = (c: SidebarChat) => {
    void desktop.openThreadWindow(c.id, {
      title: c.title,
      teamId: c.kind === 'team' ? c.team_id : null,
    }).catch(() => {});
  };
  const saveRename = () => {
    const target = renaming && chats.find((c) => c.id === renaming.id);
    const title = renaming?.title.trim();
    setRenaming(null);
    if (target && title && title !== target.title) void update(target, { title });
  };
  const remove = async (c: SidebarChat) => {
    if (isRunning(c) || !confirm(tr('ui.sidebarChats.deleteThisConversation'))) return;
    try {
      await api.delete(c.kind === 'team' ? `/teams/${c.team_id}/chats/${c.id}` : `/sessions/${c.id}`);
      reread();
      chatsEdited({ deletedId: c.id });
    } catch {
      // Nothing changed; the list stays as it is.
    }
  };
  const saveAsSkill = async (c: SidebarChat) => {
    notifications?.push({ event: 'agent_alert', title: tr('ui.sidebarChats.writingASkillFromThis'), body: c.title });
    try {
      await api.post('/skill-drafts', { session_id: c.id });
      void notifications?.refreshInbox();
    } catch (err) {
      notifications?.push({ event: 'agent_alert', title: tr('ui.sidebarChats.couldnTWriteASkill'), body: errorMessage(err, tr('ui.sidebarChats.tryAgainInAMoment')) });
    }
  };

  // ── Collapsed: Focus Mode rail (quick project-dot flyouts + agent/team/device tiles) ──
  let rail: JSX.Element | null = null;
  if (collapsed) {
    const railChat = (c: SidebarChat): RailChat => ({
      id: c.id,
      title: c.title,
      when: fmtShortTime(c.updated_at, nowMs),
      running: isRunning(c),
      waiting: isWaiting(c),
      selected: c.id === activeChatId,
    });
    const activeChat = chats.find((c) => c.id === activeChatId);
    const groups: RailGroup[] = mode === 'device' ? byDevice.groups.map((g) => ({
      key: g.key,
      kind: 'device' as const,
      id: g.id,
      name: g.name,
      label: deviceNameWithOs(g.name, g.platform),
      icon: <DeviceIcon kind={g.kind} form={g.form} size={14} />,
      chats: g.chats.map(railChat),
      current: !!activeChat && deviceKey(activeChat) === g.key,
    })) : [
      // Quick project-dot flyouts when projects have active chats in Recent mode.
      ...(mode === 'recent'
        ? projects
            .map((p) => {
              const pChats = [...grouped.pinned, ...grouped.active].filter((c) => c.project_id === p.id);
              return { project: p, chats: pChats };
            })
            .filter(({ chats: pChats }) => pChats.length > 0)
            .map(({ project: p, chats: pChats }) => ({
              key: `project:${p.id}`,
              kind: 'project' as const,
              id: p.id,
              name: p.name,
              color: projectSwatch({ color: p.color ?? null }),
              chats: pChats.map(railChat),
              current: !!activeChat && activeChat.project_id === p.id,
            }))
        : []),
      ...grouped.groups.map((g) => {
        const named = g.kind === 'team' ? teamById.get(g.id) : agentById.get(g.id);
        return {
          key: g.key,
          kind: g.kind,
          id: g.id,
          name: named?.name || '?',
          avatar: g.kind === 'team' ? undefined : named?.avatar,
          chats: g.chats.map(railChat),
          current: !!activeChat && groupKey(activeChat) === g.key,
        };
      }),
    ];
    const railNode = (
      <div className={cn('min-h-0 flex-1', railSlot ? 'flex w-full' : 'hidden md:flex')}>
        <ChatRail
          bare
          groups={groups}
          pinned={grouped.pinned.map(railChat)}
          snoozedCount={grouped.snoozed.length}
          settledCount={grouped.settled.length}
          archivedCount={grouped.archived.length}
          onExpand={(key) => {
            if (key === ARCHIVED_KEY) setOpenBucket('archived');
            else if (key === SNOOZED_KEY) setOpenBucket('snoozed');
            else if (key === SETTLED_KEY) setOpenBucket('settled');
            else if (key?.startsWith('project:')) {
              setClosed((prev) => {
                if (!prev.has(key)) return prev;
                const next = new Set(prev);
                next.delete(key);
                saveClosedSections(next);
                return next;
              });
              setFilter('all');
              pickMode('recent');
            } else if (key?.startsWith('device:') || (key && mode === 'device')) pickMode('device');
            else if (key) pickMode('agent');
            onExpand();
          }}
          onNew={() => navigate(newChatHref(undefined, { popout }))}
          onNewWith={(g) => {
            if (g.kind === 'project') {
              const p = projectById.get(g.id);
              if (p) startInProject(p);
            } else if (g.kind !== 'device') {
              startWith({ kind: g.kind, id: g.id });
            }
          }}
          onOpenChat={(id) => {
            const chat = chats.find((c) => c.id === id);
            if (chat) open(chat);
          }}
        />
      </div>
    );
    rail = railSlot ? createPortal(railNode, railSlot) : railNode;
  }

  // ── Full list row (uncluttered at rest, gradient-backed absolute hover quick-actions) ──
  const row = (
    c: SidebarChat,
    opts: { badge: boolean; indent?: boolean; showWakeTime?: boolean; hideDevice?: boolean; hideProject?: boolean },
  ) => {
    const who = nameOf(c);
    const selected = c.id === activeChatId;
    const busy = isRunning(c);
    const waitingChat = isWaiting(c);
    const unread = !busy && !waitingChat && isUnread(c);
    const snoozed = !c.archived && !c.settled && isSnoozedChat(c, nowMs);
    if (renaming?.id === c.id) {
      return (
        <li key={c.id}>
          <form className={cn('flex items-center py-0.5', opts.indent ? 'pl-6' : 'pl-1')} onSubmit={(e) => { e.preventDefault(); saveRename(); }}>
            <input
              autoFocus
              value={renaming.title}
              maxLength={120}
              aria-label={tr('ui.sidebarChats.chatName')}
              onChange={(e) => setRenaming({ id: c.id, title: e.target.value })}
              onBlur={saveRename}
              onKeyDown={(e) => { if (e.key === 'Escape') { e.preventDefault(); setRenaming(null); } }}
              className="min-h-11 w-full min-w-0 rounded-lg border border-accent bg-bg px-2 text-[13px] text-fg focus:outline-none md:min-h-8"
            />
          </form>
        </li>
      );
    }
    const actions = [
      ...(isDesktop() ? [{
        label: tr('ui.sidebarChats.openInNewWindow'),
        onSelect: () => popOutChat(c),
      }] : []),
      { label: tr('ui.sidebarChats.rename'), disabled: busy, onSelect: () => setRenaming({ id: c.id, title: c.title }) },
      { label: c.pinned ? tr('ui.sidebarChats.unpin') : tr('ui.sidebarChats.pinToTop'), disabled: busy, onSelect: () => void update(c, { pinned: !c.pinned }) },
      ...(snoozed
        ? [{ label: tr('ui.sidebarChats.unsnooze'), disabled: busy, onSelect: () => void unsnoozeChat(c) }]
        : !c.archived
          ? [{ label: tr('ui.sidebarChats.snooze'), disabled: busy, onSelect: () => setSnoozing(c) }]
          : []),
      ...(c.settled
        ? [{ label: tr('ui.sidebarChats.reopen'), disabled: busy, onSelect: () => void reopenChat(c) }]
        : !c.archived
          ? [{ label: tr('ui.sidebarChats.settle'), disabled: busy, onSelect: () => void settleChat(c) }]
          : []),
      { label: c.archived ? tr('ui.sidebarChats.moveBackToChats') : tr('ui.sidebarChats.archive'), disabled: busy, onSelect: () => void update(c, { archived: !c.archived }) },
      ...(c.kind === 'team' ? [] : [
        { label: tr('ui.sidebarChats.share'), onSelect: () => setSharing({ id: c.id, title: c.title }) },
        { label: tr('ui.projects.moveToProject'), disabled: busy, onSelect: () => setMoving({ id: c.id, title: c.title, project: c.project_id ?? null }) },
        { label: tr('ui.sidebarChats.exportAsMarkdown'), onSelect: () => void exportChat(c.id, c.title, who).catch(() => {}) },
        { label: tr('ui.sidebarChats.saveAsSkill'), disabled: busy, onSelect: () => void saveAsSkill(c) },
      ]),
      { label: tr('ui.sidebarChats.delete'), danger: true, disabled: busy, onSelect: () => void remove(c) },
    ];
    const quick = c.settled
      ? { label: tr('ui.sidebarChats.reopenTitle', { title: c.title }), onSelect: () => void reopenChat(c) }
      : !c.archived
        ? { label: tr('ui.sidebarChats.markTitleAsDone', { title: c.title }), onSelect: () => void settleChat(c) }
        : null;
    const canQuickPin = !c.archived && !c.settled && !snoozed;
    const wakeLabel = opts.showWakeTime && c.snoozed_until ? formatSnoozeUntil(c.snoozed_until, nowMs, dateLocale()) : '';
    const project = !wakeLabel && !opts.hideProject ? projectName(c.project_id) : undefined;
    // Off-server-only device chips (PC / SBX); hidden for server chats.
    const device = !opts.hideDevice ? chatDevice(c) : null;
    const deviceName = device && device.kind !== 'server' ? deviceLabel(device) : '';
    const deviceCode = device && device.kind !== 'server' ? deviceChipCode(device.kind) : '';
    const deviceTip = deviceName ? tr('ui.chatDevices.ranOnName', { name: deviceNameWithOs(deviceName, device?.platform) }) : '';
    const compactDevice = !!(wakeLabel || project);
    const shortTime = fmtShortTime(c.updated_at, nowMs);

    return (
      <li
        key={c.id}
        className="cx-chat-row group relative rounded-[7px]"
        data-chat-row={c.id}
        data-selected={selected ? 'true' : undefined}
      >
        <button
          type="button"
          onClick={() => open(c)}
          aria-current={selected ? 'page' : undefined}
          title={c.started_by ? tr('ui.sidebarChats.titleStartedByAgentName', { title: c.title, agent_name: c.started_by.agent_name || 'an agent' }) : c.title}
          className={cn(
            'cx-chat-row-btn relative flex min-h-11 w-full items-center gap-1.5 rounded-[7px] pr-12 text-left text-[13.5px] transition-colors md:min-h-[31px] md:pr-1.5 md:text-[12.5px]',
            opts.indent ? 'pl-7' : 'pl-2',
            selected ? 'font-semibold text-fg' : 'text-fg/90 hover:bg-panel-2',
          )}
        >
          {opts.badge && <AgentBadge name={who} team={c.kind === 'team'} avatar={avatarOf(c)} size="sm" />}
          {opts.badge && <span className="sr-only">{who}: </span>}
          <span className="min-w-0 flex-1 truncate">{c.title}</span>
          {unread && (
            <span
              aria-label={tr('ui.sidebarChats.unread')}
              className="h-1.5 w-1.5 flex-none rounded-full bg-accent-ink dark:bg-accent"
            />
          )}
          {wakeLabel && (
            <span
              title={tr('ui.sidebarChats.snoozedUntilWhen', { when: wakeLabel })}
              className="inline-flex flex-none items-center gap-1 rounded border border-line px-1 text-[10px] text-fg-dim"
            >
              <Clock aria-hidden className="h-2.5 w-2.5 flex-none" />
              <span>{wakeLabel}</span>
            </span>
          )}
          {project && (
            <span
              title={tr('ui.sidebarChats.inProject', { name: project })}
              className="max-w-[30%] flex-none truncate rounded border border-line px-1 text-[10px] text-fg-dim"
            >
              {project}
            </span>
          )}
          {device && deviceName && (
            <span
              role="img"
              title={deviceTip}
              aria-label={deviceTip}
              data-device-chip={compactDevice ? 'icon' : 'full'}
              className={cn(
                'inline-flex flex-none items-center rounded border border-line bg-bg font-mono text-[9px] font-semibold leading-[15px] text-fg-dim',
                compactDevice ? 'h-[17px] w-[17px] justify-center' : 'h-[17px] gap-0.5 px-1',
              )}
            >
              <DeviceIcon kind={device.kind} form={device.form} size={10} />
              {!compactDevice && <span aria-hidden="true">{deviceCode || deviceName}</span>}
            </span>
          )}
          {waitingChat ? (
            <span
              data-testid={`waiting-${c.id}`}
              className="inline-flex h-[18px] flex-none items-center gap-0.5 rounded-full border border-warn-ink/35 bg-warn/20 px-1.5 font-mono text-[9.5px] font-bold text-warn-ink"
            >
              <span aria-hidden="true">▲</span>
              <span>{tr('ui.sidebarChats.waitBadge')}</span>
            </span>
          ) : busy ? (
            <span
              aria-label={tr('ui.sidebarChats.working')}
              title={tr('ui.sidebarChats.working_3b4d')}
              data-testid={`running-${c.id}`}
              className="inline-flex h-[18px] flex-none items-center gap-0.5 rounded-full border border-accent-ink/35 bg-accent/20 px-1.5 font-mono text-[9.5px] font-bold text-accent-ink"
            >
              <span aria-hidden="true">●</span>
              <span>{tr('ui.sidebarChats.runBadge')}</span>
            </span>
          ) : shortTime ? (
            <span className="flex-none font-mono text-[10px] text-fg-dim">{shortTime}</span>
          ) : null}
        </button>

        {/* Gradient-backed absolute hover quick-actions (zero text shift) */}
        <div
          data-testid={`row-actions-${c.id}`}
          className="cx-row-actions absolute right-0.5 top-1/2 flex -translate-y-1/2 items-center gap-0.5 rounded-r-[7px] pl-0 pr-0.5 transition-opacity md:pointer-events-none md:pl-4 md:opacity-0 md:group-focus-within:pointer-events-auto md:group-focus-within:opacity-100 md:group-hover:pointer-events-auto md:group-hover:opacity-100"
        >
          {quick && (
            <button
              type="button"
              disabled={busy}
              onClick={quick.onSelect}
              aria-label={quick.label}
              title={quick.label}
              data-testid={`row-done-${c.id}`}
              className="hidden h-[23px] w-[23px] place-items-center rounded-[5px] border border-transparent bg-panel text-fg-dim transition-colors hover:border-ok/40 hover:text-ok disabled:cursor-not-allowed disabled:opacity-40 md:grid"
            >
              {c.settled
                ? <RotateCcw aria-hidden className="h-3 w-3" strokeWidth={2.3} />
                : <Check aria-hidden className="h-3 w-3" strokeWidth={2.6} />}
            </button>
          )}
          {canQuickPin && (
            <button
              type="button"
              disabled={busy}
              onClick={() => void update(c, { pinned: !c.pinned })}
              aria-label={c.pinned
                ? tr('ui.sidebarChats.unpinChatTitle', { title: c.title })
                : tr('ui.sidebarChats.pinChatTitle', { title: c.title })}
              title={c.pinned ? tr('ui.sidebarChats.unpin') : tr('ui.sidebarChats.pinToTop')}
              data-testid={`row-pin-${c.id}`}
              className={cn(
                'hidden h-[23px] w-[23px] place-items-center rounded-[5px] border border-transparent bg-panel transition-colors hover:border-line hover:text-fg disabled:cursor-not-allowed disabled:opacity-40 md:grid',
                c.pinned ? 'text-accent-ink' : 'text-fg-dim',
              )}
            >
              <PinIcon aria-hidden className="h-3 w-3" strokeWidth={2.1} />
            </button>
          )}
          <ChatRowMenu compact label={tr('ui.sidebarChats.moreActionsForTitle', { title: c.title })} actions={actions} />
        </div>
      </li>
    );
  };

  const shownEarlier = showAll ? chronological.earlier : chronological.earlier.slice(0, RECENT_PREVIEW);
  const hasBuckets = grouped.snoozed.length > 0 || grouped.settled.length > 0 || grouped.archived.length > 0;
  const activeBucketChats = openBucket === 'snoozed'
    ? grouped.snoozed
    : openBucket === 'settled'
      ? grouped.settled
      : openBucket === 'archived'
        ? grouped.archived
        : [];
  const activeBucketLabel = openBucket === 'snoozed'
    ? tr('ui.sidebarChats.snoozedChats')
    : openBucket === 'settled'
      ? tr('ui.sidebarChats.settledChats')
      : tr('ui.sidebarChats.archivedChats');

  // Auto-close the open bucket if its items empty out (e.g. snooze expired or reopened).
  useEffect(() => {
    if (openBucket === 'snoozed' && grouped.snoozed.length === 0) setOpenBucket(null);
    if (openBucket === 'settled' && grouped.settled.length === 0) setOpenBucket(null);
    if (openBucket === 'archived' && grouped.archived.length === 0) setOpenBucket(null);
  }, [openBucket, grouped.snoozed.length, grouped.settled.length, grouped.archived.length]);

  const renderProjectAccordions = () => (
    <section aria-label={tr('ui.sidebarChats.projects')} data-testid="project-accordions" className="flex flex-col gap-0.5">
      <div className="flex items-center justify-between px-1.5 pb-0.5 pt-1 text-[10px] font-bold uppercase tracking-[0.07em] text-fg-dim">
        <span>{tr('ui.sidebarChats.projects')}</span>
        <span className="font-mono text-[10px] font-medium tracking-normal">{projectAccordions.length}</span>
      </div>
      {projectAccordions.length === 0 ? (
        <p className="px-2 py-2 text-[12px] text-fg-dim">{tr('ui.sidebarChats.noProjectsYet')}</p>
      ) : (
        projectAccordions.map(({ project: p, chats: pChats }) => {
          const sectionKey = `project:${p.id}`;
          const isOpen = !closed.has(sectionKey);
          const sectionId = `sidebar-proj-${p.id.replace(/[^a-zA-Z0-9_-]/g, '-')}`;
          return (
            <div key={p.id} className="flex flex-col" data-project-accordion={p.id}>
              <div className="group/proj flex min-h-11 items-center gap-1 rounded-[7px] px-1 hover:bg-panel-2 md:min-h-[30px]">
                <button
                  type="button"
                  aria-expanded={isOpen}
                  aria-controls={sectionId}
                  onClick={() => toggleSection(sectionKey)}
                  className="flex min-h-11 min-w-0 flex-1 items-center gap-1.5 text-left text-[13px] font-semibold text-fg md:min-h-[30px] md:text-[12.5px]"
                >
                  <ChevronDown
                    aria-hidden="true"
                    width={11}
                    height={11}
                    strokeWidth={2.5}
                    className={cn('flex-none text-fg-dim transition-transform', !isOpen && '-rotate-90')}
                  />
                  <span
                    aria-hidden="true"
                    className="h-2 w-2 flex-none rounded-full"
                    style={{ backgroundColor: projectSwatch({ color: p.color ?? null }) }}
                  />
                  <span className="min-w-0 flex-1 truncate">{p.name}</span>
                  <span className="flex-none font-mono text-[10px] font-normal text-fg-dim">{pChats.length}</span>
                </button>
                <button
                  type="button"
                  onClick={() => startInProject(p)}
                  aria-label={tr('ui.sidebarChats.newChatInProject', { name: p.name })}
                  title={tr('ui.sidebarChats.newChatInProject', { name: p.name })}
                  className="grid h-11 w-11 flex-none place-items-center rounded-[8px] border border-line bg-panel text-fg-dim transition-opacity hover:border-fg-dim hover:text-fg md:h-[22px] md:w-[22px] md:rounded-[6px] md:opacity-0 md:focus:opacity-100 md:group-focus-within/proj:opacity-100 md:group-hover/proj:opacity-100"
                >
                  <Plus aria-hidden="true" className="h-3.5 w-3.5 md:h-3 md:w-3" strokeWidth={2.4} />
                </button>
              </div>
              {isOpen && (
                <ul
                  id={sectionId}
                  aria-label={tr('ui.sidebarChats.nameChats', { name: p.name })}
                  className="ml-[11px] mt-0.5 flex flex-col gap-px border-l border-line pl-1.5"
                >
                  {pChats.length === 0 ? (
                    <li className="px-2 py-1 text-[11.5px] text-fg-dim">{tr('ui.sidebarChats.noChatsInProject')}</li>
                  ) : (
                    pChats.map((c) => row(c, { badge: true, hideProject: true }))
                  )}
                </ul>
              )}
            </div>
          );
        })
      )}
    </section>
  );

  return (
    <>
    {rail}
    <div className={cn('flex min-h-0 flex-1 flex-col', collapsed && 'md:hidden')}>
      {/* Quick Filter Strip (All / Projects / Unread) + Recent ▾ Mode Menu */}
      <div className="flex min-w-0 flex-none items-center justify-between gap-1.5 border-b border-line px-2 py-1.5">
        <div
          role="tablist"
          aria-label={tr('ui.sidebarChats.filterThreads')}
          className="inline-flex min-w-0 max-w-full items-center gap-0.5 overflow-x-auto rounded-[7px] bg-panel-2 p-0.5 [scrollbar-width:none]"
        >
          {(['all', 'projects', 'unread'] as const).map((val) => {
            const active = filter === val;
            const label = val === 'all'
              ? tr('ui.sidebarChats.filterAll')
              : val === 'projects'
                ? tr('ui.sidebarChats.filterProjects')
                : tr('ui.sidebarChats.filterUnread');
            return (
              <button
                key={val}
                type="button"
                role="tab"
                aria-selected={active}
                onClick={() => setFilter(val)}
                className={cn(
                  'inline-flex min-h-11 flex-none items-center gap-1 whitespace-nowrap rounded-[5px] px-2 text-[12px] font-semibold transition-colors md:min-h-[22px] md:px-1.5 md:text-[11px]',
                  active ? 'bg-panel text-fg shadow-[0_1px_2px_rgba(0,0,0,0.08)]' : 'text-fg-dim hover:text-fg',
                )}
              >
                <span>{label}</span>
                {val === 'unread' && unreadCount > 0 && (
                  <span className="rounded-full bg-accent/30 px-1 font-mono text-[9.5px] font-bold text-accent-ink">
                    {unreadCount}
                  </span>
                )}
              </button>
            );
          })}
        </div>
        <ChatListModeMenu mode={mode} onPick={pickMode} />
      </div>

      {/* Scrollable Chat & Project List */}
      <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-1.5 py-1.5 [scrollbar-width:thin]">
        {filter === 'unread' ? (
          activeUnread.length === 0 ? (
            <div className="mx-1 my-3 rounded-lg border border-dashed border-line bg-bg px-3 py-4 text-center">
              <div className="text-[12.5px] font-semibold text-fg">{tr('ui.sidebarChats.allCaughtUp')}</div>
              <p className="mt-0.5 text-[11.5px] text-fg-dim">{tr('ui.sidebarChats.noUnreadChats')}</p>
            </div>
          ) : (
            <section aria-label={tr('ui.sidebarChats.filterUnread')}>
              <div className="flex items-center justify-between px-1.5 pb-0.5 pt-1 text-[10px] font-bold uppercase tracking-[0.07em] text-fg-dim">
                <span>{tr('ui.sidebarChats.filterUnread')}</span>
                <span className="font-mono text-[10px] font-medium tracking-normal">{activeUnread.length}</span>
              </div>
              <ul aria-label={tr('ui.sidebarChats.filterUnread')} className="flex flex-col gap-px">
                {activeUnread.map((c) => row(c, { badge: true }))}
              </ul>
            </section>
          )
        ) : filter === 'projects' ? (
          renderProjectAccordions()
        ) : chats.length === 0 ? (
          <p className="px-2 py-2 text-[12.5px] text-fg-dim">{chatsData ? tr('ui.sidebarChats.noChatsYet') : tr('ui.sidebarChats.loading')}</p>
        ) : mode === 'recent' ? (
          <div className="flex flex-col gap-1.5">
            {grouped.pinned.length > 0 && (
              <section aria-label={tr('ui.sidebarChats.pinnedChats')}>
                <div className="flex items-center justify-between px-1.5 pb-0.5 pt-0.5 text-[10px] font-bold uppercase tracking-[0.07em] text-fg-dim">
                  <span>{tr('ui.sidebarChats.pinned')}</span>
                  <span className="font-mono text-[10px] font-medium tracking-normal">{grouped.pinned.length}</span>
                </div>
                <ul aria-label={tr('ui.sidebarChats.pinnedChats')} className="flex flex-col gap-px">
                  {grouped.pinned.map((c) => row(c, { badge: true }))}
                </ul>
              </section>
            )}

            {liveChats.length > 0 && (
              <section aria-label={tr('ui.sidebarChats.runningWaiting')}>
                <div className="flex items-center justify-between px-1.5 pb-0.5 pt-1 text-[10px] font-bold uppercase tracking-[0.07em] text-fg-dim">
                  <span>{tr('ui.sidebarChats.runningWaiting')}</span>
                  <span className="font-mono text-[10px] font-medium tracking-normal">{tr('ui.sidebarChats.nLive', { n: liveChats.length })}</span>
                </div>
                <ul aria-label={tr('ui.sidebarChats.runningWaiting')} className="flex flex-col gap-px">
                  {liveChats.map((c) => row(c, { badge: true }))}
                </ul>
              </section>
            )}

            {projectAccordions.length > 0 && renderProjectAccordions()}

            {chronological.today.length > 0 && (
              <section aria-label={tr('ui.sidebarChats.today')}>
                <div className="flex items-center justify-between px-1.5 pb-0.5 pt-1 text-[10px] font-bold uppercase tracking-[0.07em] text-fg-dim">
                  <span>{tr('ui.sidebarChats.today')}</span>
                  <span className="font-mono text-[10px] font-medium tracking-normal">{chronological.today.length}</span>
                </div>
                <ul aria-label={tr('ui.sidebarChats.today')} className="flex flex-col gap-px">
                  {chronological.today.map((c) => row(c, { badge: true }))}
                </ul>
              </section>
            )}

            {chronological.yesterday.length > 0 && (
              <section aria-label={tr('ui.sidebarChats.yesterday')}>
                <div className="flex items-center justify-between px-1.5 pb-0.5 pt-1 text-[10px] font-bold uppercase tracking-[0.07em] text-fg-dim">
                  <span>{tr('ui.sidebarChats.yesterday')}</span>
                  <span className="font-mono text-[10px] font-medium tracking-normal">{chronological.yesterday.length}</span>
                </div>
                <ul aria-label={tr('ui.sidebarChats.yesterday')} className="flex flex-col gap-px">
                  {chronological.yesterday.map((c) => row(c, { badge: true }))}
                </ul>
              </section>
            )}

            {chronological.earlier.length > 0 && (
              <section aria-label={tr('ui.sidebarChats.earlier')}>
                <div className="flex items-center justify-between px-1.5 pb-0.5 pt-1 text-[10px] font-bold uppercase tracking-[0.07em] text-fg-dim">
                  <span>{tr('ui.sidebarChats.earlier')}</span>
                  <span className="font-mono text-[10px] font-medium tracking-normal">{chronological.earlier.length}</span>
                </div>
                <ul aria-label={tr('ui.sidebarChats.earlier')} className="flex flex-col gap-px">
                  {shownEarlier.map((c) => row(c, { badge: true }))}
                  {chronological.earlier.length > shownEarlier.length && (
                    <li>
                      <button type="button" onClick={() => setShowAll(true)} className="min-h-11 w-full rounded-lg px-2 text-left text-[12px] text-fg-dim hover:bg-panel-2 hover:text-fg md:min-h-8">
                        {tr('ui.sidebarChats.showValueMore', { value: chronological.earlier.length - shownEarlier.length })}
                      </button>
                    </li>
                  )}
                </ul>
              </section>
            )}
          </div>
        ) : mode === 'device' ? (
          <div className="flex flex-col gap-1">
            {byDevice.pinned.length > 0 && (
              <section aria-label={tr('ui.sidebarChats.pinnedChats')}>
                <div className="px-1.5 pb-0.5 pt-0.5 text-[10px] font-bold uppercase tracking-[0.07em] text-fg-dim">
                  {tr('ui.sidebarChats.pinned')}
                </div>
                <ul aria-label={tr('ui.sidebarChats.pinnedChats')} className="flex flex-col gap-px">
                  {byDevice.pinned.map((c) => row(c, { badge: true }))}
                </ul>
              </section>
            )}
            {byDevice.groups.map((g) => {
              const isOpen = isSectionOpen(closed, g.key);
              const limit = expanded.has(g.key) ? Infinity : GROUP_PREVIEW;
              const shown = g.chats.slice(0, limit);
              const busyHere = g.chats.some(isRunning);
              const sectionId = `sidebar-section-${g.key.replace(/[^a-zA-Z0-9_-]/g, '-')}`;
              return (
                <section key={g.key} aria-label={tr('ui.sidebarChats.nameChats', { name: g.name })} data-chat-section={g.key}>
                  <button
                    type="button"
                    aria-expanded={isOpen}
                    aria-controls={sectionId}
                    onClick={() => toggleSection(g.key)}
                    className="flex min-h-11 w-full min-w-0 items-center gap-1.5 rounded-[7px] px-1.5 text-left hover:bg-panel-2 md:min-h-[30px]"
                  >
                    <ChevronDown aria-hidden width={11} height={11} strokeWidth={2.5} className={cn('flex-none text-fg-dim transition-transform', !isOpen && '-rotate-90')} />
                    <span aria-hidden title={deviceNameWithOs(g.name, g.platform)} className={cn('grid h-[18px] w-[18px] flex-none place-items-center rounded border border-line bg-panel-2 text-fg', g.kind === 'older' && 'border-dashed text-fg-dim')}>
                      <DeviceIcon kind={g.kind} form={g.form} size={11} />
                    </span>
                    <span className={cn('min-w-0 flex-1 truncate text-[12.5px] font-semibold', g.kind === 'older' && 'font-medium text-fg-dim')}>{g.name}</span>
                    {busyHere && <span aria-label={tr('ui.sidebarChats.working')} className="h-1.5 w-1.5 flex-none animate-pulse rounded-full bg-accent" />}
                    <span className="flex-none font-mono text-[10.5px] text-fg-dim">{g.chats.length}</span>
                  </button>
                  {isOpen && (
                    <ul id={sectionId} className="flex flex-col gap-px">
                      {shown.map((c) => row(c, { badge: true, indent: true, hideDevice: true }))}
                      {g.chats.length > shown.length && (
                        <li>
                          <button
                            type="button"
                            onClick={() => setExpanded((prev) => new Set(prev).add(g.key))}
                            className="min-h-11 w-full rounded-lg pl-7 text-left text-[12px] text-fg-dim hover:bg-panel-2 hover:text-fg md:min-h-8"
                          >
                            {tr('ui.sidebarChats.showValueMore', { value: g.chats.length - shown.length })}
                          </button>
                        </li>
                      )}
                    </ul>
                  )}
                </section>
              );
            })}
          </div>
        ) : (
          <div className="flex flex-col gap-1">
            {grouped.pinned.length > 0 && (
              <section aria-label={tr('ui.sidebarChats.pinnedChats')}>
                <div className="px-1.5 pb-0.5 pt-0.5 text-[10px] font-bold uppercase tracking-[0.07em] text-fg-dim">
                  {tr('ui.sidebarChats.pinned')}
                </div>
                <ul aria-label={tr('ui.sidebarChats.pinnedChats')} className="flex flex-col gap-px">
                  {grouped.pinned.map((c) => row(c, { badge: true }))}
                </ul>
              </section>
            )}
            {grouped.groups.map((g) => {
              const named = g.kind === 'team' ? teamById.get(g.id) : agentById.get(g.id);
              const name = named?.name || '?';
              const isOpen = !closed.has(g.key);
              const limit = expanded.has(g.key) ? Infinity : GROUP_PREVIEW;
              const shown = g.chats.slice(0, limit);
              const busyHere = g.chats.some(isRunning);
              const sectionId = `sidebar-section-${g.key.replace(/[^a-zA-Z0-9_-]/g, '-')}`;
              return (
                <section key={g.key} aria-label={tr('ui.sidebarChats.nameChats', { name })} data-chat-section={g.key}>
                  <div className="group/sec flex items-center rounded-[7px] hover:bg-panel-2">
                    <button
                      type="button"
                      aria-expanded={isOpen}
                      aria-controls={sectionId}
                      onClick={() => toggleSection(g.key)}
                      className="flex min-h-11 min-w-0 flex-1 items-center gap-1.5 pl-1.5 text-left md:min-h-[30px]"
                    >
                      <ChevronDown aria-hidden width={11} height={11} strokeWidth={2.5} className={cn('flex-none text-fg-dim transition-transform', !isOpen && '-rotate-90')} />
                      <AgentBadge name={name} team={g.kind === 'team'} avatar={g.kind === 'team' ? undefined : named?.avatar} size="sm" />
                      <span className="min-w-0 flex-1 truncate text-[12.5px] font-semibold">{name}</span>
                      {busyHere && <span aria-label={tr('ui.sidebarChats.working')} className="h-1.5 w-1.5 flex-none animate-pulse rounded-full bg-accent" />}
                      <span className="flex-none font-mono text-[10.5px] text-fg-dim">{g.chats.length}</span>
                    </button>
                    <button
                      type="button"
                      onClick={() => startWith({ kind: g.kind, id: g.id })}
                      aria-label={tr('ui.sidebarChats.newChatWithName', { name })}
                      title={tr('ui.sidebarChats.newChatWithName', { name })}
                      className="mx-1 grid h-11 w-11 flex-none place-items-center rounded-[8px] text-fg-dim hover:text-fg md:h-[22px] md:w-[22px] md:rounded-[6px] md:opacity-0 md:focus:opacity-100 md:group-hover/sec:opacity-100"
                    >
                      <Plus aria-hidden="true" className="h-3.5 w-3.5 md:h-3 md:w-3" strokeWidth={2.4} />
                    </button>
                  </div>
                  {isOpen && (
                    <ul id={sectionId} className="flex flex-col gap-px">
                      {shown.map((c) => row(c, { badge: false, indent: true }))}
                      {g.chats.length > shown.length && (
                        <li>
                          <button
                            type="button"
                            onClick={() => setExpanded((prev) => new Set(prev).add(g.key))}
                            className="min-h-11 w-full rounded-lg pl-7 text-left text-[12px] text-fg-dim hover:bg-panel-2 hover:text-fg md:min-h-8"
                          >
                            {tr('ui.sidebarChats.showValueMore', { value: g.chats.length - shown.length })}
                          </button>
                        </li>
                      )}
                    </ul>
                  )}
                </section>
              );
            })}
          </div>
        )}

        {shared.length > 0 && filter === 'all' && (
          <section aria-label={tr('ui.sidebarChats.sharedWithYou')} className="mt-2">
            <div className="px-1.5 pb-1 pt-1 text-[10px] font-bold uppercase tracking-[0.07em] text-fg-dim">{tr('ui.sidebarChats.sharedWithYou')}</div>
            <ul className="flex flex-col gap-px">
              {shared.map((c) => {
                const href = sharedChatHref(c.id);
                const selected = location.pathname === href;
                return (
                  <li key={c.id}>
                    <button
                      type="button"
                      onClick={() => { onNavigate?.(); navigate(href); }}
                      aria-current={selected ? 'page' : undefined}
                      title={tr('ui.sidebarChats.titleOwnerSChatWith', { title: c.title, owner: c.owner, name: c.agent.name })}
                      className={cn(
                        'flex min-h-11 w-full items-center gap-2 rounded-[7px] pl-2 pr-1.5 text-left text-[12.5px] transition-colors md:min-h-[31px]',
                        selected ? 'bg-panel-2 font-medium text-fg' : 'text-fg/90 hover:bg-panel-2',
                      )}
                    >
                      <AgentBadge name={c.agent.name} avatar={c.agent.avatar} size="sm" />
                      <span className="min-w-0 flex-1 truncate">{c.title}</span>
                      <span className="flex-none truncate text-[11px] text-fg-dim">{c.owner}</span>
                      {c.running && <span aria-label={tr('ui.sidebarChats.working')} className="h-1.5 w-1.5 flex-none animate-pulse rounded-full bg-accent" />}
                    </button>
                  </li>
                );
              })}
            </ul>
          </section>
        )}
      </div>

      {/* Expandable bucket list (when Snoozed / Done / Archived is toggled open) */}
      {openBucket && activeBucketChats.length > 0 && (
        <div className="max-h-[40%] flex-none overflow-y-auto border-t border-line bg-bg/60 px-1.5 py-1.5 [scrollbar-width:thin]">
          <div className="flex items-center justify-between px-1.5 pb-1 text-[10px] font-bold uppercase tracking-[0.07em] text-fg-dim">
            <span>{activeBucketLabel}</span>
            <span className="font-mono text-[10px] font-medium tracking-normal">{activeBucketChats.length}</span>
          </div>
          <ul aria-label={activeBucketLabel} className="flex flex-col gap-px">
            {activeBucketChats.map((c) => row(c, { badge: true, showWakeTime: openBucket === 'snoozed' }))}
          </ul>
        </div>
      )}

      {/* Compact bottom buckets strip (Snoozed / Done / Archived) */}
      {hasBuckets && (
        <div
          aria-label={tr('ui.sidebarChats.buckets')}
          className="flex flex-none items-center justify-between gap-1 border-t border-line bg-panel px-2 py-1"
        >
          {grouped.snoozed.length > 0 && (
            <button
              type="button"
              aria-expanded={openBucket === 'snoozed'}
              onClick={() => toggleBucket('snoozed')}
              className={cn(
                'inline-flex min-h-11 items-center gap-1 rounded-[6px] px-2 text-[11.5px] font-medium text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg md:min-h-[24px] md:px-1.5 md:text-[11px]',
                openBucket === 'snoozed' && 'bg-panel-2 text-fg',
              )}
            >
              <span>{tr('ui.sidebarChats.snoozedLength', { length: grouped.snoozed.length })}</span>
            </button>
          )}
          {grouped.settled.length > 0 && (
            <button
              type="button"
              aria-expanded={openBucket === 'settled'}
              onClick={() => toggleBucket('settled')}
              className={cn(
                'inline-flex min-h-11 items-center gap-1 rounded-[6px] px-2 text-[11.5px] font-medium text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg md:min-h-[24px] md:px-1.5 md:text-[11px]',
                openBucket === 'settled' && 'bg-panel-2 text-fg',
              )}
            >
              <span>{tr('ui.sidebarChats.settledLength', { length: grouped.settled.length })}</span>
            </button>
          )}
          {grouped.archived.length > 0 && (
            <button
              type="button"
              aria-expanded={openBucket === 'archived'}
              onClick={() => toggleBucket('archived')}
              className={cn(
                'inline-flex min-h-11 items-center gap-1 rounded-[6px] px-2 text-[11.5px] font-medium text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg md:min-h-[24px] md:px-1.5 md:text-[11px]',
                openBucket === 'archived' && 'bg-panel-2 text-fg',
              )}
            >
              <span>{tr('ui.sidebarChats.archivedLength', { length: grouped.archived.length })}</span>
            </button>
          )}
        </div>
      )}
    </div>
    {snoozing && (
      <SnoozeChatDialog
        title={snoozing.title}
        onSnooze={(payload) => snoozeChat(snoozing, payload)}
        onClose={() => setSnoozing(null)}
      />
    )}
    {sharing && <ShareChatDialog chatId={sharing.id} title={sharing.title} onClose={() => setSharing(null)} />}
    {moving && (
      <MoveToProjectDialog chatId={moving.id} title={moving.title} current={moving.project}
        onClose={() => setMoving(null)} onMoved={() => { void refetch({ silent: true }); chatsEdited(); }} />
    )}
    </>
  );
}
