import { useCallback, useEffect, useMemo, useState, type ReactNode } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router-dom';
import { ArrowLeft, Bot, ListChecks, MessagesSquare, Network, Settings2, Square } from 'lucide-react';
import { api, errorMessage } from '@/lib/api';
import { useResource } from '@/hooks/useResource';
import { Button } from '@/lib/components/ui/button';
import { SwarmCard } from '@/components/SwarmCard';
import MarkdownMessage from '@/components/MarkdownMessage';
import { ErrorState, FilterChips, ListSearch, LoadingState, PageHeader } from '@/components/list-ui';
import { ENDED, costLabel, tokensLabel, type PlanChange, type Swarm, type SwarmWorker, type WorkerStatus } from '@/lib/swarms';
import { modelName, parseServerTime, relativeTime, tookWords } from '@/lib/plain';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

/** One swarm as the list shows it (GET /swarms/overview). */
export interface SwarmRow {
  id: string;
  title: string;
  status: 'planned' | 'starting' | 'running' | 'done' | 'stopped';
  mode: 'fanout' | 'best_of';
  agent_id: string;
  agent_name: string;
  stop_reason: string;
  session_id: string;
  task_id: string;
  run_id: string;
  project_id: string;
  limits: { concurrency?: number; max_workers?: number; token_budget?: number };
  ledger: Ledger;
  started_at: string;
  finished_at: string;
  workers: { name: string; status: WorkerStatus; stalled: boolean; last_step: string }[];
}

interface Ledger {
  total: number; queued: number; running: number; reviewing: number; done: number; failed: number; stopped: number;
  stalled: string[]; tokens: number; budget_tokens: number; cost: number; token_budget: number; finished: boolean;
}

export interface SwarmOverview {
  swarms: SwarmRow[];
  total: number;
  now: { running_swarms: number; planned_swarms: number; working: number; waiting: number; tokens: number; cost: number };
  limits: { per_person: number; concurrency: number; max_workers: number; token_budget: number };
}

type Filter = 'active' | 'finished' | 'all';

const ACTIVE = ['running', 'planned', 'starting'];
const isActive = (s: { status: string }) => ACTIVE.includes(s.status);

const DOT: Record<string, string> = {
  queued: 'bg-line', running: 'bg-accent motion-safe:animate-pulse', reviewing: 'bg-accent motion-safe:animate-pulse',
  done: 'bg-ok', failed: 'bg-danger', stopped: 'bg-fg-dim',
};

function swarmState(s: { status: string; ledger: Ledger }): { label: string; tone: string } {
  if (s.status === 'planned') return { label: tr('ui.swarms.waitingForYou'), tone: 'text-warn-ink border-warn/40' };
  if (s.status === 'running' || s.status === 'starting') {
    return s.ledger.stalled.length
      ? { label: tr('ui.swarms.mayBeStuck'), tone: 'text-warn-ink border-warn/40' }
      : { label: tr('ui.swarms.running'), tone: 'text-accent-ink border-accent/40' };
  }
  if (s.status === 'stopped') return { label: tr('ui.swarms.stopped'), tone: 'text-fg-dim border-line' };
  if (s.ledger.failed && !s.ledger.done) return { label: tr('ui.swarms.failed'), tone: 'text-danger-ink border-danger/40' };
  if (s.ledger.failed) return { label: tr('ui.swarms.doneSomeFailed'), tone: 'text-warn-ink border-warn/40' };
  return { label: tr('ui.swarms.done'), tone: 'text-ok border-ok/40' };
}

const workerWord = (status: string): string => ({
  queued: tr('ui.swarms.wWaiting'), running: tr('ui.swarms.wWorking'), reviewing: tr('ui.swarms.wBeingChecked'),
  done: tr('ui.swarms.done'), failed: tr('ui.swarms.failed'), stopped: tr('ui.swarms.stopped'),
} as Record<string, string>)[status] ?? status;

