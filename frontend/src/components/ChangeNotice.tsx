import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { useOptionalTheme } from '@/context/ThemeContext';
import {
  broadcastUiSync,
  dispatchLocalUiActions,
  executeAppControlUndo,
  fetchUndoStatuses,
  isSafeInternalRoute,
  parseUndoError,
  subscribeUiSync,
  type ChangeNoticeCategory,
  type ChangeNoticePayload,
  type ChangeNoticeState,
  type StageLink,
  type StaleUndoDetail,
  type UndoErrorResult,
} from '@/lib/uiActions';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

const CATEGORY_GLYPH: Record<ChangeNoticeCategory, string> = {
  theme: '◐',
  setting: '⚙',
  memory: '◆',
  thread: '≡',
  ui: '✦',
};

const MAX_TIMEOUT_MS = 2_147_483_647;

function extractCoveredRefreshStores(uiActions: unknown[]): Set<string> {
  const covered = new Set<string>();
  for (const raw of uiActions) {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) continue;
    const rec = raw as Record<string, unknown>;
    if (rec.action !== 'refresh_store') continue;
    const payload = rec.payload;
    if (!payload || typeof payload !== 'object' || Array.isArray(payload)) continue;
    const stores = (payload as Record<string, unknown>).stores;
    if (!Array.isArray(stores)) continue;
    for (const store of stores) {
      if (typeof store === 'string' && store.trim()) covered.add(store.trim());
    }
  }
  return covered;
}

function applyUndoSideEffects(
  refreshStores: string[],
  uiActions: unknown[],
  opts: {
    onUiActions?: (actions: unknown[]) => void;
    refreshTheme?: () => void | Promise<unknown>;
  },
): void {
  const uniqueStores = Array.from(
    new Set(refreshStores.map((s) => (typeof s === 'string' ? s.trim() : '')).filter(Boolean)),
  );
  const covered = extractCoveredRefreshStores(uiActions);
  const missingStores = uniqueStores.filter((s) => !covered.has(s));
  const actions: unknown[] = [...uiActions];
  if (missingStores.length > 0) {
    actions.push({ action: 'refresh_store', payload: { stores: missingStores } });
  }
  if (actions.length === 0) return;

  if (opts.onUiActions) {
    opts.onUiActions(actions);
    return;
  }

  const notified = dispatchLocalUiActions(actions);
  if (notified === 0 && uniqueStores.length > 0) {
    if (uniqueStores.includes('theme')) {
      void opts.refreshTheme?.();
    }
    broadcastUiSync({ type: 'refresh_store', stores: uniqueStores });
    if (typeof window !== 'undefined') {
      window.dispatchEvent(
        new CustomEvent('cognitrix:refresh-store', {
          detail: { stores: uniqueStores, entity_id: null },
        }),
      );
    }
  }
}

type NoticeViewState = 'applied' | 'busy' | 'undone' | 'stale' | 'expired' | 'forbidden' | 'error';

function isTimestampExpired(iso?: string | null): boolean {
  if (!iso) return false;
  const ts = Date.parse(iso);
  return Number.isFinite(ts) && ts <= Date.now();
}

function resolveInitialState(
  notice: ChangeNoticePayload,
  externalState?: ChangeNoticeState,
): NoticeViewState {
  const effective = externalState ?? notice.state;
  if (effective === 'undone') return 'undone';
  if (effective === 'expired') return 'expired';
  if (effective === 'stale') return 'stale';
  if (notice.undo_id && isTimestampExpired(notice.expires_at)) return 'expired';
  return 'applied';
}

function hasRenderableStageLink(
  link: StageLink | null | undefined,
  onOpenStage?: (stage: Record<string, unknown>, link: StageLink) => void,
): boolean {
  return Boolean(
    link && ((link.stage && onOpenStage) || (link.route && isSafeInternalRoute(link.route))),
  );
}

