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
  /** The device that runs this chat's turns, or null for the one a message is sent from. */
  value: string | null;
  onChange: (deviceId: string | null) => void;
  /** Another device running a turn of this chat right now. */
  runningOn?: string | null;
  onOpen?: () => void;
  disabled?: boolean;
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
  const picked = value ? others.find((d) => d.id === value) ?? null : null;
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

  if (!others.length) return null;
  const offline = !!picked && !picked.online;
  const label = picked ? picked.name : tr('ui.runsOn.thisDevice');
  const pick = (id: string | null) => {
    setOpen(false);
    onChange(id);
  };
  const item = 'flex min-h-11 w-full items-center gap-2.5 rounded-lg px-2.5 text-left text-[14px] text-fg hover:bg-panel-2 md:min-h-9 md:text-[13px]';
  const sub = 'block text-[12px] text-fg-dim md:text-[11.5px]';
  const title = running
    ? tr('ui.runsOn.runningOnNow', { name: running.name })
    : picked
      ? (offline ? tr('ui.runsOn.offlineWillFail', { name: picked.name }) : tr('ui.runsOn.turnsRunOn', { name: picked.name }))
      : tr('ui.runsOn.whichDeviceRuns');

  return (
    <div ref={rootRef} className="relative flex-none">
      <button
        type="button"
        aria-haspopup="menu"
        aria-expanded={open}
        disabled={disabled}
        title={title}
        aria-label={tr('ui.runsOn.runsOnLabel', { label })}
        onClick={() => { setOpen((v) => !v); onOpen?.(); }}
        className={cn(composerBtn, picked && !offline && 'text-accent-ink', (offline || running) && composerWarn)}
      >
        <DevicesIcon />
        <span className="hidden max-w-[9rem] truncate sm:inline">{tr('ui.runsOn.runsOnLabel', { label })}</span>
        {picked && <span aria-hidden className={cn('h-1.5 w-1.5 flex-none rounded-full', offline ? 'bg-warn-ink' : 'bg-ok')} />}
      </button>
      {open && (
        <>
          <div className="fixed inset-0 z-40 bg-black/30 md:hidden" aria-hidden onClick={() => setOpen(false)} />
          <div role="menu" aria-label={tr('ui.runsOn.whichDeviceRuns')} className={cn(composerPopover, 'md:w-[19rem]')}>
            <div className="px-2.5 pb-1 pt-1.5 font-mono text-[10.5px] uppercase tracking-[0.08em] text-fg-dim">{tr('ui.runsOn.runsOn')}</div>
            <button type="button" role="menuitemradio" aria-checked={!picked} className={item} onClick={() => pick(null)}>
              <DevicesIcon />
              <span className="min-w-0 flex-1">
                <span className="block truncate">{here ? here.name : tr('ui.runsOn.thisDevice')}</span>
                <span className={sub}>{tr('ui.runsOn.here')}</span>
              </span>
              {!picked && <Check />}
            </button>
            {others.map((d) => (
              <button
                key={d.id}
                type="button"
                role="menuitemradio"
                aria-checked={value === d.id}
                className={cn(item, !d.online && 'text-fg-dim')}
                onClick={() => pick(d.id)}
              >
                <DevicesIcon />
                <span className="min-w-0 flex-1">
                  <span className="block truncate">{d.name}</span>
                  <span className={sub}>
                    <span aria-hidden className={cn('mr-1.5 inline-block h-1.5 w-1.5 rounded-full align-middle', d.online ? 'bg-ok' : 'bg-fg-dim')} />
                    {d.online ? tr('ui.runsOn.online') : tr('ui.runsOn.offline')}
                  </span>
                </span>
                {value === d.id && <Check />}
              </button>
            ))}
          </div>
        </>
      )}
    </div>
  );
}
