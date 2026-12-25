import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom';
import {
  Box as BoxIcon, Brain, Library as LibraryIcon, ChevronDown, ChevronLeft, ChevronRight, FileDiff, FolderGit2, GitPullRequest, Home as HomeIcon, ListChecks,
  MessageCircle, Monitor as PcIcon, Plus, Settings as SettingsIcon, Users,
} from 'lucide-react';
import { api, errorMessage } from '@/lib/api';
import { Button } from '@/lib/components/ui/button';
import { Input } from '@/lib/components/ui/input';
import { LoadingState, ErrorState } from '@/components/list-ui';
import { ChatRowMenu } from '@/components/ChatRowMenu';
import { ChangesPanel } from '@/components/changes/ChangesPanel';
import { AgentBadge } from '@/components/StartChat';
import WatchedPullRequests, { type PullRequestWatch } from '@/components/WatchedPullRequests';
import { ProjectFields, useProjectOptions, type FieldsSection } from '@/components/projects/ProjectForm';
import { StateTag } from '@/components/projects/ProjectBits';
import Artifacts from '@/pages/Artifacts';
import { timeAgo } from '@/lib/agentDraft';
import { chatHref } from '@/lib/chatNav';
import { useChatChanges } from '@/lib/fileChanges';
import { useLiveRefresh } from '@/lib/useLiveRefresh';
import { tr, trn } from '@/lib/i18n';
import {
  adoptUntouched, changedFields, computerLabel, deleteProject, getProject, listProjects, moveChatToProject, newProjectChatHref, projectChanges, projectSwatch, settingsOf,
  updateProject, waitingText, type Project, type ProjectChanges, type ProjectChat, type ProjectInput, type ProjectWaiting,
} from '@/lib/projects';
import { cn } from '@/lib/utils';
import { DockToStageButton } from '@/components/stage/DockToStageButton';

const TABS = ['overview', 'chats', 'library', 'changes', 'pulls', 'tasks', 'memory', 'settings'] as const;
type Tab = typeof TABS[number];
/** A tab's menu label (a switch, so a tab name from the URL never picks a property). */
function tabLabel(t: Tab): string {
  switch (t) {
    case 'chats': return tr('ui.projects.tabChats');
    case 'library': return tr('ui.projects.tabLibrary');
    case 'changes': return tr('ui.projects.tabChanges');
    case 'pulls': return tr('ui.projects.tabPullRequests');
    case 'tasks': return tr('ui.projects.tabTasks');
    case 'memory': return tr('ui.projects.tabMemory');
    case 'settings': return tr('ui.projects.tabSettings');
    default: return tr('ui.projects.tabOverview');
  }
}
/** The line under a tab's title, or '' for tabs that show the project's own description. */
function tabHint(t: Tab): string {
  switch (t) {
    case 'chats': return tr('ui.projects.chatsHint');
    case 'library': return tr('ui.projects.libraryHint');
    case 'changes': return tr('ui.projects.changesHint');
    case 'pulls': return tr('ui.projects.watchPrsHint');
    case 'tasks': return tr('ui.projects.tasksHint');
    case 'memory': return tr('ui.projects.memoryHint');
    default: return '';
  }
}
const TAB_ICON: Record<Tab, typeof HomeIcon> = {
  overview: HomeIcon, chats: MessageCircle, library: LibraryIcon, changes: FileDiff, pulls: GitPullRequest, tasks: ListChecks, memory: Brain, settings: SettingsIcon,
};

interface MemoryRow { id: string; content: string; updated: string; pending: boolean; by?: string; source?: string }
interface ProjectPulls { pull_requests: PullRequestWatch[]; watch_prs: boolean; github_connected: boolean }
type Options = ReturnType<typeof useProjectOptions>;


export interface ProjectDetailProps {
  embedded?: boolean;
  projectId?: string;
  initialTab?: string;
}

/** One project: its own menu on the left (or pills on a phone), an Overview of what needs you,
 *  and its chats, file changes, pull requests, tasks, memories and settings. */
export default function ProjectDetail({
  embedded = false,
  projectId: projectIdProp,
  initialTab,
}: ProjectDetailProps = {}) {
  const { projectId: routeProjectId = '' } = useParams();
  const projectId = projectIdProp ?? routeProjectId;
  // A fresh page per project: nothing loaded for, picked in or saved from one project
  // (memories, pull requests, the agent for new chats, a save still in flight) reaches another.
  return <ProjectPage key={projectId} projectId={projectId} embedded={embedded} initialTab={initialTab} />;
}

