import { Fragment, useEffect, useRef, useState } from 'react';
import { composerBtn, composerPopover, composerWarn } from '@/components/composerStyles';
import { platformLabel, type PairedDevice } from '@/lib/devices';
import { availability, runsOnState, type RunsOnChoice } from '@/lib/runsOn';
import { tr } from '@/lib/i18n';
import { cn } from '@/lib/utils';

const PcIcon = ({ size = 15 }: { size?: number }) => (
  <svg aria-hidden width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" className="flex-none">
    <rect x="3" y="4" width="18" height="12" rx="2" /><path d="M8 20h8M12 16v4" />
  </svg>
);
const BoxIcon = ({ size = 15 }: { size?: number }) => (
  <svg aria-hidden width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" className="flex-none">
    <path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z" /><path d="M3.27 6.96L12 12.01l8.73-5.05M12 22.08V12" />
  </svg>
);
const GlobeIcon = ({ size = 15 }: { size?: number }) => (
  <svg aria-hidden width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" className="flex-none">
    <circle cx="12" cy="12" r="9" /><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18" />
  </svg>
);
const Check = () => (
  <svg aria-hidden width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" className="flex-none text-accent-ink"><path d="M5 12l5 5L20 7" /></svg>
);

interface Props {
  devices: PairedDevice[];
  /** Linked browsers that let agents act in tabs: the agent works in the
   *  person's own tabs there, and keeps its usual computer for the rest. */
  browsers?: PairedDevice[];
  /** The PC this chat works on, or null for the agent's usual computer. */
  value: string | null;
  onChange: (deviceId: string | null) => void;
  /** What the usual computer is for this chat: the sandbox or this server. */
  usualIsSandbox: boolean;
  onPair: () => void;
  onOpen?: () => void;
  disabled?: boolean;
  /** In a device group: which device runs this chat's turns. Picking one of
   *  those devices in the list runs the chat there and works on it. */
  runsOn?: RunsOnChoice;
}

/** How one of the person's own Cognitrix devices shows up as a computer (cognitrix/devices/computer.py PREFIX). */
const GROUP_PREFIX = 'dev:';

/**
 * The composer's computer chip: which computer this chat's commands and files
 * use. The agent's usual one (normally the sandbox), or one of the person's
 * own paired PCs. In a device group the person's other Cognitrix devices are
 * in the same list: picking one runs the chat there too, so there's one choice
 * to make, not two.
 */
