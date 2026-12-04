import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { api, errorMessage } from '@/lib/api';
import { tr } from '@/lib/i18n';
import { cn } from '@/lib/utils';
import { PROVIDER_LABELS, isHarness } from '@/lib/providers';
import { modelName } from '@/lib/plain';
import { timeAgo } from '@/lib/agentDraft';
import { composerBtn, composerPopover } from '@/components/composerStyles';
import ChatModelPicker, { type ChatModel } from '@/components/ChatModelPicker';
import {
  type CliLimits, type LimitWindow, TONE_BAR, TONE_TEXT, cliFor, cliTitle, elapsed, left, loadLimits, paceLabel, paceOf,
  resetClock, resetIn, tightest, toneOf, useHarnessLimits,
} from '@/lib/harnessLimits';

// Plan limits of the coding agent CLIs: one bar per window, the gauge in the
// chat box, the cards on the Usage page and Dashboard, and the card shown when
// a limit runs out (with what the chat can use instead).

/** One window: name, % left, the bar with a mark for how much of the window has passed, reset and pace. */
export function LimitBar({ w, now = Date.now(), compact = false }: { w: LimitWindow; now?: number; compact?: boolean }) {
  const tone = toneOf(w.used);
  const passed = elapsed(w, now);
  const pace = paceOf(w, now);
  const clock = resetClock(w.resets_at, now);
  const soon = resetIn(w.resets_at, now);
  return (
    <div className={compact ? 'py-1' : 'py-1.5'}>
      <div className="flex items-baseline justify-between gap-2 text-[12.5px]">
        <span className="min-w-0 truncate font-medium text-fg">{w.label}</span>
        <span className={cn('flex-none tabular-nums', tone === 'ok' ? 'text-fg' : TONE_TEXT[tone])}>{tr('ui.harnessLimits.leftPercent', { n: left(w) })}</span>
      </div>
      <div
        className="relative mt-1 h-[7px] rounded-full bg-panel-2"
        role="meter"
        aria-label={w.label}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={Math.round(w.used)}
      >
        <span className={cn('absolute inset-y-0 left-0 rounded-full', TONE_BAR[tone])} style={{ width: `${Math.max(w.used, w.used > 0 ? 2 : 0)}%` }} />
        {passed !== null && (
          <span aria-hidden className="absolute -bottom-[3px] -top-[3px] w-[2px] -translate-x-1/2 rounded-full bg-fg/55" style={{ left: `${passed}%` }}
            title={tr('ui.harnessLimits.windowPassed', { n: Math.round(passed) })} />
        )}
      </div>
      {!compact && (clock || pace) && (
        <div className="mt-1 flex justify-between gap-2 text-[11.5px] text-fg-dim">
          <span className="min-w-0 truncate">{clock ? tr('ui.harnessLimits.resetsAt', { when: clock }) : ''}{soon ? ` · ${soon}` : ''}</span>
          {pace && <span className="flex-none">{paceLabel(pace)}</span>}
        </div>
      )}
    </div>
  );
}

function OutLine({ cli, now }: { cli: CliLimits; now: number }) {
  if (!cli.hit) return null;
  const clock = resetClock(cli.hit.resets_at, now);
  return (
    <p className="mb-1 rounded-md bg-danger/10 px-2 py-1 text-[12px] text-danger-ink">
      {clock ? tr('ui.harnessLimits.outUntil', { when: clock }) : tr('ui.harnessLimits.outOfUsage')}
    </p>
  );
}

/** A CLI's card on the Usage page: plan, every window, or why there are none. */
export function CliLimitsCard({ cli, tokens, now = Date.now() }: { cli: CliLimits; tokens?: string; now?: number }) {
  return (
    <div className="flex min-w-0 flex-col rounded-[12px] border border-line bg-panel px-3.5 py-3">
      <div className="mb-1 flex items-start gap-2">
        <span className="min-w-0 flex-1">
          <span className="block truncate text-[14px] font-medium text-fg">{cliTitle(cli)}</span>
          <span className="block truncate font-mono text-[10.5px] text-fg-dim">{cli.plan || (cli.reports_limits ? tr('ui.harnessLimits.planUnknown') : tr('ui.harnessLimits.tokensOnly'))}</span>
        </span>
        {cli.checked_at && <span className="flex-none font-mono text-[10.5px] text-fg-dim">{tr('ui.harnessLimits.checkedAgo', { ago: timeAgo(cli.checked_at, now) })}</span>}
      </div>
      <OutLine cli={cli} now={now} />
      {cli.windows.map((w) => <LimitBar key={w.id} w={w} now={now} />)}
      {cli.windows.length === 0 && (
        <div className="py-1.5 text-[12.5px] leading-snug text-fg-dim">
          {tokens && <div className="mb-1 text-[20px] font-bold tabular-nums text-fg">{tokens}</div>}
          {!cli.reports_limits
            ? NO_LIMITS_NOTE[cli.key] ?? tr('ui.harnessLimits.noLimitReading')
            : cli.error
              ? tr('ui.harnessLimits.couldNotCheck', { error: cli.error })
              : !cli.installed
                ? tr('ui.harnessLimits.notInstalled')
                : tr('ui.harnessLimits.notCheckedYet')}
        </div>
      )}
    </div>
  );
}

