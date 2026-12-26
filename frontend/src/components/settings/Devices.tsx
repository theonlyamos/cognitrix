import { useCallback, useEffect, useRef, useState } from 'react';
import { errorMessage } from '@/lib/api';
import { devicesApi, type DevicesStatus, type FoundDevice, type JoinState, type LentComputer, type PairCode, type SyncDevice } from '@/lib/syncDevices';
import { Switch } from '@/components/connections/parts';
import {
  Group, Segmented, SettingRow, StatusPill, SubHeading, buttonClass, primaryButtonClass, quietButtonClass,
} from '@/components/settings/ui';
import { tr, trn } from '@/lib/i18n';

const inputClass = 'h-10 w-full rounded-lg border border-line bg-panel-2 px-3 text-[13px] outline-none focus:border-accent md:h-9';

function ago(seconds: number | null): string {
  if (!seconds) return tr('ui.settings.devices.never');
  const s = Math.max(0, Math.round(Date.now() / 1000 - seconds));
  if (s < 60) return tr('ui.settings.devices.justNow');
  if (s < 3600) return tr('ui.settings.devices.minutesAgo', { n: Math.round(s / 60) });
  if (s < 86400) return tr('ui.settings.devices.hoursAgo', { n: Math.round(s / 3600) });
  return new Date(seconds * 1000).toLocaleDateString();
}

/** One device in the group: status, last sync and Remove. */
function DeviceRow({ device, canManage, onRemove }: { device: SyncDevice; canManage: boolean; onRemove: () => Promise<void> }) {
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const detail = device.this
    ? [tr('ui.settings.devices.thisDevice'), device.platform, device.version].filter(Boolean).join(' · ')
    : [
      device.platform,
      tr('ui.settings.devices.lastSynced', { when: ago(device.synced_at) }),
      device.to_send ? trn(device.to_send, 'ui.settings.devices.changeToSend', 'ui.settings.devices.changesToSend', { n: device.to_send }) : '',
      device.route,
    ].filter(Boolean).join(' · ');
  return (
    <SettingRow
      label={device.name}
      detail={
        <>
          {detail}
          {device.error && !device.online && !device.this && <span className="block text-warn-ink">{device.error}</span>}
        </>
      }
    >
      {!device.this && device.mirror === true && (
        <span className="inline-flex items-center rounded-full border border-line bg-panel-2 px-2 py-0.5 font-mono text-[10.5px] tracking-[0.04em] text-fg-dim">
          {tr('ui.settings.devices.mirrorBadge')}
        </span>
      )}
      {device.this ? (
        <StatusPill tone="accent">{tr('ui.settings.devices.thisDevice')}</StatusPill>
      ) : device.online ? (
        <StatusPill tone="ok">{tr('ui.settings.devices.online')}</StatusPill>
      ) : (
        <StatusPill tone="off">{tr('ui.settings.devices.offline')}</StatusPill>
      )}
      {canManage && !device.this && (confirm ? (
        <>
          <button
            type="button"
            className={buttonClass}
            disabled={busy}
            onClick={async () => { setBusy(true); try { await onRemove(); } finally { setBusy(false); setConfirm(false); } }}
          >
            {tr('ui.settings.devices.removeIt')}
          </button>
          <button type="button" className={quietButtonClass} onClick={() => setConfirm(false)}>{tr('ui.settings.devices.keep')}</button>
        </>
      ) : (
        <button type="button" className={quietButtonClass} onClick={() => setConfirm(true)}>{tr('ui.settings.devices.remove')}</button>
      ))}
    </SettingRow>
  );
}

