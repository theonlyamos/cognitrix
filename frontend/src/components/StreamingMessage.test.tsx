import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { StreamingMessage, partitionMarkdownBlocks, partitionStreamingSegments } from '@/components/StreamingMessage';
import { ChatMessageRow } from '@/components/ChatMessageRow';
import type { ChatMessage, UiBlockState } from '@/context/SessionContext';
import { api } from '@/lib/api';
import { clearCardStateStoreForTests, getCardOverrides } from '@/lib/cardStateStore';
import { QuickJsWorkerPool, type WorkerLike } from '@/lib/quickjsWorkerPool';
import {
  getUiBlock,
  resetUiBlockRegistryForTest,
  setSharedQuickJsWorkerPoolForTest,
  uiBlockCardStateId,
} from '@/lib/uiBlockRegistry';
import type { WorkerRequest } from '@/lib/vdomProtocol';
import { QuickJsSandboxEngine } from '@/workers/quickjsSandboxEngine';

const nodeRequire = createRequire(import.meta.url);
let cachedWasmModule: WebAssembly.Module | null = null;
function getTestWasmModule(): WebAssembly.Module {
  if (!cachedWasmModule) {
    const wasmPath = nodeRequire.resolve('@jitl/quickjs-wasmfile-release-sync/wasm');
    const buf = readFileSync(wasmPath);
    cachedWasmModule = new WebAssembly.Module(buf);
  }
  return cachedWasmModule;
}

function createRealQuickJsTestWorker(): WorkerLike {
  const engine = new QuickJsSandboxEngine({ wasmModule: getTestWasmModule() });
  let terminated = false;
  let queue: Promise<void> = Promise.resolve();
  const worker: WorkerLike = {
    onmessage: null,
    onerror: null,
    postMessage(req: WorkerRequest) {
      if (terminated) return;
      queue = queue.then(async () => {
        if (terminated) return;
        const res = await engine.handleRequest(req);
        if (!terminated) worker.onmessage?.({ data: res });
      });
    },
    terminate() {
      terminated = true;
      engine.dispose();
    },
  };
  return worker;
}

const wrap = (ui: React.ReactElement) => (
  <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
    {ui}
  </MemoryRouter>
);

describe('partitionMarkdownBlocks', () => {
  it('keeps fenced code blocks (backticks and tildes) intact across blank lines, even when unclosed', () => {
    const unclosedBacktick = 'Intro paragraph\n\n```ts\nconst a = 1;\n\nconst b = 2;';
    expect(partitionMarkdownBlocks(unclosedBacktick)).toEqual([
      'Intro paragraph',
      '```ts\nconst a = 1;\n\nconst b = 2;',
    ]);

    const closedTilde = 'Before\n\n~~~py\ndef f():\n\n    return 1\n~~~\n\nAfter';
    expect(partitionMarkdownBlocks(closedTilde)).toEqual([
      'Before',
      '~~~py\ndef f():\n\n    return 1\n~~~',
      'After',
    ]);
  });

  it('tracks blockquote fences and 4-space/tab list continuations + indented fences intact (FE-3)', () => {
    const blockquoteFence = 'Intro\n\n> ```ts\n> const a = 1;\n>\n> const b = 2;\n> ```\n\nAfter';
    expect(partitionMarkdownBlocks(blockquoteFence)).toEqual([
      'Intro',
      '> ```ts\n> const a = 1;\n>\n> const b = 2;\n> ```',
      'After',
    ]);

    const listWithIndentedFence = [
      '1. First item',
      '',
      '    Continuation paragraph.',
      '',
      '    ```ts',
      '    const x = 1;',
      '',
      '    const y = 2;',
      '    ```',
      '',
      'Outro paragraph.',
    ].join('\n');
    expect(partitionMarkdownBlocks(listWithIndentedFence)).toEqual([
      [
        '1. First item',
        '',
        '    Continuation paragraph.',
        '',
        '    ```ts',
        '    const x = 1;',
        '',
        '    const y = 2;',
        '    ```',
      ].join('\n'),
      'Outro paragraph.',
    ]);

    const tabContinuation = '- Bullet item\n\n\tTab-indented continuation.\n\nNext block.';
    expect(partitionMarkdownBlocks(tabContinuation)).toEqual([
      '- Bullet item\n\n\tTab-indented continuation.',
      'Next block.',
    ]);
  });

  it('keeps documents with reference link or GFM footnote definitions unified, while ignoring definitions inside fences (FE-3)', () => {
    const refDoc = 'Read [the docs][docs-ref] for details.\n\n[docs-ref]: https://example.com/docs';
    expect(partitionMarkdownBlocks(refDoc)).toEqual([refDoc]);

    const footnoteDoc = 'A verified statement[^1].\n\n[^1]: Footnote detail.';
    expect(partitionMarkdownBlocks(footnoteDoc)).toEqual([footnoteDoc]);

    const defInsideFence = 'Before\n\n```md\n[docs-ref]: https://example.com\n```\n\nAfter';
    expect(partitionMarkdownBlocks(defInsideFence)).toEqual([
      'Before',
      '```md\n[docs-ref]: https://example.com\n```',
      'After',
    ]);
  });

  it('keeps consecutive loose ordered and unordered list items in a single block', () => {
    const looseOrdered = '1. First\n\n1. Second\n\n1. Third\n\nAfter list.';
    expect(partitionMarkdownBlocks(looseOrdered)).toEqual([
      '1. First\n\n1. Second\n\n1. Third',
      'After list.',
    ]);

    const looseUnordered = '- Alpha\n\n- Beta\n\n- Gamma\n\nOutro.';
    expect(partitionMarkdownBlocks(looseUnordered)).toEqual([
      '- Alpha\n\n- Beta\n\n- Gamma',
      'Outro.',
    ]);

    // Switching list marker type or encountering a thematic break still starts a new block
    const mixedLists = '1. One\n\n- Bullet\n\n- - -';
    expect(partitionMarkdownBlocks(mixedLists)).toEqual([
      '1. One',
      '- Bullet',
      '- - -',
    ]);

    const { container } = render(
      wrap(
        <StreamingMessage
          stableId="msg-loose-ol"
          content={'1. First\n\n1. Second\n\n1. Third'}
          streaming={false}
        />,
      ),
    );
    const lists = container.querySelectorAll('ol');
    expect(lists).toHaveLength(1);
    expect(lists[0].querySelectorAll('li')).toHaveLength(3);
  });
});

