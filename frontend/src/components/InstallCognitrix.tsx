import { useEffect, useId, useRef, useState, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { Download, Share, SquarePlus, X } from 'lucide-react';
import { tr } from '@/lib/i18n';
import { dismissInstall, isIOS, promptInstall, useInstall } from '@/lib/install';
import { cn } from '@/lib/utils';

/**
 * "Install app": puts Cognitrix on the home screen, dock or Start menu as its
 * own app. In Chromium browsers it opens the browser's install dialog; in
 * Safari, which has no such dialog, it shows where to find Add to Home Screen.
 */
export function useInstallAction() {
  const { state, dismissed } = useInstall();
  const [howTo, setHowTo] = useState(false);
  const canInstall = state === 'available' || state === 'manual';
  const start = () => {
    if (state === 'available') void promptInstall();
    else if (state === 'manual') setHowTo(true);
  };
  const dialog = howTo ? <InstallHowTo onClose={() => setHowTo(false)} /> : null;
  return { state, dismissed, canInstall, start, dialog };
}

function InstallHowTo({ onClose }: { onClose: () => void }) {
  const titleId = useId();
  const closeRef = useRef<HTMLButtonElement>(null);
  const phone = isIOS();
  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null;
    closeRef.current?.focus();
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose(); };
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('keydown', onKey);
      previous?.focus?.();
    };
  }, [onClose]);

  const steps: { icon: ReactNode; text: string }[] = phone
    ? [
      { icon: <Share className="h-4 w-4" aria-hidden="true" />, text: tr('ui.installApp.iosStepShare') },
      { icon: <SquarePlus className="h-4 w-4" aria-hidden="true" />, text: tr('ui.installApp.iosStepAdd') },
      { icon: <Download className="h-4 w-4" aria-hidden="true" />, text: tr('ui.installApp.iosStepConfirm') },
    ]
    : [
      { icon: <Share className="h-4 w-4" aria-hidden="true" />, text: tr('ui.installApp.macStepMenu') },
      { icon: <Download className="h-4 w-4" aria-hidden="true" />, text: tr('ui.installApp.macStepConfirm') },
    ];

  return createPortal(
    <div
      className="fixed inset-0 z-[74] flex items-end justify-center bg-[rgba(5,6,7,.6)] p-4 sm:items-center"
      style={{ paddingBottom: 'max(1rem, env(safe-area-inset-bottom))' }}
      onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        className="animate-rise w-[400px] max-w-full rounded-2xl border border-line bg-panel p-5 text-fg shadow-panel"
      >
        <div className="flex items-start gap-3">
          <span className="grid h-10 w-10 flex-none place-items-center rounded-xl bg-accent text-accent-foreground">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M13 2 4 14h7l-1 8 9-12h-7z" /></svg>
          </span>
          <div className="min-w-0 flex-1">
            <h2 id={titleId} className="text-[17px] font-semibold leading-tight">{tr('ui.installApp.howToTitle')}</h2>
            <p className="mt-1 text-[13.5px] leading-relaxed text-fg-dim">
              {phone ? tr('ui.installApp.howToIntroPhone') : tr('ui.installApp.howToIntroMac')}
            </p>
          </div>
          <button
            ref={closeRef}
            type="button"
            onClick={onClose}
            aria-label={tr('ui.installApp.close')}
            className="-mr-2 -mt-1 grid h-9 w-9 flex-none place-items-center rounded-md text-fg-dim hover:bg-panel-2 hover:text-fg"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>
        <ol className="mt-4 space-y-2">
          {steps.map((step, i) => (
            <li key={i} className="flex items-center gap-3 rounded-lg border border-line bg-bg px-3 py-2.5 text-[14px]">
              <span className="grid h-6 w-6 flex-none place-items-center rounded-full bg-panel-2 font-mono text-[11px] text-fg-dim">{i + 1}</span>
              <span className="flex-1">{step.text}</span>
              <span className="flex-none text-fg-dim">{step.icon}</span>
            </li>
          ))}
        </ol>
        <button
          type="button"
          onClick={onClose}
          className="mt-4 min-h-11 w-full rounded-lg bg-accent px-4 text-[14px] font-semibold text-accent-foreground md:min-h-10"
        >
          {tr('ui.installApp.gotIt')}
        </button>
      </div>
    </div>,
    document.body,
  );
}

/**
 * On phones the drawer has no room to spare above the account button, so the
 * offer is an icon beside the notifications bell instead.
 */
export function InstallIconButton({ onNavigate }: { onNavigate?: () => void }) {
  const { canInstall, start, dialog } = useInstallAction();
  if (!canInstall) return dialog;
  const label = tr('ui.installApp.installApp');
  return (
    <>
      <button
        type="button"
        onClick={() => { start(); onNavigate?.(); }}
        aria-label={label}
        title={label}
        className="grid h-11 w-11 flex-none place-items-center rounded-lg text-accent-ink transition-colors hover:bg-panel-2 md:hidden"
      >
        <Download className="h-[18px] w-[18px]" strokeWidth={1.9} aria-hidden="true" />
      </button>
      {dialog}
    </>
  );
}

/**
 * The sidebar's install offer on wider screens, just above the account button. Hidden once
 * installed, in the desktop app, or after the person closes it (the account
 * menu keeps an Install app item).
 */
export function InstallOffer({ collapsed, onNavigate }: { collapsed: boolean; onNavigate?: () => void }) {
  const { canInstall, dismissed, start, dialog } = useInstallAction();
  if (!canInstall || dismissed) return dialog;
  const label = tr('ui.installApp.installApp');
  return (
    <div className={cn('relative hidden flex-none items-center gap-1 px-2 pb-1 md:flex', collapsed && 'md:justify-center md:px-0')}>
      <button
        type="button"
        onClick={() => { start(); onNavigate?.(); }}
        title={collapsed ? label : tr('ui.installApp.offerHint')}
        className={cn(
          'flex min-h-9 flex-1 items-center gap-2.5 rounded-lg border border-dashed border-line px-2.5 text-left text-[13.5px] text-fg/85 transition-colors hover:border-fg-dim hover:bg-panel-2 hover:text-fg',
          collapsed && 'md:h-10 md:w-10 md:flex-none md:justify-center md:px-0',
        )}
      >
        <Download className="h-4 w-4 flex-none text-accent-ink" strokeWidth={2} aria-hidden="true" />
        <span className={cn('min-w-0 flex-1 leading-tight', collapsed && 'md:sr-only')}>
          <span className="block truncate font-medium">{label}</span>
          <span className="block truncate text-[11.5px] text-fg-dim">{tr('ui.installApp.offerHint')}</span>
        </span>
      </button>
      <button
        type="button"
        onClick={dismissInstall}
        aria-label={tr('ui.installApp.hideOffer')}
        title={tr('ui.installApp.hideOffer')}
        className={cn('grid h-9 w-8 flex-none place-items-center rounded-lg text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg', collapsed && 'md:hidden')}
      >
        <X className="h-3.5 w-3.5" aria-hidden="true" />
      </button>
      {dialog}
    </div>
  );
}
