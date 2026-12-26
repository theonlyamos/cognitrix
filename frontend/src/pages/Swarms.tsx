import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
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
import { tr, trn } from '@/lib/i18n';
import { DockToStageButton } from '@/components/stage/DockToStageButton';

/** One swarm as the list shows it (GET /swarms/overview). */
export interface SwarmRow {
  id: string;
  title: string;
  status: 'planned' | 'starting' | 'running' | 'done' | 'partial_failed' | 'failed' | 'stopped';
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
  capped?: number; cut_short?: number;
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
  if (s.status === 'failed' || (s.ledger.failed && !s.ledger.done)) return { label: tr('ui.swarms.failed'), tone: 'text-danger-ink border-danger/40' };
  if (s.status === 'partial_failed' || s.ledger.failed) return { label: tr('ui.swarms.doneSomeFailed'), tone: 'text-warn-ink border-warn/40' };
  return { label: tr('ui.swarms.done'), tone: 'text-ok border-ok/40' };
}

const workerWord = (status: string): string => ({
  queued: tr('ui.swarms.wWaiting'), running: tr('ui.swarms.wWorking'), reviewing: tr('ui.swarms.wBeingChecked'),
  done: tr('ui.swarms.done'), failed: tr('ui.swarms.failed'), stopped: tr('ui.swarms.stopped'),
} as Record<string, string>)[status] ?? status;

/** Seconds from `from` to `to`; only something still running counts up to now when `to` is missing. */
function seconds(from: string, to: string, running: boolean): number {
  const a = parseServerTime(from);
  if (!a) return 0;
  const b = parseServerTime(to) ?? (running ? new Date() : null);
  if (!b) return 0;
  return Math.max(0, (b.getTime() - a.getTime()) / 1000);
}

/** The share of its budget a swarm has spent (above 1 once past it): the budget counts cache reads and other models at the lead's price. */
function budgetShare(l: Ledger): number {
  return l.token_budget ? (l.budget_tokens || l.tokens) / l.token_budget : 0;
}

// Segments of the API's own routes under /swarms/: never a swarm id.
const RESERVED_IDS = ['overview', 'settings', 'models', 'stop-all'];

