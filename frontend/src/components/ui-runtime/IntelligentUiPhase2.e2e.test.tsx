import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ChatMessageRow } from '@/components/ChatMessageRow';
import { StreamingMessage } from '@/components/StreamingMessage';
import { InteractiveStageView } from '@/components/stage/InteractiveStageView';
import { PrimitiveRenderer } from '@/components/ui-runtime/PrimitiveRenderer';
import { VdomHost } from '@/components/ui-runtime/VdomHost';
import type { VNode } from '@/components/ui-runtime/vdomTypes';
import { SessionProvider, useSession } from '@/context/SessionContext';
import { StageProvider, useStage } from '@/context/StageContext';
import { api } from '@/lib/api';
import { clearCardStateStoreForTests } from '@/lib/cardStateStore';
import * as quickjsPoolMod from '@/lib/quickjsWorkerPool';
import { QuickJsWorkerPool, type WorkerLike } from '@/lib/quickjsWorkerPool';
import { parseChatEntries, toChatMessages } from '@/lib/transcript';
import {
  resetUiBlockRegistryForTest,
  setSharedQuickJsWorkerPoolForTest,
} from '@/lib/uiBlockRegistry';
import {
  applyVdomPatch,
  diffVNodes,
  type WorkerRequest,
} from '@/lib/vdomProtocol';
import { QuickJsSandboxEngine } from '@/workers/quickjsSandboxEngine';

const nodeRequire = createRequire(import.meta.url);
let cachedWasmBinary: ArrayBuffer | null = null;
function getTestWasmBinary(): ArrayBuffer {
  if (!cachedWasmBinary) {
    const wasmPath = nodeRequire.resolve('@jitl/quickjs-wasmfile-release-sync/wasm');
    const buf = readFileSync(wasmPath);
    cachedWasmBinary = buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength);
  }
  return cachedWasmBinary.slice(0);
}

