import { useEffect, useRef, useState } from 'react';
import {
  AlertCircle,
  AlertTriangle,
  Check,
  CheckCircle2,
  Circle,
  Info,
  Loader2,
  XCircle,
} from 'lucide-react';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

export type CardProgressTone = 'neutral' | 'info' | 'ok' | 'warn' | 'danger';
export type CardProgressStepStatus = 'pending' | 'active' | 'done' | 'error';

export interface CardProgressStep {
  label: string;
  status: CardProgressStepStatus;
  detail?: string;
}

export interface CardProgressProps {
  mode?: 'bar' | 'steps';
  label?: string;
  value?: number;
  max?: number;
  tone?: CardProgressTone;
  steps?: CardProgressStep[];
}

const STEPS_HORIZONTAL_MIN_WIDTH = 640;
const STEPS_HORIZONTAL_MAX_COUNT = 4;

const BAR_TONE_STYLES: Record<CardProgressTone, { fill: string; text: string; srLabel: string }> = {
  neutral: { fill: 'bg-accent', text: 'text-fg-dim', srLabel: '' },
  info: { fill: 'bg-info', text: 'text-info-ink', srLabel: 'Information' },
  ok: { fill: 'bg-ok', text: 'text-[var(--ok-ink,var(--ok))]', srLabel: 'Complete' },
  warn: { fill: 'bg-warn', text: 'text-warn-ink', srLabel: 'Warning' },
  danger: { fill: 'bg-danger', text: 'text-danger-ink', srLabel: 'Error' },
};

function BarToneIcon({ tone }: { tone: CardProgressTone }) {
  if (tone === 'info') return <Info className="h-3.5 w-3.5 text-info-ink" aria-hidden="true" />;
  if (tone === 'ok') return <CheckCircle2 className="h-3.5 w-3.5 text-[var(--ok-ink,var(--ok))]" aria-hidden="true" />;
  if (tone === 'warn') return <AlertTriangle className="h-3.5 w-3.5 text-warn-ink" aria-hidden="true" />;
  if (tone === 'danger') return <AlertCircle className="h-3.5 w-3.5 text-danger-ink" aria-hidden="true" />;
  return null;
}

function StepIcon({ status }: { status: CardProgressStepStatus }) {
  switch (status) {
    case 'done':
      return (
        <span className="inline-flex h-5 w-5 flex-none items-center justify-center rounded-full border border-[var(--ok-ink,var(--ok))] bg-ok/15 text-[var(--ok-ink,var(--ok))]">
          <Check className="h-3 w-3" aria-hidden="true" />
          <span className="sr-only">{tr('ui.cards.primitives.cardProgress.completed')}</span>
        </span>
      );
    case 'active':
      return (
        <span className="inline-flex h-5 w-5 flex-none items-center justify-center rounded-full bg-accent text-accent-foreground">
          <Loader2 className="h-3 w-3 animate-spin motion-reduce:animate-none" aria-hidden="true" />
          <span className="sr-only">{tr('ui.cards.primitives.cardProgress.inProgress')}</span>
        </span>
      );
    case 'error':
      return (
        <span className="inline-flex h-5 w-5 flex-none items-center justify-center rounded-full border border-danger-ink bg-danger/15 text-danger-ink">
          <XCircle className="h-3 w-3" aria-hidden="true" />
          <span className="sr-only">{tr('ui.cards.primitives.cardProgress.error')}</span>
        </span>
      );
    case 'pending':
    default:
      return (
        <span className="inline-flex h-5 w-5 flex-none items-center justify-center rounded-full border border-line bg-panel-2 text-fg-dim">
          <Circle className="h-2.5 w-2.5" aria-hidden="true" />
          <span className="sr-only">{tr('ui.cards.primitives.cardProgress.pending')}</span>
        </span>
      );
  }
}

