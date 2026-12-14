import { useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import { Link } from 'react-router-dom';
import { ExternalLink, Square, X } from 'lucide-react';
import { progressLabel, stopAllSwarms, stopSwarm, tokensLabel, type Swarm, type WorkerStatus } from '@/lib/swarms';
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

const WORKER_STATUS_LABEL: Record<WorkerStatus, string> = {
  queued: 'queued',
  running: 'running',
  reviewing: 'reviewing',
  done: 'done',
  failed: 'failed',
  stopped: 'stopped',
};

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
  const [stoppingId, setStoppingId] = useState<string | null>(null);
  const [error, setError] = useState('');

  useEffect(() => {
    if (!open) return;
    setError('');
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, onClose]);

  if (!open) return null;

  const handleNavigate = () => {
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
      setError('Could not stop all swarms. Please try again.');
    } finally {
      setStoppingAll(false);
    }
  };

  const handleStopOne = async (swarmId: string) => {
    setStoppingId(swarmId);
    setError('');
    try {
      if (onStopOne) await onStopOne(swarmId);
      else await stopSwarm(swarmId);
    } catch {
      setError('Could not stop swarm. Please try again.');
    } finally {
      setStoppingId((current) => (current === swarmId ? null : current));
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
        role="dialog"
        aria-modal="true"
        aria-labelledby="running-swarms-title"
        className="relative z-10 flex max-h-[85dvh] w-full flex-col overflow-hidden rounded-t-2xl border-t border-line bg-panel text-fg shadow-2xl pb-safe md:h-full md:max-h-none md:max-w-md md:rounded-none md:border-l md:border-t-0 md:pb-0"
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
              Active swarms
            </h2>
            <span className="rounded-full bg-panel-2 px-2 py-0.5 font-mono text-[11px] font-medium text-fg-dim">
              {swarms.length}
            </span>
          </div>
          <button
            type="button"
            disabled={stoppingAll || swarms.length === 0}
            onClick={() => void handleStopAll()}
            className="inline-flex h-8 flex-none items-center gap-1.5 rounded-lg border border-danger/40 px-2.5 text-[12px] font-medium text-danger-ink transition-colors hover:bg-danger/10 disabled:cursor-not-allowed disabled:opacity-45"
          >
            <Square className="h-3 w-3 fill-current" aria-hidden="true" />
            <span>{stoppingAll ? 'Stopping…' : 'Stop all'}</span>
          </button>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close"
            className="grid h-8 w-8 flex-none place-items-center rounded-lg text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg"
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
              Loading active swarms…
            </div>
          ) : swarms.length === 0 ? (
            <div className="rounded-xl border border-dashed border-line bg-bg/50 px-4 py-10 text-center">
              <p className="text-[13.5px] font-medium text-fg">No active swarms</p>
              <p className="mt-1 text-[12.5px] text-fg-dim">
                Running swarms from any chat will appear here so you can jump in or stop them at once.
              </p>
            </div>
          ) : (
            <ul className="space-y-3">
              {swarms.map((swarm) => {
                const l = swarm.ledger;
                const ended = l.done + l.failed + l.stopped;
                const percent = l.total ? Math.round((ended / l.total) * 100) : 0;
                const isStopping = stoppingAll || stoppingId === swarm.id;
                return (
                  <li
                    key={swarm.id}
                    className="rounded-xl border border-line bg-bg p-3 text-[13px]"
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0 flex-1">
                        <div className="truncate font-medium text-fg">
                          {swarm.title || 'Swarm'}
                        </div>
                        <div className="mt-0.5 flex flex-wrap items-center gap-x-1.5 font-mono text-[11px] text-fg-dim">
                          {swarm.agent_name && <span>{swarm.agent_name}</span>}
                          {swarm.agent_name && <span aria-hidden="true">·</span>}
                          <span>{progressLabel(swarm)}</span>
                          {l.tokens > 0 && (
                            <>
                              <span aria-hidden="true">·</span>
                              <span>{tokensLabel(l.tokens)} tokens</span>
                            </>
                          )}
                        </div>
                      </div>
                      <button
                        type="button"
                        disabled={isStopping}
                        onClick={() => void handleStopOne(swarm.id)}
                        aria-label={`Stop ${swarm.title || 'swarm'}`}
                        className="inline-flex h-7 flex-none items-center rounded-md border border-danger/40 px-2 text-[11.5px] font-medium text-danger-ink transition-colors hover:bg-danger/10 disabled:cursor-not-allowed disabled:opacity-45"
                      >
                        {stoppingId === swarm.id ? 'Stopping…' : 'Stop'}
                      </button>
                    </div>

                    <div
                      role="progressbar"
                      aria-label={`${swarm.title || 'Swarm'} progress`}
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

                    {swarm.session_id && (
                      <div className="mt-2">
                        <Link
                          to={`/home?chat=${encodeURIComponent(swarm.session_id)}`}
                          onClick={handleNavigate}
                          className="inline-flex items-center gap-1 text-[12px] font-medium text-accent-ink hover:underline"
                        >
                          <span>Open parent chat</span>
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
                              {WORKER_STATUS_LABEL[w.status] ?? w.status}
                            </span>
                            {w.chat_id && (
                              <Link
                                to={`/home?chat=${encodeURIComponent(w.chat_id)}`}
                                onClick={handleNavigate}
                                aria-label={`Open ${w.name} chat`}
                                className="flex-none rounded px-1.5 py-0.5 text-[11px] font-medium text-accent-ink transition-colors hover:bg-panel-2"
                              >
                                Chat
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
