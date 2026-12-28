import {
  useCallback,
  useEffect,
  useRef,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
} from 'react';
import {
  ArrowLeft,
  ArrowRight,
  ExternalLink,
  Maximize2,
  Minimize2,
  Pin,
  X,
} from 'lucide-react';
import { MIN_STAGE_WIDTH, useStage } from '@/context/StageContext';
import { stageTargetToCanonicalRoute } from '@/lib/stage';
import StageHost from '@/components/stage/StageHost';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

export interface StagePaneProps {
  popout?: boolean;
}

// i18n-ignore
const STAGE_REGION_LABEL = 'Dynamic Stage';
// i18n-ignore
const RESIZE_STAGE_LABEL = 'Resize Stage';
// i18n-ignore
const STAGE_TABS_LABEL = 'Stage tabs';
// i18n-ignore
const FORWARD_LABEL = 'Forward';
// i18n-ignore
const CLOSE_TAB_LABEL = 'Close tab';
// i18n-ignore
const ASSISTANT_SYNC_LABEL = 'Synced by Assistant · just now';
// i18n-ignore
const POP_OUT_LABEL = 'Pop out';
// i18n-ignore
const CLOSE_STAGE_LABEL = 'Close Stage';

const RESIZE_STEP_PX = 32;

const headerIconButton =
  'grid h-8 w-8 flex-none place-items-center rounded-md text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg disabled:pointer-events-none disabled:opacity-40';

