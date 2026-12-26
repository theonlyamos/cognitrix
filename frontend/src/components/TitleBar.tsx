import {
  memo,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type CSSProperties,
  type FocusEvent as ReactFocusEvent,
} from 'react';
import { createPortal } from 'react-dom';
import { Link, useInRouterContext } from 'react-router-dom';
import { AlertCircle, ArrowUpCircle, ArrowUpLeft, Download, ExternalLink, Loader2 } from 'lucide-react';
import {
  desktop,
  isDesktop,
  RELEASES_URL,
  windowAction,
  type UpdatePhase,
  type UpdateProgress,
} from '@/lib/desktop';
import { describeUpdateProgress } from '@/lib/updateProgress';
import { useDesktopCurrentVersion, useDesktopUpdate } from '@/hooks/useDesktopUpdate';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

const POPOVER_WIDTH = 332;
const VIEWPORT_MARGIN = 12;

export function BellIcon({ className = 'h-[17px] w-[17px]' }: { className?: string }) {
  return (
    <svg className={className} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M6 8a6 6 0 1 1 12 0c0 7 3 9 3 9H3s3-2 3-9" />
      <path d="M10.3 21a1.9 1.9 0 0 0 3.4 0" />
    </svg>
  );
}

/** Minimize, maximize and close for the frameless desktop window. */
export const WindowControls = memo(function WindowControls({ height = 42 }: { height?: number }) {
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
});

function PopoverProgressBar({ text, percent }: { text: string; percent: number | null }) {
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
          <div className="h-full w-1/3 animate-pulse rounded-full bg-accent-ink" />
        ) : (
          <div className="h-full rounded-full bg-accent-ink transition-[width] duration-150" style={{ width: `${percent}%` }} />
        )}
      </div>
      <p className="mt-1.5 font-mono text-[11.5px] text-fg-dim">
        {text}
      </p>
    </div>
  );
}

