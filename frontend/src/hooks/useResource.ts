import { useCallback, useEffect, useRef, useState } from 'react';
import { api, errorMessage } from '@/lib/api';

/**
 * Fetch a resource from the API with loading/error/refetch state.
 * Pass `null` as the path to skip fetching.
 *
 * Only the newest request may write: when the path changes (or refetch runs
 * again) while an older request is still out, the older answer is dropped.
 * Without this, switching quickly from A to B could let A's late answer land
 * last, leaving `data` and `loadedPath` on A while the caller waits for B.
 */
export function useResource<T = unknown>(path: string | null) {
  const [data, setData] = useState<T | null>(null);
  // Which path `data` came from, so callers can tell stale data apart
  // right after the path changes.
  const [loadedPath, setLoadedPath] = useState<string | null>(null);
  const [loading, setLoading] = useState<boolean>(path !== null);
  const [error, setError] = useState<string | null>(null);
  const latestRef = useRef(0);

  const refetch = useCallback(async (opts?: { silent?: boolean }) => {
    if (path === null) {
      // Nothing to fetch any more: drop whatever is still out, and stop
      // showing it as loading (its own answer no longer will).
      latestRef.current += 1;
      setLoading(false);
      return;
    }
    const request = ++latestRef.current;
    // silent: refresh data without flipping `loading` (for background polls).
    // Explicit === true guard: onClick={refetch} passes a MouseEvent as opts.
    if (!(opts && opts.silent === true)) setLoading(true);
    setError(null);
    try {
      const res = await api.get<T>(path);
      if (request !== latestRef.current) return;
      setData(res.data);
      setLoadedPath(path);
    } catch (e) {
      if (request !== latestRef.current) return;
      setError(errorMessage(e));
    } finally {
      if (request === latestRef.current) setLoading(false);
    }
  }, [path]);

  useEffect(() => {
    refetch();
  }, [refetch]);

  return { data, loading, error, refetch, setData, loadedPath };
}
