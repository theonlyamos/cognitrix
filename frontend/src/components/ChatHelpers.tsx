import { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '@/lib/api';
import { tr } from '@/lib/i18n';
import { statusLabel } from '@/lib/plain';

/** A chat this chat handed work to (Delegate, Call Agent hand-off, Start Chat). */
export interface ChatHelper {
  id: string;
  title: string;
  agent_id: string;
  agent_name: string;
  started_at?: string | null;
  updated_at?: string | null;
  running: boolean;
}

// Often while a helper works; seldom while only this chat is busy (it may hand work off mid-reply).
const POLL_WORKING_MS = 5000;
const POLL_BUSY_MS = 20000;

/** This chat's helpers: fetched when the chat opens and after each reply, and every few seconds while one works. */
export function useChatHelpers(sessionId: string | null | undefined, busy: boolean) {
  const [helpers, setHelpers] = useState<ChatHelper[]>([]);
  const current = useRef(sessionId);
  current.current = sessionId;

  const load = useCallback(async () => {
    const sid = current.current;
    if (!sid) return;
    try {
      const { data } = await api.get<{ helpers: ChatHelper[] }>(`/sessions/${sid}/helpers`);
      if (current.current === sid) setHelpers(Array.isArray(data?.helpers) ? data.helpers : []);
    } catch {
      /* Keep what is shown; the next look may work. */
    }
  }, []);

  useEffect(() => {
    setHelpers([]);
  }, [sessionId]);

  // When the chat opens, and each time a reply starts or ends.
  useEffect(() => {
    void load();
  }, [sessionId, busy, load]);

  const working = helpers.some((h) => h.running);
  useEffect(() => {
    if (!sessionId || (!working && !busy)) return;
    const timer = window.setInterval(() => { void load(); }, working ? POLL_WORKING_MS : POLL_BUSY_MS);
    return () => window.clearInterval(timer);
  }, [sessionId, working, busy, load]);

  const stop = useCallback(async (id: string) => {
    try {
      await api.post('/agents/stop', { session_id: id });
    } finally {
      void load();
    }
  }, [load]);

  return { helpers, stop };
}

export function helperSummary(helpers: ChatHelper[]): string {
  const working = helpers.filter((h) => h.running).length;
  if (working) return tr('ui.chatHelpers.nWorking', { count: working });
  return helpers.length ? String(helpers.length) : '';
}

const smallButton = 'inline-flex min-h-11 items-center rounded-md border border-line px-2.5 text-[12px] hover:bg-panel-2 md:min-h-7';

export function ChatHelpersList({ helpers, onOpen, onStop }: {
  helpers: ChatHelper[];
  onOpen: (id: string) => void;
  onStop: (id: string) => void;
}) {
  return (
    <ul className="flex flex-col gap-2">
      {helpers.slice(0, 10).map((h) => (
        <li key={h.id} className="rounded-lg border border-line px-2.5 py-2">
          <div className="flex items-center gap-2">
            <span className="min-w-0 flex-1 truncate text-[12.5px] font-medium">{h.agent_name || tr('ui.chatHelpers.helper')}</span>
            <span className="text-[11.5px] text-fg-dim">{h.running ? statusLabel('running') : tr('ui.chatHelpers.done')}</span>
          </div>
          <p className="mt-0.5 truncate text-[12px] text-fg-dim" title={h.title}>{h.title}</p>
          <div className="mt-1.5 flex gap-1.5">
            <button type="button" onClick={() => onOpen(h.id)} className={smallButton}>{tr('ui.chatSidebar.open')}</button>
            {h.running && (
              <button type="button" onClick={() => onStop(h.id)} className={smallButton}
                aria-label={tr('ui.chatHelpers.stopName', { name: h.agent_name || tr('ui.chatHelpers.helper') })}>
                {tr('ui.chatHelpers.stop')}
              </button>
            )}
          </div>
        </li>
      ))}
    </ul>
  );
}
