import { useCallback, useEffect, useRef, useState } from 'react';
import { errorMessage } from '@/lib/api';
import { freshGet, keptAnswer, sharedGet, type GetParams } from '@/lib/sharedGet';

/**
 * Fetch a resource from the API with loading/error/refetch state.
 * Pass `null` as the path to skip fetching.
 *
 * Only the newest request may write: when the path changes (or refetch runs
 * again) while an older request is still out, the older answer is dropped.
 * Without this, switching quickly from A to B could let A's late answer land
 * last, leaving `data` and `loadedPath` on A while the caller waits for B.
 *
 * `params` are query values sent with the read (pass a constant such as
 * `LIGHT`, not a new object each render).
 */
export function useResource<T = unknown>(path: string | null, params?: GetParams) {
  // A list this session already read (agents, chats, ...) is on screen from
  // the first paint; the server is still asked, and its answer replaces it.
  // Read with the same params: `/agents` with LIGHT is another list than `/agents`.
  const [kept] = useState<T | undefined>(() => (path === null ? undefined : keptAnswer<T>(path, params)));
  const [data, setData] = useState<T | null>(kept ?? null);
  // Which path `data` came from, so callers can tell stale data apart
  // right after the path changes.
  const [loadedPath, setLoadedPath] = useState<string | null>(kept === undefined ? null : path);
  const [loading, setLoading] = useState<boolean>(path !== null && kept === undefined);
  const [error, setError] = useState<string | null>(null);
  const latestRef = useRef(0);
  // The path and params whose kept list is on screen until their first read
  // settles. Not cleared when that read starts: React's StrictMode runs the
  // first effect twice, and the second run must stay as quiet as the first.
  const showsKeptRef = useRef<{ path: string | null; params?: GetParams } | null>(kept === undefined ? null : { path, params });

  // first: the read made when this part appears (or its path changes). It
  // may share an answer another part is reading or read a moment ago; a
  // refetch someone asks for always goes to the server.
  const load = useCallback(async (first: boolean, opts?: { silent?: boolean; throwOnError?: boolean }) => {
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
    // A kept list already on screen is refreshed the same quiet way.
    const shown = showsKeptRef.current;
    const showsKept = shown !== null && shown.path === path && shown.params === params;
    const quiet = (opts && opts.silent === true) || (first && showsKept);
    if (!showsKept) showsKeptRef.current = null;
    if (!quiet) setLoading(true);
    setError(null);
    try {
      const answer = await (first ? sharedGet<T>(path, params) : freshGet<T>(path, params));
      if (request !== latestRef.current) return;
      showsKeptRef.current = null;
      setData(answer);
      setLoadedPath(path);
    } catch (e) {
      if (request === latestRef.current) {
        showsKeptRef.current = null;
        setError(errorMessage(e));
      }
      if (opts?.throwOnError) throw e;
    } finally {
      if (request === latestRef.current) setLoading(false);
    }
  }, [path, params]);

  const refetch = useCallback((opts?: { silent?: boolean; throwOnError?: boolean }) => load(false, opts), [load]);

  useEffect(() => {
    void load(true);
    // Unmounted (or about to read again): an answer still out must not land.
    return () => { latestRef.current += 1; };
  }, [load]);

  return { data, loading, error, refetch, setData, loadedPath };
}
