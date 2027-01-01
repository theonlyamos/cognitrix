import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '@/lib/api';
import {
  clearCardStateStoreForTests,
  getCardOverrides,
  hydrateSessionCardStates,
} from '@/lib/cardStateStore';
import { QuickJsWorkerPool, type WorkerLike } from '@/lib/quickjsWorkerPool';
import {
  getSharedQuickJsWorkerPool,
  getUiBlock,
  registerUiBlock,
  renderUiBlockToMarkdown,
  resetUiBlockRegistryForTest,
  saveUiBlockAsArtifact,
  setSharedQuickJsWorkerPoolForTest,
  subscribeUiBlockState,
  uiBlockCardStateId,
  uiBlockKey,
  useUiBlock,
} from '@/lib/uiBlockRegistry';
import type { HydrationPayload, WorkerRequest } from '@/lib/vdomProtocol';
import { QuickJsSandboxEngine } from '@/workers/quickjsSandboxEngine';
import { GestureGate } from './gestureGate';
import { VdomHost } from './VdomHost';

const TINY_PNG =
  'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=';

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

function createRealQuickJsTestWorker(options?: {
  shouldHang?: (req: WorkerRequest) => boolean;
  onRequest?: (req: WorkerRequest) => void;
  deferResponse?: (req: WorkerRequest, deliver: () => void) => boolean;
}): WorkerLike {
  const engine = new QuickJsSandboxEngine({ wasmModule: getTestWasmModule() });
  let terminated = false;
  let queue: Promise<void> = Promise.resolve();

  const worker: WorkerLike = {
    onmessage: null,
    onerror: null,
    postMessage(req: WorkerRequest) {
      options?.onRequest?.(req);
      if (terminated) return;
      if (options?.shouldHang?.(req)) {
        return;
      }
      queue = queue.then(async () => {
        if (terminated) return;
        const res = await engine.handleRequest(req);
        if (terminated) return;
        const deliver = () => {
          if (!terminated) {
            worker.onmessage?.({ data: res });
          }
        };
        if (options?.deferResponse?.(req, deliver)) {
          return;
        }
        deliver();
      });
    },
    terminate() {
      terminated = true;
      engine.dispose();
    },
  };

  return worker;
}

const poolsToDispose: QuickJsWorkerPool[] = [];
function makePool(options?: ConstructorParameters<typeof QuickJsWorkerPool>[0]): QuickJsWorkerPool {
  const pool = new QuickJsWorkerPool(options);
  poolsToDispose.push(pool);
  return pool;
}

beforeEach(() => {
  resetUiBlockRegistryForTest();
  clearCardStateStoreForTests();
  localStorage.clear();
  vi.spyOn(api, 'patch').mockResolvedValue({ data: {} } as never);
});

