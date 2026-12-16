import { useCallback, useEffect, useRef, useState } from 'react';
import { api, API_BASE, errorMessage } from '@/lib/api';
import { Button } from '@/lib/components/ui/button';
import { cn } from '@/lib/utils';
import { utcToLocal } from '@/lib/time';
import { tr, trn } from '@/lib/i18n';
import { hooksOrigin, useAddresses, type Addresses } from '@/lib/tailscale';

const NOTES_MAX = 8000;

/** The agent that made the task with Create Task, and where it was working. */
export interface TaskCreator {
  agent_id?: string;
  agent_name?: string | null;
  kind?: 'chat' | 'task';
  session_id?: string;
  task_id?: string;
  depth?: number;
}

export interface AutomationTaskFields {
  schedule_at?: string | null;
  schedule_interval?: number | null;
  schedule_cron?: string | null;
  pre_check_command?: string | null;
  pre_check_timeout?: number | null;
  pre_check_last_skipped_at?: string | null;
  pre_check_last_status?: string | null;
  created_by?: TaskCreator | null;
  report_to?: string | null;
  report_only_on?: string | null;
  report_to_effective?: string;
  /** Keep each run's result as an artifact: auto (null), always or off. */
  result_artifact?: string | null;
  notes?: string | null;
  wake_pending?: boolean;
  wake_at?: string | null;
  wake_reason?: string | null;
}

export interface TaskTriggerRow {
  id: string;
  name: string;
  /** "webhook" (the default), "gmail" for new mail in the owner's Gmail, or
   * "github" for news on a pull request an agent is watching. */
  kind?: string;
  enabled: boolean;
  token_hint: string;
  last_fired_at: string | null;
  fire_count: number;
  /** Mail triggers: only mail whose sender or subject contains this. */
  match?: string;
  checked_at?: string | null;
  /** Mail and pull request triggers: why the last check failed, or why watching stopped. */
  error?: string | null;
  /** Watch triggers ("page", "feed", "folder", "calendar"): what is watched and how often. */
  target?: string;
  every_minutes?: number;
  lead_minutes?: number;
  /** A webhook an agent made: its URL waits for the owner to copy it once (reveal). */
  secret_waiting?: boolean;
}

const WATCH_KINDS = ['page', 'feed', 'folder', 'calendar'];

interface CreatedTrigger extends TaskTriggerRow {
  token: string;
  path: string;
}

interface TriggerEventRow {
  id: string;
  status: string;
  received_at: string | null;
  payload: string;
  error: string | null;
}


/** Full URL for a webhook path. The API base can be relative (served by the engine). */
function hookUrl(path: string, addresses: Addresses | null): string {
  const base = API_BASE.replace(/\/api\/v1$/, '');
  const origin = base.startsWith('http') ? base : window.location.origin + base;
  // An outside service posts here: the server's public address when it has one.
  return hooksOrigin(addresses, origin) + path;
}

function SectionTitle({ children }: { children: React.ReactNode }) {
  return <h3 className="font-mono text-[10px] tracking-[0.18em] text-fg-dim">{children}</h3>;
}

const selectClass = 'h-9 rounded-lg border border-line bg-bg px-2 text-[12.5px] text-fg outline-none focus:border-accent disabled:opacity-60';

