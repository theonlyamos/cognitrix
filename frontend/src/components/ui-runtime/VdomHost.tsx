import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from 'react';
import {
  AlertCircle,
  BookmarkPlus,
  Check,
  Code2,
  Loader2,
  Maximize2,
  RotateCcw,
} from 'lucide-react';
import MarkdownMessage from '@/components/MarkdownMessage';
import { CardCode } from '@/components/cards/primitives/CardCode';
import { useOptionalStage } from '@/context/StageContext';
import { errorMessage } from '@/lib/api';
import { subscribeCardState } from '@/lib/cardStateStore';
import { tr } from '@/lib/i18n';
import { isWasmSupported, type QuickJsWorkerPool } from '@/lib/quickjsWorkerPool';
import {
  getSharedQuickJsWorkerPool,
  getUiBlock,
  getUiBlockPersistedState,
  publishUiBlockState,
  registerUiBlock,
  saveUiBlockAsArtifact,
  subscribeUiBlockState,
  uiBlockCardStateId,
  uiBlockKey,
  updateUiBlockRuntime,
  type UiBlockRecord,
} from '@/lib/uiBlockRegistry';
import { cn } from '@/lib/utils';
import {
  applyVdomPatch,
  isSafeUiLinkUrl,
  type WorkerResponse,
} from '@/lib/vdomProtocol';
import { PrimitiveRenderer } from './PrimitiveRenderer';
import { GestureGate, createRafCoalescer, type RafCoalescer } from './gestureGate';
import { InputEchoGuard } from './inputEchoGuard';
import {
  RAF_COALESCE_INTERVAL_MS,
  type HydrationPayload,
  type UiEventMeta,
  type UiIntent,
  type VNode,
} from './vdomTypes';

// i18n-ignore
const VIEW_SOURCE_LABEL = 'View source';
// i18n-ignore
const HIDE_SOURCE_LABEL = 'Hide source';
// i18n-ignore
const FALLBACK_NOTICE_MESSAGE = 'Interactive view unavailable.';
// i18n-ignore
const FAULT_HEADING_MESSAGE = 'This interactive view stopped because of an error.';

const CONTROL_ENVELOPE_KEYS = new Set(['value', 'checked', 'controlId', 'inputSeq']);

export interface VdomHostProps {
  sessionId?: string;
  blockId: string;
  /**
   * Originating turn/message scope. Block ids restart every turn, so the
   * registry and persisted card state are keyed by `(sessionId, scope, blockId)`.
   */
  scope?: string;
  title?: string;
  source: string;
  rev?: number;
  complete?: boolean;
  hydrations?: Record<string, HydrationPayload>;
  fallbackMarkdown?: string;
  fallbackReason?: string;
  layoutMode?: 'inline' | 'stage';
  onSendAction?: (message: string) => void;
  onOpenStage?: (blockId: string, title?: string, scope?: string) => void;
  pool?: QuickJsWorkerPool;
}

interface RenderSnapshot {
  tree: VNode | null;
  ackSeqs: Record<string, number>;
  hasCommitted: boolean;
}

interface FaultState {
  code: string;
  message: string;
}

function isPlainRecord(value: unknown): value is Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false;
  const proto = Object.getPrototypeOf(value);
  return proto === Object.prototype || proto === null;
}

function jsonEqual(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true;
  try {
    return JSON.stringify(a) === JSON.stringify(b);
  } catch {
    return false;
  }
}

function hydrationsEqual(
  a: HydrationPayload | undefined,
  b: HydrationPayload | undefined,
): boolean {
  if (a === b) return true;
  if (!a || !b) return false;
  try {
    return JSON.stringify(a) === JSON.stringify(b);
  } catch {
    return false;
  }
}

function isStreamingSyntaxError(
  code: string,
  message: string,
  recoverable: boolean,
  complete: boolean,
): boolean {
  if (complete || !recoverable) return false;
  return (
    code === 'SYNTAX_ERROR' ||
    code === 'EMPTY_SOURCE' ||
    (code === 'RUNTIME_ERROR' &&
      (message.startsWith('SyntaxError:') ||
        message.startsWith('ReferenceError:') ||
        message.startsWith('TypeError:') ||
        message.includes('did not export a renderable component function')))
  );
}