/** "Show a pairing code" on the device that is already set up. */
function ShowCode({ status, onChange }: { status: DevicesStatus; onChange: () => void }) {
  const [code, setCode] = useState<PairCode | null>(null);
  const [left, setLeft] = useState(0);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!code) return;
    const until = Date.now() + code.expires_in * 1000;
    const tick = () => {
      const s = Math.max(0, Math.round((until - Date.now()) / 1000));
      setLeft(s);
      if (!s) setCode(null);
    };
    tick();
    const t = window.setInterval(tick, 1000);
    return () => window.clearInterval(t);
  }, [code]);

  const make = async () => {
    setBusy(true);
    setError('');
    try {
      setCode(await devicesApi.makeCode());
      onChange();
    } catch (err) {
      setError(errorMessage(err, tr('ui.settings.devices.couldNotMakeAPairing')));
    } finally {
      setBusy(false);
    }
  };
  const cancel = async () => {
    setCode(null);
    try { await devicesApi.cancelCode(); } catch { /* the code runs out anyway */ }
    onChange();
  };
  const decide = async (id: string, allow: boolean) => {
    setError('');
    try {
      await (allow ? devicesApi.allow(id) : devicesApi.deny(id));
      if (allow) setCode(null);
      onChange();
    } catch (err) {
      setError(errorMessage(err, tr('ui.settings.devices.couldNotAnswerTheRequest')));
    }
  };

  return (
    <div className="space-y-3 px-3.5 py-3">
      {!code ? (
        <div className="flex flex-wrap items-center gap-3">
          <p className="min-w-0 flex-1 basis-[220px] text-[12.5px] leading-snug text-fg-dim">
            {tr('ui.settings.devices.onTheNewDeviceOpen')}
          </p>
          <button type="button" className={primaryButtonClass} disabled={busy} onClick={make}>{tr('ui.settings.devices.showAPairingCode')}</button>
        </div>
      ) : (
        <div className="space-y-2">
          <div className="flex flex-wrap items-baseline gap-3">
            <span className="font-mono text-[26px] font-semibold tracking-[0.18em]" aria-label={tr('ui.settings.devices.pairingCode')}>{code.code}</span>
            <span className="text-[12px] text-fg-dim">{tr('ui.settings.devices.worksFor', { time: `${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')}` })}</span>
            <button type="button" className={quietButtonClass} onClick={cancel}>{tr('ui.settings.devices.cancel')}</button>
          </div>
          <p className="text-[12.5px] leading-snug text-fg-dim">
            {tr('ui.settings.devices.addressToTypeOnThe')}
          </p>
          <ul className="flex flex-wrap gap-1.5">
            {code.addresses.map((a) => (
              <li key={a} className="rounded-md border border-line bg-panel-2 px-2 py-0.5 font-mono text-[12px]">{a}</li>
            ))}
          </ul>
        </div>
      )}
      {status.requests.map((r) => (
        <div key={r.id} className="rounded-lg border border-accent/40 bg-panel-2 p-3">
          <div className="text-[13.5px] font-medium">{tr('ui.settings.devices.nameWantsToJoin', { name: r.name })}</div>
          <div className="mt-0.5 text-[12px] text-fg-dim">{[r.platform, r.version, r.address].filter(Boolean).join(' · ')}</div>
          <div className="mt-2 flex flex-wrap items-center gap-3">
            <span className="text-[12.5px]">{tr('ui.settings.devices.checkNumber')}</span>
            <span className="font-mono text-[20px] font-semibold tracking-[0.2em]">{r.check}</span>
          </div>
          <p className="mt-1 text-[12px] text-fg-dim">
            {tr('ui.settings.devices.allowItOnlyIfName', { name: r.name })}
          </p>
          <div className="mt-2 flex gap-2">
            <button type="button" className={primaryButtonClass} onClick={() => decide(r.id, true)}>{tr('ui.settings.devices.allow')}</button>
            <button type="button" className={buttonClass} onClick={() => decide(r.id, false)}>{tr('ui.settings.devices.deny')}</button>
          </div>
        </div>
      ))}
      {error && <p className="text-[12px] text-danger">{error}</p>}
    </div>
  );
}