function ProjectPage({
  projectId,
  embedded = false,
  initialTab,
}: {
  projectId: string;
  embedded?: boolean;
  initialTab?: string;
}) {
  const { tab: rawTab } = useParams();
  const [localTab, setLocalTab] = useState<Tab>(() => TABS.find((t) => t === initialTab) ?? 'overview');
  const [localChangesChatId, setLocalChangesChatId] = useState<string | null>(null);

  useEffect(() => {
    if (!embedded || !initialTab) return;
    const found = TABS.find((t) => t === initialTab);
    if (found) setLocalTab(found);
  }, [embedded, initialTab]);

  const tab: Tab = embedded ? localTab : (TABS.find((t) => t === (initialTab ?? rawTab)) ?? 'overview');
  const navigate = useNavigate();
  const options = useProjectOptions();
  const [project, setProject] = useState<Project | null>(null);
  const [error, setError] = useState('');
  const [newAgent, setNewAgent] = useState('');
  const [changes, setChanges] = useState<ProjectChanges | null>(null);
  const [pulls, setPulls] = useState<ProjectPulls | null>(null);
  const [pullsError, setPullsError] = useState('');
  const [memories, setMemories] = useState<MemoryRow[] | null>(null);
  // Sources the Overview needs before it can say nothing waits on the person.
  const [changesError, setChangesError] = useState('');
  const [memoriesError, setMemoriesError] = useState('');

  const load = useCallback(async () => {
    setError('');
    try {
      setProject(await getProject(projectId));
    } catch (e) {
      setError(errorMessage(e));
    }
  }, [projectId]);
  useEffect(() => { void load(); }, [load]);

  const loadChanges = useCallback(async () => {
    try {
      setChanges(await projectChanges(projectId));
      setChangesError('');
    } catch (e) {
      setChangesError(errorMessage(e));
    }
  }, [projectId]);
  const loadPulls = useCallback(async () => {
    try {
      const { data } = await api.get<ProjectPulls>(`/projects/${projectId}/pull-requests`);
      setPulls({ ...(data ?? {}), watch_prs: data?.watch_prs ?? true, github_connected: data?.github_connected ?? true, pull_requests: data?.pull_requests ?? [] });
      setPullsError('');
    } catch (e) {
      setPullsError(errorMessage(e));
    }
  }, [projectId]);
  const loadMemories = useCallback(async () => {
    try {
      const { data } = await api.get<{ memories: MemoryRow[] }>(`/projects/${projectId}/memories`);
      setMemories(data?.memories ?? []);
      setMemoriesError('');
    } catch (e) {
      setMemoriesError(errorMessage(e));
    }
  }, [projectId]);
  useEffect(() => { void loadChanges(); void loadPulls(); void loadMemories(); }, [loadChanges, loadPulls, loadMemories]);
  // Chats start, finish and stop to ask while the page is open.
  useLiveRefresh(() => { void load(); void loadChanges(); void loadMemories(); });

  const agentOf = useMemo(() => new Map(options.agents.map((a) => [a.id, a])), [options.agents]);
  if (error && !project) return <ErrorState message={error} onRetry={() => void load()} />;
  if (!project) return <LoadingState label={tr('ui.projects.loading')} />;

  const chats = Array.isArray(project.chats) ? project.chats : [];
  const waiting = Array.isArray(project.waiting) ? project.waiting : [];
  const go = (t: Tab) => {
    if (embedded) {
      setLocalTab(t);
      return;
    }
    navigate(t === 'overview' ? `/projects/${project.id}` : `/projects/${project.id}/${t}`);
  };
  const goChanges = (sessionId: string) => {
    if (embedded) {
      setLocalChangesChatId(sessionId);
      setLocalTab('changes');
      return;
    }
    navigate(`/projects/${project.id}/changes?chat=${encodeURIComponent(sessionId)}`);
  };
  // Only an agent of this project starts its chats.
  const chatAgent = project.agents.includes(newAgent) ? newAgent : project.agents[0] ?? '';
  const startChat = () => navigate(newProjectChatHref(project, chatAgent || undefined));
  const counts: Partial<Record<Tab, number>> = {
    chats: chats.length,
    changes: changes?.pending ?? 0,
    pulls: pulls?.pull_requests.length ?? 0,
    tasks: project.tasks?.length ?? 0,
    memory: memories?.length ?? 0,
  };
  const chatActions = (tab === 'overview' || tab === 'chats') && !project.archived;

  return (
    <div className="flex h-full min-w-0 flex-1 overflow-hidden bg-bg text-fg">
      {!embedded && (
        <ProjectRail project={project} tab={tab} counts={counts} pendingChanges={changes?.pending ?? 0} chats={chats}
          agentOf={agentOf} options={options} onTab={go} />
      )}
      <div className="flex min-w-0 flex-1 flex-col overflow-hidden">
        {/* Phone (and embedded stage pane): project name and the sections as pills. */}
        <header className={cn(
          'app-page-header flex min-h-12 flex-none items-center gap-2 border-b border-line py-2',
          embedded ? 'px-4' : 'min-h-14 pl-16 pr-4 md:hidden',
        )}>
          {!embedded && (
            <Link to="/projects" aria-label={tr('ui.projects.projects')} className="grid h-9 w-9 flex-none place-items-center rounded-md text-fg-dim hover:bg-panel-2">
              <ChevronLeft className="h-4 w-4" />
            </Link>
          )}
          <h1 className="flex min-w-0 flex-1 items-center gap-2 text-[16px] font-semibold">
            <span className="h-2.5 w-2.5 flex-none rounded-full" style={{ background: projectSwatch(project) }} />
            <span className="truncate">{project.name}</span>
          </h1>
          {!project.archived && <Button size="sm" onClick={startChat}><Plus size={14} aria-hidden className="mr-1" />{tr('ui.projects.chat')}</Button>}
        </header>
        <nav role="tablist" aria-label={tr('ui.projects.sections')} className={cn(
          'flex flex-none gap-1.5 overflow-x-auto border-b border-line px-4 py-2',
          !embedded && 'py-2.5 md:hidden',
        )}>
          {TABS.map((t) => (
            <button key={t} role="tab" type="button" aria-selected={tab === t} onClick={() => go(t)}
              className={cn('min-h-9 flex-none whitespace-nowrap rounded-full border px-3 text-[12.5px]',
                embedded && 'md:min-h-7',
                tab === t ? 'border-fg bg-fg text-bg' : 'border-line bg-panel text-fg-dim')}>
              {tabLabel(t)}
              {(counts[t] ?? 0) > 0 && <span className="ml-1.5 font-mono text-[11px] opacity-70">{counts[t]}</span>}
            </button>
          ))}
        </nav>
        {/* Desktop: the section's title. */}
        {!embedded && (
        <header className="app-page-header hidden min-h-[62px] flex-none items-center gap-3 border-b border-line px-6 py-2.5 md:flex">
          <div className="min-w-0 flex-1">
            <h1 className="truncate text-[19px] font-semibold tracking-tight">
              <span className="sr-only">{project.name}: </span>{tabLabel(tab)}
            </h1>
            <p className="truncate font-mono text-[11px] text-fg-dim">
              {tab === 'overview' ? (project.description || project.instructions.split('\n')[0] || project.name) : tabHint(tab) || project.name}
            </p>
          </div>
          {tab === 'changes' && changes && changes.files > 0 && (
            <span className="font-mono text-[11.5px] text-fg-dim">
              {trn(changes.files, 'ui.projects.files_one', 'ui.projects.files_other')} · <span className="text-success-ink">+{changes.added}</span>{' '}
              <span className="text-danger-ink">−{changes.removed}</span>
            </span>
          )}
          {tab === 'tasks' && (
            <Button asChild size="sm"><Link to={`/tasks/new?project=${encodeURIComponent(project.id)}`}><Plus size={14} aria-hidden className="mr-1" />{tr('ui.projects.newTask')}</Link></Button>
          )}
          {chatActions && project.agents.length > 1 && (
            <label className="flex h-8 items-center gap-1.5 rounded-lg border border-line bg-panel pl-2 pr-1 text-[12.5px]">
              <span className="sr-only">{tr('ui.projects.chatWith')}</span>
              <span className="flex items-center">
                {project.agents.slice(0, 3).map((id, i) => {
                  const a = agentOf.get(id);
                  return a ? <AgentBadge key={id} name={a.name} avatar={a.avatar} size="sm" className={cn(i > 0 && '-ml-1 ring-2 ring-panel')} /> : null;
                })}
              </span>
              <select value={chatAgent} onChange={(e) => setNewAgent(e.target.value)} aria-label={tr('ui.projects.chatWith')}
                className="h-7 max-w-[140px] bg-transparent text-[12.5px] outline-none">
                {project.agents.map((id) => <option key={id} value={id}>{agentOf.get(id)?.name || id}</option>)}
              </select>
            </label>
          )}
          {chatActions && <Button size="sm" onClick={startChat}><Plus size={14} aria-hidden className="mr-1" />{tr('ui.projects.newChat')}</Button>}
          <DockToStageButton kind="project" id={project.id} sub={tab} />
        </header>
        )}
        <div className="min-h-0 flex-1 overflow-y-auto">
          {tab === 'overview' && (
            <OverviewTab project={project} chats={chats} waiting={waiting} changes={changes} memories={memories}
              loadError={changesError || memoriesError} onRetry={() => { void loadChanges(); void loadMemories(); }}
              agentOf={agentOf} options={options} onTab={go} onChanges={goChanges} onNew={startChat} onMemories={loadMemories} />
          )}
          {tab === 'chats' && <ChatsTab project={project} chats={chats} agentOf={agentOf} onChanged={load} onNew={startChat} />}
          {tab === 'library' && (
            <Artifacts projectId={project.id} projectEmptyAction={project.archived ? undefined
              : <Button size="sm" onClick={startChat}><Plus size={14} aria-hidden className="mr-1" />{tr('ui.projects.newChat')}</Button>} />
          )}
          {tab === 'changes' && (
            <ChangesTab
              changes={changes}
              error={changesError}
              agentOf={agentOf}
              onRefresh={loadChanges}
              embedded={embedded}
              initialChatId={localChangesChatId}
            />
          )}
          {tab === 'pulls' && <PullRequestsTab data={pulls} error={pullsError} onReload={loadPulls} />}
          {tab === 'tasks' && <TasksTab project={project} />}
          {tab === 'memory' && <MemoryTab projectId={project.id} rows={memories} loadError={memoriesError} onChanged={loadMemories} />}
          {tab === 'settings' && (
            <SettingsTab project={project} options={options} onSaved={setProject} onDeleted={() => navigate('/projects')} />
          )}
        </div>
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------ rail */

function ProjectRail({ project, tab, counts, pendingChanges, chats, agentOf, options, onTab }: {
  project: Project; tab: Tab; counts: Partial<Record<Tab, number>>; pendingChanges: number; chats: ProjectChat[];
  agentOf: Map<string, Options['agents'][number]>; options: Options; onTab: (t: Tab) => void;
}) {
  const [switching, setSwitching] = useState(false);
  const [others, setOthers] = useState<Project[] | null>(null);
  const navigate = useNavigate();
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!switching) return;
    if (others === null) listProjects().then(setOthers).catch(() => setOthers([]));
    const away = (e: MouseEvent) => { if (box.current && !box.current.contains(e.target as Node)) setSwitching(false); };
    const esc = (e: KeyboardEvent) => { if (e.key === 'Escape') setSwitching(false); };
    window.addEventListener('mousedown', away);
    window.addEventListener('keydown', esc);
    return () => { window.removeEventListener('mousedown', away); window.removeEventListener('keydown', esc); };
  }, [switching, others]);
  const where = computerLabel(project, options.devices);
  const working = chats.find((c) => c.state === 'running');
  const workingAgent = working?.agent_id ? agentOf.get(working.agent_id)?.name : '';
  const folder = project.computer && project.computer !== 'sandbox' ? project.pc_folders[0] : project.folders[0]?.path;
  return (
    <aside className="hidden w-[220px] flex-none flex-col gap-0.5 border-r border-line px-2.5 py-3.5 md:flex">
      <Link to="/projects" className="px-2 pb-2 font-mono text-[11px] text-fg-dim hover:text-fg">{tr('ui.projects.projects')} /</Link>
      <div ref={box} className="relative mb-2.5">
        <button type="button" aria-haspopup="listbox" aria-expanded={switching} onClick={() => setSwitching((v) => !v)}
          className="flex w-full items-center gap-2 rounded-xl border border-line bg-panel p-2 text-left hover:border-fg-dim">
          <span className="grid h-7 w-7 flex-none place-items-center rounded-lg text-[12px] font-bold text-white" style={{ background: projectSwatch(project) }}>
            {(project.name.trim()[0] || '?').toUpperCase()}
          </span>
          <span className="min-w-0 flex-1">
            <span className="block truncate text-[13px] font-semibold">{project.name}</span>
            <span className="block font-mono text-[10.5px] text-fg-dim">{trn(project.agents.length, 'ui.projects.agents_one', 'ui.projects.agents_other')}</span>
          </span>
          <ChevronDown className="h-3.5 w-3.5 flex-none text-fg-dim" />
        </button>
        {switching && (
          <ul role="listbox" aria-label={tr('ui.projects.switchProject')}
            className="absolute left-0 right-0 top-full z-20 mt-1 max-h-72 overflow-y-auto rounded-xl border border-line bg-panel p-1 shadow-panel">
            {others === null ? (
              <li className="px-2 py-1.5 text-[12px] text-fg-dim">{tr('ui.projects.loading')}</li>
            ) : others.map((p) => (
              <li key={p.id} role="option" aria-selected={p.id === project.id}>
                <button type="button" onClick={() => { setSwitching(false); navigate(`/projects/${p.id}`); }}
                  className={cn('flex min-h-8 w-full items-center gap-2 rounded-lg px-2 text-left text-[12.5px] hover:bg-panel-2', p.id === project.id && 'font-medium')}>
                  <span className="h-2 w-2 flex-none rounded-full" style={{ background: projectSwatch(p) }} />
                  <span className="truncate">{p.name}</span>
                </button>
              </li>
            ))}
            <li className="border-t border-line pt-1">
              <Link to="/projects" className="flex min-h-8 items-center rounded-lg px-2 text-[12.5px] text-fg-dim hover:bg-panel-2 hover:text-fg">{tr('ui.projects.allProjects')}</Link>
            </li>
          </ul>
        )}
      </div>
      <nav role="tablist" aria-label={tr('ui.projects.sections')} aria-orientation="vertical" className="flex flex-col gap-0.5">
        {TABS.map((t) => {
          const Icon = TAB_ICON[t];
          const n = counts[t] ?? 0;
          return (
            <button key={t} role="tab" type="button" aria-selected={tab === t} onClick={() => onTab(t)}
              className={cn('flex min-h-8 items-center gap-2.5 rounded-lg px-2.5 text-left text-[13px]',
                tab === t ? 'bg-panel-2 font-medium text-fg' : 'text-fg hover:bg-panel-2/60')}>
              <Icon className="h-[15px] w-[15px] flex-none text-fg-dim" aria-hidden />
              <span className="flex-1">{tabLabel(t)}</span>
              {t === 'changes' && pendingChanges > 0 ? (
                <span className="rounded-md bg-warn/25 px-1.5 font-mono text-[10.5px] text-warn-ink">{pendingChanges}</span>
              ) : n > 0 && t !== 'changes' ? (
                <span className="font-mono text-[10.5px] text-fg-dim">{n}</span>
              ) : null}
            </button>
          );
        })}
      </nav>
      <div className="flex-1" />
      <div className="space-y-2 rounded-xl border border-line bg-panel p-2.5">
        <div className="flex items-center gap-1.5">
          {where.pc ? <PcIcon className="h-3.5 w-3.5 flex-none text-fg-dim" /> : project.computer ? <BoxIcon className="h-3.5 w-3.5 flex-none text-fg-dim" /> : <Users className="h-3.5 w-3.5 flex-none text-fg-dim" />}
          <span className="min-w-0 flex-1 truncate text-[12px] font-medium">{where.label}</span>
          {working && <span aria-hidden className="h-2 w-2 flex-none rounded-full bg-accent shadow-[0_0_0_3px_rgb(var(--accent-rgb)/.3)]" />}
        </div>
        {folder && <p className="truncate font-mono text-[10.5px] text-fg-dim" title={folder}>{folder}</p>}
        {working ? (
          <Link to={chatHref({ id: working.id, kind: working.kind === 'team' ? 'team' : 'agent', team_id: working.team_id })}
            className="flex items-center gap-1 font-mono text-[10.5px] text-accent-ink hover:underline">
            {workingAgent ? tr('ui.projects.agentWorking', { name: workingAgent }) : tr('ui.projects.someoneWorking')}<ChevronRight className="h-3 w-3" />
          </Link>
        ) : (
          <p className="font-mono text-[10.5px] text-fg-dim">{tr('ui.projects.computerIdle')}</p>
        )}
      </div>
    </aside>
  );
}

