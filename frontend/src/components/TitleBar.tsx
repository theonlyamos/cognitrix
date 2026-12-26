import { useEffect, useId, useRef, useState } from 'react';
import { Link, useInRouterContext } from 'react-router-dom';
import { AlertCircle, ArrowUpCircle, ArrowUpLeft, Download, ExternalLink, Loader2 } from 'lucide-react';
import { desktop, isDesktop, windowAction, type UpdateProgress } from '@/lib/desktop';
import { describeUpdateProgress } from '@/lib/updateProgress';
import { useDesktopUpdate } from '@/hooks/useDesktopUpdate';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

const RELEASES_URL = 'https://github.com/theonlyamos/cognitrix/releases/latest';

export function BellIcon({ className = 'h-[17px] w-[17px]' }: { className?: string }) {
  return (
    <svg className={className} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M6 8a6 6 0 1 1 12 0c0 7 3 9 3 9H3s3-2 3-9" />
      <path d="M10.3 21a1.9 1.9 0 0 0 3.4 0" />
    </svg>
  );
}

/** Minimize, maximize and close for the frameless desktop window. */
export function WindowControls({ height = 42 }: { height?: number }) {
  const cell = 'grid w-[46px] place-items-center text-fg-dim hover:text-fg';
  return (
    <div className="flex flex-none items-center" style={{ height }}>
      <button type="button" aria-label={tr('ui.titleBar.minimize')} onClick={() => windowAction('minimize')} className={cn(cell, 'h-full hover:bg-panel-2')}>
        <svg width="10" height="10" viewBox="0 0 10 10" aria-hidden="true"><path d="M0 5h10" stroke="currentColor" /></svg>
      </button>
      <button type="button" aria-label={tr('ui.titleBar.maximize')} onClick={() => windowAction('toggleMaximize')} className={cn(cell, 'h-full hover:bg-panel-2')}>
        <svg width="10" height="10" viewBox="0 0 10 10" aria-hidden="true"><rect x=".5" y=".5" width="9" height="9" fill="none" stroke="currentColor" /></svg>
      </button>
      <button type="button" aria-label={tr('ui.titleBar.close')} onClick={() => windowAction('close')} className={cn(cell, 'h-full hover:bg-[#c42b1c] hover:text-white')}>
        <svg width="10" height="10" viewBox="0 0 10 10" aria-hidden="true"><path d="M0 0l10 10M10 0 0 10" stroke="currentColor" /></svg>
      </button>
    </div>
  );
}

function PopoverProgressBar({ progress }: { progress: UpdateProgress }) {
  const { text, percent } = describeUpdateProgress(progress);
  return (
    <div className="mt-2.5">
      <div
        role="progressbar"
        aria-label={tr('ui.settings.updates.progressLabel')}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={percent ?? undefined}
        aria-valuetext={text}
        className="h-1.5 overflow-hidden rounded-full bg-panel-2"
      >
        {percent === null ? (
          <div className="h-full w-1/3 animate-pulse rounded-full bg-accent" />
        ) : (
          <div className="h-full rounded-full bg-accent transition-[width] duration-150" style={{ width: `${percent}%` }} />
        )}
      </div>
      <p className="mt-1.5 font-mono text-[11.5px] text-fg-dim" aria-live="polite">
        {text}
      </p>
    </div>
  );
}