/** "Join a device" on the new device. */
function JoinDevice({ join, onChange }: { join: JoinState; onChange: () => void }) {
  const [address, setAddress] = useState('');
  const [code, setCode] = useState('');
  const [mode, setMode] = useState<'merge' | 'fresh'>('merge');
  const [found, setFound] = useState<FoundDevice[] | null>(null);
  const [finding, setFinding] = useState(false);
  const [error, setError] = useState('');
  const finishing = join.state === 'finalizing';
  const busy = join.state === 'connecting' || join.state === 'waiting' || finishing;

  const find = async () => {
    setFinding(true);
    setError('');
    try {
      const list = await devicesApi.find();
      setFound(list);
      const pairing = list.find((d) => d.pairing);
      if (pairing && !address) setAddress(pairing.address);
    } catch (err) {
      setError(errorMessage(err, tr('ui.settings.devices.couldNotLookForDevices')));
    } finally {
      setFinding(false);
    }
  };
  const start = async () => {
    setError('');
    try {
      await devicesApi.join({ address: address.trim(), code: code.trim(), fresh: mode === 'fresh' });
      onChange();
    } catch (err) {
      setError(errorMessage(err, tr('ui.settings.devices.couldNotStartJoining')));
    }
  };
  const cancel = async () => {
    try { await devicesApi.cancelJoin(); } catch { /* nothing to cancel */ }
    onChange();
  };

  return (
    <div className="space-y-3 px-3.5 py-3">
      <p className="text-[12.5px] leading-snug text-fg-dim">
        {tr('ui.settings.devices.onADeviceThatIs')}
      </p>
      <div className="flex flex-wrap items-center gap-2">
        <button type="button" className={buttonClass} disabled={finding || busy} onClick={find}>
          {finding ? tr('ui.settings.devices.looking') : tr('ui.settings.devices.findNearbyDevices')}
        </button>
        {found && !found.length && <span className="text-[12px] text-fg-dim">{tr('ui.settings.devices.noneFoundTypeTheAddress')}</span>}
        {found?.map((d) => (
          <button
            key={`${d.device}-${d.address}`}
            type="button"
            className={buttonClass}
            disabled={busy}
            onClick={() => setAddress(d.address)}
            title={d.address}
          >
            {d.name} · {d.via === 'tailscale' ? tr('ui.settings.devices.tailscale') : tr('ui.settings.devices.thisNetwork')}{d.pairing ? tr('ui.settings.devices.showingACode') : ''}
          </button>
        ))}
      </div>
      <div className="grid gap-2 sm:grid-cols-[2fr_1fr]">
        <label className="block text-[12px] text-fg-dim">
          {tr('ui.settings.devices.address')}
          <input className={inputClass} value={address} disabled={busy} onChange={(e) => setAddress(e.target.value)} placeholder={tr('ui.settings.devices.n192168120Or')} />
        </label>
        <label className="block text-[12px] text-fg-dim">
          {tr('ui.settings.devices.pairingCode')}
          <input className={`${inputClass} font-mono tracking-[0.12em]`} value={code} disabled={busy} onChange={(e) => setCode(e.target.value)} autoComplete="off" />
        </label>
      </div>
      <div className="flex flex-wrap items-center gap-3">
        {busy ? (
          // What was asked for is what happens: shown as sent, and changed only by canceling.
          <span className="text-[12.5px] text-fg-dim">
            {join.fresh ? tr('ui.settings.devices.startFreshFromTheGroup') : tr('ui.settings.devices.keepAndMergeWhatIs')}
          </span>
        ) : (
          <Segmented
            label={tr('ui.settings.devices.whatToDoWithWhat')}
            value={mode}
            onChange={setMode}
            options={[
              { value: 'merge', label: tr('ui.settings.devices.keepAndMergeWhatIs') },
              { value: 'fresh', label: tr('ui.settings.devices.startFreshFromTheGroup') },
            ]}
          />
        )}
        {finishing ? null : busy ? (
          <button type="button" className={buttonClass} onClick={cancel}>{tr('ui.settings.devices.cancel')}</button>
        ) : (
          <button type="button" className={primaryButtonClass} disabled={!address.trim() || !code.trim()} onClick={start}>{tr('ui.settings.devices.join')}</button>
        )}
      </div>
      {(busy ? join.fresh : mode === 'fresh') && (
        <p className="text-[12px] text-warn-ink">{tr('ui.settings.devices.freshDeletes')}</p>
      )}
      {join.state === 'connecting' && <p className="text-[12.5px] text-fg-dim">{tr('ui.settings.devices.reachingAddress', { address: join.address })}</p>}
      {finishing && <p className="text-[12.5px] text-fg-dim">{join.waiting_for_runs
        ? tr('ui.settings.devices.waitingForTaskRuns') : tr('ui.settings.devices.finishingJoin')}</p>}
      {join.state === 'waiting' && (
        <div className="rounded-lg border border-accent/40 bg-panel-2 p-3">
          <div className="flex flex-wrap items-center gap-3">
            <span className="text-[12.5px]">{tr('ui.settings.devices.checkNumber')}</span>
            <span className="font-mono text-[20px] font-semibold tracking-[0.2em]">{join.check}</span>
          </div>
          <p className="mt-1 text-[12px] text-fg-dim">{tr('ui.settings.devices.makeSureNameShowsCheck', { name: join.name, check: join.check })}</p>
        </div>
      )}
      {(join.state === 'denied' || join.state === 'failed') && (
        <p className="text-[12px] text-danger">{join.message || tr('ui.settings.devices.joiningDidNotWork')}</p>
      )}
      {error && <p className="text-[12px] text-danger">{error}</p>}
    </div>
  );
}