const NO_LIMITS_NOTE: Record<string, string> = {
  get 'gemini-cli'() { return tr('ui.harnessLimits.geminiNote'); },
  get 'copilot-cli'() { return tr('ui.harnessLimits.copilotNote'); },
  get opencode() { return tr('ui.harnessLimits.opencodeNote'); },
};

/** The ring: how much of the tightest window is used. */
export function Ring({ used, size = 18 }: { used: number; size?: number }) {
  const r = size / 2 - 2;
  const c = 2 * Math.PI * r;
  const tone = toneOf(used);
  return (
    <svg aria-hidden width={size} height={size} viewBox={`0 0 ${size} ${size}`} className="flex-none">
      <circle cx={size / 2} cy={size / 2} r={r} fill="none" stroke="currentColor" strokeOpacity={0.18} strokeWidth={2.6} />
      <circle cx={size / 2} cy={size / 2} r={r} fill="none" strokeWidth={2.6} strokeLinecap="round"
        className={tone === 'ok' ? 'stroke-fg-dim' : tone === 'warn' ? 'stroke-warn-ink' : 'stroke-danger'}
        strokeDasharray={`${(c * Math.min(100, Math.max(0, used))) / 100} ${c}`} transform={`rotate(-90 ${size / 2} ${size / 2})`} />
    </svg>
  );
}

/** The chat box gauge for an agent on a coding agent CLI. Nothing for other agents. */
export function LimitsGauge({ provider }: { provider: string | null | undefined }) {
  const on = isHarness(provider || '');
  const { data, loading, refresh } = useHarnessLimits(on);
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!open) return;
    setNow(Date.now());
    void refresh();
    const onDown = (e: MouseEvent) => { if (rootRef.current && !rootRef.current.contains(e.target as Node)) setOpen(false); };
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setOpen(false); };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => { document.removeEventListener('mousedown', onDown); document.removeEventListener('keydown', onKey); };
  }, [open, refresh]);
  if (!on) return null;
  const cli = cliFor(data, provider);
  const top = tightest(cli);
  if (!cli || (!top && !cli.hit)) return null;
  const used = cli.hit ? 100 : top?.used ?? 0;
  const tone = toneOf(used);
  const label = cli.hit
    ? (resetClock(cli.hit.resets_at) ? tr('ui.harnessLimits.resetsAt', { when: resetClock(cli.hit.resets_at) }) : tr('ui.harnessLimits.outOfUsage'))
    : tr('ui.harnessLimits.leftPercent', { n: top ? left(top) : 100 });
  return (
    <div ref={rootRef} className="relative min-w-0">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-label={tr('ui.harnessLimits.gaugeLabel', { cli: cli.label, state: label })}
        title={top ? `${top.label}: ${label}` : label}
        className={cn(composerBtn, open && 'bg-panel-2 text-fg', tone !== 'ok' && TONE_TEXT[tone])}
      >
        <Ring used={used} />
        {/* Just the number in the chat box; the full reading is in the tooltip. */}
        <span aria-hidden className={cn('tabular-nums', tone === 'ok' && 'hidden sm:inline')}>{cli.hit ? label : `${top ? left(top) : 100}%`}</span>
      </button>
      {open && (
        <>
          <div aria-hidden className="fixed inset-0 z-40 bg-black/40 md:hidden" onClick={() => setOpen(false)} />
          <div role="dialog" aria-label={tr('ui.harnessLimits.planLimitsOf', { cli: cli.label })}
            className={cn(composerPopover, 'md:left-auto md:right-0 md:w-[21rem] md:px-3.5 md:py-3')}>
            <div aria-hidden className="mx-auto mb-2 h-1 w-9 rounded-full bg-line md:hidden" />
            <div className="mb-1 flex items-center gap-2 px-1 md:px-0">
              <span className="min-w-0 flex-1 truncate text-[13.5px] font-semibold">{cli.plan ? `${cli.label} · ${cli.plan}` : cli.label}</span>
              <button type="button" onClick={() => { setNow(Date.now()); void refresh(true); }} disabled={loading}
                className="flex-none rounded px-1.5 py-0.5 font-mono text-[10.5px] text-fg-dim hover:text-fg disabled:opacity-60">
                {loading ? tr('ui.harnessLimits.checking') : cli.checked_at ? tr('ui.harnessLimits.checkedAgo', { ago: timeAgo(cli.checked_at, now) }) : tr('ui.harnessLimits.check')}
              </button>
            </div>
            <div className="px-1 md:px-0">
              <OutLine cli={cli} now={now} />
              {cli.windows.map((w) => <LimitBar key={w.id} w={w} now={now} />)}
              <p className="mt-1.5 text-[11.5px] leading-snug text-fg-dim">{tr('ui.harnessLimits.markExplains')}</p>
              <div className="mt-2 flex justify-end">
                <Link to="/settings/usage" onClick={() => setOpen(false)} className="rounded-md border border-line px-2.5 py-1 text-[12px] text-fg hover:bg-panel-2">
                  {tr('ui.harnessLimits.usagePage')}
                </Link>
              </div>
            </div>
          </div>
        </>
      )}
    </div>
  );
}

