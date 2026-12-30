import { useCallback, useEffect, useSyncExternalStore } from 'react';
import { api } from '@/lib/api';
import { dateLocale, tr } from '@/lib/i18n';

// Plan limits of the coding agent CLIs (Claude Code, Codex, Antigravity...),
// read by the engine from the CLIs themselves (usage/harness_limits.py). One
// copy for the whole page: the chat box gauge, the Usage page and the
// Dashboard all read it, and it refreshes every two minutes while shown.

export interface LimitWindow {
  id: string;
  label: string;
  /** 0-100 */
  used: number;
  resets_at: string | null;
  minutes: number | null;
  kind: string;
  stale?: boolean;
}

export interface CliLimits {
  key: string;
  label: string;
  installed: boolean;
  reports_limits: boolean;
  plan: string;
  windows: LimitWindow[];
  checked_at: string | null;
  error: string;
  hit: { window: string; resets_at: string | null; at: string; message: string } | null;
  /** Where the CLI runs: this computer, or the person's sandbox computer on
   *  their own plan sign-in (common/sandbox_plans.py). */
  where?: 'computer' | 'sandbox';
}

/** The CLI's name, with "in your sandbox" for one running there. */
export const cliTitle = (cli: CliLimits) =>
  cli.where === 'sandbox' ? tr('ui.harnessLimits.inSandbox', { cli: cli.label }) : cli.label;

interface Snapshot {
  clis: CliLimits[];
  now: string;
}

let state: { data: Snapshot | null; loading: boolean; error: string } = { data: null, loading: false, error: '' };
const listeners = new Set<() => void>();
let users = 0;
let timer: ReturnType<typeof setInterval> | null = null;
let pending: Promise<void> | null = null;
let lastFetch = 0;
// Bumped on sign-in, sign-out and plan changes: an answer to an older request
// (maybe another person's) is dropped instead of shown.
let generation = 0;
const POLL_MS = 2 * 60_000;

function set(next: Partial<typeof state>) {
  state = { ...state, ...next };
  listeners.forEach((l) => l());
}

/** Read the limits again. `refresh` asks the CLIs too (at most once a minute each); `force` always does. */
export function loadLimits(opts: { refresh?: boolean; force?: boolean } = {}): Promise<void> {
  if (pending && !opts.force) return pending;
  set({ loading: true });
  lastFetch = Date.now();
  const gen = generation;
  const params = opts.force ? { force: true } : opts.refresh ? { refresh: true } : {};
  const request: Promise<void> = api
    .get<Snapshot>('/usage/harness-limits', { params })
    .then((r) => {
      if (gen === generation) set({ data: r.data && Array.isArray(r.data.clis) ? r.data : { clis: [], now: '' }, error: '' });
    })
    .catch(() => { if (gen === generation) set({ error: tr('ui.harnessLimits.couldNotLoad') }); })
    .finally(() => {
      if (pending === request) pending = null;
      if (gen === generation) set({ loading: false });
    });
  pending = request;
  return request;
}

/** Test hook. */
export function resetLimitsStore() {
  generation += 1;
  state = { data: null, loading: false, error: '' };
  pending = null;
  lastFetch = 0;
}

/** Drop what's shown (sign-in, sign-out, a plan sign-in saved or removed):
 *  the readings are per person. Anything still open reads them again. */