/** Whether `id` (from ?open=) can name a swarm without reaching another route. */
function isSwarmId(id: string): boolean {
  return id.length > 0 && !RESERVED_IDS.includes(id) && !id.includes('..') && !/[/\\?#\s]/.test(id);
}

type Refetch = (opts?: { silent?: boolean }) => Promise<void>;

/**
 * Looks again `every` ms after the last look finished (never two at once),
 * pauses while the tab is hidden and looks at once when it comes back.
 * `every` null: no polling.
 */
function usePolling(refetch: Refetch, every: number | null) {
  useEffect(() => {
    if (every === null) return;
    let timer: number | undefined;
    let inFlight = false;
    let cancelled = false;
    const schedule = () => {
      window.clearTimeout(timer);
      if (!cancelled && !document.hidden) timer = window.setTimeout(run, every);
    };
    const run = () => {
      if (cancelled || inFlight || document.hidden) return;
      inFlight = true;
      void refetch({ silent: true }).finally(() => {
        inFlight = false;
        schedule();
      });
    };
    const onVisibility = () => {
      window.clearTimeout(timer);
      if (!document.hidden) run();
    };
    schedule();
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [refetch, every]);
}

/** A failed refresh while older data is still on screen. */
function StaleBanner({ message, onRetry }: { message: string; onRetry: () => void }) {
  return (
    <div role="alert" className="flex items-center gap-2 rounded-[10px] border border-warn/40 bg-warn/5 px-3 py-1.5 text-[12px] text-warn-ink">
      <span className="min-w-0 flex-1 truncate" title={message}>{tr('ui.swarms.couldNotRefreshError', { error: message })}</span>
      <button type="button" onClick={onRetry} className={small}>{tr('ui.swarms.retry')}</button>
    </div>
  );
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

/**
 * "used / of" with a bar. Amber from 80 % (at its cap a helper is asked to
 * wrap up), red only once past it. The text shows the real share, over 100 %
 * too; only the bar stops at full.
 */
function Meter({ used, of, label }: { used: number; of: number; label: string }) {
  const share = of > 0 ? used / of : 0;
  const percent = `${Math.round(share * 100)}%`;
  return (
    <div className="min-w-0">
      <div className="flex items-baseline justify-between gap-2 font-mono text-[11px] text-fg-dim">
        <span className="truncate">{label}</span>
        <span className={cn('flex-none', share > 1 && 'text-danger-ink')}>{of > 0 ? percent : ''}</span>
      </div>
      <div className="mt-1 h-1.5 overflow-hidden rounded-full bg-panel-2" role="meter" aria-label={label}
        aria-valuemin={0} aria-valuemax={Math.max(of, used, 1)} aria-valuenow={Math.max(0, used)}
        aria-valuetext={of > 0 ? percent : undefined}>
        <div className={cn('h-full rounded-full', share > 1 ? 'bg-danger' : share >= 0.8 ? 'bg-warn' : 'bg-accent')}
          style={{ width: `${Math.min(1, Math.max(0, share)) * 100}%` }} />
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

export interface SwarmsProps {
  embedded?: boolean;
  swarmId?: string;
  workerName?: string;
}

export default function Swarms({
  embedded = false,
  swarmId: swarmIdProp,
  workerName,
}: SwarmsProps = {}) {
  const { data, loading, error, refetch } = useResource<SwarmOverview>('/swarms/overview');
  const [params, setParams] = useSearchParams();
  const [localOpen, setLocalOpen] = useState<string | null>(() => swarmIdProp ?? null);
  const prevSwarmIdPropRef = useRef<string | undefined>(swarmIdProp);

  useEffect(() => {
    if (!embedded) return;
    if (prevSwarmIdPropRef.current === swarmIdProp) return;
    prevSwarmIdPropRef.current = swarmIdProp;
    setLocalOpen(swarmIdProp || null);
  }, [embedded, swarmIdProp]);

  const open = embedded ? localOpen : (params.get('open') ?? swarmIdProp ?? null);
  const [filter, setFilter] = useState<Filter>('active');
  const [query, setQuery] = useState('');
  const [notice, setNotice] = useState('');
  const [stopping, setStopping] = useState(false);
  const [confirmStop, setConfirmStop] = useState(false);
  // Bumped after Stop all so the open job shows it at once.
  const [refreshTick, setRefreshTick] = useState(0);
  const rows = useMemo(() => data?.swarms ?? [], [data]);
  const anyActive = rows.some(isActive);

  // Running swarms change by the second; a quiet page looks again now and then.
  usePolling(refetch, anyActive ? 3000 : 20000);

  // The first load shows everything when nothing is running. Only the first:
  // later polls must not move the person off the filter they are looking at.
  const defaulted = useRef(false);
  useEffect(() => {
    if (defaulted.current || !data) return;
    defaulted.current = true;
    if (!rows.some(isActive) && rows.length) setFilter('all');
  }, [data, rows]);

  const select = (id: string | null) => {
    if (embedded) {
      setLocalOpen(id);
      return;
    }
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
    setConfirmStop(false);
    setStopping(true);
    setNotice('');
    try {
      const { data: res } = await api.post<{ stopped: number }>('/swarms/stop-all');
      setNotice(trn(res.stopped, 'ui.swarms.stoppedJobs_one', 'ui.swarms.stoppedJobs_other'));
      setRefreshTick((t) => t + 1);
      await refetch({ silent: true });
    } catch (e) {
      setNotice(errorMessage(e, tr('ui.swarms.couldNotStopThemTry')));
    } finally {
      setStopping(false);
    }
  };

  const headerActions = (
    <>
      {(now?.running_swarms ?? 0) > 0 && (confirmStop ? (
        <div role="group" aria-label={tr('ui.swarms.stopEveryRunningJob')} className="flex items-center gap-1.5">
          <span className="hidden text-[12.5px] text-fg-dim sm:inline">{tr('ui.swarms.stopEveryRunningJob')}</span>
          <Button type="button" size="sm" variant="outline" disabled={stopping} onClick={() => void stopEverything()}
            className="border-danger/40 text-danger-ink hover:bg-danger/10">
            {tr('ui.swarms.yesStopAll')}
          </Button>
          <Button type="button" size="sm" variant="outline" onClick={() => setConfirmStop(false)}>{tr('ui.swarms.cancel')}</Button>
        </div>
      ) : (
        <Button type="button" size="sm" variant="outline" disabled={stopping} onClick={() => setConfirmStop(true)}
          className="border-danger/40 text-danger-ink hover:bg-danger/10">
          <Square size={13} aria-hidden className="mr-1.5" /><span className="hidden sm:inline">{tr('ui.swarms.stopAllRunning')}</span><span className="sm:hidden">{tr('ui.swarms.stopAll')}</span>
        </Button>
      ))}
      <Link to="/settings/usage#helpers" aria-label={tr('ui.swarms.helperLimits')} title={tr('ui.swarms.helperLimits')}
        className="flex h-10 w-10 items-center justify-center rounded-lg text-fg-dim hover:bg-panel-2 hover:text-fg md:h-8 md:w-8">
        <Settings2 size={17} aria-hidden />
      </Link>
      {!embedded && <DockToStageButton kind="swarm" id={open ?? undefined} sub={workerName} />}
    </>
  );

  return (
    <div className="flex h-full min-w-0 flex-1 flex-col overflow-hidden bg-bg text-fg">
      {embedded ? (
        <header className="flex min-h-12 flex-none items-center justify-between gap-2 border-b border-line px-4 py-2">
          <h1 className="truncate text-[15px] font-semibold tracking-tight">{tr('ui.swarms.helpers')}</h1>
          <div className="flex flex-none items-center gap-1.5">{headerActions}</div>
        </header>
      ) : (
        <PageHeader title={tr('ui.swarms.helpers')} subtitle={tr('ui.swarms.everyJobYourAgentsSplit')}>
          {headerActions}
        </PageHeader>
      )}
      {loading && !data ? (
        <LoadingState label={tr('ui.swarms.loadingHelpers')} />
      ) : error && !data ? (
        <ErrorState message={error} onRetry={refetch} />
      ) : (
        <div className="flex min-h-0 flex-1">
          <div className={cn(
            'min-h-0 w-full flex-col overflow-y-auto',
            !embedded && 'md:flex md:w-[380px] md:flex-none md:border-r md:border-line lg:w-[420px]',
            open ? 'hidden' : 'flex',
          )}>
            {now && limits && (
              <div className="grid grid-cols-2 gap-2 px-3 pt-3">
                <Stat label={tr('ui.swarms.helpersWorking')} value={`${now.working} / ${limits.per_person}`} hint={now.waiting ? trn(now.waiting, 'ui.swarms.waitingForASlot_one', 'ui.swarms.waitingForASlot_other') : tr('ui.swarms.noneWaiting')}>
                  <Meter used={now.working} of={limits.per_person} label={tr('ui.swarms.yourSlotsInUse')} />
                </Stat>
                <Stat label={tr('ui.swarms.runningJobs')} value={String(now.running_swarms)}
                  hint={[tr('ui.swarms.kenslabelTokens', { kensLabel: tokensLabel(now.tokens) }), costLabel(now.cost)].filter(Boolean).join(' · ')} />
              </div>
            )}
            <div className="flex flex-col gap-2 px-3 pb-2 pt-3">
              {error && data && <StaleBanner message={error} onRetry={() => void refetch({ silent: true })} />}
              <FilterChips label={tr('ui.swarms.show')} value={filter} onChange={setFilter} options={[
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
          <section className={cn('min-h-0 min-w-0 flex-1 flex-col', open ? 'flex' : embedded ? 'hidden' : 'hidden md:flex')} aria-label={tr('ui.swarms.helperJob')}>
            {open ? (
              <SwarmDetail
                key={open}
                id={open}
                embedded={embedded}
                workerName={workerName}
                refreshTick={refreshTick}
                onBack={() => select(null)}
                onChanged={() => void refetch({ silent: true })}
              />
            ) : (
              <div className="flex flex-1 flex-col items-center justify-center gap-3 px-6 text-center">
                <span className="flex h-11 w-11 items-center justify-center rounded-xl bg-panel-2 text-fg-dim"><Network size={20} aria-hidden /></span>
                <p className="text-[14px] font-medium">{rows.length ? tr('ui.swarms.pickAJobToSee') : tr('ui.swarms.noHelperJobsYet')}</p>
                <p className="max-w-[420px] text-[12.5px] leading-relaxed text-fg-dim">
                  {tr('ui.swarms.eachJobShowsEveryHelper')}
                </p>
              </div>
            )}
          </section>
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

type SwarmDetailData = Swarm & { ledger: Ledger; task_id?: string; limits?: SwarmRow['limits'] };

/** The phone's (and embedded pane's) way back to the list; shown above loading and errors too. */
function BackButton({ onBack, embedded }: { onBack: () => void; embedded?: boolean }) {
  return (
    <button
      type="button"
      onClick={onBack}
      className={cn(
        '-ml-1 flex min-h-11 items-center gap-1 self-start text-[13px] text-fg-dim hover:text-fg',
        embedded ? 'md:min-h-7' : 'md:hidden',
      )}
    >
      <ArrowLeft size={15} aria-hidden />{' '}{tr('ui.swarms.allJobs')}
    </button>
  );
}

function SwarmDetail({
  id,
  embedded,
  workerName,
  refreshTick,
  onBack,
  onChanged,
}: {
  id: string;
  embedded?: boolean;
  workerName?: string;
  refreshTick: number;
  onBack: () => void;
  onChanged: () => void;
}) {
  const navigate = useNavigate();
  const valid = isSwarmId(id);
  const path = valid ? `/swarms/${encodeURIComponent(id)}` : null;
  const { data, loading, error, refetch } = useResource<SwarmDetailData>(path);
  // Only a whole swarm is shown; anything else (an error page, a list) is an error.
  const swarm = data && data.ledger && Array.isArray(data.workers) ? data : null;
  const [busy, setBusy] = useState<ReadonlySet<string>>(() => new Set());
  const [note, setNote] = useState('');
  const live = swarm ? isActive(swarm) : false;

  usePolling(refetch, live ? 2500 : null);

  // Stop all on the list page: show what it did here at once.
  const seenTick = useRef(refreshTick);
  useEffect(() => {
    if (seenTick.current === refreshTick) return;
    seenTick.current = refreshTick;
    void refetch({ silent: true });
  }, [refreshTick, refetch]);

  const mark = (key: string, on: boolean) => setBusy((prev) => {
    const next = new Set(prev);
    if (on) next.add(key); else next.delete(key);
    return next;
  });

  // rethrow: the caller shows the error itself (the plan card keeps its edits).
  const act = async (key: string, fn: () => Promise<unknown>, rethrow = false) => {
    mark(key, true);
    setNote('');
    try {
      const result = await fn();
      if (typeof result === 'string' && result) setNote(result);
      await refetch({ silent: true });
      onChanged();
    } catch (e) {
      if (rethrow) throw e;
      setNote(errorMessage(e, tr('ui.swarms.thatDidnTWorkTry')));
    } finally {
      mark(key, false);
    }
  };

  const base = `/swarms/${encodeURIComponent(id)}`;
  const stopSwarm = () => act('stop', () => api.post(`${base}/stop`));
  const stopWorker = (name: string) => act(`stop:${name}`, () => api.post(`${base}/workers/${encodeURIComponent(name)}/stop`));
  const merge = (name: string) => act(`merge:${name}`, async () => {
    const { data: res } = await api.post<{ message: string }>(`${base}/workers/${encodeURIComponent(name)}/merge`);
    return res.message;
  });
  const openChat = (chatId: string) => navigate(`/chat/${encodeURIComponent(chatId)}`);

  const problem = !valid ? tr('ui.swarms.thereIsNoSuchJob')
    : error && !swarm ? error
      : !loading && data && !swarm ? tr('ui.swarms.couldNotReadThisJob') : '';
  if (problem || !swarm) {
    return (
      <div className="flex min-h-0 flex-1 flex-col px-4 py-4 md:px-6">
        <BackButton onBack={onBack} embedded={embedded} />
        {problem ? <ErrorState message={problem} onRetry={() => void refetch()} />
          : loading ? <LoadingState label={tr('ui.swarms.loadingTheJob')} /> : null}
      </div>
    );
  }

  const l = swarm.ledger;
  const state = swarmState(swarm);
  const planned = swarm.status === 'planned';
  const took = planned ? 0 : seconds(swarm.started_at, swarm.finished_at, swarm.status === 'running' || swarm.status === 'starting');
  const atOnce = swarm.limits?.concurrency;

  return (
    <div className="min-h-0 flex-1 overflow-y-auto">
      <div className={cn('mx-auto flex max-w-[980px] flex-col gap-4', embedded ? 'px-4 py-3' : 'px-4 py-4 md:px-6 md:py-5')}>
        <div className="flex flex-col gap-2">
          <BackButton onBack={onBack} embedded={embedded} />
          {error && <StaleBanner message={error} onRetry={() => void refetch({ silent: true })} />}
          <div className="flex flex-wrap items-start gap-x-3 gap-y-2">
            <div className="min-w-0 flex-1 basis-[260px]">
              <h2 className="text-[18px] font-semibold leading-snug tracking-tight [overflow-wrap:anywhere]">{swarm.title || tr('ui.swarms.untitledJob')}</h2>
              <p className="mt-0.5 text-[12.5px] text-fg-dim">
                {[
                  swarm.agent_name ? tr('ui.swarms.ledBy', { name: swarm.agent_name }) : '',
                  swarm.mode === 'best_of' ? tr('ui.swarms.bestOf', { total: l.total }) : '',
                  !planned && relativeTime(swarm.started_at) ? tr('ui.swarms.startedWhen', { when: relativeTime(swarm.started_at) }) : '',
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
              <Button type="button" size="sm" variant="outline" disabled={busy.has('stop')} onClick={() => void stopSwarm()}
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

        {planned ? (
          <SwarmCard swarm={swarm} onStop={() => stopSwarm()} onStopWorker={(_, name) => stopWorker(name)}
            onStartPlan={(sid, changes: PlanChange[]) => act('start', () => api.post(`/swarms/${encodeURIComponent(sid)}/start`, { changes }), true)}
            onDropPlan={(sid) => act('drop', () => api.post(`/swarms/${encodeURIComponent(sid)}/drop`), true)} />
        ) : (
          <>
            <div className="grid grid-cols-2 gap-2 lg:grid-cols-4">
              <Stat label={tr('ui.swarms.progress')} value={`${l.done} / ${l.total}`}
                hint={[l.failed ? trn(l.failed, 'ui.swarms.nFailed_one', 'ui.swarms.nFailed_other') : '', l.stopped ? trn(l.stopped, 'ui.swarms.nStopped_one', 'ui.swarms.nStopped_other') : '', l.running + l.reviewing ? tr('ui.swarms.nWorking', { n: l.running + l.reviewing }) : '', l.queued ? tr('ui.swarms.nWaiting', { n: l.queued }) : ''].filter(Boolean).join(' · ') || tr('ui.swarms.allFinished')}>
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
                  <WorkerRow
                    key={w.id}
                    swarmId={swarm.id}
                    worker={w}
                    winner={swarm.judge?.winner === w.name}
                    highlighted={Boolean(workerName && w.name === workerName)}
                    busy={busy}
                    onStop={() => void stopWorker(w.name)}
                    onMerge={() => void merge(w.name)}
                    onOpenChat={openChat}
                  />
                ))}
              </ul>
            </section>
          </>
        )}
      </div>
    </div>
  );
}

function WorkerRow({ swarmId, worker: w, winner, highlighted = false, busy, onStop, onMerge, onOpenChat }: {
  swarmId: string; worker: SwarmWorker; winner: boolean; highlighted?: boolean; busy: ReadonlySet<string>;
  onStop: () => void; onMerge: () => void; onOpenChat: (chatId: string) => void;
}) {
  const rowRef = useRef<HTMLLIElement>(null);
  const [open, setOpen] = useState(false);
  const [result, setResult] = useState<string | null>(null);
  const [resultError, setResultError] = useState('');
  const [loadingResult, setLoadingResult] = useState(false);
  const [fullLine, setFullLine] = useState(false);

  useEffect(() => {
    if (!highlighted) return;
    rowRef.current?.scrollIntoView?.({ block: 'center' });
  }, [highlighted]);
  const working = w.status === 'running' || w.status === 'reviewing';
  const ended = ENDED.includes(w.status);
  const took = w.started_at ? seconds(w.started_at, w.finished_at ?? '', working) : 0;
  const cap = w.max_tokens ?? 0;
  const model = w.fallback ? '' : modelName(w.model);

  const line = w.status === 'failed' ? (w.error || tr('ui.swarmCard.itFailed'))
    : w.status === 'stopped' ? (w.error || w.stopped_partial || tr('ui.swarms.stopped'))
      : w.status === 'done' ? (w.summary || tr('ui.swarms.done'))
        : w.status === 'queued' ? (w.depends_on.length ? tr('ui.swarmCard.waitsForDependsOn', { depends_on: w.depends_on.join(', ') }) : tr('ui.swarmCard.waitingForAFreeSlot'))
          : w.stalled ? tr('ui.swarmCard.nothingNewForAWhile')
            : w.last_step ? tr('ui.swarmCard.usingLastStep', { last_step: w.last_step }) : tr('ui.swarms.starting');

  // Only the stopped part's last words can run long; let them be read in full.
  const partial = w.status === 'stopped' && !w.error && !!w.stopped_partial;

  const loadResult = async () => {
    if (loadingResult) return;
    setLoadingResult(true);
    setResultError('');
    try {
      const { data } = await api.get<{ text: string }>(`/swarms/${encodeURIComponent(swarmId)}/workers/${encodeURIComponent(w.name)}/result`);
      setResult(data.text || '');
    } catch (e) {
      // Not cached: the next open (or Retry) asks again.
      setResultError(errorMessage(e, tr('ui.swarms.couldNotLoadTheResult')));
    } finally {
      setLoadingResult(false);
    }
  };
  const showResult = () => {
    const opening = !open;
    setOpen(opening);
    if (opening && result === null) void loadResult();
  };

  return (
    <li ref={rowRef} className={cn('rounded-xl border bg-panel px-3.5 py-3 text-[13px]', winner || highlighted ? 'border-accent/60' : 'border-line')}>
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
          <p className={cn('mt-0.5 text-[12.5px] leading-relaxed', partial && fullLine ? 'whitespace-pre-wrap [overflow-wrap:anywhere]' : 'line-clamp-2', w.status === 'failed' ? 'text-danger-ink' : working ? 'text-fg' : 'text-fg-dim')}>{line}</p>
          {partial && (
            <button type="button" aria-expanded={fullLine} onClick={() => setFullLine((v) => !v)} className="mt-0.5 text-[12px] text-fg-dim underline-offset-2 hover:text-fg hover:underline">
              {fullLine ? tr('ui.swarms.showLess') : tr('ui.swarms.showAll')}
            </button>
          )}
          {w.fallback && <p className="mt-0.5 text-[12px] text-warn-ink [overflow-wrap:anywhere]">{tr('ui.swarmCard.fellBack', { why: w.fallback })}</p>}
          {!w.fallback && w.instead_of && <p className="mt-0.5 text-[12px] text-fg-dim [overflow-wrap:anywhere]">{tr('ui.swarmCard.instead', { model: modelName(w.model), why: w.instead_of })}</p>}
          {!w.cut_short && w.cap_warned && <p className="mt-0.5 text-[12px] text-warn-ink">{tr('ui.swarms.reachedItsKenslabelTokenCap', { kensLabel: tokensLabel(cap) })}</p>}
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
          <button type="button" aria-expanded={open} onClick={showResult} className={small}>{open ? tr('ui.swarms.hideResult') : tr('ui.swarms.showResult')}</button>
        )}
        {w.chat_id && <button type="button" onClick={() => onOpenChat(w.chat_id)} className={small}>{tr('ui.swarms.openItsChat')}</button>}
        {w.status === 'done' && w.branch && w.changed > 0 && !w.merged && (
          <button type="button" disabled={busy.has(`merge:${w.name}`)} onClick={onMerge} className={small}>
            {trn(w.changed, 'ui.swarmCard.mergeChangedFiles_one', 'ui.swarmCard.mergeChangedFiles_other')}
          </button>
        )}
        {w.merged && <span className="self-center font-mono text-[11px] text-ok">{tr('ui.swarms.merged')}</span>}
        {!ended && (
          <button type="button" disabled={busy.has(`stop:${w.name}`)} onClick={onStop} className={cn(small, 'border-danger/40 text-danger-ink hover:bg-danger/10')}>{tr('ui.swarms.stop')}</button>
        )}
      </div>
      {open && (
        <div className="mt-2.5 max-h-[420px] overflow-y-auto rounded-lg border border-line bg-bg px-3 py-2.5 text-[13px]">
          {loadingResult ? <p className="text-fg-dim">{tr('ui.swarms.loading')}</p>
            : resultError ? (
              <div role="alert" className="flex flex-wrap items-center gap-2 text-danger-ink">
                <span className="min-w-0 flex-1">{resultError}</span>
                <button type="button" onClick={() => void loadResult()} className={small}>{tr('ui.swarms.retry')}</button>
              </div>
            )
            : result ? <MarkdownMessage content={result} />
              : <p className="text-fg-dim">{w.summary || tr('ui.swarms.noResultWasSaved')}</p>}
        </div>
      )}
    </li>
  );
}

const small = 'inline-flex min-h-9 items-center rounded-md border border-line px-2.5 text-[12px] text-fg-dim transition-colors hover:border-fg-dim hover:text-fg disabled:opacity-50 md:min-h-7';