function seconds(from: string, to: string): number {
  const a = parseServerTime(from);
  if (!a) return 0;
  const b = parseServerTime(to) ?? new Date();
  return Math.max(0, (b.getTime() - a.getTime()) / 1000);
}

/** The tokens a swarm may still spend: the budget counts cache reads and other models at the lead's price. */
function budgetShare(l: Ledger): number {
  return l.token_budget ? Math.min(1, (l.budget_tokens || l.tokens) / l.token_budget) : 0;
}

function Pill({ label, tone }: { label: string; tone: string }) {
  return <span className={cn('flex-none whitespace-nowrap rounded-full border px-2.5 py-0.5 text-[12px]', tone)}>{label}</span>;
}

/** A thin bar with one coloured part per worker state, in order: done, failed, stopped, working. */
function StateBar({ l, className }: { l: Ledger; className?: string }) {
  const parts: [number, string][] = [
    [l.done, 'bg-ok'], [l.failed, 'bg-danger'], [l.stopped, 'bg-fg-dim'], [l.running + l.reviewing, 'bg-accent/60'],
  ];
  return (
    <div role="progressbar" aria-label={tr('ui.swarms.helpersFinished')} aria-valuemin={0} aria-valuemax={l.total}
      aria-valuenow={l.done + l.failed + l.stopped} className={cn('flex h-1.5 overflow-hidden rounded-full bg-panel-2', className)}>
      {l.total > 0 && parts.map(([n, tone], i) => n > 0 && <div key={i} className={tone} style={{ width: `${(n / l.total) * 100}%` }} />)}
    </div>
  );
}

/** "used / of" with a bar; warns from 80 %. */
function Meter({ used, of, label }: { used: number; of: number; label: string }) {
  const share = of ? Math.min(1, used / of) : 0;
  return (
    <div className="min-w-0">
      <div className="flex items-baseline justify-between gap-2 font-mono text-[11px] text-fg-dim">
        <span className="truncate">{label}</span>
        <span className="flex-none">{of ? `${Math.round(share * 100)}%` : ''}</span>
      </div>
      <div className="mt-1 h-1.5 overflow-hidden rounded-full bg-panel-2" role="meter" aria-label={label}
        aria-valuemin={0} aria-valuemax={of || used || 1} aria-valuenow={used}>
        <div className={cn('h-full rounded-full', share >= 1 ? 'bg-danger' : share >= 0.8 ? 'bg-warn' : 'bg-accent')}
          style={{ width: `${of ? share * 100 : 0}%` }} />
      </div>
    </div>
  );
}

function Stat({ label, value, hint, children }: { label: string; value: string; hint?: string; children?: ReactNode }) {
  return (
    <div className="min-w-0 rounded-xl border border-line bg-panel px-3.5 py-3">
      <div className="text-[11.5px] text-fg-dim">{label}</div>
      <div className="mt-0.5 truncate text-[20px] font-semibold tabular-nums tracking-tight">{value}</div>
      {hint && <div className="truncate text-[11.5px] text-fg-dim">{hint}</div>}
      {children && <div className="mt-2">{children}</div>}
    </div>
  );
}

