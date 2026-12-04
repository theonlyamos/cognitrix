import { useCallback, useEffect, useRef, useState } from 'react';
import { HARNESS_INSTALL, HARNESS_PROVIDERS, PROVIDER_LABELS } from '@/lib/providers';
import { useSystemInfo } from '@/hooks/useSystemInfo';
import {
  cancelPlanLogin, checkPlanLogin, finishPlanLogin, loadCodingClis, loadPlanSignIns, loadSandboxClis, removePlanSignIn,
  savePlanSignIn, startPlanLogin, updateCodingCli, updating,
  type CodingCli, type CodingClis, type PlanSignIn, type PlanSignIns, type SandboxClis,
} from '@/lib/codingClis';
import { updateSandbox } from '@/lib/sandbox';
import { forgetLimits } from '@/lib/harnessLimits';
import { timeAgo } from '@/lib/agentDraft';
import { errorMessage } from '@/lib/api';
import { Group, SettingRow, StatusPill, SubHeading, buttonClass, primaryButtonClass } from './ui';
import { tr } from '@/lib/i18n';

/** The command to paste: what comes before ", then run" or a bracketed aside. */
export const installCommand = (line: string) => line.split(/, then | \(/)[0].trim();

function CopyCommand({ line, name, full = false }: { line: string; name: string; full?: boolean }) {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(full ? line : installCommand(line));
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch { /* no clipboard here: the command is on screen to select */ }
  };
  return (
    <span className="flex flex-wrap items-start gap-x-2 gap-y-1">
      <code className="min-w-0 break-words font-mono text-[11.5px]">{line}</code>
      <button type="button" onClick={() => void copy()} aria-label={tr('ui.settings.codingAgents.copyFor', { name })}
        className="flex-none text-[12px] text-accent-ink underline-offset-2 hover:underline">
        {copied ? tr('ui.settings.codingAgents.copied') : tr('ui.settings.codingAgents.copy')}
      </button>
    </span>
  );
}

const METHOD_LABELS: Record<string, string> = {
  npm: 'npm', pnpm: 'pnpm', bun: 'bun', yarn: 'Yarn', volta: 'Volta', brew: 'Homebrew', nix: 'Nix', winget: 'WinGet', choco: 'Chocolatey', scoop: 'Scoop', mise: 'mise',
};

/** Version, how it was installed, and what's out, under the CLI's name. */
function CliDetail({ cli }: { cli: CodingCli }) {
  const name = cli.label;
  const via = cli.method === 'native' || cli.method === 'agy'
    ? tr('ui.settings.codingAgents.ownInstaller') : cli.method && METHOD_LABELS[cli.method];
  const job = cli.job;
  return (
    <span className="block space-y-1">
      <span className="block">
        {cli.version ? `v${cli.version}` : tr('ui.settings.codingAgents.versionUnknown')}
        {via && <> · {tr('ui.settings.codingAgents.via', { method: via })}</>}
        {cli.update_available && cli.latest && <> · <span className="text-warn-ink">{tr('ui.settings.codingAgents.isOut', { version: cli.latest })}</span></>}
      </span>
      {cli.update_available && !cli.can_update && cli.manual && (
        <span className="block">
          {tr('ui.settings.codingAgents.updateByHand')}{' '}
          <CopyCommand line={cli.manual} name={name} full />
        </span>
      )}
      {job?.status === 'updated' && (
        <span className="block text-ok">
          {tr('ui.settings.codingAgents.updatedFromTo', { from: job.from_version || '?', to: job.to_version || '?' })}
        </span>
      )}
      {job?.status === 'unchanged' && <span className="block">{job.message}</span>}
      {job?.status === 'failed' && (
        <span className="block text-danger-ink">
          {tr('ui.settings.codingAgents.updateFailed')} {job.message}
          {cli.manual && <span className="mt-1 block text-fg-dim">{tr('ui.settings.codingAgents.updateByHand')} <CopyCommand line={cli.manual} name={name} full /></span>}
        </span>
      )}
      {job && job.output && job.status !== 'queued' && job.status !== 'running' && (
        <details className="text-fg-dim">
          <summary className="cursor-pointer text-[12px]">{tr('ui.settings.codingAgents.output')}</summary>
          <pre className="mt-1 max-h-48 overflow-auto whitespace-pre-wrap break-words rounded-md border border-line bg-bg p-2 font-mono text-[11px]">{job.output}</pre>
        </details>
      )}
    </span>
  );
}