afterEach(() => {
  cleanup();
  while (poolsToDispose.length > 0) {
    poolsToDispose.pop()?.dispose();
  }
  resetUiBlockRegistryForTest();
  clearCardStateStoreForTests();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe('uiBlockRegistry', () => {
  it('stores blocks by sessionId:blockId, mirrors stateSnapshot into cardStateStore, and saves clean Markdown artifacts', async () => {
    expect(uiBlockKey(undefined, 'blk-1')).toBe('local:blk-1');
    expect(uiBlockKey('sess-42', 'blk-1')).toBe('sess-42:blk-1');

    const { result } = renderHook(() => useUiBlock('sess-42', 'blk-1'));
    expect(result.current).toBeUndefined();

    act(() => {
      registerUiBlock({
        blockId: 'blk-1',
        sessionId: 'sess-42',
        title: 'Runway Model',
        source: 'export default function App() { return <Metric label="Runway" value="18 mo" />; }',
        rev: 1,
        complete: true,
        stateSnapshot: { 'root#0': 18 },
        lastVNode: {
          kind: 'element',
          tag: 'Stack',
          props: {},
          children: [
            {
              kind: 'element',
              tag: 'Metric',
              props: { label: 'Runway', value: '18 mo', change: '+2 mo' },
              children: [],
            },
          ],
        },
      });
    });

    expect(result.current?.title).toBe('Runway Model');
    expect(getUiBlock('sess-42', 'blk-1')?.stateSnapshot).toEqual({ 'root#0': 18 });
    expect(getCardOverrides('sess-42', uiBlockCardStateId('blk-1'))).toEqual({ 'root#0': 18 });

    const record = getUiBlock('sess-42', 'blk-1')!;
    const md = renderUiBlockToMarkdown(record, { 'root#0': 24 });
    expect(md).toContain('# Runway Model');
    expect(md).toContain('- **Runway:** 18 mo (+2 mo)');
    expect(md).toContain('## Current State');
    expect(md).toContain('| root#0 | 24 |');

    const postSpy = vi.spyOn(api, 'post').mockResolvedValueOnce({
      data: { id: 'art-77', title: 'Runway Model' },
    } as never);

    const saved = await saveUiBlockAsArtifact(record, { 'root#0': 24 });
    expect(postSpy).toHaveBeenCalledWith('/artifact-pages', {
      title: 'Runway Model',
      format: 'markdown',
      content: expect.stringContaining('# Runway Model'),
    });
    expect(saved).toEqual({ id: 'art-77', title: 'Runway Model' });
  });

  it('matches live PrimitiveRenderer hydration ID lookup and precedence for ArtifactImage and FilePreview snapshots', () => {
    act(() => {
      registerUiBlock({
        blockId: 'blk-media',
        sessionId: 'sess-media',
        title: 'Media Snapshot',
        source: 'export default function App() { return <Stack />; }',
        rev: 1,
        complete: true,
        hydrations: {
          'img-by-id': {
            nodeId: 'img-by-id',
            status: 'ready',
            data: { url: 'https://example.com/by-id.png', alt: 'By ID' },
          },
          'file-by-id': {
            nodeId: 'file-by-id',
            status: 'ready',
            data: { filename: 'summary.pdf', url: 'https://example.com/summary.pdf' },
          },
          'art-pref': {
            nodeId: 'art-pref',
            status: 'ready',
            data: { url: 'https://example.com/art-pref.png', alt: 'Artifact Preferred' },
          },
          'node-loser': {
            nodeId: 'node-loser',
            status: 'ready',
            data: { url: 'https://example.com/node-loser.png', alt: 'Node Loser' },
          },
          'file-pref': {
            nodeId: 'file-pref',
            status: 'ready',
            data: { filename: 'preferred.csv', url: 'https://example.com/preferred.csv' },
          },
          'art-loser': {
            nodeId: 'art-loser',
            status: 'ready',
            data: { filename: 'loser.csv', url: 'https://example.com/loser.csv' },
          },
        },
        lastVNode: {
          kind: 'element',
          tag: 'Stack',
          props: {},
          children: [
            {
              kind: 'element',
              tag: 'ArtifactImage',
              props: { id: 'img-by-id' },
              children: [],
            },
            {
              kind: 'element',
              tag: 'FilePreview',
              props: { id: 'file-by-id' },
              children: [],
            },
            {
              kind: 'element',
              tag: 'ArtifactImage',
              props: { artifactId: 'art-pref', nodeId: 'node-loser', id: 'img-by-id' },
              children: [],
            },
            {
              kind: 'element',
              tag: 'FilePreview',
              props: { fileId: 'file-pref', artifactId: 'art-loser', nodeId: 'node-loser', id: 'file-by-id' },
              children: [],
            },
          ],
        },
      });
    });

    const record = getUiBlock('sess-media', 'blk-media')!;
    const md = renderUiBlockToMarkdown(record);
    expect(md).toContain('![By ID](https://example.com/by-id.png)');
    expect(md).toContain('- [summary.pdf](https://example.com/summary.pdf)');
    expect(md).toContain('![Artifact Preferred](https://example.com/art-pref.png)');
    expect(md).toContain('- [preferred.csv](https://example.com/preferred.csv)');
    expect(md).not.toContain('Node Loser');
    expect(md).not.toContain('loser.csv');
    expect(md).not.toContain('- **File:** File');
  });

  it('renderUiBlockToMarkdown unwraps hydrated Chart tool-result envelopes matching PrimitiveRenderer', () => {
    act(() => {
      registerUiBlock({
        blockId: 'blk-chart-hyd',
        sessionId: 'sess-chart-hyd',
        title: 'Hydrated Charts',
        source: 'export default function App() { return null; }',
        rev: 1,
        complete: true,
        hydrations: {
          call_sales: {
            nodeId: 'call_sales',
            status: 'ready',
            data: {
              tool_call_id: 'call_sales',
              summary: 'Monthly sales',
              data: {
                title: 'Backend Title',
                unit: 'USD',
                labels: ['Jan', 'Feb'],
                series: [{ name: 'Sales', values: [120, 180] }],
              },
            },
          },
          call_nested: {
            nodeId: 'call_nested',
            status: 'ready',
            data: {
              tool_call_id: 'call_nested',
              data: {
                title: 'Outer Title',
                chart: {
                  title: 'Nested ARR',
                  unit: 'k',
                  labels: ['Q1', 'Q2'],
                  series: [{ name: 'ARR', values: ['10', '20'] }],
                },
              },
            },
          },
        },
        lastVNode: {
          kind: 'element',
          tag: 'Stack',
          props: {},
          children: [
            {
              kind: 'element',
              tag: 'Chart',
              props: { source: 'call_sales', title: 'Monthly Revenue', labels: [], series: [] },
              children: [],
            },
            {
              kind: 'element',
              tag: 'Chart',
              props: { source: 'call_nested', title: '   ' },
              children: [],
            },
            {
              kind: 'element',
              tag: 'Chart',
              props: {
                source: 'call_sales',
                title: 'Inline Wins',
                labels: ['Mar'],
                series: [{ name: 'Inline', values: [99] }],
              },
              children: [],
            },
          ],
        },
      });
    });

    const record = getUiBlock('sess-chart-hyd', 'blk-chart-hyd')!;
    const md = renderUiBlockToMarkdown(record);
    expect(md).toContain('## Monthly Revenue · USD');
    expect(md).toContain('| Label | Sales |');
    expect(md).toContain('| Jan | 120 |');
    expect(md).toContain('| Feb | 180 |');
    expect(md).toContain('## Nested ARR · k');
    expect(md).toContain('| Q1 | 10 |');
    expect(md).toContain('| Q2 | 20 |');
    expect(md).toContain('## Inline Wins');
    expect(md).toContain('| Mar | 99 |');
  });

  it('renderUiBlockToMarkdown preserves VNode and VNode-array tabs[].content', () => {
    act(() => {
      registerUiBlock({
        blockId: 'blk-tabs-vnode',
        sessionId: 'sess-tabs-vnode',
        title: 'Tab Snapshot',
        source: 'export default function App() { return null; }',
        rev: 1,
        complete: true,
        lastVNode: {
          kind: 'element',
          tag: 'Tabs',
          props: {
            tabs: [
              {
                id: 'details',
                label: 'Details',
                content: {
                  kind: 'element',
                  tag: 'Metric',
                  props: { label: 'Revenue', value: '4500', unit: 'USD' },
                  children: [],
                },
              },
              {
                id: 'breakdown',
                label: 'Breakdown',
                content: [
                  {
                    kind: 'element',
                    tag: 'Metric',
                    props: { label: 'MRR', value: '1200' },
                    children: [],
                  },
                  {
                    kind: 'element',
                    tag: 'Callout',
                    props: { title: 'Note', text: 'Healthy growth' },
                    children: [],
                  },
                ],
              },
              {
                id: 'notes',
                label: 'Notes',
                content: 'Plain string tab body',
              },
            ],
          },
          children: [],
        },
      });
    });

    const record = getUiBlock('sess-tabs-vnode', 'blk-tabs-vnode')!;
    const md = renderUiBlockToMarkdown(record);
    expect(md).toContain('## Details');
    expect(md).toContain('- **Revenue:** 4500 USD');
    expect(md).toContain('## Breakdown');
    expect(md).toContain('- **MRR:** 1200');
    expect(md).toContain('Healthy growth');
    expect(md).toContain('## Notes');
    expect(md).toContain('Plain string tab body');
  });

  it('provides a lazy shared QuickJsWorkerPool singleton with test override & reset', () => {
    const customPool = makePool({ workerFactory: () => createRealQuickJsTestWorker() });
    setSharedQuickJsWorkerPoolForTest(customPool);
    expect(getSharedQuickJsWorkerPool()).toBe(customPool);

    resetUiBlockRegistryForTest();
    const freshPool = getSharedQuickJsWorkerPool();
    expect(freshPool).not.toBe(customPool);
    expect(freshPool.getActiveWorkerCount()).toBe(0);
  });
});

describe('VdomHost (live QuickJS-WASM + PrimitiveRenderer)', () => {
  it('mounts with real QuickJS-WASM, applies Style C inline chrome, and preserves live Slider state across streaming updateCode', async () => {
    const requests: WorkerRequest['type'][] = [];
    const pool = makePool({
      workerFactory: () =>
        createRealQuickJsTestWorker({
          onRequest: (req) => requests.push(req.type),
        }),
    });

    const v1 = `
      export default function RateCard() {
        const [rate, setRate] = useState(10);
        return (
          <Stack gap="md">
            <Metric label="Monthly Rate" value={rate} unit="%" />
            <Slider label="Rate" min={0} max={100} value={rate} onChange={setRate} />
          </Stack>
        );
      }
    `;

    const onOpenStage = vi.fn();
    const { rerender } = render(
      <VdomHost
        sessionId="sess-1"
        blockId="block-stream"
        title="Growth Rate"
        source={v1}
        rev={1}
        complete={false}
        layoutMode="inline"
        onOpenStage={onOpenStage}
        pool={pool}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText('Monthly Rate')).toBeInTheDocument();
      expect(screen.getAllByText('10').length).toBeGreaterThanOrEqual(1);
    });

    const hostEl = screen.getByTestId('vdom-host');
    expect(hostEl).toHaveAttribute('data-layout-mode', 'inline');
    expect(hostEl.className).toContain('border-l-[3px]');
    expect(hostEl.className).toContain('border-accent');
    expect(hostEl.className).toContain('pl-4');
    expect(hostEl.className).toContain('cui-container');
    expect(hostEl.style.contain).toBe('layout style paint');
    expect(hostEl.style.isolation).toBe('isolate');
    expect(hostEl.style.overflow).toBe('hidden');
    expect(hostEl.style.containerType).toBe('inline-size');

    // Dock-to-Stage header action works
    fireEvent.click(screen.getByRole('button', { name: 'Expand in Stage' }));
    expect(onOpenStage).toHaveBeenCalledWith('block-stream', 'Growth Rate');

    // User adjusts slider to 42 -> QuickJS receives scalar 42 via onChange={setRate}
    const slider = screen.getByRole('slider', { name: /Rate/i });
    fireEvent.change(slider, { target: { value: '42' } });

    await waitFor(() => {
      expect(screen.getAllByText('42').length).toBeGreaterThanOrEqual(1);
    });
    expect(getUiBlock('sess-1', 'block-stream')?.stateSnapshot).toEqual({ 'root#0': 42 });
    expect(getCardOverrides('sess-1', uiBlockCardStateId('block-stream'))).toEqual({ 'root#0': 42 });

    // Mid-stream invalid syntax keeps previous committed tree mounted (zero flicker/unmount)
    rerender(
      <VdomHost
        sessionId="sess-1"
        blockId="block-stream"
        title="Growth Rate"
        source={'export default function RateCard() { const x = (1 + '}
        rev={2}
        complete={false}
        layoutMode="inline"
        onOpenStage={onOpenStage}
        pool={pool}
      />,
    );

    await waitFor(() => {
      expect(requests).toContain('update_code');
    });
    expect(screen.queryByTestId('vdom-host-fault')).not.toBeInTheDocument();
    expect(screen.getAllByText('42').length).toBeGreaterThanOrEqual(1);

    // Streaming completes with valid v3 adding a derived Metric -> rate=42 is preserved!
    const v3 = `
      export default function RateCard() {
        const [rate, setRate] = useState(10);
        return (
          <Stack gap="md">
            <Metric label="Monthly Rate" value={rate} unit="%" />
            <Metric label="Annualized" value={rate * 12} />
            <Slider label="Rate" min={0} max={100} value={rate} onChange={setRate} />
          </Stack>
        );
      }
    `;
    rerender(
      <VdomHost
        sessionId="sess-1"
        blockId="block-stream"
        title="Growth Rate"
        source={v3}
        rev={3}
        complete={true}
        layoutMode="inline"
        onOpenStage={onOpenStage}
        pool={pool}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText('Annualized')).toBeInTheDocument();
      expect(screen.getByText('504')).toBeInTheDocument();
    });
    expect(screen.getAllByText('42').length).toBeGreaterThanOrEqual(1);

    // Pop-out Stage instance inherits live user state (42) and omits inline border/dock button
    render(
      <VdomHost
        sessionId="sess-1"
        blockId="block-stream"
        title="Growth Rate"
        source={v3}
        rev={3}
        complete={true}
        layoutMode="stage"
        onOpenStage={onOpenStage}
        pool={pool}
      />,
    );

    const hosts = screen.getAllByTestId('vdom-host');
    const stageHost = hosts[1];
    expect(stageHost).toHaveAttribute('data-layout-mode', 'stage');
    expect(stageHost.className).toContain('max-w-none');
    expect(stageHost.className).not.toContain('border-l-[3px]');
    await waitFor(() => {
      expect(screen.getAllByText('504')).toHaveLength(2);
    });
  });

  it('forwards ui_hydrate updates to QuickJS and PrimitiveRenderer for Chart and ArtifactImage', async () => {
    const requests: WorkerRequest['type'][] = [];
    const pool = makePool({
      workerFactory: () =>
        createRealQuickJsTestWorker({
          onRequest: (req) => requests.push(req.type),
        }),
    });

    const source = `
      export default function MediaCard() {
        const chartHydration = useHydration("chart-1");
        return (
          <Stack gap="sm">
            <Metric label="Hydration" value={chartHydration.status} />
            <Chart source="chart-1" kind="bar" title="Revenue" />
            <ArtifactImage nodeId="img-1" alt="Preview" />
          </Stack>
        );
      }
    `;

    const initialHydrations: Record<string, HydrationPayload> = {
      'chart-1': { nodeId: 'chart-1', status: 'pending' },
      'img-1': { nodeId: 'img-1', status: 'pending' },
    };

    const { rerender } = render(
      <VdomHost
        blockId="hyd-1"
        title="Hydrated Insights"
        source={source}
        hydrations={initialHydrations}
        pool={pool}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText('pending')).toBeInTheDocument();
      expect(screen.getByTestId('chart-hydration-pending')).toBeInTheDocument();
      expect(screen.getByTestId('artifact-image-pending')).toBeInTheDocument();
    });

    const readyHydrations: Record<string, HydrationPayload> = {
      'chart-1': {
        nodeId: 'chart-1',
        status: 'ready',
        data: {
          labels: ['Jan', 'Feb'],
          series: [{ name: 'Sales', values: [120, 240] }],
        },
      },
      'img-1': {
        nodeId: 'img-1',
        status: 'ready',
        data: { url: TINY_PNG, alt: 'Revenue Snapshot' },
      },
    };

    rerender(
      <VdomHost
        blockId="hyd-1"
        title="Hydrated Insights"
        source={source}
        hydrations={readyHydrations}
        pool={pool}
      />,
    );

    await waitFor(() => {
      expect(requests).toContain('hydrate');
      expect(screen.getByText('ready')).toBeInTheDocument();
      expect(screen.getByTestId('artifact-image-ready')).toBeInTheDocument();
    });

    const img = screen.getByAltText('Preview') as HTMLImageElement;
    expect(img.src).toBe(TINY_PNG);
    expect(screen.queryByTestId('chart-hydration-pending')).not.toBeInTheDocument();
  });

  it('coalesces bursts of rapid VNode patches via the 30 Hz (~33 ms) rAF scheduler', async () => {
    vi.useFakeTimers();

    const pool = makePool({
      workerFactory: () => ({
        onmessage: null,
        onerror: null,
        postMessage(req: WorkerRequest) {
          if (req.type === 'mount') {
            this.onmessage?.({
              data: {
                type: 'tree_full',
                requestId: req.requestId,
                instanceId: req.instanceId,
                rev: 1,
                tree: {
                  kind: 'element',
                  tag: 'Metric',
                  props: { label: 'Ticks', value: '0' },
                  children: [],
                },
                intents: [],
                stateSnapshot: {},
              },
            });
          } else if (req.type === 'update_code') {
            this.onmessage?.({
              data: {
                type: 'tree_patch',
                requestId: req.requestId,
                instanceId: req.instanceId,
                baseRev: req.rev - 1,
                rev: req.rev,
                ops: [
                  {
                    op: 'props',
                    path: [],
                    set: { value: String(req.rev) },
                    remove: [],
                  },
                ],
                intents: [],
                stateSnapshot: {},
              },
            });
          }
        },
        terminate() {},
      }),
    });

    const { rerender } = render(
      <VdomHost blockId="raf-1" source="v1" rev={1} complete={false} pool={pool} />,
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(40);
    });
    expect(screen.getByText('0')).toBeInTheDocument();

    // Spy on setTimeout / rAF delivery by counting DOM mutations across 8 rapid bursts within 5ms
    const observedValues: string[] = [];
    const target = screen.getByTestId('vdom-host');
    const observer = new MutationObserver(() => {
      const text = target.textContent ?? '';
      observedValues.push(text);
    });
    observer.observe(target, { childList: true, subtree: true, characterData: true });

    for (let r = 2; r <= 9; r += 1) {
      rerender(<VdomHost blockId="raf-1" source={`v${r}`} rev={r} complete={r === 9} pool={pool} />);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1);
      });
    }

    // Before 33ms has elapsed since initial commit, burst patches are held by the 30 Hz coalescer
    await act(async () => {
      await vi.advanceTimersByTimeAsync(45);
    });

    observer.disconnect();
    expect(screen.getByText('9')).toBeInTheDocument();
    // 8 rapid updates coalesced into far fewer DOM commits (never 8 separate commits)
    expect(observedValues.length).toBeLessThanOrEqual(3);
  });

  it('prevents stale in-flight Worker patches from overwriting active user typing via InputEchoGuard', async () => {
    const deferredDeliveries: Array<{ payload: unknown; deliver: () => void }> = [];
    const pool = makePool({
      watchdogMs: 5_000,
      workerFactory: () =>
        createRealQuickJsTestWorker({
          deferResponse: (req, deliver) => {
            if (req.type === 'event') {
              deferredDeliveries.push({ payload: req.payload, deliver });
              return true;
            }
            return false;
          },
        }),
    });

    const source = `
      export default function SearchBox() {
        const [query, setQuery] = useState("");
        return (
          <Stack>
            <Input label="Search" value={query} onChange={setQuery} />
            <Metric label="ServerQuery" value={query} />
          </Stack>
        );
      }
    `;

    render(<VdomHost blockId="echo-1" source={source} pool={pool} />);

    await waitFor(() => {
      expect(screen.getByLabelText(/Search/i)).toBeInTheDocument();
    });

    const input = screen.getByLabelText(/Search/i) as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'a' } });
    fireEvent.change(input, { target: { value: 'ab' } });
    fireEvent.change(input, { target: { value: 'abc' } });

    await waitFor(() => {
      expect(deferredDeliveries).toHaveLength(1);
    });
    expect(input.value).toBe('abc');

    // Deliver ONLY the stale first Worker patch ("a", inputSeq=1)
    act(() => {
      deferredDeliveries[0].deliver();
    });

    await waitFor(() => {
      expect(screen.getByText('a')).toBeInTheDocument();
    });
    // InputEchoGuard MUST keep the live local value "abc" intact!
    expect((screen.getByLabelText(/Search/i) as HTMLInputElement).value).toBe('abc');

    // Deliver remaining serialized responses: inputSeq=2 ("ab") then inputSeq=3 ("abc")
    await waitFor(() => {
      expect(deferredDeliveries).toHaveLength(2);
    });
    act(() => {
      deferredDeliveries[1].deliver();
    });
    await waitFor(() => {
      expect(deferredDeliveries).toHaveLength(3);
    });
    act(() => {
      deferredDeliveries[2].deliver();
    });

    await waitFor(() => {
      expect(screen.getByText('abc')).toBeInTheDocument();
    });
    expect((screen.getByLabelText(/Search/i) as HTMLInputElement).value).toBe('abc');
  });

  it('enforces GestureGate: blocks mount-time and synthetic untrusted send_action, allows trusted clicks', async () => {
    const pool = makePool({
      workerFactory: () => createRealQuickJsTestWorker(),
    });
    const onSendAction = vi.fn();

    let simulateTrustedNative = false;
    const origRecord = GestureGate.prototype.recordTrustedEvent;
    vi.spyOn(GestureGate.prototype, 'recordTrustedEvent').mockImplementation(function (
      this: GestureGate,
      evt,
      now,
    ) {
      return origRecord.call(this, simulateTrustedNative ? { isTrusted: true } : evt, now);
    });

    const source = `
      export default function ActionWidget() {
        dispatch({ kind: "send_action", payload: { action: "mount_auto_send", label: "Auto" } });
        return (
          <Stack>
            <ActionBar
              buttons={[
                { label: "Approve", kind: "send_action", action: "approve", value: "yes" },
              ]}
            />
          </Stack>
        );
      }
    `;

    render(
      <VdomHost
        blockId="gate-1"
        title="Approval"
        source={source}
        onSendAction={onSendAction}
        pool={pool}
      />,
    );

    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'Approve' })).toBeInTheDocument();
    });

    // Mount-time dispatch MUST be dropped
    expect(onSendAction).not.toHaveBeenCalled();

    const approveBtn = screen.getByRole('button', { name: 'Approve' });

    // Synthetic untrusted click (isTrusted: false) MUST be blocked
    fireEvent.click(approveBtn);
    expect(onSendAction).not.toHaveBeenCalled();

    // Real trusted click (isTrusted: true) MUST be allowed
    simulateTrustedNative = true;
    fireEvent.click(approveBtn);
    expect(onSendAction).toHaveBeenCalledTimes(1);
    expect(onSendAction.mock.calls[0][0]).toContain('Approve');
    expect(onSendAction.mock.calls[0][0]).toContain('approve');
  });

  it('isolates Worker faults per-instance with Retry + View Source + fallbackMarkdown while sibling stays healthy', async () => {
    let hangWidgetA = true;
    const pool = makePool({
      poolSize: 1, // Force both widgets onto the SAME worker slot to prove isolation
      watchdogMs: 60,
      workerFactory: () =>
        createRealQuickJsTestWorker({
          shouldHang: (req) => hangWidgetA && req.instanceId.includes('faulty-a'),
        }),
    });

    const sourceA = `
      export default function WidgetA() {
        return <Metric label="Alpha" value="Ready" />;
      }
    `;
    const sourceB = `
      export default function WidgetB() {
        const [count, setCount] = useState(1);
        return (
          <Stack>
            <Metric label="Beta" value={count} />
            <Slider label="BetaSlider" min={0} max={10} value={count} onChange={setCount} />
          </Stack>
        );
      }
    `;

    render(
      <div>
        <VdomHost
          blockId="faulty-a"
          title="Widget A"
          source={sourceA}
          fallbackMarkdown="Fallback for **Widget A**."
          pool={pool}
        />
        <VdomHost
          blockId="healthy-b"
          title="Widget B"
          source={sourceB}
          pool={pool}
        />
      </div>,
    );

    // Widget B mounts and stays healthy
    await waitFor(() => {
      expect(screen.getByText('Beta')).toBeInTheDocument();
      expect(screen.getAllByText('1').length).toBeGreaterThanOrEqual(1);
    });

    // Widget A times out on watchdog and enters isolated calm fallback card
    await waitFor(() => {
      expect(screen.getByTestId('vdom-host-fault')).toBeInTheDocument();
    });
    expect(screen.getByText(/Fallback for/i)).toBeInTheDocument();

    // Sibling Widget B remains completely interactive
    fireEvent.change(screen.getByRole('slider', { name: /BetaSlider/i }), {
      target: { value: '8' },
    });
    await waitFor(() => {
      expect(screen.getAllByText('8').length).toBeGreaterThanOrEqual(1);
    });

    // View Source toggle reveals the TSX source
    fireEvent.click(screen.getAllByRole('button', { name: 'View source' })[0]);
    expect(screen.getByTestId('vdom-host-source')).toBeInTheDocument();
    expect(screen.getByText(/WidgetA/)).toBeInTheDocument();

    // Allow Widget A to succeed and click Retry
    hangWidgetA = false;
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));

    await waitFor(() => {
      expect(screen.queryByTestId('vdom-host-fault')).not.toBeInTheDocument();
      expect(screen.getByText('Alpha')).toBeInTheDocument();
      expect(screen.getByText('Ready')).toBeInTheDocument();
    });
  });

  it('degrades to MarkdownMessage when fallbackReason is set or WASM is unsupported, and saves Artifacts', async () => {
    const neverMountSpy = vi.fn();
    const disabledWasmPool = makePool({
      wasmSupported: () => false,
      workerFactory: () => {
        neverMountSpy();
        return createRealQuickJsTestWorker();
      },
    });

    const { rerender } = render(
      <VdomHost
        blockId="fb-1"
        title="Fallback Card"
        source="export default function Broken() { return <Metric label='X' value='1' />; }"
        fallbackMarkdown={'## Summary\n\nRendered via **Markdown**.'}
        fallbackReason="Blocked by policy"
        pool={disabledWasmPool}
      />,
    );

    expect(screen.getByTestId('vdom-host-fallback')).toBeInTheDocument();
    expect(screen.getByText('Summary')).toBeInTheDocument();
    expect(screen.getByText('Markdown')).toBeInTheDocument();
    expect(neverMountSpy).not.toHaveBeenCalled();

    // Save as Artifact works in fallback mode too
    const postSpy = vi.spyOn(api, 'post').mockResolvedValueOnce({
      data: { id: 'page-fb-1', title: 'Fallback Card' },
    } as never);
    fireEvent.click(screen.getByRole('button', { name: 'Save as Artifact' }));
    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith('/artifact-pages', {
        title: 'Fallback Card',
        format: 'markdown',
        content: expect.stringContaining('Rendered via **Markdown**.'),
      });
    });

    // Removing fallbackReason while pool reports WASM_UNSUPPORTED still degrades cleanly
    rerender(
      <VdomHost
        blockId="fb-1"
        title="Fallback Card"
        source="export default function Ok() { return <Metric label='X' value='1' />; }"
        fallbackMarkdown="Safe **WASM-off** markdown."
        pool={disabledWasmPool}
      />,
    );

    await waitFor(() => {
      expect(screen.getByTestId('vdom-host-fallback')).toBeInTheDocument();
      expect(screen.getByText('WASM-off')).toBeInTheDocument();
    });
    expect(neverMountSpy).not.toHaveBeenCalled();
  });
});