export default function Swarms() {
  const { data, loading, error, refetch } = useResource<SwarmOverview>('/swarms/overview');
  const [params, setParams] = useSearchParams();
  const open = params.get('open');
  const [filter, setFilter] = useState<Filter>('active');
  const [query, setQuery] = useState('');
  const [notice, setNotice] = useState('');
  const [stopping, setStopping] = useState(false);
  const rows = useMemo(() => data?.swarms ?? [], [data]);
  const anyActive = rows.some(isActive);

  // Running swarms change by the second; a quiet page looks again now and then.
  useEffect(() => {
    const timer = window.setInterval(() => refetch({ silent: true }), anyActive ? 3000 : 20000);
    return () => window.clearInterval(timer);
  }, [anyActive, refetch]);

  // The first visit shows everything when nothing is running.
  const [picked, setPicked] = useState(false);
  useEffect(() => {
    if (!picked && data && !anyActive && rows.length) setFilter('all');
  }, [picked, data, anyActive, rows.length]);

  const select = (id: string | null) => {
    const next = new URLSearchParams(params);
    if (id) next.set('open', id); else next.delete('open');
    setParams(next, { replace: !id });
  };

  const q = query.trim().toLowerCase();
  const shown = rows.filter((s) => (filter === 'all' || (filter === 'active' ? isActive(s) : !isActive(s)))
    && (!q || `${s.title} ${s.agent_name} ${s.workers.map((w) => w.name).join(' ')}`.toLowerCase().includes(q)));
  const counts = { active: rows.filter(isActive).length, finished: rows.filter((s) => !isActive(s)).length };
  const now = data?.now;
  const limits = data?.limits;

  const stopEverything = async () => {
    setStopping(true);
    setNotice('');
    try {
      const { data: res } = await api.post<{ stopped: number }>('/swarms/stop-all');
      setNotice(res.stopped === 1 ? tr('ui.swarms.stopped1Job') : tr('ui.swarms.stoppedStoppedJobs', { stopped: res.stopped }));
      await refetch({ silent: true });
    } catch (e) {
      setNotice(errorMessage(e, tr('ui.swarms.couldNotStopThemTry')));
    } finally {
      setStopping(false);
    }
  };

  return (
    <div className="flex h-full min-w-0 flex-1 flex-col overflow-hidden bg-bg text-fg">
      <PageHeader title={tr('ui.swarms.helpers')} subtitle={tr('ui.swarms.everyJobYourAgentsSplit')}>
        {(now?.running_swarms ?? 0) > 0 && (
          <Button type="button" size="sm" variant="outline" disabled={stopping} onClick={() => void stopEverything()}
            className="border-danger/40 text-danger-ink hover:bg-danger/10">
            <Square size={13} aria-hidden className="mr-1.5" /><span className="hidden sm:inline">{tr('ui.swarms.stopAllRunning')}</span><span className="sm:hidden">{tr('ui.swarms.stopAll')}</span>
          </Button>
        )}
        <Link to="/settings/swarms" aria-label={tr('ui.swarms.helperLimits')} title={tr('ui.swarms.helperLimits')}
          className="flex h-10 w-10 items-center justify-center rounded-lg text-fg-dim hover:bg-panel-2 hover:text-fg md:h-8 md:w-8">
          <Settings2 size={17} aria-hidden />
        </Link>
      </PageHeader>
      {loading && !data ? (
        <LoadingState label={tr('ui.swarms.loadingHelpers')} />
      ) : error && !data ? (
        <ErrorState message={error} onRetry={refetch} />
      ) : (
        <div className="flex min-h-0 flex-1">
          <div className={cn('min-h-0 w-full flex-col overflow-y-auto md:flex md:w-[380px] md:flex-none md:border-r md:border-line lg:w-[420px]', open ? 'hidden' : 'flex')}>
            {now && limits && (
              <div className="grid grid-cols-2 gap-2 px-3 pt-3">
                <Stat label={tr('ui.swarms.helpersWorking')} value={`${now.working} / ${limits.per_person}`} hint={now.waiting ? tr('ui.swarms.waitingWaitingForASlot', { waiting: now.waiting }) : tr('ui.swarms.noneWaiting')}>
                  <Meter used={now.working} of={limits.per_person} label={tr('ui.swarms.yourSlotsInUse')} />
                </Stat>
                <Stat label={tr('ui.swarms.runningJobs')} value={String(now.running_swarms)}
                  hint={[tokensLabel(now.tokens) + ' tokens', costLabel(now.cost)].filter(Boolean).join(' · ')} />
              </div>
            )}
            <div className="flex flex-col gap-2 px-3 pb-2 pt-3">
              <FilterChips label={tr('ui.swarms.show')} value={filter} onChange={(f) => { setPicked(true); setFilter(f); }} options={[
                { id: 'active', label: tr('ui.swarms.active'), count: counts.active },
                { id: 'finished', label: tr('ui.swarms.finished'), count: counts.finished },
                { id: 'all', label: tr('ui.swarms.all') },
              ]} />
              {rows.length > 0 && <ListSearch value={query} onChange={setQuery} placeholder={tr('ui.swarms.searchJobsAgentsHelpers')} />}
              {notice && <p role="status" className="text-[12.5px] text-fg-dim">{notice}</p>}
            </div>
            {rows.length === 0 ? (
              <div className="flex flex-col items-start gap-2 px-4 py-6">
                <p className="text-[14px] font-medium">{tr('ui.swarms.noHelperJobsYet')}</p>
                <p className="text-[12.5px] leading-relaxed text-fg-dim">
                  {tr('ui.swarms.whenAnAgentSplitsA')}
                </p>
              </div>
            ) : shown.length === 0 ? (
              <p className="px-4 py-4 text-[12.5px] text-fg-dim">{filter === 'active' && !q ? tr('ui.swarms.nothingIsRunningRightNow') : tr('ui.swarms.nothingMatches')}</p>
            ) : (
              <nav aria-label={tr('ui.swarms.helperJobs')} className="pb-4">
                <ul className="flex flex-col gap-0.5 px-2">
                  {shown.map((s) => <SwarmListRow key={s.id} swarm={s} current={open === s.id} onOpen={() => select(s.id)} />)}
                </ul>
                {data && data.total > rows.length && (
                  <p className="px-4 pt-3 text-[11.5px] text-fg-dim">{tr('ui.swarms.showingTheNewestLengthOf', { length: rows.length, total: data.total })}</p>
                )}
              </nav>
            )}
          </div>
          <main className={cn('min-h-0 min-w-0 flex-1 flex-col', open ? 'flex' : 'hidden md:flex')} aria-label={tr('ui.swarms.helperJob')}>
            {open ? (
              <SwarmDetail key={open} id={open} onBack={() => select(null)} onChanged={() => refetch({ silent: true })} />
            ) : (
              <div className="flex flex-1 flex-col items-center justify-center gap-3 px-6 text-center">
                <span className="flex h-11 w-11 items-center justify-center rounded-xl bg-panel-2 text-fg-dim"><Network size={20} aria-hidden /></span>
                <p className="text-[14px] font-medium">{rows.length ? tr('ui.swarms.pickAJobToSee') : tr('ui.swarms.noHelperJobsYet')}</p>
                <p className="max-w-[420px] text-[12.5px] leading-relaxed text-fg-dim">
                  {tr('ui.swarms.eachJobShowsEveryHelper')}
                </p>
              </div>
            )}
          </main>
        </div>
      )}
    </div>
  );
}

