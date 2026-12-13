import { cn } from '@/lib/utils';

/** A small state label: running (lime, with a live dot), waiting on the person (amber) or quiet/done (grey). */
export function StateTag({ state, label, className }: { state: '' | 'running' | 'waiting' | 'done'; label: string; className?: string }) {
  return (
    <span className={cn('inline-flex h-5 flex-none items-center gap-1 whitespace-nowrap rounded-md px-1.5 text-[11px] font-medium',
      state === 'running' && 'bg-accent/25 text-accent-ink dark:bg-accent/15',
      state === 'waiting' && 'bg-warn/25 text-warn-ink dark:bg-warn/15',
      (state === '' || state === 'done') && 'bg-panel-2 text-fg-dim',
      className)}>
      {state === 'running' && <span aria-hidden className="h-1.5 w-1.5 rounded-full bg-accent shadow-[0_0_0_3px_rgb(var(--accent-rgb)/.3)]" />}
      {label}
    </span>
  );
}
