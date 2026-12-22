import { useState } from 'react';
import { cn } from '@/lib/utils';
import { ENDED, costLabel, effortsFor, modelId, progressLabel, tokensLabel, usePlanEdits, useWorkerModels, type PlanChange, type Swarm, type SwarmWorker } from '@/lib/swarms';
import { tr, trn } from '@/lib/i18n';

interface Props {
  swarm: Swarm;
  /** Narrow layout for the chat sidebar. */
  compact?: boolean;
  onStop: (swarmId: string) => void | Promise<void>;
  onStopWorker: (swarmId: string, name: string) => void | Promise<void>;
  onMerge?: (swarmId: string, name: string) => Promise<string>;
  onOpenChat?: (chatId: string) => void;
  /** Opens the swarm's message board. */
  onOpenBoard?: (swarmId: string) => void;
  /** Starts a planned swarm (Project team), with the person's changes. */
  onStartPlan?: (swarmId: string, changes: PlanChange[]) => void | Promise<void>;
  /** Drops a plan that has not started (never stops a running swarm). */
  onDropPlan?: (swarmId: string) => void | Promise<void>;
}

const MARK: Record<string, string> = { queued: '○', running: '✱', reviewing: '✱', done: '✓', failed: '×', stopped: '■' };
const WORD: Record<string, string> = {
  queued: 'waiting', running: 'working', reviewing: 'being checked', done: 'done', failed: 'failed', stopped: 'stopped',
};

function detail(w: SwarmWorker): string {
  if (w.status === 'failed') return w.error || tr('ui.swarmCard.itFailed');
  if (w.status === 'stopped') return w.error || 'Stopped.';
  if (w.status === 'done') return w.summary || 'Done.';
  if (w.status === 'queued') return w.depends_on.length ? tr('ui.swarmCard.waitsForDependsOn', { depends_on: w.depends_on.join(', ') }) : tr('ui.swarmCard.waitingForAFreeSlot');
  if (w.stalled) return tr('ui.swarmCard.nothingNewForAWhile');
  return w.last_step ? tr('ui.swarmCard.usingLastStep', { last_step: w.last_step }) : w.brief;
}

/** A swarm as the person sees it: how far along it is, and one row per worker. */
export function SwarmCard({ swarm, compact = false, onStop, onStopWorker, onMerge, onOpenChat, onOpenBoard, onStartPlan, onDropPlan }: Props) {
  if (swarm.status === 'planned') {
    return <PlanCard swarm={swarm} compact={compact} onDrop={onDropPlan ?? onStop} onStart={onStartPlan} />;
  }
  return <RunCard swarm={swarm} compact={compact} onStop={onStop} onStopWorker={onStopWorker} onMerge={onMerge} onOpenChat={onOpenChat} onOpenBoard={onOpenBoard} />;
}

