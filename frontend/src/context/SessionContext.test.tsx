import { act, renderHook } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { STREAM_FLUSH_MS } from '@/hooks/useGroupedText';
import { getUiBlock, resetUiBlockRegistryForTest } from '@/lib/uiBlockRegistry';
import { SessionProvider, useSession } from './SessionContext';

function wrapper({ children }: { children: ReactNode }) {
  return <SessionProvider>{children}</SessionProvider>;
}

describe('SessionContext tool calls', () => {
  it('attaches reconciled upload artifacts to the latest user message', () => {
    const { result } = renderHook(() => useSession(), { wrapper });

    act(() => {
      result.current.addMessage('user', 'Please edit this image.');
      result.current.addMessage('assistant', 'Working on it.');
      result.current.attachArtifactsToLatestUser([
        { id: 'uploaded-image-1', mime_type: 'image/png', filename: 'source.png', origin: 'uploaded' },
      ]);
    });

    expect(result.current.messages[0].artifacts).toEqual([
      { id: 'uploaded-image-1', mime_type: 'image/png', filename: 'source.png', origin: 'uploaded' },
    ]);
    expect(result.current.messages[1].artifacts).toBeUndefined();
  });

  it('renders a terminal error when the matching start event is absent', () => {
    const { result } = renderHook(() => useSession(), { wrapper });

    act(() => {
      result.current.resolveToolCall('Malformed tool call', 'error', {
        id: 'malformed-1',
        result: 'Error: malformed tool call (no name)',
      });
    });

    expect(result.current.messages).toEqual([
      expect.objectContaining({
        role: 'tool',
        tools: [{
          id: 'malformed-1',
          name: 'Malformed tool call',
          status: 'error',
          result: 'Error: malformed tool call (no name)',
        }],
      }),
    ]);
  });

  it('ignores an unmatched normal completion replay', () => {
    const { result } = renderHook(() => useSession(), { wrapper });

    act(() => {
      result.current.resolveToolCall('Search docs', 'done', {
        id: 'tool-1',
        result: 'Found relevant documentation',
      });
    });

    expect(result.current.messages).toEqual([]);
  });

  it('keeps an unmatched successful artifact completion visible', () => {
    const { result } = renderHook(() => useSession(), { wrapper });

    act(() => {
      result.current.resolveToolCall('Generate Image', 'done', {
        id: 'image-1',
        result: 'Image generated.',
        artifacts: [{ id: 'artifact-1', mime_type: 'image/png', filename: 'image.png' }],
      });
    });

    expect(result.current.messages).toEqual([
      expect.objectContaining({
        role: 'tool',
        tools: [expect.objectContaining({
          id: 'image-1',
          name: 'Generate Image',
          status: 'done',
          artifacts: [{ id: 'artifact-1', mime_type: 'image/png', filename: 'image.png' }],
        })],
      }),
    ]);
  });

  it('marks only running tools as stopped while preserving completed tools', () => {
    const { result } = renderHook(() => useSession(), { wrapper });

    act(() => {
      result.current.addToolCall('Generate Image', { id: 'image-1' });
      result.current.addToolCall('Search docs', { id: 'search-1' });
      result.current.resolveToolCall('Search docs', 'done', {
        id: 'search-1',
        result: 'Found it',
      });
      result.current.stopRunningTools();
    });

    expect(result.current.messages[0].tools).toEqual([
      expect.objectContaining({
        id: 'image-1',
        status: 'stopped',
        result: 'Stopped by user.',
      }),
      expect.objectContaining({
        id: 'search-1',
        status: 'done',
        result: 'Found it',
      }),
    ]);
  });

  it('marks only running tools as failed after a terminal turn error', () => {
    const { result } = renderHook(() => useSession(), { wrapper });

    act(() => {
      result.current.addToolCall('Search docs', { id: 'search-1' });
      result.current.failRunningTools('Provider disconnected');
    });

    expect(result.current.messages[0].tools).toEqual([
      expect.objectContaining({
        id: 'search-1',
        status: 'error',
        result: 'Provider disconnected',
      }),
    ]);
  });
});

