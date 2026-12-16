import { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '@/lib/api';

export interface ChatRunSummary {
  run_id: string;
  session_id: string;
  agent_id: string;
  status: string;
  started_at: string;
  prompt?: string;
  /** Saved history entries that existed before this turn started. */
  history_len?: number;
  /** This turn folded older history into a summary before its first save:
   * the unfolded length, and how that summary starts. */
  history_fold?: { before?: number; head?: string };
  /** Messages sent while it runs that the agent hasn't read yet. */
  inbox?: { id: string; content: string; source?: string }[];
}

/**
 * How many saved entries come before the running turn (in server-global
 * sequence coordinates). A turn that folded older history into a summary saves
 * the shorter history at its first checkpoint: until then the saved history is
 * still the unfolded one, so the boundary follows whichever of the two the
 * loaded history is.
 *
 * When only a tail page is loaded (`startIndex > 0`), callers slice the page at
 * `Math.max(0, Math.min(page.length, boundary - startIndex))`.
 */
export function replayBoundary(
  saved: unknown[],
  run: Pick<ChatRunSummary, 'history_len' | 'history_fold'>,
  opts?: { startIndex?: number; total?: number },
): number {
  const startIndex = typeof opts?.startIndex === 'number' && opts.startIndex > 0 ? opts.startIndex : 0;
  const total = typeof opts?.total === 'number' ? opts.total : startIndex + saved.length;
  if (typeof run.history_len !== 'number') return total;
  const fold = run.history_fold;
  if (fold && typeof fold.before === 'number' && typeof fold.head === 'string') {
    let folded: boolean;
    if (startIndex === 0) {
      const first = saved[0] as { type?: unknown; content?: unknown } | undefined;
      folded = first?.type === 'summary' && typeof first.content === 'string' && first.content.startsWith(fold.head);
    } else {
      folded = total < fold.before;
    }
    if (!folded) return fold.before;
  }
  return run.history_len;
}

const BUSY_POLL_MS = 3_000;
const IDLE_POLL_MS = 15_000;

/** Fetch the conversations of one agent whose last message is still being worked on. */
export async function fetchChatRuns(agentId: string): Promise<ChatRunSummary[]> {
  const res = await api.get('/agents/runs', { params: { agent_id: agentId } });
  const runs = (res.data as { runs?: ChatRunSummary[] } | undefined)?.runs;
  return Array.isArray(runs) ? runs : [];
}

/**
 * Conversations of one agent that are still running on the server, even ones
 * the user has navigated away from. Polls faster while anything is running.
 */
export function useChatRuns(agentId: string | null | undefined) {
  const [runs, setRuns] = useState<ChatRunSummary[]>([]);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const agentRef = useRef(agentId);
  agentRef.current = agentId;

  const refresh = useCallback(async () => {
    const id = agentRef.current;
    if (!id) {
      setRuns([]);
      return [];
    }
    try {
      const next = await fetchChatRuns(id);
      if (agentRef.current === id) setRuns(next);
      return next;
    } catch {
      return null;
    }
  }, []);

  useEffect(() => {
    let cancelled = false;
    const tick = async () => {
      const next = typeof document !== 'undefined' && document.hidden ? null : await refresh();
      if (cancelled) return;
      const delay = next && next.length > 0 ? BUSY_POLL_MS : IDLE_POLL_MS;
      timerRef.current = setTimeout(() => void tick(), delay);
    };
    void tick();
    return () => {
      cancelled = true;
      if (timerRef.current) clearTimeout(timerRef.current);
      timerRef.current = null;
    };
  }, [agentId, refresh]);

  const runningIds = new Set(runs.map((run) => run.session_id));
  return { runs, runningIds, refresh };
}