export function StagePane({ popout = false }: StagePaneProps) {
  const {
    tabs,
    activeKey,
    activeTab,
    activeTarget,
    desktopMode,
    isOpen,
    isMobileViewport,
    isTabletViewport,
    stageWidth,
    syncedByAssistantAt,
    canGoBack,
    canGoForward,
    closeStage,
    closeTab,
    togglePin,
    selectTab,
    goBack,
    goForward,
    toggleExpand,
    setStageWidth,
    popOutActiveTab,
  } = useStage();

  const asideRef = useRef<HTMLElement>(null);
  const draggingRef = useRef(false);

  const stopDragging = useCallback(() => {
    draggingRef.current = false;
  }, []);

  useEffect(() => {
    const onWindowPointerMove = (event: PointerEvent) => {
      if (!draggingRef.current || !Number.isFinite(event.clientX)) return;
      setStageWidth(window.innerWidth - event.clientX);
    };
    const onWindowPointerEnd = () => {
      if (!draggingRef.current) return;
      stopDragging();
    };
    window.addEventListener('pointermove', onWindowPointerMove);
    window.addEventListener('pointerup', onWindowPointerEnd);
    window.addEventListener('pointercancel', onWindowPointerEnd);
    return () => {
      window.removeEventListener('pointermove', onWindowPointerMove);
      window.removeEventListener('pointerup', onWindowPointerEnd);
      window.removeEventListener('pointercancel', onWindowPointerEnd);
    };
  }, [setStageWidth, stopDragging]);

  if (!isOpen || isMobileViewport || !activeTarget) {
    return null;
  }

  const canPopOut = stageTargetToCanonicalRoute(activeTarget) !== null;
  const showAssistantSync = Boolean(syncedByAssistantAt ?? activeTab?.syncedByAssistantAt);
  const isExpanded = !isTabletViewport && desktopMode === 'expanded';
  const isDesktopOpen = !isTabletViewport && desktopMode === 'open';

  const currentMeasuredWidth = (): number => {
    if (stageWidth !== null) return stageWidth;
    const rectWidth = asideRef.current?.getBoundingClientRect().width ?? 0;
    if (rectWidth > 0) return Math.round(rectWidth);
    const viewportWidth = typeof window !== 'undefined' ? window.innerWidth : 1280;
    return Math.max(MIN_STAGE_WIDTH, Math.round(viewportWidth * 0.56));
  };

  const handleResizerPointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.pointerType === 'mouse' && event.button !== 0) return;
    event.preventDefault();
    draggingRef.current = true;
    try {
      event.currentTarget.setPointerCapture?.(event.pointerId);
    } catch {
      // Synthetic pointer events in test environments may not have active pointer IDs.
    }
  };

  const handleResizerPointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!draggingRef.current || !Number.isFinite(event.clientX)) return;
    setStageWidth(window.innerWidth - event.clientX);
  };

  const handleResizerKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (event.key === 'ArrowLeft') {
      event.preventDefault();
      setStageWidth(currentMeasuredWidth() + RESIZE_STEP_PX);
    } else if (event.key === 'ArrowRight') {
      event.preventDefault();
      setStageWidth(currentMeasuredWidth() - RESIZE_STEP_PX);
    }
  };

  const asideClassName = isTabletViewport
    ? 'fixed inset-y-0 right-0 z-40 flex w-[min(86vw,640px)] flex-col border-l border-line bg-panel shadow-panel'
    : isExpanded
      ? cn(
          'fixed inset-y-0 right-0 z-40 flex flex-col border-l border-line bg-panel',
          popout ? 'left-0' : 'left-[52px]',
        )
      : cn(
          'relative flex min-h-0 flex-none flex-col border-l border-line bg-panel',
          stageWidth === null && 'w-[clamp(380px,56vw,calc(100vw-52px-380px))]',
        );

  const asideStyle =
    isDesktopOpen && stageWidth !== null
      ? {
          width: `${stageWidth}px`,
          maxWidth: popout
            ? 'max(380px, calc(100vw - 380px))'
            : 'max(380px, calc(100vw - 52px - 380px))',
        }
      : undefined;

  return (
    <>
      {isTabletViewport && (
        <div
          aria-hidden="true"
          data-testid="stage-tablet-scrim"
          onClick={() => closeStage()}
          className="fixed inset-0 z-40 bg-bg/50"
        />
      )}
      <aside
        ref={asideRef}
        id="dynamic-stage"
        aria-label={STAGE_REGION_LABEL}
        role={isTabletViewport ? 'dialog' : undefined}
        aria-modal={isTabletViewport ? true : undefined}
        className={asideClassName}
        style={asideStyle}
      >
        {isDesktopOpen && (
          <div
            role="separator"
            aria-orientation="vertical"
            aria-label={RESIZE_STAGE_LABEL}
            aria-valuemin={MIN_STAGE_WIDTH}
            aria-valuenow={stageWidth ?? undefined}
            tabIndex={0}
            onPointerDown={handleResizerPointerDown}
            onPointerMove={handleResizerPointerMove}
            onPointerUp={stopDragging}
            onPointerCancel={stopDragging}
            onKeyDown={handleResizerKeyDown}
            className="cx-stage-resizer absolute inset-y-0 -left-1 z-10 w-2 cursor-col-resize select-none touch-none transition-colors hover:bg-accent/40 focus-visible:bg-accent/50"
          />
        )}

        <header className="flex flex-none items-center gap-1.5 border-b border-line bg-panel px-2 py-1.5">
          <div className="flex flex-none items-center gap-0.5">
            <button
              type="button"
              onClick={goBack}
              disabled={!canGoBack}
              aria-label={tr('ui.openApp.back')}
              title={tr('ui.openApp.back')}
              className={headerIconButton}
            >
              <ArrowLeft size={15} aria-hidden="true" />
            </button>
            <button
              type="button"
              onClick={goForward}
              disabled={!canGoForward}
              aria-label={FORWARD_LABEL}
              title={FORWARD_LABEL}
              className={headerIconButton}
            >
              <ArrowRight size={15} aria-hidden="true" />
            </button>
          </div>

          <div
            role="tablist"
            aria-label={STAGE_TABS_LABEL}
            className="flex min-w-0 flex-1 items-center gap-1 overflow-x-auto"
          >
            {tabs.map((tab) => {
              const isActive = tab.key === activeKey;
              const pinLabel = tab.pinned ? tr('ui.appDetail.unpin') : tr('ui.appDetail.pin');
              return (
                <div
                  key={tab.key}
                  className={cn(
                    'inline-flex h-8 max-w-[200px] flex-none items-center gap-0.5 rounded-md border px-1 transition-colors',
                    isActive
                      ? 'border-line bg-panel-2 text-fg'
                      : 'border-transparent text-fg-dim hover:bg-panel-2/60 hover:text-fg',
                  )}
                >
                  <button
                    type="button"
                    role="tab"
                    aria-selected={isActive}
                    onClick={() => selectTab(tab.key)}
                    title={tab.label}
                    className="min-w-0 truncate px-1.5 text-[12.5px] font-medium"
                  >
                    {tab.label}
                  </button>
                  <button
                    type="button"
                    aria-pressed={tab.pinned}
                    aria-label={pinLabel}
                    title={pinLabel}
                    onClick={() => togglePin(tab.key)}
                    className={cn(
                      'grid h-6 w-6 flex-none place-items-center rounded transition-colors hover:bg-panel',
                      tab.pinned ? 'text-accent-ink' : 'text-fg-dim hover:text-fg',
                    )}
                  >
                    <Pin size={12} aria-hidden="true" />
                  </button>
                  <button
                    type="button"
                    aria-label={CLOSE_TAB_LABEL}
                    title={CLOSE_TAB_LABEL}
                    onClick={() => closeTab(tab.key)}
                    className="grid h-6 w-6 flex-none place-items-center rounded text-fg-dim transition-colors hover:bg-panel hover:text-fg"
                  >
                    <X size={12} aria-hidden="true" />
                  </button>
                </div>
              );
            })}
          </div>

          <div className="flex flex-none items-center gap-1">
            {showAssistantSync && (
              <span
                aria-live="polite"
                className="inline-flex flex-none items-center rounded-full bg-accent/15 px-2 py-0.5 text-[11px] font-medium text-accent-ink"
              >
                {ASSISTANT_SYNC_LABEL}
              </span>
            )}

            {!isTabletViewport && (
              <button
                type="button"
                onClick={toggleExpand}
                aria-pressed={isExpanded}
                aria-label={
                  isExpanded
                    ? tr('ui.sandboxSnapshotsCard.restore')
                    : tr('ui.artifacts.artifactViewer.expand')
                }
                title={
                  isExpanded
                    ? tr('ui.sandboxSnapshotsCard.restore')
                    : tr('ui.artifacts.artifactViewer.expand')
                }
                className={headerIconButton}
              >
                {isExpanded ? (
                  <Minimize2 size={15} aria-hidden="true" />
                ) : (
                  <Maximize2 size={15} aria-hidden="true" />
                )}
              </button>
            )}

            <button
              type="button"
              onClick={() => {
                popOutActiveTab();
              }}
              disabled={!canPopOut}
              aria-label={POP_OUT_LABEL}
              title={POP_OUT_LABEL}
              className={headerIconButton}
            >
              <ExternalLink size={15} aria-hidden="true" />
            </button>

            <button
              type="button"
              onClick={() => closeStage()}
              aria-label={CLOSE_STAGE_LABEL}
              title={CLOSE_STAGE_LABEL}
              className={headerIconButton}
            >
              <X size={15} aria-hidden="true" />
            </button>
          </div>
        </header>

        <div
          className="cui-container min-h-0 flex-1 overflow-y-auto"
          style={{ containerType: 'inline-size' }}
        >
          <StageHost />
        </div>
      </aside>
    </>
  );
}

export default StagePane;