/** Who hears about a finished run of a task an agent made (tasks/reports.py). */
function ReportingSection({
  task,
  busy,
  onSave,
}: {
  task: AutomationTaskFields;
  busy: boolean;
  onSave: (reportTo: string, onlyOn: string) => void;
}) {
  const creator = task.created_by ?? {};
  const agent = creator.agent_name || tr('ui.automationPanel.theAgent');
  const reportTo = task.report_to ?? '';
  const onlyOn = task.report_only_on ?? 'always';
  const effective = task.report_to_effective ?? 'person';
  const origin = creator.kind === 'chat' && creator.session_id
    ? { href: `/home?chat=${encodeURIComponent(creator.session_id)}`, label: tr('ui.automationPanel.openTheChat') }
    : creator.kind === 'task' && creator.task_id
      ? { href: `/tasks/${encodeURIComponent(creator.task_id)}`, label: tr('ui.automationPanel.openTheTask') }
      : null;
  return (
    <div className="flex flex-col gap-2">
      <SectionTitle>{tr('ui.automationPanel.results')}</SectionTitle>
      <p className="text-[12.5px] text-fg-dim">
        {creator.kind === 'task'
          ? tr('ui.automationPanel.agentMadeThisTaskDuringATask', { agent })
          : tr('ui.automationPanel.agentMadeThisTaskInAChat', { agent })}
        {origin && (
          <>
            {' '}
            <a href={origin.href} className="text-accent-ink underline-offset-2 hover:underline">{origin.label}</a>
          </>
        )}
      </p>
      <div className="flex flex-wrap items-center gap-2">
        <label htmlFor="task-report-to" className="text-[12.5px]">{tr('ui.automationPanel.resultsGoTo')}</label>
        <select
          id="task-report-to"
          className={selectClass}
          value={reportTo}
          disabled={busy}
          onChange={(e) => onSave(e.target.value, onlyOn)}
        >
          <option value="">
            {effective === 'creator' && !reportTo
              ? tr('ui.automationPanel.defaultAgent', { agent })
              : !reportTo ? tr('ui.automationPanel.defaultYou') : tr('ui.automationPanel.default')}
          </option>
          <option value="creator">{agent}</option>
          <option value="person">{tr('ui.automationPanel.you')}</option>
          <option value="both">{tr('ui.automationPanel.agentAndYou', { agent })}</option>
        </select>
        {effective !== 'person' && (
          <>
            <label htmlFor="task-report-only-on" className="text-[12.5px]">{tr('ui.automationPanel.tellTheAgent')}</label>
            <select
              id="task-report-only-on"
              className={selectClass}
              value={onlyOn}
              disabled={busy}
              onChange={(e) => onSave(reportTo, e.target.value)}
            >
              <option value="always">{tr('ui.automationPanel.afterEveryRun')}</option>
              <option value="failure">{tr('ui.automationPanel.onlyWhenARunFails')}</option>
              <option value="changed">{tr('ui.automationPanel.onlyWhenTheResultChanges')}</option>
            </select>
          </>
        )}
      </div>
      <p className="text-[12px] text-fg-dim">
        {effective === 'person'
          ? tr('ui.automationPanel.youAreToldWhenARunEnds')
          : effective === 'both'
            ? tr('ui.automationPanel.bothAreTold', { agent })
            : tr('ui.automationPanel.theAgentDecidesWhetherToTellYou', { agent })}
      </p>
    </div>
  );
}

/** Whether finished runs keep their result as an artifact (artifact_pages/guidance.py). */
function ResultArtifactSection({ value, busy, onSave }: { value: string; busy: boolean; onSave: (mode: string) => void }) {
  return (
    <div className="flex flex-col gap-2">
      <SectionTitle>{tr('ui.automationPanel.resultsPage')}</SectionTitle>
      <div className="flex flex-wrap items-center gap-2">
        <label htmlFor="task-result-artifact" className="text-[12.5px]">{tr('ui.automationPanel.saveEachRunSResult')}</label>
        <select id="task-result-artifact" className={selectClass} value={value} disabled={busy} onChange={(e) => onSave(e.target.value)}>
          <option value="auto">{tr('ui.automationPanel.whenItSAReport')}</option>
          <option value="always">{tr('ui.automationPanel.afterEveryRun_0bfb')}</option>
          <option value="off">{tr('ui.automationPanel.never')}</option>
        </select>
      </div>
      <p className="text-[12px] text-fg-dim">
        {tr('ui.automationPanel.everyRunAddsAVersion')}
      </p>
    </div>
  );
}

