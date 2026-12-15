import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { errorMessage } from '@/lib/api';
import { cn } from '@/lib/utils';
import { buttonClass, primaryButtonClass, quietButtonClass } from '@/components/settings/ui';
import {
  desktopName, handBack, openViewer, resetSandbox, sandboxStatus, startTeaching, stopTeaching, takeOver, updateSandbox, wakeSandbox,
  type SandboxDesktop, type SandboxStatus, type TaughtStep,
} from '@/lib/sandbox';
import { TeachLive, TeachReview } from '@/components/TeachTask';
import { usePageVisible } from '@/hooks/usePageVisible';
import { tr } from '@/lib/i18n';

interface PanelAgent {
  id: string;
  name: string;
}

/** The agents' sandboxed computer: one desktop per agent, watched live, with
 *  Take over / Hand back. While a person has control the agent waits and
 *  sees nothing of what they do. */
export function ComputerPanel({
  agents, focusAgentId, focusDesktop, requestedDesktop, desktopLabels, desktopAgents, takeOverRequest, onTakeOverStarted, onClose, onBack, idleTimeoutMs,
}: {
  agents: PanelAgent[];
  focusAgentId?: string | null;
  /** Show this desktop first when it runs (the chat's own, such as a project's shared one); wins over focusAgentId. */
  focusDesktop?: string | null;
  /** The person asked for this desktop (Open on a preview): show it, or say it's gone, never another one instead. */
  requestedDesktop?: string | null;
  /** Names for desktops that aren't one agent's, such as a project's shared computer. */
  desktopLabels?: Record<string, string>;
  /** The agent working on a desktop that isn't named after it (a project's shared one), for Teach a task. */
  desktopAgents?: Record<string, string>;
  /** An agent asked you to take over (Take over on its card): open this desktop with you in control. */
  takeOverRequest?: { desktop: string; at: number } | null;
  /** Called once that take over has been started, so it isn't repeated. */
  onTakeOverStarted?: () => void;
  onClose: () => void;
  /** Beside a chat with its side panel open: go back to that panel. */
  onBack?: () => void;
  /** Optional view-only idle pause timeout in ms (defaults to 5 minutes). */
  idleTimeoutMs?: number;
}) {
  const [status, setStatus] = useState<SandboxStatus | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [error, setError] = useState('');
  const [panelIdlePaused, setPanelIdlePaused] = useState(false);
  const pageVisible = usePageVisible();
  // Stays false on tab return or idle resume until sandboxStatus() refreshes, so openViewer
  // never races a sleeping or stopped sandbox.
  const [statusVerified, setStatusVerified] = useState(pageVisible);

  /** Refreshes the status; true only when sandboxStatus() answered. */
  const load = useCallback(async (): Promise<boolean> => {
    try {
      setStatus(await sandboxStatus());
      return true;
    } catch (err) {
      setError(errorMessage(err, tr('ui.computerPanel.couldnTReachTheAgents')));
      return false;
    }
  }, []);

  useEffect(() => {
    if (!pageVisible || panelIdlePaused) {
      setStatusVerified(false);
      return;
    }
    let live = true;
    // Verified only by a status that actually arrived: after a failed read the
    // screen stays paused until a later poll succeeds.
    const refresh = () => void load().then((ok) => {
      if (live && ok) setStatusVerified(true);
    });
    refresh();
    const timer = window.setInterval(refresh, 4000);
    return () => {
      live = false;
      window.clearInterval(timer);
    };
  }, [load, pageVisible, panelIdlePaused]);

  const desktops = useMemo(() => status?.desktops ?? [], [status]);
  const focusName = focusDesktop || (focusAgentId ? desktopName(focusAgentId) : null);
  // The person chose the shown desktop (a tab, Open on a preview, an agent's
  // take-over request): it stays shown, and if it stops the panel says so
  // instead of switching to another desktop.
  const [chosen, setChosen] = useState(false);
  const choose = useCallback((name: string) => { setSelected(name); setChosen(true); }, []);
  // Each request is taken once, so a later tab pick isn't undone.
  const takenRequest = useRef<string | null>(null);
  useEffect(() => {
    if (!requestedDesktop || takenRequest.current === requestedDesktop) return;
    takenRequest.current = requestedDesktop;
    choose(requestedDesktop);
  }, [requestedDesktop, choose]);
  useEffect(() => {
    if (chosen) return;
    if (selected && desktops.some((d) => d.name === selected)) return;
    const pick = desktops.find((d) => d.name === focusName) ?? desktops[0];
    if (pick) setSelected(pick.name);
  }, [desktops, focusName, selected, chosen]);
  // Show the desktop an agent asked you to take over.
  const takeOverName = takeOverRequest?.desktop ?? null;
  useEffect(() => {
    if (takeOverName && desktops.some((d) => d.name === takeOverName)) choose(takeOverName);
  }, [desktops, takeOverName, choose]);

  const label = (d: SandboxDesktop) => desktopLabels?.[d.name]
    ?? agents.find((a) => desktopName(a.id) === d.name)?.name ?? (d.name === 'main' ? 'Shared' : d.name);
  const agentIdOf = (d: SandboxDesktop) => desktopAgents?.[d.name] ?? agents.find((a) => desktopName(a.id) === d.name)?.id ?? null;
  const current = desktops.find((d) => d.name === selected) ?? null;
  const currentName = current?.name ?? null;
  useEffect(() => {
    setPanelIdlePaused(false);
  }, [currentName]);
  // The chosen desktop has stopped (or never started): say so, and offer the others.
  const gone = chosen && !!selected && !!status && !current;

  // Expand fills the app window; Full screen then takes the whole monitor.
  // On a phone the panel already fills the window, so Expand goes straight to
  // full screen and asks to turn sideways.
  const rootRef = useRef<HTMLElement>(null);
  const [expanded, setExpanded] = useState(false);
  const fullscreen = useFullscreen(rootRef);

  const enterFullscreen = useCallback(async () => {
    const el = rootRef.current;
    if (!el?.requestFullscreen) return;
    try {
      await el.requestFullscreen();
      if (isPhone()) await (screen.orientation as ScreenOrientation & { lock?: (o: string) => Promise<void> }).lock?.('landscape');
    } catch {
      // Full screen or turning sideways can be refused; the expanded view still works.
    }
  }, []);

  const expand = useCallback(() => {
    setExpanded(true);
    if (isPhone()) void enterFullscreen();
  }, [enterFullscreen]);

  const collapse = useCallback(() => {
    if (document.fullscreenElement) void document.exitFullscreen().catch(() => {});
    setExpanded(false);
  }, []);

  const toggleFullscreen = useCallback(() => {
    if (document.fullscreenElement) void document.exitFullscreen().catch(() => {});
    else void enterFullscreen();
  }, [enterFullscreen]);

  // Esc collapses, except while you're in control: then keys go to the desktop.
  const inControl = useRef(false);
  const onControl = useCallback((held: boolean) => { inControl.current = held; }, []);
  useEffect(() => {
    if (!expanded) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape' || document.fullscreenElement) return;
      if (inControl.current) return;
      collapse();
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [expanded, collapse]);

  useEffect(() => () => {
    if (document.fullscreenElement && document.fullscreenElement === rootRef.current) void document.exitFullscreen().catch(() => {});
  }, []);

  const closeButton = (
    <button type="button" className={iconButtonClass} onClick={onClose} aria-label={tr('ui.computerPanel.closeTheAgentsComputer')} title={tr('ui.computerPanel.close')}>
      <CloseIcon />
    </button>
  );
  const tabs = (desktops.length > 1 || (gone && desktops.length > 0)) && (
    <DesktopTabs desktops={desktops} selected={selected} label={label} onSelect={choose} />
  );
  const oneBar = expanded && !!current;

  return (
    <section
      ref={rootRef}
      aria-label={tr('ui.computerPanel.agentsComputer')}
      data-view={fullscreen ? 'fullscreen' : expanded ? 'expanded' : 'docked'}
      className={cn(
        'flex min-h-0 flex-col bg-panel',
        expanded ? 'fixed inset-0 z-50 pb-safe pt-safe px-safe' : 'h-full',
      )}
    >
      {!oneBar && (
        <header className="flex flex-none items-center gap-1 border-b border-line px-3 py-2">
          {onBack && !expanded && (
            <button type="button" onClick={onBack} className="-ml-1 mr-1 inline-flex h-9 flex-none items-center gap-1 rounded-lg px-2 font-mono text-[11.5px] text-fg-dim hover:bg-panel-2 hover:text-fg md:h-8">
              <span aria-hidden>‹</span>{' '}{tr('ui.computerPanel.thisChat')}
            </button>
          )}
          <div className="mr-auto flex min-w-0 items-center gap-2">
            <h2 className="flex-none text-[13px] font-semibold">{tr('ui.computerPanel.agentsComputer')}</h2>
            {status?.running && status.tailnet && (
              <span
                title={status.tailnet.dns || status.tailnet.name}
                className="truncate rounded-full border border-line px-2 py-0.5 font-mono text-[10.5px] text-fg-dim"
              >
                {status.tailnet.online ? tr('ui.computerPanel.onYourTailnet') : tr('ui.computerPanel.joiningYourTailnet')}
              </span>
            )}
          </div>
          {status?.running && status.update_available && <UpdateButton onDone={load} />}
          {status?.running && <ResetButton onDone={load} />}
          {expanded ? (
            <button type="button" className={buttonClass} onClick={collapse} title={tr('ui.computerPanel.collapseEsc')}>
              <CollapseIcon /><span className="ml-1.5">{tr('ui.computerPanel.collapse')}</span>
            </button>
          ) : (
            <button type="button" className={buttonClass} onClick={expand} title={tr('ui.computerPanel.expand')}>
              <ExpandIcon /><span className="ml-1.5">{tr('ui.computerPanel.expand')}</span>
            </button>
          )}
          {closeButton}
        </header>
      )}

      {!oneBar && tabs && (
        <div className="flex-none border-b border-line px-2 py-1.5">{tabs}</div>
      )}

      <div className="min-h-0 flex-1 overflow-hidden">
        {error && !status && <p role="alert" className="p-4 text-[12.5px] text-fg-dim">{error}</p>}
        {status && !status.enabled && (
          <p className="p-4 text-[12.5px] leading-relaxed text-fg-dim">
            {tr('ui.computerPanel.theSandboxedComputerIsOff')}{' '}<code>COGNITRIX_COMPUTER_SANDBOX=docker</code>{' '}{tr('ui.computerPanel.needsDocker')}
          </p>
        )}
        {status?.enabled && gone && !status.asleep && (
          <p role="status" className="p-4 text-[12.5px] leading-relaxed text-fg-dim">
            {tr('ui.computerPanel.desktopGone', { name: desktopLabels?.[selected!] ?? agents.find((a) => desktopName(a.id) === selected)?.name ?? selected! })}
            {desktops.length > 0 && <>{' '}{tr('ui.computerPanel.pickAnotherDesktop')}</>}
          </p>
        )}
        {status?.enabled && !current && status.asleep && !status.error && <AsleepNote desktop={selected ?? focusName} onWoken={load} />}
        {status?.enabled && !current && !gone && !(status.asleep && !status.error) && (
          <p className="p-4 text-[12.5px] leading-relaxed text-fg-dim">
            {status.error || tr('ui.computerPanel.nothingToShowYetThe')}
          </p>
        )}
        {current && (
          <DesktopScreen
            key={current.name}
            desktop={current}
            agentName={label(current)}
            agentId={agentIdOf(current)}
            onChange={load}
            onControl={onControl}
            onIdlePauseChange={setPanelIdlePaused}
            pageVisible={pageVisible && statusVerified}
            takeOverNow={takeOverName === current.name ? takeOverRequest?.at ?? null : null}
            onTakeOverStarted={onTakeOverStarted}
            panelRef={rootRef}
            idleTimeoutMs={idleTimeoutMs}
            view={fullscreen && !isPhone() ? 'fullscreen' : expanded ? 'expanded' : 'docked'}
            leading={oneBar && (
              <>
                <button type="button" className={buttonClass} onClick={collapse} title={tr('ui.computerPanel.collapseEsc')} aria-label={tr('ui.computerPanel.collapse')}>
                  <CollapseIcon /><span className="ml-1.5 max-md:hidden side:hidden">{tr('ui.computerPanel.collapse')}</span>
                </button>
                <h2 className="text-[13px] font-semibold max-md:hidden side:hidden">{tr('ui.computerPanel.agentsComputer')}</h2>
                {desktops.length > 1 && (
                  <>
                    <div className="min-w-0 max-md:hidden side:hidden">{tabs}</div>
                    <DesktopSelect desktops={desktops} selected={selected} label={label} onSelect={choose} className="md:hidden side:block side:max-w-[84px] side:px-1 side:text-[11.5px]" />
                  </>
                )}
              </>
            )}
            trailing={oneBar && (
              <>
                <button
                  type="button"
                  className={cn(iconButtonClass, 'border border-line max-md:hidden side:hidden')}
                  onClick={toggleFullscreen}
                  aria-label={fullscreen ? tr('ui.computerPanel.exitFullScreen') : tr('ui.computerPanel.fullScreen')}
                  title={fullscreen ? tr('ui.computerPanel.exitFullScreenEsc') : tr('ui.computerPanel.fullScreen')}
                >
                  {fullscreen ? <ExitFullscreenIcon /> : <FullscreenIcon />}
                </button>
                {!fullscreen && closeButton}
              </>
            )}
          />
        )}
      </div>
    </section>
  );
}

const iconButtonClass = 'inline-flex h-9 w-9 flex-none items-center justify-center rounded-lg text-fg-dim hover:bg-panel-2 hover:text-fg md:h-8 md:w-8';

function isPhone() {
  return typeof window !== 'undefined'
    && !!window.matchMedia?.('(max-width: 767px), (orientation: landscape) and (max-height: 500px)').matches;
}

/** Whether `ref` is the element shown full screen right now. */
function useFullscreen(ref: React.RefObject<HTMLElement>) {
  const [on, setOn] = useState(false);
  useEffect(() => {
    const sync = () => setOn(!!ref.current && document.fullscreenElement === ref.current);
    document.addEventListener('fullscreenchange', sync);
    return () => document.removeEventListener('fullscreenchange', sync);
  }, [ref]);
  return on;
}

function DesktopTabs({ desktops, selected, label, onSelect }: {
  desktops: SandboxDesktop[];
  selected: string | null;
  label: (d: SandboxDesktop) => string;
  onSelect: (name: string) => void;
}) {
  return (
    <div role="tablist" aria-label={tr('ui.computerPanel.agentDesktops')} className="flex gap-1 overflow-x-auto">
      {desktops.map((d) => (
        <button
          key={d.name}
          role="tab"
          type="button"
          aria-selected={d.name === selected}
          onClick={() => onSelect(d.name)}
          className={cn('flex-none rounded-md px-2.5 py-1 text-[12px]', d.name === selected ? 'bg-panel-2 font-medium text-fg' : 'text-fg-dim hover:bg-panel-2')}
        >
          {label(d)}
          {d.held_by && <span className="ml-1.5 text-[10.5px] text-accent-ink">{tr('ui.computerPanel.you')}</span>}
        </button>
      ))}
    </div>
  );
}

/** The desktop picker where tabs don't fit (an expanded phone screen). */
function DesktopSelect({ desktops, selected, label, onSelect, className }: {
  desktops: SandboxDesktop[];
  selected: string | null;
  label: (d: SandboxDesktop) => string;
  onSelect: (name: string) => void;
  className?: string;
}) {
  return (
    <select
      aria-label={tr('ui.computerPanel.agentDesktop')}
      value={selected ?? ''}
      onChange={(e) => onSelect(e.target.value)}
      className={cn('h-9 max-w-[9rem] rounded-lg border border-line bg-panel px-2 text-[12.5px] text-fg', className)}
    >
      {desktops.map((d) => <option key={d.name} value={d.name}>{label(d)}</option>)}
    </select>
  );
}

type View = 'docked' | 'expanded' | 'fullscreen';

const DEFAULT_IDLE_TIMEOUT_MS = 5 * 60 * 1000;

function DesktopScreen({ desktop, agentName, agentId, onChange, onControl, onIdlePauseChange, pageVisible, takeOverNow, onTakeOverStarted, panelRef, idleTimeoutMs = DEFAULT_IDLE_TIMEOUT_MS, view, leading, trailing }: {
  desktop: SandboxDesktop;
  agentName: string;
  agentId?: string | null;
  onChange: () => void;
  /** Set when the agent's request asks you to take over this desktop now. */
  takeOverNow?: number | null;
  onTakeOverStarted?: () => void;
  /** Told whether you have control, so the panel leaves Esc to the desktop. */
  onControl?: (held: boolean) => void;
  /** Told whether view-only idle pause is active, so the panel stops polling status while idle. */
  onIdlePauseChange?: (paused: boolean) => void;
  /** Whether the tab is visible and status has refreshed after tab return. */
  pageVisible: boolean;
  /** Outer panel element used to observe user activity for view-only idle pause. */
  panelRef?: React.RefObject<HTMLElement>;
  /** View-only idle pause timeout in ms (defaults to 5 minutes; non-finite or <= 0 disables it). */
  idleTimeoutMs?: number;
  view: View;
  /** Expanded: the panel's own controls, put in this desktop's one bar. */
  leading?: ReactNode;
  trailing?: ReactNode;
}) {
  const containerRef = useRef<HTMLDivElement>(null);
  const screenRef = useRef<HTMLDivElement>(null);
  const [control, setControl] = useState<string | null>(null); // full password while you have control
  useEffect(() => {
    onControl?.(control !== null);
    return () => onControl?.(false);
  }, [control, onControl]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [attempt, setAttempt] = useState(0);
  // Teach a task: recording while you have control, then the review.
  const [teaching, setTeaching] = useState(false);
  const [taught, setTaught] = useState<TaughtStep[] | null>(null);
  const [idlePaused, setIdlePaused] = useState(false);

  const heldByYou = control !== null;
  const interactive = heldByYou || teaching;
  const effectiveIdlePaused = !interactive && idlePaused;
  useEffect(() => {
    onIdlePauseChange?.(effectiveIdlePaused);
    return () => onIdlePauseChange?.(false);
  }, [effectiveIdlePaused, onIdlePauseChange]);
  const shouldPause = !interactive && (idlePaused || !pageVisible);
  const [state, setState] = useState<'connecting' | 'live' | 'closed' | 'paused'>(() => (shouldPause ? 'paused' : 'connecting'));

  // Pause view-only connections after a period of inactivity on the panel so
  // hosted sandboxes can sleep cleanly when nobody is watching.
  useEffect(() => {
    if (interactive || idlePaused || !pageVisible || !Number.isFinite(idleTimeoutMs) || idleTimeoutMs <= 0) return;
    const container = panelRef?.current ?? containerRef.current;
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
  }, [interactive, idlePaused, pageVisible, idleTimeoutMs, panelRef]);

  useEffect(() => {
    if (shouldPause) {
      setState('paused');
      return;
    }
    let rfb: import('@novnc/novnc/lib/rfb').default | null = null;
    let cancelled = false;
    setState('connecting');
    (async () => {
      try {
        const [{ default: RFB }, viewer] = await Promise.all([import('@novnc/novnc/lib/rfb'), openViewer(desktop.name)]);
        if (cancelled) return;
        if (!screenRef.current) {
          // Nowhere to draw: settle instead of showing "connecting" forever.
          setState('closed');
          return;
        }
        rfb = new RFB(screenRef.current, viewer.url, { credentials: { password: control ?? viewer.password }, wsProtocols: ['binary'] });
        rfb.viewOnly = !control;
        rfb.scaleViewport = true;
        rfb.background = 'transparent';
        rfb.addEventListener('connect', () => {
          if (!cancelled) {
            setError('');
            setState('live');
          }
        });
        rfb.addEventListener('disconnect', () => { if (!cancelled) setState('closed'); });
      } catch (err) {
        if (!cancelled) {
          setState('closed');
          setError(errorMessage(err, tr('ui.computerPanel.couldnTOpenTheScreen')));
        }
      }
    })();
    return () => {
      cancelled = true;
      rfb?.disconnect();
    };
  }, [desktop.name, control, attempt, shouldPause]);

  // Closing the panel while in control hands the desktop back, so the agent
  // isn't left waiting.
  const controlRef = useRef<string | null>(null);
  controlRef.current = control;
  const teachingRef = useRef(false);
  teachingRef.current = teaching;
  useEffect(() => () => {
    if (teachingRef.current) void stopTeaching(desktop.name).catch(() => {});
    else if (controlRef.current) void handBack(desktop.name).catch(() => {});
  }, [desktop.name]);

  const heldElsewhere = !heldByYou && !!desktop.held_by;

  // Take over on the agent's request, once.
  const takeRef = useRef<(() => Promise<void>) | null>(null);
  useEffect(() => {
    if (!takeOverNow) return;
    onTakeOverStarted?.();
    if (control === null && !teaching) void takeRef.current?.();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [takeOverNow]);

  async function take() {
    setBusy(true);
    setError('');
    try {
      const password = await takeOver(desktop.name);
      setIdlePaused(false);
      setControl(password);
      onChange();
    } catch (err) {
      setError(errorMessage(err, tr('ui.computerPanel.couldnTTakeOver')));
    } finally {
      setBusy(false);
    }
  }

  takeRef.current = take;

  async function teach() {
    setBusy(true);
    setError('');
    try {
      const password = await startTeaching(desktop.name);
      setIdlePaused(false);
      setControl(password);
      setTeaching(true);
      onChange();
    } catch (err) {
      setError(errorMessage(err, tr('ui.computerPanel.couldnTStartRecording')));
    } finally {
      setBusy(false);
    }
  }

  async function finishTeaching(keep: boolean) {
    setBusy(true);
    setError('');
    try {
      const got = await stopTeaching(desktop.name);
      setTeaching(false);
      setControl(null);
      if (keep) setTaught(got.steps);
      onChange();
    } catch (err) {
      setError(errorMessage(err, tr('ui.computerPanel.couldnTStopRecording')));
    } finally {
      setBusy(false);
    }
  }

  async function giveBack() {
    if (teaching) {
      await finishTeaching(true);
      return;
    }
    setBusy(true);
    setError('');
    try {
      await handBack(desktop.name);
      setControl(null);
      onChange();
    } catch (err) {
      setError(errorMessage(err, tr('ui.computerPanel.couldnTHandBack')));
    } finally {
      setBusy(false);
    }
  }

  const barVisible = useAutoHide(view === 'fullscreen');
  const statusText = teaching
    ? tr('ui.computerPanel.statusRecording', { agentName })
    : heldByYou
    ? tr('ui.computerPanel.statusInControl', { agentName })
    : heldElsewhere
      ? tr('ui.computerPanel.statusHeldBy', { holder: desktop.held_by ?? '', agentName })
      : tr(
        state === 'live' ? 'ui.computerPanel.statusDesktop'
          : state === 'connecting' ? 'ui.computerPanel.statusDesktopConnecting'
            : state === 'paused' ? 'ui.computerPanel.statusDesktopPaused'
              : 'ui.computerPanel.statusDesktopDisconnected',
        { agentName },
      );
  const actions = (
    <>
      {state === 'closed' && (
        <button
          type="button"
          className={quietButtonClass}
          onClick={() => {
            setError('');
            setAttempt((n) => n + 1);
          }}
        >
          {tr('ui.computerPanel.reconnect')}
        </button>
      )}
      {teaching ? (
        <>
          <button type="button" className={quietButtonClass} disabled={busy} onClick={() => void finishTeaching(false)}>{tr('ui.computerPanel.cancel')}</button>
          <button type="button" className={primaryButtonClass} disabled={busy} onClick={() => void finishTeaching(true)}>{tr('ui.computerPanel.done')}</button>
        </>
      ) : heldByYou || heldElsewhere ? (
        <button type="button" className={primaryButtonClass} disabled={busy} onClick={() => void giveBack()}>{tr('ui.computerPanel.handBack')}</button>
      ) : (
        <>
          <button
            type="button"
            className={quietButtonClass}
            disabled={busy}
            onClick={() => void teach()}
            title={tr('ui.computerPanel.showAgentnameATaskOnce', { agentName })}
          >
            {tr('ui.computerPanel.teachATask')}
          </button>
          <button type="button" className={view === 'docked' ? buttonClass : primaryButtonClass} disabled={busy} onClick={() => void take()}>{tr('ui.computerPanel.takeOver')}</button>
        </>
      )}
    </>
  );
  const docked = view === 'docked';
  const full = view === 'fullscreen';

  return (
    <div ref={containerRef} className={cn('relative flex h-full min-h-0 flex-col', !docked && 'side:flex-row')}>
      <div
        className={cn(
          'flex flex-none flex-wrap items-center gap-2 text-[12.5px]',
          docked && 'px-3 py-2',
          !docked && 'border-b border-line bg-panel px-3 py-2 side:order-last side:w-[100px] side:flex-col side:flex-nowrap side:justify-center side:border-b-0 side:border-l side:px-2',
          full && 'absolute left-1/2 top-3 z-10 max-w-[calc(100%-24px)] -translate-x-1/2 rounded-xl border border-line bg-panel/95 shadow-lg backdrop-blur transition-opacity duration-300',
          full && !barVisible && 'pointer-events-none opacity-0',
          heldByYou && docked && 'bg-accent/10',
          teaching && docked && 'bg-danger/10',
        )}
      >
        {leading}
        <span
          className={cn('min-w-0 truncate', docked ? 'flex-1' : 'ml-auto max-w-[32rem] text-fg-dim side:hidden', heldByYou && !docked && 'text-accent-ink')}
          aria-live="polite"
        >
          {statusText}
        </span>
        {actions}
        {trailing}
      </div>
      {error && <p role="alert" className="px-3 pb-2 text-[12px] text-danger-ink">{error}</p>}
      {teaching && <TeachLive desktop={desktop.name} />}
      {taught && (
        <TeachReview desktop={desktop.name} agentId={agentId} agentName={agentName} steps={taught} onClose={() => setTaught(null)} />
      )}
      <div className={cn('relative flex min-h-0 min-w-0 flex-1', docked ? 'bg-panel-2 p-3' : full ? 'bg-black' : 'bg-bg p-4 md:p-6', 'max-md:p-0 side:p-0')}>
        <div
          ref={screenRef}
          data-computer-screen
          aria-label={tr('ui.computerPanel.agentnameSScreen', { agentName })}
          className={cn('h-full w-full', heldByYou ? 'cursor-default ring-2 ring-inset ring-accent' : 'cursor-not-allowed')}
        />
        {idlePaused && !interactive && (
          <div
            role="status"
            className="absolute inset-0 flex flex-col items-center justify-center gap-2.5 bg-panel/85 p-4 text-center backdrop-blur-sm"
          >
            <p className="text-[12.5px] font-medium text-fg">{tr('ui.computerPanel.previewPausedWhileIdle')}</p>
            <button
              type="button"
              className={primaryButtonClass}
              onClick={() => {
                setError('');
                setIdlePaused(false);
              }}
            >
              {tr('ui.computerPanel.resume')}
            </button>
          </div>
        )}
      </div>
      {full && (
        <p className={cn('pointer-events-none absolute bottom-4 left-1/2 -translate-x-1/2 rounded-lg bg-black/70 px-3 py-1.5 text-[12px] text-white transition-opacity duration-300', !barVisible && 'opacity-0')}>
          {tr('ui.computerPanel.controlsHideAfterAFew')}
        </p>
      )}
    </div>
  );
}

/** In full screen the controls fade out after a few idle seconds and come
 *  back when the pointer moves. */
function useAutoHide(active: boolean) {
  const [visible, setVisible] = useState(true);
  useEffect(() => {
    if (!active) {
      setVisible(true);
      return;
    }
    let timer = 0;
    const show = () => {
      setVisible(true);
      window.clearTimeout(timer);
      timer = window.setTimeout(() => setVisible(false), 3000);
    };
    show();
    document.addEventListener('pointermove', show);
    document.addEventListener('pointerdown', show);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener('pointermove', show);
      document.removeEventListener('pointerdown', show);
    };
  }, [active]);
  return visible;
}

function UpdateButton({ onDone }: { onDone: () => void }) {
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  if (!confirming) {
    return (
      <button
        type="button"
        className={primaryButtonClass}
        onClick={() => setConfirming(true)}
        title={tr('ui.computerPanel.aNewerVersionOfThe')}
      >
        {tr('ui.computerPanel.update')}
      </button>
    );
  }
  return (
    <span className="flex items-center gap-1 text-[12px]">
      <span className="text-fg-dim">{error || tr('ui.computerPanel.restartItOpenWindowsClose')}</span>
      <button
        type="button"
        className={buttonClass}
        disabled={busy}
        onClick={async () => {
          setBusy(true);
          setError('');
          try {
            await updateSandbox();
            setConfirming(false);
          } catch (err) {
            setError(errorMessage(err, tr('ui.computerPanel.couldnTRestartIt')));
          } finally {
            setBusy(false);
            onDone();
          }
        }}
      >
        {busy ? tr('ui.computerPanel.restarting') : tr('ui.computerPanel.restart')}
      </button>
      <button type="button" className={quietButtonClass} disabled={busy} onClick={() => setConfirming(false)}>{tr('ui.computerPanel.later')}</button>
    </span>
  );
}

/** A hosted computer sleeps when nobody uses it, so it costs nothing. */
function AsleepNote({ desktop, onWoken }: { desktop: string | null; onWoken: () => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  return (
    <div className="flex flex-col items-start gap-2 p-4 text-[12.5px] leading-relaxed text-fg-dim">
      <p>{tr('ui.computerPanel.theAgentsComputerIsAsleep')}</p>
      <button
        type="button"
        className={buttonClass}
        disabled={busy}
        onClick={async () => {
          setBusy(true);
          setError('');
          try {
            await wakeSandbox(desktop);
          } catch (err) {
            setError(errorMessage(err, tr('ui.computerPanel.couldnTWakeIt')));
          } finally {
            setBusy(false);
            onWoken();
          }
        }}
      >
        {busy ? tr('ui.computerPanel.wakingUpToAMinute') : tr('ui.computerPanel.wakeItNow')}
      </button>
      {error && <p role="alert" className="text-danger-ink">{error}</p>}
    </div>
  );
}

function ResetButton({ onDone }: { onDone: () => void }) {
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  if (!confirming) {
    return (
      <button type="button" className={quietButtonClass} onClick={() => setConfirming(true)}>{tr('ui.computerPanel.reset')}</button>
    );
  }
  return (
    <span className="flex items-center gap-1 text-[12px]">
      <span className="text-fg-dim">{tr('ui.computerPanel.eraseItsFilesAndLogins')}</span>
      <button
        type="button"
        className={buttonClass}
        disabled={busy}
        onClick={async () => {
          setBusy(true);
          try {
            await resetSandbox();
          } finally {
            setBusy(false);
            setConfirming(false);
            onDone();
          }
        }}
      >
        {tr('ui.computerPanel.erase')}
      </button>
      <button type="button" className={quietButtonClass} onClick={() => setConfirming(false)}>{tr('ui.computerPanel.keep')}</button>
    </span>
  );
}

function Icon({ d }: { d: string }) {
  return (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d={d} />
    </svg>
  );
}
const ExpandIcon = () => <Icon d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7" />;
const CollapseIcon = () => <Icon d="M4 14h6v6M20 10h-6V4M14 10l7-7M3 21l7-7" />;
const FullscreenIcon = () => <Icon d="M3 8V3h5M21 8V3h-5M3 16v5h5M21 16v5h-5" />;
const ExitFullscreenIcon = () => <Icon d="M8 3v5H3M16 3v5h5M8 21v-5H3M16 21v-5h5" />;
const CloseIcon = () => <Icon d="M18 6 6 18M6 6l12 12" />;