function extractControlEvent(
  payload: unknown,
  meta?: UiEventMeta,
): { controlId: string | undefined; inputSeq: number | undefined; guestPayload: unknown } {
  const metaControlId =
    typeof meta?.controlId === 'string' && meta.controlId.trim().length > 0
      ? meta.controlId.trim()
      : undefined;
  const metaInputSeq =
    typeof meta?.inputSeq === 'number' && Number.isFinite(meta.inputSeq)
      ? meta.inputSeq
      : undefined;

  if (!isPlainRecord(payload)) {
    return { controlId: metaControlId, inputSeq: metaInputSeq, guestPayload: payload };
  }

  const controlId =
    metaControlId ??
    (typeof payload.controlId === 'string' && payload.controlId.trim().length > 0
      ? payload.controlId.trim()
      : undefined);
  const inputSeq =
    metaInputSeq ??
    (typeof payload.inputSeq === 'number' && Number.isFinite(payload.inputSeq)
      ? payload.inputSeq
      : undefined);

  if (controlId !== undefined && Object.prototype.hasOwnProperty.call(payload, 'value')) {
    const keys = Object.keys(payload);
    if (keys.every((k) => CONTROL_ENVELOPE_KEYS.has(k))) {
      return { controlId, inputSeq, guestPayload: payload.value };
    }
  }

  if (
    Object.prototype.hasOwnProperty.call(payload, 'controlId') ||
    Object.prototype.hasOwnProperty.call(payload, 'inputSeq')
  ) {
    const clean: Record<string, unknown> = {};
    for (const k of Object.keys(payload)) {
      if (k === 'controlId' || k === 'inputSeq' || k === '__proto__' || k === 'constructor' || k === 'prototype') {
        continue;
      }
      clean[k] = payload[k];
    }
    return { controlId, inputSeq, guestPayload: clean };
  }

  return { controlId, inputSeq, guestPayload: payload };
}

function formatIntentActionMessage(
  intent: UiIntent,
  title: string | undefined,
  blockId: string,
): string {
  const payload = isPlainRecord(intent.payload) ? intent.payload : {};
  if (
    typeof payload.message === 'string' &&
    payload.message.trim().length > 0 &&
    payload.action === undefined &&
    payload.label === undefined
  ) {
    return payload.message.trim();
  }

  const collapse = (raw: unknown, fallback: string, maxLen: number): string => {
    const text = typeof raw === 'string' ? raw : typeof raw === 'number' || typeof raw === 'boolean' ? String(raw) : '';
    const cleaned = text.replace(/[\r\n]+/g, ' ').trim();
    return (cleaned || fallback).slice(0, maxLen);
  };

  const action = collapse(payload.action, 'button', 60);
  const label = collapse(payload.label ?? payload.action, action, 60);
  const widgetTitle = collapse(title || blockId, 'widget', 200);

  const extraParts: string[] = [];
  if (payload.value !== undefined && payload.value !== null) {
    // i18n-ignore
    extraParts.push(`value: ${collapse(payload.value, '', 200)}`);
  }

  const stateObj: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(payload)) {
    if (k === 'label' || k === 'action' || k === 'value' || k === 'message') continue;
    if (k === '__proto__' || k === 'constructor' || k === 'prototype') continue;
    if (v !== undefined) stateObj[k] = v;
  }
  if (Object.keys(stateObj).length > 0) {
    try {
      const json = JSON.stringify(stateObj);
      if (json && json.length <= 1024) {
        // i18n-ignore
        extraParts.push(`state: ${json}`);
      }
    } catch {
      // Skip non-serializable state
    }
  }

  const extra = extraParts.length > 0 ? `, ${extraParts.join(', ')}` : '';
  // i18n-ignore
  return `[Pressed "${label}" on card "${widgetTitle}" (action: ${action}${extra})]`;
}

function triggerSafeDownload(url: string, filename?: string): void {
  if (!isSafeUiLinkUrl(url) || typeof document === 'undefined') return;
  const link = document.createElement('a');
  link.href = url;
  if (filename) link.download = filename;
  link.rel = 'noopener noreferrer';
  document.body.appendChild(link);
  link.click();
  link.remove();
}

/**
 * Live Phase 2 host runtime component bridging `QuickJsWorkerPool` and
 * `PrimitiveRenderer`.
 *
 * - Lazily mounts widgets in `QuickJsWorkerPool`, preserving QuickJS keyed hook
 *   state across streaming `updateCode` chunks.
 * - Coalesces VNode updates through a 30 Hz (~33 ms) `requestAnimationFrame`
 *   scheduler while applying every patch op sequentially to keep tree integrity.
 * - Enforces `GestureGate` (`isTrusted === true`, 1000 ms window, 5 intents/sec)
 *   and `InputEchoGuard` (`inputSeq` tracking against stale Worker echoes).
 * - Isolates Worker faults per-instance with Retry, View Source, and Markdown fallback.
 */
