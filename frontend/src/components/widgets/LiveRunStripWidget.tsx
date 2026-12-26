import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { Square } from 'lucide-react';
import { resolveSafeApiEndpoint } from '@/components/widgets/AuthSecretCardWidget';
import { api, errorMessage } from '@/lib/api';
import { isSafeInternalRoute, type InlineWidgetPayload, type StageLink } from '@/lib/uiActions';
import { cn } from '@/lib/utils';

type LiveEntityKind = 'swarm' | 'task_run' | 'meeting' | 'hosted_app';

const POLL_MS = 2500;
const LIVE_RUN_ENDPOINT_PREFIXES = ['/swarms/', '/tasks/', '/meetings/', '/hosted-apps/'] as const;

function getHttpStatus(err: unknown): number | undefined {
  if (!err || typeof err !== 'object') return undefined;
  const e = err as { response?: { status?: number }; status?: number };
  return e.response?.status ?? e.status;
}

function clampPercent(raw: number): number {
  if (!Number.isFinite(raw)) return 0;
  return Math.max(0, Math.min(100, Math.round(raw)));
}

const TERMINAL_STATES = new Set([
  'completed',
  'done',
  'failed',
  'error',
  'stopped',
  'cancelled',
  'canceled',
  'ended',
  'partial_failed',
  'asleep',
]);

const isRecord = (v: unknown): v is Record<string, unknown> =>
  Boolean(v) && typeof v === 'object' && !Array.isArray(v);

function str(v: unknown): string {
  return typeof v === 'string' ? v.trim() : '';
}

function normalizeEntityKind(raw: unknown): LiveEntityKind {
  const k = str(raw).toLowerCase();
  if (k === 'task' || k === 'task_run') return 'task_run';
  if (k === 'meeting') return 'meeting';
  if (k === 'app' || k === 'hosted_app') return 'hosted_app';
  return 'swarm';
}

export function isTerminalRunStatus(status: unknown): boolean {
  const s = str(status).toLowerCase();
  return s !== '' && TERMINAL_STATES.has(s);
}

interface EntityEndpoints {
  pollUrl: string | null;
  stopUrl: string | null;
  defaultStageLink: StageLink | null;
}

function bindTaskRunStopUrl(url: string, runId: string): string {
  if (!runId) return url;
  const hashIdx = url.indexOf('#');
  const beforeHash = hashIdx >= 0 ? url.slice(0, hashIdx) : url;
  const hash = hashIdx >= 0 ? url.slice(hashIdx) : '';
  const queryIdx = beforeHash.indexOf('?');
  const path = queryIdx >= 0 ? beforeHash.slice(0, queryIdx) : beforeHash;
  const query = queryIdx >= 0 ? beforeHash.slice(queryIdx + 1) : '';

  if (!/^\/tasks\/[^/]+\/cancel$/.test(path)) {
    return url;
  }

  const params = new URLSearchParams(query);
  if (params.has('run_id')) {
    return url;
  }

  const param = `run_id=${encodeURIComponent(runId)}`;
  const nextQuery = query
    ? query.endsWith('&')
      ? `${query}${param}`
      : `${query}&${param}`
    : param;
  return `${path}?${nextQuery}${hash}`;
}