/* -------------------------------------------------------------- overview */

function Card({ title, aside, children, className }: { title?: ReactNode; aside?: ReactNode; children: ReactNode; className?: string }) {
  return (
    <section className={cn('rounded-xl border border-line bg-panel', className)}>
      {title && (
        <div className="flex items-center gap-2 px-3.5 pt-3">
          <h2 className="flex-1 text-[13px] font-semibold">{title}</h2>
          {aside}
        </div>
      )}
      {children}
    </section>
  );
}

function ChatRow({ chat, agentOf }: { chat: ProjectChat; agentOf: Map<string, Options['agents'][number]> }) {
  const agent = chat.agent_id ? agentOf.get(chat.agent_id) : undefined;
  const state = chat.state || '';
  return (
    <Link to={chatHref({ id: chat.id, kind: chat.kind === 'team' ? 'team' : 'agent', team_id: chat.team_id })}
      className="group flex min-w-0 flex-1 items-center gap-3 px-3.5 py-2.5">
      <AgentBadge name={agent?.name || tr('ui.projects.team')} avatar={agent?.avatar} team={chat.kind === 'team'} />
      <span className="min-w-0 flex-1">
        <span className="block truncate text-[13.5px] font-medium group-hover:text-accent-ink">{chat.title || tr('ui.projects.untitled')}</span>
        <span className="block truncate font-mono text-[11px] text-fg-dim">
          {agent?.name || tr('ui.projects.team')} · {trn(chat.message_count, 'ui.projects.messages_one', 'ui.projects.messages_other')}
        </span>
      </span>
      {state === 'running' && <StateTag state="running" label={tr('ui.projects.stateRunning')} />}
      {state === 'waiting' && <StateTag state="waiting" label={tr('ui.projects.stateWaiting')} />}
      <span className="hidden w-[76px] flex-none text-right font-mono text-[11px] text-fg-dim sm:block">{timeAgo(chat.updated_at)}</span>
    </Link>
  );
}