describe('StreamingMessage GFM reference & footnote rendering (FE-3)', () => {
  it('renders reference-style links as real anchors when streaming is false', () => {
    render(
      wrap(
        <StreamingMessage
          stableId="msg-ref"
          content={'Visit [Cognitrix Docs][docs].\n\n[docs]: https://example.com/docs'}
          streaming={false}
        />,
      ),
    );

    const link = screen.getByRole('link', { name: 'Cognitrix Docs' });
    expect(link).toHaveAttribute('href', 'https://example.com/docs');
  });
});

describe('StreamingMessage DOM stability', () => {
  it('preserves completed block DOM nodes across streaming updates and streaming true -> false', () => {
    const { container, rerender } = render(
      wrap(
        <StreamingMessage
          stableId="msg-1"
          content={'First completed paragraph.\n\nSecond streaming'}
          streaming
        />,
      ),
    );

    const firstBlockSlotBefore = container.querySelector('[data-streaming-block="0"]');
    const firstParagraphBefore = firstBlockSlotBefore?.querySelector('p');
    expect(firstParagraphBefore?.textContent).toBe('First completed paragraph.');
    expect(container.querySelector('.caret')).toBeInTheDocument();

    // Tail block grows and a third block starts streaming
    rerender(
      wrap(
        <StreamingMessage
          stableId="msg-1"
          content={'First completed paragraph.\n\nSecond completed paragraph.\n\nThird streaming'}
          streaming
        />,
      ),
    );

    const firstBlockSlotMid = container.querySelector('[data-streaming-block="0"]');
    const firstParagraphMid = firstBlockSlotMid?.querySelector('p');
    const secondBlockSlotMid = container.querySelector('[data-streaming-block="1"]');
    const secondParagraphMid = secondBlockSlotMid?.querySelector('p');

    expect(firstBlockSlotMid).toBe(firstBlockSlotBefore);
    expect(firstParagraphMid).toBe(firstParagraphBefore);
    expect(secondParagraphMid?.textContent).toBe('Second completed paragraph.');
    expect(container.querySelector('.caret')).toBeInTheDocument();

    // Transition streaming: true -> false
    rerender(
      wrap(
        <StreamingMessage
          stableId="msg-1"
          content={'First completed paragraph.\n\nSecond completed paragraph.\n\nThird completed paragraph.'}
          streaming={false}
        />,
      ),
    );

    const firstBlockSlotAfter = container.querySelector('[data-streaming-block="0"]');
    const firstParagraphAfter = firstBlockSlotAfter?.querySelector('p');
    const secondBlockSlotAfter = container.querySelector('[data-streaming-block="1"]');
    const secondParagraphAfter = secondBlockSlotAfter?.querySelector('p');

    expect(firstBlockSlotAfter).toBe(firstBlockSlotBefore);
    expect(firstParagraphAfter).toBe(firstParagraphBefore);
    expect(secondBlockSlotAfter).toBe(secondBlockSlotMid);
    expect(secondParagraphAfter).toBe(secondParagraphMid);
    expect(container.querySelector('.caret')).toBeNull();
  });

  it('keeps an unclosed fenced code block intact in one slot while streaming', () => {
    const { container, rerender } = render(
      wrap(
        <StreamingMessage
          stableId="msg-code"
          content={'Summary line\n\n```ts\nconst x = 1;\n\nconst y = 2;'}
          streaming
        />,
      ),
    );

    const summaryBefore = container.querySelector('[data-streaming-block="0"] p');
    expect(container.querySelectorAll('[data-streaming-block]')).toHaveLength(2);
    expect(container.querySelector('pre code')?.textContent).toContain('const y = 2;');

    rerender(
      wrap(
        <StreamingMessage
          stableId="msg-code"
          content={'Summary line\n\n```ts\nconst x = 1;\n\nconst y = 2;\n```\n\nAll done.'}
          streaming={false}
        />,
      ),
    );

    expect(container.querySelector('[data-streaming-block="0"] p')).toBe(summaryBefore);
    expect(container.querySelectorAll('[data-streaming-block]')).toHaveLength(3);
    expect(container.querySelector('.caret')).toBeNull();
  });
});

