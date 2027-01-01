import { useCallback, useEffect, useState } from 'react';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';
import { fmtThought } from '@/components/ThinkingBlock';
import { RunChecklist } from '@/components/RunChecklist';
import { RunLivePreview } from '@/components/RunLivePreview';
import type { RunPreviewState, RunStep } from '@/lib/toolSummary';
import { hasRunHeader, type TurnRun } from '@/lib/turnRuns';

/** When each live run started (by turn), so a redraw keeps counting from there. */
const runStarts = new Map<string, number>();

/** When a live run started: the person's message when its time is known,
 * else when the run was first seen live. */
const runStart = (key: string, startedAt?: string) => {
  const sent = startedAt ? new Date(startedAt).getTime() : NaN;
  if (Number.isFinite(sent) && sent <= Date.now()) return sent;
  let started = runStarts.get(key);
  if (started === undefined) {
    started = Date.now();
    runStarts.set(key, started);
    // Only live runs need one; keep the map small.
    if (runStarts.size > 50) runStarts.delete(runStarts.keys().next().value as string);
  }
  return started;
};

/** Time counted up while the turn runs (mirrors useThinkingClock). */
export function useRunClock(live: boolean, key: string, startedAt?: string) {
  const [ms, setMs] = useState(() => (live ? Date.now() - runStart(key, startedAt) : 0));
  useEffect(() => {
    if (!live) return;
    const from = runStart(key, startedAt);
    const tick = () => setMs(Date.now() - from);
    tick();
    const id = window.setInterval(tick, 1000);
    return () => window.clearInterval(id);
  }, [live, key, startedAt]);
  return live ? ms : 0;
}

const humanizeTool = (name: string) => name.replace(/_/g, ' ');

/** "Working…", then "Working · 12m 04s", with a live gist or the running tool + subtitle. */
export const workingLabel = (ms: number, tool?: string, subtitle?: string, gist?: string) => {
  const head = ms >= 1000 ? tr('ui.chatMessageRow.workingFor', { time: fmtThought(ms) }) : tr('ui.chatMessageRow.working');
  const cleanGist = gist?.trim();
  if (cleanGist) return `${head} · ${cleanGist}`;
  if (tool && subtitle) return `${head} · ${humanizeTool(tool)} · ${subtitle}`;
  if (tool) return `${head} · ${humanizeTool(tool)}`;
  return head;
};

/** "Worked for 3m 05s", with "· failed" or "· stopped" when it didn't finish. */
export const workedLabel = (run: Pick<TurnRun, 'durationMs' | 'failed' | 'stopped'>) => {
  const time = fmtThought(run.durationMs ?? 0);
  if (run.failed) return tr('ui.chatMessageRow.workedForFailed', { time });
  if (run.stopped) return tr('ui.chatMessageRow.workedForStopped', { time });
  return tr('ui.chatMessageRow.workedFor', { time });
};

/** Which finished runs the person opened, by run key. Live runs are always open. */
export function useRunFolds() {
  const [opened, setOpened] = useState<ReadonlySet<string>>(() => new Set());
  const toggle = useCallback((key: string) => {
    setOpened((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }, []);
  /** Whether a run's tool steps and thinking blocks are folded away. */
  const folded = useCallback((run: TurnRun | undefined) => !!run && !run.live && hasRunHeader(run) && !opened.has(run.key), [opened]);
  return { folded, toggle };
}

export interface RunHeaderProps {
  run: TurnRun;
  folded: boolean;
  onToggle: (key: string) => void;
  className?: string;
  gist?: string;
  steps?: RunStep[];
  preview?: RunPreviewState | null;
  onDismissPreview?: () => void;
}

/**
 * One quiet line above a turn the agent worked through with tools: a live
 * clock while it runs, then how long it worked. Once finished a press folds
 * the turn's tool steps and thinking away or brings them back.
 */
export function RunHeader({
  run,
  folded,
  onToggle,
  className,
  gist,
  steps,
  preview,
  onDismissPreview,
}: RunHeaderProps) {
  const counted = useRunClock(run.live, run.key, run.startedAt);
  if (!hasRunHeader(run)) return null;
  const wrap = cn('mx-auto w-full max-w-3xl px-4 pt-1 sm:px-6', className);
  const displaySteps = steps ?? run.latestSteps;
  if (run.live) {
    const liveLabel = workingLabel(counted, run.runningTool, run.runningToolSubtitle, gist);
    return (
      <div className={wrap} data-run-header="live">
        <div className="inline-flex min-h-11 max-w-full items-center gap-2 text-[13px] text-fg-dim md:min-h-0">
          <span aria-hidden className="think-bars shrink-0"><i /><i /><i /><i /></span>
          <span className="min-w-0 truncate tabular-nums" title={liveLabel}>
            {liveLabel}
          </span>
        </div>
        {displaySteps && displaySteps.length > 0 && (
          <RunChecklist steps={displaySteps} live className="mt-1.5" />
        )}
        {preview?.image && (
          <RunLivePreview preview={preview} live onDismiss={onDismissPreview} className="mt-2" />
        )}
      </div>
    );
  }
  const open = !folded;
  return (
    <div className={wrap} data-run-header="done">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => onToggle(run.key)}
        className="inline-flex min-h-11 items-center gap-2 text-[13px] text-fg-dim transition-colors hover:text-fg md:min-h-0"
        title={open ? tr('ui.chatMessageRow.hideSteps') : tr('ui.chatMessageRow.showSteps')}
      >
        <svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z" /></svg>
        <span className="tabular-nums">{workedLabel(run)}</span>
        <svg aria-hidden="true" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" className={cn('transition-transform', open && 'rotate-90')}><path d="m9 18 6-6-6-6" /></svg>
      </button>
      {open && displaySteps && displaySteps.length > 0 && (
        <RunChecklist steps={displaySteps} live={false} className="mt-1.5" />
      )}
    </div>
  );
}