function DesktopUpdateControl({ popout = false }: { popout?: boolean }) {
  const { status, deferred, error, install, defer, dismissError } = useDesktopUpdate();
  const inRouter = useInRouterContext();
  const [open, setOpen] = useState(false);
  const [popoverStyle, setPopoverStyle] = useState<CSSProperties>({});
  const [announcement, setAnnouncement] = useState('');
  const containerRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const popoverRef = useRef<HTMLDivElement>(null);
  const prevPhaseRef = useRef<UpdatePhase | null>(null);
  const dialogId = useId();
  const titleId = useId();

  const phase: UpdatePhase = status?.phase ?? 'idle';
  const version = status?.version?.trim() ?? '';
  const visible = Boolean(
    status &&
      status.enabled &&
      (phase === 'downloading' ||
        phase === 'installing' ||
        phase === 'error' ||
        (phase === 'ready' && Boolean(version))),
  );

  useEffect(() => {
    if (!visible && open) setOpen(false);
  }, [visible, open]);

  useEffect(() => {
    const prevPhase = prevPhaseRef.current;
    prevPhaseRef.current = phase;
    if (open) return;
    if (prevPhase !== null && prevPhase !== phase) {
      if (visible && phase === 'ready' && version) {
        setAnnouncement(tr('ui.titleBar.update.readyTitle', { version }));
      } else if (visible && phase === 'error') {
        setAnnouncement(tr('ui.titleBar.update.failed'));
      } else if (phase === 'idle') {
        setAnnouncement('');
      }
    }
  }, [phase, visible, version, open]);

  useLayoutEffect(() => {
    if (!open) return;
    const updatePosition = () => {
      const rect = triggerRef.current?.getBoundingClientRect();
      if (!rect) return;
      const vw = window.innerWidth || POPOVER_WIDTH + VIEWPORT_MARGIN * 2;
      const width = Math.min(POPOVER_WIDTH, Math.max(200, vw - VIEWPORT_MARGIN * 2));
      const idealLeft = rect.right - width;
      const left = Math.max(VIEWPORT_MARGIN, Math.min(idealLeft, vw - width - VIEWPORT_MARGIN));
      const top = Math.max(VIEWPORT_MARGIN, rect.bottom + 6);
      setPopoverStyle({ top, left, width });
    };
    updatePosition();
    window.addEventListener('resize', updatePosition);
    window.addEventListener('scroll', updatePosition, true);
    return () => {
      window.removeEventListener('resize', updatePosition);
      window.removeEventListener('scroll', updatePosition, true);
    };
  }, [open]);

  useEffect(() => {
    if (open) {
      popoverRef.current?.focus();
    }
  }, [open]);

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
      const target = e.target as Node;
      if (containerRef.current?.contains(target) || popoverRef.current?.contains(target)) return;
      setOpen(false);
    };
    document.addEventListener('keydown', onKeyDown);
    document.addEventListener('mousedown', onMouseDown);
    return () => {
      document.removeEventListener('keydown', onKeyDown);
      document.removeEventListener('mousedown', onMouseDown);
    };
  }, [open]);

  const handleFocusLeave = (e: ReactFocusEvent<HTMLDivElement>) => {
    const next = e.relatedTarget as Node | null;
    if (next && !containerRef.current?.contains(next) && !popoverRef.current?.contains(next)) {
      setOpen(false);
    }
  };

  const liveRegion = (
    <span className="sr-only" aria-live="polite">
      {announcement}
    </span>
  );

  if (!visible || !status) {
    return (
      <>
        {liveRegion}
      </>
    );
  }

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

  const describedProgress = progressPayload ? describeUpdateProgress(progressPayload) : null;
  const progressText =
    describedProgress && phase === 'installing' && !version
      ? tr('ui.titleBar.update.installing')
      : describedProgress?.text ?? '';
  const downloadPercent = phase === 'downloading' && describedProgress ? describedProgress.percent : null;

  let pillLabel = '';
  let pillClass = cn(
    'relative inline-flex h-[22px] items-center gap-1.5 overflow-hidden rounded-full px-2.5 text-[11.5px] leading-none transition-colors',
    popout ? 'max-w-[160px] sm:max-w-[220px]' : 'max-w-[220px]',
  );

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
  const footerLinkClass =
    'text-[11.5px] font-medium text-fg-dim underline-offset-2 hover:text-fg hover:underline';
  const settingsFooter = popout ? (
    <div className="mt-2.5 flex justify-end border-t border-line pt-2">
      <button
        type="button"
        onClick={() => {
          void desktop.showMain('/settings/desktop').catch(() => {});
          setOpen(false);
        }}
        className={footerLinkClass}
      >
        {tr('ui.titleBar.update.settingsLink')}
      </button>
    </div>
  ) : inRouter ? (
    <div className="mt-2.5 flex justify-end border-t border-line pt-2">
      <Link
        to="/settings/desktop"
        onClick={() => setOpen(false)}
        className={footerLinkClass}
      >
        {tr('ui.titleBar.update.settingsLink')}
      </Link>
    </div>
  ) : null;

  const popoverNode = open ? (
    <div
      ref={popoverRef}
      id={dialogId}
      role="dialog"
      aria-labelledby={titleId}
      tabIndex={-1}
      style={popoverStyle}
      onBlur={handleFocusLeave}
      className="fixed z-[60] max-w-[calc(100vw-24px)] select-text rounded-xl border border-line bg-panel p-3.5 text-fg shadow-panel outline-none"
    >
      {phase === 'downloading' && (
        <>
          <h2 id={titleId} className="text-[13.5px] font-semibold leading-snug text-fg">
            {version
              ? tr('ui.titleBar.update.downloadingTitle', { version })
              : tr('ui.titleBar.update.downloading')}
          </h2>
          {describedProgress && (
            <PopoverProgressBar text={progressText} percent={describedProgress.percent} />
          )}
          <p className="mt-2.5 text-[12px] leading-relaxed text-fg-dim">
            {tr('ui.titleBar.update.downloadingNote')}
          </p>
          {settingsFooter}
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
            <div className="mt-2.5 max-h-36 overflow-y-auto whitespace-pre-wrap break-words rounded-md border border-line bg-panel-2/60 px-2.5 py-2 text-[12px] leading-relaxed text-fg-dim">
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
                triggerRef.current?.focus();
              }}
              className="inline-flex h-8 items-center justify-center rounded-md border border-line bg-panel-2 px-3 text-[12.5px] font-medium text-fg transition hover:bg-bg"
            >
              {tr('ui.titleBar.update.later')}
            </button>
          </div>
          {settingsFooter}
        </>
      )}

      {phase === 'installing' && (
        <>
          <h2 id={titleId} className="text-[13.5px] font-semibold leading-snug text-fg">
            {version
              ? tr('ui.titleBar.update.installingTitle', { version })
              : tr('ui.titleBar.update.installing')}
          </h2>
          {describedProgress && (
            <PopoverProgressBar text={progressText} percent={describedProgress.percent} />
          )}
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
            className="mt-2 max-h-36 overflow-y-auto break-words rounded-md border border-danger/35 bg-danger/10 px-2.5 py-2 text-[12px] leading-relaxed text-danger-ink"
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
              onClick={() => void desktop.openExternal(RELEASES_URL).catch(() => {})}
              className="inline-flex items-center gap-1 text-[11.5px] font-medium text-fg-dim underline-offset-2 hover:text-fg hover:underline"
            >
              <span>{tr('ui.titleBar.update.openReleases')}</span>
              <ExternalLink size={11} aria-hidden />
            </button>
          </div>
        </>
      )}
    </div>
  ) : null;

  return (
    <>
      {liveRegion}
      <div
        ref={containerRef}
        onBlur={handleFocusLeave}
        className="relative mr-1.5 flex flex-none items-center"
      >
        <button
          ref={triggerRef}
          type="button"
          aria-haspopup="dialog"
          aria-expanded={open}
          aria-controls={open ? dialogId : undefined}
          onClick={() => setOpen((v) => !v)}
          className={pillClass}
        >
          {phase === 'ready' && !deferred && <ArrowUpCircle size={12} className="flex-none" aria-hidden />}
          {phase === 'ready' && deferred && <span className="h-1.5 w-1.5 flex-none rounded-full bg-accent-ink" aria-hidden />}
          {phase === 'downloading' && <Download size={12} className="flex-none text-fg-dim" aria-hidden />}
          {phase === 'installing' && <Loader2 size={12} className="flex-none animate-spin text-accent-ink" aria-hidden />}
          {phase === 'error' && <AlertCircle size={12} className="flex-none" aria-hidden />}
          <span className="truncate">{pillLabel}</span>
          {phase === 'downloading' && downloadPercent !== null && (
            <span
              aria-hidden
              className="pointer-events-none absolute bottom-0 left-0 h-[2px] bg-accent-ink transition-[width] duration-150"
              style={{ width: `${downloadPercent}%` }}
            />
          )}
        </button>

        {popoverNode && (typeof document !== 'undefined' ? createPortal(popoverNode, document.body) : popoverNode)}
      </div>
    </>
  );
}

/**
 * The desktop app's window frame: a slim drag handle with the app title,
 * current version, auto-update pill/popover, and window controls. The web app
 * has no top bar; search, notifications and settings live in the sidebar.
 */
export default function TitleBar({ popout = false, mainPath }: { popout?: boolean; mainPath?: string } = {}) {
  const currentVersion = useDesktopCurrentVersion();
  if (!isDesktop()) return null;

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
            onClick={() => void desktop.showMain(mainPath).catch(() => {})}
            className="inline-flex h-6 min-w-0 shrink items-center gap-1 rounded px-2 text-[11.5px] text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg"
          >
            <ArrowUpLeft size={12} className="flex-none" aria-hidden />
            <span className="truncate">{tr('ui.titleBar.openInMainWindow')}</span>
          </button>
        )}
      </div>
      <div className="flex flex-none items-center">
        <DesktopUpdateControl popout={popout} />
        <WindowControls height={32} />
      </div>
    </header>
  );
}