function StageLinkControl({
  link,
  onOpenStage,
  className,
}: {
  link: StageLink;
  onOpenStage?: (stage: Record<string, unknown>, link: StageLink) => void;
  className?: string;
}) {
  const baseClass = cn(
    'inline-flex min-h-[44px] items-center text-accent-ink underline-offset-2 hover:underline sm:min-h-0',
    className,
  );
  if (link.stage && onOpenStage) {
    return (
      <button type="button" onClick={() => onOpenStage(link.stage!, link)} className={baseClass}>
        {link.label}
      </button>
    );
  }
  if (link.route && isSafeInternalRoute(link.route)) {
    return (
      <Link to={link.route} className={baseClass}>
        {link.label}
      </Link>
    );
  }
  return null;
}

export interface ChangeNoticeProps {
  notice: ChangeNoticePayload;
  /** Hydrated or group-updated state override. */
  externalState?: ChangeNoticeState;
  /** Group-surfaced failure (e.g. from Undo all stopping on 409/403/5xx). */
  externalError?: UndoErrorResult | null;
  /** Called when this notice settles to undone or expired. */
  onStateChange?: (undoId: string, next: ChangeNoticeState) => void;
  /** Optional handler to open a Stage target instead of navigating. */
  onOpenStage?: (stage: Record<string, unknown>, link: StageLink) => void;
  /** Optional handler to apply UI actions returned by the Undo endpoint. */
  onUiActions?: (actions: unknown[]) => void;
  /** Compact styling when displayed inside an expanded ChangeNoticeGroup. */
  nested?: boolean;
  /** Disable individual undo actions while a parent bulk Undo all is running. */
  disabled?: boolean;
}

