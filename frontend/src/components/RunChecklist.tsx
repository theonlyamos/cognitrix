import { useState } from 'react';
import { Check, ChevronRight, Circle, ListChecks, LoaderCircle, Minus, X } from 'lucide-react';
import type { RunStep } from '@/lib/toolSummary';
import { tr } from '@/lib/i18n';
import { cn } from '@/lib/utils';

export interface RunChecklistProps {
  steps: RunStep[];
  live: boolean;
  className?: string;
}

function StepIcon({ status }: { status: RunStep['status'] }) {
  switch (status) {
    case 'done':
      return <Check size={13} strokeWidth={2.2} aria-hidden="true" className="shrink-0 text-accent-ink" />;
    case 'in_progress':
      return <LoaderCircle size={13} strokeWidth={2} aria-hidden="true" className="shrink-0 animate-spin text-accent-ink" />;
    case 'failed':
      return <X size={13} strokeWidth={2.2} aria-hidden="true" className="shrink-0 text-danger-ink" />;
    case 'skipped':
      return <Minus size={13} strokeWidth={2} aria-hidden="true" className="shrink-0 text-fg-dim" />;
    case 'pending':
    default:
      return <Circle size={11} strokeWidth={1.8} aria-hidden="true" className="shrink-0 text-fg-dim/60" />;
  }
}

export function RunChecklist({ steps, live, className }: RunChecklistProps) {
  const [open, setOpen] = useState(false);

  if (!steps.length) return null;

  const doneCount = steps.filter((s) => s.status === 'done').length;
  const activeStep = steps.find((s) => s.status === 'in_progress');
  const failedStep = steps.find((s) => s.status === 'failed');
  const nextPending = steps.find((s) => s.status === 'pending');

  const summaryDetail = activeStep?.title
    ?? failedStep?.title
    ?? (doneCount === steps.length ? tr('ui.runChecklist.allStepsComplete') : nextPending?.title);

  return (
    <div className={cn('w-full max-w-2xl', className)} data-run-checklist="">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((prev) => !prev)}
        className="inline-flex min-h-9 max-w-full items-center gap-2 rounded-lg border border-line bg-panel px-2.5 py-1 text-left text-[12.5px] text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg md:min-h-0"
      >
        {live ? (
          <span aria-hidden="true" className="think-bars shrink-0"><i /><i /><i /></span>
        ) : (
          <ListChecks size={13} strokeWidth={1.8} aria-hidden="true" className="shrink-0 text-fg-dim" />
        )}
        <span className="shrink-0 font-mono text-[11.5px] tabular-nums text-fg">
          {doneCount}/{steps.length}
        </span>
        {summaryDetail && (
          <>
            <span aria-hidden="true" className="text-fg-dim">·</span>
            <span className={cn('min-w-0 truncate', failedStep && !activeStep ? 'text-danger-ink' : 'text-fg-dim')}>
              {summaryDetail}
            </span>
          </>
        )}
        <ChevronRight
          size={12}
          strokeWidth={2}
          aria-hidden="true"
          className={cn('ml-0.5 shrink-0 text-fg-dim transition-transform', open && 'rotate-90')}
        />
      </button>

      {open && (
        <ol className="mt-1.5 space-y-1 rounded-xl border border-line bg-panel p-2.5 text-[12.5px]">
          {steps.map((step, idx) => (
            <li
              key={`${idx}-${step.title}`}
              data-step-status={step.status}
              className="flex items-start gap-2 rounded-md px-1 py-0.5"
            >
              <span className="mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center">
                <StepIcon status={step.status} />
              </span>
              <span
                className={cn(
                  'min-w-0 flex-1 break-words leading-snug',
                  step.status === 'in_progress' && 'font-medium text-fg',
                  step.status === 'done' && 'text-fg-dim',
                  step.status === 'failed' && 'text-danger-ink',
                  step.status === 'skipped' && 'text-fg-dim line-through',
                  step.status === 'pending' && 'text-fg-dim',
                )}
              >
                {step.title}
              </span>
            </li>
          ))}
        </ol>
      )}
    </div>
  );
}
