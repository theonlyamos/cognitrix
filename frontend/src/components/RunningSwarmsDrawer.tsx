import { useEffect, useRef, useState, type MouseEvent } from 'react';
import { createPortal } from 'react-dom';
import { Link } from 'react-router-dom';
import { ExternalLink, Square, X } from 'lucide-react';
import { stopAllSwarms, stopSwarm, tokensLabel, type Swarm, type WorkerStatus } from '@/lib/swarms';
import { tr, trn } from '@/lib/i18n';
import { cn } from '@/lib/utils';

export interface RunningSwarmsDrawerProps {
  open: boolean;
  onClose: () => void;
  swarms: Swarm[];
  loading?: boolean;
  onStopOne?: (swarmId: string) => Promise<void> | void;
  onStopAll?: () => Promise<unknown> | void;
  onNavigate?: () => void;
}

const FOCUSABLE_SELECTOR =
  'a[href], button:not([disabled]), textarea:not([disabled]), input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])';

function workerStatusLabel(status: WorkerStatus): string {
  switch (status) {
    case 'queued': return tr('ui.runningSwarmsDrawer.statusQueued');
    case 'running': return tr('ui.runningSwarmsDrawer.statusRunning');
    case 'reviewing': return tr('ui.runningSwarmsDrawer.statusReviewing');
    case 'done': return tr('ui.runningSwarmsDrawer.statusDone');
    case 'failed': return tr('ui.runningSwarmsDrawer.statusFailed');
    case 'stopped': return tr('ui.runningSwarmsDrawer.statusStopped');
    default: return status;
  }
}

/** "1 of 2 done, 1 failed", localized with plural forms. */
function progressLabel(swarm: Swarm): string {
  const l = swarm.ledger;
  const parts = [tr('ui.runningSwarmsDrawer.progressDone', { done: l.done, total: l.total })];
  if (l.failed) parts.push(trn(l.failed, 'ui.runningSwarmsDrawer.progressFailed_one', 'ui.runningSwarmsDrawer.progressFailed_other'));
  if (l.stopped) parts.push(trn(l.stopped, 'ui.runningSwarmsDrawer.progressStopped_one', 'ui.runningSwarmsDrawer.progressStopped_other'));
  return parts.join(', ');
}

const WORKER_DOT_CLASS: Record<WorkerStatus, string> = {
  queued: 'bg-fg-dim/50',
  running: 'bg-accent motion-safe:animate-pulse',
  reviewing: 'bg-accent motion-safe:animate-pulse',
  done: 'bg-accent',
  failed: 'bg-danger-ink',
  stopped: 'bg-fg-dim',
};

/**
 * Global slide-over drawer (bottom sheet on mobile) listing every currently
 * running swarm across all chats, with quick links and stop controls.
 */
