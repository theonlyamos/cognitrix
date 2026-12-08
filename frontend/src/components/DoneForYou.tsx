import { useCallback, useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { CheckCheck } from 'lucide-react';
import { api, errorMessage } from '@/lib/api';
import { timeAgo } from '@/lib/agentDraft';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

/** Something a check-in did for the person (Report Done), shown for a week. */
export interface DoneItem {
  id: string;
  agent_id: string;
  agent_name: string;
  title: string;
  details: string;
  undo: string;
  status: 'done' | 'undone';
  session_id?: string | null;
  done_at?: string | null;
}

/** Dashboard: what the main assistant's check-ins did this week, each with Undo. Hidden while empty. */
export function DoneForYou({ className }: { className?: string }) {
  const navigate = useNavigate();
  const [items, setItems] = useState<DoneItem[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const { data } = await api.get<DoneItem[]>('/done-for-you');
      setItems(Array.isArray(data) ? data : []);
    } catch {
      /* The card stays hidden. */
    }
  }, []);

  useEffect(() => { void load(); }, [load]);

  const undo = async (item: DoneItem) => {
    setBusy(item.id);
    setError(null);
    try {
      const { data } = await api.post<{ session_id?: string }>(`/done-for-you/${item.id}/undo`);
      if (data?.session_id) navigate(`/home?chat=${encodeURIComponent(data.session_id)}`);
      else void load();
    } catch (err) {
      setError(errorMessage(err));
      void load();
    } finally {
      setBusy(null);
    }
  };

  if (items.length === 0) return null;
  const now = Date.now();
  return (
    <section aria-label={tr('ui.doneForYou.title')} className={cn('rounded-[14px] border border-line bg-panel', className)}>
      <header className="flex min-h-12 items-center gap-2.5 border-b border-line px-4">
        <CheckCheck className="h-[15px] w-[15px] flex-none text-fg-dim" strokeWidth={1.9} aria-hidden="true" />
        <h2 className="flex-1 text-[13.5px] font-semibold tracking-tight">{tr('ui.doneForYou.title')}</h2>
        <span className="font-mono text-[11px] text-fg-dim">{tr('ui.doneForYou.thisWeek')}</span>
      </header>
      <ul className="divide-y divide-line">
        {items.slice(0, 6).map((item) => (
          <li key={item.id} className="flex items-start gap-3 px-4 py-3">
            <span className="min-w-0 flex-1">
              <span className={cn('block text-[13.5px] font-medium', item.status === 'undone' && 'text-fg-dim line-through')}>{item.title}</span>
              {item.details && <span className="block text-[12px] text-fg-dim">{item.details}</span>}
              <span className="block font-mono text-[10.5px] text-fg-dim">
                {item.agent_name}{item.done_at ? ` · ${timeAgo(item.done_at, now)}` : ''}
              </span>
            </span>
            {item.status === 'done' ? (
              <button type="button" disabled={busy === item.id} onClick={() => void undo(item)}
                aria-label={tr('ui.doneForYou.undoName', { name: item.title })}
                className="inline-flex min-h-11 flex-none items-center rounded-md border border-line px-2.5 text-[12px] hover:bg-panel-2 disabled:opacity-60 md:min-h-7">
                {tr('ui.doneForYou.undo')}
              </button>
            ) : (
              <span className="flex-none text-[12px] text-fg-dim">{tr('ui.doneForYou.undone')}</span>
            )}
          </li>
        ))}
      </ul>
      {error && <p role="alert" className="border-t border-line px-4 py-2 text-[12px] text-danger-ink">{error}</p>}
    </section>
  );
}