function RunCard({ swarm, compact = false, onStop, onStopWorker, onMerge, onOpenChat, onOpenBoard }: Omit<Props, 'onStartPlan' | 'onDropPlan'>) {
  const running = swarm.status === 'running';
  const [open, setOpen] = useState(running || compact);
  const [busy, setBusy] = useState('');
  const [note, setNote] = useState('');
  const l = swarm.ledger;
  const ended = l.done + l.failed + l.stopped;
  const percent = l.total ? Math.round((ended / l.total) * 100) : 0;

  const act = async (key: string, fn: () => void | Promise<unknown>) => {
    setBusy(key);
    setNote('');
    try {
      const result = await fn();
      if (typeof result === 'string') setNote(result);
    } catch {
      setNote(tr('ui.swarmCard.thatDidnTWorkTry'));
    } finally {
      setBusy('');
    }
  };

  return (
    <section
      aria-label={tr('ui.swarmCard.swarmTitle', { title: swarm.title })}
      className={cn('rounded-xl border border-line bg-panel text-[13px]', compact ? 'px-2.5 py-2.5' : 'px-3.5 py-3')}
    >
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1.5">
        <button
          type="button"
          aria-expanded={open}
          onClick={() => setOpen((v) => !v)}
          className="flex min-h-11 min-w-0 flex-1 basis-[160px] items-center gap-2 text-left md:min-h-0"
        >
          <span aria-hidden className={cn('w-3 flex-none text-center text-[8px] text-fg-dim transition-transform', !open && '-rotate-90')}>▼</span>
          <span className="min-w-0 flex-1">
            <span className="block truncate font-medium">{swarm.title}</span>
            <span className="block truncate font-mono text-[10.5px] text-fg-dim">
              {tr('ui.swarmCard.valueValue2ProgresslabelKenslabelTokens', { value: swarm.mode === 'best_of' ? 'best of ' + l.total : tr('ui.swarmCard.swarm'), value2: swarm.status === 'stopped' ? tr('ui.swarmCard.stopped') : running ? tr('ui.swarmCard.running') : swarm.status === 'failed' ? tr('ui.swarms.failed') : swarm.status === 'partial_failed' ? tr('ui.swarms.doneSomeFailed') : tr('ui.swarmCard.finished'), progressLabel: progressLabel(swarm), kensLabel: tokensLabel(l.tokens) })}
            </span>
          </span>
        </button>
        {onOpenBoard && (
          <button type="button" onClick={() => onOpenBoard(swarm.id)} className={button}>{tr('ui.board.openBoard')}</button>
        )}
        {running && (
          <button
            type="button"
            disabled={busy === 'stop'}
            onClick={() => void act('stop', () => onStop(swarm.id))}
            className={cn(button, 'border-danger/40 text-danger-ink hover:bg-danger/10')}
          >
            {tr('ui.swarmCard.stopAll')}
          </button>
        )}
      </div>
      <div
        role="progressbar"
        aria-label={tr('ui.swarmCard.workersFinished')}
        aria-valuemin={0}
        aria-valuemax={l.total}
        aria-valuenow={ended}
        className="mt-2 h-1 overflow-hidden rounded-full bg-panel-2"
      >
        <div className={cn('h-full rounded-full transition-all', swarm.status === 'stopped' ? 'bg-fg-dim' : swarm.status === 'failed' ? 'bg-danger' : swarm.status === 'partial_failed' ? 'bg-warn' : 'bg-accent')} style={{ width: `${percent}%` }} />
      </div>
      {open && (
        <ul className="mt-2.5 flex flex-col gap-1.5">
          {swarm.workers.map((w) => {
            const live = !ENDED.includes(w.status);
            const winner = swarm.judge?.winner === w.name;
            return (
              <li key={w.id} className="flex items-start gap-2">
                <span
                  aria-hidden
                  className={cn(
                    'w-3 flex-none pt-0.5 text-center font-mono text-[11px]',
                    w.status === 'failed' ? 'text-danger-ink' : w.status === 'done' || live ? 'text-accent-ink' : 'text-fg-dim',
                    (w.status === 'running' || w.status === 'reviewing') && 'motion-safe:animate-pulse',
                  )}
                >
                  {MARK[w.status] ?? '·'}
                </span>
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-baseline gap-x-1.5">
                    <span className="font-medium [overflow-wrap:anywhere]">{w.name}</span>
                    <span className="font-mono text-[10.5px] text-fg-dim">
                      {[
                        w.role || w.agent_name,
                        w.temporary ? tr('ui.swarmCard.temporary') : '',
                        w.fallback ? '' : w.model,
                        w.effort ? tr('ui.swarmCard.effortValue', { effort: w.effort }) : '',
                        WORD[w.status],
                        w.tokens ? `${tokensLabel(w.tokens)} tokens` : '',
                        costLabel(w.cost),
                      ].filter(Boolean).join(' · ')}
                    </span>
                    {winner && <span className="rounded-[3px] bg-accent px-1 font-mono text-[9.5px] text-accent-foreground">{tr('ui.swarmCard.picked')}</span>}
                  </div>
                  <div className={cn('text-[12px] leading-snug text-fg-dim [overflow-wrap:anywhere]', compact ? 'line-clamp-2' : 'line-clamp-3')}>{detail(w)}</div>
                  {w.review === 'failed' && (
                    <div
                      title={w.review_notes || undefined}
                      className="text-[11.5px] leading-snug text-warn-ink [overflow-wrap:anywhere]"
                    >
                      <div>{tr('ui.swarmCard.notReviewed')}</div>
                      {w.review_notes && (
                        <div className={cn('text-[11px] text-fg-dim', compact ? 'line-clamp-2' : 'line-clamp-3')}>
                          {w.review_notes}
                        </div>
                      )}
                    </div>
                  )}
                  {w.fallback && (
                    <div className="text-[11.5px] leading-snug text-warn-ink [overflow-wrap:anywhere]">
                      {tr('ui.swarmCard.fellBack', { why: w.fallback })}
                    </div>
                  )}
                  {w.cut_short ? (
                    <div className="text-[11.5px] leading-snug text-fg-dim">
                      {tr('ui.swarmCard.reachedItsCap', { cap: tokensLabel(w.max_tokens ?? 0) })}
                    </div>
                  ) : w.cap_warned ? (
                    <div className="text-[11.5px] leading-snug text-warn-ink">
                      {tr('ui.swarmCard.nearItsCap', { cap: tokensLabel(w.max_tokens ?? 0) })}
                    </div>
                  ) : null}
                  {w.instead_of && (
                    <div className="text-[11.5px] leading-snug text-warn-ink [overflow-wrap:anywhere]">
                      {tr('ui.swarmCard.instead', { model: w.model, why: w.instead_of })}
                    </div>
                  )}
                  <div className="mt-1 flex flex-wrap gap-1.5 empty:hidden">
                    {w.chat_id && onOpenChat && (
                      <button type="button" onClick={() => onOpenChat(w.chat_id)} className={button}>{tr('ui.swarmCard.openItsChat')}</button>
                    )}
                    {live && (
                      <button type="button" disabled={busy === w.name} onClick={() => void act(w.name, () => onStopWorker(swarm.id, w.name))} className={button}>{tr('ui.swarmCard.stop')}</button>
                    )}
                    {w.status === 'done' && w.branch && w.changed > 0 && !w.merged && onMerge && (
                      <button type="button" disabled={busy === w.name} onClick={() => void act(w.name, () => onMerge(swarm.id, w.name))} className={button}>
                        {trn(w.changed, 'ui.swarmCard.mergeChangedFiles_one', 'ui.swarmCard.mergeChangedFiles_other')}
                      </button>
                    )}
                    {w.merged && <span className="font-mono text-[10.5px] text-fg-dim">{tr('ui.swarmCard.merged')}</span>}
                  </div>
                </div>
              </li>
            );
          })}
        </ul>
      )}
      {open && swarm.judge?.verdict && <p className="mt-2 text-[12px] leading-snug text-fg-dim">{swarm.judge.verdict}</p>}
      {swarm.status === 'stopped' && swarm.stop_reason && <p className="mt-2 text-[12px] text-fg-dim">{swarm.stop_reason}</p>}
      {note && <p role="status" className="mt-2 text-[12px] text-fg-dim">{note}</p>}
    </section>
  );
}

