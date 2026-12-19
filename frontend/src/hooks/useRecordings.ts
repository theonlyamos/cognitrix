import { useEffect, useMemo } from 'react';
import { useResource } from '@/hooks/useResource';
import { usePolling } from '@/hooks/usePolling';
import { parseRecordings, recordingsPath } from '@/lib/recordings';

/**
 * A run's or a chat's recordings, read from the server. While one is still
 * recording (or the run is live) the list is read again every few seconds;
 * `refreshKey` reads it again whenever it changes.
 */
export function useRecordings(by: { runId?: string | null; chatId?: string | null }, opts: { live?: boolean; refreshKey?: unknown } = {}) {
  const path = recordingsPath(by);
  const { data, refetch, loadedPath } = useResource<unknown>(path);
  const recordings = useMemo(() => (loadedPath === path ? parseRecordings(data) : []), [data, loadedPath, path]);
  const pending = recordings.some((r) => r.status === 'recording');
  usePolling(() => refetch({ silent: true }), 5000, !!path && (pending || !!opts.live));
  const first = useMemo(() => ({ key: opts.refreshKey }), []); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    if (opts.refreshKey !== first.key) void refetch({ silent: true });
  }, [opts.refreshKey, first, refetch]);
  return { recordings, refetch };
}
