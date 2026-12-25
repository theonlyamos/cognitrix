import { useCallback, useEffect, useRef } from 'react';
import {
  broadcastUiSync,
  isSafeInternalRoute,
  parseChangeNotice,
  subscribeLocalUiActions,
  subscribeUiSync,
  type ChangeNoticePayload,
  type StoreKey,
  type UiActionEvent,
  type UiActionPayloadMap,
} from '@/lib/uiActions';

export { isSafeInternalRoute };

export const APPLIED_ACTIONS_STORAGE_KEY = 'cognitrix:ui-actions:applied';
export const MAX_APPLIED_ACTION_IDS = 500;

const VALID_UI_ACTIONS = new Set<keyof UiActionPayloadMap>([
  'open_stage',
  'close_stage',
  'navigate',
  'set_ui',
  'refresh_store',
  'change_notice',
  'manage_thread',
  'highlight_widget',
]);

const isRecord = (v: unknown): v is Record<string, unknown> =>
  Boolean(v) && typeof v === 'object' && !Array.isArray(v);

function readAppliedIds(): string[] {
  if (typeof sessionStorage === 'undefined') return [];
  try {
    const raw = sessionStorage.getItem(APPLIED_ACTIONS_STORAGE_KEY);
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter((item): item is string => typeof item === 'string' && item.length > 0).slice(-MAX_APPLIED_ACTION_IDS);
  } catch {
    return [];
  }
}

function writeAppliedIds(ids: string[]): void {
  if (typeof sessionStorage === 'undefined') return;
  try {
    sessionStorage.setItem(APPLIED_ACTIONS_STORAGE_KEY, JSON.stringify(ids.slice(-MAX_APPLIED_ACTION_IDS)));
  } catch {
    // Best-effort: restricted storage or quota errors must not break UI action handling.
  }
}

function dedupeKeyFor(action: keyof UiActionPayloadMap, payload: Record<string, unknown>): string {
  switch (action) {
    case 'set_ui':
      return `set_ui:${typeof payload.key === 'string' ? payload.key : ''}`;
    case 'highlight_widget':
      return `highlight_widget:${typeof payload.widget_id === 'string' ? payload.widget_id : ''}`;
    case 'manage_thread':
      return `manage_thread:${typeof payload.target_session_id === 'string' ? payload.target_session_id : ''}`;
    case 'refresh_store': {
      const stores = Array.isArray(payload.stores)
        ? payload.stores.filter((s): s is string => typeof s === 'string').sort().join(',')
        : '';
      return `refresh_store:${stores}`;
    }
    case 'change_notice':
      return `change_notice:${typeof payload.undo_id === 'string' ? payload.undo_id : ''}`;
    default:
      return action;
  }
}

export interface UseUiActionBusOptions {
  /** Active chat session id. When provided, events tagged with another session_id are ignored. */
  sessionId?: string | null;
  /** Listen for cross-tab `refresh_store` messages on BroadcastChannel (default: true). */
  syncAcrossTabs?: boolean;
  onOpenStage?: (payload: UiActionPayloadMap['open_stage'], event: UiActionEvent<'open_stage'>) => void;
  onCloseStage?: (payload: UiActionPayloadMap['close_stage'], event: UiActionEvent<'close_stage'>) => void;
  onNavigate?: (payload: UiActionPayloadMap['navigate'], event: UiActionEvent<'navigate'>) => void;
  onSetUi?: (payload: UiActionPayloadMap['set_ui'], event: UiActionEvent<'set_ui'>) => void;
  onRefreshStore?: (
    payload: UiActionPayloadMap['refresh_store'],
    event?: UiActionEvent<'refresh_store'>,
  ) => void;
  onHighlightWidget?: (
    payload: UiActionPayloadMap['highlight_widget'],
    event: UiActionEvent<'highlight_widget'>,
  ) => void;
  onChangeNotice?: (
    payload: ChangeNoticePayload,
    event: UiActionEvent<'change_notice'>,
  ) => void;
  onManageThread?: (
    payload: UiActionPayloadMap['manage_thread'],
    event: UiActionEvent<'manage_thread'>,
  ) => void;
}