export function VdomHost({
  sessionId,
  blockId,
  scope,
  title,
  source,
  rev,
  complete = true,
  hydrations,
  fallbackMarkdown,
  fallbackReason,
  layoutMode = 'inline',
  onSendAction,
  onOpenStage,
  pool: poolProp,
}: VdomHostProps) {
  const stage = useOptionalStage();
  const reactId = useId();

  const [renderSnapshot, setRenderSnapshot] = useState<RenderSnapshot>({
    tree: null,
    ackSeqs: {},
    hasCommitted: false,
  });
  const [fault, setFault] = useState<FaultState | null>(null);
  const [wasmBlockedByPool, setWasmBlockedByPool] = useState(false);
  const [retryEpoch, setRetryEpoch] = useState(0);
  const [showSource, setShowSource] = useState(false);
  const [savingArtifact, setSavingArtifact] = useState(false);
  const [savedArtifact, setSavedArtifact] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);

  const wasmSupported = useMemo(() => isWasmSupported(), []);
  const hasExplicitFallback = Boolean(fallbackReason && fallbackReason.trim().length > 0);
  const useMarkdownFallback = hasExplicitFallback || !wasmSupported || wasmBlockedByPool;

  const gestureGateRef = useRef<GestureGate | null>(null);
  if (!gestureGateRef.current) {
    gestureGateRef.current = new GestureGate();
  }
  const gestureGate = gestureGateRef.current;

  const echoGuardRef = useRef<InputEchoGuard | null>(null);
  if (!echoGuardRef.current) {
    echoGuardRef.current = new InputEchoGuard();
  }
  const echoGuard = echoGuardRef.current;

  const committedTreeRef = useRef<VNode | null>(null);
  const ackSeqsRef = useRef<Record<string, number>>({});
  const latestStateSnapshotRef = useRef<Record<string, unknown>>({});
  const hasMountedWorkerRef = useRef(false);
  const faultedRef = useRef(false);
  const activePoolRef = useRef<QuickJsWorkerPool | null>(null);
  const activeInstanceIdRef = useRef<string | null>(null);
  const effectCounterRef = useRef(0);
  const mountPromiseRef = useRef<Promise<void>>(Promise.resolve());
  const codeSyncQueueRef = useRef<Promise<void>>(Promise.resolve());
  const coalescerRef = useRef<RafCoalescer<RenderSnapshot> | null>(null);

  const lastSentSourceRef = useRef<string | undefined>(undefined);
  const lastSentRevRef = useRef<number>(0);
  const codeSyncSeqRef = useRef<number>(0);
  const lastForwardedHydrationsRef = useRef<Record<string, HydrationPayload>>({});
  const pendingStreamSyntaxErrRef = useRef<FaultState | null>(null);
  const pendingHydratedStateRef = useRef<Record<string, unknown> | null>(null);

  const sourceRef = useRef(source);
  sourceRef.current = source;
  const revRef = useRef(rev);
  revRef.current = rev;
  const completeRef = useRef(complete);
  completeRef.current = complete;
  const titleRef = useRef(title);
  titleRef.current = title;
  const hydrationsRef = useRef(hydrations);
  hydrationsRef.current = hydrations;
  const fallbackMarkdownRef = useRef(fallbackMarkdown);
  fallbackMarkdownRef.current = fallbackMarkdown;
  const fallbackReasonRef = useRef(fallbackReason);
  fallbackReasonRef.current = fallbackReason;
  const onSendActionRef = useRef(onSendAction);
  onSendActionRef.current = onSendAction;
  const onOpenStageRef = useRef(onOpenStage);
  onOpenStageRef.current = onOpenStage;

  const savedTimerRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(() => () => clearTimeout(savedTimerRef.current), []);

  // Keep uiBlockRegistry synchronized with latest block metadata
  useEffect(() => {
    registerUiBlock({
      blockId,
      sessionId,
      scope,
      title,
      source,
      rev: rev ?? (lastSentRevRef.current || 1),
      complete,
      fallbackMarkdown,
      fallbackReason,
      hydrations: hydrations ?? {},
    });
  }, [sessionId, blockId, scope, title, source, rev, complete, fallbackMarkdown, fallbackReason, hydrations]);

  // Live state sync with the other hosts showing this scoped block (inline
  // and Stage pop-out). `hostId` identifies this host so it ignores its own
  // messages; the per-key revision drops stale ones; and a peer state equal
  // to ours is never re-applied, so a sync never echoes back.
  const hostId = `${reactId}:${layoutMode}`;
  const syncRevisionRef = useRef(0);
  const [syncEpoch, setSyncEpoch] = useState(0);
  const preserveTreeOnRemountRef = useRef(false);
  const hasUserInteractedRef = useRef(false);
  useEffect(() => {
    hasUserInteractedRef.current = false;
    pendingHydratedStateRef.current = null;
  }, [sessionId, blockId, scope]);
  useEffect(() => {
    syncRevisionRef.current = 0;
    return subscribeUiBlockState(sessionId, blockId, scope, (message) => {
      if (message.origin === hostId) return;
      if (message.revision <= syncRevisionRef.current) return;
      syncRevisionRef.current = message.revision;
      if (jsonEqual(latestStateSnapshotRef.current, message.state)) return;
      latestStateSnapshotRef.current = message.state;
      if (!hasMountedWorkerRef.current) {
        pendingHydratedStateRef.current = message.state;
        return; // mounts with the registry state, or remounts once in-flight mount settles
      }
      // The peer already stored this state in the registry: remount the guest
      // so it starts from it, keeping the current tree until the new commit.
      preserveTreeOnRemountRef.current = true;
      setSyncEpoch((prev) => prev + 1);
    });
  }, [sessionId, blockId, scope, hostId]);

  // Apply server-hydrated card state if `hydrateSessionCardStates` completes
  // while the worker is mounting or after it has mounted with initial defaults.
  useEffect(() => {
    if (!sessionId || !blockId.trim()) return;
    return subscribeCardState(sessionId, uiBlockCardStateId(blockId, scope), () => {
      if (hasUserInteractedRef.current) return;
      const hydrated = getUiBlockPersistedState(sessionId, blockId, scope);
      if (Object.keys(hydrated).length === 0) return;
      const merged = { ...latestStateSnapshotRef.current, ...hydrated };
      if (jsonEqual(latestStateSnapshotRef.current, merged)) return;
      latestStateSnapshotRef.current = merged;
      updateUiBlockRuntime(
        sessionId,
        blockId,
        { stateSnapshot: merged },
        scope,
        { persistState: false },
      );
      if (!hasMountedWorkerRef.current) {
        pendingHydratedStateRef.current = merged;
        return;
      }
      preserveTreeOnRemountRef.current = true;
      setSyncEpoch((prev) => prev + 1);
    });
  }, [sessionId, blockId, scope]);

  const executeIntent = useCallback(
    (intent: UiIntent) => {
      switch (intent.kind) {
        case 'send_action': {
          onSendActionRef.current?.(
            formatIntentActionMessage(intent, titleRef.current, blockId),
          );
          break;
        }
        case 'open_stage': {
          const payload = isPlainRecord(intent.payload) ? intent.payload : {};
          const targetId =
            typeof payload.blockId === 'string' && payload.blockId.trim().length > 0
              ? payload.blockId.trim()
              : blockId;
          const targetTitle =
            typeof payload.title === 'string' && payload.title.trim().length > 0
              ? payload.title.trim()
              : typeof payload.label === 'string' && payload.label.trim().length > 0
                ? payload.label.trim()
                : titleRef.current;
          if (scope) onOpenStageRef.current?.(targetId, targetTitle, scope);
          else onOpenStageRef.current?.(targetId, targetTitle);
          break;
        }
        case 'copy': {
          const payload = isPlainRecord(intent.payload) ? intent.payload : {};
          const text =
            typeof payload.text === 'string' ? payload.text : String(payload.text ?? '');
          if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
            void navigator.clipboard.writeText(text).catch(() => {});
          }
          break;
        }
        case 'download': {
          const payload = isPlainRecord(intent.payload) ? intent.payload : {};
          const url = typeof payload.url === 'string' ? payload.url.trim() : '';
          const filename =
            typeof payload.filename === 'string' ? payload.filename.trim() : undefined;
          if (url) {
            triggerSafeDownload(url, filename);
          }
          break;
        }
      }
    },
    [blockId, scope],
  );

  const handleWorkerIntents = useCallback(
    (intents: UiIntent[]) => {
      if (!Array.isArray(intents) || intents.length === 0) return;
      for (const intent of intents) {
        const decision = gestureGate.canDispatchIntent(intent);
        if (!decision.allowed) continue;
        executeIntent(intent);
      }
    },
    [executeIntent, gestureGate],
  );

  const applyWorkerResponse = useCallback(
    (
      instanceId: string,
      response: WorkerResponse,
      eventMeta?: UiEventMeta,
      fromUserEvent = false,
      evalContext?: { seq: number; complete: boolean },
    ) => {
      if (activeInstanceIdRef.current !== instanceId) return;

      if (response.type === 'wasm_ready') return;

      if (response.type === 'error') {
        if (response.code === 'WASM_UNSUPPORTED') {
          pendingStreamSyntaxErrRef.current = null;
          coalescerRef.current?.cancel();
          setWasmBlockedByPool(true);
          return;
        }

        // If a newer source revision is already queued behind this evaluation,
        // do not permanently fault the host on an error from the superseded source.
        if (evalContext !== undefined && evalContext.seq < codeSyncSeqRef.current) {
          pendingStreamSyntaxErrRef.current = null;
          return;
        }

        const evalComplete =
          evalContext !== undefined
            ? (evalContext.complete || completeRef.current)
            : completeRef.current;

        if (isStreamingSyntaxError(response.code, response.message, response.recoverable, evalComplete)) {
          pendingStreamSyntaxErrRef.current = {
            code: response.code,
            message: response.message,
          };
          return;
        }

        faultedRef.current = true;
        pendingStreamSyntaxErrRef.current = null;
        coalescerRef.current?.cancel();
        setFault({ code: response.code, message: response.message });
        return;
      }

      pendingStreamSyntaxErrRef.current = null;

      if (response.type === 'tree_full') {
        committedTreeRef.current = response.tree;
      } else {
        committedTreeRef.current = applyVdomPatch(committedTreeRef.current, response.ops);
      }

      const ackControlId = response.controlId ?? eventMeta?.controlId;
      if (ackControlId) {
        const ack = response.inputSeq ?? eventMeta?.inputSeq;
        if (typeof ack === 'number' && Number.isFinite(ack)) {
          const prevAck = ackSeqsRef.current[ackControlId] ?? 0;
          if (ack > prevAck) {
            ackSeqsRef.current = {
              ...ackSeqsRef.current,
              [ackControlId]: ack,
            };
          }
        }
      }

      const stateChanged = !jsonEqual(latestStateSnapshotRef.current, response.stateSnapshot);
      latestStateSnapshotRef.current = response.stateSnapshot;
      if (fromUserEvent) {
        hasUserInteractedRef.current = true;
      }
      // Only persist user-driven state changes to cardStateStore so mount-time
      // hook defaults never mark keys dirty or overwrite pending server hydration.
      const shouldPersistState = Boolean(fromUserEvent && stateChanged);
      updateUiBlockRuntime(
        sessionId,
        blockId,
        {
          title: titleRef.current,
          source: sourceRef.current,
          rev: revRef.current ?? response.rev,
          complete: completeRef.current,
          fallbackMarkdown: fallbackMarkdownRef.current,
          fallbackReason: fallbackReasonRef.current,
          hydrations: hydrationsRef.current ?? {},
          stateSnapshot: response.stateSnapshot,
          lastVNode: committedTreeRef.current,
        },
        scope,
        { persistState: shouldPersistState },
      );
      // Only the person's own interactions are shared with peer hosts; mounts,
      // streaming updates and applied peer state are not re-published.
      if (shouldPersistState) {
        syncRevisionRef.current = publishUiBlockState(
          sessionId,
          blockId,
          scope,
          hostId,
          response.stateSnapshot,
        );
      }

      handleWorkerIntents(response.intents);

      coalescerRef.current?.push({
        tree: committedTreeRef.current,
        ackSeqs: { ...ackSeqsRef.current },
        hasCommitted: true,
      });
    },
    [blockId, handleWorkerIntents, hostId, scope, sessionId],
  );

  const applyWorkerResponseRef = useRef(applyWorkerResponse);
  applyWorkerResponseRef.current = applyWorkerResponse;

  // Lifecycle effect: allocates per-mount worker instanceId + 30 Hz rAF coalescer
  useEffect(() => {
    setWasmBlockedByPool(false);
    setFault(null);
    faultedRef.current = false;
    pendingStreamSyntaxErrRef.current = null;

    const preserveTree = preserveTreeOnRemountRef.current;
    preserveTreeOnRemountRef.current = false;

    if (hasExplicitFallback || !wasmSupported) {
      activePoolRef.current = null;
      activeInstanceIdRef.current = null;
      committedTreeRef.current = null;
      hasMountedWorkerRef.current = false;
      setRenderSnapshot({ tree: null, ackSeqs: {}, hasCommitted: false });
      return;
    }

    effectCounterRef.current += 1;
    const instanceId = `${uiBlockKey(sessionId, blockId, scope)}:${layoutMode}:${reactId}:${effectCounterRef.current}`;
    const pool = poolProp ?? getSharedQuickJsWorkerPool();

    const unsubscribeRemount = pool.subscribeInstanceRemounted?.(instanceId, (res) => {
      if (activeInstanceIdRef.current !== instanceId) return;
      if (res.type === 'tree_full' || res.type === 'tree_patch') {
        hasMountedWorkerRef.current = true;
        faultedRef.current = false;
        setFault(null);
      }
      applyWorkerResponseRef.current(instanceId, res);
    });

    activePoolRef.current = pool;
    activeInstanceIdRef.current = instanceId;
    committedTreeRef.current = null;
    ackSeqsRef.current = {};
    hasMountedWorkerRef.current = false;
    lastSentSourceRef.current = undefined;
    lastSentRevRef.current = 0;
    codeSyncSeqRef.current = 0;
    lastForwardedHydrationsRef.current = {};
    mountPromiseRef.current = Promise.resolve();
    codeSyncQueueRef.current = Promise.resolve();
    echoGuard.clear();

    const coalescer = createRafCoalescer<RenderSnapshot>(
      (latest) => {
        if (activeInstanceIdRef.current === instanceId) {
          setRenderSnapshot(latest);
        }
      },
      RAF_COALESCE_INTERVAL_MS,
    );
    coalescerRef.current = coalescer;
    if (!preserveTree) {
      setRenderSnapshot({ tree: null, ackSeqs: {}, hasCommitted: false });
    }

    return () => {
      unsubscribeRemount?.();
      coalescer.cancel();
      if (coalescerRef.current === coalescer) {
        coalescerRef.current = null;
      }
      if (activeInstanceIdRef.current === instanceId) {
        activeInstanceIdRef.current = null;
      }
      activePoolRef.current = null;
      hasMountedWorkerRef.current = false;
      void pool.unmount(instanceId);
    };
  }, [
    poolProp,
    sessionId,
    blockId,
    scope,
    layoutMode,
    reactId,
    retryEpoch,
    syncEpoch,
    hasExplicitFallback,
    wasmSupported,
    echoGuard,
  ]);

  // Mount & streaming source/rev update effect
  useEffect(() => {
    const instanceId = activeInstanceIdRef.current;
    const pool = activePoolRef.current;
    if (!instanceId || !pool || useMarkdownFallback || faultedRef.current) {
      return;
    }

    const sourceChanged = source !== lastSentSourceRef.current;
    const revChanged = rev !== undefined && rev !== lastSentRevRef.current;

    if (!sourceChanged && !revChanged) {
      if (complete && pendingStreamSyntaxErrRef.current) {
        const pendingErr = pendingStreamSyntaxErrRef.current;
        pendingStreamSyntaxErrRef.current = null;
        faultedRef.current = true;
        coalescerRef.current?.cancel();
        setFault(pendingErr);
      }
      return;
    }

    const nextRev =
      rev !== undefined && rev !== lastSentRevRef.current
        ? rev
        : lastSentRevRef.current + 1;
    const isFirstSend = lastSentSourceRef.current === undefined;
    lastSentSourceRef.current = source;
    lastSentRevRef.current = nextRev;
    if (isFirstSend && hydrationsRef.current) {
      lastForwardedHydrationsRef.current = { ...hydrationsRef.current };
    }

    const taskSeq = ++codeSyncSeqRef.current;
    const targetCode = source;
    const targetComplete = complete;
    const nextTask = codeSyncQueueRef.current.then(async () => {
      if (activeInstanceIdRef.current !== instanceId || faultedRef.current) return;

      if (!hasMountedWorkerRef.current) {
        const existingRecord = getUiBlock(sessionId, blockId, scope);
        const storedOverrides = getUiBlockPersistedState(sessionId, blockId, scope);
        const mergedPersisted = {
          ...(existingRecord?.stateSnapshot ?? {}),
          ...(pendingHydratedStateRef.current ?? {}),
          ...storedOverrides,
        };
        pendingHydratedStateRef.current = null;
        const persistedState =
          Object.keys(mergedPersisted).length > 0 ? mergedPersisted : undefined;
        const initHydrations = hydrationsRef.current;
        const res = await pool.mount(instanceId, targetCode, {
          rev: nextRev,
          ...(persistedState ? { persistedState } : {}),
          ...(initHydrations ? { hydrations: initHydrations } : {}),
        });
        if (activeInstanceIdRef.current !== instanceId) return;
        if (res.type === 'tree_full' || res.type === 'tree_patch') {
          hasMountedWorkerRef.current = true;
          lastForwardedHydrationsRef.current = { ...(initHydrations ?? {}) };
          const pendingAfterMount = pendingHydratedStateRef.current;
          if (pendingAfterMount && !hasUserInteractedRef.current) {
            pendingHydratedStateRef.current = null;
            latestStateSnapshotRef.current = pendingAfterMount;
            updateUiBlockRuntime(
              sessionId,
              blockId,
              { stateSnapshot: pendingAfterMount },
              scope,
              { persistState: false },
            );
            preserveTreeOnRemountRef.current = true;
            setSyncEpoch((prev) => prev + 1);
            return;
          }
        }
        applyWorkerResponse(instanceId, res, undefined, false, {
          seq: taskSeq,
          complete: targetComplete,
        });
        return;
      }

      const res = await pool.updateCode(instanceId, targetCode, nextRev);
      if (activeInstanceIdRef.current !== instanceId) return;
      applyWorkerResponse(instanceId, res, undefined, false, {
        seq: taskSeq,
        complete: targetComplete,
      });
    });
    codeSyncQueueRef.current = nextTask;
    if (!hasMountedWorkerRef.current) {
      mountPromiseRef.current = nextTask;
    }
  }, [
    poolProp,
    sessionId,
    blockId,
    scope,
    layoutMode,
    retryEpoch,
    syncEpoch,
    useMarkdownFallback,
    source,
    rev,
    complete,
    applyWorkerResponse,
  ]);

  // Forward hydration updates to the worker pool
  useEffect(() => {
    const instanceId = activeInstanceIdRef.current;
    const pool = activePoolRef.current;
    if (!instanceId || !pool || useMarkdownFallback || faultedRef.current || !hydrations) {
      return;
    }

    const changedPayloads: HydrationPayload[] = [];
    for (const [nodeId, payload] of Object.entries(hydrations)) {
      if (!payload || typeof payload !== 'object') continue;
      if (!hydrationsEqual(lastForwardedHydrationsRef.current[nodeId], payload)) {
        lastForwardedHydrationsRef.current[nodeId] = payload;
        changedPayloads.push(payload);
      }
    }
    if (changedPayloads.length === 0) return;

    codeSyncQueueRef.current = codeSyncQueueRef.current.then(async () => {
      if (
        activeInstanceIdRef.current !== instanceId ||
        faultedRef.current ||
        !hasMountedWorkerRef.current
      ) {
        return;
      }
      for (const payload of changedPayloads) {
        if (activeInstanceIdRef.current !== instanceId || faultedRef.current) return;
        const res = await pool.hydrate(instanceId, payload);
        if (activeInstanceIdRef.current !== instanceId) return;
        applyWorkerResponse(instanceId, res);
      }
    });
  }, [hydrations, useMarkdownFallback, applyWorkerResponse]);

  const handleRendererEvent = useCallback(
    (
      handlerId: string,
      payload: unknown,
      meta?: UiEventMeta,
    ) => {
      const instanceId = activeInstanceIdRef.current;
      const pool = activePoolRef.current;
      if (!instanceId || !pool || faultedRef.current) {
        return;
      }

      const { controlId, inputSeq, guestPayload } = extractControlEvent(payload, meta);
      const eventMeta: UiEventMeta | undefined =
        controlId !== undefined || inputSeq !== undefined
          ? {
              ...(controlId !== undefined ? { controlId } : {}),
              ...(inputSeq !== undefined ? { inputSeq } : {}),
            }
          : undefined;

      const dispatchNow = async () => {
        if (!hasMountedWorkerRef.current) {
          await mountPromiseRef.current;
        }
        if (
          activeInstanceIdRef.current !== instanceId ||
          faultedRef.current ||
          !hasMountedWorkerRef.current
        ) {
          return;
        }
        const res = await pool.dispatchEvent(
          instanceId,
          handlerId,
          guestPayload,
          eventMeta,
        );
        if (activeInstanceIdRef.current !== instanceId) return;
        applyWorkerResponse(instanceId, res, eventMeta, true);
      };

      void dispatchNow();
    },
    [applyWorkerResponse],
  );

  const handleRetry = useCallback(() => {
    setFault(null);
    faultedRef.current = false;
    pendingStreamSyntaxErrRef.current = null;
    setRetryEpoch((prev) => prev + 1);
  }, []);

  const handleOpenStage = useCallback(() => {
    if (!onOpenStage) return;
    registerUiBlock({
      blockId,
      sessionId,
      scope,
      title,
      source,
      rev: rev ?? (lastSentRevRef.current || 1),
      complete,
      fallbackMarkdown,
      fallbackReason,
      hydrations: hydrations ?? {},
      stateSnapshot: latestStateSnapshotRef.current,
      lastVNode: committedTreeRef.current,
      persistState: false,
    });
    if (scope) onOpenStage(blockId, title, scope);
    else onOpenStage(blockId, title);
  }, [
    onOpenStage,
    blockId,
    scope,
    sessionId,
    title,
    source,
    rev,
    complete,
    fallbackMarkdown,
    fallbackReason,
    hydrations,
  ]);

  const handleSaveAsArtifact = useCallback(async () => {
    if (savingArtifact) return;
    setSavingArtifact(true);
    setSaveError(null);
    try {
      const registered = getUiBlock(sessionId, blockId, scope);
      const snapshotState =
        Object.keys(latestStateSnapshotRef.current).length > 0
          ? latestStateSnapshotRef.current
          : registered?.stateSnapshot;
      const record: UiBlockRecord = {
        blockId,
        ...(sessionId ? { sessionId } : {}),
        ...(scope ? { scope } : {}),
        ...(title ? { title } : registered?.title ? { title: registered.title } : {}),
        source,
        rev: rev ?? registered?.rev ?? 1,
        complete,
        ...(fallbackMarkdown !== undefined
          ? { fallbackMarkdown }
          : registered?.fallbackMarkdown !== undefined
            ? { fallbackMarkdown: registered.fallbackMarkdown }
            : {}),
        ...(fallbackReason !== undefined
          ? { fallbackReason }
          : registered?.fallbackReason !== undefined
            ? { fallbackReason: registered.fallbackReason }
            : {}),
        hydrations: hydrations ?? registered?.hydrations ?? {},
        stateSnapshot: snapshotState ?? {},
        lastVNode: committedTreeRef.current ?? registered?.lastVNode ?? null,
      };
      const created = await saveUiBlockAsArtifact(record, snapshotState);
      setSavedArtifact(true);
      stage?.openStage({ kind: 'artifact', id: created.id, label: created.title });
      clearTimeout(savedTimerRef.current);
      savedTimerRef.current = setTimeout(() => setSavedArtifact(false), 3000);
    } catch (err) {
      setSaveError(errorMessage(err, tr('ui.cards.infoCard.couldNotSaveArtifact')));
    } finally {
      setSavingArtifact(false);
    }
  }, [
    savingArtifact,
    sessionId,
    blockId,
    scope,
    title,
    source,
    rev,
    complete,
    fallbackMarkdown,
    fallbackReason,
    hydrations,
    stage,
  ]);

  const showDockToStage = layoutMode === 'inline' && Boolean(onOpenStage);
  const showSaveArtifact = complete !== false;
  const hasSource = source.trim().length > 0;
  const showHeader = Boolean(title) || showDockToStage || showSaveArtifact || hasSource;

  return (
    <div
      data-testid="vdom-host"
      data-layout-mode={layoutMode}
      style={{
        contain: 'layout style paint',
        isolation: 'isolate',
        position: 'relative',
        overflow: 'hidden',
        containerType: 'inline-size',
      }}
      className={cn(
        'cui-root cui-container w-full space-y-3 py-0.5 text-fg',
        layoutMode === 'inline'
          ? 'max-w-3xl border-l-[3px] border-accent pl-4'
          : 'max-w-none',
      )}
    >
      {showHeader && (
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div className="min-w-0 flex-1">
            {title && (
              <div className="text-[16.5px] font-semibold leading-snug">{title}</div>
            )}
          </div>
          <div className="flex flex-none items-center gap-1">
            {showDockToStage && (
              <button
                type="button"
                onClick={handleOpenStage}
                aria-label={tr('ui.cards.infoCard.expandInStage')}
                title={tr('ui.cards.infoCard.expandInStage')}
                className="inline-flex min-h-11 items-center gap-1 rounded px-2 py-1 text-[11.5px] text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg motion-reduce:transition-none md:min-h-8"
              >
                <Maximize2 className="h-3.5 w-3.5" aria-hidden="true" />
                <span className="hidden sm:inline">{tr('ui.cards.infoCard.expandInStage')}</span>
              </button>
            )}
            {showSaveArtifact && (
              <button
                type="button"
                onClick={() => {
                  void handleSaveAsArtifact();
                }}
                disabled={savingArtifact}
                aria-label={tr('ui.cards.infoCard.saveAsArtifact')}
                title={tr('ui.cards.infoCard.saveAsArtifact')}
                className="inline-flex min-h-11 items-center gap-1 rounded px-2 py-1 text-[11.5px] text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg disabled:opacity-50 motion-reduce:transition-none md:min-h-8"
              >
                {savingArtifact ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin motion-reduce:animate-none" aria-hidden="true" />
                ) : savedArtifact ? (
                  <Check className="h-3.5 w-3.5 text-[var(--ok-ink,var(--ok))]" aria-hidden="true" />
                ) : (
                  <BookmarkPlus className="h-3.5 w-3.5" aria-hidden="true" />
                )}
                <span className="hidden sm:inline">
                  {savedArtifact ? tr('ui.cards.infoCard.saved') : tr('ui.cards.infoCard.saveAsArtifact')}
                </span>
              </button>
            )}
            {hasSource && (
              <button
                type="button"
                onClick={() => setShowSource((prev) => !prev)}
                aria-expanded={showSource}
                aria-label={showSource ? HIDE_SOURCE_LABEL : VIEW_SOURCE_LABEL}
                title={showSource ? HIDE_SOURCE_LABEL : VIEW_SOURCE_LABEL}
                className="inline-flex min-h-11 items-center gap-1 rounded px-2 py-1 text-[11.5px] text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg motion-reduce:transition-none md:min-h-8"
              >
                <Code2 className="h-3.5 w-3.5" aria-hidden="true" />
                <span className="hidden sm:inline">
                  {showSource ? HIDE_SOURCE_LABEL : VIEW_SOURCE_LABEL}
                </span>
              </button>
            )}
          </div>
        </div>
      )}

      {saveError && (
        <div role="alert" className="font-mono text-[11.5px] text-danger-ink">
          {saveError}
        </div>
      )}

      {useMarkdownFallback ? (
        <div data-testid="vdom-host-fallback" className="space-y-2">
          {fallbackMarkdown?.trim() ? (
            <div className="md break-words text-[14px]">
              <MarkdownMessage content={fallbackMarkdown} />
            </div>
          ) : (
            <div className="rounded-md border border-line bg-panel-2/50 px-3.5 py-2.5 text-[12.5px] text-fg-dim">
              {fallbackReason?.trim() || FALLBACK_NOTICE_MESSAGE}
            </div>
          )}
        </div>
      ) : fault ? (
        <div data-testid="vdom-host-fault" className="space-y-3">
          <div
            role="alert"
            className="space-y-2 rounded-md border border-line border-l-[3px] border-l-danger-ink bg-danger/10 px-3.5 py-3 text-[12.5px] text-fg"
          >
            <div className="flex items-start justify-between gap-3">
              <div className="flex min-w-0 items-start gap-2">
                <AlertCircle className="mt-0.5 h-4 w-4 flex-none text-danger-ink" aria-hidden="true" />
                <div className="min-w-0 space-y-1">
                  <div className="font-medium text-fg">{FAULT_HEADING_MESSAGE}</div>
                  {fault.message && (
                    <div className="break-words font-mono text-[11px] text-fg-dim">
                      {fault.message}
                    </div>
                  )}
                </div>
              </div>
              <button
                type="button"
                onClick={handleRetry}
                className="inline-flex min-h-9 flex-none items-center gap-1.5 rounded-md border border-line bg-panel px-2.5 py-1 text-[12px] font-medium text-fg transition-colors hover:border-fg-dim focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring motion-reduce:transition-none"
              >
                <RotateCcw className="h-3.5 w-3.5 text-fg-dim" aria-hidden="true" />
                <span>{tr('ui.artifacts.retry')}</span>
              </button>
            </div>
          </div>
          {fallbackMarkdown?.trim() && (
            <div className="md break-words text-[14px]">
              <MarkdownMessage content={fallbackMarkdown} />
            </div>
          )}
        </div>
      ) : !renderSnapshot.hasCommitted ? (
        <div
          data-testid="vdom-host-streaming"
          aria-label={tr('ui.cards.infoCard.writingCard')}
          className="space-y-3 py-1"
        >
          <div className="h-4 w-44 animate-pulse rounded bg-panel-2 motion-reduce:animate-none" />
          <div className="h-20 w-full animate-pulse rounded bg-panel-2 motion-reduce:animate-none" />
        </div>
      ) : (
        <div className="min-w-0 [&>[data-testid=ui-runtime-root]]:border-l-0 [&>[data-testid=ui-runtime-root]]:pl-0">
          <PrimitiveRenderer
            root={renderSnapshot.tree}
            streaming={!complete}
            hydrations={hydrations}
            ackSeqs={renderSnapshot.ackSeqs}
            gestureGate={gestureGate}
            inputEchoGuard={echoGuard}
            layoutMode={layoutMode}
            onEvent={handleRendererEvent}
            onIntent={executeIntent}
          />
        </div>
      )}

      {showSource && hasSource && (
        <div data-testid="vdom-host-source" className="min-w-0 pt-1">
          <CardCode code={source} language="tsx" />
        </div>
      )}
    </div>
  );
}

export default VdomHost;