describe('SessionContext thinking time', () => {
  it('puts the server\'s thinking time on the reply being written, not on rows before it', () => {
    const { result } = renderHook(() => useSession(), { wrapper });

    act(() => {
      result.current.addMessage('user', 'Is it true?');
      result.current.markThinkingTime(5000);
    });
    expect(result.current.messages[0].thinkingMs).toBeUndefined();

    act(() => {
      result.current.addMessage('assistant', '<think>Check</think>\nYes');
      result.current.markThinkingTime(23_000);
    });
    expect(result.current.messages[1].thinkingMs).toBe(23_000);
  });
});

describe('SessionContext streamed words', () => {
  beforeEach(() => { vi.useFakeTimers(); });
  afterEach(() => { vi.useRealTimers(); });

  it('shows the first words at once and the ones right behind them together', () => {
    let renders = 0;
    const { result } = renderHook(() => { renders += 1; return useSession(); }, { wrapper });
    act(() => { result.current.addMessage('user', 'Tell me.'); });

    act(() => { result.current.appendToLastMessage('Once'); });
    expect(result.current.messages[1]).toMatchObject({ role: 'assistant', content: 'Once' });

    const before = renders;
    for (const word of [' upon', ' a', ' time', ' there', ' was']) act(() => { result.current.appendToLastMessage(word); });
    expect(result.current.messages[1].content).toBe('Once');
    expect(renders).toBe(before);

    act(() => { vi.advanceTimersByTime(STREAM_FLUSH_MS); });
    expect(result.current.messages[1].content).toBe('Once upon a time there was');
    expect(renders).toBe(before + 1);
  });

  it('keeps words and what follows them in the order they came', () => {
    const { result } = renderHook(() => useSession(), { wrapper });
    act(() => { result.current.addMessage('user', 'Look it up.'); });
    act(() => { result.current.appendToLastMessage('Let me'); });
    act(() => {
      result.current.appendToLastMessage(' check.');
      result.current.addToolCall('Search', { id: 'search-1' });
      result.current.appendToLastMessage('Found');
      result.current.appendToLastMessage(' it.');
      result.current.markTurnDuration();
    });
    expect(result.current.messages.map((m) => [m.role, m.content])).toEqual([
      ['user', 'Look it up.'],
      ['assistant', 'Let me check.'],
      ['tool', ''],
      ['assistant', 'Found it.'],
    ]);
    expect(result.current.messages[3].durationMs).toBeDefined();
  });

  it('does not carry words over into another chat', () => {
    const { result } = renderHook(() => useSession(), { wrapper });
    act(() => { result.current.addMessage('user', 'One.'); });
    act(() => { result.current.appendToLastMessage('First'); });
    act(() => {
      result.current.appendToLastMessage(' reply');
      result.current.setMessages([{ id: 'a', role: 'assistant', content: 'Another chat' }]);
    });
    act(() => { vi.advanceTimersByTime(STREAM_FLUSH_MS * 2); });
    expect(result.current.messages).toEqual([{ id: 'a', role: 'assistant', content: 'Another chat' }]);
  });
});