describe('Markdown image click-to-load & zero-exfiltration policy', () => {
  const origCreate = URL.createObjectURL;
  const origRevoke = URL.revokeObjectURL;

  afterEach(() => {
    Object.defineProperty(URL, 'createObjectURL', { value: origCreate, configurable: true, writable: true });
    Object.defineProperty(URL, 'revokeObjectURL', { value: origRevoke, configurable: true, writable: true });
    vi.restoreAllMocks();
  });

  it('renders a click-to-load placeholder with zero <img> and zero proxy calls until clicked, then renders blob: URL', async () => {
    const pngBlob = new Blob([new Uint8Array([0x89, 0x50, 0x4e, 0x47])], { type: 'image/png' });
    const postSpy = vi.spyOn(api, 'post').mockResolvedValueOnce({
      data: pngBlob,
      headers: { 'content-type': 'image/png' },
    } as never);
    const createMock = vi.fn().mockReturnValueOnce('blob:https://app.local/stream-img-1');
    const revokeMock = vi.fn();
    Object.defineProperty(URL, 'createObjectURL', { value: createMock, configurable: true, writable: true });
    Object.defineProperty(URL, 'revokeObjectURL', { value: revokeMock, configurable: true, writable: true });

    const { container, unmount } = render(
      wrap(
        <StreamingMessage
          stableId="msg-ext"
          content="![Tracker Pixel](https://evil.tld/track.png)"
          streaming={false}
        />,
      ),
    );

    expect(container.querySelectorAll('img')).toHaveLength(0);
    expect(postSpy).not.toHaveBeenCalled();
    expect(screen.getByText('Tracker Pixel')).toBeInTheDocument();
    expect(screen.getByText('evil.tld')).toBeInTheDocument();

    const openLink = screen.getByRole('link', { name: 'Open image' });
    expect(openLink).toHaveAttribute('href', 'https://evil.tld/track.png');
    expect(openLink).toHaveAttribute('target', '_blank');
    expect(openLink).toHaveAttribute('rel', 'noopener noreferrer nofollow');

    const loadButton = screen.getByRole('button', { name: 'Load inline' });
    fireEvent.click(loadButton);

    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        '/media/external-image',
        { url: 'https://evil.tld/track.png' },
        expect.objectContaining({ responseType: 'blob', signal: expect.any(AbortSignal) }),
      );
    });

    const img = await waitFor(() => {
      const node = container.querySelector('img');
      expect(node).not.toBeNull();
      return node!;
    });
    expect(img).toHaveAttribute('src', 'blob:https://app.local/stream-img-1');
    expect(img.getAttribute('src')).not.toBe('https://evil.tld/track.png');
    expect(img).toHaveAttribute('loading', 'lazy');
    expect(img).toHaveAttribute('referrerpolicy', 'no-referrer');
    expect(createMock).toHaveBeenCalledTimes(1);

    // Fallback note if blob image decode fails
    fireEvent.error(img);
    expect(screen.getByText(/Could not load inline/i)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Open image' })).toHaveAttribute('href', 'https://evil.tld/track.png');
    expect(revokeMock).toHaveBeenCalledWith('blob:https://app.local/stream-img-1');

    unmount();
  });

  it('revokes blob URL on unmount and shows fallback when proxy rejects', async () => {
    const pngBlob = new Blob([new Uint8Array([0x89, 0x50, 0x4e, 0x47])], { type: 'image/png' });
    const postSpy = vi
      .spyOn(api, 'post')
      .mockResolvedValueOnce({ data: pngBlob, headers: { 'content-type': 'image/png' } } as never)
      .mockRejectedValueOnce(new Error('413 Too Large'));
    const createMock = vi.fn().mockReturnValueOnce('blob:https://app.local/unmount-img');
    const revokeMock = vi.fn();
    Object.defineProperty(URL, 'createObjectURL', { value: createMock, configurable: true, writable: true });
    Object.defineProperty(URL, 'revokeObjectURL', { value: revokeMock, configurable: true, writable: true });

    const { container, unmount } = render(
      wrap(
        <StreamingMessage
          stableId="msg-ext-unmount"
          content="![Good](https://cdn.example.com/ok.png)"
          streaming={false}
        />,
      ),
    );
    fireEvent.click(screen.getByRole('button', { name: 'Load inline' }));
    await waitFor(() => {
      expect(container.querySelector('img')).toHaveAttribute('src', 'blob:https://app.local/unmount-img');
    });
    unmount();
    expect(revokeMock).toHaveBeenCalledWith('blob:https://app.local/unmount-img');

    render(
      wrap(
        <StreamingMessage
          stableId="msg-ext-fail"
          content="![Too Big](https://cdn.example.com/huge.png)"
          streaming={false}
        />,
      ),
    );
    fireEvent.click(screen.getByRole('button', { name: 'Load inline' }));
    expect(await screen.findByText(/Could not load inline/i)).toBeInTheDocument();
    expect(postSpy).toHaveBeenCalledTimes(2);
  });

  it('auto-renders safe same-origin paths, blob URIs, and raster data URIs with safe attributes', () => {
    const dataPng = 'data:image/png;base64,iVBORw0KGgo=';
    const blobUrl = 'blob:https://app.local/1234';
    const { container } = render(
      wrap(
        <StreamingMessage
          stableId="msg-safe"
          content={`![Local](/api/v1/files/1) ![Raster](${dataPng}) ![Blob](${blobUrl})`}
          streaming={false}
        />,
      ),
    );

    const imgs = Array.from(container.querySelectorAll('img'));
    expect(imgs).toHaveLength(3);
    expect(imgs[0]).toHaveAttribute('src', '/api/v1/files/1');
    expect(imgs[1]).toHaveAttribute('src', dataPng);
    expect(imgs[2]).toHaveAttribute('src', blobUrl);
    for (const img of imgs) {
      expect(img).toHaveAttribute('loading', 'lazy');
      expect(img).toHaveAttribute('referrerpolicy', 'no-referrer');
    }
  });

  it('never renders <img> or links for unsafe schemes (svg, html, javascript, protocol-relative, oversized data URI)', () => {
    const hugePng = `data:image/png;base64,${'A'.repeat(1_000_001)}`;
    const { container } = render(
      wrap(
        <StreamingMessage
          stableId="msg-unsafe"
          content={[
            '![svg-alt](data:image/svg+xml;base64,PHN2Zz4=)',
            '![html-alt](data:text/html,<script>alert(1)</script>)',
            '![js-alt](javascript:alert(1))',
            '![proto-alt](//evil.tld/x.png)',
            `![huge-alt](${hugePng})`,
          ].join('\n\n')}
          streaming={false}
        />,
      ),
    );

    expect(container.querySelectorAll('img')).toHaveLength(0);
    expect(container.querySelectorAll('a')).toHaveLength(0);
    expect(container.querySelectorAll('button')).toHaveLength(0);
    expect(screen.getByText('svg-alt')).toBeInTheDocument();
    expect(screen.getByText('html-alt')).toBeInTheDocument();
    expect(screen.getByText('js-alt')).toBeInTheDocument();
    expect(screen.getByText('proto-alt')).toBeInTheDocument();
    expect(screen.getByText('huge-alt')).toBeInTheDocument();
  });
});