function DesktopUpdateControl() {
  const { status, deferred, error, install, defer, dismissError } = useDesktopUpdate();
  const inRouter = useInRouterContext();
  const [open, setOpen] = useState(false);
  const containerRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const titleId = useId();

  const phase = status?.phase ?? 'idle';
  const visible = Boolean(
    status &&
      status.enabled &&
      (phase === 'downloading' || phase === 'ready' || phase === 'installing' || phase === 'error'),
  );

  useEffect(() => {
    if (!visible && open) setOpen(false);
  }, [visible, open]);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation();
        setOpen(false);
        triggerRef.current?.focus();
      }
    };
    const onMouseDown = (e: MouseEvent) => {
      if (containerRef.current && !containerRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    };
    document.addEventListener('keydown', onKeyDown);
    document.addEventListener('mousedown', onMouseDown);
    return () => {
      document.removeEventListener('keydown', onKeyDown);
      document.removeEventListener('mousedown', onMouseDown);
    };
  }, [open]);

  if (!visible || !status) return null;

  const version = status.version ?? '';
  const current = status.current;
  const progressPayload: UpdateProgress | null =
    phase === 'downloading' || phase === 'installing'
      ? {
          phase,
          version,
          downloaded: status.downloaded,
          total: status.total,
        }
      : null;

  const downloadPercent =
    phase === 'downloading' && progressPayload ? describeUpdateProgress(progressPayload).percent : null;

  let pillLabel = '';
  let pillClass =
    'relative inline-flex h-[22px] max-w-[220px] items-center gap-1.5 overflow-hidden rounded-full px-2.5 text-[11.5px] leading-none transition-colors';

  if (phase === 'ready' && !deferred) {
    pillLabel = tr('ui.titleBar.update.readyPill', { version });
    pillClass = cn(pillClass, 'bg-accent font-semibold text-accent-foreground hover:brightness-95');
  } else if (phase === 'ready' && deferred) {
    pillLabel = tr('ui.titleBar.update.deferredPill', { version });
    pillClass = cn(pillClass, 'border border-line bg-panel-2 font-medium text-fg-dim hover:text-fg');
  } else if (phase === 'downloading') {
    pillLabel =
      version && downloadPercent !== null
        ? tr('ui.titleBar.update.downloadingPercent', { version, percent: downloadPercent })
        : tr('ui.titleBar.update.downloading');
    pillClass = cn(pillClass, 'border border-line bg-panel-2 font-medium text-fg hover:bg-bg');
  } else if (phase === 'installing') {
    pillLabel = version
      ? tr('ui.titleBar.update.installingVersion', { version })
      : tr('ui.titleBar.update.installing');
    pillClass = cn(pillClass, 'border border-line bg-panel-2 font-medium text-fg');
  } else {
    pillLabel = tr('ui.titleBar.update.failed');
    pillClass = cn(pillClass, 'border border-danger/40 bg-danger/10 font-medium text-danger-ink hover:bg-danger/15');
  }

  const trimmedNotes = status.notes?.trim() ?? '';

  return (
    <div ref={containerRef} className="relative mr-1.5 flex flex-none items-center">
      <button
        ref={triggerRef}
        type="button"
        aria-haspopup="dialog"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className={pillClass}
      >
        {phase === 'ready' && !deferred && <ArrowUpCircle size={12} className="flex-none" aria-hidden />}
        {phase === 'ready' && deferred && <span className="h-1.5 w-1.5 flex-none rounded-full bg-accent" aria-hidden />}
        {phase === 'downloading' && <Download size={12} className="flex-none text-fg-dim" aria-hidden />}
        {phase === 'installing' && <Loader2 size={12} className="flex-none animate-spin text-accent-ink" aria-hidden />}
        {phase === 'error' && <AlertCircle size={12} className="flex-none" aria-hidden />}
        <span className="truncate">{pillLabel}</span>
        {phase === 'downloading' && downloadPercent !== null && (
          <span
            aria-hidden
            className="pointer-events-none absolute bottom-0 left-0 h-[2px] bg-accent transition-[width] duration-150"
            style={{ width: `${downloadPercent}%` }}
          />
        )}
      </button>

      {open && (
        <div
          role="dialog"
          aria-labelledby={titleId}
          className="absolute right-[-132px] top-[calc(100%+6px)] z-50 w-[332px] max-w-[calc(100vw-24px)] select-text rounded-xl border border-line bg-panel p-3.5 text-fg shadow-panel min-[520px]:right-0"
        >
          {phase === 'downloading' && (
            <>
              <h2 id={titleId} className="text-[13.5px] font-semibold leading-snug text-fg">
                {version
                  ? tr('ui.titleBar.update.downloadingTitle', { version })
                  : tr('ui.titleBar.update.downloading')}
              </h2>
              {progressPayload && <PopoverProgressBar progress={progressPayload} />}
              <p className="mt-2.5 text-[12px] leading-relaxed text-fg-dim">
                {tr('ui.titleBar.update.downloadingNote')}
              </p>
              {inRouter && (
                <div className="mt-3 flex justify-end border-t border-line pt-2.5">
                  <Link
                    to="/settings/desktop"
                    onClick={() => setOpen(false)}
                    className="text-[11.5px] font-medium text-fg-dim underline-offset-2 hover:text-fg hover:underline"
                  >
                    {tr('ui.titleBar.update.settingsLink')}
                  </Link>
                </div>
              )}
            </>
          )}

          {phase === 'ready' && (
            <>
              <h2 id={titleId} className="text-[13.5px] font-semibold leading-snug text-fg">
                {tr('ui.titleBar.update.readyTitle', { version })}
              </h2>
              <p className="mt-0.5 font-mono text-[11px] text-fg-dim">
                {current
                  ? tr('ui.titleBar.update.meta', { current })
                  : tr('ui.titleBar.update.metaNoCurrent')}
              </p>
              {trimmedNotes && (
                <div className="mt-2.5 max-h-36 overflow-y-auto whitespace-pre-wrap rounded-md border border-line bg-panel-2/60 px-2.5 py-2 text-[12px] leading-relaxed text-fg-dim">
                  {trimmedNotes}
                </div>
              )}
              <p className="mt-2.5 rounded-md border border-line bg-panel-2/40 px-2.5 py-2 text-[11.5px] leading-relaxed text-fg-dim">
                {tr('ui.titleBar.update.reassurance')}
              </p>
              <div className="mt-3 flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => void install()}
                  className="inline-flex h-8 flex-1 items-center justify-center rounded-md bg-accent px-3 text-[12.5px] font-semibold text-accent-foreground transition hover:brightness-95"
                >
                  {tr('ui.titleBar.update.updateAndRestart')}
                </button>
                <button
                  type="button"
                  onClick={() => {
                    defer();
                    setOpen(false);
                  }}
                  className="inline-flex h-8 items-center justify-center rounded-md border border-line bg-panel-2 px-3 text-[12.5px] font-medium text-fg transition hover:bg-bg"
                >
                  {tr('ui.titleBar.update.later')}
                </button>
              </div>
              {inRouter && (
                <div className="mt-2.5 flex justify-end border-t border-line pt-2">
                  <Link
                    to="/settings/desktop"
                    onClick={() => setOpen(false)}
                    className="text-[11.5px] font-medium text-fg-dim underline-offset-2 hover:text-fg hover:underline"
                  >
                    {tr('ui.titleBar.update.settingsLink')}
                  </Link>
                </div>
              )}
            </>
          )}

          {phase === 'installing' && (
            <>
              <h2 id={titleId} className="text-[13.5px] font-semibold leading-snug text-fg">
                {version
                  ? tr('ui.titleBar.update.installingTitle', { version })
                  : tr('ui.titleBar.update.installing')}
              </h2>
              {progressPayload && <PopoverProgressBar progress={progressPayload} />}
              <div className="mt-3 flex items-center gap-2">
                <button
                  type="button"
                  disabled
                  className="inline-flex h-8 flex-1 cursor-not-allowed items-center justify-center gap-1.5 rounded-md bg-accent px-3 text-[12.5px] font-semibold text-accent-foreground opacity-60"
                >
                  <Loader2 size={13} className="animate-spin" aria-hidden />
                  <span>{tr('ui.titleBar.update.updateAndRestart')}</span>
                </button>
                <button
                  type="button"
                  disabled
                  className="inline-flex h-8 cursor-not-allowed items-center justify-center rounded-md border border-line bg-panel-2 px-3 text-[12.5px] font-medium text-fg-dim opacity-60"
                >
                  {tr('ui.titleBar.update.later')}
                </button>
              </div>
            </>
          )}

          {phase === 'error' && (
            <>
              <h2 id={titleId} className="text-[13.5px] font-semibold leading-snug text-fg">
                {tr('ui.titleBar.update.failed')}
              </h2>
              <p
                role="alert"
                className="mt-2 rounded-md border border-danger/35 bg-danger/10 px-2.5 py-2 text-[12px] leading-relaxed text-danger-ink"
              >
                {error || tr('ui.settings.theUpdateCouldnTBe')}
              </p>
              <div className="mt-3 flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => void install()}
                  className="inline-flex h-8 flex-1 items-center justify-center rounded-md bg-accent px-3 text-[12.5px] font-semibold text-accent-foreground transition hover:brightness-95"
                >
                  {tr('ui.titleBar.update.retry')}
                </button>
                <button
                  type="button"
                  onClick={() => {
                    dismissError();
                    setOpen(false);
                  }}
                  className="inline-flex h-8 items-center justify-center rounded-md border border-line bg-panel-2 px-3 text-[12.5px] font-medium text-fg transition hover:bg-bg"
                >
                  {tr('ui.titleBar.update.dismiss')}
                </button>
              </div>
              <div className="mt-2.5 flex justify-end border-t border-line pt-2">
                <button
                  type="button"
                  onClick={() => void desktop.openExternal(RELEASES_URL)}
                  className="inline-flex items-center gap-1 text-[11.5px] font-medium text-fg-dim underline-offset-2 hover:text-fg hover:underline"
                >
                  <span>{tr('ui.titleBar.update.openReleases')}</span>
                  <ExternalLink size={11} aria-hidden />
                </button>
              </div>
            </>
          )}
        </div>
      )}
    </div>
  );
}

