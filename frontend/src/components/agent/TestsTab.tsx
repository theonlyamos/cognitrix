import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { X } from 'lucide-react';
import { api, errorMessage } from '@/lib/api';
import { useResource } from '@/hooks/useResource';
import { type TabProps } from '@/lib/agentDraft';
import { Card, Pill, buttonClass, inputClass, primaryButtonClass } from '@/components/agent/ui';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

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
  if (!result) return <span className="text-fg-dim">{tr('ui.agent.testsTab.waiting')}</span>;
  const graded = result.score >= 0;
  return (
    <div className="min-w-0">
      <div className="flex flex-wrap items-center gap-2">
        <Pill tone={!graded ? 'warn' : result.passed ? 'ok' : 'danger'}>
          {!graded ? tr('ui.agent.testsTab.notGraded') : `${result.score} / 10`}
        </Pill>
        <span className="text-[12px] text-fg-dim">{result.tokens.toLocaleString()}{' '}{tr('ui.agent.testsTab.tokens')}{' '}{Math.round(result.seconds)}s</span>
      </div>
      {(result.error || result.note) && <p className="mt-1 text-[12.5px] leading-relaxed text-fg-dim">{result.error || result.note}</p>}
      <div className="mt-1 flex gap-3 text-[12.5px]">
        {result.answer && (
          <button type="button" className="text-accent-ink hover:underline" onClick={() => setOpen((v) => !v)}>
            {open ? tr('ui.agent.testsTab.hideAnswer') : tr('ui.agent.testsTab.showAnswer')}
          </button>
        )}
        <Link className="text-accent-ink hover:underline" to={`/home?chat=${result.session_id}`}>{tr('ui.agent.testsTab.openChat')}</Link>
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
    if (await act('add', () => api.post(`/agents/${agent.id}/bench/cases`, { prompt, done_when: doneWhen }), tr('ui.agent.testsTab.couldNotAddTheRequest'))) {
      setPrompt('');
      setDoneWhen('');
    }
  };

  if (loading && !data) return <p className="text-[13.5px] text-fg-dim">{tr('ui.agent.testsTab.loading')}</p>;
  if (error || !data) return <p role="alert" className="text-[13.5px] text-danger-ink">{error || tr('ui.agent.testsTab.couldNotLoadTheTest')}</p>;

  const byCase = (run: Run, id: string, setup: string) => run.results.find((r) => r.case_id === id && r.setup === setup);
  const compare = !!latest && (Object.keys(latest.proposed).length > 0);

  return (
    <div className="flex flex-col gap-4">
      <Card title={tr('ui.agent.testsTab.testRequests')} description={tr('ui.agent.testsTab.thingsYouWouldReallyAsk')}>
        {data.cases.length === 0 ? (
          <p className="text-[13.5px] text-fg-dim">{tr('ui.agent.testsTab.noRequestsYetAddTwo')}</p>
        ) : (
          <ul className="flex flex-col gap-2">
            {data.cases.map((c) => (
              <li key={c.id} className="flex items-start gap-3 rounded border border-line bg-bg px-3 py-2.5">
                <div className="min-w-0 flex-1">
                  <div className="whitespace-pre-wrap text-[13.5px] leading-relaxed">{c.prompt}</div>
                  {c.done_when && <div className="mt-1 whitespace-pre-wrap text-[12.5px] leading-relaxed text-fg-dim">{tr('ui.agent.testsTab.doneWhenDoneWhen', { done_when: c.done_when })}</div>}
                </div>
                <button type="button" disabled={!!busy || running} aria-label={tr('ui.agent.testsTab.removeThisRequest')} title={tr('ui.agent.testsTab.removeThisRequest')}
                  onClick={() => void act('remove', () => api.delete(`/agents/${agent.id}/bench/cases/${c.id}`), tr('ui.agent.testsTab.couldNotRemoveTheRequest'))}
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
              aria-label={tr('ui.agent.testsTab.request')} placeholder={tr('ui.agent.testsTab.aRequestForExampleSummarise')} />
            <input value={doneWhen} onChange={(e) => setDoneWhen(e.target.value)} className={cn(inputClass, 'w-full')}
              aria-label={tr('ui.agent.testsTab.doneWhen')} placeholder={tr('ui.agent.testsTab.doneWhenOptionalForExample')} />
            <div>
              <button type="button" disabled={!prompt.trim() || !!busy} onClick={() => void add()} className={buttonClass}>{tr('ui.agent.testsTab.addRequest')}</button>
            </div>
          </div>
        )}
      </Card>

      <Card title={tr('ui.agent.testsTab.runTheTests')} description={tr('ui.agent.testsTab.eachRequestGoesToThe')}>
        <p className="text-[13px] leading-relaxed text-fg-dim">
          {tr('ui.agent.testsTab.valueTheAgentReallyDoes', { value: hasChanges
            ? tr('ui.agent.testsTab.youHaveUnsavedChangesTo', { changed })
            : tr('ui.agent.testsTab.toCompareAChangeEdit') })}
        </p>
        <div className="mt-3 flex flex-wrap items-center gap-2">
          <button type="button" disabled={!!busy || running || data.cases.length === 0} className={primaryButtonClass}
            onClick={() => void act('run', () => api.post(`/agents/${agent.id}/bench/run`, { proposed: hasChanges ? changes : null }), tr('ui.agent.testsTab.couldNotStartTheTests'))}>
            {running ? tr('ui.agent.testsTab.running') : hasChanges ? tr('ui.agent.testsTab.runOnSavedSetupAnd') : tr('ui.agent.testsTab.runTests')}
          </button>
          {running && latest && (
            <button type="button" className={buttonClass}
              onClick={() => void act('stop', () => api.post(`/agents/${agent.id}/bench/runs/${latest.id}/stop`), tr('ui.agent.testsTab.couldNotStopTheRun'))}>
              {tr('ui.agent.testsTab.stopAfterThisRequest')}
            </button>
          )}
          {note && <p role="alert" className="text-[13px] text-danger-ink">{note}</p>}
        </div>
      </Card>

      {latest && (
        <Card title={tr('ui.agent.testsTab.latestResults')} aside={<Pill tone={latest.status === 'done' ? 'ok' : latest.status === 'running' ? 'accent' : 'warn'}>
          {latest.status === 'done' ? tr('ui.agent.testsTab.finished') : latest.status === 'running' ? tr('ui.agent.testsTab.running') : latest.status === 'stopped' ? tr('ui.agent.testsTab.stopped') : tr('ui.agent.testsTab.failed')}
        </Pill>}>
          {latest.error && <p className="mb-3 text-[13px] text-danger-ink">{latest.error}</p>}
          <div className={cn('grid gap-3', compare ? 'md:grid-cols-2' : '')}>
            {(['current', 'proposed'] as const).map((setup) => {
              const totals = latest.summary[setup];
              if (!totals) return null;
              return (
                <div key={setup} className="rounded border border-line bg-bg px-3 py-2.5">
                  <div className="font-mono text-[10.5px] uppercase tracking-[0.12em] text-fg-dim">{setup === 'current' ? tr('ui.agent.testsTab.savedSetup') : tr('ui.agent.testsTab.yourChanges')}</div>
                  <div className="mt-1 text-[15px] font-semibold">{tr('ui.agent.testsTab.passedOfRequestsPassed', { passed: totals.passed, requests: totals.requests })}</div>
                  <div className="mt-0.5 text-[12.5px] text-fg-dim">
                    {totals.model}{tr('ui.agent.testsTab.average')}{' '}{totals.mean_score ?? tr('ui.agent.testsTab.no')}{' '}{tr('ui.agent.testsTab.score')}{' '}{totals.tokens.toLocaleString()}{' '}{tr('ui.agent.testsTab.tokens')}{' '}{Math.round(totals.seconds)}{tr('ui.agent.testsTab.s')}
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
          <p className="mt-3 text-[12px] text-fg-dim">{tr('ui.agent.testsTab.aRequestPassesAtPass', { pass_score: data.pass_score })}</p>
        </Card>
      )}
    </div>
  );
}