/** Notes, the agent's next check, and webhook and new-mail triggers for one task. */
export function AutomationPanel({
  taskId,
  task,
  onChanged,
}: {
  taskId: string;
  task: AutomationTaskFields | null | undefined;
  onChanged: () => void | Promise<void>;
}) {
  const [notes, setNotes] = useState(task?.notes ?? '');
  const [savedNotes, setSavedNotes] = useState(task?.notes ?? '');
  const [savingNotes, setSavingNotes] = useState(false);
  const [preCheckCmd, setPreCheckCmd] = useState(task?.pre_check_command ?? '');
  const [savedPreCheckCmd, setSavedPreCheckCmd] = useState(task?.pre_check_command ?? '');
  const [preCheckTimeout, setPreCheckTimeout] = useState(task?.pre_check_timeout != null ? String(task.pre_check_timeout) : '');
  const [savedPreCheckTimeout, setSavedPreCheckTimeout] = useState(task?.pre_check_timeout != null ? String(task.pre_check_timeout) : '');
  const [triggers, setTriggers] = useState<TaskTriggerRow[]>([]);
  const [events, setEvents] = useState<TriggerEventRow[]>([]);
  const [newName, setNewName] = useState('');
  const [mailMatch, setMailMatch] = useState('');
  const [watchKind, setWatchKind] = useState('page');
  const [watchTarget, setWatchTarget] = useState('');
  const [watchMatch, setWatchMatch] = useState('');
  const [watchMinutes, setWatchMinutes] = useState('');
  const [created, setCreated] = useState<CreatedTrigger | null>(null);
  const [copied, setCopied] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState('');
  const addresses = useAddresses();

  // Pick up notes an agent wrote while the panel was open, unless you're editing.
  const savedRef = useRef(task?.notes ?? '');
  useEffect(() => {
    const incoming = task?.notes ?? '';
    const prev = savedRef.current;
    if (incoming === prev) return;
    savedRef.current = incoming;
    setSavedNotes(incoming);
    setNotes((cur) => (cur === prev ? incoming : cur));
  }, [task?.notes]);

  const savedPreCheckRef = useRef({
    cmd: task?.pre_check_command ?? '',
    timeout: task?.pre_check_timeout != null ? String(task.pre_check_timeout) : '',
  });
  useEffect(() => {
    const incomingCmd = task?.pre_check_command ?? '';
    const incomingTimeout = task?.pre_check_timeout != null ? String(task.pre_check_timeout) : '';
    const prev = savedPreCheckRef.current;
    if (incomingCmd === prev.cmd && incomingTimeout === prev.timeout) return;
    savedPreCheckRef.current = { cmd: incomingCmd, timeout: incomingTimeout };
    setSavedPreCheckCmd(incomingCmd);
    setSavedPreCheckTimeout(incomingTimeout);
    setPreCheckCmd((cur) => (cur === prev.cmd ? incomingCmd : cur));
    setPreCheckTimeout((cur) => (cur === prev.timeout ? incomingTimeout : cur));
  }, [task?.pre_check_command, task?.pre_check_timeout]);

  const load = useCallback(async () => {
    try {
      const [t, e] = await Promise.all([
        api.get<TaskTriggerRow[]>(`/tasks/${taskId}/triggers`),
        api.get<TriggerEventRow[]>(`/tasks/${taskId}/events`),
      ]);
      setTriggers(t.data ?? []);
      setEvents(e.data ?? []);
    } catch (err) {
      setError(errorMessage(err, tr('ui.automationPanel.couldNotLoadTriggers')));
    }
  }, [taskId]);

  useEffect(() => {
    void load();
  }, [load]);

  const act = async (key: string, fn: () => Promise<unknown>, fallback: string) => {
    setBusy(key);
    setError('');
    try {
      await fn();
    } catch (err) {
      setError(errorMessage(err, fallback));
    } finally {
      setBusy(null);
    }
  };

  const saveNotes = () =>
    act('notes', async () => {
      setSavingNotes(true);
      try {
        await api.put(`/tasks/${taskId}/notes`, { notes });
        savedRef.current = notes.trim();
        setSavedNotes(notes.trim());
        setNotes(notes.trim());
        await onChanged();
      } finally {
        setSavingNotes(false);
      }
    }, tr('ui.automationPanel.couldNotSaveTheNotes'));

  const saveReporting = (reportTo: string, onlyOn: string) =>
    act('reporting', async () => {
      await api.put(`/tasks/${taskId}/reporting`, {
        report_to: reportTo || null,
        report_only_on: onlyOn && onlyOn !== 'always' ? onlyOn : null,
      });
      await onChanged();
    }, tr('ui.automationPanel.couldNotSaveWhoGets'));

  const saveResultArtifact = (mode: string) =>
    act('result-artifact', async () => {
      await api.put(`/tasks/${taskId}/result-artifact`, { result_artifact: mode });
      await onChanged();
    }, tr('ui.automationPanel.couldNotSaveTheResults'));

  const savePreCheck = (nextCmd: string, nextTimeout: string) => {
    const trimmed = nextCmd.trim();
    const parsedTimeout = trimmed && nextTimeout.trim() !== '' ? Number(nextTimeout) : null;
    if (
      parsedTimeout !== null
      && (!Number.isInteger(parsedTimeout) || parsedTimeout < 1 || parsedTimeout > 120)
    ) {
      setError(tr('ui.automationPanel.preCheckTimeoutRange'));
      return;
    }
    void act('pre-check', async () => {
      await api.put(`/tasks/${taskId}/pre-check`, {
        pre_check_command: trimmed || null,
        pre_check_timeout: parsedTimeout,
      });
      const normalizedTimeout = parsedTimeout != null ? String(parsedTimeout) : '';
      savedPreCheckRef.current = { cmd: trimmed, timeout: normalizedTimeout };
      setSavedPreCheckCmd(trimmed);
      setPreCheckCmd(trimmed);
      setSavedPreCheckTimeout(normalizedTimeout);
      setPreCheckTimeout(normalizedTimeout);
      await onChanged();
    }, tr('ui.automationPanel.preCheckCouldNotSave'));
  };

  const cancelWake = () =>
    act('wake', async () => {
      await api.delete(`/tasks/${taskId}/wake`);
      await onChanged();
    }, tr('ui.automationPanel.couldNotCancelTheCheck'));

  const addTrigger = () =>
    act('add', async () => {
      const { data } = await api.post<CreatedTrigger>(`/tasks/${taskId}/triggers`, { name: newName.trim() || 'Webhook' });
      setCreated(data);
      setCopied(false);
      setNewName('');
      await load();
    }, tr('ui.automationPanel.couldNotCreateTheWebhook'));

  const addMailTrigger = () =>
    act('add-mail', async () => {
      await api.post(`/tasks/${taskId}/triggers`, { kind: 'gmail', match: mailMatch.trim() });
      setMailMatch('');
      await load();
    }, tr('ui.automationPanel.couldNotStartWatchingFor'));

  const addWatch = () =>
    act('add-watch', async () => {
      const minutes = Number(watchMinutes) || undefined;
      await api.post(`/tasks/${taskId}/triggers`, {
        kind: watchKind,
        target: watchTarget.trim(),
        match: watchMatch.trim(),
        ...(watchKind === 'calendar' ? { lead_minutes: minutes } : { every_minutes: minutes }),
      });
      setWatchTarget('');
      setWatchMatch('');
      setWatchMinutes('');
      await load();
    }, tr('ui.automationPanel.couldNotStartWatchingThat'));

  const rotate = (id: string) =>
    act(`rotate:${id}`, async () => {
      const { data } = await api.post<CreatedTrigger>(`/tasks/${taskId}/triggers/${id}/rotate`);
      setCreated(data);
      setCopied(false);
      await load();
    }, tr('ui.automationPanel.couldNotMakeANew'));

  const reveal = (id: string) =>
    act(`reveal:${id}`, async () => {
      const { data } = await api.post<CreatedTrigger>(`/tasks/${taskId}/triggers/${id}/reveal`);
      setCreated(data);
      setCopied(false);
      await load();
    }, tr('ui.automationPanel.couldNotMakeANew'));

  const toggle = (row: TaskTriggerRow) =>
    act(`toggle:${row.id}`, async () => {
      await api.patch(`/tasks/${taskId}/triggers/${row.id}`, { enabled: !row.enabled });
      await load();
    }, tr('ui.automationPanel.couldNotUpdateTheTrigger'));

  const remove = (id: string) =>
    act(`delete:${id}`, async () => {
      await api.delete(`/tasks/${taskId}/triggers/${id}`);
      if (created?.id === id) setCreated(null);
      await load();
    }, tr('ui.automationPanel.couldNotDeleteTheTrigger'));

  const copy = async (text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
    } catch {
      setCopied(false);
    }
  };

  const notesDirty = notes !== savedNotes;
  const preCheckDirty = preCheckCmd.trim() !== savedPreCheckCmd || preCheckTimeout.trim() !== savedPreCheckTimeout;
  const showPreCheck = Boolean(
    task?.schedule_at || task?.schedule_interval || task?.schedule_cron || task?.pre_check_command,
  );
  const preCheckStatusLabel = task?.pre_check_last_status === 'passed'
    ? tr('ui.automationPanel.preCheckStatusPassed')
    : task?.pre_check_last_status === 'skipped'
      ? tr('ui.automationPanel.preCheckStatusSkipped')
      : task?.pre_check_last_status === 'timeout'
        ? tr('ui.automationPanel.preCheckStatusTimeout')
        : task?.pre_check_last_status === 'denied'
          ? tr('ui.automationPanel.preCheckStatusDenied')
          : task?.pre_check_last_status === 'error'
            ? tr('ui.automationPanel.preCheckStatusError')
            : null;

  return (
    <section aria-label={tr('ui.automationPanel.automation')} className="flex flex-col gap-5 border-b border-line bg-panel px-6 py-4 max-md:px-4">
      {error && <p role="alert" className="font-mono text-[12px] text-danger-ink">{error}</p>}

      <ResultArtifactSection value={task?.result_artifact || 'auto'} busy={busy === 'result-artifact'} onSave={saveResultArtifact} />

      {showPreCheck && (
        <div className="flex flex-col gap-2">
          <SectionTitle>{tr('ui.automationPanel.preCheckCommand')}</SectionTitle>
          <p className="text-[12.5px] text-fg-dim">{tr('ui.automationPanel.preCheckHint')}</p>
          <div className="flex flex-wrap items-center gap-2">
            <label htmlFor="automation-pre-check-command" className="sr-only">
              {tr('ui.automationPanel.preCheckCommandLabel')}
            </label>
            <input
              id="automation-pre-check-command"
              value={preCheckCmd}
              onChange={(e) => setPreCheckCmd(e.target.value)}
              maxLength={2000}
              placeholder={tr('ui.automationPanel.preCheckPlaceholder')}
              className="h-9 min-w-[14rem] flex-1 rounded-lg border border-line bg-bg px-3 font-mono text-[12.5px] text-fg outline-none focus:border-accent"
            />
            <label htmlFor="automation-pre-check-timeout" className="text-[12px] text-fg-dim">
              {tr('ui.automationPanel.preCheckTimeout')}
            </label>
            <input
              id="automation-pre-check-timeout"
              type="number"
              min={1}
              max={120}
              value={preCheckTimeout}
              onChange={(e) => setPreCheckTimeout(e.target.value)}
              placeholder="30"
              className="h-9 w-20 rounded-lg border border-line bg-bg px-2 font-mono text-[12.5px] text-fg outline-none focus:border-accent"
            />
          </div>
          {(preCheckStatusLabel || task?.pre_check_last_skipped_at) && (
            <p className="font-mono text-[11px] text-fg-dim">
              {preCheckStatusLabel}
              {preCheckStatusLabel && task?.pre_check_last_skipped_at ? ' · ' : ''}
              {task?.pre_check_last_skipped_at
                ? tr('ui.automationPanel.preCheckLastSkipped', { at: utcToLocal(task.pre_check_last_skipped_at) })
                : ''}
            </p>
          )}
          <div className="flex items-center gap-2">
            <Button size="sm" onClick={() => savePreCheck(preCheckCmd, preCheckTimeout)} disabled={!preCheckDirty || busy === 'pre-check'}>
              {busy === 'pre-check' ? tr('ui.automationPanel.saving') : tr('ui.automationPanel.preCheckSave')}
            </Button>
            {savedPreCheckCmd && (
              <Button size="sm" variant="ghost" onClick={() => savePreCheck('', '')} disabled={busy === 'pre-check'}>
                {tr('ui.automationPanel.preCheckClear')}
              </Button>
            )}
          </div>
        </div>
      )}

      {task?.created_by?.agent_id && (
        <ReportingSection task={task} busy={busy === 'reporting'} onSave={saveReporting} />
      )}

      <div className="flex flex-col gap-2">
        <div className="flex items-center justify-between gap-2">
          <SectionTitle>{tr('ui.automationPanel.notesKeptBetweenRuns')}</SectionTitle>
          <span className={cn('font-mono text-[10.5px] tnum', notes.length > NOTES_MAX ? 'text-danger-ink' : 'text-fg-dim')}>
            {notes.length}/{NOTES_MAX}
          </span>
        </div>
        <label htmlFor="task-notes" className="sr-only">{tr('ui.automationPanel.taskNotes')}</label>
        <textarea
          id="task-notes"
          value={notes}
          onChange={(e) => setNotes(e.target.value)}
          rows={4}
          placeholder={tr('ui.automationPanel.everyRunReadsTheseAgents')}
          className="w-full resize-y rounded-[9px] border border-line bg-bg px-3 py-2 font-mono text-[12.5px] leading-relaxed outline-none focus:border-accent"
        />
        <div className="flex items-center gap-2">
          <Button size="sm" onClick={saveNotes} disabled={!notesDirty || savingNotes || notes.length > NOTES_MAX}>
            {savingNotes ? tr('ui.automationPanel.saving') : tr('ui.automationPanel.saveNotes')}
          </Button>
          {notesDirty && (
            <Button size="sm" variant="ghost" onClick={() => setNotes(savedNotes)}>
              {tr('ui.automationPanel.discard')}
            </Button>
          )}
        </div>
      </div>

      <div className="flex flex-col gap-2">
        <SectionTitle>{tr('ui.automationPanel.nextCheckSetByThe')}</SectionTitle>
        {task?.wake_pending && task.wake_at ? (
          <div className="flex flex-wrap items-center gap-3 text-[13px]">
            <span>
              {tr('ui.automationPanel.checksAgain')}{' '}<span className="font-mono">{utcToLocal(task.wake_at)}</span>
              {task.wake_reason ? <span className="text-fg-dim"> · {task.wake_reason}</span> : null}
            </span>
            <Button size="sm" variant="outline" onClick={cancelWake} disabled={busy === 'wake'}>
              {tr('ui.automationPanel.cancelCheck')}
            </Button>
          </div>
        ) : (
          <p className="text-[13px] text-fg-dim">
            {tr('ui.automationPanel.noneDuringARunThe')}
          </p>
        )}
      </div>

      <div className="flex flex-col gap-2">
        <SectionTitle>{tr('ui.automationPanel.triggers')}</SectionTitle>
        <p className="text-[12.5px] text-fg-dim">
          {tr('ui.automationPanel.aPostToAWebhook')}
        </p>

        {created && (
          <div role="status" className="rounded-[10px] border border-accent/50 bg-accent/5 p-3">
            <p className="text-[12.5px] font-medium">{tr('ui.automationPanel.copyThisUrlNowIt')}</p>
            <div className="mt-2 flex items-center gap-2">
              <code className="min-w-0 flex-1 break-all rounded bg-bg px-2 py-1.5 font-mono text-[11.5px]">{hookUrl(created.path, addresses)}</code>
              <Button size="sm" variant="outline" onClick={() => copy(hookUrl(created.path, addresses))}>
                {copied ? tr('ui.automationPanel.copied') : tr('ui.automationPanel.copy')}
              </Button>
            </div>
            <p className="mt-2 font-mono text-[11px] text-fg-dim">
              {tr('ui.automationPanel.curlXPostHContent')}{'{"hello":"world"}'}{tr('ui.automationPanel.url')}
            </p>
            <Button size="sm" variant="ghost" className="mt-1" onClick={() => setCreated(null)}>
              {tr('ui.automationPanel.done')}
            </Button>
          </div>
        )}

        {triggers.length > 0 && (
          <ul className="flex flex-col divide-y divide-line rounded-[10px] border border-line">
            {triggers.map((row) => {
              const mail = row.kind === 'gmail';
              const pull = row.kind === 'github';
              const watching = WATCH_KINDS.includes(row.kind || '');
              return (
              <li key={row.id} className="flex flex-wrap items-center gap-2 px-3 py-2">
                <span className={cn('h-1.5 w-1.5 rounded-full', row.enabled ? 'bg-accent' : 'bg-fg-dim')} aria-hidden />
                <span className="text-[13px] font-medium">{row.name}</span>
                {pull ? (
                  <span className="font-mono text-[11px] text-fg-dim">{tr('ui.automationPanel.githubNewsWatchedByThe')}</span>
                ) : mail ? (
                  <span className="font-mono text-[11px] text-fg-dim">
                    {row.match ? tr('ui.automationPanel.onlyMailMatchingMatch', { match: row.match }) : tr('ui.automationPanel.allNewMail')}
                  </span>
                ) : watching ? (
                  <span className="min-w-0 break-all font-mono text-[11px] text-fg-dim">
                    {row.kind === 'calendar'
                      ? `${row.lead_minutes ?? 10} min before${row.match ? ` · "${row.match}"` : ''}`
                      : tr('ui.automationPanel.targetValueEveryEveryMinutes', { target: row.target || '', value: row.match ? ` · ${row.match}` : '', every_minutes: row.every_minutes ?? '' })}
                  </span>
                ) : (
                  <span className="font-mono text-[11px] text-fg-dim">…{row.token_hint}</span>
                )}
                <span className="font-mono text-[11px] text-fg-dim">
                  {trn(row.fire_count, 'ui.count.runs_one', 'ui.count.runs_other')}
                  {row.last_fired_at ? tr('ui.automationPanel.lastUtctolocal', { utcToLocal: utcToLocal(row.last_fired_at) }) : ''}
                </span>
                <span className="flex-1" />
                <Button size="sm" variant="ghost" onClick={() => toggle(row)} disabled={busy !== null}>
                  {row.enabled ? tr('ui.automationPanel.turnOff') : tr('ui.automationPanel.turnOn')}
                </Button>
                {!mail && !pull && !watching && row.secret_waiting && (
                  <Button size="sm" variant="outline" onClick={() => reveal(row.id)} disabled={busy !== null}>
                    {tr('ui.automationPanel.copyUrlOnce')}
                  </Button>
                )}
                {!mail && !pull && !watching && (
                  <Button size="sm" variant="ghost" onClick={() => rotate(row.id)} disabled={busy !== null}>
                    {tr('ui.automationPanel.newUrl')}
                  </Button>
                )}
                <Button size="sm" variant="ghost" className="hover:text-danger-ink" onClick={() => remove(row.id)} disabled={busy !== null}>
                  {tr('ui.automationPanel.delete')}
                </Button>
                {(mail || watching) && row.error && (
                  <p role="alert" className="w-full pl-3.5 text-[12px] text-danger-ink">{row.error}</p>
                )}
                {row.secret_waiting && (
                  <p className="w-full pl-3.5 text-[12px] text-fg-dim">{tr('ui.automationPanel.agentMadeWebhookCopyOnce')}</p>
                )}
                {pull && row.error && (
                  <p className="w-full pl-3.5 text-[12px] text-fg-dim">{row.error}</p>
                )}
              </li>
              );
            })}
          </ul>
        )}

        <form
          className="flex flex-wrap gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            void addTrigger();
          }}
        >
          <label htmlFor="trigger-name" className="sr-only">{tr('ui.automationPanel.webhookName')}</label>
          <input
            id="trigger-name"
            value={newName}
            onChange={(e) => setNewName(e.target.value)}
            placeholder={tr('ui.automationPanel.nameEGGithubReleases')}
            maxLength={80}
            className="h-9 min-w-0 flex-1 rounded-[9px] border border-line bg-bg px-3 text-[13px] outline-none focus:border-accent"
          />
          <Button size="sm" type="submit" disabled={busy === 'add'}>
            {busy === 'add' ? tr('ui.automationPanel.adding') : tr('ui.automationPanel.addWebhook')}
          </Button>
        </form>

        <form
          className="flex flex-wrap gap-2"
          aria-label={tr('ui.automationPanel.startOnNewMail')}
          onSubmit={(e) => {
            e.preventDefault();
            void addMailTrigger();
          }}
        >
          <label htmlFor="trigger-mail-match" className="sr-only">{tr('ui.automationPanel.onlyMailWhoseSenderOr')}</label>
          <input
            id="trigger-mail-match"
            value={mailMatch}
            onChange={(e) => setMailMatch(e.target.value)}
            placeholder={tr('ui.automationPanel.onlyMailFromOrAbout')}
            maxLength={200}
            className="h-9 min-w-0 flex-1 rounded-[9px] border border-line bg-bg px-3 text-[13px] outline-none focus:border-accent"
          />
          <Button size="sm" type="submit" variant="outline" disabled={busy === 'add-mail'}>
            {busy === 'add-mail' ? tr('ui.automationPanel.adding') : tr('ui.automationPanel.startOnNewGmail')}
          </Button>
        </form>

        <form
          className="flex flex-wrap gap-2"
          aria-label={tr('ui.automationPanel.startWhenSomethingChanges')}
          onSubmit={(e) => {
            e.preventDefault();
            void addWatch();
          }}
        >
          <label htmlFor="trigger-watch-kind" className="sr-only">{tr('ui.automationPanel.whatToWatch')}</label>
          <select
            id="trigger-watch-kind"
            value={watchKind}
            onChange={(e) => setWatchKind(e.target.value)}
            className="h-9 rounded-[9px] border border-line bg-bg px-2 text-[13px] outline-none focus:border-accent"
          >
            <option value="page">{tr('ui.automationPanel.aWebPageChanges')}</option>
            <option value="feed">{tr('ui.automationPanel.aFeedOrYoutubeChannel')}</option>
            <option value="folder">{tr('ui.automationPanel.filesArriveInAFolder')}</option>
            <option value="calendar">{tr('ui.automationPanel.aCalendarEventIsAbout')}</option>
          </select>
          {watchKind !== 'calendar' && (
            <>
              <label htmlFor="trigger-watch-target" className="sr-only">{tr('ui.automationPanel.addressOrFolder')}</label>
              <input
                id="trigger-watch-target"
                value={watchTarget}
                onChange={(e) => setWatchTarget(e.target.value)}
                placeholder={watchKind === 'folder' ? tr('ui.automationPanel.folderEGCUsers') : watchKind === 'feed' ? tr('ui.automationPanel.feedOrChannelAddress') : tr('ui.automationPanel.pageAddress')}
                maxLength={2000}
                required
                className="h-9 min-w-[180px] flex-1 rounded-[9px] border border-line bg-bg px-3 text-[13px] outline-none focus:border-accent"
              />
            </>
          )}
          <label htmlFor="trigger-watch-match" className="sr-only">{tr('ui.automationPanel.onlyThisPart')}</label>
          <input
            id="trigger-watch-match"
            value={watchMatch}
            onChange={(e) => setWatchMatch(e.target.value)}
            placeholder={watchKind === 'page' ? tr('ui.automationPanel.onlyThisPartPriceOr') : watchKind === 'folder' ? tr('ui.automationPanel.onlyTheseFilesPdf') : tr('ui.automationPanel.onlyWhenTheTitleHas')}
            maxLength={200}
            className="h-9 min-w-[140px] flex-1 rounded-[9px] border border-line bg-bg px-3 text-[13px] outline-none focus:border-accent"
          />
          <label htmlFor="trigger-watch-minutes" className="sr-only">{tr('ui.automationPanel.minutes')}</label>
          <input
            id="trigger-watch-minutes"
            inputMode="numeric"
            value={watchMinutes}
            onChange={(e) => setWatchMinutes(e.target.value.replace(/[^\d]/g, ''))}
            placeholder={watchKind === 'calendar' ? tr('ui.automationPanel.minutesBefore10') : watchKind === 'folder' ? tr('ui.automationPanel.everyMin1') : watchKind === 'feed' ? tr('ui.automationPanel.everyMin15') : tr('ui.automationPanel.everyMin30')}
            className="h-9 w-[150px] rounded-[9px] border border-line bg-bg px-3 text-[13px] outline-none focus:border-accent"
          />
          <Button size="sm" type="submit" variant="outline" disabled={busy === 'add-watch'}>
            {busy === 'add-watch' ? tr('ui.automationPanel.adding') : tr('ui.automationPanel.startWatching')}
          </Button>
        </form>

        {events.length > 0 && (
          <div className="mt-1">
            <div className="mb-1 font-mono text-[10px] tracking-[0.14em] text-fg-dim">{tr('ui.automationPanel.recentEvents')}</div>
            <ul className="flex flex-col gap-1">
              {events.slice(0, 5).map((ev) => (
                <li key={ev.id} className="flex items-center gap-2 font-mono text-[11px] text-fg-dim">
                  <span className={cn(ev.status === 'dispatched' && 'text-ok', ev.status === 'dropped' && 'text-danger-ink')}>
                    {ev.status === 'dispatched' ? tr('ui.automationPanel.ran') : ev.status === 'pending' ? tr('ui.automationPanel.waiting') : ev.status}
                  </span>
                  <span>{ev.received_at ? utcToLocal(ev.received_at) : ''}</span>
                  <span className="min-w-0 flex-1 truncate">{ev.payload}</span>
                </li>
              ))}
            </ul>
          </div>
        )}
      </div>
    </section>
  );
}