interface Need { key: string; tone: 'warn' | 'danger'; icon: typeof HomeIcon; title: string; sub: string; action: string; to?: string; onClick?: () => void }

function OverviewTab({ project, chats, waiting, changes, memories, loadError, onRetry, agentOf, options, onTab, onChanges, onNew, onMemories }: {
  project: Project; chats: ProjectChat[]; waiting: ProjectWaiting[]; changes: ProjectChanges | null; memories: MemoryRow[] | null;
  loadError: string; onRetry: () => void;
  agentOf: Map<string, Options['agents'][number]>; options: Options; onTab: (t: Tab) => void; onChanges: (sessionId: string) => void;
  onNew: () => void; onMemories: () => void;
}) {
  const [busy, setBusy] = useState('');
  const settle = async (id: string, keep: boolean) => {
    setBusy(id);
    try {
      if (keep) await api.post(`/memories/${id}/approve`, {});
      else await api.delete(`/memories/${id}`);
    } catch { /* the list below shows what is left */ }
    setBusy('');
    onMemories();
  };
  const needs: Need[] = [
    ...waiting.map((w): Need => ({
      key: w.id, tone: 'warn', icon: w.kind === 'question' ? MessageCircle : PcIcon,
      title: w.kind === 'question' ? tr('ui.projects.needQuestion') : tr('ui.projects.needApproval'),
      sub: waitingText(w), action: w.kind === 'question' ? tr('ui.projects.answer') : tr('ui.projects.review'),
      to: chatHref({ id: w.session_id, kind: 'agent' }),
    })),
    ...(changes?.chats ?? []).filter((c) => c.pending > 0).map((c): Need => ({
      key: `changes-${c.session_id}`, tone: 'warn', icon: FileDiff,
      title: trn(c.pending, 'ui.projects.needChanges_one', 'ui.projects.needChanges_other'),
      sub: c.title || tr('ui.projects.untitled'), action: tr('ui.projects.review'), onClick: () => onChanges(c.session_id),
    })),
  ];
  const pendingMemories = (memories ?? []).filter((m) => m.pending);
  const where = computerLabel(project, options.devices);
  const running = new Set(chats.filter((c) => c.state === 'running').map((c) => c.agent_id));
  const asking = new Set(chats.filter((c) => c.state === 'waiting').map((c) => c.agent_id));
  const recent = chats.slice(0, 6);

  return (
    <div className="flex flex-col gap-5 px-4 py-4 md:px-6 md:py-5 xl:flex-row xl:items-start">
      <div className="min-w-0 flex-1 space-y-5">
        <section aria-label={tr('ui.projects.needsYou')} className="space-y-2.5">
          <div className="flex items-center gap-2">
            <h2 className="text-[13.5px] font-semibold">{tr('ui.projects.needsYou')}</h2>
            {needs.length + pendingMemories.length > 0 && (
              <span className="rounded-md bg-warn/25 px-1.5 font-mono text-[11px] text-warn-ink">{needs.length + pendingMemories.length}</span>
            )}
          </div>
          {loadError && (
            <p role="alert" className="flex flex-wrap items-center gap-2 rounded-xl border border-danger-ink/40 px-4 py-3 text-[12.5px] text-danger-ink">
              {tr('ui.projects.couldNotCheck', { error: loadError })}
              <button type="button" onClick={onRetry} className="font-medium underline-offset-2 hover:underline">{tr('ui.projects.retry')}</button>
            </p>
          )}
          {needs.length + pendingMemories.length === 0 ? (
            loadError ? null : changes === null || memories === null ? (
              <p className="rounded-xl border border-dashed border-line px-4 py-3 text-[12.5px] text-fg-dim">{tr('ui.projects.loading')}</p>
            ) : (
              <p className="rounded-xl border border-dashed border-line px-4 py-3 text-[12.5px] text-fg-dim">{tr('ui.projects.nothingWaiting')}</p>
            )
          ) : (
            <ul className="-mx-4 flex gap-3 overflow-x-auto px-4 pb-1 sm:mx-0 sm:grid sm:grid-cols-2 sm:overflow-visible sm:px-0 2xl:grid-cols-3">
              {needs.map((n) => {
                const Icon = n.icon;
                return (
                  <li key={n.key} className="flex w-[240px] flex-none flex-col gap-1.5 rounded-xl border border-line bg-panel p-3 sm:w-auto">
                    <span className="flex items-center gap-1.5 text-[13px] font-medium">
                      <Icon className={cn('h-3.5 w-3.5 flex-none', n.tone === 'danger' ? 'text-danger-ink' : 'text-warn-ink')} aria-hidden />
                      {n.title}
                    </span>
                    <span className="line-clamp-2 font-mono text-[11px] text-fg-dim">{n.sub}</span>
                    {n.to ? (
                      <Button asChild size="sm" variant="outline" className="mt-1 self-start"><Link to={n.to}>{n.action}</Link></Button>
                    ) : (
                      <Button size="sm" variant="outline" className="mt-1 self-start" onClick={n.onClick}>{n.action}</Button>
                    )}
                  </li>
                );
              })}
              {pendingMemories.map((m) => (
                <li key={m.id} className="flex w-[240px] flex-none flex-col gap-1.5 rounded-xl border border-line bg-panel p-3 sm:w-auto">
                  <span className="flex items-center gap-1.5 text-[13px] font-medium">
                    <Brain className="h-3.5 w-3.5 flex-none text-warn-ink" aria-hidden />{tr('ui.projects.needMemory')}
                  </span>
                  <span className="line-clamp-2 text-[12px] text-fg-dim">{m.content}</span>
                  <span className="mt-1 flex gap-1.5">
                    <Button size="sm" disabled={busy === m.id} onClick={() => void settle(m.id, true)}>{tr('ui.projects.keep')}</Button>
                    <Button size="sm" variant="ghost" disabled={busy === m.id} onClick={() => void settle(m.id, false)}>{tr('ui.projects.drop')}</Button>
                  </span>
                </li>
              ))}
            </ul>
          )}
        </section>

        <section className="space-y-2.5">
          <div className="flex items-center gap-2">
            <h2 className="flex-1 text-[13.5px] font-semibold">{tr('ui.projects.recentChats')}</h2>
            {chats.length > recent.length && (
              <button type="button" onClick={() => onTab('chats')} className="flex items-center gap-0.5 font-mono text-[11px] text-fg-dim hover:text-fg">
                {tr('ui.projects.allChats', { n: chats.length })}<ChevronRight className="h-3 w-3" />
              </button>
            )}
          </div>
          {recent.length === 0 ? (
            <div className="rounded-xl border border-dashed border-line px-4 py-6 text-center">
              <p className="text-[13.5px] font-medium">{tr('ui.projects.noChatsYet')}</p>
              <p className="mt-1 text-[12.5px] text-fg-dim">{tr('ui.projects.noChatsDesc')}</p>
              {!project.archived && <Button size="sm" className="mt-3" onClick={onNew}>{tr('ui.projects.newChat')}</Button>}
            </div>
          ) : (
            <ul className="divide-y divide-line overflow-hidden rounded-xl border border-line bg-panel">
              {recent.map((c) => <li key={c.id} className="flex hover:bg-panel-2/60"><ChatRow chat={c} agentOf={agentOf} /></li>)}
            </ul>
          )}
        </section>
      </div>

      <div className="grid gap-3 sm:grid-cols-2 xl:w-[280px] xl:flex-none xl:grid-cols-1">
        <Card title={tr('ui.projects.agents')}>
          <ul className="space-y-2.5 px-3.5 pb-3.5 pt-2.5">
            {project.agents.length === 0 && <li className="text-[12px] text-fg-dim">{tr('ui.projects.noProjectAgents')}</li>}
            {project.agents.map((id, i) => {
              const a = agentOf.get(id);
              const state = running.has(id) ? 'running' : asking.has(id) ? 'waiting' : '';
              return (
                <li key={id} className="flex items-center gap-2.5">
                  <AgentBadge name={a?.name || '?'} avatar={a?.avatar} size="lg" className="!h-8 !w-8 text-[13px]" />
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-[13px]">{a?.name || id}</span>
                    <span className="block truncate font-mono text-[10.5px] text-fg-dim">
                      {state === 'running' ? tr('ui.projects.stateRunning') : state === 'waiting' ? tr('ui.projects.stateWaiting') : i === 0 ? tr('ui.projects.defaultAgent') : tr('ui.projects.idle')}
                    </span>
                  </span>
                  {state && <span aria-hidden className={cn('h-2 w-2 flex-none rounded-full', state === 'running' ? 'bg-accent' : 'bg-warn')} />}
                </li>
              );
            })}
          </ul>
        </Card>
        <Card title={tr('ui.projects.instructions')}>
          <div className="px-3.5 pb-3.5 pt-2">
            <p className="line-clamp-4 whitespace-pre-line text-[12.5px] leading-relaxed text-fg-dim">
              {project.instructions.trim() || tr('ui.projects.noInstructions')}
            </p>
            <button type="button" onClick={() => onTab('settings')} className="mt-2 text-[12px] text-accent-ink hover:underline">{tr('ui.projects.editInSettings')}</button>
          </div>
        </Card>
        <Card title={tr('ui.projects.whereWorkRuns')}>
          <div className="space-y-1 px-3.5 pb-3.5 pt-2">
            <p className="flex items-center gap-1.5 text-[12.5px]">
              {where.pc ? <PcIcon className="h-3.5 w-3.5 text-fg-dim" /> : <BoxIcon className="h-3.5 w-3.5 text-fg-dim" />}{where.label}
            </p>
            {(project.computer && project.computer !== 'sandbox' ? project.pc_folders : project.folders.map((f) => f.path)).slice(0, 4).map((path) => (
              <p key={path} className="truncate font-mono text-[11px] text-fg-dim" title={path}>{path}</p>
            ))}
            {(project.repos ?? []).slice(0, 4).map((r) => (
              <a key={r.repo} href={`https://github.com/${r.repo}`} target="_blank" rel="noreferrer"
                className="flex items-center gap-1.5 truncate font-mono text-[11px] text-fg-dim hover:text-fg" title={r.repo}>
                <FolderGit2 className="h-3 w-3 flex-none" aria-hidden />{r.repo}
              </a>
            ))}
          </div>
        </Card>
      </div>
    </div>
  );
}