/**
 * The desktop app's window frame: a slim drag handle with the app title,
 * current version, auto-update pill/popover, and window controls. The web app
 * has no top bar; search, notifications and settings live in the sidebar.
 */
export default function TitleBar({ popout = false, mainPath }: { popout?: boolean; mainPath?: string } = {}) {
  const { status } = useDesktopUpdate();
  if (!isDesktop()) return null;

  const currentVersion = status?.current?.trim() || '';

  return (
    <header
      data-tauri-drag-region
      className="relative z-30 flex h-8 flex-none select-none items-center justify-between gap-2 border-b border-line bg-panel"
    >
      <div data-tauri-drag-region className="flex min-w-0 flex-1 items-center gap-2 pl-3">
        <div className="pointer-events-none flex min-w-0 items-center gap-1.5 overflow-hidden">
          <span className="truncate text-[12px] font-semibold tracking-tight text-fg">
            {tr('ui.titleBar.appName')}
          </span>
          {currentVersion && (
            <span className="flex-none font-mono text-[11px] text-fg-dim">
              {tr('ui.titleBar.versionTag', { version: currentVersion })}
            </span>
          )}
        </div>
        {popout && (
          <button
            type="button"
            onClick={() => void desktop.showMain(mainPath)}
            className="inline-flex h-6 flex-none items-center gap-1 rounded px-2 text-[11.5px] text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg"
          >
            <ArrowUpLeft size={12} aria-hidden />
            <span className="truncate">{tr('ui.titleBar.openInMainWindow')}</span>
          </button>
        )}
      </div>
      <div className="flex flex-none items-center">
        <DesktopUpdateControl />
        <WindowControls height={32} />
      </div>
    </header>
  );
}
