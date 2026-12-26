import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { CheckCircle2, HelpCircle, Inbox } from 'lucide-react';
import { Tier2ApprovalCard, type Tier2SettledState } from '@/components/widgets/Tier2ApprovalCard';
import {
  useOptionalNotifications,
  type InboxApproval,
  type InboxItem,
  type InboxQuestion,
} from '@/context/NotificationsContext';
import { api, errorMessage } from '@/lib/api';
import { answerApproval } from '@/lib/approvals';
import { isSafeInternalRoute, type InlineWidgetPayload, type StageLink } from '@/lib/uiActions';
import { cn } from '@/lib/utils';

function getHttpStatus(err: unknown): number | undefined {
  if (!err || typeof err !== 'object') return undefined;
  const e = err as { response?: { status?: number }; status?: number };
  return e.response?.status ?? e.status;
}

function StageLinkControl({
  link,
  onOpenStage,
}: {
  link: StageLink;
  onOpenStage?: (stage: Record<string, unknown>, link: StageLink) => void;
}) {
  const cls =
    'inline-flex min-h-[44px] items-center text-[12px] font-medium text-accent-ink underline-offset-2 hover:underline sm:min-h-0';
  if (link.stage && onOpenStage) {
    return (
      <button type="button" onClick={() => onOpenStage(link.stage!, link)} className={cls}>
        {link.label}
      </button>
    );
  }
  if (link.route && isSafeInternalRoute(link.route)) {
    return (
      <Link to={link.route} className={cls}>
        {link.label}
      </Link>
    );
  }
  return null;
}

function QuestionRow({
  item,
  canEdit,
  settledState,
  onAnswered,
  onSettled,
}: {
  item: InboxQuestion;
  canEdit: boolean;
  settledState?: Tier2SettledState;
  onAnswered: (id: string) => void;
  onSettled: (id: string, state: Tier2SettledState) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [text, setText] = useState('');
  const [error, setError] = useState<string | null>(null);
  const q = item.question ?? { request_id: item.id };

  const submitAnswer = useCallback(
    async (body: { option_id?: string; text?: string }) => {
      if (!canEdit || busy) return;
      setBusy(true);
      setError(null);
      try {
        await api.post('/agents/question', {
          request_id: item.id,
          action: 'answer',
          ...body,
        });
        onAnswered(item.id);
      } catch (err) {
        const status = getHttpStatus(err);
        if (status === 409 || status === 404) {
          onSettled(item.id, 'resolved_elsewhere');
        } else if (status === 410) {
          onSettled(item.id, 'expired');
        } else {
          setError(errorMessage(err, 'Could not send answer.')); // i18n-ignore
        }
      } finally {
        setBusy(false);
      }
    },
    [canEdit, busy, item.id, onAnswered, onSettled],
  );

  if (settledState === 'resolved_elsewhere' || settledState === 'expired') {
    return (
      <div
        role="status"
        className="inline-flex items-center rounded-full border border-line bg-panel-2 px-3 py-1 text-[12px] text-fg-dim"
      >
        {settledState === 'resolved_elsewhere'
          ? 'Resolved on another device' // i18n-ignore
          : 'Request expired' // i18n-ignore
        }
      </div>
    );
  }

  return (
    <div className="rounded-xl border border-info-ink/35 border-l-4 border-l-info-ink bg-panel p-3 text-[13px] text-fg">
      <div className="flex items-center gap-1.5 font-mono text-[10.5px] uppercase tracking-wider text-info-ink">
        <HelpCircle size={13} aria-hidden="true" />
        {/* i18n-ignore */}
        <span>Question{item.agent_name ? ` · ${item.agent_name}` : ''}</span>
      </div>
      <div className="mt-1.5 font-medium text-fg">
        {/* i18n-ignore */}
        {String(q.prompt || q.header || 'Agent question')}
      </div>
      {typeof q.details === 'string' && q.details && (
        <p className="mt-1 text-[12px] text-fg-dim">{q.details}</p>
      )}

      {Array.isArray(q.options) && q.options.length > 0 && (
        <div className="mt-2.5 flex flex-wrap gap-1.5">
          {q.options.map((opt) => (
            <button
              key={opt.id}
              type="button"
              disabled={!canEdit || busy}
              onClick={() => void submitAnswer({ option_id: opt.id })}
              className={cn(
                'min-h-[36px] rounded-lg border px-2.5 py-1 text-left text-[12.5px] transition-colors disabled:opacity-50',
                opt.id === q.recommended_option_id
                  ? 'border-accent-ink bg-accent/10 font-medium text-fg'
                  : 'border-line bg-panel-2 text-fg hover:border-fg-dim',
              )}
            >
              {opt.label}
            </button>
          ))}
        </div>
      )}

      {q.allow_free_text !== false && (
        <form
          className="mt-2.5 flex gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            if (text.trim()) void submitAnswer({ text: text.trim() });
          }}
        >
          <input
            type="text"
            aria-label="Reply to question" // i18n-ignore
            placeholder="Type your answer…" // i18n-ignore
            disabled={!canEdit || busy}
            value={text}
            onChange={(e) => setText(e.target.value)}
            className="h-9 min-w-0 flex-1 rounded-lg border border-line bg-panel-2 px-2.5 text-[12.5px] text-fg outline-none focus:border-accent disabled:opacity-50"
          />
          <button
            type="submit"
            disabled={!canEdit || busy || !text.trim()}
            className="inline-flex min-h-[36px] items-center rounded-lg bg-accent px-3 py-1 text-[12.5px] font-medium text-accent-foreground disabled:opacity-50"
          >
            {/* i18n-ignore */}
            Send
          </button>
        </form>
      )}

      {error && (
        <p role="alert" className="mt-2 text-[12px] text-danger-ink">
          {error}
        </p>
      )}
    </div>
  );
}