export default function RunningSwarmsDrawer({
  open,
  onClose,
  swarms,
  loading = false,
  onStopOne,
  onStopAll,
  onNavigate,
}: RunningSwarmsDrawerProps) {
  const [stoppingAll, setStoppingAll] = useState(false);
  const [stoppingIds, setStoppingIds] = useState<Set<string>>(() => new Set());
  const [error, setError] = useState('');
  const dialogRef = useRef<HTMLElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  useEffect(() => {
    if (!open) return;
    setError('');
    const previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    // Start on Close (or the dialog), never on the destructive Stop all.
    (closeRef.current ?? dialogRef.current)?.focus();

    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        // Caught first (capture on window) and stopped: Escape closes only the
        // drawer, not panels underneath it too.
        event.preventDefault();
        event.stopPropagation();
        event.stopImmediatePropagation();
        onCloseRef.current();
        return;
      }
      if (event.key === 'Tab') {
        const dialog = dialogRef.current;
        if (!dialog) return;
        const focusables = Array.from(dialog.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR));
        if (focusables.length === 0) {
          event.preventDefault();
          dialog.focus();
          return;
        }
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        const active = document.activeElement;
        if (event.shiftKey) {
          if (active === first || !dialog.contains(active)) {
            event.preventDefault();
            last.focus();
          }
        } else if (active === last || !dialog.contains(active)) {
          event.preventDefault();
          first.focus();
        }
      }
    };
    window.addEventListener('keydown', onKey, true);
    return () => {
      window.removeEventListener('keydown', onKey, true);
      if (previousFocus && previousFocus.isConnected) {
        previousFocus.focus();
      }
    };
  }, [open]);

  if (!open) return null;

  const handleNavigate = (event: MouseEvent) => {
    // Ctrl/Cmd/Shift/Alt or middle click opens elsewhere: keep the drawer open.
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) return;
    onClose();
    onNavigate?.();
  };

  const handleStopAll = async () => {
    setStoppingAll(true);
    setError('');
    try {
      if (onStopAll) await onStopAll();
      else await stopAllSwarms();
    } catch {
      setError(tr('ui.runningSwarmsDrawer.couldNotStopAllSwarms'));
    } finally {
      setStoppingAll(false);
    }
  };

  const handleStopOne = async (swarmId: string) => {
    setStoppingIds((prev) => {
      const next = new Set(prev);
      next.add(swarmId);
      return next;
    });
    setError('');
    try {
      if (onStopOne) await onStopOne(swarmId);
      else await stopSwarm(swarmId);
    } catch {
      setError(tr('ui.runningSwarmsDrawer.couldNotStopSwarm'));
    } finally {
      setStoppingIds((prev) => {
        if (!prev.has(swarmId)) return prev;
        const next = new Set(prev);
        next.delete(swarmId);
        return next;
      });
    }
  };

  const content = (
    <div className="fixed inset-0 z-50 flex items-end justify-end md:items-stretch">
      <div
        data-testid="running-swarms-backdrop"
        aria-hidden="true"
        onClick={onClose}
        className="fixed inset-0 bg-black/40 backdrop-blur-[1px]"
      />
      <section
        ref={dialogRef}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        aria-labelledby="running-swarms-title"
        className="relative z-10 flex max-h-[85dvh] w-full flex-col overflow-hidden rounded-t-2xl border-t border-line bg-panel text-fg shadow-2xl pb-safe outline-none md:h-full md:max-h-none md:max-w-md md:rounded-none md:border-l md:border-t-0 md:pb-0"
      >
        <header className="flex flex-none items-center gap-2 border-b border-line px-4 py-3">
          <div className="flex min-w-0 flex-1 items-center gap-2">
            <span
              aria-hidden="true"
              className={cn(
                'h-2 w-2 flex-none rounded-full',
                swarms.length > 0 ? 'bg-accent motion-safe:animate-pulse' : 'bg-fg-dim/40',
              )}
            />
            <h2 id="running-swarms-title" className="truncate text-[15px] font-semibold">
              {tr('ui.runningSwarmsDrawer.activeSwarms')}
            </h2>
            <span className="rounded-full bg-panel-2 px-2 py-0.5 font-mono text-[11px] font-medium text-fg-dim">
              {swarms.length}
            </span>
          </div>
          <button
            type="button"
            disabled={stoppingAll || swarms.length === 0}
            onClick={() => void handleStopAll()}
            className="inline-flex min-h-11 flex-none items-center gap-1.5 rounded-lg border border-danger/40 px-2.5 text-[12px] font-medium text-danger-ink transition-colors hover:bg-danger/10 disabled:cursor-not-allowed disabled:opacity-45 md:min-h-0 md:h-8"
          >
            <Square className="h-3 w-3 fill-current" aria-hidden="true" />
            <span>{stoppingAll ? tr('ui.runningSwarmsDrawer.stopping') : tr('ui.runningSwarmsDrawer.stopAll')}</span>
          </button>
          <button
            ref={closeRef}
            type="button"
            onClick={onClose}
            aria-label={tr('ui.runningSwarmsDrawer.close')}
            className="grid h-11 w-11 flex-none place-items-center rounded-lg text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg md:h-8 md:w-8"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </header>

        <div className="min-h-0 flex-1 overflow-y-auto p-4 [scrollbar-width:thin]">
          {error && (
            <p role="alert" className="mb-3 rounded-lg border border-danger/40 bg-danger/10 px-3 py-2 text-[12.5px] text-danger-ink">
              {error}
            </p>
          )}

          {loading && swarms.length === 0 ? (
            <div className="py-12 text-center text-[13px] text-fg-dim">
              {tr('ui.runningSwarmsDrawer.loadingActiveSwarms')}
            </div>
          ) : swarms.length === 0 ? (
            <div className="rounded-xl border border-dashed border-line bg-bg/50 px-4 py-10 text-center">
              <p className="text-[13.5px] font-medium text-fg">{tr('ui.runningSwarmsDrawer.noActiveSwarms')}</p>
              <p className="mt-1 text-[12.5px] text-fg-dim">
                {tr('ui.runningSwarmsDrawer.runningSwarmsFromAnyChat')}
              </p>
            </div>
          ) : (
            <ul className="space-y-3">
              {swarms.map((swarm) => {
                const l = swarm.ledger;
                const ended = l.done + l.failed + l.stopped;
                const percent = l.total ? Math.round((ended / l.total) * 100) : 0;
                const rowStopping = stoppingIds.has(swarm.id);
                const isStopping = stoppingAll || rowStopping;
                const displayTitle = swarm.title || tr('ui.runningSwarmsDrawer.swarm');
                const parentHref = swarm.task_id
                  ? `/tasks/${encodeURIComponent(swarm.task_id)}`
                  : swarm.session_id
                    ? `/home?chat=${encodeURIComponent(swarm.session_id)}`
                    : null;
                const parentLabel = swarm.task_id
                  ? tr('ui.runningSwarmsDrawer.openTask')
                  : tr('ui.runningSwarmsDrawer.openParentChat');
                return (
                  <li
                    key={swarm.id}
                    className="rounded-xl border border-line bg-bg p-3 text-[13px]"
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0 flex-1">
                        <div className="truncate font-medium text-fg">
                          {displayTitle}
                        </div>
                        <div className="mt-0.5 flex flex-wrap items-center gap-x-1.5 font-mono text-[11px] text-fg-dim">
                          {swarm.agent_name && <span>{swarm.agent_name}</span>}
                          {swarm.agent_name && <span aria-hidden="true">·</span>}
                          <span>{progressLabel(swarm)}</span>
                          {l.tokens > 0 && (
                            <>
                              <span aria-hidden="true">·</span>
                              <span>{tr('ui.runningSwarmsDrawer.tokensCount', { tokens: tokensLabel(l.tokens) })}</span>
                            </>
                          )}
                        </div>
                      </div>
                      <button
                        type="button"
                        disabled={isStopping}
                        onClick={() => void handleStopOne(swarm.id)}
                        aria-label={tr('ui.runningSwarmsDrawer.stopName', { name: swarm.title || tr('ui.runningSwarmsDrawer.swarmLower') })}
                        className="inline-flex min-h-11 flex-none items-center rounded-md border border-danger/40 px-2.5 text-[11.5px] font-medium text-danger-ink transition-colors hover:bg-danger/10 disabled:cursor-not-allowed disabled:opacity-45 md:min-h-0 md:h-7 md:px-2"
                      >
                        {rowStopping ? tr('ui.runningSwarmsDrawer.stopping') : tr('ui.runningSwarmsDrawer.stop')}
                      </button>
                    </div>

                    <div
                      role="progressbar"
                      aria-label={tr('ui.runningSwarmsDrawer.nameProgress', { name: displayTitle })}
                      aria-valuemin={0}
                      aria-valuemax={l.total}
                      aria-valuenow={ended}
                      className="mt-2 h-1 overflow-hidden rounded-full bg-panel-2"
                    >
                      <div
                        className="h-full rounded-full bg-accent transition-all"
                        style={{ width: `${percent}%` }}
                      />
                    </div>

                    {parentHref && (
                      <div className="mt-2">
                        <Link
                          to={parentHref}
                          onClick={handleNavigate}
                          className="inline-flex min-h-11 items-center gap-1 text-[12px] font-medium text-accent-ink hover:underline md:min-h-0"
                        >
                          <span>{parentLabel}</span>
                          <ExternalLink className="h-3 w-3" aria-hidden="true" />
                        </Link>
                      </div>
                    )}

                    {swarm.workers.length > 0 && (
                      <ul className="mt-2.5 space-y-1 border-t border-line pt-2">
                        {swarm.workers.map((w) => (
                          <li
                            key={w.id || w.name}
                            className="flex items-center gap-2 rounded-md px-1.5 py-1 text-[12px] hover:bg-panel"
                          >
                            <span
                              aria-hidden="true"
                              className={cn('h-1.5 w-1.5 flex-none rounded-full', WORKER_DOT_CLASS[w.status] ?? 'bg-fg-dim')}
                            />
                            <span className="min-w-0 flex-1 truncate font-medium text-fg">
                              {w.name}
                            </span>
                            <span className="flex-none font-mono text-[10.5px] text-fg-dim">
                              {workerStatusLabel(w.status)}
                            </span>
                            {w.chat_id && (
                              <Link
                                to={`/home?chat=${encodeURIComponent(w.chat_id)}`}
                                onClick={handleNavigate}
                                aria-label={tr('ui.runningSwarmsDrawer.openWorkerChat', { name: w.name })}
                                className="inline-flex min-h-11 flex-none items-center rounded px-2 py-0.5 text-[11px] font-medium text-accent-ink transition-colors hover:bg-panel-2 md:min-h-0 md:px-1.5"
                              >
                                {tr('ui.runningSwarmsDrawer.chat')}
                              </Link>
                            )}
                          </li>
                        ))}
                      </ul>
                    )}
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      </section>
    </div>
  );

  return typeof document !== 'undefined' ? createPortal(content, document.body) : content;
}
