import { useEffect, useState } from 'react';
import { api, errorMessage } from '@/lib/api';
import { Group, SettingRow, primaryButtonClass } from '@/components/settings/ui';
import { modelId, tokensLabel, useWorkerModels, type SwarmLimits } from '@/lib/swarms';
import { HARNESS_PROVIDERS, PROVIDERS } from '@/lib/providers';
import { tr } from '@/lib/i18n';

const inputClass =
  'h-10 w-28 rounded-lg border border-line bg-panel-2 px-3 text-right font-mono text-[13px] outline-none focus:border-accent md:h-9';

const selectClass =
  'h-10 max-w-[260px] rounded-lg border border-line bg-panel-2 px-2 text-[13px] outline-none focus:border-accent md:h-9';

type Field = 'concurrency' | 'max_workers' | 'token_budget' | 'auto_start' | 'reader_cap' | 'editor_cap';

const SIZES = ['small', 'medium', 'large'];

const fresh = (data: SwarmLimits): Record<Field, string> => ({
  concurrency: String(data.concurrency),
  max_workers: String(data.max_workers),
  token_budget: String(data.token_budget),
  auto_start: String(data.auto_start),
  reader_cap: String(data.reader_cap ?? 0),
  editor_cap: String(data.editor_cap ?? 0),
});

