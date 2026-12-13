import { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '@/lib/api';
import { MODELS } from '@/lib/providers';

/** What GET /providers/{id}/models gives (providers/live_models.py). */
export interface LiveModels {
  /** What the provider (or coding agent CLI) lists, newest first, retiring ones left out. */
  models: string[];
  /** False: an older saved list (with fetched_at) or none at all. */
  live: boolean;
  reason?: string;
  /** The provider's own display names, where it gives them. */
  names?: Record<string, string>;
  /** Retired or retiring models and the date they stop working ('' when unknown). */
  retired?: Record<string, string>;
  /** `models` is everything it can use, so a built-in model missing from it is gone. */
  complete?: boolean;
  /** When the engine last fetched the list (ISO). */
  fetched_at?: string;
  /** The engine couldn't be reached at all (this page's own request failed). */
  failed?: boolean;
  /** An older list, shown while the engine fetches a new one: ask again shortly. */
  updating?: boolean;
  /** It may be another sign-in's list (a CLI's previous account): shown, but
   *  never used to hide models, and never kept if its replacement fails. */
  provisional?: boolean;
}

export const EMPTY_MODELS: LiveModels = { models: [], live: false };

/** Fired on window with `{ key, origin }` (key '*' for all) when lists change, so every open picker updates. */
export const MODELS_CHANGED_EVENT = 'cognitrix:models-changed';

// The engine keeps lists 10 minutes; a page asks again after that, on its own.
export const MODELS_TTL_MS = 10 * 60 * 1000;
// A list the engine couldn't get (only the built-in one shows) is asked for
// again this soon, so opening the picker again never needs a Refresh.
export const MISSING_TTL_MS = 20 * 1000;
// While the engine fetches a new list behind an older one, ask this often.
export const UPDATING_POLL_MS = 1500;
const UPDATING_MAX_POLLS = 60;

const record = (value: unknown): Record<string, string> =>
  value && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, string>) : {};

/** One list per provider, and per agent where an agent's own key may list other models. */
export const listKey = (provider: string, agentId?: string | null) => `${provider}|${agentId || ''}`;

let generation = 0;
// Moves on whenever keys or addresses change (clearModelCache): a list shown
// before that may not be the new settings' list.
let settingsGen = 0;
const cache = new Map<string, { at: number; gen: number; ttl: number; pending: Promise<LiveModels> }>();

function stale(key: string): boolean {
  const hit = cache.get(key);
  return !hit || Date.now() - hit.at > hit.ttl;
}

/** How long an answer stands: a real list 10 minutes, an older one being
 *  updated not at all, no list (or a saved one) briefly. */
function ttlFor(found: LiveModels): number {
  if (found.updating) return 0;
  if (found.live && !found.failed) return MODELS_TTL_MS;
  return MISSING_TTL_MS;
}

function announce(key: string, origin?: number) {
  if (typeof window !== 'undefined') window.dispatchEvent(new CustomEvent(MODELS_CHANGED_EVENT, { detail: { key, origin } }));
}

let pickers = 0;

/** The provider's list, from this page's copy while it is under 10 minutes old.
 *  `refresh` asks the provider again now (and updates every open picker). */
export function fetchProviderModels(
  provider: string, opts: { refresh?: boolean; agentId?: string | null; origin?: number } = {},
): Promise<LiveModels> {
  if (!provider) return Promise.resolve(EMPTY_MODELS);
  const key = listKey(provider, opts.agentId);
  if (!opts.refresh && !stale(key)) return cache.get(key)!.pending;
  const query = new URLSearchParams();
  if (opts.refresh) query.set('refresh', 'true');
  if (opts.agentId) query.set('agent_id', opts.agentId);
  const qs = query.toString();
  const gen = ++generation;
  const pending = api
    .get<LiveModels>(`/providers/${encodeURIComponent(provider)}/models${qs ? `?${qs}` : ''}`)
    .then((r) => ({
      models: Array.isArray(r.data?.models) ? r.data.models : [],
      live: Boolean(r.data?.live),
      reason: r.data?.reason,
      names: record(r.data?.names),
      retired: record(r.data?.retired),
      complete: Boolean(r.data?.complete),
      fetched_at: r.data?.fetched_at,
      updating: Boolean(r.data?.updating),
      provisional: Boolean(r.data?.provisional),
    }))
    .catch((): LiveModels => {
      // Only the latest request may drop the entry: an older failure leaves a newer one be.
      if (cache.get(key)?.gen === gen) cache.delete(key);
      return { ...EMPTY_MODELS, failed: true };
    });
  const entry = { at: Date.now(), gen, ttl: MODELS_TTL_MS, pending };
  cache.set(key, entry);
  void pending.then((found) => { entry.ttl = ttlFor(found); });
  if (opts.refresh) void pending.then(() => announce(key, opts.origin));
  return pending;
}

/** Forget fetched lists (and which providers are usable), e.g. after a key or
 *  address change: open pickers ask again. */
export function clearModelCache() {
  generation += 1;
  settingsGen += 1;
  cache.clear();
  announce('*');
}

/**
 * The built-in models still worth offering: those the provider hasn't
 * retired and, when its list is complete (even empty), still lists. `keep`
 * stays whatever (a saved or picked model, so a picker never loses it).
 */
export function currentModels(provider: string, found: LiveModels, keep: string[] = []): string[] {
  const builtIn = MODELS[provider] || [];
  // Another account's list says nothing about what this one has.
  const retired = found.provisional ? {} : found.retired || {};
  const listed = new Set(found.models);
  const checkListed = Boolean(found.complete) && !found.provisional;
  return builtIn.filter((m) => keep.includes(m) || (!(m in retired) && (!checkListed || listed.has(m))));
}