export function ChangeNotice({
  notice,
  externalState,
  externalError,
  onStateChange,
  onOpenStage,
  onUiActions,
  nested = false,
  disabled = false,
}: ChangeNoticeProps) {
  const theme = useOptionalTheme();
  const refreshTheme = theme?.refresh;

  const [viewState, setViewState] = useState<NoticeViewState>(() =>
    resolveInitialState(notice, externalState),
  );
  const [staleDetail, setStaleDetail] = useState<StaleUndoDetail | null>(null);
  const mountedRef = useRef(true);
  const prevUndoIdRef = useRef(notice.undo_id);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  // Reset local view state if the rendered notice switches to a different undo_id.
  useEffect(() => {
    if (prevUndoIdRef.current === notice.undo_id) return;
    prevUndoIdRef.current = notice.undo_id;
    setViewState(resolveInitialState(notice, externalState));
    setStaleDetail(null);
  }, [notice, externalState]);

  // Reconcile state when parent hydrates server status or completes bulk Undo all.
  useEffect(() => {
    if (externalState === 'undone') {
      setViewState('undone');
      setStaleDetail(null);
    } else if (externalState === 'expired') {
      setViewState('expired');
      setStaleDetail(null);
    } else if (externalState === 'stale') {
      setViewState('stale');
    }
  }, [externalState]);

  // Surface a group-initiated error directly on the offending notice.
  useEffect(() => {
    if (!externalError) return;
    if (externalError.kind === 'stale') {
      setViewState('stale');
      setStaleDetail(externalError.detail);
    } else if (externalError.kind === 'expired') {
      setViewState('expired');
      setStaleDetail(null);
    } else if (externalError.kind === 'forbidden') {
      setViewState('forbidden');
      setStaleDetail(null);
    } else {
      setViewState('error');
      setStaleDetail(null);
    }
  }, [externalError]);

  // Client-side expiry countdown from `expires_at`.
  useEffect(() => {
    if (!notice.undo_id || !notice.expires_at) return;
    if (viewState === 'undone' || viewState === 'expired' || viewState === 'busy') return;
    const expiryMs = Date.parse(notice.expires_at);
    if (!Number.isFinite(expiryMs)) return;

    const remaining = expiryMs - Date.now();
    if (remaining <= 0) {
      setViewState('expired');
      setStaleDetail(null);
      onStateChange?.(notice.undo_id, 'expired');
      return;
    }

    const timer = window.setTimeout(() => {
      if (!mountedRef.current) return;
      setViewState((prev) => (prev === 'undone' ? prev : 'expired'));
      setStaleDetail(null);
      if (notice.undo_id) onStateChange?.(notice.undo_id, 'expired');
    }, Math.min(remaining, MAX_TIMEOUT_MS));

    return () => window.clearTimeout(timer);
  }, [notice.undo_id, notice.expires_at, viewState, onStateChange]);

  // Cross-tab undo convergence via BroadcastChannel.
  useEffect(() => {
    const undoId = notice.undo_id;
    if (!undoId) return;
    return subscribeUiSync((msg) => {
      if (msg.type !== 'undo_settled' || msg.undo_id !== undoId) return;
      const next: ChangeNoticeState = msg.state === 'expired' ? 'expired' : 'undone';
      setViewState(next);
      setStaleDetail(null);
      onStateChange?.(undoId, next);
    });
  }, [notice.undo_id, onStateChange]);

  const handleUndo = useCallback(
    async (force = false) => {
      const undoId = notice.undo_id;
      if (!undoId || disabled) return;
      setViewState('busy');
      setStaleDetail(null);
      try {
        const res = await executeAppControlUndo(undoId, force ? { force: true } : undefined);
        // Completion effects must still run if this notice unmounts while the
        // request is in flight (e.g. a parent ChangeNoticeGroup collapses).
        onStateChange?.(undoId, 'undone');
        broadcastUiSync({ type: 'undo_settled', undo_id: undoId, state: 'undone' });
        applyUndoSideEffects(res.refresh_stores ?? [], res.ui_actions ?? [], {
          onUiActions,
          refreshTheme,
        });
        if (mountedRef.current) {
          setViewState('undone');
        }
      } catch (err) {
        const parsed = parseUndoError(err);
        if (parsed.kind === 'expired') {
          onStateChange?.(undoId, 'expired');
          broadcastUiSync({ type: 'undo_settled', undo_id: undoId, state: 'expired' });
        }
        if (!mountedRef.current) return;
        if (parsed.kind === 'stale') {
          setViewState('stale');
          setStaleDetail(parsed.detail);
        } else if (parsed.kind === 'expired') {
          setViewState('expired');
        } else if (parsed.kind === 'forbidden') {
          setViewState('forbidden');
        } else {
          setViewState('error');
        }
      }
    },
    [notice.undo_id, disabled, onStateChange, onUiActions, refreshTheme],
  );

  const glyph = CATEGORY_GLYPH[notice.category] ?? CATEGORY_GLYPH.setting;
  const stageLink = notice.stage_link ?? null;
  const reviewLink = staleDetail?.stage_link ?? stageLink;
  const showTopStageLink = hasRenderableStageLink(stageLink, onOpenStage);

  return (
    <div
      {...(!nested ? { role: 'status', 'aria-live': 'polite' as const } : {})}
      className={cn(
        'max-w-2xl text-[13px] text-fg',
        nested
          ? 'rounded-lg border border-line bg-panel-2 px-2.5 py-1.5'
          : 'rounded-[10px] border border-line border-l-[3px] border-l-accent-ink bg-panel px-3 py-2',
      )}
    >
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <span className="text-accent-ink" aria-hidden="true">
          {glyph}
        </span>

        {viewState === 'undone' ? (
          <>
            <span className="text-fg-dim line-through">{notice.label}</span>
            {notice.detail && (
              <span className="font-mono text-[12px] text-fg-dim line-through">{notice.detail}</span>
            )}
            <span className="text-fg-dim">{tr('ui.changeNotice.undone')}</span>
          </>
        ) : (
          <>
            <span className="font-medium text-fg">{notice.label}</span>
            {notice.detail && (
              <span className="font-mono text-[12px] text-fg-dim">{notice.detail}</span>
            )}
          </>
        )}

        {viewState === 'applied' && notice.undo_id && (
          <button
            type="button"
            disabled={disabled}
            onClick={() => void handleUndo(false)}
            className="inline-flex min-h-[44px] items-center text-accent-ink underline-offset-2 hover:underline disabled:opacity-60 sm:min-h-0"
          >
            {tr('ui.changeNotice.undo')}
          </button>
        )}

        {viewState === 'busy' && (
          <button
            type="button"
            disabled
            aria-busy="true"
            className="inline-flex min-h-[44px] items-center text-fg-dim opacity-60 sm:min-h-0"
          >
            {tr('ui.changeNotice.undoing')}
          </button>
        )}

        {viewState === 'expired' && <span className="text-fg-dim">{tr('ui.changeNotice.undoExpired')}</span>}

        {showTopStageLink && stageLink && (
          <>
            <span className="text-fg-dim" aria-hidden="true">
              ·
            </span>
            <StageLinkControl link={stageLink} onOpenStage={onOpenStage} />
          </>
        )}
      </div>

      {viewState === 'stale' && (
        <div
          role="alert"
          className="mt-1.5 flex flex-wrap items-center gap-x-2.5 gap-y-1 rounded-lg border border-warn-ink/35 bg-warn/15 px-2.5 py-1.5 text-[12.5px] text-warn-ink"
        >
          <span aria-hidden="true">▲</span>
          <span>{staleDetail?.message || tr('ui.changeNotice.changedSinceThenReviewBefore')}</span>
          {hasRenderableStageLink(reviewLink, onOpenStage) && reviewLink && (
            <StageLinkControl
              link={reviewLink}
              onOpenStage={onOpenStage}
              className="text-warn-ink"
            />
          )}
          <button
            type="button"
            disabled={disabled}
            onClick={() => void handleUndo(true)}
            className="inline-flex min-h-[44px] items-center font-medium text-warn-ink underline underline-offset-2 hover:opacity-85 disabled:opacity-60 sm:min-h-0"
          >
            {tr('ui.changeNotice.revertAnyway')}
          </button>
        </div>
      )}

      {viewState === 'forbidden' && (
        <div
          role="alert"
          className="mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-[12.5px] text-danger-ink"
        >
          <span aria-hidden="true">▲</span>
          <span>{tr('ui.changeNotice.adminAccessIsRequiredTo')}</span>
        </div>
      )}

      {viewState === 'error' && (
        <div
          role="alert"
          className="mt-1.5 flex flex-wrap items-center gap-x-2.5 gap-y-1 text-[12.5px] text-danger-ink"
        >
          <span aria-hidden="true">▲</span>
          <span>{tr('ui.changeNotice.couldNotUndoRightNow')}</span>
          <button
            type="button"
            disabled={disabled}
            onClick={() => void handleUndo(false)}
            className="inline-flex min-h-[44px] items-center font-medium text-accent-ink underline-offset-2 hover:underline disabled:opacity-60 sm:min-h-0"
          >
            {tr('ui.changeNotice.retry')}
          </button>
        </div>
      )}
    </div>
  );
}