/** Limits on swarms: how many workers an agent may start and what they may spend. */
export function SwarmSettings() {
  const [limits, setLimits] = useState<SwarmLimits | null>(null);
  const [draft, setDraft] = useState<Record<Field, string>>({ concurrency: '', max_workers: '', token_budget: '', auto_start: '', reader_cap: '', editor_cap: '' });
  // Fetched again after each save: which models are eligible depends on the settings.
  const [menuKey, setMenuKey] = useState(0);
  const menu = useWorkerModels(limits?.enabled ?? false, menuKey);
  const [error, setError] = useState('');
  const [saved, setSaved] = useState(false);
  const [busy, setBusy] = useState(false);

  // Take what the server confirmed, but keep a number someone is still typing:
  // a field is replaced only when it was sent or had no unsaved change.
  const adopt = (data: SwarmLimits, sent?: Record<string, unknown>, before?: SwarmLimits | null) => {
    const next = fresh(data);
    const was = before ? fresh(before) : null;
    setLimits(data);
    setDraft((d) => {
      if (!sent || !was) return next;
      const merged = { ...d };
      (Object.keys(next) as Field[]).forEach((field) => {
        if (field in sent || d[field] === was[field]) merged[field] = next[field];
      });
      return merged;
    });
  };

  useEffect(() => {
    api.get<SwarmLimits>('/swarms/settings')
      .then(({ data }) => { setLimits(data); setDraft(fresh(data)); })
      .catch((err) => setError(errorMessage(err, tr('ui.settings.swarms.couldNotLoadTheSwarm'))));
  }, []);

  const save = async (patch: Record<string, unknown>) => {
    setBusy(true);
    setError('');
    setSaved(false);
    try {
      const { data } = await api.put<SwarmLimits>('/swarms/settings', patch);
      adopt(data, patch, limits);
      setMenuKey((k) => k + 1);
      setSaved(true);
    } catch (err) {
      setError(errorMessage(err, tr('ui.settings.swarms.couldNotSaveTheSwarm')));
    } finally {
      setBusy(false);
    }
  };

  if (!limits) return <p role={error ? 'alert' : 'status'} className="text-[13px] text-fg-dim">{error || tr('ui.settings.swarms.loading')}</p>;

  const number = (field: Field, label: string, max?: number) => (
    <input
      type="number"
      inputMode="numeric"
      min={field === 'auto_start' || field === 'reader_cap' || field === 'editor_cap' ? 0 : 1}
      max={max}
      aria-label={label}
      value={draft[field]}
      disabled={!limits.enabled}
      onChange={(e) => { setSaved(false); setDraft((d) => ({ ...d, [field]: e.target.value })); }}
      className={inputClass}
    />
  );
  const changed = (Object.keys(draft) as Field[]).some((field) => draft[field] !== String(limits[field]));

  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        void save(Object.fromEntries((Object.keys(draft) as Field[]).map((field) => [field, Number(draft[field])])));
      }}
    >
      <Group>
        <SettingRow
          label={tr('ui.settings.swarms.letAgentsStartSwarms')}
          detail={tr('ui.settings.swarms.anAgentCanSplitA')}
        >
          <label className="flex min-h-11 cursor-pointer items-center gap-2 text-[13px] md:min-h-0">
            <input
              type="checkbox"
              checked={limits.enabled}
              disabled={busy}
              onChange={(e) => void save({ enabled: e.target.checked })}
              className="accent-[var(--accent)]"
            />
            {limits.enabled ? tr('ui.settings.swarms.on') : tr('ui.settings.swarms.off')}
          </label>
        </SettingRow>
        <SettingRow label={tr('ui.settings.swarms.workersAtOnce')} detail={tr('ui.settings.swarms.howManyOfASwarm', { concurrency: limits.ceilings.concurrency })}>
          {number('concurrency', 'Workers at once', limits.ceilings.concurrency)}
        </SettingRow>
        <SettingRow label={tr('ui.settings.swarms.workersPerSwarm')} detail={tr('ui.settings.swarms.theMostWorkersOneSwarm', { max_workers: limits.ceilings.max_workers })}>
          {number('max_workers', 'Workers per swarm', limits.ceilings.max_workers)}
        </SettingRow>
        <SettingRow
          label={tr('ui.settings.swarms.startWithoutAsking')}
          detail={tr('ui.settings.swarms.anAgentMayStartThis')}
        >
          {number('auto_start', tr('ui.settings.swarms.startWithoutAsking'))}
        </SettingRow>
        <SettingRow
          label={tr('ui.settings.swarms.tokenLimitPerSwarm')}
          detail={tr('ui.settings.swarms.aSwarmStopsStartingWorkers', { kensLabel: tokensLabel(limits.token_budget), kensLabel2: tokensLabel(limits.ceilings.token_budget) })}
        >
          {number('token_budget', 'Token limit per swarm', limits.ceilings.token_budget)}
        </SettingRow>
        <SettingRow label={tr('ui.settings.swarms.readerCap')} detail={tr('ui.settings.swarms.readerCapDetail')}>
          {number('reader_cap', tr('ui.settings.swarms.readerCap'))}
        </SettingRow>
        <SettingRow label={tr('ui.settings.swarms.editorCap')} detail={tr('ui.settings.swarms.editorCapDetail')}>
          {number('editor_cap', tr('ui.settings.swarms.editorCap'))}
        </SettingRow>
      </Group>
      <h3 className="mb-1.5 mt-5 text-[13px] font-medium">{tr('ui.settings.swarms.workerModels')}</h3>
      <p className="mb-2 text-[12.5px] text-fg-dim">{tr('ui.settings.swarms.workerModelsDetail')}</p>
      <Group>
        {['default', ...(limits.kinds ?? [])].map((kind) => (
          <SettingRow
            key={kind}
            label={kind === 'default' ? tr('ui.settings.swarms.anyJob') : kind}
            detail={kind === 'default' ? tr('ui.settings.swarms.anyJobDetail') : ''}
          >
            <select
              aria-label={tr('ui.settings.swarms.modelForKind', { kind })}
              value={limits.worker_models?.[kind] ?? ''}
              disabled={busy || !limits.enabled}
              onChange={(e) => {
                const next = { ...(limits.worker_models ?? {}) };
                if (e.target.value) next[kind] = e.target.value;
                else delete next[kind];
                void save({ worker_models: next });
              }}
              className={selectClass}
            >
              <option value="">{tr('ui.settings.swarms.auto')}</option>
              {SIZES.map((size) => <option key={size} value={size}>{tr('ui.settings.swarms.bestSize', { size })}</option>)}
              {(menu?.models ?? []).map((m) => (
                <option key={modelId(m)} value={modelId(m)}>{modelId(m)}</option>
              ))}
              {limits.worker_models?.[kind] && !SIZES.includes(limits.worker_models[kind])
                && !(menu?.models ?? []).some((m) => modelId(m) === limits.worker_models[kind]) && (
                <option value={limits.worker_models[kind]}>{limits.worker_models[kind]}</option>
              )}
            </select>
          </SettingRow>
        ))}
        <SettingRow label={tr('ui.settings.swarms.workerEffort')} detail={tr('ui.settings.swarms.workerEffortDetail')}>
          <select
            aria-label={tr('ui.settings.swarms.workerEffort')}
            value={limits.worker_effort ?? ''}
            disabled={busy || !limits.enabled}
            onChange={(e) => void save({ worker_effort: e.target.value })}
            className={selectClass}
          >
            <option value="">{tr('ui.settings.swarms.byKindOfJob')}</option>
            {(menu?.efforts?.length ? menu.efforts : ['low', 'medium', 'high']).map((x) => <option key={x} value={x}>{x}</option>)}
          </select>
        </SettingRow>
        <SettingRow
          label={tr('ui.settings.swarms.providers')}
          detail={limits.admin_providers?.length
            ? tr('ui.settings.swarms.providersAdmin', { providers: limits.admin_providers.join(', ') })
            : tr('ui.settings.swarms.providersDetail')}
        >
          <div className="flex max-w-[320px] flex-wrap justify-end gap-x-3 gap-y-1">
            {[...PROVIDERS, ...HARNESS_PROVIDERS].map((provider) => {
              const blocked = (limits.blocked_providers ?? []).includes(provider);
              return (
                <label key={provider} className="flex min-h-11 cursor-pointer items-center gap-1.5 text-[12.5px] md:min-h-0">
                  <input
                    type="checkbox"
                    checked={!blocked}
                    disabled={busy || !limits.enabled}
                    onChange={() => void save({
                      blocked_providers: blocked
                        ? limits.blocked_providers.filter((p) => p !== provider)
                        : [...(limits.blocked_providers ?? []), provider],
                    })}
                    className="accent-[var(--accent)]"
                  />
                  {provider}
                </label>
              );
            })}
          </div>
        </SettingRow>
      </Group>
      <div className="mt-3 flex flex-wrap items-center gap-3">
        <button type="submit" disabled={busy || !changed || !limits.enabled} className={primaryButtonClass}>{tr('ui.settings.swarms.saveLimits')}</button>
        {saved && <span role="status" className="text-[12.5px] text-fg-dim">{tr('ui.settings.swarms.saved')}</span>}
        {error && <span role="alert" className="text-[12.5px] text-danger-ink">{error}</span>}
      </div>
    </form>
  );
}
