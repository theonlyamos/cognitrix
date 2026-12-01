import { useEffect, useState } from 'react';
import { X } from 'lucide-react';
import { api, errorMessage } from '@/lib/api';
import { tr } from '@/lib/i18n';

interface Lesson { id: string; content: string; kind?: string | null; pending?: boolean; created?: string }

/** What the nightly review taught this agent about its own work. */
export default function Lessons({ agentId }: { agentId: string }) {
  const [rows, setRows] = useState<Lesson[] | null>(null);
  const [error, setError] = useState('');

  useEffect(() => {
    let live = true;
    api.get('/memories', { params: { scope: 'agent', agent_id: agentId } })
      .then((res) => { if (live) setRows((res.data?.memories || []).filter((m: Lesson) => m.kind === 'lesson')); })
      .catch(() => { if (live) setRows([]); });
    return () => { live = false; };
  }, [agentId]);

  const forget = async (id: string) => {
    setError('');
    try {
      await api.delete(`/memories/${id}`);
      setRows((list) => (list || []).filter((m) => m.id !== id));
    } catch (e) {
      setError(errorMessage(e, tr('ui.agent.lessons.couldNotRemoveTheLesson')));
    }
  };

  if (rows === null) return null;
  return (
    <div className="mt-5 border-t border-line pt-4">
      <div className="text-[13px] font-medium">{tr('ui.agent.lessons.lessonsFromItsOwnWork')}</div>
      <p className="mt-1 text-[12px] leading-relaxed text-fg-dim">
        {tr('ui.agent.lessons.eachNightTheChatReview')}
      </p>
      {rows.length === 0 ? (
        <p className="mt-3 text-[12.5px] text-fg-dim">{tr('ui.agent.lessons.noLessonsYet')}</p>
      ) : (
        <ul className="mt-3 flex flex-col gap-1.5">
          {rows.map((m) => (
            <li key={m.id} className="flex items-start gap-2 rounded border border-line bg-bg px-3 py-2 text-[12.5px] leading-relaxed">
              <span className="min-w-0 flex-1">
                {m.content}
                {m.pending && <span className="ml-2 font-mono text-[10px] uppercase tracking-[0.1em] text-fg-dim">{tr('ui.agent.lessons.waitingForYourOk')}</span>}
              </span>
              <button type="button" onClick={() => forget(m.id)} aria-label={tr('ui.agent.lessons.removeThisLesson')} title={tr('ui.agent.lessons.removeThisLesson')}
                className="shrink-0 rounded p-0.5 text-fg-dim hover:text-fg">
                <X size={13} />
              </button>
            </li>
          ))}
        </ul>
      )}
      {error && <p className="mt-2 text-[12px] text-danger-ink">{error}</p>}
    </div>
  );
}