export function CardProgress({
  mode,
  label,
  value = 0,
  max = 100,
  tone = 'neutral',
  steps,
}: CardProgressProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const [measuredWidth, setMeasuredWidth] = useState<number>(0);

  const resolvedMode: 'bar' | 'steps' =
    mode ?? (steps && steps.length > 0 && value === 0 ? 'steps' : 'bar');

  useEffect(() => {
    if (resolvedMode !== 'steps') return undefined;
    const el = containerRef.current;
    if (!el) return undefined;

    const measure = () => {
      const w = el.getBoundingClientRect?.().width || el.clientWidth || 0;
      if (w > 0) setMeasuredWidth(w);
    };
    measure();

    if (typeof ResizeObserver === 'undefined') return undefined;
    const ro = new ResizeObserver((entries) => {
      const width = entries[0]?.contentRect?.width;
      if (typeof width === 'number' && width > 0) setMeasuredWidth(width);
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, [resolvedMode]);

  if (resolvedMode === 'steps') {
    const list = steps ?? [];
    const forceVertical =
      list.length > STEPS_HORIZONTAL_MAX_COUNT ||
      (measuredWidth > 0 && measuredWidth < STEPS_HORIZONTAL_MIN_WIDTH);
    const orientation = forceVertical ? 'vertical' : 'horizontal';

    return (
      <div ref={containerRef} data-progress-mode="steps" data-orientation={orientation} className="space-y-2">
        {label && (
          <div className="font-mono text-[10.5px] uppercase tracking-[0.1em] text-fg-dim">{label}</div>
        )}
        <ol
          className={cn(
            'flex gap-3',
            forceVertical ? 'flex-col' : 'flex-col sm:flex-row sm:items-start',
          )}
        >
          {list.map((step, idx) => (
            <li
              key={`${step.label}-${idx}`}
              aria-current={step.status === 'active' ? 'step' : undefined}
              data-step-status={step.status}
              className={cn(
                'flex min-w-0 items-start gap-2.5',
                !forceVertical && 'sm:flex-1',
              )}
            >
              <StepIcon status={step.status} />
              <div className="min-w-0 flex-1">
                <div
                  className={cn(
                    'text-[13px] leading-snug',
                    step.status === 'active'
                      ? 'font-semibold text-fg'
                      : step.status === 'error'
                        ? 'font-medium text-danger-ink'
                        : step.status === 'done'
                          ? 'text-fg'
                          : 'text-fg-dim',
                  )}
                >
                  {step.label}
                </div>
                {step.detail && (
                  <div className="mt-0.5 text-[12px] leading-snug text-fg-dim">{step.detail}</div>
                )}
              </div>
            </li>
          ))}
        </ol>
      </div>
    );
  }

  const safeMax = Number.isFinite(max) && max > 0 ? max : 100;
  const clamped = Math.max(0, Math.min(safeMax, Number.isFinite(value) ? value : 0));
  const pct = Math.round((clamped / safeMax) * 100);
  const safeTone: CardProgressTone =
    typeof tone === 'string' && Object.prototype.hasOwnProperty.call(BAR_TONE_STYLES, tone)
      ? tone
      : 'neutral';
  const style = BAR_TONE_STYLES[safeTone] ?? BAR_TONE_STYLES.neutral;

  return (
    <div data-progress-mode="bar" data-tone={safeTone} className="space-y-1.5">
      <div className="flex items-center justify-between gap-2 text-[12.5px]">
        <span className="inline-flex min-w-0 items-center gap-1.5 font-medium text-fg">
          <BarToneIcon tone={safeTone} />
          {style.srLabel && <span className="sr-only">{style.srLabel}: </span>}
          <span className="truncate">{label || tr('ui.cards.primitives.cardProgress.progress')}</span>
        </span>
        <span className={cn('flex-none font-mono text-[11.5px] tabular-nums', style.text)}>
          {pct}%
        </span>
      </div>
      <div
        role="progressbar"
        aria-label={label || tr('ui.cards.primitives.cardProgress.progress')}
        aria-valuenow={clamped}
        aria-valuemin={0}
        aria-valuemax={safeMax}
        className="h-2 w-full overflow-hidden rounded-full bg-panel-2"
      >
        <div
          className={cn(
            'h-full rounded-full transition-[width] duration-200 motion-reduce:transition-none',
            style.fill,
          )}
          style={{ width: `${pct}%` }}
        />
      </div>
    </div>
  );
}
