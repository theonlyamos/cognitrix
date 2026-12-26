import { Link } from 'react-router-dom';
import { SlidersHorizontal } from 'lucide-react';
import { AuthSecretCardWidget } from '@/components/widgets/AuthSecretCardWidget';
import { InboxStackWidget } from '@/components/widgets/InboxStackWidget';
import { LiveRunStripWidget } from '@/components/widgets/LiveRunStripWidget';
import { SettingsCardWidget } from '@/components/widgets/SettingsCardWidget';
import { tr } from '@/lib/i18n';
import { isSafeInternalRoute, type InlineWidgetPayload, type StageLink } from '@/lib/uiActions';

export interface InlineWidgetHostProps {
  widget: InlineWidgetPayload;
  onOpenStage?: (stage: Record<string, unknown>, link: StageLink) => void;
  activeApprovalIds?: ReadonlySet<string> | string[];
}

export function InlineWidgetHost({
  widget,
  onOpenStage,
  activeApprovalIds,
}: InlineWidgetHostProps) {
  switch (widget.kind) {
    case 'auth_secret_card':
      return <AuthSecretCardWidget widget={widget} onOpenStage={onOpenStage} />;
    case 'settings_card':
      return <SettingsCardWidget widget={widget} onOpenStage={onOpenStage} />;
    case 'inbox_stack':
      return (
        <InboxStackWidget
          widget={widget}
          onOpenStage={onOpenStage}
          activeApprovalIds={activeApprovalIds}
        />
      );
    case 'live_run_strip':
      return <LiveRunStripWidget widget={widget} onOpenStage={onOpenStage} />;
    default: {
      const data = widget.data && typeof widget.data === 'object' ? widget.data : {};
      const note = typeof data.note === 'string' && data.note.trim() ? data.note.trim() : '';
      const stageLink = widget.stage_link ?? null;
      const showStageLink = Boolean(
        stageLink && ((stageLink.stage && onOpenStage) || (stageLink.route && isSafeInternalRoute(stageLink.route))),
      );

      return (
        <div
          data-widget-id={widget.widget_id || undefined}
          data-widget-kind={widget.kind}
          className="max-w-2xl rounded-[10px] border border-line border-l-[3px] border-l-accent-ink bg-panel px-3.5 py-2.5 text-[13px] text-fg"
        >
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div className="min-w-0 space-y-0.5">
              <div className="flex items-center gap-1.5 font-medium text-fg">
                <SlidersHorizontal size={14} className="shrink-0 text-accent-ink" aria-hidden="true" />
                <span>{widget.title || tr('ui.inlineWidgetCard.settings')}</span>
              </div>
              {widget.subtitle && <p className="text-[12.5px] text-fg-dim">{widget.subtitle}</p>}
              {note && <p className="text-[12px] text-fg-dim">{note}</p>}
            </div>
            {showStageLink && stageLink && (
              stageLink.stage && onOpenStage ? (
                <button
                  type="button"
                  onClick={() => onOpenStage(stageLink.stage!, stageLink)}
                  className="inline-flex min-h-[44px] shrink-0 items-center gap-1 text-[12.5px] font-medium text-accent-ink underline-offset-2 hover:underline sm:min-h-0"
                >
                  {stageLink.label}
                </button>
              ) : stageLink.route && isSafeInternalRoute(stageLink.route) ? (
                <Link
                  to={stageLink.route}
                  className="inline-flex min-h-[44px] shrink-0 items-center gap-1 text-[12.5px] font-medium text-accent-ink underline-offset-2 hover:underline sm:min-h-0"
                >
                  {stageLink.label}
                </Link>
              ) : null
            )}
          </div>
        </div>
      );
    }
  }
}
