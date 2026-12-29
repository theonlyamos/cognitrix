import { useCallback, useEffect, useMemo, useSyncExternalStore } from 'react';
import { loadCustomAcpHarnesses, type CustomAcpHarness } from '@/lib/codingClis';
import {
  getCustomAcpLabelsVersion,
  setCustomAcpLabels,
  subscribeCustomAcpLabels,
} from '@/lib/providers';

interface CacheSnapshot {
  harnesses: CustomAcpHarness[];
  loaded: boolean;
  available: boolean;
  loading: boolean;
  error: unknown;
}

const INITIAL_SNAPSHOT: CacheSnapshot = {
  harnesses: [],
  loaded: false,
  available: false,
  loading: false,
  error: null,
};

let snapshot: CacheSnapshot = INITIAL_SNAPSHOT;
let inflight: Promise<CustomAcpHarness[] | null> | null = null;
let generation = 0;
const listeners = new Set<() => void>();

function emit(): void {
  for (const listener of listeners) listener();
}

function subscribeCache(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

function getCacheSnapshot(): CacheSnapshot {
  return snapshot;
}

function startFetch(force = false): Promise<CustomAcpHarness[] | null> {
  if (!force && snapshot.loaded && !snapshot.error) {
    return Promise.resolve(snapshot.available ? snapshot.harnesses : null);
  }
  if (!force && inflight) return inflight;

  const gen = ++generation;
  snapshot = { ...snapshot, loading: true, error: null };
  emit();

  const req = loadCustomAcpHarnesses()
    .then((res) => {
      if (gen !== generation) return res ? res.harnesses : null;
      inflight = null;
      if (res === null) {
        snapshot = {
          harnesses: [],
          loaded: true,
          available: false,
          loading: false,
          error: null,
        };
        emit();
        return null;
      }
      snapshot = {
        harnesses: res.harnesses,
        loaded: true,
        available: true,
        loading: false,
        error: null,
      };
      emit();
      return res.harnesses;
    })
    .catch((err) => {
      if (gen !== generation) return null;
      inflight = null;
      snapshot = {
        ...snapshot,
        loaded: false,
        loading: false,
        error: err,
      };
      emit();
      return null;
    });

  inflight = req;
  return req;
}

/** Subscribe to reactive custom ACP label changes so components using
 *  `providerLabel('acp:*')` re-render automatically when labels hydrate or change. */
export function useCustomAcpLabelsVersion(): number {
  return useSyncExternalStore(
    subscribeCustomAcpLabels,
    getCustomAcpLabelsVersion,
    getCustomAcpLabelsVersion,
  );
}

/** Invalidate the shared custom ACP harness cache (e.g. after saving or deleting
 *  a custom harness in Settings). Active subscribers will re-fetch on next check. */
export function invalidateCustomAcpHarnessesCache(nextHarnesses?: CustomAcpHarness[]): void {
  generation += 1;
  inflight = null;
  if (nextHarnesses) {
    setCustomAcpLabels(nextHarnesses);
    snapshot = {
      harnesses: nextHarnesses,
      loaded: true,
      available: true,
      loading: false,
      error: null,
    };
  } else {
    snapshot = INITIAL_SNAPSHOT;
  }
  emit();
}

/** Reset cache for tests. */
export function clearCustomAcpHarnessesCache(): void {
  generation += 1;
  inflight = null;
  snapshot = INITIAL_SNAPSHOT;
  emit();
}

/** Lazily hydrate configured custom `acp:*` harnesses and labels from
 *  `/system/coding-agents/acp/custom` without needing to visit Settings first.
 *  Also subscribes to reactive custom ACP label updates. */
export function useCustomAcpHarnesses(options?: { enabled?: boolean }) {
  const enabled = options?.enabled ?? true;
  const state = useSyncExternalStore(subscribeCache, getCacheSnapshot, getCacheSnapshot);
  // Subscribe to label mutations so providerLabel('acp:*') always re-renders.
  useCustomAcpLabelsVersion();

  useEffect(() => {
    if (!enabled) return;
    if (!state.loaded && !state.loading && !state.error) {
      void startFetch(false);
    }
  }, [enabled, state.loaded, state.loading, state.error]);

  const enabledHarnesses = useMemo(
    () => state.harnesses.filter((h) => h.enabled !== false),
    [state.harnesses],
  );

  const refresh = useCallback(() => startFetch(true), []);

  return {
    harnesses: state.harnesses,
    enabledHarnesses,
    loaded: state.loaded,
    available: state.available,
    loading: state.loading,
    error: state.error,
    refresh,
  };
}