/* ----------------------------------------------------------------- chats */

function ChatsTab({ project, chats, agentOf, onChanged, onNew }: {
  project: Project; chats: ProjectChat[]; agentOf: Map<string, Options['agents'][number]>; onChanged: () => void; onNew: () => void;
}) {
  if (chats.length === 0) {
    return (
      <div className="mx-auto max-w-md px-6 py-16 text-center">
        <p className="text-[15px] font-medium">{tr('ui.projects.noChatsYet')}</p>
        <p className="mt-1 text-[13px] text-fg-dim">{tr('ui.projects.noChatsDesc')}</p>
        {!project.archived && <Button className="mt-4" onClick={onNew}>{tr('ui.projects.newChat')}</Button>}
      </div>
    );
  }
  return (
    <div className="px-4 py-4 md:px-6 md:py-5">
      <ul className="divide-y divide-line overflow-hidden rounded-xl border border-line bg-panel">
        {chats.map((c) => (
          <li key={c.id} className="flex items-center pr-2 hover:bg-panel-2/60">
            <ChatRow chat={c} agentOf={agentOf} />
            <ChatRowMenu compact label={tr('ui.projects.moreFor', { name: c.title })} actions={[
              { label: tr('ui.projects.removeFromProject'), onSelect: () => void moveChatToProject(c.id, null).then(onChanged) },
            ]} />
          </li>
        ))}
      </ul>
      <p className="mt-3 font-mono text-[11px] text-fg-dim">{tr('ui.projects.chatsFootnote', { name: project.name })}</p>
    </div>
  );
}