describe('SessionContext Phase 2 UI blocks', () => {
  afterEach(() => {
    resetUiBlockRegistryForTest();
  });

  it('applies ui_block_patch, ui_hydrate, ui_block_fallback, and reply_saved ui_blocks in-place without remounting', () => {
    const { result } = renderHook(() => useSession(), { wrapper });

    act(() => {
      result.current.addMessage('user', 'Show me Q4 metrics');
      result.current.appendToLastMessage('Here are your metrics:\n\n```cognitrix-ui id="dash" title="Q4"\n');
    });

    const initialAssistantId = result.current.messages[1].id;

    // Hydration arrives before first patch (tag closed before patch interval)
    act(() => {
      result.current.applyUiHydrate({
        type: 'ui_hydrate',
        block_id: 'dash',
        node_id: 'rev-chart',
        status: 'ready',
        data: { labels: ['Jan'], series: [{ name: 'MRR', values: [120] }] },
        session_id: 'sess-ui',
      });
    });

    expect(result.current.messages[1].id).toBe(initialAssistantId);
    expect(result.current.messages[1].uiBlocks?.dash.hydrations['rev-chart']).toEqual({
      nodeId: 'rev-chart',
      status: 'ready',
      data: { labels: ['Jan'], series: [{ name: 'MRR', values: [120] }] },
    });

    // Patch rev 2 arrives -> preserves hydrations & message id
    act(() => {
      result.current.applyUiBlockPatch({
        type: 'ui_block_patch',
        block_id: 'dash',
        rev: 2,
        source: 'export default function App() { return <Chart source="rev-chart" />; }',
        complete: false,
        title: 'Q4 Dashboard',
        markdown_fallback: '### Q4 Dashboard',
        session_id: 'sess-ui',
      });
      // Stale out-of-order rev 1 is ignored
      result.current.applyUiBlockPatch({
        type: 'ui_block_patch',
        block_id: 'dash',
        rev: 1,
        source: 'stale',
        complete: false,
        session_id: 'sess-ui',
      });
    });

    expect(result.current.messages[1].id).toBe(initialAssistantId);
    expect(result.current.messages[1].uiBlocks?.dash).toMatchObject({
      blockId: 'dash',
      title: 'Q4 Dashboard',
      rev: 2,
      complete: false,
      source: 'export default function App() { return <Chart source="rev-chart" />; }',
    });
    expect(result.current.messages[1].uiBlocks?.dash.hydrations['rev-chart']?.status).toBe('ready');
    expect(getUiBlock('sess-ui', 'dash')?.rev).toBe(2);

    // reply_saved preserves message id and merges canonical ui_blocks
    act(() => {
      result.current.markReplySaved({
        words: 'Here are your metrics:\n\n```cognitrix-ui id="dash" title="Q4"\nexport default function App() { return <Chart source="rev-chart" />; }\n```',
        plain: true,
        session_id: 'sess-ui',
        ui_blocks: [
          {
            block_id: 'dash',
            title: 'Q4 Dashboard',
            source: 'export default function App() { return <Chart source="rev-chart" />; }',
            markdown_fallback: '### Q4 Dashboard\n\n- **MRR**: 120',
            status: 'ready',
            hydrated: {
              'rev-chart': {
                type: 'ui_hydrate',
                block_id: 'dash',
                node_id: 'rev-chart',
                status: 'ready',
                data: { labels: ['Jan', 'Feb'], series: [{ name: 'MRR', values: [120, 140] }] },
              },
            },
          },
        ],
      });
    });

    expect(result.current.messages[1].id).toBe(initialAssistantId);
    expect(result.current.messages[1].closed).toBe(true);
    expect(result.current.messages[1].uiBlocks?.dash.complete).toBe(true);
    expect(result.current.messages[1].uiBlocks?.dash.hydrations['rev-chart']?.data).toEqual({
      labels: ['Jan', 'Feb'],
      series: [{ name: 'MRR', values: [120, 140] }],
    });
    expect(getUiBlock('sess-ui', 'dash')?.complete).toBe(true);

    // Separate fallback block updates cleanly
    act(() => {
      result.current.addMessage('user', 'Try another');
      result.current.appendToLastMessage('```cognitrix-ui id="bad"\n...');
      result.current.applyUiBlockFallback({
        type: 'ui_block_fallback',
        block_id: 'bad',
        reason: 'Forbidden API usage',
        markdown_fallback: '### Safe Summary\n\n*[Interactive view unavailable]*',
        session_id: 'sess-ui',
      });
    });

    expect(result.current.messages[3].uiBlocks?.bad).toMatchObject({
      blockId: 'bad',
      source: '',
      complete: true,
      fallbackReason: 'Forbidden API usage',
      fallbackMarkdown: '### Safe Summary\n\n*[Interactive view unavailable]*',
    });
    expect(getUiBlock('sess-ui', 'bad')?.fallbackReason).toBe('Forbidden API usage');
  });
});