export interface ChangeNoticeGroupProps {
  notices: ChangeNoticePayload[];
  onOpenStage?: (stage: Record<string, unknown>, link: StageLink) => void;
  onUiActions?: (actions: unknown[]) => void;
}

export function ChangeNoticeGroup({ notices, onOpenStage, onUiActions }: ChangeNoticeGroupProps) {
  const theme = useOptionalTheme();
  const refreshTheme = theme?.refresh;

  const [statesById, setStatesById] = useState<Record<string, ChangeNoticeState>>({});
  const [errorsById, setErrorsById] = useState<Record<string, UndoErrorResult>>({});
  const [expanded, setExpanded] = useState(false);
  const [bulkBusy, setBulkBusy] = useState(false);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const undoIdsKey = useMemo(
    () =>
      notices
        .map((n) => n.undo_id)
        .filter((id): id is string => Boolean(id))
        .join(','),
    [notices],
  );

  // Hydrate server undo states once per undoIdsKey (best-effort; ignores network/API errors).
  // Mark hydrated only when an active effect accepts the response so React StrictMode's
  // mount -> cleanup -> remount cycle still completes hydration.
  const hydratedRef = useRef<string | null>(null);
  useEffect(() => {
    if (!undoIdsKey || hydratedRef.current === undoIdsKey) return;
    const ids = undoIdsKey.split(',').filter(Boolean);
    if (!ids.length) return;

    let alive = true;
    void fetchUndoStatuses(ids)
      .then((states) => {
        if (!alive) return;
        hydratedRef.current = undoIdsKey;
        if (!Object.keys(states).length) return;
        setStatesById((prev) => {
          const next = { ...prev };
          let changed = false;
          for (const [id, serverState] of Object.entries(states)) {
            const current = prev[id];
            if (current === 'undone' || current === 'expired') continue;
            if (current !== serverState) {
              next[id] = serverState;
              changed = true;
            }
          }
          return changed ? next : prev;
        });
      })
      .catch(() => {
        // Best-effort hydration; leave initial client state intact.
      });

    return () => {
      alive = false;
    };
  }, [undoIdsKey]);

  // Keep group summary synchronized when another tab settles an undo.
  useEffect(() => {
    if (!undoIdsKey) return;
    const tracked = new Set(undoIdsKey.split(',').filter(Boolean));
    return subscribeUiSync((msg) => {
      if (msg.type !== 'undo_settled' || !tracked.has(msg.undo_id)) return;
      setStatesById((prev) => ({ ...prev, [msg.undo_id]: msg.state }));
    });
  }, [undoIdsKey]);

  const handleStateChange = useCallback((undoId: string, next: ChangeNoticeState) => {
    if (!mountedRef.current) return;
    setStatesById((prev) => (prev[undoId] === next ? prev : { ...prev, [undoId]: next }));
    setErrorsById((prev) => {
      if (!(undoId in prev)) return prev;
      const copy = { ...prev };
      delete copy[undoId];
      return copy;
    });
  }, []);

  if (!notices.length) return null;

  if (notices.length === 1) {
    const only = notices[0];
    const undoId = only.undo_id ?? undefined;
    return (
      <ChangeNotice
        key={undoId}
        notice={only}
        externalState={undoId ? statesById[undoId] : undefined}
        externalError={undoId ? errorsById[undoId] ?? null : null}
        onStateChange={handleStateChange}
        onOpenStage={onOpenStage}
        onUiActions={onUiActions}
      />
    );
  }

  const effectiveStateOf = (notice: ChangeNoticePayload): ChangeNoticeState => {
    if (notice.undo_id && statesById[notice.undo_id]) return statesById[notice.undo_id];
    if (notice.state === 'undone') return 'undone';
    if (notice.state === 'expired') return 'expired';
    if (notice.state === 'stale') return 'stale';
    if (notice.undo_id && isTimestampExpired(notice.expires_at)) return 'expired';
    return 'applied';
  };

  const remainingApplied = notices.filter(
    (n): n is ChangeNoticePayload & { undo_id: string } =>
      Boolean(n.undo_id) && effectiveStateOf(n) === 'applied',
  );
  const allUndone = notices.every((n) => effectiveStateOf(n) === 'undone');
  const leadGlyph = CATEGORY_GLYPH[notices[0].category] ?? CATEGORY_GLYPH.setting;
  const n = notices.length;

  const handleUndoAll = async () => {
    if (bulkBusy || !remainingApplied.length) return;
    setBulkBusy(true);
    const refreshStores = new Set<string>();
    const pendingUiActions: unknown[] = [];
    // Strictly LIFO: undo from the last applied change back to the first.
    const lifoQueue = [...remainingApplied].reverse();

    try {
      for (const item of lifoQueue) {
        if (!mountedRef.current) break;
        try {
          const res = await executeAppControlUndo(item.undo_id);
          broadcastUiSync({ type: 'undo_settled', undo_id: item.undo_id, state: 'undone' });
          for (const store of res.refresh_stores ?? []) {
            refreshStores.add(store);
          }
          if (res.ui_actions?.length) {
            pendingUiActions.push(...res.ui_actions);
          }
          if (!mountedRef.current) break;
          setStatesById((prev) => ({ ...prev, [item.undo_id]: 'undone' }));
          setErrorsById((prev) => {
            if (!(item.undo_id in prev)) return prev;
            const copy = { ...prev };
            delete copy[item.undo_id];
            return copy;
          });
        } catch (err) {
          const parsed = parseUndoError(err);
          if (parsed.kind === 'expired') {
            broadcastUiSync({ type: 'undo_settled', undo_id: item.undo_id, state: 'expired' });
          }
          if (!mountedRef.current) break;
          if (parsed.kind === 'expired') {
            setStatesById((prev) => ({ ...prev, [item.undo_id]: 'expired' }));
          } else {
            setErrorsById((prev) => ({ ...prev, [item.undo_id]: parsed }));
          }
          setExpanded(true);
          break;
        }
      }
    } finally {
      if (mountedRef.current) {
        setBulkBusy(false);
      }
      applyUndoSideEffects(Array.from(refreshStores), pendingUiActions, {
        onUiActions,
        refreshTheme,
      });
    }
  };

  return (
    <div
      role="status"
      aria-live="polite"
      className="max-w-2xl rounded-[10px] border border-line border-l-[3px] border-l-accent-ink bg-panel px-3 py-2 text-[13px] text-fg"
    >
      <div className="flex flex-wrap items-center gap-x-2.5 gap-y-1">
        <button
          type="button"
          aria-expanded={expanded}
          onClick={() => setExpanded((prev) => !prev)}
          className="inline-flex min-h-[44px] items-center gap-1.5 text-left text-fg hover:text-accent-ink sm:min-h-0"
        >
          <span className="text-accent-ink" aria-hidden="true">
            {leadGlyph}
          </span>
          <span className={cn(allUndone ? 'text-fg-dim line-through' : 'font-medium')}>
            {allUndone
              ? tr('ui.changeNotice.nChangesUndone', { n })
              : tr('ui.changeNotice.nChangesApplied', { n })}
          </span>
          <span className="text-[11px] text-fg-dim" aria-hidden="true">
            {expanded ? '▾' : '▸'}
          </span>
        </button>

        {bulkBusy ? (
          <button
            type="button"
            disabled
            aria-busy="true"
            className="inline-flex min-h-[44px] items-center text-fg-dim opacity-60 sm:min-h-0"
          >
            {tr('ui.changeNotice.undoing')}
          </button>
        ) : remainingApplied.length > 0 ? (
          <button
            type="button"
            onClick={() => void handleUndoAll()}
            className="inline-flex min-h-[44px] items-center text-accent-ink underline-offset-2 hover:underline sm:min-h-0"
          >
            {tr('ui.changeNotice.undoAll')}
          </button>
        ) : null}
      </div>

      {expanded && (
        <div className="mt-2 space-y-1.5">
          {notices.map((notice, index) => {
            const undoId = notice.undo_id ?? undefined;
            return (
              <ChangeNotice
                key={undoId || `${notice.category}-${notice.label}-${index}`}
                notice={notice}
                externalState={undoId ? statesById[undoId] : undefined}
                externalError={undoId ? errorsById[undoId] ?? null : null}
                onStateChange={handleStateChange}
                onOpenStage={onOpenStage}
                onUiActions={onUiActions}
                disabled={bulkBusy}
                nested
              />
            );
          })}
        </div>
      )}
    </div>
  );
}