function resolveEntityEndpoints(
  kind: LiveEntityKind,
  data: Record<string, unknown>,
  target?: string,
): EntityEndpoints {
  const customPoll = resolveSafeApiEndpoint(data.endpoint, LIVE_RUN_ENDPOINT_PREFIXES);
  const customStop = resolveSafeApiEndpoint(data.stop_endpoint, LIVE_RUN_ENDPOINT_PREFIXES);

  if (kind === 'swarm') {
    const swarmId = str(data.swarm_id) || str(data.entity_id) || str(data.id) || str(target);
    return {
      pollUrl: customPoll ?? (swarmId ? `/swarms/${encodeURIComponent(swarmId)}` : null),
      stopUrl: customStop ?? (swarmId ? `/swarms/${encodeURIComponent(swarmId)}/stop` : null),
      defaultStageLink: swarmId
        ? {
            label: 'Open in Stage', // i18n-ignore
            route: `/swarms?open=${encodeURIComponent(swarmId)}`,
            stage: { kind: 'swarm', id: swarmId },
          }
        : {
            label: 'Open in Stage', // i18n-ignore
            route: '/swarms',
            stage: { kind: 'swarm' },
          },
    };
  }

  if (kind === 'task_run') {
    const taskId = str(data.task_id) || str(data.entity_id) || str(data.id) || str(target);
    const runId = str(data.run_id);
    const pollUrl =
      customPoll
      ?? (taskId && runId
        ? `/tasks/${encodeURIComponent(taskId)}/runs/${encodeURIComponent(runId)}`
        : taskId
          ? `/tasks/${encodeURIComponent(taskId)}`
          : null);
    const defaultStopUrl = taskId
      ? runId
        ? `/tasks/${encodeURIComponent(taskId)}/cancel?run_id=${encodeURIComponent(runId)}`
        : `/tasks/${encodeURIComponent(taskId)}/cancel`
      : null;
    const stopUrl = customStop ? bindTaskRunStopUrl(customStop, runId) : defaultStopUrl;
    return {
      pollUrl,
      stopUrl,
      defaultStageLink: taskId
        ? {
            label: 'Open in Stage', // i18n-ignore
            route: runId
              ? `/tasks/${encodeURIComponent(taskId)}?run=${encodeURIComponent(runId)}`
              : `/tasks/${encodeURIComponent(taskId)}`,
            stage: runId ? { kind: 'task', id: taskId, runId } : { kind: 'task', id: taskId },
          }
        : {
            label: 'Open in Stage', // i18n-ignore
            route: '/tasks',
            stage: { kind: 'task' },
          },
    };
  }

  if (kind === 'meeting') {
    const meetingId = str(data.meeting_id) || str(data.entity_id) || str(data.id) || str(target);
    return {
      pollUrl: customPoll ?? (meetingId ? `/meetings/${encodeURIComponent(meetingId)}` : null),
      stopUrl: customStop ?? (meetingId ? `/meetings/${encodeURIComponent(meetingId)}/leave` : null),
      defaultStageLink: meetingId
        ? {
            label: 'Open in Stage', // i18n-ignore
            route: `/meetings?open=${encodeURIComponent(meetingId)}`,
            stage: { kind: 'meeting', id: meetingId },
          }
        : {
            label: 'Open in Stage', // i18n-ignore
            route: '/meetings',
            stage: { kind: 'meeting' },
          },
    };
  }

  const appRef =
    str(data.app_id)
    || str(data.hosted_app_id)
    || str(data.slug)
    || str(data.entity_id)
    || str(data.id)
    || str(target);
  return {
    pollUrl: customPoll ?? (appRef ? `/hosted-apps/${encodeURIComponent(appRef)}` : null),
    stopUrl: customStop ?? (appRef ? `/hosted-apps/${encodeURIComponent(appRef)}/stop` : null),
    defaultStageLink: appRef
      ? {
          label: 'Open in Stage', // i18n-ignore
          route: `/apps/${encodeURIComponent(appRef)}`,
          stage: { kind: 'hosted_app', id: appRef },
        }
      : {
          label: 'Open in Stage', // i18n-ignore
          route: '/apps',
          stage: { kind: 'hosted_app' },
        },
  };
}