/* --------------------------------------------------------------- changes */

/** Every chat's file changes: chats on the left as cards, the picked chat's files and diffs beside them. */
function ChangesTab({ changes, error, agentOf, onRefresh, embedded = false, initialChatId }: {
  changes: ProjectChanges | null; error: string; agentOf: Map<string, Options['agents'][number]>; onRefresh: () => void;
  embedded?: boolean; initialChatId?: string | null;
}) {
  const [params, setParams] = useSearchParams();
  const [localChat, setLocalChat] = useState<string | null>(() => initialChatId ?? null);
  useEffect(() => {
    if (embedded && initialChatId) setLocalChat(initialChatId);
  }, [embedded, initialChatId]);
  const chats = changes?.chats ?? [];
  // A Review card names its chat (?chat=); otherwise the first chat with changes to review.
  const asked = embedded ? localChat : params.get('chat');
  const current = (asked && chats.some((c) => c.session_id === asked) ? asked : null)
    ?? chats.find((c) => c.pending > 0)?.session_id ?? chats[0]?.session_id ?? null;
  const pick = (sessionId: string) => {
    if (embedded) {
      setLocalChat(sessionId);
      return;
    }
    setParams((p) => { const next = new URLSearchParams(p); next.set('chat', sessionId); return next; }, { replace: true });
  };

  if (changes === null && error) return <ErrorState message={error} onRetry={onRefresh} />;
  if (changes === null) return <LoadingState label={tr('ui.projects.loading')} />;
  if (chats.length === 0) {
    return (
      <div className="mx-auto max-w-md px-6 py-16 text-center">
        <p className="text-[15px] font-medium">{tr('ui.projects.noChanges')}</p>
        <p className="mt-1 text-[13px] text-fg-dim">{tr('ui.projects.noChangesDesc')}</p>
      </div>
    );
  }
  return (
    // Side by side only once the diff has room beside the chat list (the app and project menus take ~470px).
    <div className="flex h-full min-h-[480px] flex-col gap-4 px-4 py-4 md:px-6 md:py-5 xl:flex-row">
      <aside className="flex-none space-y-2.5 xl:w-[280px] xl:overflow-y-auto">
        <p className="font-mono text-[11px] text-fg-dim md:hidden">
          {trn(changes.files, 'ui.projects.files_one', 'ui.projects.files_other')} · <span className="text-success-ink">+{changes.added}</span>{' '}
          <span className="text-danger-ink">−{changes.removed}</span> · {tr('ui.projects.pendingCount', { n: changes.pending })}
        </p>
        <ul className="grid gap-2 sm:grid-cols-2 xl:grid-cols-1">
          {chats.map((c) => {
            const agent = c.agent_id ? agentOf.get(c.agent_id) : undefined;
            const on = c.session_id === current;
            return (
              <li key={c.session_id}>
                <button type="button" onClick={() => pick(c.session_id)} aria-current={on ? 'true' : undefined}
                  className={cn('flex w-full items-center gap-2.5 rounded-xl border bg-panel px-3 py-2.5 text-left transition-colors',
                    on ? 'border-accent shadow-[0_0_0_1px_rgb(var(--accent-rgb))]' : 'border-line hover:border-fg-dim')}>
                  <AgentBadge name={agent?.name || '?'} avatar={agent?.avatar} />
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-[13px] font-medium">{c.title || tr('ui.projects.untitled')}</span>
                    <span className="block font-mono text-[11px] text-fg-dim">
                      {trn(c.files, 'ui.projects.files_one', 'ui.projects.files_other')} · <span className="text-success-ink">+{c.added}</span>{' '}
                      <span className="text-danger-ink">−{c.removed}</span>
                    </span>
                  </span>
                  {c.pending > 0 && <StateTag state="waiting" label={tr('ui.projects.toReview', { n: c.pending })} />}
                </button>
              </li>
            );
          })}
        </ul>
      </aside>
      <div className="min-h-[420px] min-w-0 flex-1 overflow-hidden rounded-xl border border-line bg-panel">
        {/* Keyed by chat: what is shown, kept or undone always belongs to the chat picked. */}
        {current && <ChatChanges key={current} sessionId={current} onRefresh={onRefresh} />}
      </div>
    </div>
  );
}

function ChatChanges({ sessionId, onRefresh }: { sessionId: string; onRefresh: () => void }) {
  const [expanded, setExpanded] = useState(true);
  const navigate = useNavigate();
  const state = useChatChanges(sessionId, false);
  // An answer here changes the project's totals too.
  const act: typeof state.act = async (body) => {
    const ok = await state.act(body);
    onRefresh();
    return ok;
  };
  return (
    <ChangesPanel
      state={{ ...state, act }}
      expanded={expanded}
      onToggleExpand={() => setExpanded((v) => !v)}
      onClose={() => navigate(chatHref({ id: sessionId, kind: 'agent' }))}
      onCopyBack={() => navigate(chatHref({ id: sessionId, kind: 'agent' }))}
    />
  );
}

