import { useId, useState } from 'react';
import {
  AlertOctagon,
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Info,
  MessageSquare,
  type LucideIcon,
} from 'lucide-react';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

export type CardCalloutTone = 'neutral' | 'info' | 'ok' | 'warn' | 'danger';

export interface CardCalloutProps {
  title?: string;
  text: string;
  tone?: CardCalloutTone;
  collapsible?: boolean;
  defaultCollapsed?: boolean;
}

const TONE_CONFIG: Record<
  CardCalloutTone,
  {
    Icon: LucideIcon;
    label: string;
    borderClass: string;
    bgClass: string;
    iconClass: string;
  }
> = {
  neutral: {
    Icon: MessageSquare,
    get label() { return tr('ui.cards.primitives.cardCallout.note'); },
    borderClass: 'border-l-fg-dim',
    bgClass: 'bg-panel-2/60',
    iconClass: 'text-fg-dim',
  },
  info: {
    Icon: Info,
    get label() { return tr('ui.cards.primitives.cardCallout.information'); },
    borderClass: 'border-l-info-ink',
    bgClass: 'bg-info/10',
    iconClass: 'text-info-ink',
  },
  ok: {
    Icon: CheckCircle2,
    get label() { return tr('ui.cards.primitives.cardCallout.success'); },
    borderClass: 'border-l-[var(--ok-ink,var(--ok))]',
    bgClass: 'bg-ok/10',
    iconClass: 'text-[var(--ok-ink,var(--ok))]',
  },
  warn: {
    Icon: AlertTriangle,
    get label() { return tr('ui.cards.primitives.cardCallout.warning'); },
    borderClass: 'border-l-warn-ink',
    bgClass: 'bg-warn/10',
    iconClass: 'text-warn-ink',
  },
  danger: {
    Icon: AlertOctagon,
    get label() { return tr('ui.cards.primitives.cardCallout.error'); },
    borderClass: 'border-l-danger-ink',
    bgClass: 'bg-danger/10',
    iconClass: 'text-danger-ink',
  },
};

export function CardCallout({
  title,
  text,
  tone = 'neutral',
  collapsible = false,
  defaultCollapsed = false,
}: CardCalloutProps) {
  const [collapsed, setCollapsed] = useState(collapsible ? defaultCollapsed : false);
  const bodyId = useId();
  const safeTone: CardCalloutTone =
    typeof tone === 'string' && Object.prototype.hasOwnProperty.call(TONE_CONFIG, tone)
      ? tone
      : 'neutral';
  const { Icon, label, borderClass, bgClass, iconClass } = TONE_CONFIG[safeTone] ?? TONE_CONFIG.neutral;

  const isExpanded = !collapsible || !collapsed;

  return (
    <div
      role={safeTone === 'danger' ? 'alert' : 'note'}
      data-tone={safeTone}
      className={cn(
        'rounded-md border border-line border-l-[3px] px-3.5 py-2.5 text-fg',
        borderClass,
        bgClass,
      )}
    >
      {collapsible ? (
        <div>
          <button
            type="button"
            aria-expanded={isExpanded}
            aria-controls={bodyId}
            onClick={() => setCollapsed((prev) => !prev)}
            className="flex min-h-11 w-full items-center gap-2 text-left text-[13.5px] font-semibold text-fg transition-colors hover:opacity-90 motion-reduce:transition-none md:min-h-0"
          >
            <Icon className={cn('h-4 w-4 flex-none', iconClass)} aria-hidden="true" />
            <span className="sr-only">{label}: </span>
            <span className="min-w-0 flex-1">{title || label}</span>
            {isExpanded ? (
              <ChevronDown className="h-4 w-4 flex-none text-fg-dim" aria-hidden="true" />
            ) : (
              <ChevronRight className="h-4 w-4 flex-none text-fg-dim" aria-hidden="true" />
            )}
          </button>
          {isExpanded && (
            <div id={bodyId} className="mt-1.5 pl-6 text-[13.5px] leading-relaxed text-fg whitespace-pre-wrap">
              {text}
            </div>
          )}
        </div>
      ) : (
        <div className="flex items-start gap-2.5">
          <Icon className={cn('mt-0.5 h-4 w-4 flex-none', iconClass)} aria-hidden="true" />
          <div className="min-w-0 flex-1 space-y-1">
            <span className="sr-only">{label}: </span>
            {title && <div className="text-[13.5px] font-semibold leading-snug text-fg">{title}</div>}
            <div className="text-[13.5px] leading-relaxed text-fg whitespace-pre-wrap">{text}</div>
          </div>
        </div>
      )}
    </div>
  );
}