function computeProgress(
  kind: LiveEntityKind,
  payload: Record<string, unknown>,
  status: string,
): { percent: number; summary: string } {
  const explicitSummary = str(payload.summary) || str(payload.progress_label);
  const rawProgress = payload.progress;
  const numericProgress =
    typeof rawProgress === 'number' && Number.isFinite(rawProgress)
      ? rawProgress <= 1 && rawProgress > 0
        ? clampPercent(rawProgress * 100)
        : clampPercent(rawProgress)
      : typeof payload.percent === 'number' && Number.isFinite(payload.percent)
        ? clampPercent(payload.percent)
        : null;

  if (kind === 'swarm' && isRecord(payload.ledger)) {
    const totalRaw = Number(payload.ledger.total ?? 0);
    const doneRaw = Number(payload.ledger.done ?? 0);
    const failedRaw = Number(payload.ledger.failed ?? 0);
    const stoppedRaw = Number(payload.ledger.stopped ?? 0);
    const total = Number.isFinite(totalRaw) && totalRaw > 0 ? totalRaw : 0;
    const done = Number.isFinite(doneRaw) && doneRaw > 0 ? doneRaw : 0;
    const failed = Number.isFinite(failedRaw) && failedRaw > 0 ? failedRaw : 0;
    const stopped = Number.isFinite(stoppedRaw) && stoppedRaw > 0 ? stoppedRaw : 0;
    const ended = done + failed + stopped;
    const pct = total > 0 ? clampPercent((ended / total) * 100) : isTerminalRunStatus(status) ? 100 : 0;
    const summaryParts = [`${done} of ${total} done`];
    if (failed > 0) summaryParts.push(`${failed} failed`); // i18n-ignore
    if (stopped > 0) summaryParts.push(`${stopped} stopped`); // i18n-ignore
    return {
      percent: clampPercent(numericProgress ?? pct),
      summary: explicitSummary || summaryParts.join(', '),
    };
  }

  if (kind === 'task_run' && Array.isArray(payload.plan) && payload.plan.length > 0) {
    const total = payload.plan.length;
    const finished = payload.plan.filter(
      (s) => isRecord(s) && isTerminalRunStatus(s.status),
    ).length;
    const pct = clampPercent((finished / total) * 100);
    return {
      percent: clampPercent(numericProgress ?? pct),
      summary: explicitSummary || `${finished} of ${total} steps`,
    };
  }

  if (kind === 'meeting') {
    const progressText = typeof rawProgress === 'string' ? rawProgress.trim() : '';
    const pct = clampPercent(numericProgress ?? (isTerminalRunStatus(status) ? 100 : 50));
    return {
      percent: pct,
      summary: explicitSummary || progressText || status || 'live',
    };
  }

  const fallbackPct = clampPercent(
    numericProgress
    ?? (status === 'completed' || status === 'done'
      ? 100
      : isTerminalRunStatus(status)
        ? 0
        : 45),
  );
  return {
    percent: fallbackPct,
    summary: explicitSummary || (typeof rawProgress === 'string' ? rawProgress.trim() : '') || status,
  };
}

function isDocumentHidden(): boolean {
  if (typeof document === 'undefined') return false;
  return document.visibilityState === 'hidden' || Boolean(document.hidden);
}

function StageLinkControl({
  link,
  onOpenStage,
}: {
  link: StageLink;
  onOpenStage?: (stage: Record<string, unknown>, link: StageLink) => void;
}) {
  const cls =
    'inline-flex min-h-[44px] items-center text-[12px] font-medium text-accent-ink underline-offset-2 hover:underline sm:min-h-0';
  if (link.stage && onOpenStage) {
    return (
      <button type="button" onClick={() => onOpenStage(link.stage!, link)} className={cls}>
        {link.label}
      </button>
    );
  }
  if (link.route && isSafeInternalRoute(link.route)) {
    return (
      <Link to={link.route} className={cls}>
        {link.label}
      </Link>
    );
  }
  return null;
}

export interface LiveRunStripWidgetProps {
  widget: InlineWidgetPayload;
  onOpenStage?: (stage: Record<string, unknown>, link: StageLink) => void;
}