/* ---------------------------------------------------------- pull requests */

function PullRequestsTab({ data, error, onReload }: { data: ProjectPulls | null; error: string; onReload: () => void }) {
  if (error && !data) return <ErrorState message={error} onRetry={onReload} />;
  if (!data) return <LoadingState label={tr('ui.projects.loading')} />;
  const rows = data.pull_requests ?? [];
  const notes = (
    <>
      {!data.watch_prs && <p className="text-[12.5px] text-fg-dim">{tr('ui.projects.prsOff')}</p>}
      {!data.github_connected && (
        <p className="text-[12.5px] text-fg-dim">
          <Link to="/settings/apps" className="underline-offset-2 hover:underline">{tr('ui.projects.connectGithub')}</Link>
        </p>
      )}
    </>
  );
  if (rows.length === 0) {
    return (
      <div className="mx-auto max-w-md px-6 py-16 text-center">
        <p className="text-[15px] font-medium">{tr('ui.projects.noPullRequests')}</p>
        <p className="mt-1 text-[13px] text-fg-dim">{tr('ui.projects.noPullRequestsDesc')}</p>
        <div className="mt-3 space-y-1">{notes}</div>
      </div>
    );
  }
  return (
    <div className="max-w-4xl space-y-3 px-4 py-4 md:px-6 md:py-5">
      {notes}
      <div className="rounded-xl border border-line bg-panel p-1.5">
        <WatchedPullRequests watches={rows} onChange={onReload} showSwitch={false} bare />
      </div>
    </div>
  );
}

/* ----------------------------------------------------------------- tasks */

function taskState(status: string): '' | 'running' | 'waiting' | 'done' {
  const s = status.toLowerCase();
  if (['running', 'in_progress', 'active'].includes(s)) return 'running';
  if (['waiting', 'paused', 'needs_input', 'awaiting_approval'].includes(s)) return 'waiting';
  if (['completed', 'done', 'failed', 'cancelled'].includes(s)) return 'done';
  return '';
}

function TasksTab({ project }: { project: Project }) {
  const tasks = project.tasks ?? [];
  return (
    <div className="grid gap-3 px-4 py-4 sm:grid-cols-2 md:px-6 md:py-5 2xl:grid-cols-3">
      {tasks.map((t) => (
        <Link key={t.id} to={`/tasks/${t.id}`} className="group flex min-h-[76px] flex-col gap-2 rounded-xl border border-line bg-panel p-3.5 hover:border-fg-dim">
          <span className="flex items-start gap-2">
            <ListChecks className="mt-0.5 h-4 w-4 flex-none text-fg-dim" aria-hidden />
            <span className="min-w-0 flex-1 text-[13.5px] font-medium group-hover:text-accent-ink">{t.title || tr('ui.projects.untitled')}</span>
          </span>
          {t.status && <StateTag state={taskState(t.status)} label={t.status.replace(/_/g, ' ')} className="self-start" />}
        </Link>
      ))}
      <Link to={`/tasks/new?project=${encodeURIComponent(project.id)}`}
        className="flex min-h-[76px] flex-col items-center justify-center gap-1 rounded-xl border border-dashed border-line text-[13px] text-fg-dim hover:border-fg-dim hover:text-fg">
        <Plus className="h-4 w-4" aria-hidden />{tr('ui.projects.newTask')}
      </Link>
      {tasks.length === 0 && <p className="text-[12.5px] text-fg-dim sm:col-span-2">{tr('ui.projects.noTasks')}</p>}
    </div>
  );
}

/* ---------------------------------------------------------------- memory */

function MemoryTab({ projectId, rows, loadError, onChanged }: {
  projectId: string; rows: MemoryRow[] | null; loadError: string; onChanged: () => void;
}) {
  const [text, setText] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState('');
  const add = async () => {
    if (!text.trim()) return;
    setError('');
    try {
      await api.post(`/projects/${projectId}/memories`, { content: text.trim() });
      setText('');
      onChanged();
    } catch (e) {
      setError(errorMessage(e));
    }
  };
  const run = async (id: string, call: () => Promise<unknown>) => {
    setBusy(id);
    setError('');
    try {
      await call();
      onChanged();
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy('');
    }
  };
  const waiting = (rows ?? []).filter((m) => m.pending);
  const kept = (rows ?? []).filter((m) => !m.pending);
  return (
    <div className="max-w-3xl space-y-3 px-4 py-4 md:px-6 md:py-5">
      {waiting.map((m) => (
        <div key={m.id} className="flex flex-col gap-2 rounded-xl border border-warn/60 bg-warn/15 px-3.5 py-3 sm:flex-row sm:items-center">
          <Brain className="hidden h-4 w-4 flex-none text-warn-ink sm:block" aria-hidden />
          <span className="min-w-0 flex-1">
            <span className="block text-[11.5px] text-fg-dim">{tr('ui.projects.wantsToRemember')}</span>
            <span className="block text-[13px] font-medium">{m.content}</span>
          </span>
          <span className="flex gap-1.5">
            <Button size="sm" variant="outline" disabled={busy === m.id} onClick={() => void run(m.id, () => api.delete(`/memories/${m.id}`))}>{tr('ui.projects.drop')}</Button>
            <Button size="sm" disabled={busy === m.id} onClick={() => void run(m.id, () => api.post(`/memories/${m.id}/approve`, {}))}>{tr('ui.projects.keep')}</Button>
          </span>
        </div>
      ))}
      <form className="flex gap-2" onSubmit={(e) => { e.preventDefault(); void add(); }}>
        <Input value={text} maxLength={300} onChange={(e) => setText(e.target.value)} placeholder={tr('ui.projects.memoryPlaceholder')}
          aria-label={tr('ui.projects.addMemory')} />
        <Button type="submit" size="sm" variant="outline" disabled={!text.trim()}>{tr('ui.projects.add')}</Button>
      </form>
      {error && <p role="alert" className="text-[12px] text-danger-ink">{error}</p>}
      <ul className="divide-y divide-line overflow-hidden rounded-xl border border-line bg-panel">
        {rows === null && loadError ? (
          <li role="alert" className="px-4 py-3 text-[13px] text-danger-ink">
            {loadError}{' '}
            <button type="button" onClick={onChanged} className="font-medium underline-offset-2 hover:underline">{tr('ui.projects.retry')}</button>
          </li>
        ) : rows === null ? (
          <li className="px-4 py-3 text-[13px] text-fg-dim">{tr('ui.projects.loading')}</li>
        ) : kept.length === 0 ? (
          <li className="px-4 py-3 text-[13px] text-fg-dim">{tr('ui.projects.noMemories')}</li>
        ) : kept.map((m) => (
          <li key={m.id} className="flex items-start gap-3 px-3.5 py-2.5">
            <Brain className="mt-0.5 h-3.5 w-3.5 flex-none text-fg-dim" aria-hidden />
            <span className="min-w-0 flex-1 text-[13px]">{m.content}</span>
            {m.updated && <span className="hidden flex-none font-mono text-[11px] text-fg-dim sm:block">{timeAgo(m.updated)}</span>}
            <button type="button" disabled={busy === m.id} onClick={() => void run(m.id, () => api.delete(`/memories/${m.id}`))}
              className="flex-none text-[12px] text-fg-dim hover:text-danger-ink">{tr('ui.projects.forget')}</button>
          </li>
        ))}
      </ul>
    </div>
  );
}

