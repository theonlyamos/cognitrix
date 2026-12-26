import { useCallback, useEffect, useMemo, useRef, useState, type KeyboardEvent } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { api } from '@/lib/api';
import { LIGHT } from '@/lib/sharedGet';
import { cn } from '@/lib/utils';
import { chatHref, isPopoutSearch, newChatHref, withPopout } from '@/lib/chatNav';
import {
  saveChatAutoSend,
  saveChatDraft,
  saveChatPendingActiveView,
} from '@/lib/chatDraft';
import { modelName, statusLabel } from '@/lib/plain';
import { tr } from '@/lib/i18n';
import { useShellMode } from '@/lib/uiMode';
import type { StageTarget } from '@/lib/stage';
import { useOptionalStage } from '@/context/StageContext';
import {
  stageTargetToQueryParams,
  useOptionalActiveView,
} from '@/context/ActiveViewContext';

// i18n-ignore
const CONTEXT_PREFIX = 'Context:';
// i18n-ignore
const REMOVE_CONTEXT_LABEL = 'Remove screen context';
// i18n-ignore
const OPEN_FULL_PAGE_LABEL = 'Open full page';
// i18n-ignore
const SEARCHING_MESSAGES_TEXT = 'Searching messages…';
// i18n-ignore
const HINT_OPEN_IN_STAGE = '↵ Open in Stage';
// i18n-ignore
const HINT_FULL_PAGE = 'Alt+↵ Full page';
// i18n-ignore
const HINT_ASK_ASSISTANT = '⇧↵ Ask Assistant';
// i18n-ignore
const HINT_ESC_CLOSE = 'Esc Close';
// i18n-ignore
const SWARMS_LABEL = 'Swarms';
// i18n-ignore
const SWARMS_HINT = 'Parallel helper teams and live runs';
// i18n-ignore
const askAssistantLabel = (q: string) => `⚡ Ask Assistant: "${q}"`;

interface AgentLite {
  id: string;
  name: string;
  llm?: { provider?: string; model?: string };
}

interface TaskLite {
  id: string;
  title: string;
  status?: string;
}

interface TeamLite {
  id: string;
  name: string;
}

interface ChatLite {
  id: string;
  title: string;
  kind?: 'agent' | 'team';
  team_id?: string | null;
  archived?: boolean;
}

/** A chat found by words in its messages. */
interface ChatHit {
  id: string;
  title: string;
  snippet?: string;
}

interface Item {
  id: string;
  group: 'Actions' | 'Chats' | 'Agents' | 'Tasks' | 'Teams' | 'Projects' | 'Library' | 'Memory' | 'Settings';
  label: string;
  hint?: string;
  shortcut?: string;
  keywords?: string;
  stageTarget?: StageTarget;
  fullRoute?: string;
  run: () => void;
}

const GROUP_WORDS: Record<Item['group'], { label: string }> = {
  Actions: { get label() { return tr('ui.commandPalette.actions'); } }, Chats: { get label() { return tr('ui.commandPalette.chats'); } }, Agents: { get label() { return tr('ui.commandPalette.agents'); } }, Tasks: { get label() { return tr('ui.commandPalette.tasks'); } }, Teams: { get label() { return tr('ui.commandPalette.teams'); } },
  Projects: { get label() { return tr('ui.commandPalette.projects'); } }, Library: { get label() { return tr('ui.commandPalette.library'); } }, Memory: { get label() { return tr('ui.commandPalette.memory'); } }, Settings: { get label() { return tr('ui.commandPalette.settings'); } },
};

interface Named { id: string; name: string; description?: string }
interface PageLite { id: string; title: string }
interface MemoryLite { id: string; content: string }

