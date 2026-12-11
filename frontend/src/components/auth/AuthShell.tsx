import type { ReactNode } from 'react';
import { ThemeToggle } from '@/components/ThemeToggle';
import { tr } from '@/lib/i18n';

/** The sign-in and first-run pages: a star map of devices beside (or above, on
 *  a phone) one column of content. */
export function AuthShell({ sky, footer, children }: { sky: ReactNode; footer?: ReactNode; children: ReactNode }) {
  return (
    <div className="relative flex min-h-dvh flex-col overflow-hidden bg-bg pb-safe px-safe text-fg lg:flex-row">
      <div className="auth-stars pointer-events-none absolute inset-0" aria-hidden />
      <header className="absolute inset-x-0 top-[env(safe-area-inset-top,0px)] z-10 flex min-h-14 items-center justify-between px-6 py-5 lg:px-10">
        <span className="flex items-center gap-2.5">
          <span className="grid h-7 w-7 place-items-center rounded-sm bg-accent text-accent-foreground">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round" aria-hidden><path d="M13 2 4 14h7l-1 8 9-12h-7z" /></svg>
          </span>
          <span className="font-mono text-[13px] font-bold tracking-[0.14em]">
            {tr('ui.login.cognitrix')}<span className="font-medium text-fg-dim"> /v{__APP_VERSION__}</span>
          </span>
        </span>
        <ThemeToggle />
      </header>

      <div className="relative h-[300px] flex-none pt-14 sm:h-[340px] lg:h-auto lg:min-h-screen lg:flex-1 lg:pt-0">
        {sky}
      </div>

      <main className="relative flex flex-1 flex-col justify-center px-6 pb-10 lg:max-w-[600px] lg:flex-none lg:basis-[46%] lg:px-14 lg:py-24">
        <div className="mx-auto w-full max-w-[460px] animate-rise lg:mx-0">{children}</div>
        {footer && <div className="mx-auto mt-8 w-full max-w-[460px] lg:mx-0">{footer}</div>}
      </main>
    </div>
  );
}

/** One of the choices on the welcome and sign-in pages: an icon, a title and a line under it. */
export function Choice({ icon, title, detail, selected, onClick, children, id }: {
  icon: ReactNode; title: ReactNode; detail?: ReactNode; selected?: boolean; onClick?: () => void; children?: ReactNode; id?: string;
}) {
  return (
    <button
      id={id}
      type="button"
      // A pick among several (radio) on the welcome; a plain button where it just acts.
      role={selected === undefined ? undefined : 'radio'}
      aria-checked={selected === undefined ? undefined : selected}
      onClick={onClick}
      className={
        'flex w-full items-start gap-3.5 rounded-xl border bg-panel p-4 text-left transition-colors hover:bg-panel-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent '
        + (selected ? 'border-accent ring-[3px] ring-accent/30' : 'border-line')
      }
    >
      <span className={'grid h-10 w-10 flex-none place-items-center rounded-[10px] ' + (selected ? 'bg-accent text-accent-foreground' : 'bg-panel-2 text-fg')}>
        {icon}
      </span>
      <span className="min-w-0">
        <span className="block text-[16px] font-bold leading-snug">{title}</span>
        {detail && <span className="mt-0.5 block text-[13.5px] leading-snug text-fg-dim">{detail}</span>}
        {children}
      </span>
    </button>
  );
}