function SwarmListRow({ swarm: s, current, onOpen }: { swarm: SwarmRow; current: boolean; onOpen: () => void }) {
  const state = swarmState(s);
  const l = s.ledger;
  const working = s.workers.find((w) => w.status === 'running' && w.last_step);
  const meta = [
    s.agent_name,
    tr('ui.swarms.doneOfTotal', { done: l.done, total: l.total }),
    tr('ui.swarms.kenslabelTokens', { kensLabel: tokensLabel(l.tokens) }),
    costLabel(l.cost),
    relativeTime(s.started_at),
  ].filter(Boolean).join(' · ');
  return (
    <li>
      <button type="button" aria-current={current ? 'true' : undefined} onClick={onOpen}
        className={cn('flex w-full flex-col gap-1.5 rounded-[9px] px-2.5 py-2.5 text-left', current ? 'bg-panel-2' : 'hover:bg-panel-2/60')}>
        <span className="flex w-full min-w-0 items-center gap-2">
          <span className="min-w-0 flex-1 truncate text-[13.5px] font-medium">{s.title || tr('ui.swarms.untitledJob')}</span>
          <Pill {...state} />
        </span>
        <span className="block w-full truncate text-[12px] text-fg-dim">{meta}</span>
        <span className="flex w-full items-center gap-2">
          <span className="flex min-w-0 flex-1 flex-wrap gap-[3px]" aria-hidden>
            {s.workers.slice(0, 60).map((w) => (
              <span key={w.name} title={`${w.name}: ${workerWord(w.status)}`}
                className={cn('h-2 w-2 rounded-[2px]', w.stalled ? 'bg-warn' : DOT[w.status] ?? 'bg-line')} />
            ))}
            {s.workers.length > 60 && <span className="font-mono text-[10px] text-fg-dim">{`+${s.workers.length - 60}`}</span>}
          </span>
          {l.token_budget > 0 && isActive(s) && (
            <span className="flex-none font-mono text-[10.5px] text-fg-dim">{tr('ui.swarms.roundOfBudget', { round: Math.round(budgetShare(l) * 100) })}</span>
          )}
        </span>
        {working && <span className="block w-full truncate font-mono text-[11px] text-accent-ink">{`${working.name}: ${working.last_step}`}</span>}
      </button>
    </li>
  );
}