export function forgetLimits() {
  resetLimitsStore();
  listeners.forEach((l) => l());
  if (users > 0) void loadLimits({ refresh: true });
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** The shared limits, kept fresh while any component uses them. */
export function useHarnessLimits(enabled = true) {
  const snap = useSyncExternalStore(subscribe, () => state);
  useEffect(() => {
    if (!enabled) return;
    users += 1;
    // The first reader asks the CLIs too; later ones reuse what's loaded.
    if (!state.data || Date.now() - lastFetch > POLL_MS) void loadLimits({ refresh: true });
    if (!timer) {
      timer = setInterval(() => {
        if (typeof document === 'undefined' || document.visibilityState === 'visible') void loadLimits({ refresh: true });
      }, POLL_MS);
    }
    return () => {
      users -= 1;
      if (users <= 0 && timer) {
        clearInterval(timer);
        timer = null;
      }
    };
  }, [enabled]);
  const refresh = useCallback((force = false) => loadLimits({ refresh: true, force }), []);
  return { ...snap, refresh };
}

export function cliFor(data: Snapshot | null, provider: string | null | undefined): CliLimits | undefined {
  const key = (provider || '').toLowerCase();
  // Prefer a local CLI reading when present, else include sandbox CLI readings.
  return data?.clis.find((c) => c.key === key && c.where !== 'sandbox')
    ?? data?.clis.find((c) => c.key === key);
}

/** The window with the least left (what the gauge shows). */
export function tightest(cli: CliLimits | undefined): LimitWindow | undefined {
  if (!cli) return undefined;
  return [...cli.windows].sort((a, b) => b.used - a.used)[0];
}

export type Tone = 'ok' | 'warn' | 'bad';
export function toneOf(used: number): Tone {
  return used >= 95 ? 'bad' : used >= 80 ? 'warn' : 'ok';
}
export const TONE_TEXT: Record<Tone, string> = { ok: 'text-fg-dim', warn: 'text-warn-ink', bad: 'text-danger-ink' };
export const TONE_BAR: Record<Tone, string> = { ok: 'bg-accent', warn: 'bg-warn-ink', bad: 'bg-danger' };

/** How much of the window has passed (0-100), when its length and reset are known. */
export function elapsed(w: LimitWindow, now = Date.now()): number | null {
  if (!w.minutes || !w.resets_at) return null;
  const left = (Date.parse(w.resets_at) - now) / 60_000;
  if (!Number.isFinite(left)) return null;
  return Math.max(0, Math.min(100, 100 - (left / w.minutes) * 100));
}

export type Pace = 'ahead' | 'on' | 'under';
/** Using it faster than the window is passing ("ahead"), about as fast, or slower. */
export function paceOf(w: LimitWindow, now = Date.now()): Pace | null {
  const passed = elapsed(w, now);
  if (passed === null) return null;
  if (w.used > passed + 8) return 'ahead';
  if (w.used < passed - 8) return 'under';
  return 'on';
}

export function paceLabel(p: Pace): string {
  return p === 'ahead' ? tr('ui.harnessLimits.aheadOfPace') : p === 'under' ? tr('ui.harnessLimits.underPace') : tr('ui.harnessLimits.onPace');
}

export function left(w: LimitWindow): number {
  return Math.max(0, Math.round(100 - w.used));
}

/** "3:40 PM" today, "Mon 9:00 AM" this week, "Jan 1" further out. */
export function resetClock(iso: string | null | undefined, now = Date.now()): string {
  if (!iso) return '';
  const when = new Date(iso);
  if (Number.isNaN(when.getTime())) return '';
  const days = (when.getTime() - now) / 86_400_000;
  const time = when.toLocaleTimeString(dateLocale(), { hour: 'numeric', minute: '2-digit' });
  const sameDay = new Date(now).toDateString() === when.toDateString();
  if (sameDay) return time;
  if (days < 6.5) return `${when.toLocaleDateString(dateLocale(), { weekday: 'short' })} ${time}`;
  return when.toLocaleDateString(dateLocale(), { month: 'short', day: 'numeric' });
}

/** "in 1 h 48 m", "in 23 m"; '' when more than a day away or past. */
export function resetIn(iso: string | null | undefined, now = Date.now()): string {
  if (!iso) return '';
  const mins = Math.round((Date.parse(iso) - now) / 60_000);
  if (!Number.isFinite(mins) || mins <= 0 || mins > 24 * 60) return '';
  const h = Math.floor(mins / 60);
  const m = mins % 60;
  return h ? tr('ui.harnessLimits.inHoursMinutes', { h, m }) : tr('ui.harnessLimits.inMinutes', { m });
}