const DEFAULT_MIRROR_BUDGET_MB = 10240;
const MIN_MIRROR_BUDGET_MB = 256;
const MAX_MIRROR_BUDGET_MB = 1048576;

function mbToGbInput(mb?: number): string {
  return String(Number(((mb ?? DEFAULT_MIRROR_BUDGET_MB) / 1024).toFixed(4)));
}

/** This device: its name, reachable address, and always-on mirror settings. */
function ThisDevice({ status, onChange }: { status: DevicesStatus; onChange: () => void }) {
  const [name, setName] = useState(status.this.name);
  const [publicAddress, setPublicAddress] = useState(status.this.public_address);
  const [mirror, setMirror] = useState(Boolean(status.this.mirror));
  const [budgetGb, setBudgetGb] = useState(() => mbToGbInput(status.this.mirror_budget_mb));
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    setMirror(Boolean(status.this.mirror));
  }, [status.this.mirror]);

  useEffect(() => {
    setBudgetGb(mbToGbInput(status.this.mirror_budget_mb));
  }, [status.this.mirror_budget_mb]);

  const canConfigureMirror = status.grouped && status.mine;
  const parsedGb = Number(budgetGb);
  const budgetMb = Number.isFinite(parsedGb) ? Math.round(parsedGb * 1024) : Number.NaN;
  const savedBudgetMb = status.this.mirror_budget_mb ?? DEFAULT_MIRROR_BUDGET_MB;
  const budgetDirty = canConfigureMirror && mirror && budgetMb !== savedBudgetMb;
  const dirty = name.trim() !== status.this.name || publicAddress.trim() !== status.this.public_address || budgetDirty;

  const toggleMirror = async (on: boolean) => {
    setMirror(on);
    setBusy(true);
    setError('');
    try {
      await devicesApi.updateThis({ mirror: on });
      onChange();
    } catch (err) {
      setMirror(!on);
      setError(errorMessage(err, tr('ui.settings.devices.couldNotSave')));
    } finally {
      setBusy(false);
    }
  };

  const save = async () => {
    if (budgetDirty && (!Number.isFinite(budgetMb) || budgetMb < MIN_MIRROR_BUDGET_MB || budgetMb > MAX_MIRROR_BUDGET_MB)) {
      setError(tr('ui.settings.devices.mirrorBudgetInvalid'));
      return;
    }
    setBusy(true);
    setError('');
    try {
      await devicesApi.updateThis({
        name: name.trim(),
        public_address: publicAddress.trim(),
        ...(budgetDirty ? { mirror_budget_mb: budgetMb } : {}),
      });
      onChange();
    } catch (err) {
      setError(errorMessage(err, tr('ui.settings.devices.couldNotSave')));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-3 px-3.5 py-3">
      <div className="grid gap-2 sm:grid-cols-2">
        <label className="block text-[12px] text-fg-dim">
          {tr('ui.settings.devices.name')}
          <input className={inputClass} value={name} onChange={(e) => setName(e.target.value)} maxLength={60} />
        </label>
        <label className="block text-[12px] text-fg-dim">
          {tr('ui.settings.devices.otherAddressOptional')}
          <input className={inputClass} value={publicAddress} onChange={(e) => setPublicAddress(e.target.value)} placeholder="vm.example.com:48215" />
        </label>
      </div>
      <p className="text-[12px] text-fg-dim">
        {tr('ui.settings.devices.reachableAtValueAddAnother', { value: status.this.addresses.length ? status.this.addresses.join(', ') : tr('ui.settings.devices.noAddressYet') })}
      </p>
      {canConfigureMirror && (
        <div className="border-t border-line pt-3">
          <div className="flex flex-wrap items-start gap-x-3 gap-y-2">
            <div className="min-w-0 flex-1 basis-[200px]">
              <div className="text-[13px] font-medium">{tr('ui.settings.devices.mirrorLabel')}</div>
              <p className="mt-0.5 text-[12px] leading-snug text-fg-dim">
                {tr('ui.settings.devices.mirrorExplain')}
              </p>
            </div>
            <Switch
              label={tr('ui.settings.devices.mirrorLabel')}
              checked={mirror}
              disabled={busy}
              onChange={(on) => { void toggleMirror(on); }}
            />
          </div>
          {mirror && (
            <div className="mt-2.5 max-w-xs space-y-1">
              <label className="block text-[12px] text-fg-dim">
                {tr('ui.settings.devices.mirrorBudgetGb')}
                <input
                  type="number"
                  min="0.25"
                  max="1024"
                  step="any"
                  className={inputClass}
                  value={budgetGb}
                  disabled={busy}
                  onChange={(e) => setBudgetGb(e.target.value)}
                />
              </label>
              <p className="text-[11.5px] text-fg-dim">{tr('ui.settings.devices.mirrorBudgetHint')}</p>
            </div>
          )}
        </div>
      )}
      <div className="flex items-center gap-2">
        <button type="button" className={buttonClass} disabled={!dirty || busy || !name.trim()} onClick={save}>{tr('ui.settings.devices.save')}</button>
        {error && <span className="text-[12px] text-danger">{error}</span>}
      </div>
    </div>
  );
}