function SwarmDetail({ id, onBack, onChanged }: { id: string; onBack: () => void; onChanged: () => void }) {
  const navigate = useNavigate();
  const { data: swarm, loading, error, refetch } = useResource<Swarm & { ledger: Ledger; task_id?: string; limits?: SwarmRow['limits'] }>(`/swarms/${id}`);
  const [busy, setBusy] = useState('');
  const [note, setNote] = useState('');
  const live = swarm?.status === 'running' || swarm?.status === 'planned';

  useEffect(() => {
    if (!live) return;
    const timer = window.setInterval(() => refetch({ silent: true }), 2500);
    return () => window.clearInterval(timer);
  }, [live, refetch]);

  const act = useCallback(async (key: string, fn: () => Promise<unknown>) => {
    setBusy(key);
    setNote('');
    try {
      const result = await fn();
      if (typeof result === 'string' && result) setNote(result);
      await refetch({ silent: true });
      onChanged();
    } catch (e) {
      setNote(errorMessage(e, tr('ui.swarms.thatDidnTWorkTry')));
    } finally {
      setBusy('');
    }
  }, [refetch, onChanged]);

  const stopSwarm = () => act('stop', () => api.post(`/swarms/${id}/stop`));
  const stopWorker = (name: string) => act(`stop:${name}`, () => api.post(`/swarms/${id}/workers/${encodeURIComponent(name)}/stop`));
  const merge = (name: string) => act(`merge:${name}`, async () => {
    const { data } = await api.post<{ message: string }>(`/swarms/${id}/workers/${encodeURIComponent(name)}/merge`);
    return data.message;
  });
  const openChat = (chatId: string) => navigate(`/chat/${encodeURIComponent(chatId)}`);

  if (loading && !swarm) return <LoadingState label={tr('ui.swarms.loadingTheJob')} />;
  if (error && !swarm) return <ErrorState message={error} onRetry={refetch} />;
  if (!swarm) return null;

  const l = swarm.ledger;
  const state = swarmState(swarm);
  const took = seconds(swarm.started_at, swarm.finished_at);
  const atOnce = swarm.limits?.concurrency;

  return (
    <div className="min-h-0 flex-1 overflow-y-auto">
      <div className="mx-auto flex max-w-[980px] flex-col gap-4 px-4 py-4 md:px-6 md:py-5">
        <div className="flex flex-col gap-2">
          <button type="button" onClick={onBack} className="-ml-1 flex min-h-11 items-center gap-1 self-start text-[13px] text-fg-dim hover:text-fg md:hidden">
            <ArrowLeft size={15} aria-hidden />{' '}{tr('ui.swarms.allJobs')}
          </button>
          <div className="flex flex-wrap items-start gap-x-3 gap-y-2">
            <div className="min-w-0 flex-1 basis-[260px]">
              <h2 className="text-[18px] font-semibold leading-snug tracking-tight [overflow-wrap:anywhere]">{swarm.title || tr('ui.swarms.untitledJob')}</h2>
              <p className="mt-0.5 text-[12.5px] text-fg-dim">
                {[
                  swarm.agent_name ? tr('ui.swarms.ledBy', { name: swarm.agent_name }) : '',
                  swarm.mode === 'best_of' ? tr('ui.swarms.bestOf', { total: l.total }) : '',
                  relativeTime(swarm.started_at) ? tr('ui.swarms.startedWhen', { when: relativeTime(swarm.started_at) }) : '',
                  took ? (swarm.finished_at ? tr('ui.swarms.took', { took: tookWords(took) }) : tr('ui.swarms.runningFor', { took: tookWords(took) })) : '',
                ].filter(Boolean).join(' · ')}
              </p>
            </div>
            <Pill {...state} />
          </div>
          <div className="flex flex-wrap gap-1.5">
            {swarm.session_id && (
              <Button type="button" size="sm" variant="outline" onClick={() => openChat(swarm.session_id)}>
                <Bot size={14} aria-hidden className="mr-1.5" />{tr('ui.swarms.openLeadChat')}
              </Button>
            )}
            {swarm.status !== 'planned' && (
              <Button asChild size="sm" variant="outline">
                <Link to={`/board?board=swarm:${encodeURIComponent(swarm.id)}`}><MessagesSquare size={14} aria-hidden className="mr-1.5" />{tr('ui.swarms.messageBoard')}</Link>
              </Button>
            )}
            {swarm.task_id && (
              <Button asChild size="sm" variant="outline">
                <Link to={`/tasks/${encodeURIComponent(swarm.task_id)}`}><ListChecks size={14} aria-hidden className="mr-1.5" />{tr('ui.swarms.openTask')}</Link>
              </Button>
            )}
            {swarm.status === 'running' && (
              <Button type="button" size="sm" variant="outline" disabled={busy === 'stop'} onClick={() => void stopSwarm()}
                className="border-danger/40 text-danger-ink hover:bg-danger/10">
                <Square size={13} aria-hidden className="mr-1.5" />{tr('ui.swarms.stopTheJob')}
              </Button>
            )}
          </div>
          {note && <p role="status" className="text-[12.5px] text-fg-dim">{note}</p>}
          {swarm.stop_reason && swarm.status !== 'running' && (
            <p className="rounded-[10px] border border-line bg-panel px-3 py-2 text-[12.5px] text-fg-dim">{swarm.stop_reason}</p>
          )}
        </div>

        {swarm.status === 'planned' ? (
          <SwarmCard swarm={swarm} onStop={() => stopSwarm()} onStopWorker={(_, name) => stopWorker(name)}
            onStartPlan={(sid, changes: PlanChange[]) => act('start', () => api.post(`/swarms/${sid}/start`, { changes }))}
            onDropPlan={(sid) => act('drop', () => api.post(`/swarms/${sid}/drop`))} />
        ) : (
          <>
            <div className="grid grid-cols-2 gap-2 lg:grid-cols-4">
              <Stat label={tr('ui.swarms.progress')} value={`${l.done} / ${l.total}`}
                hint={[l.failed ? tr('ui.swarms.nFailed', { n: l.failed }) : '', l.stopped ? tr('ui.swarms.nStopped', { n: l.stopped }) : '', l.running + l.reviewing ? tr('ui.swarms.nWorking', { n: l.running + l.reviewing }) : '', l.queued ? tr('ui.swarms.nWaiting', { n: l.queued }) : ''].filter(Boolean).join(' · ') || tr('ui.swarms.allFinished')}>
                <StateBar l={l} />
              </Stat>
              <Stat label={tr('ui.swarms.tokens')} value={tokensLabel(l.tokens)}
                hint={l.token_budget ? tr('ui.swarms.budgetKenslabel', { kensLabel: tokensLabel(l.token_budget) }) : tr('ui.swarms.noBudget')}>
                {l.token_budget > 0 && <Meter used={l.budget_tokens || l.tokens} of={l.token_budget} label={tr('ui.swarms.budgetUsed')} />}
              </Stat>
              <Stat label={tr('ui.swarms.cost')} value={costLabel(l.cost) || '$0.00'} hint={tr('ui.swarms.atListPrices')} />
              <Stat label={tr('ui.swarms.atOnce')} value={atOnce ? String(atOnce) : '–'} hint={swarm.limits?.max_workers ? tr('ui.swarms.upToMaxWorkersHelpers', { max_workers: swarm.limits.max_workers }) : undefined} />
            </div>
            {swarm.judge?.verdict && (
              <div className="rounded-xl border border-line bg-panel px-3.5 py-3 text-[13px]">
                <div className="text-[11.5px] text-fg-dim">{swarm.judge.winner ? tr('ui.swarms.pickedWinner', { winner: swarm.judge.winner }) : tr('ui.swarms.theJudge')}</div>
                <p className="mt-1 whitespace-pre-wrap leading-relaxed">{swarm.judge.verdict}</p>
              </div>
            )}
            <section aria-label={tr('ui.swarms.helpers')}>
              <h3 className="pb-2 text-[10.5px] font-medium uppercase tracking-[.08em] text-fg-dim">{tr('ui.swarms.helpersLength', { length: swarm.workers.length })}</h3>
              <ul className="flex flex-col gap-2">
                {swarm.workers.map((w) => (
                  <WorkerRow key={w.id} swarmId={swarm.id} worker={w} winner={swarm.judge?.winner === w.name} busy={busy}
                    onStop={() => void stopWorker(w.name)} onMerge={() => void merge(w.name)} onOpenChat={openChat} />
                ))}
              </ul>
            </section>
          </>
        )}
      </div>
    </div>
  );
}

