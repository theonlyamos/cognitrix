import { useCallback, useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { errorMessage } from '@/lib/api';
import { listBrowsers, listDevices, platformLabel, removeBrowserSite, unpairDevice, type PairedDevice } from '@/lib/devices';
import { Group, SettingRow, StatusPill, buttonClass, quietButtonClass } from '@/components/settings/ui';
import { tr, trn } from '@/lib/i18n';
import { PcScreen } from '@/components/PcScreen';
import { cn } from '@/lib/utils';

const PcIcon = () => (
  <svg aria-hidden width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" className="flex-none text-fg-dim">
    <rect x="3" y="4" width="18" height="12" rx="2" /><path d="M8 20h8M12 16v4" />
  </svg>
);

function powersText(d: PairedDevice) {
  const names = [
    d.powers.includes('files') && tr('ui.computers.files'),
    d.powers.includes('commands') && tr('ui.computers.commands'),
    d.powers.includes('apps') && tr('ui.computers.apps'),
  ].filter(Boolean);
  return names.length ? names.join(', ') : tr('ui.computers.nothingAllowed');
}

/** One of the person's own devices lent as a computer: status and shared folders (set on that device). */
function DeviceRow({ device }: { device: PairedDevice }) {
  const [open, setOpen] = useState(false);
  const [watching, setWatching] = useState(false);
  const kind = platformLabel(device.platform);

  return (
    <div className="px-3.5 py-3">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        <PcIcon />
        <div className="min-w-0 flex-1 basis-[180px]">
          <div className="flex flex-wrap items-center gap-2 text-[13.5px] font-medium">
            <span className="truncate">{device.name}</span>
            {device.paused
              ? <StatusPill tone="warn">{tr('ui.computers.paused')}</StatusPill>
              : device.online
                ? <StatusPill tone="ok">{tr('ui.computers.online')}</StatusPill>
                : <StatusPill tone="off">{tr('ui.computers.offline')}</StatusPill>}
          </div>
          <div className="mt-0.5 text-[12px] leading-snug text-fg-dim">
            {[kind, powersText(device), trn(device.folders.length, 'ui.computers.oneFolder', 'ui.computers.nFolders'),
              device.tailnet_node && tr('ui.computers.onYourTailnetAs', { node: device.tailnet_node })].filter(Boolean).join(' · ')}
          </div>
        </div>
        <div className="flex flex-none items-center gap-2">
          {device.powers.includes('apps') && device.online && !device.paused && (
            <button type="button" onClick={() => setWatching(true)} className={quietButtonClass}>{tr('ui.computers.viewScreen')}</button>
          )}
          <button type="button" aria-expanded={open} onClick={() => setOpen((v) => !v)} className={buttonClass}>
            {open ? tr('ui.computers.done') : tr('ui.computers.manage')}
          </button>
        </div>
      </div>
      {watching && (
        <div className="fixed inset-0 z-[70] flex items-center justify-center bg-black/50 p-3 sm:p-6" onClick={(e) => { if (e.target === e.currentTarget) setWatching(false); }}>
          <div role="dialog" aria-modal="true" aria-label={tr('ui.computers.nameSScreen', { name: device.name })} className="flex max-h-full w-full max-w-[1100px] flex-col rounded-2xl border border-line bg-panel p-3 shadow-lg" onKeyDown={(e) => { if (e.key === 'Escape') setWatching(false); }}>
            <div className="mb-2 flex items-center gap-2">
              <span className="flex-1 truncate text-[13.5px] font-medium">{tr('ui.computers.nameSScreen', { name: device.name })}</span>
              <button type="button" autoFocus onClick={() => setWatching(false)} className={buttonClass}>{tr('ui.computers.close')}</button>
            </div>
            <div className="min-h-0 overflow-auto"><PcScreen device={device} every={1500} /></div>
          </div>
        </div>
      )}
      {open && (
        <div className="mt-3 space-y-3 rounded-lg border border-line bg-panel-2/50 p-3">
          <div>
            <div className="mb-1 text-[12px] text-fg-dim">{tr('ui.computers.foldersSharedOnThisPc')}</div>
            {device.folders.length ? (
              <ul className="space-y-1">
                {device.folders.map((f) => (
                  <li key={f.path} className="flex items-center gap-2 text-[12.5px]">
                    <span className="min-w-0 flex-1 break-all font-mono">{f.path}</span>
                    <span className="flex-none text-[11.5px] text-fg-dim">{f.writable ? tr('ui.computers.readWrite') : tr('ui.computers.readOnly')}</span>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="text-[12.5px] text-fg-dim">{tr('ui.computers.noFoldersYet')}</p>
            )}
            <p className="mt-1.5 text-[11.5px] leading-snug text-fg-dim">
              {tr('ui.computers.groupDeviceNote')}
            </p>
          </div>
        </div>
      )}
    </div>
  );
}

const BrowserIcon = () => (
  <svg aria-hidden width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" className="flex-none text-fg-dim">
    <circle cx="12" cy="12" r="9" /><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18" />
  </svg>
);

/** One linked browser: status, what it shares, and unlink. */
function BrowserRow({ device, onRemove, onChange }: { device: PairedDevice; onRemove: () => void; onChange: (next: PairedDevice) => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [confirm, setConfirm] = useState(false);
  const acts = device.powers.includes('act');
  const sites = device.sites || [];
  const ready = device.online && !device.paused;

  const removeSite = async (host: string) => {
    setError('');
    try {
      onChange(await removeBrowserSite(device.id, host));
    } catch (err) {
      setError(errorMessage(err, tr('ui.browsers.couldNotRemoveSite')));
    }
  };

  const unlink = async () => {
    setBusy(true);
    setError('');
    try {
      await unpairDevice(device.id);
      onRemove();
    } catch (err) {
      setError(errorMessage(err, tr('ui.browsers.couldNotUnlink')));
      setBusy(false);
    }
  };

  return (
    <div className="px-3.5 py-3">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        <BrowserIcon />
        <div className="min-w-0 flex-1 basis-[180px]">
          <div className="flex flex-wrap items-center gap-2 text-[13.5px] font-medium">
            <span className="truncate">{device.name}</span>
            {device.paused
              ? <StatusPill tone="warn">{tr('ui.computers.paused')}</StatusPill>
              : device.online
                ? <StatusPill tone="ok">{tr('ui.computers.online')}</StatusPill>
                : <StatusPill tone="off">{tr('ui.computers.offline')}</StatusPill>}
          </div>
          <div className="mt-0.5 text-[12px] leading-snug text-fg-dim">
            {device.powers.includes('page') ? tr('ui.browsers.sharesPagesYouSend') : tr('ui.browsers.sharesNothing')}
            {' · '}
            {acts ? tr('ui.browsers.agentsActOnSitesYouAllow') : tr('ui.browsers.agentsCannotActThere')}
          </div>
        </div>
        <div className="flex flex-none items-center gap-2">
          {confirm ? (
            <>
              <button type="button" onClick={() => setConfirm(false)} className={quietButtonClass}>{tr('ui.computers.cancel')}</button>
              <button type="button" onClick={() => void unlink()} disabled={busy} className={cn(buttonClass, 'border-danger/40 text-danger-ink')}>{tr('ui.browsers.unlink')}</button>
            </>
          ) : (
            <button type="button" onClick={() => setConfirm(true)} className={buttonClass}>{tr('ui.browsers.unlink')}</button>
          )}
        </div>
      </div>
      {acts && device.any_site && (
        <p className="mt-2.5 pl-[30px] text-[12px] leading-snug text-fg-dim">{tr('ui.browsers.anySite')}</p>
      )}
      {acts && sites.length > 0 && (
        <div className="mt-2.5 pl-[30px]">
          <div className="text-[12px] font-medium text-fg-dim">{tr('ui.browsers.alwaysAllowedSites')}</div>
          {sites.length > 0 ? (
            <ul className="mt-1.5 flex flex-wrap gap-1.5">
              {sites.map((host) => (
                <li key={host} className="flex items-center gap-1 rounded-full border border-line bg-panel-2 py-0.5 pl-2.5 pr-1 text-[12.5px]">
                  <span className="max-w-[16rem] truncate">{host}</span>
                  <button
                    type="button"
                    disabled={!ready}
                    onClick={() => void removeSite(host)}
                    title={ready ? tr('ui.browsers.removeHost', { host }) : tr('ui.browsers.browserHasToBeOnline')}
                    aria-label={tr('ui.browsers.removeHost', { host })}
                    className="grid h-6 w-6 place-items-center rounded-full text-fg-dim hover:bg-panel hover:text-fg disabled:opacity-40"
                  >
                    <svg aria-hidden width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round"><path d="M6 6l12 12M18 6L6 18" /></svg>
                  </button>
                </li>
              ))}
            </ul>
          ) : (
            <p className="mt-1 text-[12px] leading-snug text-fg-dim">{tr('ui.browsers.noSitesYet')}</p>
          )}
        </div>
      )}
      {confirm && <p className="mt-2 text-[12.5px]">{tr('ui.browsers.unlinkNameItIsSignedOut', { name: device.name })}</p>}
      {error && <p role="alert" className="mt-2 text-[12.5px] text-danger-ink">{error}</p>}
    </div>
  );
}

/** Settings › Computers: the browsers linked with the Cognitrix extension. */
function Browsers() {
  const [browsers, setBrowsers] = useState<PairedDevice[] | null>(null);
  useEffect(() => {
    const load = () => { listBrowsers().then(setBrowsers).catch(() => {}); };
    load();
    const t = setInterval(load, 15000);
    return () => clearInterval(t);
  }, []);

  return (
    <>
      <h3 className="mb-2 mt-7 font-mono text-[11px] font-medium uppercase tracking-[0.08em] text-fg-dim">{tr('ui.browsers.yourBrowsers')}</h3>
      {browsers && browsers.length > 0 ? (
        <Group>
          {browsers.map((b) => (
            <BrowserRow
              key={b.id}
              device={b}
              onRemove={() => setBrowsers((all) => (all || []).filter((x) => x.id !== b.id))}
              onChange={(next) => setBrowsers((all) => (all || []).map((x) => (x.id === next.id ? next : x)))}
            />
          ))}
        </Group>
      ) : (
        <div className="rounded-[12px] border border-dashed border-line px-4 py-5 text-center">
          <p className="text-[13.5px] font-medium">{tr('ui.browsers.noBrowsersLinkedYet')}</p>
          <p className="mx-auto mt-1 max-w-[440px] text-[12.5px] leading-snug text-fg-dim">{tr('ui.browsers.installTheExtension')}</p>
        </div>
      )}
      <p className="mt-2 text-[11.5px] leading-snug text-fg-dim">{tr('ui.browsers.aLinkedBrowserOnlySends')}</p>
    </>
  );
}

/** Settings › Computers: the sandbox, the person's own devices lent as computers, and linked browsers. */
export function ComputersSettings({ sandboxHref = '/settings/access#computer-sandbox' }: { sandboxHref?: string }) {
  const [devices, setDevices] = useState<PairedDevice[] | null>(null);
  const [error, setError] = useState('');

  const load = useCallback(() => {
    listDevices().then(setDevices).catch((err) => setError(errorMessage(err, tr('ui.computers.couldNotLoadYourPcs'))));
  }, []);
  useEffect(() => {
    load();
    const t = setInterval(load, 15000);
    return () => clearInterval(t);
  }, [load]);

  return (
    <>
      <Group>
        <SettingRow
          label={tr('ui.computers.sandboxComputer')}
          detail={tr('ui.computers.agentsUseTheirSandboxComputer')}
        >
          <Link to={sandboxHref} className={quietButtonClass}>{tr('ui.computers.sandboxSettings')}</Link>
        </SettingRow>
      </Group>

      <div className="mb-2 mt-7 flex items-center justify-between gap-3">
        <h3 className="font-mono text-[11px] font-medium uppercase tracking-[0.08em] text-fg-dim">{tr('ui.computers.yourPcs')}</h3>
        <Link to="/settings/devices" className={buttonClass}>{tr('ui.computers.addADevice')}</Link>
      </div>
      {error && !devices && <p role="alert" className="text-[13px] text-danger-ink">{error}</p>}
      {!devices && !error && <p role="status" className="text-[13px] text-fg-dim">{tr('ui.computers.loading')}</p>}
      {devices && devices.length === 0 && (
        <div className="rounded-[12px] border border-dashed border-line px-4 py-6 text-center">
          <p className="text-[13.5px] font-medium">{tr('ui.computers.noComputersYet')}</p>
          <p className="mx-auto mt-1 max-w-[440px] text-[12.5px] leading-snug text-fg-dim">{tr('ui.computers.lendADeviceHint')}</p>
        </div>
      )}
      {devices && devices.length > 0 && (
        <Group>
          {devices.map((d) => (
            <DeviceRow key={d.id} device={d} />
          ))}
        </Group>
      )}
      <Browsers />
    </>
  );
}
