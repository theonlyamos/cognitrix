import {
  InlineWidgetHost,
  parseWidgetFields,
  resolveSafeApiEndpoint,
} from '@/components/widgets';
import type { InlineWidgetPayload, StageLink } from '@/lib/uiActions';

export { parseWidgetFields, resolveSafeApiEndpoint };

export interface InlineWidgetCardProps {
  widget: InlineWidgetPayload;
  onOpenStage?: (stage: Record<string, unknown>, link: StageLink) => void;
  activeApprovalIds?: ReadonlySet<string> | string[];
}

export function InlineWidgetCard({
  widget,
  onOpenStage,
  activeApprovalIds,
}: InlineWidgetCardProps) {
  return (
    <InlineWidgetHost
      widget={widget}
      onOpenStage={onOpenStage}
      activeApprovalIds={activeApprovalIds}
    />
  );
}

export interface WidgetGroupProps {
  widgets: InlineWidgetPayload[];
  onOpenStage?: (stage: Record<string, unknown>, link: StageLink) => void;
  activeApprovalIds?: ReadonlySet<string> | string[];
}

export function WidgetGroup({
  widgets,
  onOpenStage,
  activeApprovalIds,
}: WidgetGroupProps) {
  if (!widgets.length) return null;
  return (
    <div className="space-y-2">
      {widgets.map((widget, index) => (
        <InlineWidgetCard
          key={widget.widget_id || `${widget.kind}-${index}`}
          widget={widget}
          onOpenStage={onOpenStage}
          activeApprovalIds={activeApprovalIds}
        />
      ))}
    </div>
  );
}