describe('VdomHost turn-scoped keys & live peer sync (H2, L1)', () => {
  const rateSource = `
    export default function RateCard() {
      const [rate, setRate] = useState(10);
      return (
        <Stack gap="md">
          <Metric label="Monthly Rate" value={rate} />
          <Slider label="Rate" min={0} max={100} value={rate} onChange={setRate} />
        </Stack>
      );
    }
  `;

  it('scopes registry and persisted card state keys by turn with backend-compatible single-segment IDs', async () => {
    const backendCardIdRe = /^[A-Za-z0-9_.:-]{1,128}$/;
    expect(uiBlockKey('sess-s', 'ui-block-1', 'tA')).toBe('sess-s:tA/ui-block-1');
    expect(uiBlockKey('sess-s', 'ui-block-1', 'tB')).not.toBe(uiBlockKey('sess-s', 'ui-block-1', 'tA'));
    expect(uiBlockKey('sess-s', 'ui-block-1')).toBe('sess-s:ui-block-1');
    const scopedA = uiBlockCardStateId('ui-block-1', 'tA');
    const scopedB = uiBlockCardStateId('ui-block-1', 'tB');
    const unscoped = uiBlockCardStateId('ui-block-1');
    expect(scopedA).toMatch(backendCardIdRe);
    expect(scopedA).not.toContain('/');
    expect(scopedA).not.toBe(scopedB);
    expect(scopedA).not.toBe(unscoped);
    expect(unscoped).toBe('ui:ui-block-1');
    // Unambiguous when colons appear in scope or blockId, and bounded to <= 128 chars
    expect(uiBlockCardStateId('b:c', 'a')).not.toBe(uiBlockCardStateId('c', 'a:b'));
    expect(uiBlockCardStateId('b:c', 'a')).toMatch(backendCardIdRe);
    const veryLong = uiBlockCardStateId('b'.repeat(90), 's'.repeat(90));
    expect(veryLong).toMatch(backendCardIdRe);
    expect(veryLong.length).toBeLessThanOrEqual(128);
    expect(uiBlockCardStateId('blk/with space', 'turn/1')).toMatch(backendCardIdRe);

    const pool = makePool({ workerFactory: () => createRealQuickJsTestWorker() });
    const hostFor = (scope: string) => (
      <VdomHost
        key={scope}
        sessionId="sess-s"
        blockId="ui-block-1"
        scope={scope}
        source={rateSource}
        rev={1}
        complete
        layoutMode="inline"
        pool={pool}
      />
    );

    const { unmount } = render(
      <>
        {hostFor('tA')}
        {hostFor('tB')}
      </>,
    );
    await waitFor(() => {
      expect(screen.getAllByRole('slider', { name: /Rate/i })).toHaveLength(2);
    });
    const [sliderA, sliderB] = screen.getAllByRole('slider', { name: /Rate/i });
    fireEvent.change(sliderA, { target: { value: '42' } });
    await waitFor(() => {
      expect(getUiBlock('sess-s', 'ui-block-1', 'tA')?.stateSnapshot).toEqual({ 'root#0': 42 });
    });
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(sliderB).toHaveValue('10');
    expect(getUiBlock('sess-s', 'ui-block-1', 'tB')?.stateSnapshot).toEqual({ 'root#0': 10 });
    expect(getCardOverrides('sess-s', uiBlockCardStateId('ui-block-1', 'tA'))).toEqual({ 'root#0': 42 });
    expect(getCardOverrides('sess-s', uiBlockCardStateId('ui-block-1', 'tB'))['root#0']).not.toBe(42);

    // Reload: persisted per-turn useState comes back for each turn separately.
    unmount();
    resetUiBlockRegistryForTest();
    const reloadPool = makePool({ workerFactory: () => createRealQuickJsTestWorker() });
    render(
      <>
        <VdomHost sessionId="sess-s" blockId="ui-block-1" scope="tA" source={rateSource} rev={1} complete layoutMode="inline" pool={reloadPool} />
        <VdomHost sessionId="sess-s" blockId="ui-block-1" scope="tB" source={rateSource} rev={1} complete layoutMode="inline" pool={reloadPool} />
      </>,
    );
    await waitFor(() => {
      const sliders = screen.getAllByRole('slider', { name: /Rate/i });
      expect(sliders).toHaveLength(2);
      expect(sliders[0]).toHaveValue('42');
      expect(sliders[1]).toHaveValue('10');
    });
  });

  it('syncs live state between inline and Stage hosts sharing a scoped block key without echo loops', async () => {
    const pool = makePool({ workerFactory: () => createRealQuickJsTestWorker() });
    const syncMessages: Array<{ origin: string; revision: number }> = [];
    const unsubscribe = subscribeUiBlockState('sess-sync', 'ui-block-1', 'tS', (message) => {
      syncMessages.push({ origin: message.origin, revision: message.revision });
    });

    try {
      render(
        <>
          <div data-testid="inline-wrap">
            <VdomHost sessionId="sess-sync" blockId="ui-block-1" scope="tS" source={rateSource} rev={1} complete layoutMode="inline" pool={pool} />
          </div>
          <div data-testid="stage-wrap">
            <VdomHost sessionId="sess-sync" blockId="ui-block-1" scope="tS" source={rateSource} rev={1} complete layoutMode="stage" pool={pool} />
          </div>
          <div data-testid="other-turn-wrap">
            <VdomHost sessionId="sess-sync" blockId="ui-block-1" scope="tOther" source={rateSource} rev={1} complete layoutMode="inline" pool={pool} />
          </div>
        </>,
      );

      const sliderIn = (testId: string) =>
        within(screen.getByTestId(testId)).getByRole('slider', { name: /Rate/i });
      await waitFor(() => {
        expect(sliderIn('inline-wrap')).toBeInTheDocument();
        expect(sliderIn('stage-wrap')).toBeInTheDocument();
        expect(sliderIn('other-turn-wrap')).toBeInTheDocument();
      });

      // Inline -> Stage
      fireEvent.change(sliderIn('inline-wrap'), { target: { value: '42' } });
      await waitFor(() => {
        expect(sliderIn('stage-wrap')).toHaveValue('42');
      });
      await new Promise((resolve) => setTimeout(resolve, 100));
      expect(syncMessages).toHaveLength(1);
      expect(sliderIn('inline-wrap')).toHaveValue('42');

      // Stage -> inline
      fireEvent.change(sliderIn('stage-wrap'), { target: { value: '77' } });
      await waitFor(() => {
        expect(sliderIn('inline-wrap')).toHaveValue('77');
      });
      await new Promise((resolve) => setTimeout(resolve, 100));
      expect(syncMessages).toHaveLength(2);
      expect(syncMessages[0].origin).not.toBe(syncMessages[1].origin);
      expect(syncMessages.map((m) => m.revision)).toEqual([1, 2]);
      expect(sliderIn('stage-wrap')).toHaveValue('77');
      expect(getUiBlock('sess-sync', 'ui-block-1', 'tS')?.stateSnapshot).toEqual({ 'root#0': 77 });

      // A different turn's block with the same id is untouched.
      expect(sliderIn('other-turn-wrap')).toHaveValue('10');
    } finally {
      unsubscribe();
    }
  });

  it('routes worker recovery remounts to surviving mounted VdomHosts so handlers stay responsive', async () => {
    const healthySource = `
      export default function Counter() {
        const [rate, setRate] = useState(10);
        return (
          <Stack gap="sm">
            <Metric label="Healthy Rate" value={rate} />
            <Slider label="Healthy Slider" min={0} max={100} value={rate} onChange={setRate} />
          </Stack>
        );
      }
    `;
    const crashSource = `
      export default function Crasher() {
        const [val, setVal] = useState(5);
        return <Slider label="Crash Slider" min={0} max={100} value={val} onChange={setVal} />;
      }
    `;

    // Custom worker factory where the first worker simulates a worker crash on the crasher's event,
    // causing recoverSlot() to respawn the slot with a fresh generation and remount the healthy host.
    let workerSpawnCount = 0;
    const pool = makePool({
      poolSize: 1,
      workerFactory: () => {
        workerSpawnCount += 1;
        const inner = createRealQuickJsTestWorker();
        const isFirstWorker = workerSpawnCount === 1;
        const wrapper: typeof inner = {
          get onmessage() {
            return inner.onmessage;
          },
          set onmessage(fn) {
            inner.onmessage = fn;
          },
          get onerror() {
            return inner.onerror;
          },
          set onerror(fn) {
            inner.onerror = fn;
          },
          postMessage(msg) {
            if (isFirstWorker && msg.type === 'event' && msg.instanceId.includes('crasher')) {
              setTimeout(() => {
                inner.onerror?.({ message: 'Simulated sibling worker crash' });
              }, 0);
              return;
            }
            inner.postMessage(msg);
          },
          terminate() {
            inner.terminate();
          },
        };
        return wrapper;
      },
    });

    render(
      <>
        <div data-testid="healthy-wrap">
          <VdomHost
            sessionId="sess-rec"
            blockId="healthy"
            scope="tRec"
            source={healthySource}
            rev={1}
            complete
            layoutMode="inline"
            pool={pool}
          />
        </div>
        <div data-testid="crasher-wrap">
          <VdomHost
            sessionId="sess-rec"
            blockId="crasher"
            scope="tRec"
            source={crashSource}
            rev={1}
            complete
            layoutMode="inline"
            pool={pool}
          />
        </div>
      </>,
    );

    const healthyWrap = screen.getByTestId('healthy-wrap');
    const crasherWrap = screen.getByTestId('crasher-wrap');

    await waitFor(() => {
      expect(within(healthyWrap).getByRole('slider', { name: /Healthy Slider/i })).toHaveValue('10');
      expect(within(crasherWrap).getByRole('slider', { name: /Crash Slider/i })).toHaveValue('5');
    });

    // Interact before recovery to establish persisted state (rate = 35)
    fireEvent.change(within(healthyWrap).getByRole('slider', { name: /Healthy Slider/i }), {
      target: { value: '35' },
    });
    await waitFor(() => {
      expect(within(healthyWrap).getByRole('slider', { name: /Healthy Slider/i })).toHaveValue('35');
      expect(getUiBlock('sess-rec', 'healthy', 'tRec')?.stateSnapshot).toEqual({ 'root#0': 35 });
    });

    // Trigger sibling crash -> worker slot respawns and remounts healthy host with generation 1 handlers
    fireEvent.change(within(crasherWrap).getByRole('slider', { name: /Crash Slider/i }), {
      target: { value: '50' },
    });
    await waitFor(() => {
      expect(workerSpawnCount).toBeGreaterThanOrEqual(2);
    });
    // Wait briefly for rAF coalescer to commit the remounted tree with new handler generation IDs
    await new Promise((resolve) => setTimeout(resolve, 100));

    // Subsequent interaction on the healthy widget must succeed (not be dropped as a stale handler ID)
    fireEvent.change(within(healthyWrap).getByRole('slider', { name: /Healthy Slider/i }), {
      target: { value: '80' },
    });
    await waitFor(() => {
      expect(getUiBlock('sess-rec', 'healthy', 'tRec')?.stateSnapshot).toEqual({ 'root#0': 80 });
      expect(within(healthyWrap).getAllByText('80').length).toBeGreaterThanOrEqual(1);
    });
  });

  it('does not mirror mount defaults into cardStateStore before server hydration completes', async () => {
    const pool = makePool({
      workerFactory: () => createRealQuickJsTestWorker(),
    });
    const sessionId = 'sess-hydrate-race';
    const blockId = 'ui-block-1';
    const scope = 'turn-hydrate';
    const cardId = uiBlockCardStateId(blockId, scope);

    let resolveGet!: (value: { data: { states: Record<string, Record<string, unknown>> } }) => void;
    const getSpy = vi.spyOn(api, 'get').mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveGet = resolve as typeof resolveGet;
        }) as ReturnType<typeof api.get>,
    );
    const patchSpy = vi.spyOn(api, 'patch').mockResolvedValue({ data: {} } as never);

    try {
      // Start hydration without awaiting it (mirrors Home.tsx opening a saved chat on another device).
      const hydratePromise = hydrateSessionCardStates(sessionId);

      const source = `
        export default function SavedSlider() {
          const [rate, setRate] = useState(10);
          return (
            <Stack gap="sm">
              <Metric label="Saved Rate" value={rate} unit="%" />
              <Slider label="Saved Rate Slider" min={0} max={100} value={rate} onChange={setRate} />
            </Stack>
          );
        }
      `;

      render(
        <VdomHost
          sessionId={sessionId}
          blockId={blockId}
          scope={scope}
          source={source}
          rev={1}
          complete
          layoutMode="inline"
          pool={pool}
        />,
      );

      // Widget mounts with default 10 before the GET finishes.
      await waitFor(() => {
        expect(screen.getByRole('slider', { name: /Saved Rate Slider/i })).toHaveValue('10');
      });

      // Mounting must NOT dirty cardStateStore or schedule a PATCH overwriting saved server values.
      expect(getCardOverrides(sessionId, cardId)).toEqual({});
      expect(patchSpy).not.toHaveBeenCalled();

      // Now the server GET resolves with the saved value (75).
      await act(async () => {
        resolveGet({ data: { states: { [cardId]: { 'root#0': 75 } } } });
        await hydratePromise;
      });

      // Hydrated server value must survive and be applied to the mounted widget.
      expect(getCardOverrides(sessionId, cardId)).toEqual({ 'root#0': 75 });
      await waitFor(() => {
        expect(screen.getByRole('slider', { name: /Saved Rate Slider/i })).toHaveValue('75');
      });
      expect(patchSpy).not.toHaveBeenCalled();
    } finally {
      getSpy.mockRestore();
      patchSpy.mockRestore();
    }
  });

  it('does not permanently fault when a deferred incomplete-source mount error resolves after a valid complete update arrives', async () => {
    const deferredMounts: Array<() => void> = [];
    let deferredFirst = false;
    const pool = makePool({
      watchdogMs: 5_000,
      workerFactory: () =>
        createRealQuickJsTestWorker({
          deferResponse: (req, deliver) => {
            if (req.type === 'mount' && !deferredFirst) {
              deferredFirst = true;
              deferredMounts.push(deliver);
              return true;
            }
            return false;
          },
        }),
    });

    const partialBroken = `
      export default function App() {
        return <Metric label="Ready" value="42"
    `;
    const finalValid = `
      export default function App() {
        return <Metric label="Ready" value="42" />;
      }
    `;

    const { rerender } = render(
      <VdomHost
        blockId="defer-syntax-1"
        source={partialBroken}
        rev={1}
        complete={false}
        pool={pool}
      />,
    );

    await waitFor(() => {
      expect(deferredMounts).toHaveLength(1);
    });

    // Final valid source arrives while the incomplete rev=1 mount is still in flight.
    rerender(
      <VdomHost
        blockId="defer-syntax-1"
        source={finalValid}
        rev={2}
        complete
        pool={pool}
      />,
    );

    // Release the stale rev=1 syntax-error response.
    act(() => {
      deferredMounts[0]();
    });

    await waitFor(() => {
      expect(screen.getByText('Ready')).toBeInTheDocument();
      expect(screen.getByText('42')).toBeInTheDocument();
    });
    expect(screen.queryByTestId('vdom-host-fault')).not.toBeInTheDocument();
  });

  it('applies saved server card state that arrives while the initial worker mount is still in flight', async () => {
    const deferredMounts: Array<() => void> = [];
    let deferredFirst = false;
    const pool = makePool({
      watchdogMs: 5_000,
      workerFactory: () =>
        createRealQuickJsTestWorker({
          deferResponse: (req, deliver) => {
            if (req.type === 'mount' && !deferredFirst) {
              deferredFirst = true;
              deferredMounts.push(deliver);
              return true;
            }
            return false;
          },
        }),
    });

    const sessionId = 'sess-hydrate-inflight';
    const blockId = 'ui-block-inflight';
    const scope = 'turn-inflight';
    const cardId = uiBlockCardStateId(blockId, scope);

    let resolveGet!: (value: { data: { states: Record<string, Record<string, unknown>> } }) => void;
    const getSpy = vi.spyOn(api, 'get').mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveGet = resolve as typeof resolveGet;
        }) as ReturnType<typeof api.get>,
    );
    const patchSpy = vi.spyOn(api, 'patch').mockResolvedValue({ data: {} } as never);

    try {
      const hydratePromise = hydrateSessionCardStates(sessionId);

      const source = `
        export default function SavedSlider() {
          const [rate, setRate] = useState(10);
          return (
            <Stack gap="sm">
              <Metric label="Inflight Rate" value={rate} unit="%" />
              <Slider label="Inflight Rate Slider" min={0} max={100} value={rate} onChange={setRate} />
            </Stack>
          );
        }
      `;

      render(
        <VdomHost
          sessionId={sessionId}
          blockId={blockId}
          scope={scope}
          source={source}
          rev={1}
          complete
          layoutMode="inline"
          pool={pool}
        />,
      );

      // Wait until the first pool.mount() is in flight with default state (before GET finishes).
      await waitFor(() => {
        expect(deferredMounts).toHaveLength(1);
      });

      // Server hydration finishes WHILE the initial mount is still in flight.
      await act(async () => {
        resolveGet({ data: { states: { [cardId]: { 'root#0': 75 } } } });
        await hydratePromise;
      });

      // Now the initial mount resolves with default state (10).
      act(() => {
        deferredMounts[0]();
      });

      // Widget must remount with hydrated server state (75), not stay stuck at 10.
      await waitFor(() => {
        expect(screen.getByRole('slider', { name: /Inflight Rate Slider/i })).toHaveValue('75');
      });
      expect(getCardOverrides(sessionId, cardId)).toEqual({ 'root#0': 75 });
      expect(patchSpy).not.toHaveBeenCalled();
    } finally {
      getSpy.mockRestore();
      patchSpy.mockRestore();
    }
  });
});
