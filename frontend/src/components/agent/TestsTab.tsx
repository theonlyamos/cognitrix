import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { X } from 'lucide-react';
import { api, errorMessage } from '@/lib/api';
import { useResource } from '@/hooks/useResource';
import { type TabProps } from '@/lib/agentDraft';
import { Card, Pill, buttonClass, inputClass, primaryButtonClass } from '@/components/agent/ui';
import { cn } from '@/lib/utils';

interface Case { id: string; prompt: string; done_when: string }
interface Result {
  case_id: string; setup: 'current' | 'proposed'; model: string; answer: string; score: number; note: string;
  passed: boolean; tokens: number; seconds: number; error: string; session_id: string;
}
interface Totals { requests: number; passed: number; mean_score: number | null; tokens: number; seconds: number; model: string }
interface Run {
  id: string; status: string; started: string; finished: string;
  proposed: Record<string, string>; results: Result[];
  summary: { current?: Totals; proposed?: Totals }; error: string;
}
interface Bench { cases: Case[]; runs: Run[]; max_cases: number; pass_score: number }

const textareaClass = 'min-h-[64px] w-full resize-y rounded border border-line bg-bg px-3 py-2 text-[14px] leading-relaxed text-fg placeholder:text-fg-dim focus:border-accent';

function ScoreCell({ result }: { result?: Result }) {
  const [open, setOpen] = useState(false);
  if (!result) return <span className="text-fg-dim">Waiting</span>;
  const graded = result.score >= 0;
  return (
    <div className="min-w-0">
      <div className="flex flex-wrap items-center gap-2">
        <Pill tone={!graded ? 'warn' : result.passed ? 'ok' : 'danger'}>
          {!graded ? 'Not graded' : `${result.score} / 10`}
        </Pill>
        <span className="text-[12px] text-fg-dim">{result.tokens.toLocaleString()} tokens, {Math.round(result.seconds)}s</span>
      </div>
      {(result.error || result.note) && <p className="mt-1 text-[12.5px] leading-relaxed text-fg-dim">{result.error || result.note}</p>}
      <div className="mt-1 flex gap-3 text-[12.5px]">
        {result.answer && (
          <button type="button" className="text-accent-ink hover:underline" onClick={() => setOpen((v) => !v)}>
            {open ? 'Hide answer' : 'Show answer'}
          </button>
        )}
        <Link className="text-accent-ink hover:underline" to={`/home?chat=${result.session_id}`}>Open chat</Link>
      </div>
      {open && <pre className="mt-2 max-h-64 overflow-auto whitespace-pre-wrap rounded border border-line bg-bg p-2.5 text-[12.5px] leading-relaxed">{result.answer}</pre>}
    </div>
  );
}

/** Example requests for this agent, run on its saved setup and on the unsaved
 *  changes on this page, so a new model or prompt can be checked before saving. */
