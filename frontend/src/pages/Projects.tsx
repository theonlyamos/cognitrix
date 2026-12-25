import { useEffect, useMemo, useRef, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { Box as BoxIcon, FolderKanban as ProjectIcon, Monitor as PcIcon, Pin as PinIcon, Plus } from 'lucide-react';
import { api, errorMessage } from '@/lib/api';
import { Button } from '@/lib/components/ui/button';
import { Input } from '@/lib/components/ui/input';
import { PageHeader, LoadingState, ErrorState, EmptyState } from '@/components/list-ui';
import { ChatRowMenu } from '@/components/ChatRowMenu';
import { AgentBadge } from '@/components/StartChat';
import { NewProjectDialog } from '@/components/projects/ProjectForm';
import { StateTag } from '@/components/projects/ProjectBits';
import { listDevices, type PairedDevice } from '@/lib/devices';
import type { AgentAvatar } from '@/lib/agentAvatar';
import { timeAgo } from '@/lib/agentDraft';
import { chatHref } from '@/lib/chatNav';
import { useLiveRefresh } from '@/lib/useLiveRefresh';
import { tr, trn } from '@/lib/i18n';
import {
  computerLabel, deleteProject, listProjectsWithWaiting, newProjectChatHref, projectSwatch, updateProject, waitingText,
  type Project, type ProjectWaiting,
} from '@/lib/projects';
import { cn } from '@/lib/utils';
import { LIGHT } from '@/lib/sharedGet';
import { DockToStageButton } from '@/components/stage/DockToStageButton';

interface Named { id: string; name: string; avatar?: AgentAvatar | null }
type Filter = 'active' | 'pinned' | 'archived';
const STRIP = 3;

export interface ProjectsProps {
  embedded?: boolean;
}

/** Projects: what's waiting on you across every project first, then one wide row per project. */
export default function Projects({ embedded = false }: ProjectsProps = {}) {
  const navigate = useNavigate();
  const [filter, setFilter] = useState<Filter>('active');
  const archived = filter === 'archived';
  const [projects, setProjects] = useState<Project[] | null>(null);
  const [waiting, setWaiting] = useState<ProjectWaiting[]>([]);
  const [error, setError] = useState('');
  const [query, setQuery] = useState('');
  const [creating, setCreating] = useState(false);
  const [agents, setAgents] = useState<Named[]>([]);
  const [devices, setDevices] = useState<PairedDevice[]>([]);

  // Only the newest request's answer is shown (switching Active/Archived, or a refresh, mid-flight).
  const request = useRef(0);
  const load = async (quiet = false) => {
    const mine = ++request.current;
    if (!quiet) setError('');
    try {
      const data = await listProjectsWithWaiting(archived);
      if (mine !== request.current) return;
      setProjects(data.projects);
      setWaiting(data.waiting);
      setError('');
    } catch (e) {
      if (mine === request.current && !quiet) setError(errorMessage(e));
    }
  };
  useEffect(() => { setProjects(null); void load(); }, [archived]); // eslint-disable-line react-hooks/exhaustive-deps
  // Chats start, finish and stop to ask while the list is open.
  useLiveRefresh(() => { void load(true); });
  useEffect(() => {
    api.get<Named[]>('/agents', { params: LIGHT }).then((r) => setAgents(r.data ?? [])).catch(() => {});
    listDevices().then(setDevices).catch(() => {});
  }, []);

  const agentOf = useMemo(() => new Map(agents.map((a) => [a.id, a])), [agents]);
  const byId = useMemo(() => new Map((projects ?? []).map((p) => [p.id, p])), [projects]);
  const shown = useMemo(() => {
    const q = query.trim().toLowerCase();
    return (projects ?? [])
      .filter((p) => filter !== 'pinned' || p.pinned)
      .filter((p) => !q || p.name.toLowerCase().includes(q) || p.description.toLowerCase().includes(q));
  }, [projects, query, filter]);

  const change = async (p: Project, patch: Parameters<typeof updateProject>[1]) => {
    try {
      await updateProject(p.id, patch);
      await load();
    } catch (e) {
      setError(errorMessage(e));
    }
  };
  const remove = async (p: Project) => {
    const ask = tr('ui.projects.deleteConfirm', { name: p.name })
      + ((p.repos ?? []).length ? `\n\n${tr('ui.projects.deleteConfirmRepos')}` : '');
    if (!window.confirm(ask)) return;
    try {
      await deleteProject(p.id);
      await load();
    } catch (e) {
      setError(errorMessage(e));
    }
  };

  const count = projects?.length ?? 0;
  const pinnedCount = (projects ?? []).filter((p) => p.pinned).length;
  const strip = archived ? [] : waiting.filter((w) => byId.has(w.project_id || ''));
  return (
    <div className="flex h-full min-w-0 flex-1 flex-col overflow-hidden bg-bg text-fg">
      {embedded ? (
        <header className="flex min-h-12 flex-none items-center justify-between gap-2 border-b border-line px-4 py-2">
          <h1 className="truncate text-[15px] font-semibold tracking-tight">{tr('ui.projects.projects')}</h1>
          <Button size="sm" onClick={() => setCreating(true)}><Plus size={15} strokeWidth={2.2} aria-hidden className="mr-1.5 flex-none" />{tr('ui.projects.newProject')}</Button>
        </header>
      ) : (
        <PageHeader title={tr('ui.projects.projects')} subtitle={trn(count, 'ui.projects.count_one', 'ui.projects.count_other')}>
          <Input value={query} onChange={(e) => setQuery(e.target.value)} placeholder={tr('ui.projects.search')}
            aria-label={tr('ui.projects.search')} className="hidden h-8 w-[220px] md:block" />
          <DockToStageButton kind="project" />
          <Button size="sm" onClick={() => setCreating(true)}><Plus size={15} strokeWidth={2.2} aria-hidden className="mr-1.5 flex-none" />{tr('ui.projects.newProject')}</Button>
        </PageHeader>
      )}
      <div className="flex-1 overflow-y-auto">
        <div className={cn(
          'mx-auto flex w-full max-w-[1200px] flex-col gap-5',
          embedded ? 'px-4 py-3' : 'px-4 py-4 md:px-6 md:py-5',
        )}>
          {error && <p role="alert" className="text-[12.5px] text-danger-ink">{error}</p>}

          {strip.length > 0 && (
            <section aria-label={tr('ui.projects.needsYou')} className="space-y-2.5">
              <div className="flex items-center gap-2">
                <h2 className="text-[13.5px] font-semibold">{tr('ui.projects.needsYou')}</h2>
                <span className="rounded-md bg-warn/20 px-1.5 font-mono text-[11px] text-warn-ink">{strip.length}</span>
                <span className="text-[12px] text-fg-dim">{tr('ui.projects.acrossProjects')}</span>
              </div>
              <ul className="-mx-4 flex gap-3 overflow-x-auto px-4 pb-1 md:mx-0 md:grid md:grid-cols-3 md:overflow-visible md:px-0">
                {strip.slice(0, STRIP).map((w) => {
                  const p = byId.get(w.project_id || '')!;
                  return (
                    <li key={w.id} className="flex w-[270px] flex-none flex-col gap-2 rounded-xl border border-line border-l-[3px] border-l-warn bg-panel p-3 md:w-auto">
                      <span className="flex min-w-0 items-center gap-1.5 font-mono text-[11px] text-fg-dim">
                        <span className="h-1.5 w-1.5 flex-none rounded-full" style={{ background: projectSwatch(p) }} />
                        <span className="truncate">{p.name}</span>
                      </span>
                      <span className="line-clamp-2 text-[13px] leading-snug">{waitingText(w)}</span>
                      <Button asChild size="sm" variant="outline" className="mt-auto self-start">
                        <Link to={chatHref({ id: w.session_id, kind: 'agent' })}>{w.kind === 'question' ? tr('ui.projects.answer') : tr('ui.projects.review')}</Link>
                      </Button>
                    </li>
                  );
                })}
              </ul>
              {strip.length > STRIP && (
                <p className="font-mono text-[11px] text-fg-dim">{tr('ui.projects.moreWaiting', { n: strip.length - STRIP })}</p>
              )}
            </section>
          )}

          <div className="flex flex-wrap items-center gap-2">
            <div role="tablist" aria-label={tr('ui.projects.show')} className="flex flex-wrap gap-1.5">
              {(['active', 'pinned', 'archived'] as Filter[]).map((f) => (
                <button key={f} role="tab" aria-selected={filter === f} type="button" onClick={() => setFilter(f)}
                  className={cn('min-h-9 rounded-full border px-3 text-[12.5px] md:min-h-7',
                    filter === f ? 'border-fg bg-fg text-bg' : 'border-line bg-panel text-fg-dim hover:text-fg')}>
                  {f === 'active' ? tr('ui.projects.active') : f === 'pinned' ? tr('ui.projects.pinned') : tr('ui.projects.archived')}
                  {f === 'active' && !archived && projects !== null && <span className="ml-1.5 font-mono text-[11px] opacity-70">{count}</span>}
                  {f === 'pinned' && pinnedCount > 0 && <span className="ml-1.5 font-mono text-[11px] opacity-70">{pinnedCount}</span>}
                </button>
              ))}
            </div>
            <Input value={query} onChange={(e) => setQuery(e.target.value)} placeholder={tr('ui.projects.search')}
              aria-label={tr('ui.projects.search')} className="h-10 w-full md:hidden" />
          </div>

          {projects === null && !error ? (
            <LoadingState label={tr('ui.projects.loading')} />
          ) : projects === null ? (
            <ErrorState message={error} onRetry={() => void load()} />
          ) : shown.length === 0 && !query ? (
            <EmptyState
              icon={<ProjectIcon className="h-5 w-5" />}
              title={archived ? tr('ui.projects.noArchived') : filter === 'pinned' ? tr('ui.projects.noPinned') : tr('ui.projects.noProjectsYet')}
              desc={tr('ui.projects.emptyDesc')}
              action={filter === 'active' ? <Button onClick={() => setCreating(true)}>{tr('ui.projects.createFirst')}</Button> : undefined}
            />
          ) : (
            <ul className="flex flex-col gap-2.5">
              {shown.map((p) => (
                <ProjectRow key={p.id} project={p} agentOf={agentOf} devices={devices}
                  onChat={() => navigate(newProjectChatHref(p))}
                  actions={[
                    { label: tr('ui.projects.newChat'), onSelect: () => navigate(newProjectChatHref(p)) },
                    { label: p.pinned ? tr('ui.projects.unpin') : tr('ui.projects.pin'), onSelect: () => void change(p, { pinned: !p.pinned }) },
                    { label: p.archived ? tr('ui.projects.unarchive') : tr('ui.projects.archive'), onSelect: () => void change(p, { archived: !p.archived }) },
                    { label: tr('ui.projects.delete'), danger: true, onSelect: () => void remove(p) },
                  ]} />
              ))}
              {shown.length === 0 && <li className="py-8 text-center text-[13px] text-fg-dim">{tr('ui.projects.noMatches')}</li>}
            </ul>
          )}
        </div>
      </div>
      {creating && (
        <NewProjectDialog onClose={() => setCreating(false)} onCreated={(p) => { setCreating(false); navigate(`/projects/${p.id}`); }} />
      )}
    </div>
  );
}

function ProjectRow({ project: p, agentOf, devices, onChat, actions }: {
  project: Project;
  agentOf: Map<string, Named>;
  devices: PairedDevice[];
  onChat: () => void;
  actions: Parameters<typeof ChatRowMenu>[0]['actions'];
}) {
  const chats = typeof p.chats === 'number' ? p.chats : 0;
  const running = p.running ?? 0;
  const waiting = typeof p.waiting === 'number' ? p.waiting : 0;
  const where = computerLabel(p, devices);
  const team = p.agents.map((id) => agentOf.get(id)).filter(Boolean) as Named[];
  return (
    <li className="group relative flex flex-col gap-3 rounded-xl border border-line border-l-4 bg-panel p-3.5 transition-colors hover:border-fg-dim sm:flex-row sm:flex-wrap sm:items-center sm:gap-x-4 xl:flex-nowrap xl:px-5"
      style={{ borderLeftColor: projectSwatch(p) }}>
      <Link to={`/projects/${p.id}`} className="min-w-0 sm:basis-full xl:min-w-[180px] xl:flex-1 xl:basis-[220px]">
        <span className="flex min-w-0 items-center gap-1.5 pr-10 xl:pr-0">
          <span className="truncate text-[15px] font-semibold group-hover:text-accent-ink">{p.name}</span>
          {p.pinned && <PinIcon aria-label={tr('ui.projects.pinned')} className="h-3 w-3 flex-none text-fg-dim" />}
        </span>
        <span className="mt-0.5 block truncate text-[12.5px] text-fg-dim">
          {p.description || p.instructions.split('\n')[0] || tr('ui.projects.noDescription')}
        </span>
      </Link>
      <div className="flex flex-wrap items-center gap-1.5 xl:w-[160px] xl:flex-none">
        {running > 0 && <StateTag state="running" label={tr('ui.projects.runningCount', { n: running })} />}
        {waiting > 0 && <StateTag state="waiting" label={trn(waiting, 'ui.projects.needYouCount_one', 'ui.projects.needYouCount_other')} />}
        {!running && !waiting && <StateTag state="" label={tr('ui.projects.quiet')} />}
      </div>
      <span className="font-mono text-[11px] text-fg-dim xl:w-[64px] xl:flex-none">{trn(chats, 'ui.projects.chats_one', 'ui.projects.chats_other')}</span>
      <div className="flex min-w-0 items-center gap-3 xl:w-[150px] xl:flex-none xl:flex-col xl:items-start xl:gap-1">
        {team.length > 0 && (
          <span className="flex items-center" title={team.map((a) => a.name).join(', ')}>
            {team.slice(0, 4).map((a, i) => (
              <AgentBadge key={a.id} name={a.name} avatar={a.avatar} className={cn(i > 0 && '-ml-1 ring-2 ring-panel')} />
            ))}
            {team.length > 4 && <span className="ml-1 font-mono text-[10.5px] text-fg-dim">+{team.length - 4}</span>}
            <span className="sr-only">{team.map((a) => a.name).join(', ')}</span>
          </span>
        )}
        <span className="inline-flex min-w-0 items-center gap-1 font-mono text-[11px] text-fg-dim">
          {where.pc ? <PcIcon className="h-3 w-3 flex-none" /> : <BoxIcon className="h-3 w-3 flex-none" />}<span className="truncate">{where.label}</span>
        </span>
      </div>
      <span className="hidden font-mono text-[11px] text-fg-dim 2xl:block 2xl:w-[80px] 2xl:flex-none">{p.last_active ? timeAgo(p.last_active) : ''}</span>
      <div className="flex items-center gap-2 sm:ml-auto xl:ml-0 xl:flex-none">
        <span className="font-mono text-[11px] text-fg-dim 2xl:hidden">{p.last_active ? timeAgo(p.last_active) : ''}</span>
        <span className="grow sm:hidden" />
        {!p.archived && (
          <Button size="sm" variant="outline" onClick={onChat}><Plus size={14} aria-hidden className="mr-1" />{tr('ui.projects.chat')}</Button>
        )}
        <Button asChild size="sm"><Link to={`/projects/${p.id}`}>{tr('ui.projects.open')}</Link></Button>
      </div>
      <div className="absolute right-2 top-2.5 xl:static xl:-mr-2 xl:flex-none">
        <ChatRowMenu compact label={tr('ui.projects.moreFor', { name: p.name })} actions={actions} />
      </div>
    </li>
  );
}
