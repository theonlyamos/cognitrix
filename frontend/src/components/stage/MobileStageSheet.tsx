import { useEffect, useRef, type PointerEvent as ReactPointerEvent } from 'react';
import {
  ArrowLeft,
  ArrowRight,
  ExternalLink,
  Maximize2,
  Minimize2,
  X,
} from 'lucide-react';
import { useStage } from '@/context/StageContext';
import { stageTargetLabel, stageTargetToCanonicalRoute } from '@/lib/stage';
import StageHost from '@/components/stage/StageHost';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

// i18n-ignore
const STAGE_REGION_LABEL = 'Dynamic Stage';
// i18n-ignore
const TOGGLE_HEIGHT_LABEL = 'Toggle Stage height';
// i18n-ignore
const STAGE_TABS_LABEL = 'Stage tabs';
// i18n-ignore
const FORWARD_LABEL = 'Forward';
// i18n-ignore
const POP_OUT_LABEL = 'Pop out';
// i18n-ignore
const PEEK_LABEL = 'Peek';
// i18n-ignore
const CLOSE_STAGE_LABEL = 'Close Stage';

const DRAG_THRESHOLD_PX = 40;
const FOREGROUND_OVERLAY_SELECTOR = [
  '[role="dialog"]:not(#dynamic-stage)',
  '[role="alertdialog"]:not(#dynamic-stage)',
  '[aria-modal="true"]:not(#dynamic-stage)',
  'dialog[open]:not(#dynamic-stage)',
  '[role="menu"]',
  '[aria-controls="primary-navigation"][aria-expanded="true"]',
].join(', ');

function hasForegroundOverlay(sheetEl: HTMLElement | null): boolean {
  const overlays = document.querySelectorAll(FOREGROUND_OVERLAY_SELECTOR);
  for (const overlay of overlays) {
    if (overlay !== sheetEl) {
      return true;
    }
  }
  return false;
}

const touchIconButton =
  'grid min-h-11 min-w-11 flex-none place-items-center rounded-md text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg disabled:pointer-events-none disabled:opacity-40';

