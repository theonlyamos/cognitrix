import { useEffect, useRef, useState } from 'react';
import { openViewer } from '@/lib/sandbox';
import { usePageVisible } from '@/hooks/usePageVisible';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

const DEFAULT_IDLE_TIMEOUT_MS = 5 * 60 * 1000;
const RETRY_DELAYS_MS = [5_000, 10_000, 20_000, 40_000, 60_000];

/** A small, view-only live picture of one agent desktop. Clicking it opens
 *  the full computer panel; nothing typed or clicked here reaches the desktop. */
export function ComputerPreview({ desktop, label, onOpen, className, idleTimeoutMs = DEFAULT_IDLE_TIMEOUT_MS }: {
  /** Desktop name (see desktopName in lib/sandbox). */
  desktop: string;
  /** Whose screen it is, for screen readers. */
  label: string;
  onOpen: () => void;
  className?: string;
  /** View-only idle pause timeout in ms (defaults to 5 minutes; non-finite or <= 0 disables it). */
  idleTimeoutMs?: number;
}) {
  const containerRef = useRef<HTMLDivElement>(null);
  const screenRef = useRef<HTMLDivElement>(null);
  const pageVisible = usePageVisible();
  const [inView, setInView] = useState(() => typeof IntersectionObserver === 'undefined');
  const [idlePaused, setIdlePaused] = useState(false);
  const active = pageVisible && inView && !idlePaused;
  const [state, setState] = useState<'connecting' | 'live' | 'closed' | 'paused'>(() => (active ? 'connecting' : 'paused'));
  const [attempt, setAttempt] = useState(0);
  const retryCountRef = useRef(0);

  useEffect(() => {
    setIdlePaused(false);
    retryCountRef.current = 0;
  }, [desktop]);

  useEffect(() => {
    if (typeof IntersectionObserver === 'undefined') {
      setInView(true);
      return;
    }
    const el = containerRef.current;
    if (!el) return;
    const observer = new IntersectionObserver((entries) => {
      const entry = entries[entries.length - 1];
      if (entry) setInView(entry.isIntersecting);
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

  // Pause view-only preview connections after inactivity so hosted sandboxes can sleep cleanly.
  useEffect(() => {
    if (!pageVisible || !inView || idlePaused || !Number.isFinite(idleTimeoutMs) || idleTimeoutMs <= 0) return;
    const container = containerRef.current;
    if (!container) return;
    let lastActivity = Date.now();
    let timer = 0;
    const schedule = (delay: number) => {
      window.clearTimeout(timer);
      timer = window.setTimeout(() => {
        const remaining = idleTimeoutMs - (Date.now() - lastActivity);
        if (remaining > 0) {
          schedule(remaining);
        } else {
          setIdlePaused(true);
        }
      }, delay);
    };
    const markActive = () => {
      lastActivity = Date.now();
    };
    schedule(idleTimeoutMs);
    container.addEventListener('pointerdown', markActive);
    container.addEventListener('pointermove', markActive);
    container.addEventListener('keydown', markActive);
    container.addEventListener('wheel', markActive, { passive: true });
    return () => {
      window.clearTimeout(timer);
      container.removeEventListener('pointerdown', markActive);
      container.removeEventListener('pointermove', markActive);
      container.removeEventListener('keydown', markActive);
      container.removeEventListener('wheel', markActive);
    };
  }, [pageVisible, inView, idlePaused, idleTimeoutMs]);

  useEffect(() => {
    if (!active) {
      retryCountRef.current = 0;
      setState('paused');
      return;
    }
    let rfb: import('@novnc/novnc/lib/rfb').default | null = null;
    let cancelled = false;
    setState('connecting');
    (async () => {
      try {
        const [{ default: RFB }, viewer] = await Promise.all([import('@novnc/novnc/lib/rfb'), openViewer(desktop)]);
        if (cancelled || !screenRef.current) return;
        rfb = new RFB(screenRef.current, viewer.url, { credentials: { password: viewer.password }, wsProtocols: ['binary'] });
        rfb.viewOnly = true;
        rfb.scaleViewport = true;
        rfb.background = 'transparent';
        rfb.addEventListener('connect', () => {
          if (!cancelled) {
            retryCountRef.current = 0;
            setState('live');
          }
        });
        rfb.addEventListener('disconnect', () => { if (!cancelled) setState('closed'); });
      } catch {
        if (!cancelled) setState('closed');
      }
    })();
    return () => {
      cancelled = true;
      rfb?.disconnect();
    };
  }, [desktop, attempt, active]);

  // A dropped picture retries with capped exponential backoff instead of polling forever.
  useEffect(() => {
    if (!active || state !== 'closed') return;
    if (retryCountRef.current >= RETRY_DELAYS_MS.length) return;
    const delay = RETRY_DELAYS_MS[retryCountRef.current];
    const timer = window.setTimeout(() => {
      retryCountRef.current += 1;
      setAttempt((n) => n + 1);
    }, delay);
    return () => window.clearTimeout(timer);
  }, [active, state, attempt]);

  // Someone pointing at or focusing a preview that paused while idle (or gave up
  // retrying) is watching again: bring the picture back. A touch is a tap on the
  // open button, which unmounts the preview right after: waking on it (or on the
  // focus the tap moves) would only start a viewer request the panel then drops,
  // so touch users resume by opening the panel instead.
  const retriesExhausted = state === 'closed' && retryCountRef.current >= RETRY_DELAYS_MS.length;
  useEffect(() => {
    if (!pageVisible || !inView || (!idlePaused && !retriesExhausted)) return;
    const container = containerRef.current;
    if (!container) return;
    let touched = false;
    const wake = () => {
      retryCountRef.current = 0;
      if (idlePaused) setIdlePaused(false);
      else setAttempt((n) => n + 1);
    };
    const onPointer = (e: PointerEvent) => {
      touched = e.pointerType === 'touch';
      if (!touched) wake();
    };
    const onFocus = () => {
      if (touched) touched = false;
      else wake();
    };
    container.addEventListener('pointermove', onPointer);
    container.addEventListener('pointerdown', onPointer);
    container.addEventListener('focusin', onFocus);
    return () => {
      container.removeEventListener('pointermove', onPointer);
      container.removeEventListener('pointerdown', onPointer);
      container.removeEventListener('focusin', onFocus);
    };
  }, [pageVisible, inView, idlePaused, retriesExhausted]);

  return (
    <div ref={containerRef} className={cn('group relative aspect-[16/10] w-full overflow-hidden rounded-lg border border-line bg-[#1d2126]', className)}>
      {/* The picture is under the button, so every click opens the panel. */}
      <div ref={screenRef} aria-hidden className="pointer-events-none absolute inset-0" data-computer-preview />
      <button
        type="button"
        onClick={onOpen}
        aria-label={tr('ui.computerPreview.openLabelSComputer', { label })}
        title={tr('ui.computerPreview.openTheComputer')}
        className="absolute inset-0 grid place-items-center bg-black/0 text-[12.5px] font-medium text-white transition-colors hover:bg-black/45 focus-visible:bg-black/45"
      >
        <span className="rounded-md border border-white/50 px-2.5 py-1 opacity-0 transition-opacity group-hover:opacity-100 group-focus-within:opacity-100">
          {tr('ui.computerPreview.openComputer')}
        </span>
      </button>
      <span className="pointer-events-none absolute left-1.5 top-1.5 inline-flex items-center gap-1.5 rounded bg-black/60 px-1.5 py-0.5 font-mono text-[9.5px] tracking-[0.1em] text-white">
        <span className={cn('h-1.5 w-1.5 rounded-full', state === 'live' ? 'bg-accent' : state === 'paused' ? 'bg-white/35' : 'bg-white/50')} />
        {state === 'live'
          ? tr('ui.computerPreview.live')
          : state === 'connecting'
            ? tr('ui.computerPreview.connecting')
            : state === 'paused'
              ? tr('ui.computerPreview.paused')
              : retriesExhausted
                ? tr('ui.computerPreview.offline')
                : tr('ui.computerPreview.reconnecting')}
      </span>
    </div>
  );
}
