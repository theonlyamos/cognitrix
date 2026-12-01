import { useCallback, useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { api, errorMessage } from '@/lib/api';
import { utcToLocal } from '@/lib/time';
import { Group, SectionHeader, StatusPill, SubHeading, buttonClass, primaryButtonClass, quietButtonClass } from '@/components/settings/ui';
import { tr } from '@/lib/i18n';

interface CheckResult {
  status: 'pass' | 'fail' | 'not_set_up';
  detail: string;
  fix: string;
  link: string;
  seconds: number;
  at: string;
}

interface CheckRow {
  id: string;
  group: string;
  label: string;
  what: string;
  /** Does something you can see (sends a mail, starts a computer): runs only from its own button. */
  full: boolean;
  result: CheckResult | null;
}

interface HealthStatus {
  checks: CheckRow[];
  ran_at: string | null;
  nightly: boolean;
  passed: number;
  failed: number;
}

/** Settings > Health: a short real test of every service that is set up. */
export function HealthSettings() {
  const [status, setStatus] = useState<HealthStatus | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState('');

  const load = useCallback(async () => {
    try {
      const { data } = await api.get<HealthStatus>('/health/checks');
      setStatus(data);
    } catch (e) {
      setError(errorMessage(e, tr('ui.settings.health.couldNotLoadTheHealth')));
    }
  }, []);

  useEffect(() => { void load(); }, [load]);

  const run = async (only?: string) => {
    setBusy(only || 'all');
    setError('');
    try {
      const { data } = await api.post<HealthStatus>('/health/run', { only: only || null }, { timeout: 240_000 });
      setStatus(data);
    } catch (e) {
      setError(errorMessage(e, tr('ui.settings.health.theChecksCouldNotRun')));
    } finally {
      setBusy(null);
    }
  };

  const setNightly = async (nightly: boolean) => {
    try {
      const { data } = await api.put<HealthStatus>('/health/nightly', { nightly });
      setStatus(data);
    } catch (e) {
      setError(errorMessage(e, tr('ui.settings.health.couldNotSaveThat')));
    }
  };

  const groups: { name: string; rows: CheckRow[] }[] = [];
  for (const row of status?.checks || []) {
    const last = groups[groups.length - 1];
    if (last && last.name === row.group) last.rows.push(row);
    else groups.push({ name: row.group, rows: [row] });
  }

  return (
    <>
      <SectionHeader
        title={tr('ui.settings.health.health')}
        description={tr('ui.settings.health.aShortRealTestOf')}
      />
      <Group className="flex flex-wrap items-center gap-3 p-3.5">
        <button type="button" className={primaryButtonClass} onClick={() => run()} disabled={busy !== null}>
          {busy === 'all' ? tr('ui.settings.health.checking') : tr('ui.settings.health.runAllChecks')}
        </button>
        {status && (status.passed > 0 || status.failed > 0) && (
          <span className="text-[13px]">
            {status.failed > 0
              ? <StatusPill tone="warn">{tr('ui.settings.health.failedFailed', { failed: status.failed })}</StatusPill>
              : <StatusPill tone="ok">{tr('ui.settings.health.allPassed')}</StatusPill>}
            <span className="ml-2 text-fg-dim">{status.passed}{' '}{tr('ui.settings.health.passed')}{status.ran_at ? tr('ui.settings.health.lastRunUtctolocal', { utcToLocal: utcToLocal(status.ran_at) }) : ''}</span>
          </span>
        )}
        <span className="flex-1" />
        <label className="flex items-center gap-2 text-[12.5px] text-fg-dim">
          <input type="checkbox" checked={!!status?.nightly} onChange={(e) => setNightly(e.target.checked)} className="accent-[var(--accent)]" />
          {tr('ui.settings.health.checkEveryNightAndTell')}
        </label>
      </Group>
      {error && <p role="alert" className="mt-2 text-[12.5px] text-danger-ink">{error}</p>}
      {!status && !error && <p className="mt-4 text-[13px] text-fg-dim">{tr('ui.settings.health.loading')}</p>}

      {groups.map((group) => (
        <div key={group.name}>
          <SubHeading className="mt-7">{group.name}</SubHeading>
          <Group className="divide-y divide-line">
            {group.rows.map((row) => {
              const r = row.result;
              const running = busy === row.id || (busy === 'all' && !row.full);
              return (
                <div key={row.id} className="flex flex-wrap items-start gap-x-3 gap-y-1 px-3.5 py-3">
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-[13.5px] font-medium">{row.label}</span>
                      {running ? <StatusPill tone="accent">{tr('ui.settings.health.checking_9787')}</StatusPill>
                        : !r ? <StatusPill tone="off">{tr('ui.settings.health.notRunYet')}</StatusPill>
                          : r.status === 'pass' ? <StatusPill tone="ok">{tr('ui.settings.health.passed_271d')}</StatusPill>
                            : r.status === 'fail' ? <StatusPill tone="warn">{tr('ui.settings.health.failed')}</StatusPill>
                              : <StatusPill tone="off">{tr('ui.settings.health.notSetUp')}</StatusPill>}
                    </div>
                    <p className="mt-0.5 break-words text-[12.5px] text-fg-dim">
                      {r && !running ? r.detail : row.what}
                    </p>
                    {r && !running && r.status === 'fail' && r.fix && (
                      <p className="mt-1 text-[12.5px]">
                        {r.fix}{' '}
                        {r.link && <Link to={r.link} className="text-accent underline-offset-2 hover:underline">{tr('ui.settings.health.openTheSetting')}</Link>}
                      </p>
                    )}
                  </div>
                  <button
                    type="button"
                    className={row.full ? buttonClass : quietButtonClass}
                    onClick={() => run(row.id)}
                    disabled={busy !== null}
                  >
                    {row.full ? tr('ui.settings.health.run') : r ? tr('ui.settings.health.checkAgain') : tr('ui.settings.health.check')}
                  </button>
                </div>
              );
            })}
          </Group>
        </div>
      ))}
    </>
  );
}