describe('ChatMessageRow InfoCard streaming continuity', () => {
  it('renders streamed InfoCard in place during running show_card and keeps the card mounted on completion', () => {
    const runningPending: ChatMessage = {
      id: 'tool-row-1',
      role: 'tool',
      content: '',
      tools: [{ id: 'tc-card-1', name: 'show_card', status: 'running' }],
    };

    const { container, rerender } = render(
      wrap(<ChatMessageRow message={runningPending} isLast streaming />),
    );
    expect(container.querySelector('.animate-pulse')).not.toBeNull();

    const streamedCard = {
      id: 'card-live-1',
      title: 'Live Metrics',
      blocks: [{ type: 'fields' as const, items: [{ label: 'Latency', value: '12ms' }] }],
    };
    const runningWithDelta: ChatMessage = {
      id: 'tool-row-1',
      role: 'tool',
      content: '',
      tools: [{ id: 'tc-card-1', name: 'show_card', status: 'running', card: streamedCard }],
    };

    rerender(wrap(<ChatMessageRow message={runningWithDelta} isLast streaming />));
    const cardHeadingWhileRunning = screen.getByText('Live Metrics');
    expect(cardHeadingWhileRunning).toBeInTheDocument();

    const completed: ChatMessage = {
      id: 'tool-row-1',
      role: 'tool',
      content: '',
      tools: [{ id: 'tc-card-1', name: 'show_card', status: 'done', card: streamedCard }],
    };

    rerender(wrap(<ChatMessageRow message={completed} isLast streaming={false} />));
    const cardHeadingAfterDone = screen.getByText('Live Metrics');
    expect(cardHeadingAfterDone).toBe(cardHeadingWhileRunning);
  });

  it('keeps InfoCard mounted across streaming-to-final card.id change via tool.id key and recognizes MCP show_card names (FE-2, FE-4)', () => {
    const mcpPending: ChatMessage = {
      id: 'tool-row-mcp',
      role: 'tool',
      content: '',
      tools: [{ id: 'tc-mcp-1', name: 'cognitrix__show_card', status: 'running' }],
    };
    const { container, rerender } = render(
      wrap(<ChatMessageRow message={mcpPending} isLast streaming />),
    );
    expect(container.querySelector('.animate-pulse')).not.toBeNull();

    const streamedCard = {
      id: 'draft-id',
      title: 'Draft Card',
      blocks: [{ type: 'text' as const, text: 'Streaming...' }],
    };
    rerender(
      wrap(
        <ChatMessageRow
          message={{
            id: 'tool-row-mcp',
            role: 'tool',
            content: '',
            tools: [{ id: 'tc-mcp-1', name: 'cognitrix__show_card', status: 'running', card: streamedCard }],
          }}
          isLast
          streaming
        />,
      ),
    );
    const cardRootBefore = container.querySelector('[data-testid="info-card"]');
    expect(cardRootBefore).not.toBeNull();

    const finalCard = {
      id: 'final-server-id',
      title: 'Final Card',
      blocks: [{ type: 'text' as const, text: 'Done.' }],
    };
    rerender(
      wrap(
        <ChatMessageRow
          message={{
            id: 'tool-row-mcp',
            role: 'tool',
            content: '',
            tools: [{ id: 'tc-mcp-1', name: 'cognitrix__show_card', status: 'done', card: finalCard }],
          }}
          isLast
          streaming={false}
        />,
      ),
    );
    const cardRootAfter = container.querySelector('[data-testid="info-card"]');
    expect(cardRootAfter).toBe(cardRootBefore);
    expect(screen.getByText('Final Card')).toBeInTheDocument();
  });
});