/** Ctrl K: one search over everything: chats, agents, tasks, teams, projects, the library, memories and settings. */
export default function CommandPalette({ open, onClose }: { open: boolean; onClose: () => void }) {
  const navigate = useNavigate();
  const { pathname, search } = useLocation();
  const popout = isPopoutSearch(search);
  const shellMode = useShellMode();
  const stage = useOptionalStage();
  const activeView = useOptionalActiveView();
  const stageFirst = shellMode === 'stage' && !popout;
  const hasTeamParam = Boolean(new URLSearchParams(search).get('team'));
  const onAgentHome = pathname === '/home' && !hasTeamParam;
  const canOpenStageInPlace = pathname === '/home' && Boolean(stage);

  const [query, setQuery] = useState('');
  const [active, setActive] = useState(0);
  const [contextDetached, setContextDetached] = useState(false);
  const [searching, setSearching] = useState(false);
  const [agents, setAgents] = useState<AgentLite[]>([]);
  const [tasks, setTasks] = useState<TaskLite[]>([]);
  const [teams, setTeams] = useState<TeamLite[]>([]);
  const [chats, setChats] = useState<ChatLite[]>([]);
  const [projects, setProjects] = useState<Named[]>([]);
  const [pages, setPages] = useState<PageLite[]>([]);
  const [apps, setApps] = useState<PageLite[]>([]);
  const [collections, setCollections] = useState<Named[]>([]);
  const [memories, setMemories] = useState<MemoryLite[]>([]);
  const [hits, setHits] = useState<ChatHit[]>([]);
  const inputRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    setQuery('');
    setActive(0);
    setContextDetached(false);
    setSearching(false);
    inputRef.current?.focus();
    const raf = requestAnimationFrame(() => inputRef.current?.focus());
    // Fresh lists each time it opens; failures just leave a group empty.
    api.get<AgentLite[]>('/agents', { params: LIGHT }).then((r) => setAgents(r.data ?? [])).catch(() => {});
    api.get<TaskLite[]>('/tasks').then((r) => setTasks(r.data ?? [])).catch(() => {});
    api.get<TeamLite[]>('/teams').then((r) => setTeams(r.data ?? [])).catch(() => {});
    api.get<ChatLite[]>('/sessions/chats').then((r) => setChats(r.data ?? [])).catch(() => {});
    api.get<{ projects: Named[] }>('/projects').then((r) => setProjects(r.data?.projects ?? [])).catch(() => {});
    api.get<{ pages: PageLite[] }>('/artifact-pages').then((r) => setPages(r.data?.pages ?? [])).catch(() => {});
    api.get<{ apps: PageLite[] }>('/hosted-apps').then((r) => setApps(r.data?.apps ?? [])).catch(() => {});
    api.get<Named[] | { collections: Named[] }>('/knowledge')
      .then((r) => setCollections(Array.isArray(r.data) ? r.data : r.data?.collections ?? []))
      .catch(() => {});
    api.get<{ memories: MemoryLite[] }>('/memories').then((r) => setMemories(r.data?.memories ?? [])).catch(() => {});
    return () => cancelAnimationFrame(raf);
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const onGlobalKeyDown = (e: globalThis.KeyboardEvent) => {
      if (e.key === 'Escape' && !e.defaultPrevented) {
        e.preventDefault();
        onClose();
      }
    };
    window.addEventListener('keydown', onGlobalKeyDown);
    return () => window.removeEventListener('keydown', onGlobalKeyDown);
  }, [open, onClose]);

  // Words in a chat's messages, not just its title (three letters or more).
  useEffect(() => {
    const words = query.trim();
    if (!open || words.length < 3) {
      setHits([]);
      setSearching(false);
      return;
    }
    let cancelled = false;
    setSearching(true);
    const timer = window.setTimeout(() => {
      api.get<ChatHit[]>('/sessions/search', { params: { q: words } })
        .then((r) => {
          if (!cancelled) {
            setHits(r.data ?? []);
            setSearching(false);
          }
        })
        .catch(() => {
          if (!cancelled) {
            setHits([]);
            setSearching(false);
          }
        });
    }, 250);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [open, query]);

  const askAssistant = useCallback(
    (rawQuery: string) => {
      const trimmed = rawQuery.trim();
      if (!trimmed) return;
      saveChatDraft(trimmed);
      saveChatAutoSend(true);
      saveChatPendingActiveView(contextDetached ? null : (activeView?.snapshot ?? null));
      onClose();
      if (stageFirst && !onAgentHome && activeView?.routeStageTarget && !contextDetached) {
        const qs = stageTargetToQueryParams(activeView.routeStageTarget);
        navigate(qs ? `/home?${qs}` : '/home');
        return;
      }
      if (onAgentHome) {
        window.dispatchEvent(new CustomEvent('cognitrix:chat-draft-ready'));
        return;
      }
      navigate(popout ? withPopout('/home', true) : '/home');
    },
    [activeView, contextDetached, navigate, onAgentHome, onClose, popout, stageFirst],
  );

  const openStageOrRoute = useCallback(
    (target: StageTarget, fullRoute: string, forceFull = false) => {
      if (!forceFull && stageFirst) {
        if (canOpenStageInPlace && stage) {
          stage.openStage(target, { source: 'user' });
          return;
        }
        const qs = stageTargetToQueryParams(target);
        if (qs) {
          navigate(`/home?${qs}`);
          return;
        }
      }
      navigate(popout ? withPopout(fullRoute, true) : fullRoute);
    },
    [canOpenStageInPlace, navigate, popout, stage, stageFirst],
  );

  const items = useMemo<Item[]>(() => {
    const go = (to: string) => () => navigate(to);
    const goStage = (target: StageTarget, fullRoute: string) => () => openStageOrRoute(target, fullRoute, false);

    const actions: Item[] = [
      { id: 'new-chat', group: 'Actions', label: tr('ui.commandPalette.newChat'), hint: tr('ui.commandPalette.talkToYourSelectedAgent'), shortcut: 'Ctrl N', run: go(newChatHref(undefined, { popout })) },
      { id: 'run-task', group: 'Actions', label: tr('ui.commandPalette.runTask'), hint: tr('ui.commandPalette.planAndExecuteWithAn'), run: go('/tasks/new') },
      { id: 'inbox', group: 'Actions', label: tr('ui.commandPalette.openInbox'), hint: tr('ui.commandPalette.approvalsQuestionsAndAgentAlerts'), stageTarget: { kind: 'inbox' }, fullRoute: '/inbox', run: goStage({ kind: 'inbox' }, '/inbox') },
      { id: 'scheduled', group: 'Actions', label: tr('ui.commandPalette.scheduledTasks'), hint: tr('ui.commandPalette.tasksThatRunOnTheir'), keywords: 'automations schedule recurring webhooks', stageTarget: { kind: 'task', filter: 'scheduled' }, fullRoute: '/tasks?show=scheduled', run: goStage({ kind: 'task', filter: 'scheduled' }, '/tasks?show=scheduled') },
      { id: 'swarms', group: 'Actions', label: SWARMS_LABEL, hint: SWARMS_HINT, keywords: 'swarms helpers workers parallel', stageTarget: { kind: 'swarm' }, fullRoute: '/swarms', run: goStage({ kind: 'swarm' }, '/swarms') },
      { id: 'new-agent', group: 'Actions', label: tr('ui.commandPalette.newAgent'), run: go('/agents/new') },
      { id: 'new-team', group: 'Actions', label: tr('ui.commandPalette.newTeam'), run: go('/teams/new') },
      { id: 'library', group: 'Actions', label: tr('ui.commandPalette.openTheLibrary'), hint: tr('ui.commandPalette.appsPagesImagesDocumentsAnd'), keywords: 'artifacts apps knowledge', stageTarget: { kind: 'hosted_app' }, fullRoute: '/apps', run: goStage({ kind: 'hosted_app' }, '/apps') },
    ];
    const settings: Item[] = [
      { id: 'settings', group: 'Settings', label: tr('ui.commandPalette.settings'), keywords: 'preferences', stageTarget: { kind: 'settings', section: 'account' }, fullRoute: '/settings', run: goStage({ kind: 'settings', section: 'account' }, '/settings') },
      { id: 'settings-account', group: 'Settings', label: tr('ui.commandPalette.accountAndDevices'), keywords: 'password sign out export profile signed in sessions', stageTarget: { kind: 'settings', section: 'account' }, fullRoute: '/settings/account', run: goStage({ kind: 'settings', section: 'account' }, '/settings/account') },
      { id: 'settings-appearance', group: 'Settings', label: tr('ui.commandPalette.appearance'), keywords: 'theme dark light language', stageTarget: { kind: 'settings', section: 'appearance' }, fullRoute: '/settings/appearance', run: goStage({ kind: 'settings', section: 'appearance' }, '/settings/appearance') },
      { id: 'settings-notifications', group: 'Settings', label: tr('ui.commandPalette.notifications'), keywords: 'alerts bell push', stageTarget: { kind: 'settings', section: 'notifications' }, fullRoute: '/settings/notifications', run: goStage({ kind: 'settings', section: 'notifications' }, '/settings/notifications') },
      { id: 'settings-models', group: 'Settings', label: tr('ui.commandPalette.modelsAndKeys'), keywords: 'provider api key openai anthropic gemini vertex bedrock amazon groq chatgpt', stageTarget: { kind: 'settings', section: 'models' }, fullRoute: '/settings/models', run: goStage({ kind: 'settings', section: 'models' }, '/settings/models') },
      { id: 'settings-usage', group: 'Settings', label: tr('ui.commandPalette.usageAndLimits'), keywords: 'cost spend tokens money helpers swarm', stageTarget: { kind: 'settings', section: 'usage' }, fullRoute: '/settings/usage', run: goStage({ kind: 'settings', section: 'usage' }, '/settings/usage') },
      { id: 'settings-assistant', group: 'Settings', label: tr('ui.commandPalette.assistant'), keywords: 'check in morning brief quiet hours proactive', stageTarget: { kind: 'settings', section: 'assistant' }, fullRoute: '/settings/assistant', run: goStage({ kind: 'settings', section: 'assistant' }, '/settings/assistant') },
      { id: 'settings-memory', group: 'Settings', label: tr('ui.commandPalette.memoryAndSkills'), keywords: 'remember forget tidy instructions', stageTarget: { kind: 'settings', section: 'memory' }, fullRoute: '/settings/memory', run: goStage({ kind: 'settings', section: 'memory' }, '/settings/memory') },
      { id: 'settings-voice', group: 'Settings', label: tr('ui.commandPalette.voice'), keywords: 'microphone dictation spoken replies', stageTarget: { kind: 'settings', section: 'voice' }, fullRoute: '/settings/voice', run: goStage({ kind: 'settings', section: 'voice' }, '/settings/voice') },
      { id: 'settings-connections', group: 'Settings', label: tr('ui.commandPalette.connections'), keywords: 'connected apps github gmail google mcp passwords telegram slack email', stageTarget: { kind: 'settings', section: 'apps' }, fullRoute: '/settings/apps', run: goStage({ kind: 'settings', section: 'apps' }, '/settings/apps') },
      { id: 'settings-computers', group: 'Settings', label: tr('ui.commandPalette.computers'), keywords: 'pc pair sandbox working folder', stageTarget: { kind: 'settings', section: 'computers' }, fullRoute: '/settings/computers', run: goStage({ kind: 'settings', section: 'computers' }, '/settings/computers') },
      { id: 'api-keys', group: 'Settings', label: tr('ui.commandPalette.developerKeys'), keywords: 'api tokens access scripts', run: go('/api-keys') },
    ];
    const agentItems: Item[] = agents.flatMap((a) => [
      {
        id: `agent-${a.id}`,
        group: 'Agents' as const,
        label: tr('ui.commandPalette.newChatWithName', { name: a.name }),
        hint: modelName(a.llm?.model),
        run: go(newChatHref({ kind: 'agent', id: a.id }, { popout })),
      },
      {
        id: `agent-detail-${a.id}`,
        group: 'Agents' as const,
        label: a.name,
        hint: modelName(a.llm?.model),
        stageTarget: { kind: 'agent', id: a.id, label: a.name },
        fullRoute: `/agents/${a.id}`,
        run: goStage({ kind: 'agent', id: a.id, label: a.name }, `/agents/${a.id}`),
      },
    ]);
    const taskItems: Item[] = tasks.map((t) => ({
      id: `task-${t.id}`,
      group: 'Tasks',
      label: t.title,
      hint: statusLabel(t.status),
      stageTarget: { kind: 'task', id: t.id, label: t.title },
      fullRoute: `/tasks/${t.id}`,
      run: goStage({ kind: 'task', id: t.id, label: t.title }, `/tasks/${t.id}`),
    }));
    const teamItems: Item[] = teams.flatMap((t) => [
      { id: `team-${t.id}`, group: 'Teams' as const, label: t.name, run: go(`/teams/${t.id}`) },
      { id: `team-chat-${t.id}`, group: 'Teams' as const, label: tr('ui.commandPalette.groupChatName', { name: t.name }), run: go(newChatHref({ kind: 'team', id: t.id }, { popout })) },
    ]);
    const projectItems: Item[] = projects.map((p) => ({
      id: `project-${p.id}`,
      group: 'Projects',
      label: p.name,
      hint: p.description,
      stageTarget: { kind: 'project', id: p.id, label: p.name },
      fullRoute: `/projects/${p.id}`,
      run: goStage({ kind: 'project', id: p.id, label: p.name }, `/projects/${p.id}`),
    }));
    const libraryItems: Item[] = [
      ...apps.map((a) => ({
        id: `app-${a.id}`,
        group: 'Library' as const,
        label: a.title,
        hint: tr('ui.commandPalette.app'),
        stageTarget: { kind: 'hosted_app' as const, id: a.id, label: a.title },
        fullRoute: `/apps/${a.id}`,
        run: goStage({ kind: 'hosted_app', id: a.id, label: a.title }, `/apps/${a.id}`),
      })),
      ...pages.map((a) => ({
        id: `page-${a.id}`,
        group: 'Library' as const,
        label: a.title,
        hint: tr('ui.commandPalette.page'),
        stageTarget: { kind: 'artifact' as const, id: a.id, label: a.title },
        fullRoute: `/artifacts/${a.id}`,
        run: goStage({ kind: 'artifact', id: a.id, label: a.title }, `/artifacts/${a.id}`),
      })),
      ...collections.map((c) => ({
        id: `knowledge-${c.id}`,
        group: 'Library' as const,
        label: c.name,
        hint: tr('ui.commandPalette.knowledge'),
        stageTarget: { kind: 'hosted_app' as const, tab: 'knowledge' as const, label: c.name },
        fullRoute: '/apps?tab=knowledge',
        run: goStage({ kind: 'hosted_app', tab: 'knowledge', label: c.name }, '/apps?tab=knowledge'),
      })),
    ];
    const memoryItems: Item[] = memories.map((m) => ({
      id: `memory-${m.id}`,
      group: 'Memory',
      label: m.content,
      stageTarget: { kind: 'settings', section: 'memory' },
      fullRoute: '/settings/memory',
      run: goStage({ kind: 'settings', section: 'memory' }, '/settings/memory'),
    }));
    const byId = new Map(chats.map((c) => [c.id, c]));
    const chatItems: Item[] = chats.filter((c) => !c.archived).map((c) => ({
      id: `chat-${c.id}`,
      group: 'Chats',
      label: c.title,
      run: go(chatHref(c, { popout })),
    }));
    const trimmed = query.trim();
    const q = trimmed.toLowerCase();
    if (!q) return [...actions, ...chatItems.slice(0, 5), ...agentItems.slice(0, 4), ...taskItems.slice(0, 5)];
    const askRow: Item = {
      id: 'ask-assistant',
      group: 'Actions',
      label: askAssistantLabel(trimmed),
      shortcut: '⇧↵',
      run: () => askAssistant(trimmed),
    };
    const matches = (item: Item) => `${item.label} ${item.hint ?? ''} ${item.keywords ?? ''}`.toLowerCase().includes(q);
    const titled = chats.filter((c) => c.title.toLowerCase().includes(q)).map((c) => ({
      id: `chat-${c.id}`, group: 'Chats' as const, label: c.title, run: go(chatHref(c, { popout })),
    }));
    const found = hits.filter((h) => !titled.some((t) => t.id === `chat-${h.id}`)).map((h) => ({
      id: `chat-${h.id}`, group: 'Chats' as const, label: h.title, hint: h.snippet, run: go(chatHref(byId.get(h.id) || h, { popout })),
    }));
    return [
      askRow,
      ...[
        ...actions.filter(matches),
        ...[...titled, ...found].slice(0, 8),
        ...[...agentItems, ...taskItems, ...teamItems, ...projectItems, ...libraryItems].filter(matches),
        ...memoryItems.filter(matches).slice(0, 4),
        ...settings.filter(matches),
      ].slice(0, 39),
    ];
  }, [agents, tasks, teams, chats, hits, projects, pages, apps, collections, memories, query, navigate, popout, askAssistant, openStageOrRoute]);

  useEffect(() => setActive(0), [query]);

  const safeActive = items.length > 0 ? Math.min(active, items.length - 1) : 0;

  useEffect(() => {
    listRef.current?.querySelector(`[data-index="${safeActive}"]`)?.scrollIntoView?.({ block: 'nearest' });
  }, [safeActive]);

  if (!open) return null;

  const choose = (item: Item | undefined, forceFull = false) => {
    if (!item) return;
    if (item.id === 'ask-assistant') {
      item.run();
      return;
    }
    onClose();
    if (item.stageTarget && item.fullRoute) {
      openStageOrRoute(item.stageTarget, item.fullRoute, forceFull);
      return;
    }
    item.run();
  };

  const onKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      setActive((i) => Math.min(items.length - 1, i + 1));
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      setActive((i) => Math.max(0, i - 1));
    } else if (e.key === 'Enter') {
      e.preventDefault();
      if (e.shiftKey && query.trim()) {
        askAssistant(query);
      } else {
        choose(items[safeActive], e.altKey);
      }
    } else if (e.key === 'Escape') {
      e.preventDefault();
      onClose();
    }
  };

  let lastGroup = '';

  return (
    <div className="fixed inset-0 z-[70] bg-[rgba(5,6,7,.55)]" onMouseDown={onClose}>
      <div
        role="dialog"
        aria-modal="true"
        aria-label={tr('ui.commandPalette.commandPalette')}
        onMouseDown={(e) => e.stopPropagation()}
        className="mx-auto mt-[12vh] w-[660px] max-w-[calc(100vw-24px)] overflow-hidden rounded-2xl border border-line bg-panel shadow-panel"
      >
        <div className="flex items-center gap-3 border-b border-line px-4 py-3.5">
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" className="text-fg-dim" aria-hidden="true"><circle cx="11" cy="11" r="7" /><path d="m20 20-3.5-3.5" /></svg>
          <input
            ref={inputRef}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={onKeyDown}
            placeholder={tr('ui.commandPalette.searchChatsAgentsTasksOr')}
            aria-label={tr('ui.commandPalette.searchChatsCommandsAgentsAnd')}
            aria-controls="palette-results"
            aria-activedescendant={items[safeActive] ? `palette-${items[safeActive].id}` : undefined}
            className="flex-1 border-0 bg-transparent text-[17px] text-fg outline-none placeholder:text-fg-dim"
          />
          <kbd className="rounded border border-line px-1.5 py-0.5 font-mono text-[10.5px] text-fg-dim">Esc</kbd>
        </div>
        {activeView?.summary && !contextDetached && (
          <div className="flex items-center gap-2 border-b border-line px-4 py-2">
            <span className="inline-flex items-center gap-1.5 rounded-full border border-accent-ink/35 bg-accent/15 px-2.5 py-0.5 text-[12px] font-medium text-accent-ink">
              <span aria-hidden="true">●</span>
              <span>{`${CONTEXT_PREFIX} ${activeView.summary}`}</span>
              <button
                type="button"
                aria-label={REMOVE_CONTEXT_LABEL}
                onClick={() => {
                  setContextDetached(true);
                  inputRef.current?.focus();
                }}
                className="ml-0.5 inline-flex h-4 w-4 items-center justify-center rounded-full text-accent-ink transition-colors hover:bg-accent/20"
              >
                ×
              </button>
            </span>
          </div>
        )}
        <div ref={listRef} id="palette-results" role="listbox" aria-label={tr('ui.commandPalette.results')} className="max-h-[52vh] overflow-y-auto p-2">
          {searching && (
            <div role="status" className="px-2.5 py-1.5 text-[12px] text-fg-dim">
              {SEARCHING_MESSAGES_TEXT}
            </div>
          )}
          {items.length === 0 && <p className="px-3 py-8 text-center text-[13px] text-fg-dim">{tr('ui.commandPalette.noMatches')}</p>}
          {items.map((item, index) => {
            const isAskRow = item.id === 'ask-assistant';
            const header = !isAskRow && item.group !== lastGroup ? item.group : null;
            if (!isAskRow) lastGroup = item.group;
            const canOpenFullPage = stageFirst && Boolean(item.stageTarget && item.fullRoute);
            return (
              <div key={item.id}>
                {header && (
                  <div className="px-2.5 pb-1 pt-3 text-[12px] font-medium text-fg-dim first:pt-1.5">{GROUP_WORDS[header].label}</div>
                )}
                <div
                  data-index={index}
                  onMouseMove={() => setActive(index)}
                  className={cn(
                    'flex items-center rounded-[10px]',
                    isAskRow && 'bg-accent/10',
                    index === safeActive && (isAskRow ? 'bg-accent/15' : 'bg-accent/10'),
                  )}
                >
                  <div
                    id={`palette-${item.id}`}
                    role="option"
                    aria-selected={index === safeActive}
                    onClick={() => choose(item, false)}
                    className={cn(
                      'flex min-w-0 flex-1 cursor-pointer items-center gap-3 rounded-[10px] px-2.5 py-2',
                      isAskRow && 'border-l-2 border-l-accent-ink',
                    )}
                  >
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-[14px] font-medium">{item.label}</span>
                      {item.hint && <span className="block truncate text-[12px] text-fg-dim">{item.hint}</span>}
                    </span>
                    {item.shortcut && <span className="font-mono text-[10.5px] text-fg-dim">{item.shortcut}</span>}
                  </div>
                  {canOpenFullPage && (
                    <button
                      type="button"
                      tabIndex={-1}
                      aria-label={OPEN_FULL_PAGE_LABEL}
                      title={OPEN_FULL_PAGE_LABEL}
                      onClick={(e) => {
                        e.stopPropagation();
                        choose(item, true);
                      }}
                      className="mr-2 inline-flex h-6 w-6 flex-none items-center justify-center rounded-md border border-transparent text-[12px] text-fg-dim transition-colors hover:border-line hover:bg-panel hover:text-fg"
                    >
                      ↗
                    </button>
                  )}
                </div>
              </div>
            );
          })}
        </div>
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 border-t border-line bg-panel-2/60 px-4 py-2.5 font-mono text-[11px] text-fg-dim">
          <span>{tr('ui.commandPalette.navigate')}</span>
          <span>{stageFirst ? HINT_OPEN_IN_STAGE : tr('ui.commandPalette.enterSelect')}</span>
          {stageFirst && <span>{HINT_FULL_PAGE}</span>}
          <span>{HINT_ASK_ASSISTANT}</span>
          <span className="flex-1" />
          <span>{HINT_ESC_CLOSE}</span>
        </div>
      </div>
    </div>
  );
}