export default function ComputerChip({ devices, browsers = [], value, onChange, usualIsSandbox, onPair, onOpen, disabled, runsOn }: Props) {
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const pickedBrowser = value ? browsers.find((d) => d.id === value) ?? null : null;
  const picked = pickedBrowser ?? (value ? devices.find((d) => d.id === value) ?? null : null);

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

  const runs = runsOn ? runsOnState(runsOn) : null;
  const showRuns = !!runs?.show;
  // The person's Cognitrix devices, listed once as devices that run the chat (not
  // again as lent computers). This device is listed only when the chat is pinned
  // to it, so that pin shows apart from "runs where you send from".
  const groupDevices = showRuns && runs ? runs.choices : [];
  const groupIds = new Set(groupDevices.map((d) => GROUP_PREFIX + d.id));
  const pcs = devices.filter((d) => !groupIds.has(d.id));
  // The chat works on one of those devices from here (a choice saved before the two were one).
  const lentFrom = value?.startsWith(GROUP_PREFIX) ? groupDevices.find((d) => GROUP_PREFIX + d.id === value) ?? null : null;
  const remote = showRuns && !!runs?.elsewhere;
  const pinnedHere = showRuns && !!runs?.picked?.this;
  const pinnedId = remote || pinnedHere ? runsOn?.value ?? null : null;

  const usualLabel = usualIsSandbox ? tr('ui.computerChip.sandbox') : tr('ui.computerChip.usualComputer');
  // A lent device that isn't lending right now isn't in the list of computers it can use.
  const offline = picked ? (!picked.online || picked.paused) : !!lentFrom;
  const computerLabel = picked ? picked.name : lentFrom ? lentFrom.name : value ? tr('ui.computerChip.unknownPc') : usualLabel;
  // Running elsewhere names that device; a computer is added only when it's another one.
  const extraComputer = !!value && !(pinnedId && value === GROUP_PREFIX + pinnedId);
  const label = remote && runs?.label ? (extraComputer ? `${runs.label} · ${computerLabel}` : runs.label) : computerLabel;
  const runsWarn = showRuns && !!runs && (runs.unavailable || runs.removed || !!runs.running);
  // While a pick saves, every choice waits for it, so a later pick can't be overtaken.
  const saving = !!runsOn?.disabled;
  // One pick sets both: where the work happens and which device runs the chat.
  // Only a device of the group runs the chat there; everything else runs where you send from.
  const pick = (computer: string | null, device: string | null = null) => {
    setOpen(false);
    if (runsOn) runsOn.onPick(computer, device);
    else onChange(computer);
  };
  const usualChecked = !value && !remote && !pinnedHere;
  const offlineName = picked?.name ?? lentFrom?.name ?? '';
  const item = 'flex min-h-11 w-full items-center gap-2.5 rounded-lg px-2.5 text-left text-[14px] text-fg hover:bg-panel-2 disabled:opacity-50 disabled:hover:bg-transparent md:min-h-9 md:text-[13px]';
  const sub = 'block text-[12px] text-fg-dim md:text-[11.5px]';

  return (
    <div ref={rootRef} className="relative flex-none">
      <button
        type="button"
        aria-haspopup="menu"
        aria-expanded={open}
        disabled={disabled}
        title={showRuns && runs?.title && (remote || runs.running) ? runs.title : offline
          ? tr('ui.computerChip.nameIsOfflineAgentsCan', { name: offlineName })
          : picked
            ? (pickedBrowser ? tr('ui.computerChip.agentsWorkInYourTabs', { name: picked.name })
              : tr('ui.computerChip.commandsAndFilesInThis', { name: picked.name }))
            : tr('ui.computerChip.whichComputerThisChatWorks')}
        aria-label={tr('ui.computerChip.computerLabel', { label })}
        onClick={() => { setOpen((v) => !v); onOpen?.(); }}
        className={cn(composerBtn, (picked || lentFrom || remote) && !offline && !runsWarn && 'text-accent-ink', (offline || runsWarn) && composerWarn)}
      >
        {/* A computer icon here; the cube is the Sandbox switch's. */}
        {pickedBrowser ? <GlobeIcon /> : <PcIcon />}
        <span className={cn('truncate', label === computerLabel ? 'max-w-[9rem]' : 'max-w-[16rem]')}>{label}</span>
        {(picked || lentFrom || remote) && <span aria-hidden className={cn('h-1.5 w-1.5 flex-none rounded-full', offline || runsWarn ? 'bg-warn-ink' : 'bg-ok')} />}
      </button>
      {open && (
        <>
          <div className="fixed inset-0 z-40 bg-black/30 md:hidden" aria-hidden onClick={() => setOpen(false)} />
          <div role="menu" aria-label={tr('ui.computerChip.computerForThisChat')} className={cn(composerPopover, 'md:w-[19rem]')}>
            <div className="px-2.5 pb-1 pt-1.5 font-mono text-[10.5px] uppercase tracking-[0.08em] text-fg-dim">{tr('ui.computerChip.workOn')}</div>
            <button type="button" role="menuitemradio" aria-checked={usualChecked} disabled={saving} className={item} onClick={() => pick(null)}>
              {usualIsSandbox ? <BoxIcon /> : <PcIcon />}
              <span className="min-w-0 flex-1">{usualLabel}<span className={sub}>{usualIsSandbox ? tr('ui.computerChip.theAgentsOwnComputerSafe') : tr('ui.computerChip.whereThisAgentNormallyWorks')}</span></span>
              {usualChecked && <Check />}
            </button>
            {runs?.removed && remote && (
              <button type="button" role="menuitemradio" aria-checked disabled className={cn(item, 'text-fg-dim')}>
                <PcIcon />
                <span className="min-w-0 flex-1 truncate">{tr('ui.runsOn.removedDevice')}</span>
                <Check />
              </button>
            )}
            {groupDevices.map((d) => {
              const status = availability(d);
              // A saved split choice checks both: the device running the chat and the one it works on.
              const checked = pinnedId === d.id || value === GROUP_PREFIX + d.id;
              return (
                <button
                  key={d.id}
                  type="button"
                  role="menuitemradio"
                  aria-checked={checked}
                  disabled={saving || status === 'updateRequired'}
                  className={cn(item, status !== 'online' && 'text-fg-dim')}
                  onClick={() => pick(null, d.id)}
                >
                  <PcIcon />
                  <span className="min-w-0 flex-1">
                    <span className="block truncate">{d.name}</span>
                    <span className={sub}>
                      <span aria-hidden className={cn('mr-1.5 inline-block h-1.5 w-1.5 rounded-full align-middle', status === 'online' ? 'bg-ok' : 'bg-fg-dim')} />
                      {d.this ? tr('ui.computerChip.pinnedHere') : [tr(`ui.runsOn.${status}`), tr('ui.computerChip.chatRunsThere')].join(' · ')}
                    </span>
                  </span>
                  {checked && <Check />}
                </button>
              );
            })}
            {[...pcs, ...browsers].map((d, i) => {
              const isBrowser = i >= pcs.length;
              const kind = isBrowser ? tr('ui.computerChip.yourOwnTabs') : platformLabel(d.platform);
              const state = d.paused ? tr('ui.computerChip.paused') : d.online ? tr('ui.computerChip.online') : tr('ui.computerChip.offline');
              return (
                <Fragment key={d.id}>
                {isBrowser && i === pcs.length && (
                  <div className="px-2.5 pb-1 pt-2 font-mono text-[10.5px] uppercase tracking-[0.08em] text-fg-dim">{tr('ui.computerChip.yourBrowsers')}</div>
                )}
                <button
                  type="button"
                  role="menuitemradio"
                  aria-checked={value === d.id}
                  disabled={saving}
                  className={cn(item, !d.online && 'text-fg-dim')}
                  onClick={() => pick(d.id)}
                >
                  {isBrowser ? <GlobeIcon /> : <PcIcon />}
                  <span className="min-w-0 flex-1">
                    <span className="block truncate">{d.name}</span>
                    <span className={sub}>
                      <span aria-hidden className={cn('mr-1.5 inline-block h-1.5 w-1.5 rounded-full align-middle', d.paused ? 'bg-warn-ink' : d.online ? 'bg-ok' : 'bg-fg-dim')} />
                      {[state, kind].filter(Boolean).join(' · ')}
                    </span>
                  </span>
                  {value === d.id && <Check />}
                </button>
                </Fragment>
              );
            })}
            <div className="mx-1 my-1 h-px bg-line" />
            <button type="button" role="menuitem" className={cn(item, 'text-fg-dim')} onClick={() => { setOpen(false); onPair(); }}>
              <span className="w-[15px] text-center">+</span>
              <span className="flex-1">{tr('ui.computerChip.pairAComputer')}</span>
            </button>
          </div>
        </>
      )}
    </div>
  );
}
