import { useEffect, useMemo, useState, type FormEvent } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { Plus, Code2, MessageSquare, Trophy } from 'lucide-react';
import { useResource } from '@/hooks/useResource';
import { errorMessage } from '@/lib/api';
import { arenaApi, defaultContenders, type ArenaOptions, type ArenaSet, type ArenaSummary, type ContenderPick } from '@/lib/arena';
import { Button } from '@/lib/components/ui/button';
import { Input } from '@/lib/components/ui/input';
import { Select } from '@/lib/components/ui/select';
import { Textarea } from '@/lib/components/ui/textarea';
import { PageHeader, LoadingState, ErrorState, ListToolbar, FilterChips } from '@/components/list-ui';
import Leaderboard from '@/components/arena/Leaderboard';
import NewMatchForm, { type MatchPrefill } from '@/components/arena/NewMatchForm';
import ContenderPicker from '@/components/arena/ContenderPicker';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';
import { DockToStageButton } from '@/components/stage/DockToStageButton';

type Tab = 'matches' | 'leaderboard' | 'sets';

function when(stamp: string): string {
  const date = new Date(stamp.includes('T') ? stamp : `${stamp.replace(' ', 'T')}Z`);
  return Number.isNaN(date.getTime()) ? '' : date.toLocaleString(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
}

function statusText(m: ArenaSummary): string {
  if (m.status === 'running') return tr('ui.arena.common.answering');
  if (m.winner === 'tie') return tr('ui.arena.common.tie');
  if (m.winner === 'bad') return tr('ui.arena.bothBad');
  if (m.winner) {
    const name = m.contenders.find((c) => c.label === m.winner)?.name ?? m.winner;
    return tr('ui.arena.nameWon', { name });
  }
  return m.status === 'stopped' ? tr('ui.arena.common.finished') : tr('ui.arena.waitingForYourVote');
}

/** Read a rematch out of sessionStorage, put there by the match page. */
function takePrefill(): MatchPrefill | null {
  try {
    const raw = sessionStorage.getItem('arena.prefill');
    if (!raw) return null;
    sessionStorage.removeItem('arena.prefill');
    return JSON.parse(raw) as MatchPrefill;
  } catch {
    return null;
  }
}

export interface ArenaProps {
  embedded?: boolean;
}

export default function Arena({ embedded = false }: ArenaProps = {}) {
  const [params, setParams] = useSearchParams();
  const [localTab, setLocalTab] = useState<Tab>('matches');
  const [localCreating, setLocalCreating] = useState(false);
  const tab = embedded
    ? localTab
    : ((['matches', 'leaderboard', 'sets'].includes(params.get('tab') ?? '') ? params.get('tab') : 'matches') as Tab);
  const creating = embedded ? localCreating : params.get('new') === '1';
  const [prefill] = useState<MatchPrefill | null>(() => (creating ? takePrefill() : null));
  const options = useResource<ArenaOptions>('/arena/options');
  const matches = useResource<{ matches: ArenaSummary[] }>(tab === 'matches' ? '/arena/matches' : null);

  const setTab = (next: Tab) => {
    if (embedded) {
      setLocalTab(next);
      return;
    }
    const p = new URLSearchParams(params);
    p.set('tab', next);
    setParams(p, { replace: true });
  };
  const setCreating = (on: boolean) => {
    if (embedded) {
      setLocalCreating(on);
      setLocalTab('matches');
      return;
    }
    const p = new URLSearchParams(params);
    if (on) p.set('new', '1');
    else p.delete('new');
    p.set('tab', 'matches');
    setParams(p);
  };

  return (
    <div className="flex h-full min-h-0 flex-col">
      {embedded ? (
        <header className="flex min-h-12 flex-none items-center justify-between gap-2 border-b border-line px-4 py-2">
          <h1 className="truncate text-[15px] font-semibold tracking-tight">{tr('ui.arena.arena')}</h1>
          {!creating && (
            <Button size="sm" onClick={() => setCreating(true)}>
              <Plus size={15} strokeWidth={2.2} aria-hidden />{tr('ui.arena.newMatch')}
            </Button>
          )}
        </header>
      ) : (
        <PageHeader title={tr('ui.arena.arena')} subtitle={tr('ui.arena.giveSeveralAgentsOrModels')}>
          <DockToStageButton kind="arena" sub={tab === 'matches' ? undefined : tab} />
          {!creating && (
            <Button size="sm" onClick={() => setCreating(true)}>
              <Plus size={15} strokeWidth={2.2} aria-hidden />{tr('ui.arena.newMatch')}
            </Button>
          )}
        </PageHeader>
      )}
      <ListToolbar>
        <FilterChips<Tab>
          label={tr('ui.arena.arena')}
          value={tab}
          onChange={setTab}
          options={[
            { id: 'matches', label: tr('ui.arena.matches') },
            { id: 'leaderboard', label: tr('ui.arena.leaderboard') },
            { id: 'sets', label: tr('ui.arena.promptSets') },
          ]}
        />
      </ListToolbar>
      <div className="min-h-0 flex-1 overflow-y-auto">
        <div className={cn('mx-auto w-full max-w-6xl', embedded ? 'px-4 py-3' : 'px-4 py-5 md:px-6')}>
          {tab === 'matches' && (
            <div className={cn('grid gap-6', !embedded && 'lg:grid-cols-[minmax(0,1fr)_320px]')}>
              <div className="min-w-0 space-y-4">
                {creating && options.data && (
                  <NewMatchForm options={options.data} prefill={prefill} onCancel={() => setCreating(false)} />
                )}
                {creating && options.error && <ErrorState message={options.error} onRetry={() => options.refetch()} />}
                <MatchList state={matches} onNew={() => setCreating(true)} creating={creating} />
              </div>
              {!embedded && (
                <aside className="hidden lg:block">
                  <Leaderboard compact />
                </aside>
              )}
            </div>
          )}
          {tab === 'leaderboard' && <Leaderboard />}
          {tab === 'sets' && <PromptSets options={options.data} />}
        </div>
      </div>
    </div>
  );
}

function MatchList({ state, onNew, creating }: {
  state: ReturnType<typeof useResource<{ matches: ArenaSummary[] }>>;
  onNew: () => void;
  creating: boolean;
}) {
  const running = (state.data?.matches ?? []).some((m) => m.status === 'running');
  const { refetch } = state;
  useEffect(() => {
    if (!running) return;
    const timer = window.setInterval(() => void refetch({ silent: true }), 4000);
    return () => window.clearInterval(timer);
  }, [running, refetch]);

  if (state.loading && !state.data) return <LoadingState label={tr('ui.arena.loadingMatches')} />;
  if (state.error) return <ErrorState message={state.error} onRetry={() => state.refetch()} />;
  const list = state.data?.matches ?? [];
  if (!list.length) {
    if (creating) return null;
    return (
      <div className="rounded-[10px] border border-dashed border-line px-6 py-12 text-center">
        <Trophy className="mx-auto mb-3 text-fg-dim" size={28} aria-hidden />
        <p className="text-[15px] font-medium">{tr('ui.arena.noMatchesYet')}</p>
        <p className="mx-auto mt-1 max-w-md text-[13.5px] text-fg-dim">
          {tr('ui.arena.askTwoToFourAgents')}
        </p>
        <Button size="sm" className="mt-4" onClick={onNew}>{tr('ui.arena.startAMatch')}</Button>
      </div>
    );
  }
  return (
    <ul className="divide-y divide-line rounded-[10px] border border-line bg-panel">
      {list.map((m) => (
        <li key={m.id}>
          <Link to={`/arena/${m.id}`} className="flex items-center gap-3 px-4 py-3 hover:bg-panel-2">
            <span className="flex h-8 w-8 flex-none items-center justify-center rounded-lg bg-panel-2 text-fg-dim">
              {m.kind === 'code' ? <Code2 size={16} aria-label={tr('ui.arena.codeMatch')} /> : <MessageSquare size={16} aria-label={tr('ui.arena.answerMatch')} />}
            </span>
            <span className="min-w-0 flex-1">
              <span className="block truncate text-[14px] font-medium">{m.title}</span>
              <span className="block truncate text-[12.5px] text-fg-dim">
                {m.contenders.map((c) => c.name).join(' vs ')} · {when(m.created)}
              </span>
            </span>
            <span
              className={cn(
                'flex-none whitespace-nowrap rounded-full border px-2.5 py-0.5 text-[12px]',
                m.status === 'running' ? 'border-accent/50 text-accent-ink' : !m.winner ? 'border-line text-fg' : 'border-line text-fg-dim',
              )}
            >
              {statusText(m)}
            </span>
          </Link>
        </li>
      ))}
    </ul>
  );
}

function categoryLabel(c: string): string {
  switch (c) {
    case 'code': return tr('ui.arena.common.code');
    case 'writing': return tr('ui.arena.common.writing');
    case 'research': return tr('ui.arena.common.research');
    default: return tr('ui.arena.common.general');
  }
}

/** Saved prompt lists, run as one judged match per prompt. */
function PromptSets({ options }: { options: ArenaOptions | null }) {
  const sets = useResource<{ sets: ArenaSet[] }>('/arena/sets');
  const [editing, setEditing] = useState<ArenaSet | 'new' | null>(null);
  const [running, setRunning] = useState<string>('');
  const anyRunning = (sets.data?.sets ?? []).some((s) => s.last_run?.status === 'running');
  const { refetch } = sets;
  useEffect(() => {
    if (!anyRunning) return;
    const timer = window.setInterval(() => void refetch({ silent: true }), 5000);
    return () => window.clearInterval(timer);
  }, [anyRunning, refetch]);

  const remove = async (set: ArenaSet) => {
    if (!window.confirm(tr('ui.arena.deleteThePromptSetName', { name: set.name }))) return;
    try {
      await arenaApi.removeSet(set.id);
      void sets.refetch({ silent: true });
    } catch (err) {
      window.alert(errorMessage(err, tr('ui.arena.couldNotDeleteTheSet')));
    }
  };

  if (sets.loading && !sets.data) return <LoadingState label={tr('ui.arena.loadingPromptSets')} />;
  if (sets.error) return <ErrorState message={sets.error} onRetry={() => sets.refetch()} />;
  const list = sets.data?.sets ?? [];

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="max-w-xl text-[13.5px] text-fg-dim">
          {tr('ui.arena.keepPromptsYouCareAbout')}
        </p>
        {editing === null && <Button size="sm" variant="outline" onClick={() => setEditing('new')}>{tr('ui.arena.newPromptSet')}</Button>}
      </div>
      {editing !== null && (
        <SetForm
          key={editing === 'new' ? 'new' : editing.id}
          initial={editing === 'new' ? null : editing}
          onDone={() => { setEditing(null); void sets.refetch({ silent: true }); }}
          onCancel={() => setEditing(null)}
        />
      )}
      {!list.length && editing === null && (
        <div className="rounded-[10px] border border-dashed border-line px-6 py-10 text-center text-[13.5px] text-fg-dim">
          {tr('ui.arena.noPromptSetsYet')}
        </div>
      )}
      <ul className="space-y-3">
        {list.map((set) => (
          <li key={set.id} className="rounded-[10px] border border-line bg-panel p-4">
            <div className="flex flex-wrap items-center gap-3">
              <div className="min-w-0 flex-1">
                <p className="truncate text-[14.5px] font-medium">{set.name}</p>
                <p className="text-[12.5px] text-fg-dim">
                  {tr('ui.arena.lengthPromptsCategorylabelValueValue2', { length: set.prompts.length, categoryLabel: categoryLabel(set.category), value: set.last_run?.status === 'running' && tr('ui.arena.runningLengthOfTotal', { length: set.last_run.matches?.length ?? 0, total: set.last_run.total ?? set.prompts.length }), value2: set.last_run?.status === 'done' && tr('ui.arena.lastRunFinishedWhen', { when: when(set.last_run.finished ?? '') }), value3: (set.last_run?.status === 'failed' || set.last_run?.status === 'stopped') && tr('ui.arena.lastRunStoppedError', { error: set.last_run.error ?? '' }) })}
                  {set.last_run?.judge_failed ? <span className="text-danger-ink">{tr('ui.arena.judgeFailedCount', { count: set.last_run.judge_failed })}</span> : null}
                </p>
              </div>
              <Button size="sm" disabled={set.last_run?.status === 'running' || !options} onClick={() => setRunning(running === set.id ? '' : set.id)}>
                {tr('ui.arena.run')}
              </Button>
              <Button size="sm" variant="ghost" onClick={() => setEditing(set)}>{tr('ui.arena.edit')}</Button>
              <Button size="sm" variant="ghost" onClick={() => remove(set)}>{tr('ui.arena.delete')}</Button>
            </div>
            {running === set.id && options && (
              <RunSet set={set} options={options} onDone={() => { setRunning(''); void sets.refetch({ silent: true }); }} />
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}

function SetForm({ initial, onDone, onCancel }: { initial: ArenaSet | null; onDone: () => void; onCancel: () => void }) {
  const [name, setName] = useState(initial?.name ?? '');
  const [category, setCategory] = useState(initial?.category ?? 'general');
  const [prompts, setPrompts] = useState((initial?.prompts ?? []).join('\n'));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const count = useMemo(() => prompts.split('\n').filter((p) => p.trim()).length, [prompts]);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError('');
    try {
      await arenaApi.saveSet({ name: name.trim(), category, prompts: prompts.split('\n').map((p) => p.trim()).filter(Boolean) }, initial?.id);
      onDone();
    } catch (err) {
      setError(errorMessage(err, tr('ui.arena.couldNotSaveTheSet')));
      setBusy(false);
    }
  };

  return (
    <form onSubmit={submit} className="space-y-3 rounded-[10px] border border-line bg-panel p-4" aria-label={tr('ui.arena.promptSet')}>
      <div className="grid gap-3 sm:grid-cols-[minmax(0,1fr)_180px]">
        <Input value={name} onChange={(e) => setName(e.target.value)} placeholder={tr('ui.arena.nameEGSupportReplies')} aria-label={tr('ui.arena.name')} />
        <Select value={category} onChange={(e) => setCategory(e.target.value)} aria-label={tr('ui.arena.category')}>
          {['general', 'code', 'writing', 'research'].map((c) => <option key={c} value={c}>{categoryLabel(c)}</option>)}
        </Select>
      </div>
      <label className="block space-y-1.5">
        <span className="text-[13px] font-medium">{tr('ui.arena.promptsOnePerLineCount', { count })}</span>
        <Textarea value={prompts} onChange={(e) => setPrompts(e.target.value)} rows={6} />
      </label>
      {error && <p role="alert" className="text-[13px] text-danger-ink">{error}</p>}
      <div className="flex justify-end gap-2">
        <Button type="button" size="sm" variant="ghost" onClick={onCancel}>{tr('ui.arena.cancel')}</Button>
        <Button type="submit" size="sm" disabled={busy || !name.trim() || !count}>{tr('ui.arena.save')}</Button>
      </div>
    </form>
  );
}

function RunSet({ set, options, onDone }: { set: ArenaSet; options: ArenaOptions; onDone: () => void }) {
  const [contenders, setContenders] = useState<ContenderPick[]>(() => defaultContenders(options));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  const run = async () => {
    setBusy(true);
    setError('');
    try {
      await arenaApi.runSet(set.id, contenders);
      onDone();
    } catch (err) {
      setError(errorMessage(err, tr('ui.arena.couldNotStartTheRun')));
      setBusy(false);
    }
  };

  return (
    <div className="mt-4 space-y-3 border-t border-line pt-4">
      <ContenderPicker options={options} value={contenders} onChange={setContenders} />
      <p className="text-[12.5px] text-fg-dim">{tr('ui.arena.theAiJudgeNamesShown')}</p>
      {error && <p role="alert" className="text-[13px] text-danger-ink">{error}</p>}
      <div className="flex justify-end">
        <Button size="sm" onClick={run} disabled={busy}>{busy ? tr('ui.arena.starting') : tr('ui.arena.runLengthPrompts', { length: set.prompts.length })}</Button>
      </div>
    </div>
  );
}
