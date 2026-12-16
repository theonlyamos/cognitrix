import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ChatMessage } from '@/context/SessionContext';
import type { BackendChatEntry } from '@/lib/transcript';
import { replayBoundary } from './useChatRuns';
import {
  CHAT_PAGE_SIZE,
  FETCH_AHEAD_PX,
  normalizeChatResponse,
  usePaginatedChat,
  type PaginatedChatResponse,
} from './usePaginatedChat';

const apiGet = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api', () => ({
  api: { get: apiGet },
}));

type ObserverRecord = {
  callback: IntersectionObserverCallback;
  options?: IntersectionObserverInit;
  target: Element | null;
  disconnected: boolean;
};

function makeEntries(start: number, count: number): BackendChatEntry[] {
  const out: BackendChatEntry[] = [];
  for (let i = 0; i < count; i += 1) {
    const seq = start + i;
    out.push({
      role: seq % 2 === 0 ? 'user' : 'assistant',
      type: 'text',
      content: `msg-${seq}`,
    });
  }
  return out;
}

describe('usePaginatedChat', () => {
  let observers: ObserverRecord[] = [];
  const liveObservers = () => observers.filter((o) => !o.disconnected);
  const triggerIntersect = (isIntersecting = true) => act(() => {
    for (const obs of liveObservers()) {
      obs.callback([{ isIntersecting } as IntersectionObserverEntry], {} as IntersectionObserver);
    }
  });

  beforeEach(() => {
    apiGet.mockReset();
    observers = [];
    vi.stubGlobal('IntersectionObserver', class {
      private rec: ObserverRecord;
      constructor(callback: IntersectionObserverCallback, options?: IntersectionObserverInit) {
        this.rec = { callback, options, target: null, disconnected: false };
        observers.push(this.rec);
      }
      observe(target: Element) { this.rec.target = target; }
      disconnect() { this.rec.disconnected = true; }
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('fetches only the latest page on open and assigns stable sequence-keyed ids', async () => {
    const page1: PaginatedChatResponse = {
      messages: makeEntries(50, 50),
      total: 100,
      has_more: true,
      next_before: 50,
      start_index: 50,
      prior_turns: 25,
    };
    apiGet.mockResolvedValueOnce({ data: page1 });

    const { result } = renderHook(() => usePaginatedChat());
    let loaded!: Awaited<ReturnType<typeof result.current.loadInitial>>;
    await act(async () => {
      loaded = await result.current.loadInitial('chat-1');
    });

    expect(apiGet).toHaveBeenCalledWith('/sessions/chat-1/chat', { params: { limit: CHAT_PAGE_SIZE } });
    expect(loaded.stale).toBe(false);
    expect(loaded.messages).toHaveLength(50);
    expect(loaded.messages[0].id).toBe('hist-s50');
    expect(loaded.messages[0].content).toBe('msg-50');
    expect(loaded.messages[49].id).toBe('hist-s99');
    // loadInitial must NOT mutate pager state/refs before commitInitial is called.
    expect(result.current.hasMore).toBe(false);
    expect(result.current.total).toBe(0);
    expect(result.current.priorTurns).toBe(0);
    expect(result.current.priorTurnsRef.current).toBe(0);

    act(() => {
      result.current.commitInitial(loaded);
    });
    expect(result.current.hasMore).toBe(true);
    expect(result.current.nextBefore).toBe(50);
    expect(result.current.startIndex).toBe(50);
    expect(result.current.total).toBe(100);
    expect(result.current.priorTurns).toBe(25);
    expect(result.current.priorTurnsRef.current).toBe(25);
  });

  it('loads older pages on upward scroll intersection, keeps stable ids, and invokes beforePrepend before updating', async () => {
    const order: string[] = [];
    const scroller = document.createElement('div');
    let rendered: ChatMessage[] = [];

    apiGet
      .mockResolvedValueOnce({
        data: {
          messages: makeEntries(60, 40),
          total: 100,
          has_more: true,
          next_before: 60,
          start_index: 60,
          prior_turns: 30,
        },
      })
      .mockResolvedValueOnce({
        data: {
          messages: makeEntries(20, 40),
          total: 100,
          has_more: true,
          next_before: 20,
          start_index: 20,
          prior_turns: 10,
        },
      })
      .mockResolvedValueOnce({
        data: {
          messages: makeEntries(0, 20),
          total: 100,
          has_more: false,
          next_before: null,
          start_index: 0,
          prior_turns: 0,
        },
      });

    const { result } = renderHook(() => usePaginatedChat({
      pageSize: 40,
      root: () => scroller,
      beforePrepend: () => order.push('beforePrepend'),
      onPrepend: ({ messages, prevHistoryCount }) => {
        order.push(`onPrepend:${prevHistoryCount}->${messages.length}`);
        rendered = [...messages, ...rendered.slice(prevHistoryCount)];
      },
    }));

    act(() => result.current.topRef(document.createElement('div')));
    await act(async () => {
      const initial = await result.current.loadInitial('chat-1');
      rendered = result.current.commitInitial(initial).messages;
    });

    const firstIdBefore = rendered[0].id;
    expect(firstIdBefore).toBe('hist-s60');
    expect(liveObservers()).toHaveLength(1);
    expect(liveObservers()[0].options).toMatchObject({
      root: scroller,
      rootMargin: `${FETCH_AHEAD_PX}px 0px 0px 0px`,
    });

    // Scroll near top -> loads page 2 (seq 20..59).
    await act(async () => {
      triggerIntersect(true);
      await Promise.resolve();
    });

    expect(apiGet).toHaveBeenCalledWith('/sessions/chat-1/chat', { params: { limit: 40, before: 60 } });
    expect(order).toEqual(['beforePrepend', 'onPrepend:40->80']);
    expect(rendered).toHaveLength(80);
    expect(rendered[0].id).toBe('hist-s20');
    // Previously loaded message keeps its exact React key for scroll anchoring.
    expect(rendered[40].id).toBe(firstIdBefore);
    expect(result.current.prependTick).toBe(1);
    expect(result.current.hasMore).toBe(true);
    expect(result.current.nextBefore).toBe(20);
    expect(result.current.priorTurns).toBe(10);

    // Scroll near top again -> loads final page (seq 0..19).
    await act(async () => {
      triggerIntersect(true);
      await Promise.resolve();
    });

    expect(apiGet).toHaveBeenCalledWith('/sessions/chat-1/chat', { params: { limit: 40, before: 20 } });
    expect(rendered).toHaveLength(100);
    expect(rendered[0].id).toBe('hist-s0');
    expect(rendered[60].id).toBe(firstIdBefore);
    expect(result.current.hasMore).toBe(false);
    expect(result.current.nextBefore).toBeNull();
    expect(result.current.priorTurns).toBe(0);
    expect(liveObservers()).toHaveLength(0);
  });

  it('pairs tool_calls and tool results cleanly across page boundaries', async () => {
    let rendered: ChatMessage[] = [];
    apiGet
      .mockResolvedValueOnce({
        data: {
          messages: [
            { role: 'tool', tool_call_id: 'tc-1', content: 'done output', outcome: { status: 'success' } },
            { role: 'assistant', type: 'text', content: 'Finished!' },
          ],
          total: 4,
          has_more: true,
          next_before: 2,
          start_index: 2,
          prior_turns: 1,
        },
      })
      .mockResolvedValueOnce({
        data: {
          messages: [
            { role: 'user', type: 'text', content: 'Run check' },
            { role: 'assistant', type: 'tool_calls', content: '', tool_calls: [{ name: 'bash', tool_call_id: 'tc-1', arguments: { cmd: 'ls' } }] },
          ],
          total: 4,
          has_more: false,
          next_before: null,
          start_index: 0,
          prior_turns: 0,
        },
      });

    const { result } = renderHook(() => usePaginatedChat({
      pageSize: 2,
      onPrepend: ({ messages, prevHistoryCount }) => {
        rendered = [...messages, ...rendered.slice(prevHistoryCount)];
      },
    }));

    await act(async () => {
      const init = await result.current.loadInitial('chat-tools');
      rendered = result.current.commitInitial(init).messages;
    });
    expect(rendered).toHaveLength(1);
    expect(rendered[0].content).toBe('Finished!');

    await act(async () => {
      await result.current.loadEarlier();
    });

    expect(rendered.map((m) => m.role)).toEqual(['user', 'tool', 'assistant']);
    expect(rendered[1].tools?.[0]).toMatchObject({ name: 'bash', status: 'done', result: 'done output' });
    expect(rendered[2].id).toBe('hist-s3');
  });

  it('deduplicates concurrent loadEarlier requests and ignores stale fetches after chat switch', async () => {
    let resolveChat1Older!: (v: unknown) => void;
    let resolveChat1Init!: (v: unknown) => void;
    const onPrepend = vi.fn();
    const beforePrepend = vi.fn();

    // 1. Stale loadInitial for chat-1 resolving after chat-2 loaded.
    apiGet
      .mockImplementationOnce(() => new Promise((r) => { resolveChat1Init = r; }))
      .mockResolvedValueOnce({
        data: {
          messages: makeEntries(10, 10),
          total: 20,
          has_more: true,
          next_before: 10,
          start_index: 10,
          prior_turns: 5,
        },
      })
      .mockImplementationOnce(() => new Promise((r) => { resolveChat1Older = r; }))
      .mockResolvedValueOnce({
        data: {
          messages: makeEntries(0, 4),
          total: 4,
          has_more: false,
          next_before: null,
          start_index: 0,
          prior_turns: 0,
        },
      });

    const { result } = renderHook(() => usePaginatedChat({
      pageSize: 10,
      beforePrepend,
      onPrepend,
    }));

    let pChat1!: Promise<Awaited<ReturnType<typeof result.current.loadInitial>>>;
    await act(async () => {
      pChat1 = result.current.loadInitial('chat-1');
      const pChat2 = await result.current.loadInitial('chat-2');
      expect(pChat2.stale).toBe(false);
      expect(pChat2.messages[0].content).toBe('msg-10');
      result.current.commitInitial(pChat2);
    });

    await act(async () => {
      resolveChat1Init({ data: { messages: makeEntries(0, 2), total: 2, has_more: false, next_before: null, start_index: 0 } });
      const staleRes = await pChat1;
      expect(staleRes.stale).toBe(true);
    });
    expect(result.current.total).toBe(20);
    expect(result.current.nextBefore).toBe(10);

    // 2. Duplicate concurrent loadEarlier only fires one request.
    let olderA!: Promise<boolean>;
    let olderB!: Promise<boolean>;
    act(() => {
      olderA = result.current.loadEarlier();
      olderB = result.current.loadEarlier();
    });
    expect(await olderB).toBe(false);
    expect(apiGet.mock.calls.filter(([p, cfg]) => p === '/sessions/chat-2/chat' && cfg?.params?.before === 10)).toHaveLength(1);

    // 3. Switch to chat-3 while chat-2's older page is still in flight -> stale older page is discarded.
    await act(async () => {
      result.current.reset();
      const loaded3 = await result.current.loadInitial('chat-3');
      result.current.commitInitial(loaded3);
    });
    await act(async () => {
      resolveChat1Older({
        data: { messages: makeEntries(0, 10), total: 20, has_more: false, next_before: null, start_index: 0 },
      });
      expect(await olderA).toBe(false);
    });

    expect(beforePrepend).not.toHaveBeenCalled();
    expect(onPrepend).not.toHaveBeenCalled();
    expect(result.current.total).toBe(4);
    expect(result.current.hasMore).toBe(false);
  });

  it('normalizes legacy plain array responses cleanly', () => {
    const entries = makeEntries(0, 3);
    expect(normalizeChatResponse(entries)).toEqual({
      messages: entries,
      total: 3,
      has_more: false,
      next_before: null,
      start_index: 0,
      prior_turns: 0,
    });
  });

  it('computes replayBoundary accurately for tail pages with and without compaction fold', () => {
    const tail = makeEntries(70, 50); // total 120
    expect(replayBoundary(tail, { history_len: 115 }, { startIndex: 70, total: 120 })).toBe(115);
    // Unfolded tail page (total === fold.before): boundary stays at fold.before.
    expect(
      replayBoundary(
        tail,
        { history_len: 12, history_fold: { before: 120, head: '[Summary' } },
        { startIndex: 70, total: 120 },
      ),
    ).toBe(120);
    // Folded history (startIndex === 0 and starts with summary head): boundary is history_len.
    const folded = [{ role: 'user', type: 'summary', content: '[Summary of earlier]' }, ...makeEntries(1, 14)];
    expect(
      replayBoundary(
        folded,
        { history_len: 12, history_fold: { before: 120, head: '[Summary' } },
        { startIndex: 0, total: 15 },
      ),
    ).toBe(12);
  });

  it('does not mutate committed pager refs when a fetched refresh is rejected before commitInitial', async () => {
    apiGet
      .mockResolvedValueOnce({
        data: {
          messages: makeEntries(50, 50),
          total: 100,
          has_more: true,
          next_before: 50,
          start_index: 50,
          prior_turns: 25,
          history_version: 'v1',
        },
      })
      .mockResolvedValueOnce({
        data: {
          messages: makeEntries(52, 50),
          total: 102,
          has_more: true,
          next_before: 52,
          start_index: 52,
          prior_turns: 26,
          history_version: 'v1',
        },
      });

    const { result } = renderHook(() => usePaginatedChat({ pageSize: 50 }));
    await act(async () => {
      const initial = await result.current.loadInitial('chat-1');
      result.current.commitInitial(initial);
    });

    // Simulate a turn-end refresh whose response is rejected by loadConversation
    // (e.g. expectedGeneration mismatch) and therefore never passed to commitInitial.
    await act(async () => {
      const rejected = await result.current.loadInitial('chat-1');
      expect(rejected.stale).toBe(false);
      expect(rejected.page.total).toBe(102);
    });

    expect(result.current.startIndex).toBe(50);
    expect(result.current.nextBefore).toBe(50);
    expect(result.current.total).toBe(100);
    expect(result.current.priorTurns).toBe(25);
    expect(result.current.priorTurnsRef.current).toBe(25);
    expect(result.current.historyVersion).toBe('v1');
  });

  it('preserves already-loaded older pages on a same-chat refresh with unchanged history_version', async () => {
    let rendered: ChatMessage[] = [];
    apiGet
      // Initial page: seq 60..99
      .mockResolvedValueOnce({
        data: {
          messages: makeEntries(60, 40),
          total: 100,
          has_more: true,
          next_before: 60,
          start_index: 60,
          prior_turns: 30,
          history_version: 'v1',
        },
      })
      // loadEarlier: seq 20..59
      .mockResolvedValueOnce({
        data: {
          messages: makeEntries(20, 40),
          total: 100,
          has_more: true,
          next_before: 20,
          start_index: 20,
          prior_turns: 10,
          history_version: 'v1',
        },
      })
      // Turn-end refresh after 2 new messages appended (seq 100..101): server returns latest 40 (seq 62..101).
      .mockResolvedValueOnce({
        data: {
          messages: makeEntries(62, 40),
          total: 102,
          has_more: true,
          next_before: 62,
          start_index: 62,
          prior_turns: 31,
          history_version: 'v1',
        },
      });

    const { result } = renderHook(() => usePaginatedChat({
      pageSize: 40,
      onPrepend: ({ messages, prevHistoryCount }) => {
        rendered = [...messages, ...rendered.slice(prevHistoryCount)];
      },
    }));

    await act(async () => {
      const init = await result.current.loadInitial('chat-1');
      rendered = result.current.commitInitial(init).messages;
    });
    await act(async () => {
      await result.current.loadEarlier();
    });
    expect(rendered).toHaveLength(80);
    expect(rendered[0].id).toBe('hist-s20');

    let committed!: ReturnType<typeof result.current.commitInitial>;
    await act(async () => {
      const refreshed = await result.current.loadInitial('chat-1');
      committed = result.current.commitInitial(refreshed);
      rendered = committed.messages;
    });

    expect(committed.preservedOlder).toBe(true);
    expect(rendered).toHaveLength(82);
    expect(rendered[0].id).toBe('hist-s20');
    expect(rendered[81].id).toBe('hist-s101');
    expect(rendered[81].content).toBe('msg-101');
    // Older-page pagination cursor and priorTurns remain anchored at seq 20.
    expect(result.current.startIndex).toBe(20);
    expect(result.current.nextBefore).toBe(20);
    expect(result.current.hasMore).toBe(true);
    expect(result.current.priorTurns).toBe(10);
    expect(result.current.total).toBe(102);
  });

  it('resets cleanly to the latest window when loadEarlier sees a changed history_version (compaction fold)', async () => {
    const beforePrepend = vi.fn();
    let rendered: ChatMessage[] = [];
    let lastUpdateReset: boolean | undefined;

    apiGet
      // Initial page before compaction fold: seq 50..99, version 'v1'.
      .mockResolvedValueOnce({
        data: {
          messages: makeEntries(50, 50),
          total: 100,
          has_more: true,
          next_before: 50,
          start_index: 50,
          prior_turns: 25,
          history_version: 'v1',
        },
      })
      // User requests before=50 after compaction folded history into 70 entries (version 'v2'):
      // server returns 0..49 (stops short of total=70).
      .mockResolvedValueOnce({
        data: {
          messages: makeEntries(0, 50),
          total: 70,
          has_more: false,
          next_before: null,
          start_index: 0,
          prior_turns: 0,
          history_version: 'v2',
        },
      })
      // Hook fetches latest window (seq 20..69) for 'v2'.
      .mockResolvedValueOnce({
        data: {
          messages: makeEntries(20, 50),
          total: 70,
          has_more: true,
          next_before: 20,
          start_index: 20,
          prior_turns: 10,
          history_version: 'v2',
        },
      });

    const { result } = renderHook(() => usePaginatedChat({
      pageSize: 50,
      beforePrepend,
      onPrepend: ({ messages, prevHistoryCount, reset }) => {
        lastUpdateReset = reset;
        rendered = [...messages, ...rendered.slice(prevHistoryCount)];
      },
    }));

    await act(async () => {
      const init = await result.current.loadInitial('chat-fold');
      rendered = result.current.commitInitial(init).messages;
    });
    expect(rendered).toHaveLength(50);

    await act(async () => {
      const ok = await result.current.loadEarlier();
      expect(ok).toBe(true);
    });

    expect(beforePrepend).not.toHaveBeenCalled();
    expect(lastUpdateReset).toBe(true);
    expect(apiGet).toHaveBeenLastCalledWith('/sessions/chat-fold/chat', { params: { limit: 50 } });
    // Replaced cleanly with latest 50 entries of v2: zero duplicates, zero gaps.
    expect(rendered).toHaveLength(50);
    expect(rendered[0].id).toBe('hist-s20');
    expect(rendered[49].id).toBe('hist-s69');
    expect(result.current.historyVersion).toBe('v2');
    expect(result.current.startIndex).toBe(20);
    expect(result.current.nextBefore).toBe(20);
    expect(result.current.total).toBe(70);
    expect(result.current.priorTurns).toBe(10);
  });

  it('resets cleanly without an extra fetch when folded history fits in the returned window and on version-changed refresh', async () => {
    let rendered: ChatMessage[] = [];
    const foldedEntries: BackendChatEntry[] = [
      { role: 'user', type: 'summary', content: '[Summary of earlier conversation]' },
      ...makeEntries(1, 5),
    ];

    apiGet
      // Initial page before fold: seq 50..99, v1
      .mockResolvedValueOnce({
        data: {
          messages: makeEntries(50, 50),
          total: 100,
          has_more: true,
          next_before: 50,
          start_index: 50,
          prior_turns: 25,
          history_version: 'v1',
        },
      })
      // loadEarlier after fold into 6 entries: before=50 already returns all 6 entries (0..5).
      .mockResolvedValueOnce({
        data: {
          messages: foldedEntries,
          total: 6,
          has_more: false,
          next_before: null,
          start_index: 0,
          prior_turns: 0,
          history_version: 'v2',
        },
      })
      // Refresh with yet another version v3 resets instead of merging.
      .mockResolvedValueOnce({
        data: {
          messages: makeEntries(0, 4),
          total: 4,
          has_more: false,
          next_before: null,
          start_index: 0,
          prior_turns: 0,
          history_version: 'v3',
        },
      });

    const { result } = renderHook(() => usePaginatedChat({
      pageSize: 50,
      onPrepend: ({ messages, prevHistoryCount }) => {
        rendered = [...messages, ...rendered.slice(prevHistoryCount)];
      },
    }));

    await act(async () => {
      const init = await result.current.loadInitial('chat-small-fold');
      rendered = result.current.commitInitial(init).messages;
    });

    await act(async () => {
      await result.current.loadEarlier();
    });
    // No redundant third fetch needed because 0 + 6 === total (6).
    // parseChatEntries hides the internal `type: 'summary'` marker at seq 0, leaving 5 rendered rows (hist-s1..hist-s5).
    expect(apiGet).toHaveBeenCalledTimes(2);
    expect(rendered).toHaveLength(5);
    expect(rendered[0].id).toBe('hist-s1');
    expect(rendered[4].id).toBe('hist-s5');
    expect(result.current.total).toBe(6);
    expect(result.current.hasMore).toBe(false);
    expect(result.current.historyVersion).toBe('v2');

    // Refresh with v3 replaces cleanly.
    await act(async () => {
      const refreshed = await result.current.loadInitial('chat-small-fold');
      const committed = result.current.commitInitial(refreshed);
      expect(committed.preservedOlder).toBe(false);
      rendered = committed.messages;
    });
    expect(rendered).toHaveLength(4);
    expect(result.current.historyVersion).toBe('v3');
    expect(result.current.total).toBe(4);
  });
});
