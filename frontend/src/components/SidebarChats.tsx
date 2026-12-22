import { useCallback, useEffect, useMemo, useRef, useState, type KeyboardEvent as ReactKeyboardEvent } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { Check, ChevronDown, Clock, Cloud, History, Laptop, Monitor, Pin as PinIcon, RotateCcw, Server } from 'lucide-react';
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
import { fmtRelative } from '@/lib/transcript';
import {
  ARCHIVED_KEY, GROUP_PREVIEW, SETTLED_KEY, SNOOZED_KEY, chatDevice, deviceIconName, deviceKey, deviceLabel,
  deviceNameWithOs, formatSnoozeUntil, groupChats, groupChatsByDevice, groupKey, isSectionOpen, isSnoozedChat,
  loadClosedSections, nextSnoozeWakeMs, saveClosedSections, type ChatRanOn, type DeviceIconName, type DeviceKind,
} from '@/lib/chatGroups';
import {
  CHATS_STALE, chatHref, chatsEdited, isPopoutSearch, newChatHref, useChatNav,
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
  /** The project the chat is in (projects are managed on the Projects page). */
  project_id?: string | null;
  started_by?: { agent_id: string; agent_name: string } | null;
  /** Where the chat's last turn ran; null for chats from before that was recorded. */
  ran_on?: ChatRanOn | null;
}

interface Named { id: string; name: string; avatar?: AgentAvatar | null }