function WorkerRow({ swarmId, worker: w, winner, busy, onStop, onMerge, onOpenChat }: {
  swarmId: string; worker: SwarmWorker; winner: boolean; busy: string;
  onStop: () => void; onMerge: () => void; onOpenChat: (chatId: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const [result, setResult] = useState<string | null>(null);
  const [loadingResult, setLoadingResult] = useState(false);
  const working = w.status === 'running' || w.status === 'reviewing';
  const ended = ENDED.includes(w.status);
  const took = w.started_at ? seconds(w.started_at, w.finished_at ?? '') : 0;
  const cap = w.max_tokens ?? 0;
  const model = w.fallback ? '' : modelName(w.model);

  const line = w.status === 'failed' ? (w.error || tr('ui.swarmCard.itFailed'))
    : w.status === 'stopped' ? (w.error || w.stopped_partial || tr('ui.swarms.stopped'))
      : w.status === 'done' ? (w.summary || tr('ui.swarms.done'))
        : w.status === 'queued' ? (w.depends_on.length ? tr('ui.swarmCard.waitsForDependsOn', { depends_on: w.depends_on.join(', ') }) : tr('ui.swarmCard.waitingForAFreeSlot'))
          : w.stalled ? tr('ui.swarmCard.nothingNewForAWhile')
            : w.last_step ? tr('ui.swarmCard.usingLastStep', { last_step: w.last_step }) : tr('ui.swarms.starting');

  const showResult = async () => {
    setOpen((v) => !v);
    if (result !== null || loadingResult) return;
    setLoadingResult(true);
    try {
      const { data } = await api.get<{ text: string }>(`/swarms/${swarmId}/workers/${encodeURIComponent(w.name)}/result`);
      setResult(data.text || '');
    } catch {
      setResult('');
    } finally {
      setLoadingResult(false);
    }
  };

  return (
    <li className={cn('rounded-xl border bg-panel px-3.5 py-3 text-[13px]', winner ? 'border-accent/60' : 'border-line')}>
      <div className="flex flex-wrap items-start gap-x-3 gap-y-2">
        <span aria-hidden className={cn('mt-1.5 h-2.5 w-2.5 flex-none rounded-[3px]', w.stalled && working ? 'bg-warn' : DOT[w.status] ?? 'bg-line')} />
        <div className="min-w-0 flex-1 basis-[220px]">
          <div className="flex flex-wrap items-baseline gap-x-2">
            <span className="font-medium [overflow-wrap:anywhere]">{w.name}</span>
            {winner && <span className="rounded-full bg-accent px-1.5 text-[10px] font-semibold text-accent-foreground">{tr('ui.swarms.picked')}</span>}
            <span className="font-mono text-[11px] text-fg-dim">
              {[w.role || w.agent_name, model, w.effort ? tr('ui.swarmCard.effortValue', { effort: w.effort }) : '', workerWord(w.status)].filter(Boolean).join(' · ')}
            </span>
          </div>
          <p className={cn('mt-0.5 line-clamp-2 text-[12.5px] leading-relaxed', w.status === 'failed' ? 'text-danger-ink' : working ? 'text-fg' : 'text-fg-dim')}>{line}</p>
          {w.cap_warned && working && <p className="mt-0.5 text-[12px] text-warn-ink">{tr('ui.swarms.nearItsKenslabelTokenCap', { kensLabel: tokensLabel(cap) })}</p>}
          {w.cut_short && <p className="mt-0.5 text-[12px] text-warn-ink">{tr('ui.swarms.cutShortItsResultIs')}</p>}
        </div>
        <div className="flex w-full flex-none flex-col gap-1 sm:w-[190px]">
          {cap > 0 ? <Meter used={w.tokens} of={cap} label={tr('ui.swarms.kenslabelOfKenslabel2Cap', { kensLabel: tokensLabel(w.tokens), kensLabel2: tokensLabel(cap) })} />
            : <div className="font-mono text-[11px] text-fg-dim">{tr('ui.swarms.kenslabelTokens', { kensLabel: tokensLabel(w.tokens) })}</div>}
          <div className="font-mono text-[11px] text-fg-dim">{[costLabel(w.cost), took ? tookWords(took) : ''].filter(Boolean).join(' · ')}</div>
        </div>
      </div>
      <div className="mt-2 flex flex-wrap gap-1.5 pl-[22px]">
        {w.status === 'done' && (
          <button type="button" aria-expanded={open} onClick={() => void showResult()} className={small}>{open ? tr('ui.swarms.hideResult') : tr('ui.swarms.showResult')}</button>
        )}
        {w.chat_id && <button type="button" onClick={() => onOpenChat(w.chat_id)} className={small}>{tr('ui.swarms.openItsChat')}</button>}
        {w.status === 'done' && w.branch && w.changed > 0 && !w.merged && (
          <button type="button" disabled={busy === `merge:${w.name}`} onClick={onMerge} className={small}>
            {w.changed === 1 ? tr('ui.swarms.merge1ChangedFile') : tr('ui.swarms.mergeChangedChangedFiles', { changed: w.changed })}
          </button>
        )}
        {w.merged && <span className="self-center font-mono text-[11px] text-ok">{tr('ui.swarms.merged')}</span>}
        {!ended && (
          <button type="button" disabled={busy === `stop:${w.name}`} onClick={onStop} className={cn(small, 'border-danger/40 text-danger-ink hover:bg-danger/10')}>{tr('ui.swarms.stop')}</button>
        )}
      </div>
      {open && (
        <div className="mt-2.5 max-h-[420px] overflow-y-auto rounded-lg border border-line bg-bg px-3 py-2.5 text-[13px]">
          {loadingResult ? <p className="text-fg-dim">{tr('ui.swarms.loading')}</p>
            : result ? <MarkdownMessage content={result} />
              : <p className="text-fg-dim">{w.summary || tr('ui.swarms.noResultWasSaved')}</p>}
        </div>
      )}
    </li>
  );
}

const small = 'inline-flex min-h-9 items-center rounded-md border border-line px-2.5 text-[12px] text-fg-dim transition-colors hover:border-fg-dim hover:text-fg disabled:opacity-50 md:min-h-7';