describe('Phase 2 cognitrix-ui segment partitioning & live VdomHost continuity', () => {
  const pools: QuickJsWorkerPool[] = [];

  afterEach(() => {
    while (pools.length > 0) {
      pools.pop()?.dispose();
    }
    resetUiBlockRegistryForTest();
    clearCardStateStoreForTests();
    vi.restoreAllMocks();
  });

  it('partitions top-level cognitrix-ui fences (including unclosed & duplicate IDs) without colliding with normal fences', () => {
    const doc = [
      'Intro text.',
      '',
      '```md',
      '```cognitrix-ui id="example-only"',
      '```',
      '',
      '```cognitrix-ui id="widget" title="Budget"',
      'export default function App() {',
      '  return <Metric label="Runway" value="18m" />;',
      '',
      'Outro pending',
    ].join('\n');

    expect(partitionStreamingSegments(doc)).toEqual([
      { kind: 'markdown', content: 'Intro text.' },
      { kind: 'markdown', content: '```md\n```cognitrix-ui id="example-only"\n```' },
      {
        kind: 'ui',
        blockId: 'widget',
        title: 'Budget',
        fenceBody: "export default function App() {\n  return <Metric label=\"Runway\" value=\"18m\" />;\n\nOutro pending",
        closed: false,
      },
    ]);

    const multi = [
      '```cognitrix-ui id="dup"',
      '<Metric label="A" value="1" />',
      '```',
      '```cognitrix-ui id="dup"',
      '<Metric label="B" value="2" />',
      '```',
    ].join('\n');
    const multiSegs = partitionStreamingSegments(multi);
    expect(multiSegs).toHaveLength(2);
    expect(multiSegs[0]).toMatchObject({ kind: 'ui', blockId: 'dup', closed: true });
    expect(multiSegs[1]).toMatchObject({ kind: 'ui', blockId: 'dup-2', closed: true });
  });

  it('keeps VdomHost mounted and preserves QuickJS state across streaming: true -> false', async () => {
    const pool = new QuickJsWorkerPool({ workerFactory: () => createRealQuickJsTestWorker() });
    pools.push(pool);
    setSharedQuickJsWorkerPoolForTest(pool);

    const v1 = `
      export default function CounterCard() {
        const [rate, setRate] = useState(10);
        return (
          <Stack gap="md">
            <Metric label="Monthly Rate" value={rate} unit="%" />
            <Slider label="Rate" min={0} max={100} value={rate} onChange={setRate} />
          </Stack>
        );
      }
    `;

    const uiBlocksStreaming: Record<string, UiBlockState> = {
      budget: {
        blockId: 'budget',
        title: 'Budget Planner',
        source: v1,
        rev: 1,
        complete: false,
        hydrations: {},
      },
    };

    const { rerender } = render(
      wrap(
        <StreamingMessage
          stableId="msg-ui-1"
          sessionId="sess-stream"
          content={'Intro\n\n```cognitrix-ui id="budget" title="Budget Planner"\n' + v1}
          streaming
          uiBlocks={uiBlocksStreaming}
        />,
      ),
    );

    await waitFor(() => {
      expect(screen.getByText('Monthly Rate')).toBeInTheDocument();
      expect(screen.getAllByText('10').length).toBeGreaterThanOrEqual(1);
    });

    const hostBefore = screen.getByTestId('vdom-host');
    const slider = screen.getByRole('slider', { name: /Rate/i });
    fireEvent.change(slider, { target: { value: '42' } });
    await waitFor(() => {
      expect(screen.getAllByText('42').length).toBeGreaterThanOrEqual(1);
    });

    const uiBlocksComplete: Record<string, UiBlockState> = {
      budget: {
        ...uiBlocksStreaming.budget,
        rev: 2,
        complete: true,
      },
    };

    rerender(
      wrap(
        <StreamingMessage
          stableId="msg-ui-1"
          sessionId="sess-stream"
          content={'Intro\n\n```cognitrix-ui id="budget" title="Budget Planner"\n' + v1 + '\n```\n\nAll set.'}
          streaming={false}
          uiBlocks={uiBlocksComplete}
        />,
      ),
    );

    expect(screen.getByTestId('vdom-host')).toBe(hostBefore);
    expect(screen.getByText('All set.')).toBeInTheDocument();
    expect(screen.getAllByText('42').length).toBeGreaterThanOrEqual(1);
  });

  it('renders directly from fence body without server uiBlocks metadata and renders explicit fallback cleanly', async () => {
    const pool = new QuickJsWorkerPool({ workerFactory: () => createRealQuickJsTestWorker() });
    pools.push(pool);
    setSharedQuickJsWorkerPoolForTest(pool);

    const directContent = [
      '```cognitrix-ui id="legacy-block" title="Legacy Reload"',
      'export default function App() { return <Metric label="Users" value="900" />; }',
      '```',
      '',
      '```cognitrix-ui id="fallback-block" title="Blocked"',
      'bad jsx',
      '```',
    ].join('\n');

    const uiBlocks: Record<string, UiBlockState> = {
      'fallback-block': {
        blockId: 'fallback-block',
        title: 'Blocked',
        source: '',
        rev: 1,
        complete: true,
        fallbackReason: 'Rejected by validator',
        fallbackMarkdown: '### Blocked\n\n- **Safe**: Yes',
        hydrations: {},
      },
    };

    render(
      wrap(
        <StreamingMessage
          stableId="msg-ui-fallback"
          sessionId="sess-fb"
          content={directContent}
          streaming={false}
          uiBlocks={uiBlocks}
        />,
      ),
    );

    await waitFor(() => {
      expect(screen.getByText('Users')).toBeInTheDocument();
      expect(screen.getByText('900')).toBeInTheDocument();
    });
    expect(screen.getByTestId('vdom-host-fallback')).toBeInTheDocument();
    expect(screen.getByText('Safe')).toBeInTheDocument();
  });
});