const LENT_POWERS = ['files', 'commands', 'apps', 'record'] as const;

/** Use this device as a computer from the group's other devices: folders and switches, kept here. */
function LendComputer() {
  const [lent, setLent] = useState<LentComputer | null>(null);
  const [path, setPath] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let live = true;
    devicesApi.computer().then((c) => { if (live) setLent(c); })
      .catch((err) => { if (live) setError(errorMessage(err, tr('ui.settings.devices.lend.couldNotLoad'))); });
    return () => { live = false; };
  }, []);
  // While apps are lent (recording needs them), show when an agent's video is being made:
  // by this device's switch, or allowed by the person in a chat.
  const recordAllowed = !!lent?.powers.includes('record');
  const appsLent = !!lent?.powers.includes('apps');
  useEffect(() => {
    if (!appsLent) return undefined;
    const timer = setInterval(() => {
      devicesApi.computer().then((c) => setLent((prev) => (prev ? { ...prev, recording: c.recording } : c))).catch(() => {});
    }, 5000);
    return () => clearInterval(timer);
  }, [appsLent]);

  const save = async (change: Partial<LentComputer>) => {
    setBusy(true);
    setError('');
    try {
      setLent(await devicesApi.setComputer(change));
      return true;
    } catch (err) {
      setError(errorMessage(err, tr('ui.settings.devices.couldNotSave')));
      return false;
    } finally {
      setBusy(false);
    }
  };

  if (!lent) return error ? <p className="px-3.5 py-3 text-[12px] text-danger">{error}</p> : null;
  const addFolder = async () => {
    if (!path.trim()) return;
    if (await save({ folders: [...lent.folders, { path: path.trim(), writable: true }] })) setPath('');
  };
  const label = (power: typeof LENT_POWERS[number]) => ({
    files: tr('ui.settings.devices.lend.powerFiles'),
    commands: tr('ui.settings.devices.lend.powerCommands'),
    apps: tr('ui.settings.devices.lend.powerApps'),
    record: tr('ui.settings.devices.lend.powerRecord'),
  })[power];
  return (
    <div className="space-y-3 px-3.5 py-3">
      <p className="text-[12px] text-fg-dim">{tr('ui.settings.devices.lend.explain')}</p>
      <ul className="space-y-1.5">
        {lent.folders.map((f, i) => (
          <li key={f.path} className="flex items-center gap-2 text-[12.5px]">
            <span className="min-w-0 flex-1 truncate font-mono" title={f.path}>{f.path}</span>
            <label className="flex items-center gap-1.5 text-[12px] text-fg-dim">
              <input type="checkbox" checked={f.writable} disabled={busy}
                onChange={(e) => save({ folders: lent.folders.map((g, j) => (j === i ? { ...g, writable: e.target.checked } : g)) })} />
              {tr('ui.settings.devices.lend.canChange')}
            </label>
            <button type="button" className={quietButtonClass} disabled={busy}
              onClick={() => save({ folders: lent.folders.filter((_, j) => j !== i) })}>{tr('ui.settings.devices.lend.stopSharing')}</button>
          </li>
        ))}
      </ul>
      <div className="flex gap-2">
        <input className={inputClass} value={path} onChange={(e) => setPath(e.target.value)}
          placeholder={tr('ui.settings.devices.lend.folderPlaceholder')} aria-label={tr('ui.settings.devices.lend.folderOnThisDevice')}
          onKeyDown={(e) => { if (e.key === 'Enter') void addFolder(); }} />
        <button type="button" className={buttonClass} disabled={busy || !path.trim()} onClick={addFolder}>{tr('ui.settings.devices.lend.share')}</button>
      </div>
      <div className="flex flex-wrap gap-x-5 gap-y-2">
        {LENT_POWERS.map((p) => (
          <label key={p} className="flex items-center gap-2 text-[12.5px]">
            <Switch label={label(p)} checked={lent.powers.includes(p)} disabled={busy || !lent.folders.length}
              onChange={(on) => save({ powers: on ? [...lent.powers, p] : lent.powers.filter((x) => x !== p) })} />
            {label(p)}
          </label>
        ))}
        <label className="flex items-center gap-2 text-[12.5px]">
          <Switch label={tr('ui.settings.devices.lend.paused')} checked={lent.paused} disabled={busy}
            onChange={(on) => save({ paused: on })} />
          {tr('ui.settings.devices.lend.paused')}
        </label>
      </div>
      {recordAllowed && <p className="text-[12px] text-fg-dim">{tr('ui.settings.devices.lend.recordHint')}</p>}
      {lent.recording && (
        <div role="status" className="flex items-center gap-2 text-[12.5px]">
          <span aria-hidden className="h-2 w-2 flex-none rounded-full bg-danger motion-safe:animate-pulse" />
          <span className="flex-1">{tr('ui.settings.devices.lend.recordingNow')}</span>
          <button type="button" className={quietButtonClass} disabled={busy}
            onClick={() => save({ stop_recording: true })}>{tr('ui.settings.devices.lend.stopRecording')}</button>
        </div>
      )}
      {error && <p className="text-[12px] text-danger">{error}</p>}
    </div>
  );
}