/** A Project team plan: who does each part. The person can give a part to
 *  another project agent, change its job or leave it out, then Start. */
function PlanCard({ swarm, compact, onDrop, onStart }: {
  swarm: Swarm;
  compact: boolean;
  onDrop: (swarmId: string) => void | Promise<void>;
  onStart?: (swarmId: string, changes: PlanChange[]) => void | Promise<void>;
}) {
  // Shared with every other card of this plan (chat and sidebar).
  const { edits, change, clear } = usePlanEdits(swarm.id);
  const [editing, setEditing] = useState('');
  const [busy, setBusy] = useState('');
  const [note, setNote] = useState('');
  // The model menu only once someone opens a part to edit it.
  const menu = useWorkerModels(editing !== '');
  const team = swarm.team ?? [];
  const inTeam = new Set(team.map((c) => c.id));
  const kept = swarm.workers.filter((w) => !edits[w.name]?.remove);
  const agentOf = (w: SwarmWorker) => edits[w.name]?.agent_id ?? w.agent_id;
  // A part whose agent left the project needs someone else before Start.
  // Only a Project team's plan has a roster to check against.
  const orphaned = swarm.project_id && team.length > 0 ? kept.filter((w) => !inTeam.has(agentOf(w))) : [];

  const changes = (): PlanChange[] => Object.entries(edits).map(([name, e]) => ({ name, ...e }));
  const act = async (key: string, fn: () => void | Promise<unknown>) => {
    setBusy(key);
    setNote('');
    try {
      await fn();
      clear();
    } catch (e) {
      const detail = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
      setNote(typeof detail === 'string' ? detail : tr('ui.swarmCard.thatDidnTWorkTry'));
    } finally {
      setBusy('');
    }
  };

  return (
    <section
      aria-label={tr('ui.swarmCard.planTitle', { title: swarm.title })}
      className={cn('rounded-xl border border-accent/50 bg-panel text-[13px]', compact ? 'px-2.5 py-2.5' : 'px-3.5 py-3')}
    >
      <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
        <span className="min-w-0 flex-1 basis-[160px]">
          <span className="block font-medium [overflow-wrap:anywhere]">{swarm.title}</span>
          <span className="block font-mono text-[10.5px] text-fg-dim">
            {trn(kept.length, 'ui.swarmCard.planParts_one', 'ui.swarmCard.planParts_other')}
          </span>
        </span>
      </div>
      <p className="mt-1.5 text-[12px] leading-snug text-fg-dim">{tr('ui.swarmCard.planHint')}</p>
      <ul className="mt-2.5 flex flex-col divide-y divide-line rounded-lg border border-line">
        {swarm.workers.map((w) => {
          const e = edits[w.name] ?? {};
          const removed = !!e.remove;
          const agentId = agentOf(w);
          const known = inTeam.has(agentId);
          // The warning for whoever does the part now, not who the plan named.
          const picked = team.find((c) => c.id === agentId);
          const cliNote = picked ? (w.may_edit ? picked.cli_note : picked.cli_note_look) : agentId === w.agent_id ? w.cli_note : '';
          const brief = e.brief ?? w.brief;
          // Only a worker of the lead's own can have instructions of its own.
          const toLead = !picked || picked.lead;
          // The model it will run on decides which efforts it can take.
          const runsOn = e.model && !['same', 'auto'].includes(e.model)
            ? e.model
            : e.model ? '' : (w.provider ? `${w.provider}/${w.model}` : w.model);
          const efforts = effortsFor(menu, runsOn);
          const deps = w.depends_on.filter((d) => !edits[d]?.remove);
          return (
            <li key={w.id} className={cn('flex flex-col gap-1 px-2.5 py-2', removed && 'opacity-55')}>
              <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                <span className={cn('font-medium [overflow-wrap:anywhere]', removed && 'line-through')}>{w.name}</span>
                {team.length > 1 && !removed ? (
                  <select
                    aria-label={tr('ui.swarmCard.whoDoesName', { name: w.name })}
                    aria-invalid={!known}
                    value={agentId}
                    onChange={(ev) => {
                      const next = team.find((c) => c.id === ev.target.value);
                      // A saved agent keeps its own instructions: drop any typed here.
                      change(w.name, next && !next.lead && (w.temporary || e.instructions) ? { agent_id: ev.target.value, instructions: '' } : { agent_id: ev.target.value });
                    }}
                    className={cn('min-h-11 rounded-md border bg-panel px-1.5 text-[12px] md:min-h-7', known ? 'border-line' : 'border-danger-ink')}
                  >
                    {!known && (
                      <option value={agentId} disabled>{tr('ui.swarmCard.notInProject', { name: w.agent_name || w.role || w.name })}</option>
                    )}
                    {team.map((c) => (
                      <option key={c.id} value={c.id}>
                        {c.lead ? tr('ui.swarmCard.nameLead', { name: c.name }) : c.name}
                      </option>
                    ))}
                  </select>
                ) : (
                  <span className="font-mono text-[10.5px] text-fg-dim">{w.role || w.agent_name}</span>
                )}
                {deps.length > 0 && <span className="font-mono text-[10.5px] text-fg-dim">{tr('ui.swarmCard.afterDeps', { deps: deps.join(', ') })}</span>}
                {w.may_edit && <span className="font-mono text-[10.5px] text-fg-dim">{tr('ui.swarmCard.changesFiles')}</span>}
                {!removed && (w.model || w.effort || w.temporary) && (
                  <span className="font-mono text-[10.5px] text-fg-dim">
                    {[w.temporary ? tr('ui.swarmCard.temporary') : '', e.model || w.model, e.effort || (w.effort ? tr('ui.swarmCard.effortValue', { effort: w.effort }) : '')]
                      .filter(Boolean).join(' · ')}
                  </span>
                )}
                <span className="ml-auto flex gap-1.5">
                  {!removed && (
                    <button type="button" onClick={() => setEditing(editing === w.name ? '' : w.name)} className={button}>
                      {editing === w.name ? tr('ui.swarmCard.done') : tr('ui.swarmCard.editJob')}
                    </button>
                  )}
                  <button type="button" onClick={() => change(w.name, { remove: !removed })} className={button}>
                    {removed ? tr('ui.swarmCard.keep') : tr('ui.swarmCard.leaveOut')}
                  </button>
                </span>
              </div>
              {cliNote && !removed && (
                <p className="text-[11.5px] leading-snug text-warn-ink [overflow-wrap:anywhere]">{cliNote}</p>
              )}
              {editing === w.name && !removed ? (
                <>
                  <textarea
                    aria-label={tr('ui.swarmCard.jobForName', { name: w.name })}
                    value={brief}
                    rows={4}
                    onChange={(ev) => change(w.name, { brief: ev.target.value })}
                    className="w-full rounded-md border border-line bg-panel px-2 py-1.5 text-[13px] leading-snug"
                  />
                  <div className="flex flex-wrap gap-2">
                    <label className="flex min-w-0 flex-col gap-0.5 text-[11.5px] text-fg-dim">
                      {tr('ui.swarmCard.model')}
                      <select
                        value={e.model ?? ''}
                        onChange={(ev) => {
                          const model = ev.target.value || undefined;
                          const fits = effortsFor(menu, model && !['same', 'auto'].includes(model) ? model : '');
                          // An effort the new model can't take goes back to as planned.
                          const keep = !e.effort || e.effort === 'auto' || fits.includes(e.effort);
                          change(w.name, keep ? { model } : { model, effort: undefined });
                        }}
                        className="min-h-11 max-w-[260px] rounded-md border border-line bg-panel px-1.5 text-[12px] text-fg md:min-h-7"
                      >
                        <option value="">{w.model ? tr('ui.swarmCard.asPlannedModel', { model: w.model }) : tr('ui.swarmCard.asPlanned')}</option>
                        <option value="same">{tr('ui.swarmCard.itsAgentsOwnModel')}</option>
                        <option value="auto">{tr('ui.swarmCard.pickForTheJob')}</option>
                        {(menu?.models ?? []).map((m) => (
                          <option key={modelId(m)} value={modelId(m)}>
                            {m.price_in != null
                              ? tr('ui.swarmCard.modelWithPrice', { model: modelId(m), price_in: m.price_in, price_out: m.price_out ?? 0 })
                              : modelId(m)}
                          </option>
                        ))}
                      </select>
                    </label>
                    <label className="flex flex-col gap-0.5 text-[11.5px] text-fg-dim">
                      {tr('ui.swarmCard.effort')}
                      <select
                        value={e.effort ?? ''}
                        onChange={(ev) => change(w.name, { effort: ev.target.value || undefined })}
                        className="min-h-11 rounded-md border border-line bg-panel px-1.5 text-[12px] text-fg md:min-h-7"
                      >
                        <option value="">{w.effort ? tr('ui.swarmCard.asPlannedModel', { model: w.effort }) : tr('ui.swarmCard.asPlanned')}</option>
                        <option value="auto">{tr('ui.swarmCard.pickForTheJob')}</option>
                        {efforts.map((x) => <option key={x} value={x}>{x}</option>)}
                      </select>
                    </label>
                  </div>
                  {(w.temporary || e.instructions) && toLead && (
                    <textarea
                      aria-label={tr('ui.swarmCard.instructionsForName', { name: w.name })}
                      placeholder={tr('ui.swarmCard.instructionsPlaceholder')}
                      value={e.instructions ?? w.instructions ?? ''}
                      rows={3}
                      onChange={(ev) => change(w.name, { instructions: ev.target.value })}
                      className="w-full rounded-md border border-line bg-panel px-2 py-1.5 text-[12.5px] leading-snug"
                    />
                  )}
                </>
              ) : (
                <div className={cn('text-[12px] leading-snug text-fg-dim [overflow-wrap:anywhere]', compact ? 'line-clamp-2' : 'line-clamp-3')}>{brief}</div>
              )}
            </li>
          );
        })}
      </ul>
      <div className="mt-2.5 flex flex-wrap gap-2">
        {onStart && (
          <button
            type="button"
            disabled={!!busy || kept.length === 0 || orphaned.length > 0}
            onClick={() => void act('start', () => onStart(swarm.id, changes()))}
            className="inline-flex min-h-11 items-center rounded-md bg-accent px-3 text-[12.5px] font-medium text-accent-foreground hover:opacity-90 disabled:opacity-50 md:min-h-8"
          >
            {trn(kept.length, 'ui.swarmCard.startParts_one', 'ui.swarmCard.startParts_other')}
          </button>
        )}
        <button type="button" disabled={!!busy} onClick={() => void act('drop', () => onDrop(swarm.id))} className={button}>
          {tr('ui.swarmCard.dropPlan')}
        </button>
      </div>
      {orphaned.length > 0 && (
        <p className="mt-2 text-[12px] text-danger-ink">{tr('ui.swarmCard.pickSomeoneElse', { names: orphaned.map((w) => w.name).join(', ') })}</p>
      )}
      {note && <p role="status" className="mt-2 text-[12px] text-danger-ink">{note}</p>}
    </section>
  );
}

const button = 'inline-flex min-h-11 items-center rounded-md border border-line px-2.5 text-[12px] hover:bg-panel-2 disabled:opacity-50 md:min-h-7';
