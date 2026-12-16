import { useCallback, useEffect, useRef, useState, type MutableRefObject } from 'react';
import type { ChatMessage } from '@/context/SessionContext';
import { api } from '@/lib/api';
import { historySeqOf, parseChatEntries, toChatMessages, type BackendChatEntry } from '@/lib/transcript';

/** Default number of backend entries fetched per page. */
export const CHAT_PAGE_SIZE = 50;
/** Trigger older-page fetches once the top sentinel comes within this many px of the scroll viewport. */
export const FETCH_AHEAD_PX = 400;

export interface PaginatedChatResponse {
  messages: BackendChatEntry[];
  total: number;
  has_more: boolean;
  next_before: number | null;
  start_index: number;
  prior_turns: number;
}

const EMPTY_PAGE: PaginatedChatResponse = {
  messages: [],
  total: 0,
  has_more: false,
  next_before: null,
  start_index: 0,
  prior_turns: 0,
};

/** Accept both the paginated envelope `{ messages, total, has_more, next_before, start_index }`
 *  and legacy / test-mocked plain `BackendChatEntry[]` arrays. */
export function normalizeChatResponse(data: unknown): PaginatedChatResponse {
  if (Array.isArray(data)) {
    const entries = data as BackendChatEntry[];
    return {
      messages: entries,
      total: entries.length,
      has_more: false,
      next_before: null,
      start_index: 0,
      prior_turns: 0,
    };
  }
  if (data && typeof data === 'object' && Array.isArray((data as { messages?: unknown }).messages)) {
    const raw = data as Partial<PaginatedChatResponse> & { messages: BackendChatEntry[] };
    const startIndex = typeof raw.start_index === 'number' && raw.start_index >= 0 ? raw.start_index : 0;
    const total = typeof raw.total === 'number' && raw.total >= 0 ? raw.total : startIndex + raw.messages.length;
    const hasMore = Boolean(raw.has_more);
    const nextBefore = hasMore && typeof raw.next_before === 'number'
      ? raw.next_before
      : hasMore && startIndex > 0
        ? startIndex
        : null;
    const priorTurns = typeof raw.prior_turns === 'number' && raw.prior_turns >= 0 ? raw.prior_turns : 0;
    return {
      messages: raw.messages,
      total,
      has_more: hasMore && nextBefore !== null,
      next_before: nextBefore,
      start_index: startIndex,
      prior_turns: priorTurns,
    };
  }
  return EMPTY_PAGE;
}

export interface InitialChatPage {
  page: PaginatedChatResponse;
  messages: ChatMessage[];
  stale: boolean;
}

export interface PrependUpdate {
  messages: ChatMessage[];
  prevHistoryCount: number;
  page: PaginatedChatResponse;
  mergedRaw: BackendChatEntry[];
  startIndex: number;
  total: number;
}

export interface UsePaginatedChatOptions {
  pageSize?: number;
  /** Whether IntersectionObserver should automatically fetch older pages. Defaults to true. */
  autoLoadEnabled?: boolean;
  /** Scrolling element for IntersectionObserver root. */
  root?: () => HTMLElement | null;
  /** Called synchronously right before older messages are applied, to capture a scroll anchor. */
  beforePrepend?: () => void;
  /** Called with the merged history messages whenever an older page is prepended. */
  onPrepend?: (update: PrependUpdate) => void;
}

export interface PaginatedChat {
  hasMore: boolean;
  loadingOlder: boolean;
  total: number;
  startIndex: number;
  nextBefore: number | null;
  priorTurns: number;
  priorTurnsRef: MutableRefObject<number>;
  prependTick: number;
  loadInitial: (sessionId: string) => Promise<InitialChatPage>;
  loadEarlier: () => Promise<boolean>;
  reset: (keepPendingFor?: string) => void;
  syncTruncated: (keptMessages: ChatMessage[]) => void;
  topRef: (node: HTMLElement | null) => void;
}

const canObserve = () => typeof IntersectionObserver === 'function';

/**
 * Manages paginated transcript loading (`GET /sessions/{id}/chat?limit=N&before=seq`)
 * with upward infinite scroll, duplicate-fetch guards, chat-switch race
 * protection, and scroll-anchor hooks.
 */