function SandboxSection({ sandbox, onUpdated }: { sandbox: SandboxClis; onUpdated: () => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  if (!sandbox.running || !sandbox.clis.length) return null;
  const behind = sandbox.clis.filter((c) => c.update_available);
  const restart = async () => {
    setBusy(true);
    setError('');
    try {
      await updateSandbox();
      onUpdated();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="space-y-2 pt-2">
      <SubHeading>{tr('ui.settings.codingAgents.inSandbox')}</SubHeading>
      <Group>
        {sandbox.clis.map((c) => (
          <SettingRow key={c.key} label={c.label}
            detail={<>{c.version ? `v${c.version}` : tr('ui.settings.codingAgents.versionUnknown')}
              {c.update_available && c.latest && <> · <span className="text-warn-ink">{tr('ui.settings.codingAgents.isOut', { version: c.latest })}</span></>}</>}>
            {c.update_available
              ? <StatusPill tone="warn">{tr('ui.settings.codingAgents.behind')}</StatusPill>
              : <StatusPill tone="ok">{tr('ui.settings.codingAgents.upToDate')}</StatusPill>}
          </SettingRow>
        ))}
        {behind.length > 0 && (
          <SettingRow
            label={sandbox.image_update ? tr('ui.settings.codingAgents.sandboxImageReady') : tr('ui.settings.codingAgents.sandboxNextImage')}
            detail={error || (sandbox.image_update ? tr('ui.settings.codingAgents.sandboxRestartDetail') : tr('ui.settings.codingAgents.sandboxNextImageDetail'))}>
            {sandbox.image_update && (
              <button type="button" onClick={() => void restart()} disabled={busy} className={primaryButtonClass}>
                {busy ? tr('ui.settings.codingAgents.updating') : tr('ui.settings.codingAgents.updateSandbox')}
              </button>
            )}
          </SettingRow>
        )}
      </Group>
    </div>
  );
}

/** Claude Code in the sandbox on the person's own plan: a `claude setup-token`
 *  sign-in, used instead of the API key, and how its limits get read there
 *  (they then show on the Usage page and Dashboard, a shared server too). */
export function SandboxPlanSignIn({ sandboxOn }: { sandboxOn: boolean }) {
  const [state, setState] = useState<PlanSignIns | null>(null);
  useEffect(() => {
    let alive = true;
    loadPlanSignIns().then((s) => alive && setState(s)).catch(() => undefined);
    return () => { alive = false; };
  }, []);
  // A saved sign-in stays removable even with the sandbox turned off.
  const shown = Object.entries(state?.clis ?? {}).filter(([, c]) => sandboxOn || c.saved);
  if (!shown.length) return null;
  // Each row's answers only update that row: two rows busy at once never
  // undo each other.
  const merge = (cli: string, next: PlanSignIns) => setState((prev) => (prev
    ? { ...next, clis: { ...prev.clis, [cli]: next.clis[cli] ?? prev.clis[cli] } }
    : next));
  const changed = (cli: string, next: PlanSignIns) => {
    merge(cli, next);
    forgetLimits(); // the sandbox's readings belong to the old sign-in
  };
  return (
    <div className="space-y-2 pt-2">
      <SubHeading>{tr('ui.settings.codingAgents.sandboxPlan')}</SubHeading>
      <Group>
        {shown.map(([cli, info]) => (info.kind ?? 'token') === 'token'
          ? <TokenPlanRow key={cli} cli={cli} info={info} onChange={(s) => changed(cli, s)} />
          : <LoginPlanRow key={cli} cli={cli} info={info} sandboxOn={sandboxOn}
            onChange={(s) => changed(cli, s)} onState={(s) => merge(cli, s)} />)}
      </Group>
    </div>
  );
}

const PLAN_PROVIDER: Record<string, string> = { claude: 'Claude', codex: 'ChatGPT', gemini: 'Google' };

/** Claude Code: a long-lived token from `claude setup-token`, pasted. */
function TokenPlanRow({ cli, info, onChange }: { cli: string; info: PlanSignIn; onChange: (s: PlanSignIns) => void }) {
  const [token, setToken] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const latest = useRef(0);
  const act = async (fn: () => Promise<PlanSignIns>) => {
    const id = ++latest.current;
    setBusy(true);
    setError('');
    try {
      const next = await fn();
      if (id !== latest.current) return; // a newer action answers for this row
      onChange(next);
      setToken('');
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  };
  const name = PROVIDER_LABELS[info.harness] || 'Claude Code';
  return (
    <SettingRow
      label={tr('ui.settings.codingAgents.sandboxPlanName', { name })}
      detail={(
        <span className="block space-y-1.5">
          <span className="block">
            {info.unreadable
              ? <span className="text-danger-ink">{tr('ui.settings.codingAgents.sandboxPlanUnreadable')}</span>
              : info.saved
                ? tr('ui.settings.codingAgents.sandboxPlanSaved', { hint: info.hint })
                : tr('ui.settings.codingAgents.sandboxPlanDetail')}
          </span>
          {(!info.saved || info.unreadable) && (
            <span className="block">
              {tr('ui.settings.codingAgents.sandboxPlanHow')}{' '}
              <CopyCommand line="claude setup-token" name={name} full />
            </span>
          )}
          {(!info.saved || info.unreadable) && (
            <form className="flex flex-wrap gap-2 pt-0.5" onSubmit={(e) => { e.preventDefault(); if (token.trim()) void act(() => savePlanSignIn(cli, token)); }}>
              <input type="password" autoComplete="off" spellCheck={false} value={token} onChange={(e) => setToken(e.target.value)}
                aria-label={tr('ui.settings.codingAgents.sandboxPlanToken')} placeholder="sk-ant-oat01-…"
                className="h-9 min-w-0 flex-1 rounded-lg border border-line bg-bg px-2.5 font-mono text-[12px] text-fg outline-none focus:border-accent md:h-8" />
              <button type="submit" disabled={busy || !token.trim()} className={primaryButtonClass}>
                {tr('ui.settings.codingAgents.sandboxPlanSave')}
              </button>
            </form>
          )}
          {error && <span className="block text-danger-ink">{error}</span>}
        </span>
      )}
    >
      {info.saved && (
        <button type="button" disabled={busy} onClick={() => void act(() => removePlanSignIn(cli))} className={buttonClass}>
          {tr('ui.settings.codingAgents.sandboxPlanRemove')}
        </button>
      )}
    </SettingRow>
  );
}

/** Codex (ChatGPT device code, run in the sandbox) and Gemini CLI (Google's
 *  sign-in page, then paste the code it shows). */
function LoginPlanRow({ cli, info, sandboxOn, onChange, onState }: {
  cli: string; info: PlanSignIn; sandboxOn: boolean;
  onChange: (s: PlanSignIns) => void; onState: (s: PlanSignIns) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [code, setCode] = useState('');
  const name = PROVIDER_LABELS[info.harness] || cli;
  const provider = PLAN_PROVIDER[cli] || name;
  const login = info.login && info.login.state === 'waiting' ? info.login : null;
  const failed = info.login && info.login.state === 'failed' ? info.login.error : '';
  // Only the newest request's answer is used (a slow check never undoes a cancel).
  const latest = useRef(0);
  const handlers = useRef({ onChange, onState });
  handlers.current = { onChange, onState };

  // Codex finishes in the sandbox (the server sees it through even when this
  // page is closed): look in every few seconds to show it.
  useEffect(() => {
    if (!login || info.kind !== 'codex') return;
    let alive = true;
    const timer = window.setInterval(() => {
      const id = ++latest.current;
      checkPlanLogin(cli).then((s) => {
        if (!alive || id !== latest.current) return;
        const now = s.clis[cli];
        if (now?.saved && !now.login) handlers.current.onChange(s); else handlers.current.onState(s);
      }).catch(() => undefined);
    }, 3000);
    return () => { alive = false; window.clearInterval(timer); };
  }, [!!login, info.kind, cli]);

  const act = async (fn: () => Promise<PlanSignIns>, changesSignIn = false) => {
    const id = ++latest.current;
    setBusy(true);
    setError('');
    try {
      const next = await fn();
      if (id !== latest.current) return;
      if (changesSignIn) onChange(next); else onState(next);
      setCode('');
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  const status = info.unreadable
    ? <span className="text-danger-ink">{tr('ui.settings.codingAgents.sandboxPlanUnreadableAny', { name })}</span>
    : info.problem
      ? <span className="text-danger-ink">{info.problem}</span>
      : info.saved
        ? tr('ui.settings.codingAgents.sandboxPlanSignedIn', {
          name, who: info.hint || provider, plan: info.plan ? ` (${info.plan})` : '',
        })
        : tr(cli === 'codex' ? 'ui.settings.codingAgents.sandboxPlanCodexDetail' : 'ui.settings.codingAgents.sandboxPlanGeminiDetail');

  return (
    <SettingRow
      label={tr('ui.settings.codingAgents.sandboxPlanName', { name })}
      detail={(
        <span className="block space-y-1.5">
          <span className="block">{status}</span>
          {/* Said before the first sign-in too: what the agents get, and what they don't. */}
          <span className="block text-fg-subtle">{tr('ui.settings.codingAgents.sandboxPlanFileNote', { name, provider })}</span>
          {login && (
            <span className="block space-y-1.5 rounded-lg border border-line bg-bg-subtle p-2.5">
              <span className="block">
                {tr(cli === 'codex' ? 'ui.settings.codingAgents.sandboxPlanCodexStep' : 'ui.settings.codingAgents.sandboxPlanGeminiStep')}
              </span>
              <a href={login.url} target="_blank" rel="noopener noreferrer"
                className="block break-all text-accent-ink underline underline-offset-2">
                {cli === 'codex' ? login.url : tr('ui.settings.codingAgents.sandboxPlanOpenGoogle')}
              </a>
              {login.code && (
                <span className="block">
                  <CopyCommand line={login.code} name={name} full />
                </span>
              )}
              {cli === 'codex' && (
                <span className="block text-fg-subtle" role="status">{tr('ui.settings.codingAgents.sandboxPlanWaiting')}</span>
              )}
              {cli !== 'codex' && (
                <form className="flex flex-wrap gap-2 pt-0.5" onSubmit={(e) => { e.preventDefault(); if (code.trim()) void act(() => finishPlanLogin(cli, code), true); }}>
                  <input type="password" autoComplete="off" spellCheck={false} value={code} onChange={(e) => setCode(e.target.value)}
                    aria-label={tr('ui.settings.codingAgents.sandboxPlanGoogleCode')} placeholder={tr('ui.settings.codingAgents.sandboxPlanGoogleCode')}
                    className="h-9 min-w-0 flex-1 rounded-lg border border-line bg-bg px-2.5 font-mono text-[12px] text-fg outline-none focus:border-accent md:h-8" />
                  <button type="submit" disabled={busy || !code.trim()} className={primaryButtonClass}>
                    {tr('ui.settings.codingAgents.sandboxPlanSave')}
                  </button>
                </form>
              )}
            </span>
          )}
          {failed && !login && <span className="block text-danger-ink">{failed}</span>}
          {error && <span className="block text-danger-ink">{error}</span>}
        </span>
      )}
    >
      <span className="flex flex-wrap justify-end gap-2">
        {login && (
          <button type="button" disabled={busy} onClick={() => void act(() => cancelPlanLogin(cli))} className={buttonClass}>
            {tr('ui.settings.codingAgents.sandboxPlanCancel')}
          </button>
        )}
        {!login && sandboxOn && (!info.saved || info.unreadable || !!info.problem) && (
          <button type="button" disabled={busy} onClick={() => void act(() => startPlanLogin(cli))} className={primaryButtonClass}>
            {busy ? tr('ui.settings.codingAgents.sandboxPlanStarting') : tr('ui.settings.codingAgents.sandboxPlanSignIn', { provider })}
          </button>
        )}
        {info.saved && !login && (
          <button type="button" disabled={busy} onClick={() => void act(() => removePlanSignIn(cli), true)} className={buttonClass}>
            {tr('ui.settings.codingAgents.sandboxPlanRemove')}
          </button>
        )}
      </span>
    </SettingRow>
  );
}

/** Settings › Models and keys: the coding agent CLIs an agent can run on
 *  (cognitrix/providers/harness.py HARNESSES), signed in with the person's own
 *  plan instead of a key: which version is installed, which is out, and an
 *  Update button that runs the installer that put each one here
 *  (GET/POST /system/coding-clis). Only the desktop app runs CLIs; elsewhere
 *  this falls back to /system/info's installed list. */
export function CodingAgents() {
  const { info, reload } = useSystemInfo();
  const [state, setState] = useState<CodingClis | null>(null);
  const [unavailable, setUnavailable] = useState(false);
  const [checking, setChecking] = useState(false);
  const [sandbox, setSandbox] = useState<SandboxClis | null>(null);
  const [refused, setRefused] = useState<Record<string, { busy: boolean; message: string }>>({});
  const alive = useRef(true);

  const load = useCallback(async (refresh = false) => {
    if (refresh) setChecking(true);
    try {
      const data = await loadCodingClis(refresh);
      if (alive.current) { setState(data); setUnavailable(false); }
    } catch {
      if (alive.current) setUnavailable(true);
    } finally {
      if (alive.current) setChecking(false);
    }
    loadSandboxClis().then((s) => alive.current && setSandbox(s)).catch(() => undefined);
  }, []);

  useEffect(() => {
    alive.current = true;
    void load();
    return () => { alive.current = false; };
  }, [load]);

  // While an update runs, look again every two seconds.
  const running = state?.clis.some(updating) ?? false;
  useEffect(() => {
    if (!running) return;
    const timer = window.setInterval(() => {
      loadCodingClis().then((d) => alive.current && setState(d)).catch(() => undefined);
    }, 2000);
    return () => window.clearInterval(timer);
  }, [running]);

  const start = async (key: string, force = false) => {
    setRefused((r) => { const next = { ...r }; delete next[key]; return next; });
    const got = await updateCodingCli(key, force);
    if (!got.ok) {
      setRefused((r) => ({ ...r, [key]: { busy: got.busy, message: got.message } }));
      return;
    }
    setState((s) => s && { ...s, clis: s.clis.map((c) => (c.key === key ? { ...c, job: got.job } : c)) });
  };

  const updatable = state?.clis.filter((c) => c.update_available && c.can_update && !updating(c)) ?? [];
  const updateAll = async () => {
    for (const cli of updatable) await start(cli.key);
  };

  if (unavailable || (!state && info && !info.desktop)) {
    return (
      <>
        <InstalledOnly harnesses={info?.harnesses} loaded={!!info} reload={reload} />
        <div className="-mt-4 mb-6 empty:hidden"><SandboxPlanSignIn sandboxOn={!!sandbox?.enabled} /></div>
      </>
    );
  }

  return (
    <div className="mb-6 space-y-2">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        <div className="text-[13.5px] font-medium">{tr('ui.settings.codingAgents.title')}</div>
        <div className="flex items-baseline gap-3">
          {updatable.length > 1 && (
            <button type="button" onClick={() => void updateAll()} className="text-[12.5px] text-accent-ink underline-offset-2 hover:underline">
              {tr('ui.settings.codingAgents.updateAll', { n: updatable.length })}
            </button>
          )}
          <button type="button" onClick={() => { void load(true); reload(); }} disabled={checking}
            className="text-[12.5px] text-accent-ink underline-offset-2 hover:underline disabled:opacity-60">
            {checking ? tr('ui.settings.codingAgents.checking') : tr('ui.settings.codingAgents.checkForUpdates')}
          </button>
        </div>
      </div>
      <p className="text-[12.5px] leading-relaxed text-fg-dim">
        {tr('ui.settings.codingAgents.detail')}
        {state && <> {tr('ui.settings.codingAgents.checked', { when: timeAgo(new Date(state.checked_at * 1000).toISOString()) })}</>}
      </p>
      <Group>
        {(state?.clis ?? HARNESS_PROVIDERS.map((id) => ({ key: id, label: PROVIDER_LABELS[id] || id } as CodingCli))).map((cli) => {
          const label = PROVIDER_LABELS[cli.key] || cli.label;
          const note = refused[cli.key];
          return (
            <SettingRow
              key={cli.key}
              label={label}
              detail={!state ? undefined : cli.installed
                ? (
                  <>
                    <CliDetail cli={cli} />
                    {note && (
                      <span className="mt-1 block text-warn-ink">
                        {note.message}{' '}
                        {note.busy && (
                          <button type="button" onClick={() => void start(cli.key, true)} className="text-accent-ink underline-offset-2 hover:underline">
                            {tr('ui.settings.codingAgents.updateAnyway')}
                          </button>
                        )}
                      </span>
                    )}
                  </>
                )
                : <CopyCommand line={HARNESS_INSTALL[cli.key]} name={label} />}
            >
              {state && <CliStatus cli={cli} onUpdate={() => void start(cli.key)} />}
            </SettingRow>
          );
        })}
      </Group>
      {sandbox && <SandboxSection sandbox={sandbox} onUpdated={() => void load()} />}
      <SandboxPlanSignIn sandboxOn={!!sandbox?.enabled} />
    </div>
  );
}

function CliStatus({ cli, onUpdate }: { cli: CodingCli; onUpdate: () => void }) {
  if (!cli.installed) return <StatusPill tone="off">{tr('ui.settings.codingAgents.notInstalled')}</StatusPill>;
  if (updating(cli)) {
    return <StatusPill tone="accent">{cli.job?.status === 'queued' ? tr('ui.settings.codingAgents.waiting') : tr('ui.settings.codingAgents.updating')}</StatusPill>;
  }
  if (cli.update_available && cli.can_update) {
    return (
      <button type="button" onClick={onUpdate} className={primaryButtonClass}
        aria-label={tr('ui.settings.codingAgents.updateNameTo', { name: cli.label, version: cli.latest || '' })}>
        {tr('ui.settings.codingAgents.updateTo', { version: cli.latest || '' })}
      </button>
    );
  }
  if (cli.update_available) return <StatusPill tone="warn">{tr('ui.settings.codingAgents.updateAvailable')}</StatusPill>;
  if (cli.latest) return <StatusPill tone="ok">{tr('ui.settings.codingAgents.upToDate')}</StatusPill>;
  return <StatusPill tone="ok">{tr('ui.settings.codingAgents.installed')}</StatusPill>;
}

/** A shared server doesn't run CLIs: just which ones /system/info found. */
function InstalledOnly({ harnesses, loaded, reload }: { harnesses?: string[]; loaded: boolean; reload: () => void }) {
  return (
    <div className="mb-6 space-y-2">
      <div className="flex items-baseline justify-between gap-3">
        <div className="text-[13.5px] font-medium">{tr('ui.settings.codingAgents.title')}</div>
        <button type="button" onClick={reload} className="text-[12.5px] text-accent-ink underline-offset-2 hover:underline">
          {tr('ui.settings.codingAgents.checkAgain')}
        </button>
      </div>
      <p className="text-[12.5px] leading-relaxed text-fg-dim">{tr('ui.settings.codingAgents.detail')}</p>
      <Group>
        {HARNESS_PROVIDERS.map((id) => {
          const installed = harnesses?.includes(id);
          return (
            <SettingRow
              key={id}
              label={PROVIDER_LABELS[id] || id}
              detail={installed ? undefined : <CopyCommand line={HARNESS_INSTALL[id]} name={PROVIDER_LABELS[id] || id} />}
            >
              {loaded && (installed
                ? <StatusPill tone="ok">{tr('ui.settings.codingAgents.installed')}</StatusPill>
                : <StatusPill tone="off">{tr('ui.settings.codingAgents.notInstalled')}</StatusPill>)}
            </SettingRow>
          );
        })}
      </Group>
    </div>
  );
}
