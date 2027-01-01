import { act, renderHook, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { useSSE } from '@/hooks/useSSE';

describe('useSSE cleanup', () => {
  afterEach(() => {
    localStorage.clear();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it('uses one stable stream id for the SSE connection and reconnects', async () => {
    const reader = {
      cancel: vi.fn().mockResolvedValue(undefined),
      read: vi.fn(() => new Promise(() => undefined)),
    };
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      body: { getReader: () => reader },
    });
    vi.stubGlobal('fetch', fetchMock);
    localStorage.setItem('token', 'test-token');

    const { result } = renderHook(() => useSSE({ agentId: 'agent-1', autoReconnect: false }));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());

    expect(result.current.streamId).toBeTruthy();
    const firstUrl = String(fetchMock.mock.calls[0][0]);
    expect(firstUrl).toContain(`agent_id=agent-1`);
    expect(firstUrl).toContain(`stream_id=${encodeURIComponent(result.current.streamId)}`);

    act(() => result.current.reconnect());
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    expect(String(fetchMock.mock.calls[1][0])).toContain(
      `stream_id=${encodeURIComponent(result.current.streamId)}`,
    );
  });

  it('forwards the stopped-turn terminal event to the chat consumer', async () => {
    const encoder = new TextEncoder();
    const reader = {
      cancel: vi.fn().mockResolvedValue(undefined),
      read: vi.fn()
        .mockResolvedValueOnce({
          done: false,
          value: encoder.encode('data: {"type":"turn_stopped","session_id":"session-1"}\n\n'),
        })
        .mockResolvedValueOnce({ done: true, value: undefined }),
    };
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: true,
      body: { getReader: () => reader },
    }));
    localStorage.setItem('token', 'test-token');
    const onMessage = vi.fn();

    renderHook(() => useSSE({ onMessage, autoReconnect: false }));

    await waitFor(() => expect(onMessage).toHaveBeenCalledWith({
      type: 'turn_stopped',
      session_id: 'session-1',
    }));
  });

  it('forwards attachment ingestion metadata to the chat consumer', async () => {
    const encoder = new TextEncoder();
    const event = {
      type: 'attachments_ingested',
      artifacts: [{ id: 'uploaded-1', mime_type: 'image/png', origin: 'uploaded' }],
      session_id: 'session-1',
    };
    const reader = {
      cancel: vi.fn().mockResolvedValue(undefined),
      read: vi.fn()
        .mockResolvedValueOnce({
          done: false,
          value: encoder.encode(`data: ${JSON.stringify(event)}\n\n`),
        })
        .mockResolvedValueOnce({ done: true, value: undefined }),
    };
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: true,
      body: { getReader: () => reader },
    }));
    localStorage.setItem('token', 'test-token');
    const onMessage = vi.fn();

    renderHook(() => useSSE({ onMessage, autoReconnect: false }));

    await waitFor(() => expect(onMessage).toHaveBeenCalledWith(event));
  });

  it('consumes pending read and cancellation rejections when the connection unmounts', async () => {
    const cancelCatch = vi.fn().mockResolvedValue(undefined);
    const readCatch = vi.fn();
    const readThen = vi.fn(() => ({ catch: readCatch }));
    const reader = {
      cancel: vi.fn(() => ({ catch: cancelCatch })),
      read: vi.fn(() => ({ then: readThen })),
    };
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: true,
      body: { getReader: () => reader },
    }));
    localStorage.setItem('token', 'test-token');

    const { unmount } = renderHook(() => useSSE({ autoReconnect: false }));
    await waitFor(() => expect(reader.read).toHaveBeenCalledOnce());

    unmount();

    expect(readCatch).toHaveBeenCalledOnce();
    expect(reader.cancel).toHaveBeenCalledOnce();
    expect(cancelCatch).toHaveBeenCalledOnce();
  });

  it('stops reconnecting after repeated read failures reach maxRetries', async () => {
    vi.useFakeTimers();
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const readError = new Error('stream failed');
    const readers: Array<{ read: ReturnType<typeof vi.fn>; cancel: ReturnType<typeof vi.fn> }> = [];
    const fetchMock = vi.fn(async () => {
      const reader = {
        read: vi.fn().mockRejectedValue(readError),
        cancel: vi.fn().mockResolvedValue(undefined),
      };
      readers.push(reader);
      return { ok: true, body: { getReader: () => reader } };
    });
    vi.stubGlobal('fetch', fetchMock);
    localStorage.setItem('token', 'test-token');
    const onError = vi.fn();

    const { result, unmount } = renderHook(() => useSSE({ maxRetries: 2, onError }));
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(fetchMock).toHaveBeenCalledTimes(1);

    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(fetchMock).toHaveBeenCalledTimes(2);

    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(onError).toHaveBeenCalledOnce();
    expect(result.current.error).toBe(readError);

    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(readers).toHaveLength(3);
    unmount();
  });

  it('forwards a step\'s thinking time and saved form to the chat', async () => {
    const encoder = new TextEncoder();
    const events = [
      { type: 'generate', content: '<think>Check\n</think>\nYes', session_id: 's1' },
      { type: 'thinking_time', ms: 23000, session_id: 's1' },
      { type: 'reply_saved', words: 'Yes', thinking: 'Check', ms: 23000, session_id: 's1' },
      { type: 'turn_complete', session_id: 's1' },
    ];
    const reader = {
      cancel: vi.fn().mockResolvedValue(undefined),
      read: vi.fn()
        .mockResolvedValueOnce({ done: false, value: encoder.encode(events.map((e) => `data: ${JSON.stringify(e)}\n\n`).join('')) })
        .mockResolvedValueOnce({ done: true, value: undefined }),
    };
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, body: { getReader: () => reader } }));
    localStorage.setItem('token', 'test-token');
    const onMessage = vi.fn();

    renderHook(() => useSSE({ onMessage, autoReconnect: false }));

    await waitFor(() => expect(onMessage).toHaveBeenCalledTimes(4));
    expect(onMessage.mock.calls.map(([e]) => e.type)).toEqual(['generate', 'thinking_time', 'reply_saved', 'turn_complete']);
  });

  it('forwards the agent\'s model switch so the chat box picker follows it', async () => {
    const encoder = new TextEncoder();
    const reader = {
      cancel: vi.fn().mockResolvedValue(undefined),
      read: vi.fn()
        .mockResolvedValueOnce({
          done: false,
          value: encoder.encode('data: {"type":"chat_model","session_id":"s1","chat_model":{"provider":"anthropic","model":"claude-opus-5-5"}}\n\n'),
        })
        .mockResolvedValueOnce({ done: true, value: undefined }),
    };
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, body: { getReader: () => reader } }));
    localStorage.setItem('token', 'test-token');
    const onMessage = vi.fn();

    renderHook(() => useSSE({ onMessage, autoReconnect: false }));

    await waitFor(() => expect(onMessage).toHaveBeenCalledWith({
      type: 'chat_model', session_id: 's1', chat_model: { provider: 'anthropic', model: 'claude-opus-5-5' },
    }));
  });

  it('forwards a screen recording starting to the chat consumer', async () => {
    const encoder = new TextEncoder();
    const reader = {
      cancel: vi.fn().mockResolvedValue(undefined),
      read: vi.fn()
        .mockResolvedValueOnce({
          done: false,
          value: encoder.encode('data: {"type":"recording","id":"rec-1","state":"started","session_id":"session-1"}\n\n'),
        })
        .mockResolvedValueOnce({ done: true, value: undefined }),
    };
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, body: { getReader: () => reader } }));
    localStorage.setItem('token', 'test-token');
    const onMessage = vi.fn();

    renderHook(() => useSSE({ onMessage, autoReconnect: false }));

    await waitFor(() => expect(onMessage).toHaveBeenCalledWith(
      expect.objectContaining({ type: 'recording', id: 'rec-1', state: 'started', session_id: 'session-1' }),
    ));
  });

  it('forwards thinking, run_steps, run_gist, and run_preview events to the chat consumer', async () => {
    const encoder = new TextEncoder();
    const events = [
      { type: 'thinking', content: 'Inspecting auth routes', session_id: 's1' },
      { type: 'run_steps', steps: [{ title: 'Inspect code', status: 'in_progress' }], session_id: 's1' },
      { type: 'run_gist', gist: 'Checking auth middleware', session_id: 's1' },
      {
        type: 'run_preview',
        window_label: 'Chrome',
        tool_name: 'click_in_window',
        image: 'data:image/png;base64,AAAA',
        width: 1280,
        height: 720,
        point: { x: 500, y: 300, normalized: true },
        session_id: 's1',
      },
    ];
    const reader = {
      cancel: vi.fn().mockResolvedValue(undefined),
      read: vi.fn()
        .mockResolvedValueOnce({
          done: false,
          value: encoder.encode(events.map((e) => `data: ${JSON.stringify(e)}\n\n`).join('')),
        })
        .mockResolvedValueOnce({ done: true, value: undefined }),
    };
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, body: { getReader: () => reader } }));
    localStorage.setItem('token', 'test-token');
    const onMessage = vi.fn();

    renderHook(() => useSSE({ onMessage, autoReconnect: false }));

    await waitFor(() => expect(onMessage).toHaveBeenCalledTimes(4));
    expect(onMessage.mock.calls.map(([e]) => e.type)).toEqual([
      'thinking',
      'run_steps',
      'run_gist',
      'run_preview',
    ]);
    expect(onMessage).toHaveBeenNthCalledWith(1, events[0]);
    expect(onMessage).toHaveBeenNthCalledWith(2, events[1]);
    expect(onMessage).toHaveBeenNthCalledWith(3, events[2]);
    expect(onMessage).toHaveBeenNthCalledWith(4, events[3]);
  });

  it('forwards Phase 2 ui_block_patch, ui_hydrate, and ui_block_fallback events', async () => {
    const encoder = new TextEncoder();
    const events = [
      {
        type: 'ui_block_patch',
        block_id: 'budget-1',
        rev: 1,
        source: 'export default function App() { return <Metric label="Runway" value="18m" />; }',
        complete: false,
        session_id: 's1',
      },
      {
        type: 'ui_hydrate',
        block_id: 'budget-1',
        node_id: 'chart-1',
        kind: 'tool_data',
        status: 'ready',
        data: { labels: ['Q1'], series: [{ name: 'Rev', values: [10] }] },
        session_id: 's1',
      },
      {
        type: 'ui_block_fallback',
        block_id: 'bad-1',
        reason: 'Validator rejected code',
        markdown_fallback: '### Fallback\n\n- **Status**: Safe',
        session_id: 's1',
      },
    ];
    const reader = {
      cancel: vi.fn().mockResolvedValue(undefined),
      read: vi.fn()
        .mockResolvedValueOnce({
          done: false,
          value: encoder.encode(events.map((e) => `data: ${JSON.stringify(e)}\n\n`).join('')),
        })
        .mockResolvedValueOnce({ done: true, value: undefined }),
    };
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, body: { getReader: () => reader } }));
    localStorage.setItem('token', 'test-token');
    const onMessage = vi.fn();

    renderHook(() => useSSE({ onMessage, autoReconnect: false }));

    await waitFor(() => expect(onMessage).toHaveBeenCalledTimes(3));
    expect(onMessage.mock.calls.map(([e]) => e.type)).toEqual([
      'ui_block_patch',
      'ui_hydrate',
      'ui_block_fallback',
    ]);
    expect(onMessage).toHaveBeenNthCalledWith(1, events[0]);
    expect(onMessage).toHaveBeenNthCalledWith(2, events[1]);
    expect(onMessage).toHaveBeenNthCalledWith(3, events[2]);
  });
});