/** Settings › Devices: the person's own devices, which share and sync everything. */
export function DevicesSettings() {
  const [status, setStatus] = useState<DevicesStatus | null>(null);
  const [error, setError] = useState('');
  const [confirmLeave, setConfirmLeave] = useState(false);
  const [untold, setUntold] = useState<string[]>([]);
  const [syncing, setSyncing] = useState(false);
  const alive = useRef(true);

  const load = useCallback(async () => {
    try {
      const s = await devicesApi.status();
      if (alive.current) { setStatus(s); setError(''); }
    } catch (err) {
      if (alive.current) setError(errorMessage(err, tr('ui.settings.devices.couldNotLoadYourDevices')));
    }
  }, []);

  const quick = !!status && (status.code_open || status.requests.length > 0
    || status.join.state === 'connecting' || status.join.state === 'waiting' || status.join.state === 'finalizing');
  useEffect(() => {
    alive.current = true;
    void load();
    const t = window.setInterval(() => { void load(); }, quick ? 2000 : 10000);
    return () => { alive.current = false; window.clearInterval(t); };
  }, [load, quick]);

  if (!status) {
    return error ? <p className="text-[12.5px] text-danger">{error}</p> : <p className="text-[12.5px] text-fg-dim">{tr('ui.settings.devices.loading')}</p>;
  }
  if (status.unavailable) {
    return <p className="text-[12.5px] text-fg-dim">{status.unavailable}</p>;
  }

  const others = status.devices.filter((d) => !d.this && !d.removed_at);
  const listed = status.devices.filter((d) => !d.removed_at);

  const syncNow = async () => {
    setSyncing(true);
    try { await devicesApi.syncNow(); await load(); } finally { setSyncing(false); }
  };
  const leave = async () => {
    try {
      const { untold: missed, ...next } = await devicesApi.leave();
      setStatus(next);
      setUntold(missed ?? []);
    } catch (err) { setError(errorMessage(err, tr('ui.settings.devices.couldNotLeaveTheGroup'))); }
    setConfirmLeave(false);
  };
  const remove = async (id: string) => {
    try { setStatus(await devicesApi.remove(id)); } catch (err) { setError(errorMessage(err, tr('ui.settings.devices.couldNotRemoveTheDevice'))); }
  };

  return (
    <div>
      {status.listen_error && (
        <p className="mb-3 rounded-lg border border-warn/40 px-3 py-2 text-[12.5px] text-warn-ink">
          {tr('ui.settings.devices.otherDevicesCanTReach', { listen_error: status.listen_error })}
        </p>
      )}
      {status.removed && (
        <p className="mb-3 rounded-lg border border-warn/40 px-3 py-2 text-[12.5px] text-warn-ink">
          {tr('ui.settings.devices.thisDeviceWasRemovedFrom')}
        </p>
      )}

      <SubHeading>{tr('ui.settings.devices.thisDevice_67af')}</SubHeading>
      <Group><ThisDevice status={status} onChange={load} /></Group>

      {status.grouped && (
        <>
          <SubHeading>{tr('ui.settings.devices.yourDevices')}</SubHeading>
          {!status.mine ? (
            <p className="text-[12.5px] text-fg-dim">{tr('ui.settings.devices.anotherPersonOnThisInstall')}</p>
          ) : (
            <Group>
              {listed.map((d) => (
                <DeviceRow key={d.id} device={d} canManage={status.mine} onRemove={() => remove(d.id)} />
              ))}
              <div className="flex flex-wrap items-center gap-2 px-3.5 py-3">
                <span className="min-w-0 flex-1 text-[12px] text-fg-dim">
                  {others.length
                    ? tr('ui.settings.devices.changesSyncByThemselvesWhenever')
                    : tr('ui.settings.devices.noOtherDevicesYetShow')}
                  {status.to_collect ? ` ${trn(status.to_collect, 'ui.settings.devices.changeToSave', 'ui.settings.devices.changesToSave', { n: status.to_collect })}` : ''}
                </span>
                {others.length > 0 && (
                  <button type="button" className={buttonClass} disabled={syncing} onClick={syncNow}>
                    {syncing ? tr('ui.settings.devices.syncing') : tr('ui.settings.devices.syncNow')}
                  </button>
                )}
              </div>
            </Group>
          )}
        </>
      )}

      {status.grouped && status.mine && others.length > 0 && (
        <>
          <SubHeading>{tr('ui.settings.devices.lend.title')}</SubHeading>
          <Group><LendComputer /></Group>
        </>
      )}

      {status.mine && !status.join.waiting_for_runs && (
        <>
          <SubHeading>{tr('ui.settings.devices.addADevice')}</SubHeading>
          <Group><ShowCode status={status} onChange={load} /></Group>
        </>
      )}

      {(!status.grouped || others.length === 0) && (
        <>
          <SubHeading>{tr('ui.settings.devices.joinADevice')}</SubHeading>
          <Group><JoinDevice join={status.join} onChange={load} /></Group>
        </>
      )}

      {untold.length > 0 && (
        <p className="mt-3 rounded-lg border border-warn/40 px-3 py-2 text-[12.5px] text-warn-ink">
          {tr('ui.settings.devices.untoldDevices', { names: untold.join(', ') })}
        </p>
      )}

      {status.grouped && status.mine && !status.join.waiting_for_runs && (
        <>
          <SubHeading>{tr('ui.settings.devices.leave')}</SubHeading>
          <Group danger>
            <SettingRow
              label={tr('ui.settings.devices.leaveYourDeviceGroup')}
              detail={tr('ui.settings.devices.thisDeviceKeepsEverythingIt')}
            >
              {confirmLeave ? (
                <>
                  <button type="button" className={buttonClass} onClick={leave}>{tr('ui.settings.devices.leave_7e35')}</button>
                  <button type="button" className={quietButtonClass} onClick={() => setConfirmLeave(false)}>{tr('ui.settings.devices.stay')}</button>
                </>
              ) : (
                <button type="button" className={buttonClass} onClick={() => setConfirmLeave(true)}>{tr('ui.settings.devices.leaveGroup')}</button>
              )}
            </SettingRow>
          </Group>
        </>
      )}
      {error && <p className="mt-3 text-[12px] text-danger">{error}</p>}
    </div>
  );
}
