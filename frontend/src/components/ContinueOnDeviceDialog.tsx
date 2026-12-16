import { useEffect, useId, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import ServerFolderBrowser from '@/components/ServerFolderBrowser';
import { errorMessage } from '@/lib/api';
import { sizeLabel } from '@/lib/artifactPages';
import { platformLabel } from '@/lib/devices';
import { deviceFolderSource } from '@/lib/folders';
import { tr } from '@/lib/i18n';
import {
  devicesApi,
  type HandoffDeviceOption,
  type HandoffInspectResult,
  type HandoffTransfer,
  type SyncDevice,
} from '@/lib/syncDevices';
import { cn } from '@/lib/utils';

interface Props {
  sessionId: string;
  devices: SyncDevice[];
  onClose: () => void;
  onTransferred?: (result: HandoffTransfer) => void;
}

function deviceCallable(d: { online: boolean; supports_calls?: boolean | null }): 'online' | 'offline' | 'updateRequired' {
  if (!d.online) return 'offline';
  if (d.supports_calls === false) return 'updateRequired';
  return 'online';
}

export default function ContinueOnDeviceDialog({ sessionId, devices, onClose, onTransferred }: Props) {
  const titleId = useId();
  const descId = useId();
  const sourceSelectId = useId();
  const targetInputId = useId();

  const fallbackDevices = useMemo<HandoffDeviceOption[]>(
    () => devices
      .filter((d) => !d.this && !d.removed_at)
      .map((d) => ({
        id: d.id,
        name: d.name,
        platform: d.platform,
        online: d.online,
        supports_calls: d.supports_calls,
      })),
    [devices],
  );

  const defaultDeviceId = useMemo(
    () => fallbackDevices.find((d) => deviceCallable(d) === 'online')?.id ?? fallbackDevices[0]?.id ?? '',
    [fallbackDevices],
  );

  const [selectedDeviceId, setSelectedDeviceId] = useState<string>(defaultDeviceId);
  const [selectedSourcePath, setSelectedSourcePath] = useState<string>('');
  const [targetPathInput, setTargetPathInput] = useState<string>('');
  const [checkedTargetPath, setCheckedTargetPath] = useState<string>('');
  const [browsing, setBrowsing] = useState(false);
  const [includeSecrets, setIncludeSecrets] = useState(false);
  const [stashOnSender, setStashOnSender] = useState(false);
  const [switchThread, setSwitchThread] = useState(true);

  const [inspecting, setInspecting] = useState(true);
  const [inspectData, setInspectData] = useState<HandoffInspectResult | null>(null);
  const [inspectError, setInspectError] = useState('');

  const [transferring, setTransferring] = useState(false);
  const [transferError, setTransferError] = useState('');
  const [result, setResult] = useState<HandoffTransfer | null>(null);

  const seqRef = useRef(0);
  const targetTouchedRef = useRef(false);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !transferring) onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose, transferring]);

  useEffect(() => {
    if (result) return;
    const seq = ++seqRef.current;
    setInspecting(true);
    setInspectError('');
    setTransferError('');
    const chosen = fallbackDevices.find((d) => d.id === selectedDeviceId);
    const shouldInspectTarget = !!selectedDeviceId && (!chosen || deviceCallable(chosen) === 'online');

    devicesApi.inspectHandoff(sessionId, {
      ...(selectedSourcePath ? { source_path: selectedSourcePath } : {}),
      ...(shouldInspectTarget ? { target_device: selectedDeviceId } : {}),
      ...(shouldInspectTarget && checkedTargetPath ? { target_path: checkedTargetPath } : {}),
      include_secrets: includeSecrets,
    }).then((data) => {
      if (seqRef.current !== seq) return;
      setInspectData(data);
      const discovered = data.target?.target?.path ?? '';
      if (!targetTouchedRef.current && discovered) {
        setTargetPathInput(discovered);
      }
      if (!selectedDeviceId && data.devices.length > 0) {
        const firstOnline = data.devices.find((d) => deviceCallable(d) === 'online') ?? data.devices[0];
        setSelectedDeviceId(firstOnline.id);
      }
    }).catch((err) => {
      if (seqRef.current !== seq) return;
      setInspectError(errorMessage(err, tr('ui.handoff.inspectFailed')));
    }).finally(() => {
      if (seqRef.current === seq) setInspecting(false);
    });
  }, [sessionId, selectedSourcePath, selectedDeviceId, checkedTargetPath, includeSecrets, fallbackDevices, result]);

  const deviceOptions = inspectData?.devices ?? fallbackDevices;
  const selectedDevice = deviceOptions.find((d) => d.id === selectedDeviceId) ?? null;
  const selectedStatus = selectedDevice ? deviceCallable(selectedDevice) : null;
  const source = inspectData?.source ?? null;
  const targetRepo = inspectData?.target?.target ?? null;
  const targetCandidates = inspectData?.target?.candidates ?? [];
  const effectiveTargetPath = (targetPathInput || targetRepo?.path || '').trim();
  const folderSource = useMemo(
    () => (selectedDevice && selectedStatus === 'online' ? deviceFolderSource(selectedDevice.id, selectedDevice.name) : undefined),
    [selectedDevice, selectedStatus],
  );

  const selectDevice = (id: string) => {
    if (id === selectedDeviceId) return;
    targetTouchedRef.current = false;
    setSelectedDeviceId(id);
    setTargetPathInput('');
    setCheckedTargetPath('');
    setBrowsing(false);
    setTransferError('');
  };

  const applyTargetPath = (nextPath: string) => {
    const trimmed = nextPath.trim();
    targetTouchedRef.current = true;
    setTargetPathInput(trimmed);
    setCheckedTargetPath(trimmed);
    setBrowsing(false);
    setTransferError('');
  };

  const excludedSecrets = useMemo(() => source?.excluded_secrets ?? [], [source]);
  const excludedSummary = useMemo(() => {
    if (!excludedSecrets.length) return '';
    const shown = excludedSecrets.slice(0, 4).map((s) => s.path).join(', ');
    if (excludedSecrets.length <= 4) return shown;
    return tr('ui.handoff.excludedSecretsMore', { files: shown, more: excludedSecrets.length - 4 });
  }, [excludedSecrets]);

  const canTransfer = !inspecting
    && !transferring
    && !!source?.ready
    && !!selectedDevice
    && selectedStatus === 'online'
    && !!effectiveTargetPath
    && !!targetRepo?.ready
    && (!targetPathInput.trim() || targetRepo.path === targetPathInput.trim() || checkedTargetPath === targetPathInput.trim());

  const startTransfer = async () => {
    if (!selectedDevice || !effectiveTargetPath) return;
    setTransferring(true);
    setTransferError('');
    try {
      const res = await devicesApi.startHandoff(sessionId, {
        target_device: selectedDevice.id,
        ...(source?.path ? { source_path: source.path } : {}),
        target_path: effectiveTargetPath,
        include_secrets: includeSecrets,
        stash_on_sender: stashOnSender,
        switch_thread: switchThread,
      });
      setResult(res);
      onTransferred?.(res);
    } catch (err) {
      setTransferError(errorMessage(err, tr('ui.handoff.transferFailed')));
    } finally {
      setTransferring(false);
    }
  };

  return createPortal(
    <div
      className="fixed inset-0 z-[80] flex items-center justify-center bg-[rgba(5,6,7,.6)] p-4"
      onMouseDown={(e) => { if (e.target === e.currentTarget && !transferring) onClose(); }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        aria-describedby={descId}
        className="max-h-[90vh] w-[540px] max-w-full overflow-y-auto rounded-2xl border border-line bg-panel p-6 shadow-panel"
      >
        <div className="flex items-start justify-between gap-3">
          <div>
            <h2 id={titleId} className="text-[18px] font-semibold leading-tight text-fg">
              {result
                ? tr('ui.handoff.successTitle', { device: result.target_device_name })
                : tr('ui.handoff.continueOnAnotherMachine')}
            </h2>
            <p id={descId} className="mt-1 text-[13px] text-fg-dim">
              {tr('ui.handoff.subtitle')}
            </p>
          </div>
          <button
            type="button"
            disabled={transferring}
            onClick={onClose}
            aria-label={tr('ui.handoff.close')}
            className="grid h-8 w-8 flex-none place-items-center rounded-lg text-fg-dim hover:bg-panel-2 hover:text-fg disabled:opacity-40"
          >
            <span aria-hidden>×</span>
          </button>
        </div>

        {result ? (
          <div className="mt-4 space-y-3 text-[13px]">
            <div className="rounded-xl border border-ok/40 bg-ok/10 p-3.5 text-fg">
              <p className="font-medium">
                {tr('ui.handoff.successSummary', {
                  branch: result.applied?.branch || '',
                  device: result.target_device_name,
                  commits: result.applied?.commit_count ?? 0,
                  staged: result.applied?.staged_count ?? 0,
                  unstaged: result.applied?.unstaged_count ?? 0,
                  untracked: result.applied?.untracked_count ?? 0,
                })}
              </p>
              <p className="mt-1 font-mono text-[11.5px] text-fg-dim">{result.target_path}</p>
            </div>
            {result.stashed && result.stash_ref && (
              <p className="text-fg-dim">{tr('ui.handoff.stashedNote', { ref: result.stash_ref })}</p>
            )}
            {result.stash_on_sender && !result.stashed && (
              result.stash_note === 'clean' ? (
                <p className="text-fg-dim">{tr('ui.handoff.stashSkippedClean')}</p>
              ) : result.stash_note === 'only_excluded_secrets' ? (
                <p className="text-fg-dim">{tr('ui.handoff.stashSkippedSecretsOnly')}</p>
              ) : (
                <p role="alert" className="rounded-lg border border-warn/40 bg-warn/10 px-3 py-2 text-[12.5px] text-warn-ink">
                  {result.stash_note
                    ? tr('ui.handoff.stashFailedNote', { note: result.stash_note })
                    : tr('ui.handoff.stashFailedFallback')}
                </p>
              )
            )}
            {result.excluded_secrets.length > 0 && (
              <p className="rounded-lg border border-warn/40 bg-warn/10 px-3 py-2 text-[12.5px] text-warn-ink">
                {tr('ui.handoff.successExcluded', { count: result.excluded_secrets.length })}
              </p>
            )}
            {result.thread_switched && (
              <p className="text-fg-dim">{tr('ui.handoff.successSwitched', { device: result.target_device_name })}</p>
            )}
            <div className="flex justify-end pt-2">
              <button
                type="button"
                onClick={onClose}
                className="rounded-lg bg-accent px-4 py-2 text-[13px] font-medium text-accent-foreground hover:brightness-105"
              >
                {tr('ui.handoff.done')}
              </button>
            </div>
          </div>
        ) : (
          <div className="mt-4 space-y-4">
            {/* Source repo summary */}
            {inspectData && inspectData.source_candidates.length > 1 && (
              <div>
                <label htmlFor={sourceSelectId} className="block text-[12px] font-medium text-fg-dim">
                  {tr('ui.handoff.pickSourceRepo')}
                </label>
                <select
                  id={sourceSelectId}
                  value={selectedSourcePath || source?.path || ''}
                  disabled={transferring}
                  onChange={(e) => {
                    targetTouchedRef.current = false;
                    setSelectedSourcePath(e.target.value);
                    setTargetPathInput('');
                    setCheckedTargetPath('');
                  }}
                  className="mt-1 w-full rounded-lg border border-line bg-bg px-2.5 py-2 font-mono text-[12px] text-fg"
                >
                  {inspectData.source_candidates.map((cand) => (
                    <option key={cand} value={cand}>{cand}</option>
                  ))}
                </select>
              </div>
            )}

            {inspecting && !source && (
              <p className="text-[12.5px] text-fg-dim">{tr('ui.handoff.checking')}</p>
            )}

            {!inspecting && !source && !inspectError && (
              <p role="alert" className="rounded-lg border border-warn/40 bg-warn/10 px-3 py-2.5 text-[12.5px] text-warn-ink">
                {tr('ui.handoff.noRepo')}
              </p>
            )}

            {source && (
              <div className="rounded-xl border border-line bg-bg/70 p-3 text-[12.5px]">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-mono text-[12px] font-medium text-fg">
                    {tr('ui.handoff.branch', { branch: source.branch || '—' })}
                  </span>
                  <span className="font-mono text-[11.5px] text-fg-dim">{sizeLabel(source.estimated_bytes)}</span>
                </div>
                <p className="mt-1 truncate font-mono text-[11px] text-fg-dim" title={source.path}>{source.path}</p>
                <div className="mt-2 flex flex-wrap gap-2 text-[11.5px] text-fg-dim">
                  <span className="rounded bg-panel px-2 py-0.5">{tr('ui.handoff.commitsCount', { n: source.commit_count })}</span>
                  <span className="rounded bg-panel px-2 py-0.5">{tr('ui.handoff.stagedCount', { n: source.staged.length })}</span>
                  <span className="rounded bg-panel px-2 py-0.5">{tr('ui.handoff.unstagedCount', { n: source.unstaged.length })}</span>
                  <span className="rounded bg-panel px-2 py-0.5">{tr('ui.handoff.untrackedCount', { n: source.untracked.length })}</span>
                </div>
                {source.blockers.length > 0 && (
                  <ul role="alert" className="mt-2 space-y-1 text-[12px] text-danger-ink">
                    {source.blockers.map((b) => <li key={`${b.code}:${b.message}`}>{b.message}</li>)}
                  </ul>
                )}
              </div>
            )}

            {/* Paired device picker */}
            <div>
              <div className="mb-1.5 text-[12px] font-medium text-fg-dim">{tr('ui.handoff.pickDevice')}</div>
              {deviceOptions.length === 0 ? (
                <p className="text-[12.5px] text-fg-dim">{tr('ui.handoff.noDevices')}</p>
              ) : (
                <div className="space-y-1.5" role="radiogroup" aria-label={tr('ui.handoff.pickDevice')}>
                  {deviceOptions.map((d) => {
                    const status = deviceCallable(d);
                    const checked = d.id === selectedDeviceId;
                    const plat = platformLabel(d.platform);
                    const statusText = status === 'online'
                      ? tr('ui.handoff.online')
                      : status === 'updateRequired'
                        ? tr('ui.handoff.updateRequired')
                        : tr('ui.handoff.offline');
                    return (
                      <button
                        key={d.id}
                        type="button"
                        role="radio"
                        aria-checked={checked}
                        disabled={transferring || status !== 'online'}
                        onClick={() => selectDevice(d.id)}
                        className={cn(
                          'flex w-full items-center justify-between gap-2 rounded-xl border px-3 py-2 text-left text-[13px] transition-colors disabled:cursor-not-allowed disabled:opacity-50',
                          checked ? 'border-accent bg-accent/10 text-fg' : 'border-line bg-bg hover:bg-panel-2 text-fg',
                        )}
                      >
                        <span className="min-w-0 truncate font-medium">{d.name}</span>
                        <span className="flex flex-none items-center gap-1.5 text-[11.5px] text-fg-dim">
                          <span aria-hidden className={cn('h-1.5 w-1.5 rounded-full', status === 'online' ? 'bg-ok' : 'bg-fg-dim')} />
                          {[statusText, plat].filter(Boolean).join(' · ')}
                        </span>
                      </button>
                    );
                  })}
                </div>
              )}
            </div>

            {/* Target checkout folder on selected device */}
            {selectedDevice && selectedStatus === 'online' && (
              <div className="space-y-2">
                <label htmlFor={targetInputId} className="block text-[12px] font-medium text-fg-dim">
                  {tr('ui.handoff.targetFolder', { device: selectedDevice.name })}
                </label>
                <div className="flex gap-1.5">
                  <input
                    id={targetInputId}
                    type="text"
                    value={targetPathInput}
                    disabled={transferring}
                    placeholder={tr('ui.handoff.targetPathPlaceholder', { device: selectedDevice.name })}
                    onChange={(e) => {
                      targetTouchedRef.current = true;
                      setTargetPathInput(e.target.value);
                    }}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter') {
                        e.preventDefault();
                        applyTargetPath(targetPathInput);
                      }
                    }}
                    className="min-w-0 flex-1 rounded-lg border border-line bg-bg px-2.5 py-1.5 font-mono text-[12px] text-fg placeholder:text-fg-dim"
                  />
                  <button
                    type="button"
                    disabled={transferring || !targetPathInput.trim()}
                    onClick={() => applyTargetPath(targetPathInput)}
                    className="rounded-lg border border-line px-2.5 py-1.5 text-[12px] text-fg hover:bg-panel-2 disabled:opacity-50"
                  >
                    {tr('ui.handoff.check')}
                  </button>
                  {folderSource && (
                    <button
                      type="button"
                      disabled={transferring}
                      onClick={() => setBrowsing((v) => !v)}
                      className="rounded-lg border border-line px-2.5 py-1.5 text-[12px] text-fg hover:bg-panel-2 disabled:opacity-50"
                    >
                      {tr('ui.handoff.browse')}
                    </button>
                  )}
                </div>

                {browsing && folderSource && (
                  <ServerFolderBrowser
                    source={folderSource}
                    start={effectiveTargetPath || null}
                    onPick={(picked) => applyTargetPath(picked)}
                    onCancel={() => setBrowsing(false)}
                    className="rounded-xl border border-line bg-bg p-2.5"
                  />
                )}

                {targetCandidates.length > 1 && (
                  <div className="flex flex-wrap gap-1.5">
                    {targetCandidates.map((cand) => (
                      <button
                        key={cand.path}
                        type="button"
                        disabled={transferring}
                        onClick={() => applyTargetPath(cand.path)}
                        className="rounded border border-line bg-bg px-2 py-1 font-mono text-[11px] text-fg-dim hover:bg-panel-2 hover:text-fg"
                      >
                        {cand.path}
                      </button>
                    ))}
                  </div>
                )}

                {!inspecting && targetRepo?.ready && (
                  <p className="text-[12px] text-ok">
                    {tr('ui.handoff.readyOnTarget', { branch: targetRepo.current_branch || 'HEAD' })}
                  </p>
                )}

                {!inspecting && targetRepo && !targetRepo.ready && targetRepo.blockers.length > 0 && (
                  <ul role="alert" className="rounded-lg border border-danger/40 bg-danger/10 px-3 py-2 text-[12px] text-danger-ink">
                    {targetRepo.blockers.map((b) => <li key={`${b.code}:${b.message}`}>{b.message}</li>)}
                  </ul>
                )}

                {!inspecting && !targetRepo && !inspectError && (
                  <p className="text-[12px] text-fg-dim">{tr('ui.handoff.noTargetFound')}</p>
                )}
              </div>
            )}

            {/* Excluded secrets warning & opt-in */}
            {excludedSecrets.length > 0 && (
              <div role="note" className="rounded-lg border border-warn/40 bg-warn/10 px-3 py-2 text-[12px] text-warn-ink">
                {tr('ui.handoff.excludedSecretsHint', { count: excludedSecrets.length, files: excludedSummary })}
              </div>
            )}

            <div className="space-y-2 border-t border-line pt-3 text-[12.5px]">
              <label className="flex items-start gap-2 text-fg">
                <input
                  type="checkbox"
                  checked={includeSecrets}
                  disabled={transferring}
                  onChange={(e) => setIncludeSecrets(e.target.checked)}
                  className="mt-0.5 accent-[var(--accent)]"
                />
                <span>
                  {tr('ui.handoff.includeSecrets')}
                  {includeSecrets && (
                    <span className="mt-0.5 block text-[11.5px] text-warn-ink">
                      {tr('ui.handoff.includeSecretsWarn')}
                    </span>
                  )}
                </span>
              </label>

              <label className="flex items-start gap-2 text-fg">
                <input
                  type="checkbox"
                  checked={stashOnSender}
                  disabled={transferring}
                  onChange={(e) => setStashOnSender(e.target.checked)}
                  className="mt-0.5 accent-[var(--accent)]"
                />
                <span>
                  {tr('ui.handoff.stashOnSender')}
                  <span className="mt-0.5 block text-[11.5px] text-fg-dim">
                    {tr('ui.handoff.senderSafetyNote')}
                  </span>
                </span>
              </label>

              <label className="flex items-start gap-2 text-fg">
                <input
                  type="checkbox"
                  checked={switchThread}
                  disabled={transferring}
                  onChange={(e) => setSwitchThread(e.target.checked)}
                  className="mt-0.5 accent-[var(--accent)]"
                />
                <span>{tr('ui.handoff.switchThread')}</span>
              </label>
            </div>

            {inspectError && (
              <p role="alert" className="rounded-lg border border-danger/40 bg-danger/10 px-3 py-2 text-[12.5px] text-danger-ink">
                {inspectError}
              </p>
            )}

            {transferError && (
              <p role="alert" className="rounded-lg border border-danger/40 bg-danger/10 px-3 py-2 text-[12.5px] text-danger-ink">
                {transferError}
              </p>
            )}

            {transferring && selectedDevice && (
              <p aria-live="polite" className="text-[12.5px] text-fg-dim">
                {tr('ui.handoff.transferring', { device: selectedDevice.name })}
              </p>
            )}

            <div className="flex flex-wrap justify-end gap-2 pt-1">
              <button
                type="button"
                disabled={transferring}
                onClick={onClose}
                className="rounded-lg border border-line px-3.5 py-2 text-[13px] hover:bg-panel-2 disabled:opacity-50"
              >
                {tr('ui.handoff.cancel')}
              </button>
              <button
                type="button"
                disabled={!canTransfer}
                onClick={() => { void startTransfer(); }}
                className="rounded-lg bg-accent px-4 py-2 text-[13px] font-medium text-accent-foreground hover:brightness-105 disabled:cursor-not-allowed disabled:opacity-50"
              >
                {selectedDevice
                  ? tr('ui.handoff.transferTo', { device: selectedDevice.name })
                  : tr('ui.handoff.continueOn')}
              </button>
            </div>
          </div>
        )}
      </div>
    </div>,
    document.body,
  );
}