export function MobileStageSheet() {
  const {
    tabs,
    activeKey,
    activeTab,
    activeTarget,
    mobileState,
    isMobileViewport,
    canGoBack,
    canGoForward,
    closeStage,
    selectTab,
    goBack,
    goForward,
    setMobileState,
    popOutActiveTab,
  } = useStage();

  const dragStartYRef = useRef<number | null>(null);
  const didDragRef = useRef(false);
  const clearDragTimerRef = useRef<number | null>(null);
  const sheetRef = useRef<HTMLDivElement>(null);
  const closeButtonRef = useRef<HTMLButtonElement>(null);

  const isVisible = isMobileViewport && mobileState !== 'closed' && Boolean(activeTarget);
  const isFull = isVisible && mobileState === 'full';

  useEffect(
    () => () => {
      if (clearDragTimerRef.current !== null) {
        window.clearTimeout(clearDragTimerRef.current);
      }
    },
    [],
  );

  useEffect(() => {
    if (!isFull) return;
    const blockedEvents = new WeakSet<Event>();
    const onKeyDownCapture = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && hasForegroundOverlay(sheetRef.current)) {
        blockedEvents.add(event);
      }
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (
        event.key !== 'Escape' ||
        event.defaultPrevented ||
        event.isComposing ||
        event.ctrlKey ||
        event.metaKey ||
        event.altKey ||
        event.shiftKey
      ) {
        return;
      }
      if (blockedEvents.has(event) || hasForegroundOverlay(sheetRef.current)) {
        return;
      }
      event.preventDefault();
      closeStage();
    };
    window.addEventListener('keydown', onKeyDownCapture, true);
    window.addEventListener('keydown', onKeyDown);
    return () => {
      window.removeEventListener('keydown', onKeyDownCapture, true);
      window.removeEventListener('keydown', onKeyDown);
    };
  }, [isFull, closeStage]);

  useEffect(() => {
    if (!isFull) return;
    const activeEl = document.activeElement;
    if (activeEl && sheetRef.current?.contains(activeEl)) {
      return;
    }
    const previousFocus = activeEl instanceof HTMLElement ? activeEl : null;
    (closeButtonRef.current ?? sheetRef.current)?.focus();
    return () => {
      if (previousFocus && previousFocus.isConnected) {
        previousFocus.focus();
      }
    };
  }, [isFull]);

  if (!isVisible || !activeTarget) {
    return null;
  }

  const canPopOut = stageTargetToCanonicalRoute(activeTarget) !== null;
  const title = activeTab?.label ?? stageTargetLabel(activeTarget);

  const scheduleClearDidDrag = () => {
    if (clearDragTimerRef.current !== null) {
      window.clearTimeout(clearDragTimerRef.current);
    }
    clearDragTimerRef.current = window.setTimeout(() => {
      didDragRef.current = false;
      clearDragTimerRef.current = null;
    }, 0);
  };

  const applyDragDelta = (deltaY: number): boolean => {
    if (!Number.isFinite(deltaY) || Math.abs(deltaY) < DRAG_THRESHOLD_PX) return false;
    didDragRef.current = true;
    dragStartYRef.current = null;
    scheduleClearDidDrag();
    if (deltaY < 0) {
      setMobileState('full');
    } else if (isFull) {
      setMobileState('peek');
    } else {
      closeStage();
    }
    return true;
  };

  const handleDragPointerDown = (event: ReactPointerEvent<HTMLButtonElement>) => {
    if (event.pointerType === 'mouse' && event.button !== 0) return;
    if (!Number.isFinite(event.clientY)) return;
    dragStartYRef.current = event.clientY;
    didDragRef.current = false;
    try {
      event.currentTarget.setPointerCapture?.(event.pointerId);
    } catch {
      // Synthetic pointer events in test environments may not have active pointer IDs.
    }
  };

  const handleDragPointerMove = (event: ReactPointerEvent<HTMLButtonElement>) => {
    if (dragStartYRef.current === null || !Number.isFinite(event.clientY)) return;
    applyDragDelta(event.clientY - dragStartYRef.current);
  };

  const handleDragPointerUp = (event: ReactPointerEvent<HTMLButtonElement>) => {
    if (dragStartYRef.current === null) return;
    if (Number.isFinite(event.clientY)) {
      applyDragDelta(event.clientY - dragStartYRef.current);
    }
    dragStartYRef.current = null;
  };

  const handleDragPointerCancel = () => {
    dragStartYRef.current = null;
  };

  const handleDragHandleClick = () => {
    if (didDragRef.current) {
      didDragRef.current = false;
      return;
    }
    setMobileState(isFull ? 'peek' : 'full');
  };

  return (
    <>
      {isFull && (
        <div
          aria-hidden="true"
          data-testid="mobile-stage-scrim"
          onClick={() => setMobileState('peek')}
          className="fixed inset-0 z-40 bg-bg/50"
        />
      )}

      <div
        ref={sheetRef}
        id="dynamic-stage"
        data-stage-sheet="true"
        role={isFull ? 'dialog' : 'region'}
        aria-modal={isFull ? true : undefined}
        aria-label={STAGE_REGION_LABEL}
        tabIndex={isFull ? -1 : undefined}
        className={cn(
          'cx-stage-sheet cx-mobile-sheet sheet-safe fixed inset-x-0 bottom-0 z-50 flex max-h-[92dvh] flex-col rounded-t-2xl border-t border-line bg-panel shadow-panel',
          isFull ? 'h-[92dvh]' : 'h-[46dvh]',
        )}
      >
        <button
          type="button"
          onClick={handleDragHandleClick}
          onPointerDown={handleDragPointerDown}
          onPointerMove={handleDragPointerMove}
          onPointerUp={handleDragPointerUp}
          onPointerCancel={handleDragPointerCancel}
          aria-label={TOGGLE_HEIGHT_LABEL}
          aria-expanded={isFull}
          className="flex min-h-11 min-w-11 w-full flex-none touch-none items-center justify-center rounded-t-2xl hover:bg-panel-2/60"
        >
          <span
            aria-hidden="true"
            className="h-1 w-10 rounded-full bg-fg-dim/35"
          />
        </button>

        <header className="flex flex-none items-center gap-1 border-b border-line bg-panel px-1.5 pb-1.5">
          <button
            type="button"
            onClick={goBack}
            disabled={!canGoBack}
            aria-label={tr('ui.openApp.back')}
            title={tr('ui.openApp.back')}
            className={touchIconButton}
          >
            <ArrowLeft size={17} aria-hidden="true" />
          </button>

          <button
            type="button"
            onClick={goForward}
            disabled={!canGoForward}
            aria-label={FORWARD_LABEL}
            title={FORWARD_LABEL}
            className={touchIconButton}
          >
            <ArrowRight size={17} aria-hidden="true" />
          </button>

          <div className="min-w-0 flex-1 px-1">
            <span className="block truncate text-[13.5px] font-medium text-fg" title={title}>
              {title}
            </span>
          </div>

          <button
            type="button"
            onClick={() => {
              popOutActiveTab();
            }}
            disabled={!canPopOut}
            aria-label={POP_OUT_LABEL}
            title={POP_OUT_LABEL}
            className={touchIconButton}
          >
            <ExternalLink size={17} aria-hidden="true" />
          </button>

          <button
            type="button"
            onClick={() => setMobileState(isFull ? 'peek' : 'full')}
            aria-label={isFull ? PEEK_LABEL : tr('ui.artifacts.artifactViewer.expand')}
            title={isFull ? PEEK_LABEL : tr('ui.artifacts.artifactViewer.expand')}
            className={touchIconButton}
          >
            {isFull ? (
              <Minimize2 size={17} aria-hidden="true" />
            ) : (
              <Maximize2 size={17} aria-hidden="true" />
            )}
          </button>

          <button
            ref={closeButtonRef}
            type="button"
            onClick={() => closeStage()}
            aria-label={CLOSE_STAGE_LABEL}
            title={CLOSE_STAGE_LABEL}
            className={touchIconButton}
          >
            <X size={17} aria-hidden="true" />
          </button>
        </header>

        {tabs.length > 1 && (
          <div
            role="tablist"
            aria-label={STAGE_TABS_LABEL}
            className="flex flex-none items-center gap-1 overflow-x-auto border-b border-line bg-panel px-2 py-1"
          >
            {tabs.map((tab) => {
              const isActive = tab.key === activeKey;
              return (
                <button
                  key={tab.key}
                  type="button"
                  role="tab"
                  aria-selected={isActive}
                  onClick={() => selectTab(tab.key)}
                  title={tab.label}
                  className={cn(
                    'inline-flex min-h-11 min-w-11 max-w-[180px] flex-none items-center rounded-md border px-3 text-[12.5px] font-medium transition-colors',
                    isActive
                      ? 'border-line bg-panel-2 text-fg'
                      : 'border-transparent text-fg-dim hover:bg-panel-2/60 hover:text-fg',
                  )}
                >
                  <span className="truncate">{tab.label}</span>
                </button>
              );
            })}
          </div>
        )}

        <div className="min-h-0 flex-1 overflow-y-auto">
          <StageHost />
        </div>
      </div>
    </>
  );
}

export default MobileStageSheet;