interface Fallbacks {
  plans: { provider: string; model: string; label: string; plan: string; left: number | null }[];
  api: { provider: string; model: string }[];
  /** Whether this chat's model is out at all (a Sonnet chat isn't blocked by Fable's week). */
  blocked?: boolean;
  /** When it can go again: the same time a held message is sent at. */
  back_at?: string | null;
  window?: string;
}

interface Held { id: string; at: string; session_id: string }

/** The chat's failed turn, as the server counts turns. */
export interface FailedTurn { turn: number; text: string }

const dismissKey = (cli: CliLimits) => `limitCardDismissed:${cli.key}:${cli.hit?.at || ''}`;

/**
 * Shown above the chat box when the chat's CLI is out of usage: when it comes
 * back, and what to do meanwhile. Send at the reset, another plan, the same
 * model on an API key, any other model, or just dismiss.
 */
export function OutOfUsageCard({
  provider, model, agentLlm, sessionId, failedTurn, busy, onUse,
}: {
  /** The provider this chat's turns run on (the agent's, or a model picked for the chat). */
  provider: string | null | undefined;
  model: string | null | undefined;
  agentLlm?: { provider?: string | null; model?: string | null } | null;
  sessionId: string | null;
  /** The turn that didn't get an answer (null: nothing to send again). */
  failedTurn: FailedTurn | null;
  busy: boolean;
  onUse: (next: ChatModel) => void;
}) {
  const on = isHarness(provider || '');
  const { data } = useHarnessLimits(on);
  const cli = on ? cliFor(data, provider) : undefined;
  const hit = cli?.hit ?? null;
  const [fallbacks, setFallbacks] = useState<Fallbacks | null>(null);
  const [held, setHeld] = useState<Held | null>(null);
  const [error, setError] = useState('');
  const [dismissed, setDismissed] = useState(false);
  const [working, setWorking] = useState(false);
  const wasBusy = useRef(busy);
  // Answers that come back after the person moved to another chat are dropped.
  const currentSid = useRef(sessionId);
  currentSid.current = sessionId;

  // A turn that just ended may have run out: read the limits again.
  useEffect(() => {
    if (wasBusy.current && !busy && on) void loadLimits();
    wasBusy.current = busy;
  }, [busy, on]);

  useEffect(() => {
    setFallbacks(null);
    if (!cli || !hit) return;
    try { setDismissed(localStorage.getItem(dismissKey(cli)) === '1'); } catch { setDismissed(false); }
    let alive = true;
    api.get<Fallbacks>('/usage/harness-limits/fallbacks', { params: { provider: cli.key, model: model || '' } })
      .then((r) => { if (alive) setFallbacks(r.data); })
      .catch(() => { if (alive) setFallbacks({ plans: [], api: [], blocked: true }); });
    return () => { alive = false; };
    // Once per hit.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [cli?.key, hit?.at, model]);

  // A held message stays cancellable whatever this chat's CLI shows now: the
  // hit may have cleared before it goes out, or the chat moved to another model.
  useEffect(() => {
    setHeld(null);
    setError('');
    if (!sessionId) return;
    let alive = true;
    api.get<{ waiting: Held[] }>('/usage/harness-limits/waiting', { params: { session_id: sessionId } })
      .then((r) => { if (alive) setHeld(r.data?.waiting?.[0] ?? null); })
      .catch(() => {});
    return () => { alive = false; };
    // Once per chat and hit, and when a turn ends (a held message may have gone out)
  }, [sessionId, hit?.at, busy]);

  const hold = async () => {
    const sid = sessionId;
    if (!sid || !failedTurn || working) return;
    setError('');
    setWorking(true);
    try {
      // The failed turn itself, on the model the chat is on now (pinned with it).
      const r = await api.post<Held>('/usage/harness-limits/waiting', {
        session_id: sid, turn: failedTurn.turn, expected: failedTurn.text, provider: provider || '', model: model || '',
      });
      if (currentSid.current === sid && r.data?.session_id === sid) setHeld(r.data);
    } catch (e) {
      if (currentSid.current === sid) setError(errorMessage(e));
    } finally {
      setWorking(false);
    }
  };
  /** Cancel the held message; false if it couldn't be (it may have gone out already). */
  const unhold = async (): Promise<boolean> => {
    const item = held;
    const sid = sessionId;
    if (!item) return true;
    if (item.session_id !== sid) { setHeld(null); return false; }
    try {
      await api.delete(`/usage/harness-limits/waiting/${encodeURIComponent(item.id)}`);
      if (currentSid.current === sid) setHeld(null);
      return true;
    } catch (e) {
      if (currentSid.current === sid) {
        setHeld(null);
        setError(tr('ui.harnessLimits.heldGone', { reason: errorMessage(e) }));
      }
      return false;
    }
  };
  // One pending action per failed turn: answering it now takes it out of the
  // queue first, so it can't go out a second time at the reset.
  const use = async (next: ChatModel) => {
    if (working) return;
    setWorking(true);
    try {
      if (held && !(await unhold())) return;
      onUse(next);
    } finally {
      setWorking(false);
    }
  };

  if (busy) return null;
  if (!cli || !hit || (fallbacks && fallbacks.blocked === false)) {
    if (!held || held.session_id !== sessionId) return null;
    return (
      <div role="status" className="mx-auto mb-2 flex w-full max-w-[760px] flex-wrap items-center gap-2 rounded-[12px] border border-line bg-panel px-3.5 py-2 text-[12.5px] text-fg-dim">
        <span className="min-w-0 flex-1">{tr('ui.harnessLimits.heldNote', { when: resetClock(held.at) })}</span>
        <button type="button" onClick={() => void unhold()} className={cn(composerBtn, 'px-2.5')}>{tr('ui.harnessLimits.dontSend')}</button>
        {error && <p role="alert" className="w-full text-[12px] text-danger-ink">{error}</p>}
      </div>
    );
  }
  // Wait for the server's word on this model and its time before showing.
  if (!fallbacks) return null;
  if (dismissed && !held) return null;
  const backAt = fallbacks.back_at ?? null;
  const clock = resetClock(backAt);
  const windowLabel = cli.windows.find((w) => w.id === (fallbacks.window || hit.window))?.label;
  const dismiss = () => {
    try { localStorage.setItem(dismissKey(cli), '1'); } catch { /* this visit only */ }
    setDismissed(true);
  };
  const btn ='inline-flex min-h-11 items-center rounded-lg border border-line bg-panel-2 px-3 text-[12.5px] text-fg transition-colors hover:border-fg-dim md:min-h-8';

  return (
    <div role="status" className="mx-auto mb-2 w-full max-w-[760px] rounded-[12px] border border-line border-l-[3px] border-l-warn-ink bg-panel px-3.5 py-3">
      <div className="flex items-start gap-2.5">
        <Ring used={100} size={22} />
        <div className="min-w-0 flex-1">
          <p className="text-[14px] font-semibold text-fg">
            {clock ? tr('ui.harnessLimits.cardTitleUntil', { cli: cli.label, when: clock }) : tr('ui.harnessLimits.cardTitle', { cli: cli.label })}
          </p>
          <p className="mt-0.5 text-[12.5px] text-fg-dim">
            {windowLabel
              ? tr('ui.harnessLimits.cardWhy', { window: windowLabel, plan: cli.plan ? ` (${cli.plan})` : '' })
              : tr('ui.harnessLimits.cardWhyPlain')}
            {held ? ` ${tr('ui.harnessLimits.heldNote', { when: resetClock(held.at) })}` : ''}
          </p>
        </div>
      </div>
      <div className="mt-2.5 flex flex-wrap gap-1.5">
        {held ? (
          <button type="button" onClick={() => void unhold()} className={btn}>{tr('ui.harnessLimits.dontSend')}</button>
        ) : backAt && sessionId && failedTurn ? (
          <button type="button" disabled={working} onClick={() => void hold()}
            className="inline-flex min-h-11 items-center rounded-lg bg-accent px-3 text-[12.5px] font-medium text-accent-foreground hover:brightness-105 md:min-h-8">
            {tr('ui.harnessLimits.sendAt', { when: clock })}
          </button>
        ) : null}
        {fallbacks?.plans.map((p) => (
          <button key={`plan:${p.provider}`} type="button" disabled={working}
            onClick={() => void use({ provider: p.provider, model: p.model })} className={btn}
            title={p.left !== null ? tr('ui.harnessLimits.planLeft', { n: p.left }) : undefined}>
            {tr('ui.harnessLimits.usePlan', { name: p.plan ? `${p.label} · ${p.plan}` : p.label })}
          </button>
        ))}
        {fallbacks?.api.map((a) => (
          <button key={`api:${a.provider}`} type="button" disabled={working}
            onClick={() => void use({ provider: a.provider, model: a.model })} className={btn}>
            {tr('ui.harnessLimits.useApi', { model: modelName(a.model) || a.model, provider: PROVIDER_LABELS[a.provider] || a.provider })}
          </button>
        ))}
        <ChatModelPicker agentLlm={agentLlm} value={null} forceShow buttonLabel={tr('ui.harnessLimits.anotherModel')}
          onChange={(next) => { if (next) void use(next); }} />
        <button type="button" onClick={dismiss} className={cn(composerBtn, 'px-2.5')}>{tr('ui.harnessLimits.dismiss')}</button>
      </div>
      {fallbacks && !fallbacks.plans.length && !fallbacks.api.length && (
        <p className="mt-2 text-[11.5px] text-fg-dim">{tr('ui.harnessLimits.noFallbacks')}</p>
      )}
      {error && <p role="alert" className="mt-1.5 text-[12px] text-danger-ink">{error}</p>}
    </div>
  );
}

/** The Dashboard's summary: each CLI's tightest window (or that it's out). */
export function LimitsSummaryRows({ now = Date.now() }: { now?: number }) {
  const { data } = useHarnessLimits(true);
  const clis = (data?.clis ?? []).filter((c) => c.windows.length > 0 || c.hit);
  if (!clis.length) return null;
  return (
    <ul className="divide-y divide-line border-t border-line">
      {clis.map((cli) => {
        const top = tightest(cli);
        const used = cli.hit ? 100 : top?.used ?? 0;
        const tone = toneOf(used);
        const clock = resetClock(cli.hit?.resets_at ?? top?.resets_at, now);
        return (
          <li key={`${cli.where ?? 'computer'}:${cli.key}`} className="px-4 py-2.5">
            <div className="flex items-baseline justify-between gap-2 text-[12.5px]">
              <span className="min-w-0 truncate">
                <span className="font-medium text-fg">{cliTitle(cli)}</span>
                {top && <span className="text-fg-dim"> · {top.label}</span>}
              </span>
              <span className={cn('flex-none tabular-nums', tone === 'ok' ? 'text-fg' : TONE_TEXT[tone])}>
                {cli.hit ? tr('ui.harnessLimits.outShort') : tr('ui.harnessLimits.leftPercent', { n: top ? left(top) : 100 })}
              </span>
            </div>
            <div className="relative mt-1 h-[6px] rounded-full bg-panel-2" aria-hidden>
              <span className={cn('absolute inset-y-0 left-0 rounded-full', TONE_BAR[tone])} style={{ width: `${used}%` }} />
              {top && !cli.hit && elapsed(top, now) !== null && (
                <span className="absolute -bottom-[3px] -top-[3px] w-[2px] -translate-x-1/2 rounded-full bg-fg/55" style={{ left: `${elapsed(top, now)}%` }} />
              )}
            </div>
            {clock && <div className="mt-1 text-[11.5px] text-fg-dim">{tr('ui.harnessLimits.resetsAt', { when: clock })}</div>}
          </li>
        );
      })}
    </ul>
  );
}