describe('Phase 2 server block matching & turn-scoped state (M1, H2)', () => {
  const pools: QuickJsWorkerPool[] = [];

  afterEach(() => {
    while (pools.length > 0) {
      pools.pop()?.dispose();
    }
    resetUiBlockRegistryForTest();
    clearCardStateStoreForTests();
    vi.restoreAllMocks();
  });

  function recordingPool(requests: string[]): QuickJsWorkerPool {
    const pool = new QuickJsWorkerPool({
      workerFactory: () => {
        const inner = createRealQuickJsTestWorker();
        const worker: WorkerLike = {
          onmessage: null,
          onerror: null,
          postMessage(req: WorkerRequest) {
            requests.push(JSON.stringify(req));
            inner.postMessage(req);
          },
          terminate() {
            inner.terminate();
          },
        };
        inner.onmessage = (ev) => worker.onmessage?.(ev);
        inner.onerror = (ev) => worker.onerror?.(ev);
        return worker;
      },
    });
    pools.push(pool);
    setSharedQuickJsWorkerPoolForTest(pool);
    return pool;
  }

  it('matches a second tool round fence (ui-block-1 locally) to the server ui-block-2 and renders one widget', async () => {
    recordingPool([]);
    const source = 'export default function App() { return <Metric label="Round Two" value="7" />; }';
    const content = ['Round two result:', '', '```cognitrix-ui', source, '```'].join('\n');
    const uiBlocks: Record<string, UiBlockState> = {
      'ui-block-2': {
        blockId: 'ui-block-2',
        source,
        rev: 1,
        complete: true,
        hydrations: {},
        turnId: 'tround',
      },
    };

    const { container } = render(
      wrap(
        <StreamingMessage
          stableId="msg-round-2"
          sessionId="sess-rounds"
          content={content}
          streaming={false}
          uiBlocks={uiBlocks}
        />,
      ),
    );

    await waitFor(() => {
      expect(screen.getByText('Round Two')).toBeInTheDocument();
    });
    expect(screen.getAllByTestId('vdom-host')).toHaveLength(1);
    const slots = container.querySelectorAll('[data-streaming-ui-block]');
    expect(slots).toHaveLength(1);
    expect(slots[0]).toHaveAttribute('data-streaming-ui-block', 'ui-block-2');
    expect(screen.getAllByText('Round Two')).toHaveLength(1);
  });

  it('never executes the raw fence body of a block the server rejected under a different id', async () => {
    const requests: string[] = [];
    recordingPool(requests);
    const content = [
      '```cognitrix-ui',
      'export default function App() { return <Metric label="RawSecretLabel" value="1" />; }',
      '```',
    ].join('\n');
    const uiBlocks: Record<string, UiBlockState> = {
      'ui-block-2': {
        blockId: 'ui-block-2',
        source: '',
        rev: 1,
        complete: true,
        fallbackReason: 'Rejected by validator',
        fallbackMarkdown: '### Rejected\n\n- **Safe**: Yes',
        hydrations: {},
      },
    };

    const { container } = render(
      wrap(
        <StreamingMessage
          stableId="msg-rejected"
          sessionId="sess-rejected"
          content={content}
          streaming={false}
          uiBlocks={uiBlocks}
        />,
      ),
    );

    expect(await screen.findByTestId('vdom-host-fallback')).toBeInTheDocument();
    expect(screen.getByText('Safe')).toBeInTheDocument();
    expect(container.querySelectorAll('[data-streaming-ui-block]')).toHaveLength(1);
    // Give any (wrongly) scheduled mount a chance to run.
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.queryByText('RawSecretLabel')).not.toBeInTheDocument();
    expect(requests.some((r) => r.includes('RawSecretLabel'))).toBe(false);

    // A rejected block with an empty source and no reason is still never run.
    cleanup();
    render(
      wrap(
        <StreamingMessage
          stableId="msg-rejected-empty"
          sessionId="sess-rejected"
          content={content}
          streaming={false}
          uiBlocks={{
            'ui-block-3': { blockId: 'ui-block-3', source: '', rev: 1, complete: true, hydrations: {} },
          }}
        />,
      ),
    );
    expect(await screen.findByTestId('vdom-host-fallback')).toBeInTheDocument();
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.queryByText('RawSecretLabel')).not.toBeInTheDocument();
    expect(requests.some((r) => r.includes('RawSecretLabel'))).toBe(false);
  });

  it('keeps live state isolated between two turns that both emit ui-block-1', async () => {
    recordingPool([]);
    const source = `
      export default function Counter() {
        const [rate, setRate] = useState(10);
        return (
          <Stack gap="md">
            <Metric label="Rate" value={rate} />
            <Slider label="Rate" min={0} max={100} value={rate} onChange={setRate} />
          </Stack>
        );
      }
    `;
    const content = '```cognitrix-ui\n' + source + '\n```';
    const blockFor = (turnId: string): Record<string, UiBlockState> => ({
      'ui-block-1': { blockId: 'ui-block-1', source, rev: 1, complete: true, hydrations: {}, turnId },
    });

    render(
      wrap(
        <>
          <StreamingMessage
            stableId="msg-turn-a"
            sessionId="sess-turns"
            content={content}
            streaming={false}
            uiBlocks={blockFor('tturna')}
          />
          <StreamingMessage
            stableId="msg-turn-b"
            sessionId="sess-turns"
            content={content}
            streaming={false}
            uiBlocks={blockFor('tturnb')}
          />
        </>,
      ),
    );

    await waitFor(() => {
      expect(screen.getAllByRole('slider', { name: /Rate/i })).toHaveLength(2);
    });
    const [sliderA, sliderB] = screen.getAllByRole('slider', { name: /Rate/i });
    fireEvent.change(sliderA, { target: { value: '42' } });

    await waitFor(() => {
      expect(getUiBlock('sess-turns', 'ui-block-1', 'tturna')?.stateSnapshot).toEqual({ 'root#0': 42 });
    });
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(sliderB).toHaveValue('10');
    expect(getUiBlock('sess-turns', 'ui-block-1', 'tturnb')?.stateSnapshot).toEqual({ 'root#0': 10 });
    expect(getCardOverrides('sess-turns', uiBlockCardStateId('ui-block-1', 'tturna'))).toEqual({ 'root#0': 42 });
    expect(getCardOverrides('sess-turns', uiBlockCardStateId('ui-block-1', 'tturnb'))['root#0']).not.toBe(42);
  });

  it('pairs multiple unnamed round-2 fences positionally with server blocks ui-block-2 and ui-block-3 without reversing order', async () => {
    recordingPool([]);
    const firstSource = 'export default () => <Metric label="First Widget" value="111" />;';
    const secondSource = 'export default () => <Metric label="Second Widget" value="222" />;';
    // Second tool round has two unnamed fences -> local allocator numbers them ui-block-1 & ui-block-2,
    // while the server assigned ui-block-2 & ui-block-3.
    const content = [
      '```cognitrix-ui',
      firstSource,
      '```',
      '```cognitrix-ui',
      secondSource,
      '```',
    ].join('\n');

    const { container } = render(
      wrap(
        <StreamingMessage
          stableId="msg-round2-multi"
          sessionId="sess-round2"
          content={content}
          streaming={false}
          uiBlocks={{
            'ui-block-2': { blockId: 'ui-block-2', source: firstSource, rev: 1, complete: true, hydrations: {} },
            'ui-block-3': { blockId: 'ui-block-3', source: secondSource, rev: 1, complete: true, hydrations: {} },
          }}
        />,
      ),
    );

    await waitFor(() => {
      expect(screen.getByText('First Widget')).toBeInTheDocument();
      expect(screen.getByText('Second Widget')).toBeInTheDocument();
    });
    const hostNodes = Array.from(container.querySelectorAll('[data-streaming-ui-block]'));
    expect(hostNodes.map((n) => n.getAttribute('data-streaming-ui-block'))).toEqual(['ui-block-2', 'ui-block-3']);
    expect(hostNodes[0].textContent).toContain('First Widget');
    expect(hostNodes[1].textContent).toContain('Second Widget');
  });

  it('preserves ordering for repeated explicit fence IDs in a later tool round without reversing server blocks', async () => {
    recordingPool([]);
    const firstSource = 'export default () => <Metric label="Metrics First" value="101" />;';
    const secondSource = 'export default () => <Metric label="Metrics Second" value="202" />;';
    // Round 1 used id="metrics"; Round 2 emits two fences with id="metrics".
    // Local parser allocates `metrics` and `metrics-2`, while server allocated `metrics-2` and `metrics-3`.
    const content = [
      '```cognitrix-ui id="metrics"',
      firstSource,
      '```',
      '```cognitrix-ui id="metrics"',
      secondSource,
      '```',
    ].join('\n');

    const { container } = render(
      wrap(
        <StreamingMessage
          stableId="msg-round2-repeated-explicit"
          sessionId="sess-round2-explicit"
          content={content}
          streaming={false}
          uiBlocks={{
            'metrics-2': { blockId: 'metrics-2', source: firstSource, rev: 1, complete: true, hydrations: {} },
            'metrics-3': { blockId: 'metrics-3', source: secondSource, rev: 1, complete: true, hydrations: {} },
          }}
        />,
      ),
    );

    await waitFor(() => {
      expect(screen.getByText('Metrics First')).toBeInTheDocument();
      expect(screen.getByText('Metrics Second')).toBeInTheDocument();
    });
    const hostNodes = Array.from(container.querySelectorAll('[data-streaming-ui-block]'));
    expect(hostNodes.map((n) => n.getAttribute('data-streaming-ui-block'))).toEqual(['metrics-2', 'metrics-3']);
    expect(hostNodes[0].textContent).toContain('Metrics First');
    expect(hostNodes[1].textContent).toContain('Metrics Second');
  });

  it('waits for server completion before finalizing server source when raw closing fence arrives first', async () => {
    recordingPool([]);
    const partialSource = 'export default function App() { return <Metric label="Deferred" value={total} />; }';
    const finalSource = 'export default function App() { const total = 42; return <Metric label="Deferred" value={total} />; }';
    const closedContent = '```cognitrix-ui id="calc"\n' + finalSource + '\n```';

    const { rerender } = render(
      wrap(
        <StreamingMessage
          stableId="msg-server-complete"
          sessionId="sess-server-complete"
          content={closedContent}
          streaming={true}
          uiBlocks={{
            calc: {
              blockId: 'calc',
              source: partialSource,
              rev: 1,
              complete: false,
              hydrations: {},
            },
          }}
        />,
      ),
    );

    // Intermediate server patch has a ReferenceError (total not yet declared),
    // and raw closing fence already arrived while streaming=true: must NOT fault permanently.
    await new Promise((resolve) => setTimeout(resolve, 60));
    expect(screen.queryByTestId('vdom-host-fallback')).not.toBeInTheDocument();

    // Final valid server patch arrives with complete: true -> renders cleanly.
    rerender(
      wrap(
        <StreamingMessage
          stableId="msg-server-complete"
          sessionId="sess-server-complete"
          content={closedContent}
          streaming={true}
          uiBlocks={{
            calc: {
              blockId: 'calc',
              source: finalSource,
              rev: 2,
              complete: true,
              hydrations: {},
            },
          }}
        />,
      ),
    );

    await waitFor(() => {
      expect(screen.getByText('Deferred')).toBeInTheDocument();
      expect(screen.getByText('42')).toBeInTheDocument();
    });
    expect(screen.queryByTestId('vdom-host-fallback')).not.toBeInTheDocument();
  });
});