export type ChatListMode = 'recent' | 'agent' | 'device';
const MODES: readonly ChatListMode[] = ['recent', 'agent', 'device'];
const MODE_KEY = 'chatList.mode';
/** Chats the Recent list shows before "Show more". */
const RECENT_PREVIEW = 25;
/** How often the list asks whether any chat was added or changed elsewhere. */
const VERSION_POLL_MS = 4_000;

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
        className={cn('flex min-h-8 items-center gap-1 rounded-lg bg-panel-2 pl-2.5 pr-2 text-[12px] font-semibold text-fg md:min-h-6', open && 'ring-2 ring-accent')}
      >
        {modeLabel(mode)}
        <ChevronDown aria-hidden width={11} height={11} strokeWidth={2.6} />
      </button>
      {open && (
        <div role="menu" aria-label={tr('ui.sidebarChats.listChatsBy')} onKeyDown={onMenuKey}
          className="absolute right-0 top-full z-30 mt-1.5 flex w-44 flex-col rounded-[10px] border border-line bg-panel p-1 shadow-[0_12px_32px_rgba(0,0,0,0.18)]">
          {MODES.map((m, i) => (
            <button
              key={m}
              ref={(el) => { items.current[i] = el; }}
              type="button"
              role="menuitemradio"
              aria-checked={mode === m}
              tabIndex={-1}
              onClick={() => { onPick(m); close(true); }}
              className={cn('flex min-h-11 items-center gap-2 rounded-[7px] px-2.5 text-left text-[13px] text-fg hover:bg-panel-2 focus:bg-panel-2 focus:outline-none md:min-h-8', mode === m && 'font-semibold')}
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
  /** The sidebar is the slim icon rail: show agent thumbnails with flyouts. */
  collapsed: boolean;
  /** Widen the sidebar again (from the rail). */
  onExpand: () => void;
  /** Called after choosing a chat (closes the phone drawer). */
  onNavigate?: () => void;
}

/** How long after a failed read of the agents or teams their unknown chats are looked up again. */
const STRANGER_RETRY_MS = 15_000;

/**
 * Every chat, with any agent or team, in the app sidebar. Recent lists them
 * newest first; By agent puts them under their agent or team. Collapsed, it
 * is a rail of agent thumbnails that open a flyout of that agent's chats.
 */
export default function SidebarChats({ collapsed, onExpand, onNavigate }: SidebarChatsProps) {
  const navigate = useNavigate();
  const notifications = useOptionalNotifications();
  const { activeChatId, runningIds } = useChatNav();
  const { data: chatsData, refetch, setData: setChatsData } = useResource<SidebarChat[]>('/sessions/chats');
  const { data: agentsData, error: agentsError, refetch: refetchAgents } = useResource<Named[]>('/agents', LIGHT);
  const { data: teamsData, error: teamsError, refetch: refetchTeams } = useResource<Named[]>('/teams');
  // Only asked for when some chat is in a project, to name it on the row.
  const anyInProject = (chatsData ?? []).some((c) => c.project_id);
  const { data: projectsData } = useResource<{ projects?: Named[] }>(anyInProject ? '/projects' : null);
  const projectName = (id?: string | null) => (id ? (projectsData?.projects ?? []).find((p) => p.id === id)?.name : undefined);
  const [mode, setMode] = useState<ChatListMode>(loadChatListMode);
  const [closed, setClosed] = useState<Set<string>>(loadClosedSections);
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [showAll, setShowAll] = useState(false);
  const [renaming, setRenaming] = useState<{ id: string; title: string } | null>(null);
  const [snoozedOpen, setSnoozedOpen] = useState(false);
  const [settledOpen, setSettledOpen] = useState(false);
  const [archivedOpen, setArchivedOpen] = useState(false);
  const [snoozing, setSnoozing] = useState<SidebarChat | null>(null);
  const [sharing, setSharing] = useState<{ id: string; title: string } | null>(null);
  const [moving, setMoving] = useState<{ id: string; title: string; project: string | null } | null>(null);
  const [nowMs, setNowMs] = useState(() => Date.now());
  // Chats other people shared with me (sessions/sharing.py).
  const location = useLocation();
  const { data: sharedData, refetch: refetchShared } = useResource<SharedChatRow[]>('/shared-chats');
  usePolling(() => { if (!document.hidden) void refetchShared({ silent: true }); }, 30_000, true);
  const shared = sharedData || [];

  // Agents and teams too: one made since the sidebar mounted owns new chats.
  const reread = useCallback(() => {
    void refetch({ silent: true });
    void refetchAgents({ silent: true });
    void refetchTeams({ silent: true });
  }, [refetch, refetchAgents, refetchTeams]);
  useEffect(() => {
    window.addEventListener(CHATS_STALE, reread);
    return () => window.removeEventListener(CHATS_STALE, reread);
  }, [reread]);

  const agentById = useMemo(() => new Map((agentsData || []).filter((a) => a.id).map((a) => [a.id, a])), [agentsData]);
  const teamById = useMemo(() => new Map((teamsData || []).filter((t) => t.id).map((t) => [t.id, t])), [teamsData]);
  const running = useMemo(() => new Set(runningIds), [runningIds]);
  const isRunning = useCallback((c: SidebarChat) => !!c.running || running.has(c.id), [running]);

  const chats = useMemo(() => {
    const rows = (chatsData || []).filter((c) =>
      c.kind === 'team' ? !!c.team_id && teamById.has(c.team_id) : !!c.agent_id && agentById.has(c.agent_id),
    );
    return rows.sort((a, b) =>
      Number(!!b.pinned) - Number(!!a.pinned)
      || String(b.updated_at || '').localeCompare(String(a.updated_at || '')));
  }, [chatsData, agentById, teamById]);

  // Keep the list fresh while anything is running somewhere. Only the chats:
  // the agents list can be most of a megabyte, and reading it again every
  // four seconds of a long run was most of what the app asked the server for.
  const anyRunning = chats.some(isRunning);
  useEffect(() => {
    if (!anyRunning) return;
    const timer = window.setInterval(() => { void refetch({ silent: true }); }, 4_000);
    return () => window.clearInterval(timer);
  }, [anyRunning, refetch]);

  // A chat with an agent or team this sidebar hasn't heard of (made since it
  // last read them): read them again, once per stranger. Strangers are kept
  // as "agent:<id>" / "team:<id>", so an agent and a team that share an id
  // are not mistaken for each other.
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
  // A re-read that failed (the server restarting, a dropped connection) must
  // not hide those chats for good: a while later the strangers of that kind
  // are forgotten and read again, for as long as reading keeps failing.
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

  // Chats made somewhere else (an agent starting a chat with another agent,
  // a chat app, another tab) show up without a reload: a cheap token changes
  // whenever the list does, and only then is the list re-read.
  const versionRef = useRef<string | null>(null);
  const checkVersion = useCallback(async () => {
    if (typeof document !== 'undefined' && document.hidden) return;
    try {
      const { data } = await api.get<{ version?: string }>('/sessions/chats/version');
      const next = data?.version;
      if (!next) return;
      const previous = versionRef.current;
      if (previous === next) return;
      if (previous !== null) {
        // Take the new token only once the list is fresh, so a failed
        // re-read is tried again on the next tick.
        void refetchAgents({ silent: true });
        void refetchTeams({ silent: true });
        const fresh = await api.get<SidebarChat[]>('/sessions/chats');
        setChatsData(fresh.data ?? []);
      }
      versionRef.current = next;
    } catch {
      /* signed out or engine restarting: try again on the next tick */
    }
  }, [refetchAgents, refetchTeams, setChatsData]);
  useEffect(() => { void checkVersion(); }, [checkVersion]);
  usePolling(checkVersion, VERSION_POLL_MS, true);

  // Automatically resurface snoozed threads when their wake-up time passes,
  // without requiring a reload or backend cron job.
  const nextWakeMs = useMemo(() => nextSnoozeWakeMs(chats, nowMs), [chats, nowMs]);
  useEffect(() => {
    if (nextWakeMs === null) return;
    const delay = Math.min(Math.max(100, nextWakeMs - Date.now() + 50), 2_147_483_647);
    const timer = window.setTimeout(() => setNowMs(Date.now()), delay);
    const onVisible = () => { if (!document.hidden) setNowMs(Date.now()); };
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [nextWakeMs]);

  const grouped = useMemo(() => groupChats(chats, { nowMs }), [chats, nowMs]);
  const byDevice = useMemo(() => groupChatsByDevice(chats, { nowMs }), [chats, nowMs]);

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

  const pickMode = (next: ChatListMode) => {
    setMode(next);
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
  // Both say so with chatsEdited (lib/threadDone.ts); marking done shows the Undo toast.
  const settleChat = async (c: SidebarChat) => {
    await markThreadDone(c);
    reread();
  };
  const reopenChat = async (c: SidebarChat) => {
    await reopenThread(c);
    reread();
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
  // Ask the chat's agent to write up how it did the job as a reusable skill.
  // The draft waits in the Inbox; nothing changes until it's approved.
  const saveAsSkill = async (c: SidebarChat) => {
    notifications?.push({ event: 'agent_alert', title: tr('ui.sidebarChats.writingASkillFromThis'), body: c.title });
    try {
      await api.post('/skill-drafts', { session_id: c.id });
      void notifications?.refreshInbox();
    } catch (err) {
      notifications?.push({ event: 'agent_alert', title: tr('ui.sidebarChats.couldnTWriteASkill'), body: errorMessage(err, tr('ui.sidebarChats.tryAgainInAMoment')) });
    }
  };

  // ── Collapsed: the agent rail (wide screens only; the phone drawer keeps the list) ──
  let rail: JSX.Element | null = null;
  if (collapsed) {
    const railChat = (c: SidebarChat): RailChat => ({
      id: c.id,
      title: c.title,
      when: fmtRelative(c.updated_at),
      running: isRunning(c),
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
    })) : grouped.groups.map((g) => {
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
    });
    rail = (
      <div className="hidden min-h-0 flex-1 md:flex">
        <ChatRail
          bare
          groups={groups}
          pinned={grouped.pinned.map(railChat)}
          snoozedCount={grouped.snoozed.length}
          settledCount={grouped.settled.length}
          archivedCount={grouped.archived.length}
          onExpand={(key) => {
            if (key === ARCHIVED_KEY) setArchivedOpen(true);
            else if (key === SNOOZED_KEY) setSnoozedOpen(true);
            else if (key === SETTLED_KEY) setSettledOpen(true);
            else if (key?.startsWith('device:') || (key && mode === 'device')) pickMode('device');
            else if (key) pickMode('agent');
            onExpand();
          }}
          onNew={() => navigate(newChatHref(undefined, { popout }))}
          onNewWith={(g) => { if (g.kind !== 'device') startWith({ kind: g.kind, id: g.id }); }}
          onOpenChat={(id) => {
            const chat = chats.find((c) => c.id === id);
            if (chat) open(chat);
          }}
        />
      </div>
    );
  }

  // ── Full list ──
  const row = (c: SidebarChat, opts: { badge: boolean; indent?: boolean; showWakeTime?: boolean; hideDevice?: boolean }) => {
    const who = nameOf(c);
    const selected = c.id === activeChatId;
    const busy = isRunning(c);
    const snoozed = !c.archived && !c.settled && isSnoozedChat(c, nowMs);
    if (renaming?.id === c.id) {
      return (
        <li key={c.id}>
          <form className={cn('flex items-center py-0.5', opts.indent ? 'pl-8' : 'pl-1')} onSubmit={(e) => { e.preventDefault(); saveRename(); }}>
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
    // One-click ✓ (or Reopen) beside the menu, on hover or focus (wide screens).
    const quick = c.settled
      ? { label: tr('ui.sidebarChats.reopenTitle', { title: c.title }), onSelect: () => void reopenChat(c) }
      : !c.archived
        ? { label: tr('ui.sidebarChats.markTitleAsDone', { title: c.title }), onSelect: () => void settleChat(c) }
        : null;
    const wakeLabel = opts.showWakeTime && c.snoozed_until ? formatSnoozeUntil(c.snoozed_until, nowMs, dateLocale()) : '';
    const project = !wakeLabel ? projectName(c.project_id) : undefined;
    // Only a chat that ran somewhere other than this server gets a device chip.
    const device = !opts.hideDevice ? chatDevice(c) : null;
    const deviceName = device && device.kind !== 'server' ? deviceLabel(device) : '';
    const deviceTip = deviceName ? tr('ui.chatDevices.ranOnName', { name: deviceNameWithOs(deviceName, device?.platform) }) : '';
    // Next to a project or snooze chip it shrinks to its icon, so the title keeps its room.
    const compactDevice = !!(wakeLabel || project);
    return (
      <li key={c.id} className="group relative" data-chat-row={c.id}>
        <button
          type="button"
          onClick={() => open(c)}
          aria-current={selected ? 'page' : undefined}
          title={c.started_by ? tr('ui.sidebarChats.titleStartedByAgentName', { title: c.title, agent_name: c.started_by.agent_name || 'an agent' }) : c.title}
          className={cn(
            'flex min-h-11 w-full items-center gap-2.5 rounded-lg pr-9 text-left text-[13.5px] transition-colors md:min-h-[34px]',
            quick && 'md:group-focus-within:pr-[3.75rem] md:group-hover:pr-[3.75rem]',
            opts.indent ? 'pl-9' : 'pl-2.5',
            selected ? 'bg-panel-2 font-medium text-fg' : 'text-fg/90 hover:bg-panel-2',
          )}
        >
          {opts.badge && <AgentBadge name={who} team={c.kind === 'team'} avatar={avatarOf(c)} size="sm" />}
          {opts.badge && <span className="sr-only">{who}: </span>}
          <span className="min-w-0 flex-1 truncate">{c.title}</span>
          {wakeLabel && (
            <span
              title={tr('ui.sidebarChats.snoozedUntilWhen', { when: wakeLabel })}
              className="inline-flex flex-none items-center gap-1 rounded border border-line px-1.5 text-[11px] text-fg-dim"
            >
              <Clock aria-hidden className="h-2.5 w-2.5 flex-none" />
              <span>{wakeLabel}</span>
            </span>
          )}
          {project && (
            <span title={tr('ui.sidebarChats.inProject', { name: project })}
              className="max-w-[35%] flex-none truncate rounded border border-line px-1.5 text-[11px] text-fg-dim">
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
                'inline-flex flex-none items-center rounded border border-line text-[11px] leading-[17px] text-fg-dim',
                compactDevice ? 'h-[19px] w-[19px] justify-center' : 'min-w-0 max-w-[40%] gap-1 px-1.5',
              )}
            >
              <DeviceIcon kind={device.kind} form={device.form} size={11} />
              {!compactDevice && <span aria-hidden className="truncate">{deviceName}</span>}
            </span>
          )}
          {c.pinned && !snoozed && !c.settled && !c.archived && <PinIcon aria-label={tr('ui.sidebarChats.pinned')} className="h-3 w-3 flex-none text-fg-dim" strokeWidth={2} />}
          {busy && <span aria-label={tr('ui.sidebarChats.working')} title={tr('ui.sidebarChats.working_3b4d')} data-testid={`running-${c.id}`} className="h-1.5 w-1.5 flex-none animate-pulse rounded-full bg-accent" />}
        </button>
        <div className={cn('absolute inset-y-0 right-0 flex items-center transition-opacity', selected ? 'opacity-100' : 'md:opacity-0 md:focus-within:opacity-100 md:group-hover:opacity-100')}>
          {quick && (
            <button
              type="button"
              disabled={busy}
              onClick={quick.onSelect}
              aria-label={quick.label}
              title={quick.label}
              data-testid={`row-done-${c.id}`}
              className="mr-0.5 hidden h-6 w-6 place-items-center rounded-md border border-line bg-panel text-fg transition-opacity hover:bg-panel-2 disabled:cursor-not-allowed disabled:opacity-40 md:grid md:opacity-0 md:focus-visible:opacity-100 md:group-focus-within:opacity-100 md:group-hover:opacity-100"
            >
              {c.settled
                ? <RotateCcw aria-hidden className="h-3 w-3" strokeWidth={2.4} />
                : <Check aria-hidden className="h-3 w-3" strokeWidth={2.6} />}
            </button>
          )}
          <ChatRowMenu compact label={tr('ui.sidebarChats.moreActionsForTitle', { title: c.title })} actions={actions} />
        </div>
      </li>
    );
  };

  const shownActive = showAll ? grouped.active : grouped.active.slice(0, RECENT_PREVIEW);

  return (
    <>
    {rail}
    <div className={cn('flex min-h-0 flex-1 flex-col', collapsed && 'md:hidden')}>
      <div className="flex flex-none items-center justify-between gap-2 px-2.5 pb-1.5 pt-2.5">
        <span className="text-[11px] font-semibold uppercase tracking-[0.08em] text-fg-dim">{tr('ui.sidebarChats.chats')}</span>
        <ChatListModeMenu mode={mode} onPick={pickMode} />
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-0.5 pb-2 [scrollbar-width:thin]">
        {chats.length === 0 ? (
          <p className="px-2.5 py-2 text-[12.5px] text-fg-dim">{chatsData ? tr('ui.sidebarChats.noChatsYet') : tr('ui.sidebarChats.loading')}</p>
        ) : mode === 'recent' ? (
          <div className="flex flex-col gap-2">
            {grouped.pinned.length > 0 && (
              <section aria-label={tr('ui.sidebarChats.pinnedChats')}>
                <div className="px-2.5 pb-0.5 pt-1 text-[10.5px] font-semibold uppercase tracking-[0.08em] text-fg-dim">
                  {tr('ui.sidebarChats.pinned')}
                </div>
                <ul aria-label={tr('ui.sidebarChats.pinnedChats')} className="flex flex-col gap-px">
                  {grouped.pinned.map((c) => row(c, { badge: true }))}
                </ul>
              </section>
            )}
            {grouped.active.length > 0 && (
              <section aria-label={tr('ui.sidebarChats.activeChats')}>
                {(grouped.pinned.length > 0 || grouped.snoozed.length > 0 || grouped.settled.length > 0) && (
                  <div className="px-2.5 pb-0.5 pt-1 text-[10.5px] font-semibold uppercase tracking-[0.08em] text-fg-dim">
                    {tr('ui.sidebarChats.active')}
                  </div>
                )}
                <ul aria-label={tr('ui.sidebarChats.activeChats')} className="flex flex-col gap-px">
                  {shownActive.map((c) => row(c, { badge: true }))}
                  {grouped.active.length > shownActive.length && (
                    <li>
                      <button type="button" onClick={() => setShowAll(true)} className="min-h-9 w-full rounded-lg px-2.5 text-left text-[12.5px] text-fg-dim hover:bg-panel-2 hover:text-fg">
                        {tr('ui.sidebarChats.showValueMore', { value: grouped.active.length - shownActive.length })}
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
                <div className="px-2.5 pb-0.5 pt-1 text-[10.5px] font-semibold uppercase tracking-[0.08em] text-fg-dim">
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
                    className="flex min-h-11 w-full min-w-0 items-center gap-2 rounded-lg pl-1.5 pr-2.5 text-left hover:bg-panel-2 md:min-h-[34px]"
                  >
                    <svg aria-hidden width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round" className={cn('flex-none text-fg-dim transition-transform', !isOpen && '-rotate-90')}><path d="m6 9 6 6 6-6" /></svg>
                    <span aria-hidden title={deviceNameWithOs(g.name, g.platform)} className={cn('grid h-[18px] w-[18px] flex-none place-items-center rounded border border-line bg-panel-2 text-fg', g.kind === 'older' && 'border-dashed text-fg-dim')}>
                      <DeviceIcon kind={g.kind} form={g.form} size={12} />
                    </span>
                    <span className={cn('min-w-0 flex-1 truncate text-[13.5px] font-semibold', g.kind === 'older' && 'font-medium text-fg-dim')}>{g.name}</span>
                    {busyHere && <span aria-label={tr('ui.sidebarChats.working')} className="h-1.5 w-1.5 flex-none animate-pulse rounded-full bg-accent" />}
                    <span className="flex-none text-[11.5px] text-fg-dim">{g.chats.length}</span>
                  </button>
                  {isOpen && (
                    <ul id={sectionId} className="flex flex-col gap-px">
                      {shown.map((c) => row(c, { badge: true, indent: true, hideDevice: true }))}
                      {g.chats.length > shown.length && (
                        <li>
                          <button
                            type="button"
                            onClick={() => setExpanded((prev) => new Set(prev).add(g.key))}
                            className="min-h-9 w-full rounded-lg pl-9 text-left text-[12.5px] text-fg-dim hover:bg-panel-2 hover:text-fg"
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
                <div className="px-2.5 pb-0.5 pt-1 text-[10.5px] font-semibold uppercase tracking-[0.08em] text-fg-dim">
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
                  <div className="group/sec flex items-center rounded-lg hover:bg-panel-2">
                    <button
                      type="button"
                      aria-expanded={isOpen}
                      aria-controls={sectionId}
                      onClick={() => toggleSection(g.key)}
                      className="flex min-h-11 min-w-0 flex-1 items-center gap-2 pl-1.5 text-left md:min-h-[34px]"
                    >
                      <svg aria-hidden width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round" className={cn('flex-none text-fg-dim transition-transform', !isOpen && '-rotate-90')}><path d="m6 9 6 6 6-6" /></svg>
                      <AgentBadge name={name} team={g.kind === 'team'} avatar={g.kind === 'team' ? undefined : named?.avatar} size="sm" />
                      <span className="min-w-0 flex-1 truncate text-[13.5px] font-semibold">{name}</span>
                      {busyHere && <span aria-label={tr('ui.sidebarChats.working')} className="h-1.5 w-1.5 flex-none animate-pulse rounded-full bg-accent" />}
                      <span className="flex-none text-[11.5px] text-fg-dim">{g.chats.length}</span>
                    </button>
                    <button
                      type="button"
                      onClick={() => startWith({ kind: g.kind, id: g.id })}
                      aria-label={tr('ui.sidebarChats.newChatWithName', { name })}
                      title={tr('ui.sidebarChats.newChatWithName', { name })}
                      className="mx-1 grid h-11 w-11 flex-none place-items-center rounded-md text-fg-dim hover:text-fg md:h-6 md:w-6 md:opacity-0 md:focus:opacity-100 md:group-hover/sec:opacity-100"
                    >
                      <svg aria-hidden width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round"><path d="M12 5v14M5 12h14" /></svg>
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
                            className="min-h-9 w-full rounded-lg pl-9 text-left text-[12.5px] text-fg-dim hover:bg-panel-2 hover:text-fg"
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
        {shared.length > 0 && (
          <section aria-label={tr('ui.sidebarChats.sharedWithYou')} className="mt-2">
            <div className="px-2.5 pb-1 pt-1 text-[11px] font-semibold uppercase tracking-[0.08em] text-fg-dim">{tr('ui.sidebarChats.sharedWithYou')}</div>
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
                        'flex min-h-11 w-full items-center gap-2.5 rounded-lg pl-2.5 pr-2 text-left text-[13.5px] transition-colors md:min-h-[34px]',
                        selected ? 'bg-panel-2 font-medium text-fg' : 'text-fg/90 hover:bg-panel-2',
                      )}
                    >
                      <AgentBadge name={c.agent.name} avatar={c.agent.avatar} size="sm" />
                      <span className="min-w-0 flex-1 truncate">{c.title}</span>
                      <span className="flex-none truncate text-[11.5px] text-fg-dim">{c.owner}</span>
                      {c.running && <span aria-label={tr('ui.sidebarChats.working')} className="h-1.5 w-1.5 flex-none animate-pulse rounded-full bg-accent" />}
                    </button>
                  </li>
                );
              })}
            </ul>
          </section>
        )}
        {grouped.snoozed.length > 0 && (
          <div className="mt-2">
            <button
              type="button"
              aria-expanded={snoozedOpen}
              onClick={() => setSnoozedOpen((v) => !v)}
              className="flex min-h-9 w-full items-center gap-2 rounded-lg px-2.5 text-left text-[12.5px] text-fg-dim hover:bg-panel-2 hover:text-fg"
            >
              <svg aria-hidden width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round" className={cn('flex-none transition-transform', !snoozedOpen && '-rotate-90')}><path d="m6 9 6 6 6-6" /></svg>
              <Clock aria-hidden className="h-3.5 w-3.5 flex-none" />
              <span>{tr('ui.sidebarChats.snoozedLength', { length: grouped.snoozed.length })}</span>
            </button>
            {snoozedOpen && (
              <ul aria-label={tr('ui.sidebarChats.snoozedChats')} className="flex flex-col gap-px">
                {grouped.snoozed.map((c) => row(c, { badge: true, showWakeTime: true }))}
              </ul>
            )}
          </div>
        )}
        {grouped.settled.length > 0 && (
          <div className="mt-2">
            <button
              type="button"
              aria-expanded={settledOpen}
              onClick={() => setSettledOpen((v) => !v)}
              className="flex min-h-9 w-full items-center gap-2 rounded-lg px-2.5 text-left text-[12.5px] text-fg-dim hover:bg-panel-2 hover:text-fg"
            >
              <svg aria-hidden width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round" className={cn('flex-none transition-transform', !settledOpen && '-rotate-90')}><path d="m6 9 6 6 6-6" /></svg>
              <Check aria-hidden className="h-3.5 w-3.5 flex-none" />
              <span>{tr('ui.sidebarChats.settledLength', { length: grouped.settled.length })}</span>
            </button>
            {settledOpen && (
              <ul aria-label={tr('ui.sidebarChats.settledChats')} className="flex flex-col gap-px">
                {grouped.settled.map((c) => row(c, { badge: true }))}
              </ul>
            )}
          </div>
        )}
        {grouped.archived.length > 0 && (
          <div className="mt-2">
            <button
              type="button"
              aria-expanded={archivedOpen}
              onClick={() => setArchivedOpen((v) => !v)}
              className="flex min-h-9 w-full items-center gap-2 rounded-lg px-2.5 text-left text-[12.5px] text-fg-dim hover:bg-panel-2 hover:text-fg"
            >
              <svg aria-hidden width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round" className={cn('flex-none transition-transform', !archivedOpen && '-rotate-90')}><path d="m6 9 6 6 6-6" /></svg>
              {tr('ui.sidebarChats.archivedLength', { length: grouped.archived.length })}
            </button>
            {archivedOpen && (
              <ul aria-label={tr('ui.sidebarChats.archivedChats')} className="flex flex-col gap-px">
                {grouped.archived.map((c) => row(c, { badge: true }))}
              </ul>
            )}
          </div>
        )}
      </div>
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