/* -------------------------------------------------------------- settings */

const SETTINGS_SECTIONS: { id: FieldsSection; label: () => string }[] = [
  { id: 'general', label: () => tr('ui.projects.secGeneral') },
  { id: 'instructions', label: () => tr('ui.projects.secInstructions') },
  { id: 'agents', label: () => tr('ui.projects.secAgents') },
  { id: 'computer', label: () => tr('ui.projects.secComputer') },
  { id: 'repos', label: () => tr('ui.projects.repos') },
  { id: 'knowledge', label: () => tr('ui.projects.secKnowledge') },
];

function SettingsTab({ project, options, onSaved, onDeleted }: {
  project: Project; options: Options; onSaved: (p: Project) => void; onDeleted: () => void;
}) {
  // `base` is the project as last seen from the server. Only fields edited here
  // are sent, so a save never undoes what an agent or another tab changed
  // meanwhile, and fields not edited follow the server when the project reloads.
  const [base, setBase] = useState<ProjectInput>(() => settingsOf(project));
  const [value, setValue] = useState<ProjectInput>(base);
  const [busy, setBusy] = useState(false);
  // 'saved' shows only until the next edit; a failed save's message stays until the next try.
  const [note, setNote] = useState<{ kind: 'saved' | 'error'; text: string } | null>(null);
  const [at, setAt] = useState<string>('general');
  const keep = (p: Project) => onSaved({ ...project, ...p, chats: project.chats, tasks: project.tasks, waiting: project.waiting });
  const baseRef = useRef(base);
  useEffect(() => {
    const fresh = settingsOf(project);
    const old = baseRef.current;
    if (JSON.stringify(old) === JSON.stringify(fresh)) return;
    baseRef.current = fresh;
    setBase(fresh);
    setValue((v) => adoptUntouched(v, old, fresh));
  }, [project]);
  const changed = changedFields(value, base);
  const dirty = Object.keys(changed).length > 0;
  const save = async () => {
    setBusy(true);
    setNote(null);
    try {
      const saved = await updateProject(project.id, changed);
      const fresh = settingsOf({ ...project, ...saved });
      baseRef.current = fresh;
      setBase(fresh);
      setValue(fresh);
      keep(saved);
      setNote({ kind: 'saved', text: tr('ui.projects.saved') });
    } catch (e) {
      setNote({ kind: 'error', text: errorMessage(e) });
    } finally {
      setBusy(false);
    }
  };
  const remove = async () => {
    const ask = tr('ui.projects.deleteConfirm', { name: project.name })
      + ((project.repos ?? []).length ? `\n\n${tr('ui.projects.deleteConfirmRepos')}` : '');
    if (!window.confirm(ask)) return;
    await deleteProject(project.id);
    onDeleted();
  };
  const jump = (id: string) => {
    setAt(id);
    document.getElementById(`project-settings-${id}`)?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  };
  return (
    <div className="flex gap-6 px-4 py-4 md:px-6 md:py-5">
      <nav aria-label={tr('ui.projects.tabSettings')} className="sticky top-0 hidden w-[170px] flex-none flex-col gap-0.5 self-start lg:flex">
        {[...SETTINGS_SECTIONS.map((s) => ({ id: s.id as string, label: s.label() })), { id: 'danger', label: tr('ui.projects.secDanger') }].map((s) => (
          <button key={s.id} type="button" onClick={() => jump(s.id)}
            className={cn('rounded-lg px-2.5 py-1.5 text-left text-[12.5px]', at === s.id ? 'bg-panel-2 font-medium text-fg' : 'text-fg-dim hover:text-fg')}>
            {s.label}
          </button>
        ))}
      </nav>
      <div className="min-w-0 max-w-[680px] flex-1 space-y-4 pb-20">
        {SETTINGS_SECTIONS.map((s) => (
          <section key={s.id} id={`project-settings-${s.id}`} className="scroll-mt-4 rounded-xl border border-line bg-panel p-4">
            <h2 className="mb-3 text-[14px] font-semibold">{s.label()}</h2>
            <ProjectFields value={value} onChange={setValue} options={options} compact section={s.id} />
          </section>
        ))}
        <section id="project-settings-danger" className="scroll-mt-4 rounded-xl border border-line bg-panel p-4">
          <h2 className="mb-1 text-[14px] font-semibold">{tr('ui.projects.secDanger')}</h2>
          <p className="mb-3 text-[12px] text-fg-dim">{tr('ui.projects.settingsFootnote')}</p>
          <div className="flex flex-wrap gap-2">
            <Button size="sm" variant="outline" onClick={() => void updateProject(project.id, { archived: !project.archived }).then(keep)}>
              {project.archived ? tr('ui.projects.unarchive') : tr('ui.projects.archive')}
            </Button>
            <Button size="sm" variant="outline" className="text-danger-ink" onClick={() => void remove()}>{tr('ui.projects.delete')}</Button>
          </div>
        </section>
        <div className="sticky bottom-3 z-10 flex flex-wrap items-center gap-2 rounded-xl border border-line bg-panel/95 px-3.5 py-2.5 shadow-panel backdrop-blur">
          <span role="status" className="min-w-0 flex-1 truncate text-[12.5px] text-fg-dim">{note?.kind === 'error' ? note.text : dirty ? tr('ui.projects.unsaved') : note?.text || tr('ui.projects.allSaved')}</span>
          <Button size="sm" variant="outline" disabled={!dirty} onClick={() => { setValue(base); setNote(null); }}>{tr('ui.projects.reset')}</Button>
          <Button size="sm" disabled={busy || !dirty || !value.name?.trim()} onClick={() => void save()}>{busy ? tr('ui.projects.saving') : tr('ui.projects.save')}</Button>
        </div>
      </div>
    </div>
  );
}