/**
 * A provider's live list for a picker. Asks when `active` turns on or the
 * provider changes, again when the page comes back into view after the list
 * went stale, and whenever another picker refreshed it. `refresh()` asks the
 * provider now. Only the latest answer for the provider shown is used, so a
 * slow one can never fill another provider's list.
 */
export function useProviderModels(provider: string, active = true, agentId?: string | null) {
  const key = listKey(provider, agentId);
  // gen: which settings the shown list belongs to (settingsGen).
  const [state, setState] = useState<{ key: string; gen: number; found: LiveModels }>({ key, gen: settingsGen, found: EMPTY_MODELS });
  const [refreshing, setRefreshing] = useState<string | null>(null);
  const [refreshFailed, setRefreshFailed] = useState<string | null>(null);
  const latest = useRef(0);
  const me = useRef(0);
  if (!me.current) me.current = ++pickers;
  const current = useRef(key);
  current.current = key;
  // The one follow-up ask while an older list is shown, and how many this round.
  const poll = useRef<number | undefined>(undefined);
  const polls = useRef(0);
  // A Refresh in progress owns the next step: timers and other asks wait.
  const busy = useRef(false);

  const apply = useCallback((forKey: string, ticket: number, next: LiveModels) => {
    if (ticket !== latest.current || forKey !== current.current) return;
    const gen = settingsGen;
    setState((prev) => {
      // No list this time (the engine or provider unreachable): keep what was
      // shown for this same list and these same settings, unless it may be
      // another account's. A dated saved list is an answer, not a gap.
      const missing = next.failed || (!next.live && next.models.length === 0 && !next.fetched_at);
      if (missing && prev.key === forKey && prev.gen === gen && prev.found.models.length > 0 && !prev.found.provisional) {
        return prev.found.updating ? { ...prev, found: { ...prev.found, updating: false } } : prev;
      }
      return { key: forKey, gen, found: next };
    });
  }, []);

  /** Stop waiting on an update: what's shown is what there is. */
  const settle = useCallback((forKey: string) => {
    setState((prev) => {
      if (prev.key !== forKey || !prev.found.updating) return prev;
      // Another account's list never stays once its replacement isn't coming.
      if (prev.found.provisional) return { ...prev, found: EMPTY_MODELS };
      return { ...prev, found: { ...prev.found, updating: false } };
    });
  }, []);

  useEffect(() => {
    if (!active || !provider) return;
    let alive = true;
    polls.current = 0;
    const stopPoll = () => { window.clearTimeout(poll.current); poll.current = undefined; };
    const load = () => {
      if (busy.current) return;
      stopPoll();
      const ticket = ++latest.current;
      void fetchProviderModels(provider, { agentId }).then((r) => {
        // Superseded (or closed): a newer ask owns the list and its timer.
        if (!alive || ticket !== latest.current) return;
        apply(key, ticket, r);
        const waiting = r.updating || (r.failed && polls.current > 0);
        if (!waiting) { polls.current = 0; return; }
        if (polls.current >= UPDATING_MAX_POLLS) { polls.current = 0; settle(key); return; }
        polls.current += 1;
        poll.current = window.setTimeout(() => { if (alive && ticket === latest.current) load(); }, UPDATING_POLL_MS);
      });
    };
    setState((prev) => (prev.key === key ? prev : { key, gen: settingsGen, found: EMPTY_MODELS }));
    setRefreshFailed(null);
    load();
    const onChanged = (e: Event) => {
      const detail = (e as CustomEvent<{ key: string; origin?: number }>).detail;
      // The picker that refreshed already has the answer.
      if (detail?.origin === me.current) return;
      if (detail?.key === '*') polls.current = 0;
      if (detail?.key === key || detail?.key === '*') load();
    };
    const onBack = () => {
      if (document.visibilityState === 'visible' && stale(key)) load();
    };
    const timer = window.setInterval(() => { if (document.visibilityState === 'visible') load(); }, MODELS_TTL_MS + 1000);
    window.addEventListener(MODELS_CHANGED_EVENT, onChanged);
    window.addEventListener('focus', onBack);
    document.addEventListener('visibilitychange', onBack);
    return () => {
      alive = false;
      stopPoll();
      polls.current = 0;
      window.clearInterval(timer);
      window.removeEventListener(MODELS_CHANGED_EVENT, onChanged);
      window.removeEventListener('focus', onBack);
      document.removeEventListener('visibilitychange', onBack);
    };
  }, [key, provider, agentId, active, apply, settle]);

  const refresh = useCallback(async () => {
    if (!provider) return;
    const forKey = key;
    busy.current = true;
    window.clearTimeout(poll.current);
    poll.current = undefined;
    polls.current = 0;
    const ticket = ++latest.current;
    setRefreshing(forKey);
    setRefreshFailed(null);
    try {
      const next = await fetchProviderModels(provider, { refresh: true, agentId, origin: me.current });
      apply(forKey, ticket, next);
      if (ticket === latest.current && forKey === current.current && (next.failed || !next.live)) {
        setRefreshFailed(forKey);
        settle(forKey);
      }
    } finally {
      busy.current = false;
      setRefreshing((r) => (r === forKey ? null : r));
    }
  }, [key, provider, agentId, apply, settle]);

  const found = state.key === key ? state.found : EMPTY_MODELS;
  return { found, refreshing: refreshing === key, refreshFailed: refreshFailed === key, refresh };
}