export function LiveRunStripWidget({ widget, onOpenStage }: LiveRunStripWidgetProps) {
  const data = useMemo(() => (isRecord(widget.data) ? widget.data : {}), [widget.data]);
  const entityKind = useMemo(() => normalizeEntityKind(data.entity_kind), [data.entity_kind]);
  const canEdit = widget.can_edit !== false;
  const endpoints = useMemo(
    () => resolveEntityEndpoints(entityKind, data, widget.target),
    [entityKind, data, widget.target],
  );

  const [snapshot, setSnapshot] = useState<Record<string, unknown>>(() => data);
  const [stopping, setStopping] = useState(false);
  const [pollStopped, setPollStopped] = useState(false);
  const [errorText, setErrorText] = useState<string | null>(null);
  const [hidden, setHidden] = useState<boolean>(() => isDocumentHidden());
  const mountedRef = useRef(true);
  const inFlightRef = useRef(false);
  const pollAbortRef = useRef<AbortController | null>(null);
  const epochRef = useRef(0);

  const abortActivePoll = useCallback(() => {
    if (pollAbortRef.current) {
      pollAbortRef.current.abort();
      pollAbortRef.current = null;
    }
    inFlightRef.current = false;
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      epochRef.current += 1;
      abortActivePoll();
    };
  }, [abortActivePoll]);

  const dataKey = useMemo(() => JSON.stringify(data), [data]);
  const latestDataRef = useRef(data);
  latestDataRef.current = data;

  useEffect(() => {
    epochRef.current += 1;
    abortActivePoll();
    setSnapshot(latestDataRef.current);
    setStopping(false);
    setPollStopped(false);
    setErrorText(null);
  }, [dataKey, widget.widget_id, endpoints.pollUrl, abortActivePoll]);

  useEffect(() => {
    if (typeof document === 'undefined') return undefined;
    const onVisibility = () => {
      setHidden(isDocumentHidden());
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, []);

  const status = str(snapshot.status).toLowerCase() || 'running';
  const terminal = isTerminalRunStatus(status);
  const active = !terminal && !pollStopped;

  const pollOnce = useCallback(async () => {
    if (!endpoints.pollUrl || inFlightRef.current) return;
    inFlightRef.current = true;
    const epoch = epochRef.current;
    const controller = new AbortController();
    pollAbortRef.current = controller;
    try {
      const res = await api.get<Record<string, unknown>>(endpoints.pollUrl, {
        signal: controller.signal,
      });
      if (!mountedRef.current || epoch !== epochRef.current || controller.signal.aborted) return;
      if (isRecord(res.data)) {
        setSnapshot((prev) => ({ ...prev, ...res.data }));
      }
    } catch (err) {
      if (!mountedRef.current || epoch !== epochRef.current || controller.signal.aborted) return;
      const httpStatus = getHttpStatus(err);
      if (httpStatus === 404 || httpStatus === 403 || httpStatus === 401) {
        epochRef.current += 1;
        setPollStopped(true);
        setErrorText(
          errorMessage(
            err,
            httpStatus === 404
              ? 'Run is no longer available.' // i18n-ignore
              : 'You do not have permission to view this run.', // i18n-ignore
          ),
        );
      }
    } finally {
      if (pollAbortRef.current === controller) {
        pollAbortRef.current = null;
      }
      if (epoch === epochRef.current) {
        inFlightRef.current = false;
      }
    }
  }, [endpoints.pollUrl]);

  useEffect(() => {
    if (!endpoints.pollUrl || !active || hidden || stopping) return undefined;
    const timer = window.setInterval(() => {
      if (isDocumentHidden()) return;
      void pollOnce();
    }, POLL_MS);
    return () => {
      window.clearInterval(timer);
      abortActivePoll();
    };
  }, [endpoints.pollUrl, active, hidden, stopping, pollOnce, abortActivePoll]);

  const handleStop = useCallback(async () => {
    if (!endpoints.stopUrl || terminal || !canEdit || stopping) return;
    let activeEpoch = ++epochRef.current;
    abortActivePoll();
    setStopping(true);
    setErrorText(null);
    try {
      const res = await api.post<Record<string, unknown>>(endpoints.stopUrl);
      if (!mountedRef.current || epochRef.current !== activeEpoch) return;
      activeEpoch = ++epochRef.current;
      abortActivePoll();
      if (isRecord(res.data) && str(res.data.status)) {
        setSnapshot((prev) => ({ ...prev, ...res.data }));
      } else {
        setSnapshot((prev) => ({ ...prev, status: 'stopped' }));
      }
    } catch (err) {
      if (!mountedRef.current || epochRef.current !== activeEpoch) return;
      setErrorText(errorMessage(err, 'Could not stop run.')); // i18n-ignore
    } finally {
      if (mountedRef.current && epochRef.current === activeEpoch) setStopping(false);
    }
  }, [endpoints.stopUrl, terminal, canEdit, stopping, abortActivePoll]);

  const { percent, summary } = computeProgress(entityKind, snapshot, status);
  const title =
    widget.title
    || str(snapshot.title)
    || (entityKind === 'swarm'
      ? 'Swarm run' // i18n-ignore
      : entityKind === 'task_run'
        ? 'Task run' // i18n-ignore
        : entityKind === 'meeting'
          ? 'Live meeting' // i18n-ignore
          : 'Hosted app'); // i18n-ignore

  const stageLink = widget.stage_link ?? endpoints.defaultStageLink;
  const statusTone =
    status === 'failed' || status === 'error'
      ? 'border-danger-ink/35 bg-danger/10 text-danger-ink'
      : status === 'completed' || status === 'done'
        ? 'border-ok/35 bg-ok/12 text-ok'
        : terminal
          ? 'border-line bg-panel-2 text-fg-dim'
          : 'border-accent/40 bg-accent/15 text-accent-ink';

  const barTone =
    status === 'failed' || status === 'error'
      ? 'bg-danger'
      : status === 'partial_failed'
        ? 'bg-warn'
        : status === 'stopped' || status === 'cancelled' || status === 'canceled'
          ? 'bg-fg-dim'
          : 'bg-accent';

  return (
    <div
      data-widget-id={widget.widget_id || undefined}
      data-widget-kind="live_run_strip"
      data-entity-kind={entityKind}
      className="max-w-2xl rounded-xl border border-line bg-panel px-3.5 py-2.5 text-[13px] text-fg"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2">
          {active && (
            <span className="think-bars shrink-0" aria-hidden="true">
              <i />
              <i />
              <i />
              <i />
            </span>
          )}
          <div className="min-w-0">
            <div className="truncate font-medium text-fg">{title}</div>
            {(summary || widget.subtitle) && (
              <p className="truncate text-[12px] text-fg-dim">{summary || widget.subtitle}</p>
            )}
          </div>
        </div>

        <div className="flex shrink-0 flex-wrap items-center gap-2">
          <span className={cn('inline-flex items-center rounded-full border px-2 py-0.5 font-mono text-[11px] font-medium', statusTone)}>
            {status}
          </span>
          {endpoints.stopUrl && (
            <button
              type="button"
              disabled={terminal || !canEdit || stopping}
              onClick={() => void handleStop()}
              className="inline-flex min-h-[44px] items-center gap-1 rounded-md border border-danger-ink/35 bg-danger/10 px-2.5 py-1 text-[12px] font-medium text-danger-ink transition-opacity hover:opacity-90 disabled:opacity-45 sm:min-h-0"
            >
              <Square size={11} aria-hidden="true" />
              <span>
                {stopping
                  ? 'Stopping…' // i18n-ignore
                  : 'Stop' // i18n-ignore
                }
              </span>
            </button>
          )}
          {stageLink && <StageLinkControl link={stageLink} onOpenStage={onOpenStage} />}
        </div>
      </div>

      <div
        role="progressbar"
        aria-label={title}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={percent}
        className="mt-2 h-1.5 overflow-hidden rounded-full bg-panel-2"
      >
        <div
          className={cn('h-full rounded-full transition-all', barTone)}
          style={{ width: `${percent}%` }}
        />
      </div>

      {errorText && (
        <p role="alert" className="mt-2 text-[12px] text-danger-ink">
          {errorText}
        </p>
      )}
    </div>
  );
}