function createRealQuickJsTestWorker(): WorkerLike {
  const engine = new QuickJsSandboxEngine({ wasmBinary: getTestWasmBinary() });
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
        if (!terminated) {
          worker.onmessage?.({ data: res });
        }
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
function makePool(): QuickJsWorkerPool {
  const pool = new QuickJsWorkerPool({
    workerFactory: () => createRealQuickJsTestWorker(),
  });
  poolsToDispose.push(pool);
  return pool;
}

const origCreateObjectURL = Object.getOwnPropertyDescriptor(URL, 'createObjectURL');
const origRevokeObjectURL = Object.getOwnPropertyDescriptor(URL, 'revokeObjectURL');

function percentile(sorted: number[], p: number): number {
  if (sorted.length === 0) return 0;
  const idx = Math.min(sorted.length - 1, Math.max(0, Math.ceil((p / 100) * sorted.length) - 1));
  return sorted[idx];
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
  if (origCreateObjectURL) {
    Object.defineProperty(URL, 'createObjectURL', origCreateObjectURL);
  } else {
    delete (URL as unknown as Record<string, unknown>).createObjectURL;
  }
  if (origRevokeObjectURL) {
    Object.defineProperty(URL, 'revokeObjectURL', origRevokeObjectURL);
  } else {
    delete (URL as unknown as Record<string, unknown>).revokeObjectURL;
  }
  resetUiBlockRegistryForTest();
  clearCardStateStoreForTests();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe('Intelligent UI Phase 2 End-to-End Integration', () => {
  it('streams ui_block_patch -> VdomHost mount -> preserves dragged Slider & typed Input across subsequent patches', async () => {
    const pool = makePool();
    setSharedQuickJsWorkerPoolForTest(pool);

    let sessionRef!: ReturnType<typeof useSession>;
    function LiveChatHarness() {
      const session = useSession();
      sessionRef = session;
      const lastAssistant = session.messages.find((m) => m.role === 'assistant');
      if (!lastAssistant) return null;
      return (
        <StreamingMessage
          stableId={lastAssistant.id}
          sessionId="sess-e2e-1"
          content={lastAssistant.content}
          streaming={!lastAssistant.closed}
          uiBlocks={lastAssistant.uiBlocks}
        />
      );
    }

    render(
      <MemoryRouter
        initialEntries={['/']}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <SessionProvider>
          <LiveChatHarness />
        </SessionProvider>
      </MemoryRouter>,
    );

    const rev1Source = `
      export default function Planner() {
        const [rate, setRate] = useState(15);
        const [scenario, setScenario] = useState("Base");
        return (
          <Stack gap="md">
            <Slider label="Rate" controlId="rate" min={0} max={100} value={rate} onChange={setRate} />
            <Input label="Scenario" controlId="scenario" value={scenario} onChange={setScenario} />
          </Stack>
        );
      }
    `;

    act(() => {
      sessionRef.addMessage('user', 'Build me a planner');
      sessionRef.appendToLastMessage('```cognitrix-ui id="planner" title="Live Planner"\n');
      sessionRef.applyUiBlockPatch({
        type: 'ui_block_patch',
        block_id: 'planner',
        rev: 1,
        source: rev1Source,
        complete: false,
        title: 'Live Planner',
        session_id: 'sess-e2e-1',
      });
    });

    const sliderBefore = (await waitFor(() =>
      screen.getByRole('slider', { name: /Rate/i }),
    )) as HTMLInputElement;
    const inputBefore = screen.getByRole('textbox', { name: /Scenario/i }) as HTMLInputElement;
    const hostBefore = screen.getByTestId('vdom-host');

    // User drags Slider and types into Input while block is still streaming
    fireEvent.change(sliderBefore, { target: { value: '75' } });
    fireEvent.change(inputBefore, { target: { value: 'Aggressive' } });
    expect(sliderBefore.value).toBe('75');
    expect(inputBefore.value).toBe('Aggressive');

    // Subsequent ui_block_patch streams additional primitives (Metric + Callout)
    const rev2Source = `
      export default function Planner() {
        const [rate, setRate] = useState(15);
        const [scenario, setScenario] = useState("Base");
        return (
          <Stack gap="md">
            <Slider label="Rate" controlId="rate" min={0} max={100} value={rate} onChange={setRate} />
            <Input label="Scenario" controlId="scenario" value={scenario} onChange={setScenario} />
            <Metric label="Projected" value={rate * 2} unit="%" />
            <Callout title="Active Scenario" text={scenario} />
          </Stack>
        );
      }
    `;

    act(() => {
      sessionRef.applyUiBlockPatch({
        type: 'ui_block_patch',
        block_id: 'planner',
        rev: 2,
        source: rev2Source,
        complete: true,
        title: 'Live Planner',
        session_id: 'sess-e2e-1',
      });
    });

    await waitFor(() => {
      expect(screen.getByText('Projected')).toBeInTheDocument();
      expect(screen.getByText('150')).toBeInTheDocument();
      expect(screen.getByText('Active Scenario')).toBeInTheDocument();
      expect(screen.getByText('Aggressive')).toBeInTheDocument();
    });

    // Zero DOM remounts and preserved live user controls
    expect(screen.getByTestId('vdom-host')).toBe(hostBefore);
    expect(screen.getByRole('slider', { name: /Rate/i })).toBe(sliderBefore);
    expect(screen.getByRole('textbox', { name: /Scenario/i })).toBe(inputBefore);
    expect(sliderBefore.value).toBe('75');
    expect(inputBefore.value).toBe('Aggressive');
  });

  it('resolves <Chart source="..." /> and <ArtifactImage artifactId="..." /> in-place via ui_hydrate events', async () => {
    const pool = makePool();
    setSharedQuickJsWorkerPoolForTest(pool);

    Object.defineProperty(URL, 'createObjectURL', {
      configurable: true,
      writable: true,
      value: vi.fn(() => 'blob:hydrated-chart-img'),
    });
    Object.defineProperty(URL, 'revokeObjectURL', {
      configurable: true,
      writable: true,
      value: vi.fn(),
    });
    const apiGetSpy = vi.spyOn(api, 'get').mockResolvedValueOnce({
      data: new Blob(['png-bytes'], { type: 'image/png' }),
    } as never);

    let sessionRef!: ReturnType<typeof useSession>;
    function HydrateHarness() {
      const session = useSession();
      sessionRef = session;
      const msg = session.messages.find((m) => m.role === 'assistant');
      if (!msg) return null;
      return (
        <StreamingMessage
          stableId={msg.id}
          sessionId="sess-hyd"
          content={msg.content}
          streaming={!msg.closed}
          uiBlocks={msg.uiBlocks}
        />
      );
    }

    render(
      <MemoryRouter
        initialEntries={['/']}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <SessionProvider>
          <HydrateHarness />
        </SessionProvider>
      </MemoryRouter>,
    );

    const hydrateSource = `
      export default function HydratedReport() {
        return (
          <Stack gap="md">
            <Chart source="rev-chart" kind="bar" title="Quarterly ARR" />
            <ArtifactImage artifactId="art-img-1" alt="ARR Snapshot" />
          </Stack>
        );
      }
    `;

    act(() => {
      sessionRef.addMessage('user', 'Show hydrated chart and artifact');
      sessionRef.appendToLastMessage('```cognitrix-ui id="hyd-blk" title="Report"\n');
      sessionRef.applyUiBlockPatch({
        type: 'ui_block_patch',
        block_id: 'hyd-blk',
        rev: 1,
        source: hydrateSource,
        complete: false,
        title: 'Report',
        session_id: 'sess-hyd',
      });
    });

    await waitFor(() => {
      expect(screen.getByTestId('chart-hydration-pending')).toBeInTheDocument();
      expect(screen.getByTestId('artifact-image-pending')).toBeInTheDocument();
    });
    const hostBefore = screen.getByTestId('vdom-host');

    act(() => {
      sessionRef.applyUiHydrate({
        type: 'ui_hydrate',
        block_id: 'hyd-blk',
        node_id: 'rev-chart',
        status: 'ready',
        data: {
          labels: ['Q1', 'Q2'],
          series: [{ name: 'ARR', values: [120, 240] }],
        },
        session_id: 'sess-hyd',
      });
      sessionRef.applyUiHydrate({
        type: 'ui_hydrate',
        block_id: 'hyd-blk',
        node_id: 'art-img-1',
        status: 'ready',
        data: {
          url: '/api/v1/artifacts/art-img-1/raw',
          alt: 'ARR Snapshot',
        },
        session_id: 'sess-hyd',
      });
    });

    await waitFor(() => {
      expect(screen.queryByTestId('chart-hydration-pending')).toBeNull();
      expect(screen.getByTestId('artifact-image-ready')).toBeInTheDocument();
    });

    expect(screen.getByTestId('vdom-host')).toBe(hostBefore);
    expect(screen.getByText('Quarterly ARR')).toBeInTheDocument();
    expect(screen.getByText('Q1')).toBeInTheDocument();
    expect(screen.getByText('Q2')).toBeInTheDocument();
    expect(apiGetSpy).toHaveBeenCalledWith(
      '/artifacts/art-img-1/raw',
      expect.objectContaining({ responseType: 'blob' }),
    );
    const img = screen.getByAltText('ARR Snapshot') as HTMLImageElement;
    expect(img.src).toBe('blob:hydrated-chart-img');
  });

  it('docks a live Phase 2 block to Dynamic Stage preserving live state and publishes Save as Artifact', async () => {
    const pool = makePool();
    setSharedQuickJsWorkerPoolForTest(pool);

    let sessionRef!: ReturnType<typeof useSession>;
    let stageRef!: ReturnType<typeof useStage>;
    function StageIntegrationHarness() {
      const session = useSession();
      const stage = useStage();
      sessionRef = session;
      stageRef = stage;
      const msg = session.messages.find((m) => m.role === 'assistant');
      return (
        <div>
          {msg && (
            <ChatMessageRow
              message={msg}
              isLast
              streaming={false}
              sessionId="sess-stage-e2e"
            />
          )}
          {stage.activeTarget?.kind === 'interactive' && (
            <InteractiveStageView
              target={stage.activeTarget}
              onClose={stage.closeStage}
            />
          )}
          {stage.activeTarget?.kind === 'artifact' && (
            <div data-testid="stage-artifact-opened">{stage.activeTarget.id}</div>
          )}
        </div>
      );
    }

    render(
      <MemoryRouter
        initialEntries={['/']}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <SessionProvider>
          <StageProvider>
            <StageIntegrationHarness />
          </StageProvider>
        </SessionProvider>
      </MemoryRouter>,
    );

    const source = `
      export default function StageForecast() {
        const [growth, setGrowth] = useState(20);
        return (
          <Stack gap="md">
            <Metric label="Target Growth" value={growth} unit="%" />
            <Slider label="GrowthSlider" min={0} max={100} value={growth} onChange={setGrowth} />
          </Stack>
        );
      }
    `;

    act(() => {
      sessionRef.addMessage('user', 'Forecast growth');
      sessionRef.appendToLastMessage(
        `\`\`\`cognitrix-ui id="forecast-ui" title="Growth Forecast"\n${source}\n\`\`\``,
      );
      sessionRef.applyUiBlockPatch({
        type: 'ui_block_patch',
        block_id: 'forecast-ui',
        rev: 1,
        source,
        complete: true,
        title: 'Growth Forecast',
        session_id: 'sess-stage-e2e',
      });
      sessionRef.markTurnDuration();
    });

    const inlineSlider = (await waitFor(() =>
      screen.getByRole('slider', { name: /GrowthSlider/i }),
    )) as HTMLInputElement;
    fireEvent.change(inlineSlider, { target: { value: '88' } });

    await waitFor(() => {
      expect(screen.getAllByText('88').length).toBeGreaterThanOrEqual(1);
    });

    // Click "Expand in Stage" on the inline VdomHost
    const expandBtns = screen.getAllByRole('button', { name: /Expand in Stage/i });
    fireEvent.click(expandBtns[0]);

    const stageView = await screen.findByTestId('interactive-stage-view');
    expect(stageView).toBeInTheDocument();

    // Stage VdomHost preserves the live dragged value (88)
    await waitFor(() => {
      const sliders = screen.getAllByRole('slider', { name: /GrowthSlider/i }) as HTMLInputElement[];
      expect(sliders).toHaveLength(2);
      expect(sliders[1].value).toBe('88');
    });

    const postSpy = vi.spyOn(api, 'post').mockResolvedValueOnce({
      data: { id: 'art-forecast-99', title: 'Growth Forecast' },
    } as never);

    // Click "Save as Artifact" inside InteractiveStageView header
    const saveButtons = screen.getAllByRole('button', { name: /Save as Artifact/i });
    fireEvent.click(saveButtons[saveButtons.length - 1]);

    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        '/artifact-pages',
        expect.objectContaining({
          title: 'Growth Forecast',
          format: 'markdown',
          content: expect.stringContaining('88'),
        }),
      );
      expect(screen.getByTestId('stage-artifact-opened')).toHaveTextContent('art-forecast-99');
    });
    expect(stageRef.activeTarget).toEqual({
      kind: 'artifact',
      id: 'art-forecast-99',
      label: 'Growth Forecast',
    });
  });

  it('persists ui_blocks on reply_saved and reloads identically via parseChatEntries -> toChatMessages', async () => {
    const pool = makePool();
    setSharedQuickJsWorkerPoolForTest(pool);

    const savedSource = `
      export default function ReloadableDashboard() {
        return (
          <Stack gap="sm">
            <Metric label="Net ARR" value="$4.2M" />
            <Chart source="arr-series" kind="line" title="ARR Trend" />
          </Stack>
        );
      }
    `;
    const savedWords = [
      'Here is your saved dashboard:',
      '',
      '```cognitrix-ui id="saved-dash" title="Saved ARR"',
      savedSource.trim(),
      '```',
    ].join('\n');

    const persistedUiBlocks = [
      {
        block_id: 'saved-dash',
        title: 'Saved ARR',
        source: savedSource.trim(),
        markdown_fallback: '### Saved ARR\n\n- **Net ARR**: $4.2M',
        status: 'ready',
        hydrated: {
          'arr-series': {
            type: 'ui_hydrate',
            block_id: 'saved-dash',
            node_id: 'arr-series',
            status: 'ready',
            data: {
              labels: ['Jan', 'Feb', 'Mar'],
              series: [{ name: 'ARR', values: [3.8, 4.0, 4.2] }],
            },
          },
        },
      },
    ];

    // Step 1: reply_saved in live session
    let sessionRef!: ReturnType<typeof useSession>;
    function LiveHarness() {
      const session = useSession();
      sessionRef = session;
      const msg = session.messages.find((m) => m.role === 'assistant');
      return msg ? (
        <ChatMessageRow message={msg} isLast streaming={false} sessionId="sess-reload" />
      ) : null;
    }

    const { unmount } = render(
      <MemoryRouter
        initialEntries={['/']}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <SessionProvider>
          <LiveHarness />
        </SessionProvider>
      </MemoryRouter>,
    );

    act(() => {
      sessionRef.addMessage('user', 'Summarize ARR');
      sessionRef.appendToLastMessage('Here is your saved dashboard:\n\n```cognitrix-ui id="saved-dash" title="Saved ARR"\n');
      sessionRef.markReplySaved({
        words: savedWords,
        plain: true,
        session_id: 'sess-reload',
        ui_blocks: persistedUiBlocks,
      });
    });

    await waitFor(() => {
      expect(screen.getByText('Net ARR')).toBeInTheDocument();
      expect(screen.getByText('$4.2M')).toBeInTheDocument();
      expect(screen.getByText('ARR Trend')).toBeInTheDocument();
      expect(screen.getByText('Mar')).toBeInTheDocument();
    });

    const liveTextSnapshot = screen.getByTestId('vdom-host').textContent;
    unmount();

    // Step 2: Simulate full reload from transcript API via parseChatEntries -> toChatMessages
    resetUiBlockRegistryForTest();
    setSharedQuickJsWorkerPoolForTest(makePool());
    const reloadedMessages = toChatMessages(
      parseChatEntries([
        { role: 'user', type: 'text', content: 'Summarize ARR' },
        {
          role: 'assistant',
          type: 'text',
          content: savedWords,
          ui_blocks: persistedUiBlocks,
        },
      ]),
    );

    expect(reloadedMessages).toHaveLength(2);
    expect(reloadedMessages[1].uiBlocks?.['saved-dash']).toMatchObject({
      blockId: 'saved-dash',
      title: 'Saved ARR',
      complete: true,
    });

    render(
      <MemoryRouter
        initialEntries={['/']}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <SessionProvider>
          <ChatMessageRow
            message={reloadedMessages[1]}
            isLast
            streaming={false}
            sessionId="sess-reload-2"
          />
        </SessionProvider>
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByText('Net ARR')).toBeInTheDocument();
      expect(screen.getByText('$4.2M')).toBeInTheDocument();
      expect(screen.getByText('ARR Trend')).toBeInTheDocument();
      expect(screen.getByText('Mar')).toBeInTheDocument();
    });

    expect(screen.getByTestId('vdom-host').textContent).toBe(liveTextSnapshot);
  });

  it('renders markdown_fallback cleanly with zero raw JSX on ui_block_fallback and when WASM is disabled', async () => {
    const rawJsxLeak = 'export default function Secret() { return <Metric label="Hidden" value="999" />; }';

    // Part A: ui_block_fallback event in SessionContext + StreamingMessage
    let sessionRef!: ReturnType<typeof useSession>;
    function FallbackHarness() {
      const session = useSession();
      sessionRef = session;
      const msg = session.messages.find((m) => m.role === 'assistant');
      return msg ? (
        <StreamingMessage
          stableId={msg.id}
          sessionId="sess-fb-e2e"
          content={msg.content}
          streaming={!msg.closed}
          uiBlocks={msg.uiBlocks}
        />
      ) : null;
    }

    const { unmount } = render(
      <MemoryRouter
        initialEntries={['/']}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <SessionProvider>
          <FallbackHarness />
        </SessionProvider>
      </MemoryRouter>,
    );

    act(() => {
      sessionRef.addMessage('user', 'Render fallback');
      sessionRef.appendToLastMessage(`\`\`\`cognitrix-ui id="fb-1" title="Budget"\n${rawJsxLeak}\n\`\`\``);
      sessionRef.applyUiBlockFallback({
        type: 'ui_block_fallback',
        block_id: 'fb-1',
        reason: 'Sandbox policy fallback',
        markdown_fallback: '### Budget Summary\n\n- **Runway**: 18 months',
        session_id: 'sess-fb-e2e',
      });
    });

    const fbNode = await screen.findByTestId('vdom-host-fallback');
    expect(fbNode).toHaveTextContent('Budget Summary');
    expect(fbNode).toHaveTextContent('18 months');
    expect(document.body.textContent).not.toContain('export default function');
    expect(document.body.textContent).not.toContain('<Metric');
    unmount();

    // Part B: WASM disabled (isWasmSupported = false)
    vi.spyOn(quickjsPoolMod, 'isWasmSupported').mockReturnValue(false);
    render(
      <MemoryRouter
        initialEntries={['/']}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <VdomHost
          sessionId="sess-nowasm"
          blockId="nowasm-1"
          title="No WASM Block"
          source={rawJsxLeak}
          rev={1}
          complete
          fallbackMarkdown={'### Static Report\n\n- **ARR**: $120k'}
        />
      </MemoryRouter>,
    );

    const noWasmFallback = await screen.findByTestId('vdom-host-fallback');
    expect(noWasmFallback).toHaveTextContent('Static Report');
    expect(noWasmFallback).toHaveTextContent('$120k');
    expect(noWasmFallback.textContent).not.toContain('export default function');
    expect(noWasmFallback.textContent).not.toContain('<Metric');
  });

  it('meets <16ms frame budget across 30 sequential VDOM patch reconciliations (median & p95)', () => {
    const buildTree = (step: number): VNode => ({
      kind: 'element',
      tag: 'Stack',
      props: { gap: 'md' },
      children: [
        {
          kind: 'element',
          tag: 'Metric',
          key: 'm-1',
          props: { label: 'Throughput', value: String(100 + step * 7), unit: 'req/s', tone: 'ok' },
          children: [],
        },
        {
          kind: 'element',
          tag: 'Progress',
          key: 'p-1',
          props: { label: 'Batch', value: step, max: 30 },
          children: [],
        },
        {
          kind: 'element',
          tag: 'Table',
          key: 't-1',
          props: {
            columns: ['Item', 'Count'],
            rows: [
              ['Alpha', String(step * 2)],
              ['Beta', String(step * 3)],
            ],
          },
          children: [],
        },
      ],
    });

    let currentTree: VNode | null = buildTree(0);
    const { rerender } = render(
      <MemoryRouter
        initialEntries={['/']}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <PrimitiveRenderer root={currentTree} />
      </MemoryRouter>,
    );

    const durationsMs: number[] = [];
    for (let step = 1; step <= 30; step += 1) {
      const nextTree = buildTree(step);
      const t0 = performance.now();
      const ops = diffVNodes(currentTree, nextTree);
      currentTree = applyVdomPatch(currentTree, ops);
      rerender(
        <MemoryRouter
          initialEntries={['/']}
          future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
        >
          <PrimitiveRenderer root={currentTree} />
        </MemoryRouter>,
      );
      const dt = performance.now() - t0;
      durationsMs.push(dt);
    }

    const sorted = [...durationsMs].sort((a, b) => a - b);
    const medianMs = percentile(sorted, 50);
    const p95Ms = percentile(sorted, 95);
    const maxMs = sorted[sorted.length - 1];

    console.info(
      `[Phase2 Benchmark] 30 sequential VDOM patch reconciliations: median=${medianMs.toFixed(2)}ms, p95=${p95Ms.toFixed(2)}ms, max=${maxMs.toFixed(2)}ms`,
    );

    expect(screen.getByText(String(100 + 30 * 7))).toBeInTheDocument();
    expect(medianMs).toBeLessThan(16);
    expect(p95Ms).toBeLessThan(16);
  });
});