export interface InboxStackWidgetProps {
  widget: InlineWidgetPayload;
  onOpenStage?: (stage: Record<string, unknown>, link: StageLink) => void;
  activeApprovalIds?: ReadonlySet<string> | string[];
}

export function InboxStackWidget({
  widget,
  onOpenStage,
  activeApprovalIds,
}: InboxStackWidgetProps) {
  const data = widget.data && typeof widget.data === 'object' ? widget.data : {};
  const hasExplicitItems = Array.isArray(data.items);
  const explicitItems = useMemo(
    () => (hasExplicitItems ? (data.items as InboxItem[]) : null),
    [hasExplicitItems, data.items],
  );
  const notifications = useOptionalNotifications();
  const canEdit = widget.can_edit !== false;

  const [fetchedItems, setFetchedItems] = useState<InboxItem[] | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [answeredIds, setAnsweredIds] = useState<Set<string>>(() => new Set());
  const [answeredCount, setAnsweredCount] = useState(0);
  const [settledMap, setSettledMap] = useState<Record<string, Tier2SettledState>>({});
  const seenReportedRef = useRef<Set<string>>(new Set());
  const fetchedOnceRef = useRef(false);

  useEffect(() => {
    if (explicitItems !== null || notifications !== null || fetchedOnceRef.current) return;
    fetchedOnceRef.current = true;
    let alive = true;
    setLoading(true);
    api
      .get<{ items?: InboxItem[] }>('/inbox')
      .then((res) => {
        if (!alive) return;
        setFetchedItems(Array.isArray(res.data?.items) ? res.data.items : []);
      })
      .catch((err) => {
        if (!alive) return;
        setLoadError(errorMessage(err, 'Could not load inbox items.')); // i18n-ignore
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [explicitItems, notifications]);

  const rawItems: InboxItem[] = useMemo(() => {
    if (explicitItems !== null) return explicitItems;
    if (notifications !== null) return notifications.inbox;
    return fetchedItems ?? [];
  }, [explicitItems, notifications, fetchedItems]);

  const activeSet = useMemo(() => {
    if (!activeApprovalIds) return new Set<string>();
    return new Set(activeApprovalIds);
  }, [activeApprovalIds]);

  const visibleItems = useMemo(
    () =>
      rawItems.filter((item) => {
        if (!item || typeof item !== 'object' || !item.id) return false;
        if (answeredIds.has(item.id)) return false;
        if (item.kind === 'approval' && activeSet.has(item.id)) return false;
        return true;
      }),
    [rawItems, answeredIds, activeSet],
  );

  // Best-effort seen reporting once per visible approval ID.
  useEffect(() => {
    for (const item of visibleItems) {
      if (item.kind !== 'approval') continue;
      if (settledMap[item.id]) continue;
      if (seenReportedRef.current.has(item.id)) continue;
      seenReportedRef.current.add(item.id);
      void api.post('/agents/approval/seen', { request_id: item.id }).catch(() => {});
    }
  }, [visibleItems, settledMap]);

  const markAnswered = useCallback(
    (id: string) => {
      setAnsweredIds((prev) => {
        if (prev.has(id)) return prev;
        const next = new Set(prev);
        next.add(id);
        return next;
      });
      setAnsweredCount((c) => c + 1);
      if (notifications?.refreshInbox) {
        void notifications.refreshInbox();
      }
    },
    [notifications],
  );

  const markSettled = useCallback((id: string, state: Tier2SettledState) => {
    setSettledMap((prev) => ({ ...prev, [id]: state }));
  }, []);

  const handleApprovalDecision = useCallback(
    async (item: InboxApproval, approved: boolean) => {
      try {
        await answerApproval(item, approved);
        markAnswered(item.id);
      } catch (err) {
        const status = getHttpStatus(err);
        if (status === 409 || status === 404) {
          markSettled(item.id, 'resolved_elsewhere');
          return;
        }
        if (status === 410) {
          markSettled(item.id, 'expired');
          return;
        }
        throw err;
      }
    },
    [markAnswered, markSettled],
  );

  const stageLink: StageLink | null =
    widget.stage_link
    ?? (onOpenStage
      ? { label: 'Open Inbox', route: '/inbox', stage: { kind: 'inbox' } } // i18n-ignore
      : { label: 'Open Inbox', route: '/inbox' }); // i18n-ignore

  if (loading && rawItems.length === 0) {
    return (
      <div
        data-widget-id={widget.widget_id || undefined}
        data-widget-kind="inbox_stack"
        className="max-w-2xl rounded-xl border border-line bg-panel px-3.5 py-2.5 text-[12.5px] text-fg-dim"
      >
        {/* i18n-ignore */}
        Loading inbox…
      </div>
    );
  }

  if (!loadError && visibleItems.length === 0) {
    return (
      <div
        role="status"
        data-widget-id={widget.widget_id || undefined}
        data-widget-kind="inbox_stack"
        className="inline-flex max-w-2xl items-center gap-2 rounded-full border border-ok/35 bg-ok/12 px-3 py-1 text-[12px] font-medium text-ok"
      >
        <CheckCircle2 size={13} aria-hidden="true" />
        <span>
          {answeredCount > 0
            ? // i18n-ignore
              `✓ All caught up · ${answeredCount} answered`
            : // i18n-ignore
              '✓ All caught up'}
        </span>
      </div>
    );
  }

  return (
    <div
      data-widget-id={widget.widget_id || undefined}
      data-widget-kind="inbox_stack"
      className="max-w-2xl space-y-2.5 rounded-xl border border-line bg-panel p-3.5 text-[13px] text-fg"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 font-medium text-fg">
          <Inbox size={14} className="shrink-0 text-warn-ink" aria-hidden="true" />
          {/* i18n-ignore */}
          <span>{widget.title || 'Needs your review'}</span>
          <span className="rounded-full bg-warn/15 px-2 py-0.5 text-[11px] font-medium text-warn-ink">
            {visibleItems.length}
          </span>
        </div>
        {stageLink && <StageLinkControl link={stageLink} onOpenStage={onOpenStage} />}
      </div>

      {widget.subtitle && <p className="text-[12.5px] text-fg-dim">{widget.subtitle}</p>}

      {loadError && (
        <div role="alert" className="text-[12px] text-danger-ink">
          {loadError}
        </div>
      )}

      <div className="space-y-2">
        {visibleItems.map((item) => {
          if (item.kind === 'approval') {
            const rawCategories = (item as { categories?: unknown }).categories;
            const categories = Array.isArray(rawCategories)
              ? rawCategories.filter((c): c is string => typeof c === 'string')
              : undefined;
            return (
              <Tier2ApprovalCard
                key={item.id}
                approval={{
                  id: item.id,
                  request_id: item.id,
                  tool_name: item.tool_name,
                  params: item.params,
                  risk_level: item.risk_level,
                  ...(categories ? { categories } : {}),
                  details: item.details,
                  needs_device: item.needs_device,
                  agent_name: item.agent_name,
                  task_title: item.task_title,
                  source: item.source,
                }}
                disabled={!canEdit}
                settledState={settledMap[item.id] ?? null}
                onApprove={() => handleApprovalDecision(item, true)}
                onDeny={() => handleApprovalDecision(item, false)}
              />
            );
          }

          if (item.kind === 'question') {
            return (
              <QuestionRow
                key={item.id}
                item={item}
                canEdit={canEdit}
                settledState={settledMap[item.id]}
                onAnswered={markAnswered}
                onSettled={markSettled}
              />
            );
          }

          const title =
            item.kind === 'skill_draft'
              ? item.name
              : item.title;
          return (
            <div
              key={item.id}
              className="flex items-center justify-between gap-2 rounded-lg border border-line bg-panel-2 px-3 py-2 text-[12.5px]"
            >
              <span className="truncate font-medium text-fg">{title}</span>
              {stageLink && <StageLinkControl link={stageLink} onOpenStage={onOpenStage} />}
            </div>
          );
        })}
      </div>
    </div>
  );
}