export default function TestsTab({ agent, draft }: TabProps) {
  const { data, loading, error, setData, refetch } = useResource<Bench>(`/agents/${agent.id}/bench`);
  const [prompt, setPrompt] = useState('');
  const [doneWhen, setDoneWhen] = useState('');
  const [busy, setBusy] = useState('');
  const [note, setNote] = useState('');

  const latest = data?.runs[0];
  const running = latest?.status === 'running';
  useEffect(() => {
    if (!running) return;
    const timer = window.setInterval(refetch, 4000);
    return () => window.clearInterval(timer);
  }, [running, refetch]);

  const changes: Record<string, string> = {};
  if (draft.provider && draft.provider !== (agent.llm?.provider || '')) changes.provider = draft.provider;
  if (draft.model && draft.model !== (agent.llm?.model || '')) changes.model = draft.model;
  if (changes.provider && !changes.model) changes.model = draft.model;
  if (draft.systemPrompt.trim() && draft.systemPrompt.trim() !== (agent.system_prompt || '').trim()) changes.system_prompt = draft.systemPrompt;
  const hasChanges = Object.keys(changes).length > 0;
  const changed = [changes.model && 'model', changes.system_prompt && 'instructions'].filter(Boolean).join(' and ');

  const act = async (name: string, call: () => Promise<{ data: Bench }>, fallback: string) => {
    setBusy(name);
    setNote('');
    try {
      setData((await call()).data);
      return true;
    } catch (e) {
      setNote(errorMessage(e, fallback));
      return false;
    } finally {
      setBusy('');
    }
  };

  const add = async () => {
    if (await act('add', () => api.post(`/agents/${agent.id}/bench/cases`, { prompt, done_when: doneWhen }), 'Could not add the request.')) {
      setPrompt('');
      setDoneWhen('');
    }
  };

  if (loading && !data) return <p className="text-[13.5px] text-fg-dim">Loading</p>;
  if (error || !data) return <p role="alert" className="text-[13.5px] text-danger-ink">{error || 'Could not load the test bench.'}</p>;

  const byCase = (run: Run, id: string, setup: string) => run.results.find((r) => r.case_id === id && r.setup === setup);
  const compare = !!latest && (Object.keys(latest.proposed).length > 0);

  return (
    <div className="flex flex-col gap-4">
      <Card title="Test requests" description="Things you would really ask this agent, and what a good answer must have.">
        {data.cases.length === 0 ? (
          <p className="text-[13.5px] text-fg-dim">No requests yet. Add two or three to start.</p>
        ) : (
          <ul className="flex flex-col gap-2">
            {data.cases.map((c) => (
              <li key={c.id} className="flex items-start gap-3 rounded border border-line bg-bg px-3 py-2.5">
                <div className="min-w-0 flex-1">
                  <div className="whitespace-pre-wrap text-[13.5px] leading-relaxed">{c.prompt}</div>
                  {c.done_when && <div className="mt-1 whitespace-pre-wrap text-[12.5px] leading-relaxed text-fg-dim">Done when: {c.done_when}</div>}
                </div>
                <button type="button" disabled={!!busy || running} aria-label="Remove this request" title="Remove this request"
                  onClick={() => void act('remove', () => api.delete(`/agents/${agent.id}/bench/cases/${c.id}`), 'Could not remove the request.')}
                  className="shrink-0 rounded p-1 text-fg-dim hover:text-fg disabled:opacity-50">
                  <X size={14} />
                </button>
              </li>
            ))}
          </ul>
        )}
        {data.cases.length < data.max_cases && (
          <div className="mt-4 flex flex-col gap-2">
            <textarea value={prompt} onChange={(e) => setPrompt(e.target.value)} className={textareaClass}
              aria-label="Request" placeholder="A request, for example: Summarise this week's sales email for me" />
            <input value={doneWhen} onChange={(e) => setDoneWhen(e.target.value)} className={cn(inputClass, 'w-full')}
              aria-label="Done when" placeholder="Done when (optional), for example: Under 150 words, names the top three products" />
            <div>
              <button type="button" disabled={!prompt.trim() || !!busy} onClick={() => void add()} className={buttonClass}>Add request</button>
            </div>
          </div>
        )}
      </Card>

      <Card title="Run the tests" description="Each request goes to the agent in a new chat, and a grader scores the answer out of 10.">
        <p className="text-[13px] leading-relaxed text-fg-dim">
          {hasChanges
            ? `You have unsaved changes to this agent's ${changed}. A run tries each request on the saved setup and on your changes, so you can compare before you save.`
            : 'To compare a change, edit the model or instructions on this page without saving, then run the tests here.'}
          {' '}The agent really does the work: it uses its tools, and anything that needs your OK still asks. Test chats are kept out of your chat list.
        </p>
        <div className="mt-3 flex flex-wrap items-center gap-2">
          <button type="button" disabled={!!busy || running || data.cases.length === 0} className={primaryButtonClass}
            onClick={() => void act('run', () => api.post(`/agents/${agent.id}/bench/run`, { proposed: hasChanges ? changes : null }), 'Could not start the tests.')}>
            {running ? 'Running' : hasChanges ? 'Run on saved setup and my changes' : 'Run tests'}
          </button>
          {running && latest && (
            <button type="button" className={buttonClass}
              onClick={() => void act('stop', () => api.post(`/agents/${agent.id}/bench/runs/${latest.id}/stop`), 'Could not stop the run.')}>
              Stop after this request
            </button>
          )}
          {note && <p role="alert" className="text-[13px] text-danger-ink">{note}</p>}
        </div>
      </Card>

      {latest && (
        <Card title="Latest results" aside={<Pill tone={latest.status === 'done' ? 'ok' : latest.status === 'running' ? 'accent' : 'warn'}>
          {latest.status === 'done' ? 'Finished' : latest.status === 'running' ? 'Running' : latest.status === 'stopped' ? 'Stopped' : 'Failed'}
        </Pill>}>
          {latest.error && <p className="mb-3 text-[13px] text-danger-ink">{latest.error}</p>}
          <div className={cn('grid gap-3', compare ? 'md:grid-cols-2' : '')}>
            {(['current', 'proposed'] as const).map((setup) => {
              const totals = latest.summary[setup];
              if (!totals) return null;
              return (
                <div key={setup} className="rounded border border-line bg-bg px-3 py-2.5">
                  <div className="font-mono text-[10.5px] uppercase tracking-[0.12em] text-fg-dim">{setup === 'current' ? 'Saved setup' : 'Your changes'}</div>
                  <div className="mt-1 text-[15px] font-semibold">{totals.passed} of {totals.requests} passed</div>
                  <div className="mt-0.5 text-[12.5px] text-fg-dim">
                    {totals.model}. Average {totals.mean_score ?? 'no'} score, {totals.tokens.toLocaleString()} tokens, {Math.round(totals.seconds)}s.
                  </div>
                </div>
              );
            })}
          </div>
          <ul className="mt-4 flex flex-col gap-3">
            {data.cases.filter((c) => latest.results.some((r) => r.case_id === c.id) || running).map((c) => (
              <li key={c.id} className="rounded border border-line px-3 py-2.5">
                <div className="whitespace-pre-wrap text-[13.5px] font-medium leading-relaxed">{c.prompt}</div>
                <div className={cn('mt-2 grid gap-3', compare ? 'md:grid-cols-2' : '')}>
                  <ScoreCell result={byCase(latest, c.id, 'current')} />
                  {compare && <ScoreCell result={byCase(latest, c.id, 'proposed')} />}
                </div>
              </li>
            ))}
          </ul>
          <p className="mt-3 text-[12px] text-fg-dim">A request passes at {data.pass_score} out of 10 or more.</p>
        </Card>
      )}
    </div>
  );
}
