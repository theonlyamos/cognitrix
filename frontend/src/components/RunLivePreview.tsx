import { useState } from 'react';
import { Maximize2, Minimize2, X } from 'lucide-react';
import type { RunPreviewState } from '@/lib/toolSummary';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

export interface RunLivePreviewProps {
  preview: RunPreviewState;
  live: boolean;
  onDismiss?: () => void;
  className?: string;
}

interface PercentPoint {
  x: number;
  y: number;
}

function clampPercent(value: number): number {
  return Math.max(0, Math.min(100, value));
}

function toPercentPoint(
  x: number | undefined,
  y: number | undefined,
  preview: RunPreviewState,
): PercentPoint | null {
  if (x === undefined || y === undefined || !Number.isFinite(x) || !Number.isFinite(y)) {
    return null;
  }
  const normalized = preview.point?.normalized !== false;
  if (normalized) {
    return {
      x: clampPercent(x / 10),
      y: clampPercent(y / 10),
    };
  }
  const width = preview.width;
  const height = preview.height;
  if (!width || !height || width <= 0 || height <= 0) {
    return null;
  }
  return {
    x: clampPercent((x / width) * 100),
    y: clampPercent((y / height) * 100),
  };
}

export function RunLivePreview({ preview, live, onDismiss, className }: RunLivePreviewProps) {
  const [expanded, setExpanded] = useState(false);

  if (!preview.image) return null;

  const headerLabel = preview.window?.trim()
    || (preview.tool ? preview.tool.replace(/_/g, ' ') : tr('ui.runLivePreview.screenPreview'));

  const targetPoint = toPercentPoint(preview.point?.x, preview.point?.y, preview);
  const fromPoint = toPercentPoint(preview.point?.from_x, preview.point?.from_y, preview);

  return (
    <div
      data-run-live-preview=""
      data-expanded={expanded ? 'true' : 'false'}
      className={cn(
        'overflow-hidden rounded-xl border border-line bg-panel shadow-panel transition-[width] duration-150',
        expanded ? 'w-[420px] max-w-full' : 'w-[200px]',
        className,
      )}
    >
      <div className="flex items-center justify-between gap-2 border-b border-line bg-panel-2 px-2.5 py-1.5 text-[11.5px]">
        <div className="flex min-w-0 items-center gap-1.5">
          <span
            aria-hidden="true"
            data-live-dot={live ? 'true' : 'false'}
            className={cn(
              'h-2 w-2 shrink-0 rounded-full',
              live ? 'animate-pulse bg-accent' : 'bg-fg-dim/50',
            )}
          />
          <span className="truncate font-medium text-fg" title={headerLabel}>
            {headerLabel}
          </span>
        </div>
        <div className="flex shrink-0 items-center gap-0.5">
          <button
            type="button"
            aria-expanded={expanded}
            aria-label={expanded ? tr('ui.runLivePreview.shrinkPreview') : tr('ui.runLivePreview.expandPreview')}
            title={expanded ? tr('ui.runLivePreview.shrinkPreview') : tr('ui.runLivePreview.expandPreview')}
            onClick={() => setExpanded((prev) => !prev)}
            className="inline-flex h-9 w-9 items-center justify-center rounded text-fg-dim transition-colors hover:bg-panel hover:text-fg md:h-5 md:w-5"
          >
            {expanded ? <Minimize2 size={11} aria-hidden="true" /> : <Maximize2 size={11} aria-hidden="true" />}
          </button>
          {onDismiss && (
            <button
              type="button"
              aria-label={tr('ui.runLivePreview.dismissPreview')}
              title={tr('ui.runLivePreview.dismissPreview')}
              onClick={onDismiss}
              className="inline-flex h-9 w-9 items-center justify-center rounded text-fg-dim transition-colors hover:bg-panel hover:text-fg md:h-5 md:w-5"
            >
              <X size={12} aria-hidden="true" />
            </button>
          )}
        </div>
      </div>

      <button
        type="button"
        aria-expanded={expanded}
        aria-label={expanded ? tr('ui.runLivePreview.shrinkHeaderlabelPreview', { headerLabel }) : tr('ui.runLivePreview.enlargeHeaderlabelPreview', { headerLabel })}
        onClick={() => setExpanded((prev) => !prev)}
        className="relative block w-full cursor-pointer overflow-hidden bg-panel-2 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
      >
        <img
          src={preview.image}
          alt={headerLabel}
          className="block h-auto w-full select-none object-contain"
        />
        {(targetPoint || fromPoint) && (
          <div aria-hidden="true" className="pointer-events-none absolute inset-0">
            {fromPoint && targetPoint && (
              <svg
                data-testid="preview-drag-line"
                viewBox="0 0 100 100"
                preserveAspectRatio="none"
                className="absolute inset-0 h-full w-full"
              >
                <line
                  x1={fromPoint.x}
                  y1={fromPoint.y}
                  x2={targetPoint.x}
                  y2={targetPoint.y}
                  stroke="currentColor"
                  strokeWidth="1.2"
                  strokeDasharray="2.5 2"
                  className="text-accent-ink/70"
                />
              </svg>
            )}
            {fromPoint && (
              <span
                data-testid="preview-drag-origin"
                style={{ left: `${fromPoint.x}%`, top: `${fromPoint.y}%` }}
                className="absolute h-2 w-2 -translate-x-1/2 -translate-y-1/2 rounded-full border border-accent-ink/70 bg-panel/80"
              />
            )}
            {targetPoint && (
              <span
                data-testid="preview-reticle"
                style={{ left: `${targetPoint.x}%`, top: `${targetPoint.y}%` }}
                className="absolute flex h-5 w-5 -translate-x-1/2 -translate-y-1/2 items-center justify-center rounded-full border-2 border-accent-ink bg-accent/25 shadow-sm"
              >
                <span className="h-1.5 w-1.5 rounded-full bg-accent-ink" />
              </span>
            )}
          </div>
        )}
      </button>
    </div>
  );
}
