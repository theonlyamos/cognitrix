import { cn } from '@/lib/utils';

const TILE: Record<string, string> = {
  github: 'bg-[#24292f] text-white',
  gmail: 'bg-[#ea4335]/15 text-[#c5221f] dark:text-[#f28b82]',
  'google-calendar': 'bg-[#1a73e8]/15 text-[#1a73e8] dark:text-[#8ab4f8]',
  'google-drive': 'bg-[#188038]/15 text-[#188038] dark:text-[#81c995]',
  'google-docs': 'bg-[#4285f4]/15 text-[#1967d2] dark:text-[#8ab4f8]',
  'google-sheets': 'bg-[#0f9d58]/15 text-[#0b8043] dark:text-[#81c995]',
  'google-slides': 'bg-[#f4b400]/20 text-[#b06000] dark:text-[#fdd663]',
  'google-chat': 'bg-[#00ac47]/15 text-[#137333] dark:text-[#81c995]',
  'google-contacts': 'bg-[#1a73e8]/15 text-[#185abc] dark:text-[#aecbfa]',
  'google-search': 'bg-[#4285f4]/15 text-[#1967d2] dark:text-[#8ab4f8]',
  'google-classroom': 'bg-[#f9ab00]/20 text-[#b06000] dark:text-[#fdd663]',
  slack: 'bg-[#4a154b]/15 text-[#4a154b] dark:text-[#e0b3e2]',
  'outlook-mail': 'bg-[#0078d4]/15 text-[#0f6cbd] dark:text-[#7fbaf0]',
  'outlook-calendar': 'bg-[#0078d4]/15 text-[#0f6cbd] dark:text-[#7fbaf0]',
  'outlook-contacts': 'bg-[#0078d4]/15 text-[#0f6cbd] dark:text-[#7fbaf0]',
};

/** The two-letter tile that stands in for an app's or a server's logo. */
export function AppTile({ id, name }: { id: string; name: string }) {
  const letters = name.replace(/^(Google|Outlook) /, '').slice(0, 2);
  return (
    <span aria-hidden="true" className={cn(
      'grid h-9 w-9 flex-none place-items-center rounded-[9px] border border-line text-[13px] font-semibold',
      TILE[id] || 'bg-panel-2 text-accent-ink',
    )}>
      {letters}
    </span>
  );
}

export function Switch({ label, checked, onChange, disabled }: {
  label: string; checked: boolean; onChange: (v: boolean) => void; disabled?: boolean;
}) {
  return (
    <button type="button" role="switch" aria-checked={checked} aria-label={label} disabled={disabled}
      onClick={() => onChange(!checked)}
      className={cn('relative h-[22px] w-[38px] flex-none rounded-full border transition-colors disabled:opacity-60',
        checked ? 'border-transparent bg-accent' : 'border-line bg-panel-2')}>
      <span aria-hidden className={cn('absolute top-[3px] h-[14px] w-[14px] rounded-full transition-all',
        checked ? 'left-[19px] bg-accent-foreground' : 'left-[3px] bg-fg-dim')} />
    </button>
  );
}
