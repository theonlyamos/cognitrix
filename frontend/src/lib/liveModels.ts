import { useCallback, useEffect, useState } from 'react';
import { api } from '@/lib/api';
import { MODELS } from '@/lib/providers';

/** What GET /providers/{id}/models gives (providers/live_models.py). */
export interface LiveModels {
  /** What the provider (or coding agent CLI) lists for this engine, newest first, retiring ones left out. */
  models: string[];
  live: boolean;
  reason?: string;
  /** The provider's own display names, where it gives them. */
  names?: Record<string, string>;
  /** Retired or retiring models and the date they stop working. */
  retired?: Record<string, string>;
  /** `models` is everything it can use, so a built-in model missing from it is gone. */
  complete?: boolean;
  /** When the engine last fetched the list (ISO). */
  fetched_at?: string;
}

export const EMPTY_MODELS: LiveModels = { models: [], live: false };

/** Fired on window with the provider id (or '*') when lists change, so every open picker updates. */
export const MODELS_CHANGED_EVENT = 'cognitrix:models-changed';

// The engine keeps lists 10 minutes; a page asks again after that, on its own.
export const MODELS_TTL_MS = 10 * 60 * 1000;

const record = (value: unknown): Record<string, string> =>
  value && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, string>) : {};

const cache = new Map<string, { at: number; pending: Promise<LiveModels> }>();

function stale(provider: string): boolean {
  const hit = cache.get(provider);
  return !hit || Date.now() - hit.at > MODELS_TTL_MS;
}

function announce(provider: string) {
  if (typeof window !== 'undefined') window.dispatchEvent(new CustomEvent(MODELS_CHANGED_EVENT, { detail: provider }));
}

/** The provider's list, from this page's copy while it is under 10 minutes old.
 *  `refresh` asks the provider again now (and updates every open picker). */
export function fetchProviderModels(provider: string, opts: { refresh?: boolean } = {}): Promise<LiveModels> {
  if (!provider) return Promise.resolve(EMPTY_MODELS);
  if (!opts.refresh && !stale(provider)) return cache.get(provider)!.pending;
  const url = `/providers/${encodeURIComponent(provider)}/models${opts.refresh ? '?refresh=true' : ''}`;
  const pending = api
    .get<LiveModels>(url)
    .then((r) => ({
      models: Array.isArray(r.data?.models) ? r.data.models : [],
      live: Boolean(r.data?.live),
      reason: r.data?.reason,
      names: record(r.data?.names),
      retired: record(r.data?.retired),
      complete: Boolean(r.data?.complete),
      fetched_at: r.data?.fetched_at,
    }))
    .catch(() => {
      cache.delete(provider); // ask again next time
      return EMPTY_MODELS;
    });
  cache.set(provider, { at: Date.now(), pending });
  if (opts.refresh) void pending.then(() => announce(provider));
  return pending;
}

/** Forget fetched lists, e.g. after a key change: open pickers ask again. */
export function clearModelCache() {
  cache.clear();
  announce('*');
}

/**
 * The built-in models still worth offering: those the provider hasn't
 * retired and, when its list is complete, still lists. `keep` stays whatever
 * (the model already picked, so a picker never loses it).
 */
export function currentModels(provider: string, found: LiveModels, keep: string[] = []): string[] {
  const builtIn = MODELS[provider] || [];
  const retired = found.retired || {};
  const listed = new Set(found.models);
  const checkListed = Boolean(found.complete) && found.models.length > 0;
  return builtIn.filter((m) => keep.includes(m) || (!(m in retired) && (!checkListed || listed.has(m))));
}

/**
 * A provider's live list for a picker. Asks when `active` turns on or the
 * provider changes, again when the page comes back into view after the list
 * went stale, and whenever another picker refreshed it. `refresh()` asks the
 * provider now.
 */
export function useProviderModels(provider: string, active = true) {
  const [found, setFound] = useState<LiveModels>(EMPTY_MODELS);
  const [refreshing, setRefreshing] = useState(false);

  useEffect(() => {
    if (!active || !provider) return;
    let alive = true;
    const load = () => { void fetchProviderModels(provider).then((r) => { if (alive) setFound(r); }); };
    setFound(EMPTY_MODELS);
    load();
    const onChanged = (e: Event) => {
      const which = (e as CustomEvent<string>).detail;
      if (which === provider || which === '*') load();
    };
    const onBack = () => {
      if (document.visibilityState === 'visible' && stale(provider)) load();
    };
    const timer = window.setInterval(() => { if (document.visibilityState === 'visible') load(); }, MODELS_TTL_MS + 1000);
    window.addEventListener(MODELS_CHANGED_EVENT, onChanged);
    window.addEventListener('focus', onBack);
    document.addEventListener('visibilitychange', onBack);
    return () => {
      alive = false;
      window.clearInterval(timer);
      window.removeEventListener(MODELS_CHANGED_EVENT, onChanged);
      window.removeEventListener('focus', onBack);
      document.removeEventListener('visibilitychange', onBack);
    };
  }, [provider, active]);

  const refresh = useCallback(async () => {
    if (!provider) return;
    setRefreshing(true);
    try {
      setFound(await fetchProviderModels(provider, { refresh: true }));
    } finally {
      setRefreshing(false);
    }
  }, [provider]);

  return { found, refreshing, refresh };
}