export function usePaginatedChat({
  pageSize = CHAT_PAGE_SIZE,
  autoLoadEnabled = true,
  root,
  beforePrepend,
  onPrepend,
}: UsePaginatedChatOptions = {}): PaginatedChat {
  const [hasMore, setHasMore] = useState(false);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [total, setTotal] = useState(0);
  const [startIndex, setStartIndex] = useState(0);
  const [nextBefore, setNextBefore] = useState<number | null>(null);
  const [priorTurns, setPriorTurns] = useState(0);
  const [prependTick, setPrependTick] = useState(0);
  const [autoPaused, setAutoPaused] = useState(false);
  const [sentinel, setSentinel] = useState<HTMLElement | null>(null);

  const sessionIdRef = useRef<string | null>(null);
  const pendingInitialRef = useRef<string | null>(null);
  const generationRef = useRef(0);
  const loadingOlderRef = useRef(false);
  const rawEntriesRef = useRef<BackendChatEntry[]>([]);
  const historyCountRef = useRef(0);
  const startIndexRef = useRef(0);
  const nextBeforeRef = useRef<number | null>(null);
  const hasMoreRef = useRef(false);
  const totalRef = useRef(0);
  const priorTurnsRef = useRef(0);

  const rootRef = useRef(root);
  rootRef.current = root;
  const beforePrependRef = useRef(beforePrepend);
  beforePrependRef.current = beforePrepend;
  const onPrependRef = useRef(onPrepend);
  onPrependRef.current = onPrepend;

  const reset = useCallback((keepPendingFor?: string) => {
    if (keepPendingFor && pendingInitialRef.current === keepPendingFor) {
      return;
    }
    generationRef.current += 1;
    sessionIdRef.current = null;
    pendingInitialRef.current = null;
    loadingOlderRef.current = false;
    rawEntriesRef.current = [];
    historyCountRef.current = 0;
    startIndexRef.current = 0;
    nextBeforeRef.current = null;
    hasMoreRef.current = false;
    totalRef.current = 0;
    priorTurnsRef.current = 0;
    setHasMore(false);
    setLoadingOlder(false);
    setTotal(0);
    setStartIndex(0);
    setNextBefore(null);
    setPriorTurns(0);
    setAutoPaused(false);
  }, []);

  const loadInitial = useCallback(async (sessionId: string): Promise<InitialChatPage> => {
    const gen = ++generationRef.current;
    sessionIdRef.current = sessionId;
    pendingInitialRef.current = sessionId;
    loadingOlderRef.current = false;
    setLoadingOlder(false);
    setAutoPaused(false);

    let res;
    try {
      res = await api.get(`/sessions/${sessionId}/chat`, { params: { limit: pageSize } });
    } finally {
      if (gen === generationRef.current && pendingInitialRef.current === sessionId) {
        pendingInitialRef.current = null;
      }
    }
    if (gen !== generationRef.current || sessionIdRef.current !== sessionId) {
      return { page: EMPTY_PAGE, messages: [], stale: true };
    }

    const page = normalizeChatResponse(res.data);
    const parsed = toChatMessages(parseChatEntries(page.messages, { startIndex: page.start_index }));

    rawEntriesRef.current = page.messages;
    historyCountRef.current = parsed.length;
    startIndexRef.current = page.start_index;
    nextBeforeRef.current = page.next_before;
    hasMoreRef.current = page.has_more;
    totalRef.current = page.total;
    priorTurnsRef.current = page.prior_turns;

    setHasMore(page.has_more);
    setTotal(page.total);
    setStartIndex(page.start_index);
    setNextBefore(page.next_before);
    setPriorTurns(page.prior_turns);

    return { page, messages: parsed, stale: false };
  }, [pageSize]);

  const loadEarlier = useCallback(async (): Promise<boolean> => {
    const sid = sessionIdRef.current;
    const before = nextBeforeRef.current;
    if (!sid || !hasMoreRef.current || before === null || loadingOlderRef.current) {
      return false;
    }

    const gen = generationRef.current;
    loadingOlderRef.current = true;
    setLoadingOlder(true);
    setAutoPaused(false);

    try {
      const res = await api.get(`/sessions/${sid}/chat`, { params: { limit: pageSize, before } });
      if (gen !== generationRef.current || sessionIdRef.current !== sid) {
        return false;
      }

      const older = normalizeChatResponse(res.data);
      if (older.messages.length === 0) {
        hasMoreRef.current = false;
        nextBeforeRef.current = null;
        setHasMore(false);
        setNextBefore(null);
        return false;
      }

      // Guard against overlap if the server returned entries past our cursor.
      const needed = Math.max(0, startIndexRef.current - older.start_index);
      const prefix = needed < older.messages.length ? older.messages.slice(0, needed) : older.messages;
      if (prefix.length === 0) {
        hasMoreRef.current = older.has_more;
        nextBeforeRef.current = older.next_before;
        setHasMore(older.has_more);
        setNextBefore(older.next_before);
        return false;
      }

      const mergedRaw = [...prefix, ...rawEntriesRef.current];
      const nextStart = older.start_index;
      const nextTotal = Math.max(totalRef.current, older.total);
      const nextHistory = toChatMessages(parseChatEntries(mergedRaw, { startIndex: nextStart }));
      const prevHistoryCount = historyCountRef.current;

      // Capture scroll anchor synchronously right before state updates commit.
      beforePrependRef.current?.();

      rawEntriesRef.current = mergedRaw;
      historyCountRef.current = nextHistory.length;
      startIndexRef.current = nextStart;
      nextBeforeRef.current = older.next_before;
      hasMoreRef.current = older.has_more;
      totalRef.current = nextTotal;
      priorTurnsRef.current = older.prior_turns;

      onPrependRef.current?.({
        messages: nextHistory,
        prevHistoryCount,
        page: older,
        mergedRaw,
        startIndex: nextStart,
        total: nextTotal,
      });

      setHasMore(older.has_more);
      setTotal(nextTotal);
      setStartIndex(nextStart);
      setNextBefore(older.next_before);
      setPriorTurns(older.prior_turns);
      setPrependTick((t) => t + 1);
      return true;
    } catch {
      if (gen === generationRef.current) {
        // Pause auto-retrigger until the user clicks or switches chats.
        setAutoPaused(true);
      }
      return false;
    } finally {
      if (gen === generationRef.current) {
        loadingOlderRef.current = false;
        setLoadingOlder(false);
      }
    }
  }, [pageSize]);

  const syncTruncated = useCallback((keptMessages: ChatMessage[]) => {
    let maxSeq = -1;
    let histCount = 0;
    for (const msg of keptMessages) {
      const seq = historySeqOf(msg.id);
      if (seq !== null) {
        histCount += 1;
        if (seq > maxSeq) maxSeq = seq;
      }
    }
    historyCountRef.current = histCount;
    if (maxSeq >= startIndexRef.current) {
      const keepRawLen = Math.min(rawEntriesRef.current.length, maxSeq - startIndexRef.current + 1);
      rawEntriesRef.current = rawEntriesRef.current.slice(0, keepRawLen);
    } else if (histCount === 0) {
      rawEntriesRef.current = [];
    }
  }, []);

  const topRef = useCallback((node: HTMLElement | null) => setSentinel(node), []);

  useEffect(() => {
    if (!hasMore || loadingOlder || autoPaused || !autoLoadEnabled || !sentinel) return;
    if (!canObserve()) return;
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          void loadEarlier();
        }
      },
      { root: rootRef.current?.() ?? null, rootMargin: `${FETCH_AHEAD_PX}px 0px 0px 0px` },
    );
    observer.observe(sentinel);
    return () => observer.disconnect();
  }, [hasMore, loadingOlder, autoPaused, autoLoadEnabled, sentinel, loadEarlier, startIndex]);

  return {
    hasMore,
    loadingOlder,
    total,
    startIndex,
    nextBefore,
    priorTurns,
    priorTurnsRef,
    prependTick,
    loadInitial,
    loadEarlier,
    reset,
    syncTruncated,
    topRef,
  };
}
