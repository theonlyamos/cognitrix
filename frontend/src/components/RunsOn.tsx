import { tr } from '@/lib/i18n';
import { availability, runsOnState, type RunsOnChoice } from '@/lib/runsOn';
import { cn } from '@/lib/utils';

const DevicesIcon = ({ size = 15 }: { size?: number }) => (
  <svg aria-hidden width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" className="flex-none">
    <rect x="2" y="5" width="13" height="10" rx="1.5" /><path d="M6 19h5M8.5 15v4" /><rect x="17" y="8" width="5" height="11" rx="1" />
  </svg>
);
const Check = () => (
  <svg aria-hidden width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" className="flex-none text-accent-ink"><path d="M5 12l5 5L20 7" /></svg>
);

const item = 'flex min-h-11 w-full items-center gap-2.5 rounded-lg px-2.5 text-left text-[14px] text-fg hover:bg-panel-2 disabled:opacity-50 disabled:hover:bg-transparent md:min-h-9 md:text-[13px]';
const sub = 'block text-[12px] text-fg-dim md:text-[11.5px]';

/** The Runs on part of the computer chip's menu. */
export default function RunsOnSection({ choice, onPick }: { choice: RunsOnChoice; onPick: (id: string | null) => void }) {
  const { value, disabled } = choice;
  const s = runsOnState(choice);
  return (
    <>
      <div className="px-2.5 pb-1 pt-1.5 font-mono text-[10.5px] uppercase tracking-[0.08em] text-fg-dim">{tr('ui.runsOn.runsOn')}</div>
      <button type="button" role="menuitemradio" aria-checked={value === null} disabled={disabled} className={item} onClick={() => onPick(null)}>
        <DevicesIcon />
        <span className="min-w-0 flex-1">
          <span className="block truncate">{s.here && !s.picked?.this && !s.removed ? s.here.name : tr('ui.runsOn.thisDevice')}</span>
          <span className={sub}>{tr('ui.runsOn.here')}</span>
        </span>
        {value === null && <Check />}
      </button>
      {s.choices.map((d) => {
        const status = availability(d);
        return (
          <button
            key={d.id}
            type="button"
            role="menuitemradio"
            aria-checked={value === d.id}
            disabled={disabled || status === 'updateRequired'}
            className={cn(item, status !== 'online' && 'text-fg-dim')}
            onClick={() => onPick(d.id)}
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
    </>
  );
}