export interface UseUiActionBusResult {
  /** Process a raw SSE event; returns true if a valid `ui_action` was dispatched. */
  handleEvent: (raw: unknown) => boolean;
  /** Dispatch UI actions returned directly from an HTTP response (e.g. Undo). */
  dispatchActions: (actions: unknown[]) => number;
  /** Reset monotonic per-key sequence watermarks (e.g. when starting a new turn). */
  resetSequence: () => void;
}

export function useUiActionBus(options: UseUiActionBusOptions = {}): UseUiActionBusResult {
  const { sessionId, syncAcrossTabs = true } = options;

  const handlersRef = useRef(options);
  handlersRef.current = options;

  const sessionIdRef = useRef<string | null | undefined>(sessionId);
  const seqWatermarkRef = useRef<Map<string, number>>(new Map());
  const appliedListRef = useRef<string[] | null>(null);
  const appliedSetRef = useRef<Set<string> | null>(null);

  const ensureAppliedStore = useCallback((): { list: string[]; set: Set<string> } => {
    if (appliedListRef.current === null || appliedSetRef.current === null) {
      const initial = readAppliedIds();
      appliedListRef.current = initial;
      appliedSetRef.current = new Set(initial);
    }
    return { list: appliedListRef.current, set: appliedSetRef.current };
  }, []);

  const recordAppliedId = useCallback(
    (actionId: string) => {
      const { list, set } = ensureAppliedStore();
      if (set.has(actionId)) return;
      list.push(actionId);
      set.add(actionId);
      while (list.length > MAX_APPLIED_ACTION_IDS) {
        const evicted = list.shift();
        if (evicted !== undefined) set.delete(evicted);
      }
      writeAppliedIds(list);
    },
    [ensureAppliedStore],
  );

  const resetSequence = useCallback(() => {
    seqWatermarkRef.current.clear();
  }, []);

  useEffect(() => {
    if (sessionIdRef.current !== sessionId) {
      sessionIdRef.current = sessionId;
      seqWatermarkRef.current.clear();
    }
  }, [sessionId]);

  useEffect(() => {
    if (!syncAcrossTabs) return undefined;
    return subscribeUiSync((msg) => {
      if (msg.type === 'refresh_store' && msg.stores.length > 0) {
        handlersRef.current.onRefreshStore?.({
          stores: msg.stores as StoreKey[],
          entity_id: msg.entity_id ?? null,
        });
      }
    });
  }, [syncAcrossTabs]);

  const dispatchValidatedAction = useCallback(
    (
      typedAction: keyof UiActionPayloadMap,
      payload: Record<string, unknown>,
      eventBase: {
        type: 'ui_action';
        action_id: string;
        seq: number;
        undo_id?: string | null;
        session_id: string;
        ephemeral: boolean;
        emitted_at: string;
      },
      onAccepted?: () => void,
    ): boolean => {
      const handlers = handlersRef.current;

      switch (typedAction) {
        case 'open_stage': {
          if (!isRecord(payload.target) || typeof payload.target.kind !== 'string') return false;
          onAccepted?.();
          const typedPayload: UiActionPayloadMap['open_stage'] = {
            target: payload.target,
            ...(typeof payload.expanded === 'boolean' ? { expanded: payload.expanded } : {}),
            ...(typeof payload.focus === 'boolean' ? { focus: payload.focus } : {}),
          };
          const typedEvent: UiActionEvent<'open_stage'> = {
            ...eventBase,
            action: 'open_stage',
            payload: typedPayload,
          };
          handlers.onOpenStage?.(typedPayload, typedEvent);
          return true;
        }

        case 'close_stage': {
          onAccepted?.();
          const typedPayload: UiActionPayloadMap['close_stage'] = {
            kind: typeof payload.kind === 'string' ? payload.kind : payload.kind === null ? null : undefined,
            id: typeof payload.id === 'string' ? payload.id : payload.id === null ? null : undefined,
          };
          const typedEvent: UiActionEvent<'close_stage'> = {
            ...eventBase,
            action: 'close_stage',
            payload: typedPayload,
          };
          handlers.onCloseStage?.(typedPayload, typedEvent);
          return true;
        }

        case 'navigate': {
          if (!isSafeInternalRoute(payload.path)) return false;
          onAccepted?.();
          const typedPayload: UiActionPayloadMap['navigate'] = {
            path: payload.path.trim(),
            ...(typeof payload.replace === 'boolean' ? { replace: payload.replace } : {}),
          };
          const typedEvent: UiActionEvent<'navigate'> = {
            ...eventBase,
            action: 'navigate',
            payload: typedPayload,
          };
          handlers.onNavigate?.(typedPayload, typedEvent);
          return true;
        }

        case 'set_ui': {
          if (typeof payload.key !== 'string') return false;
          if (typeof payload.value !== 'string' && typeof payload.value !== 'boolean') return false;
          onAccepted?.();
          const typedPayload: UiActionPayloadMap['set_ui'] = {
            key: payload.key as UiActionPayloadMap['set_ui']['key'],
            value: payload.value,
            ...(typeof payload.previous === 'string' || typeof payload.previous === 'boolean' || payload.previous === null
              ? { previous: payload.previous }
              : {}),
          };
          const typedEvent: UiActionEvent<'set_ui'> = {
            ...eventBase,
            action: 'set_ui',
            payload: typedPayload,
          };
          handlers.onSetUi?.(typedPayload, typedEvent);
          return true;
        }

        case 'refresh_store': {
          if (!Array.isArray(payload.stores)) return false;
          const stores = payload.stores.filter((s): s is StoreKey => typeof s === 'string' && s.trim().length > 0);
          if (stores.length === 0) return false;
          onAccepted?.();
          const entityId = typeof payload.entity_id === 'string' ? payload.entity_id : null;
          const typedPayload: UiActionPayloadMap['refresh_store'] = {
            stores,
            entity_id: entityId,
          };
          const typedEvent: UiActionEvent<'refresh_store'> = {
            ...eventBase,
            action: 'refresh_store',
            payload: typedPayload,
          };
          handlers.onRefreshStore?.(typedPayload, typedEvent);
          broadcastUiSync({
            type: 'refresh_store',
            stores,
            entity_id: entityId,
          });
          return true;
        }

        case 'highlight_widget': {
          const widgetId = typeof payload.widget_id === 'string' ? payload.widget_id.trim() : '';
          if (!widgetId) return false;
          onAccepted?.();
          const typedPayload: UiActionPayloadMap['highlight_widget'] = {
            widget_id: widgetId,
            ...(typeof payload.duration_ms === 'number' ? { duration_ms: payload.duration_ms } : {}),
            ...(typeof payload.scroll_into_view === 'boolean'
              ? { scroll_into_view: payload.scroll_into_view }
              : {}),
          };
          const typedEvent: UiActionEvent<'highlight_widget'> = {
            ...eventBase,
            action: 'highlight_widget',
            payload: typedPayload,
          };
          handlers.onHighlightWidget?.(typedPayload, typedEvent);
          return true;
        }

        case 'change_notice': {
          const notice = parseChangeNotice(payload);
          if (!notice) return false;
          onAccepted?.();
          const typedEvent: UiActionEvent<'change_notice'> = {
            ...eventBase,
            action: 'change_notice',
            payload: notice,
          };
          handlers.onChangeNotice?.(notice, typedEvent);
          return true;
        }

        case 'manage_thread': {
          if (typeof payload.op !== 'string' || !payload.op.trim()) return false;
          onAccepted?.();
          const typedPayload = payload as UiActionPayloadMap['manage_thread'];
          const typedEvent: UiActionEvent<'manage_thread'> = {
            ...eventBase,
            action: 'manage_thread',
            payload: typedPayload,
          };
          handlers.onManageThread?.(typedPayload, typedEvent);
          return true;
        }

        default:
          return false;
      }
    },
    [],
  );

  const dispatchActions = useCallback(
    (actions: unknown[]): number => {
      if (!Array.isArray(actions) || actions.length === 0) return 0;
      let dispatched = 0;
      const activeSid = typeof sessionIdRef.current === 'string' ? sessionIdRef.current.trim() : '';
      const nowIso = new Date().toISOString();
      for (let i = 0; i < actions.length; i += 1) {
        const raw = actions[i];
        if (!isRecord(raw)) continue;
        const action = typeof raw.action === 'string' ? raw.action.trim() : '';
        if (!VALID_UI_ACTIONS.has(action as keyof UiActionPayloadMap)) continue;
        const payload = isRecord(raw.payload) ? raw.payload : {};
        const ok = dispatchValidatedAction(
          action as keyof UiActionPayloadMap,
          payload,
          {
            type: 'ui_action',
            action_id: typeof raw.action_id === 'string' && raw.action_id.trim()
              ? raw.action_id.trim()
              : `undo_local_${i}`,
            seq: typeof raw.seq === 'number' && Number.isFinite(raw.seq) ? raw.seq : i + 1,
            undo_id: typeof raw.undo_id === 'string' ? raw.undo_id : raw.undo_id === null ? null : undefined,
            session_id: typeof raw.session_id === 'string' ? raw.session_id : activeSid,
            ephemeral: Boolean(raw.ephemeral ?? true),
            emitted_at: typeof raw.emitted_at === 'string' ? raw.emitted_at : nowIso,
          },
        );
        if (ok) dispatched += 1;
      }
      return dispatched;
    },
    [dispatchValidatedAction],
  );

  useEffect(() => {
    return subscribeLocalUiActions((actions) => {
      dispatchActions(actions);
    });
  }, [dispatchActions]);

  const handleEvent = useCallback(
    (raw: unknown): boolean => {
      if (!isRecord(raw) || raw.type !== 'ui_action') return false;

      const actionId = typeof raw.action_id === 'string' ? raw.action_id.trim() : '';
      const action = typeof raw.action === 'string' ? raw.action.trim() : '';
      const seq = typeof raw.seq === 'number' && Number.isFinite(raw.seq) ? raw.seq : NaN;
      const eventSessionId = typeof raw.session_id === 'string' ? raw.session_id.trim() : '';
      const payload = isRecord(raw.payload) ? raw.payload : {};

      if (!actionId || !VALID_UI_ACTIONS.has(action as keyof UiActionPayloadMap) || Number.isNaN(seq)) {
        return false;
      }

      const activeSid = typeof sessionIdRef.current === 'string' ? sessionIdRef.current.trim() : '';
      if (activeSid && eventSessionId !== activeSid) {
        return false;
      }

      const { set } = ensureAppliedStore();
      if (set.has(actionId)) {
        return false;
      }

      const typedAction = action as keyof UiActionPayloadMap;
      const seqKey = dedupeKeyFor(typedAction, payload);
      const prevSeq = seqWatermarkRef.current.get(seqKey);
      if (prevSeq !== undefined && seq <= prevSeq) {
        return false;
      }

      const eventBase = {
        type: 'ui_action' as const,
        action_id: actionId,
        seq,
        undo_id: typeof raw.undo_id === 'string' ? raw.undo_id : raw.undo_id === null ? null : undefined,
        session_id: eventSessionId,
        ephemeral: Boolean(raw.ephemeral),
        emitted_at: typeof raw.emitted_at === 'string' ? raw.emitted_at : '',
      };

      return dispatchValidatedAction(typedAction, payload, eventBase, () => {
        seqWatermarkRef.current.set(seqKey, seq);
        recordAppliedId(actionId);
      });
    },
    [dispatchValidatedAction, ensureAppliedStore, recordAppliedId],
  );

  return { handleEvent, dispatchActions, resetSequence };
}
