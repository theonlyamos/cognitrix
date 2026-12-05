import { useEffect, useRef, useState } from 'react';
import { composerBtn, composerPopover, composerWarn } from '@/components/composerStyles';
import { tr } from '@/lib/i18n';
import type { SyncDevice } from '@/lib/syncDevices';
import { cn } from '@/lib/utils';

const DevicesIcon = ({ size = 15 }: { size?: number }) => (
  <svg aria-hidden width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" className="flex-none">
    <rect x="2" y="5" width="13" height="10" rx="1.5" /><path d="M6 19h5M8.5 15v4" /><rect x="17" y="8" width="5" height="11" rx="1" />
  </svg>
);
const Check = () => (
  <svg aria-hidden width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" className="flex-none text-accent-ink"><path d="M5 12l5 5L20 7" /></svg>
);

interface Props {
  /** The person's device group, this device included. */
  devices: SyncDevice[];
  /** A saved device, null to follow the sender, or undefined while the choice loads. */
  value: string | null | undefined;
  onChange: (deviceId: string | null) => void;
  /** Another device running a turn of this chat right now. */
  runningOn?: string | null;
  onOpen?: () => void;
  disabled?: boolean;
}

function availability(device: SyncDevice) {
  if (device.this) return 'online';
  if (!device.online) return 'offline';
  return device.supports_calls === false ? 'updateRequired' : 'online';
}

/**
 * "Runs on" in the chat box: which of the person's devices runs this chat's
 * turns (cognitrix/devices/turns.py). Shown only once they have another device.
 */
export default function RunsOnChip({ devices, value, onChange, runningOn, onOpen, disabled }: Props) {
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const here = devices.find((d) => d.this);
  const others = devices.filter((d) => !d.this && !d.removed_at);
  const picked = value ? devices.find((d) => d.id === value && !d.removed_at) ?? null : null;
  const choices = picked?.this ? [picked, ...others] : others;
  const running = runningOn ? devices.find((d) => d.id === runningOn) ?? null : null;

  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setOpen(false); };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [open]);

  if (!others.length && !value) return null;
  const selectedStatus = picked ? availability(picked) : null;
  const unavailable = selectedStatus === 'offline' || selectedStatus === 'updateRequired';
  const removed = !!value && !picked;
  let label = value === null ? tr('ui.runsOn.thisDevice') : null;
  if (picked) label = picked.name;
  if (removed) label = tr('ui.runsOn.removedDevice');
  if (selectedStatus === 'updateRequired') label = `${label} · ${tr('ui.runsOn.updateRequired')}`;
  const buttonLabel = label ? tr('ui.runsOn.runsOnLabel', { label }) : tr('ui.runsOn.runsOn');
  const pick = (id: string | null) => {
    setOpen(false);
    onChange(id);
  };
  const item = 'flex min-h-11 w-full items-center gap-2.5 rounded-lg px-2.5 text-left text-[14px] text-fg hover:bg-panel-2 md:min-h-9 md:text-[13px]';
  const sub = 'block text-[12px] text-fg-dim md:text-[11.5px]';
  let title = tr('ui.runsOn.whichDeviceRuns');
  if (picked && selectedStatus) {
    const hints = {
      online: 'ui.runsOn.turnsRunOn',
      offline: 'ui.runsOn.offlineWillFail',
      updateRequired: 'ui.runsOn.updateHint',
    } as const;
    title = tr(hints[selectedStatus], { name: picked.name });
  }
  if (running) title = tr('ui.runsOn.runningOnNow', { name: running.name });

  return (
    <div ref={rootRef} className="relative flex-none">
      <button
        type="button"
        aria-haspopup="menu"
        aria-expanded={open}
        disabled={disabled}
        title={title}
        aria-label={buttonLabel}
        onClick={() => { setOpen((v) => !v); onOpen?.(); }}
        className={cn(composerBtn, picked && !unavailable && 'text-accent-ink', (unavailable || removed || running) && composerWarn)}
      >
        <DevicesIcon />
        <span className="hidden max-w-[9rem] truncate sm:inline">{buttonLabel}</span>
        {picked && <span aria-hidden className={cn('h-1.5 w-1.5 flex-none rounded-full', unavailable ? 'bg-warn-ink' : 'bg-ok')} />}
      </button>
      {open && (
        <>
          <div className="fixed inset-0 z-40 bg-black/30 md:hidden" aria-hidden onClick={() => setOpen(false)} />
          <div role="menu" aria-label={tr('ui.runsOn.whichDeviceRuns')} className={cn(composerPopover, 'md:w-[19rem]')}>
            <div className="px-2.5 pb-1 pt-1.5 font-mono text-[10.5px] uppercase tracking-[0.08em] text-fg-dim">{tr('ui.runsOn.runsOn')}</div>
            <button type="button" role="menuitemradio" aria-checked={value === null} className={item} onClick={() => pick(null)}>
              <DevicesIcon />
              <span className="min-w-0 flex-1">
                <span className="block truncate">{here && !picked?.this && !removed ? here.name : tr('ui.runsOn.thisDevice')}</span>
                <span className={sub}>{tr('ui.runsOn.here')}</span>
              </span>
              {value === null && <Check />}
            </button>
            {choices.map((d) => {
              const status = availability(d);
              return (
                <button
                  key={d.id}
                  type="button"
                  role="menuitemradio"
                  aria-checked={value === d.id}
                  disabled={status === 'updateRequired'}
                  className={cn(item, status !== 'online' && 'text-fg-dim')}
                  onClick={() => pick(d.id)}
                >
                  <DevicesIcon />
                  <span className="min-w-0 flex-1">
                    <span className="block truncate">{d.name}</span>
                    <span className={sub}>
                      <span aria-hidden className={cn('mr-1.5 inline-block h-1.5 w-1.5 rounded-full align-middle', status === 'online' ? 'bg-ok' : 'bg-fg-dim')} />
                      {tr(`ui.runsOn.${status}`)}
                    </span>
                  </span>
                  {value === d.id && <Check />}
                </button>
              );
            })}
          </div>
        </>
      )}
    </div>
  );
}
