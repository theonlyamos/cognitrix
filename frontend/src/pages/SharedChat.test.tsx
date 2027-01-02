import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const apiGetMock = vi.fn();
const apiPostMock = vi.fn();
const apiPatchMock = vi.fn();

vi.mock('@/lib/api', () => ({
  api: {
    get: (...args: unknown[]) => apiGetMock(...args),
    post: (...args: unknown[]) => apiPostMock(...args),
    patch: (...args: unknown[]) => apiPatchMock(...args),
  },
  errorMessage: (_err: unknown, fallback: string) => fallback,
}));

let capturedOnEvent: ((payload: { data: Record<string, unknown> }) => void) | null = null;
vi.mock('@/hooks/useEventStream', () => ({
  useEventStream: (opts: { onEvent?: (payload: { data: Record<string, unknown> }) => void; enabled?: boolean }) => {
    if (opts.enabled) {
      capturedOnEvent = opts.onEvent ?? null;
    }
  },
}));

import { GestureGate } from '@/components/ui-runtime/gestureGate';
import { StageProvider } from '@/context/StageContext';
import SharedChat from '@/pages/SharedChat';
import { clearCardStateStoreForTests } from '@/lib/cardStateStore';
import { QuickJsWorkerPool, type WorkerLike } from '@/lib/quickjsWorkerPool';
import {
  resetUiBlockRegistryForTest,
  setSharedQuickJsWorkerPoolForTest,
} from '@/lib/uiBlockRegistry';
import type { WorkerRequest } from '@/lib/vdomProtocol';
import { QuickJsSandboxEngine } from '@/workers/quickjsSandboxEngine';

const nodeRequire = createRequire(import.meta.url);
let cachedWasmModule: WebAssembly.Module | null = null;

function createRealQuickJsTestWorker(): WorkerLike {
  if (!cachedWasmModule) {
    const wasmPath = nodeRequire.resolve('@jitl/quickjs-wasmfile-release-sync/wasm');
    cachedWasmModule = new WebAssembly.Module(readFileSync(wasmPath));
  }
  const engine = new QuickJsSandboxEngine({ wasmModule: cachedWasmModule });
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

function renderSharedChat(chatId = 'sess-shared-1') {
  return render(
    <MemoryRouter initialEntries={[`/shared/${chatId}`]}>
      <StageProvider>
        <Routes>
          <Route path="/shared/:chatId" element={<SharedChat />} />
        </Routes>
      </StageProvider>
    </MemoryRouter>,
  );
}

describe('SharedChat Phase 2 Intelligent UI', () => {
  let pool: QuickJsWorkerPool;

  beforeEach(() => {
    vi.clearAllMocks();
    capturedOnEvent = null;
    clearCardStateStoreForTests();
    resetUiBlockRegistryForTest();
    pool = new QuickJsWorkerPool({ workerFactory: () => createRealQuickJsTestWorker() });
    setSharedQuickJsWorkerPoolForTest(pool);
  });

  afterEach(() => {
    pool.dispose();
    resetUiBlockRegistryForTest();
    clearCardStateStoreForTests();
  });

  it('renders persisted Phase 2 ui_blocks via VdomHost (not raw JSX) and keeps fallback blocks safe', async () => {
    const origRecord = GestureGate.prototype.recordTrustedEvent;
    const gateSpy = vi.spyOn(GestureGate.prototype, 'recordTrustedEvent').mockImplementation(function (
      this: GestureGate,
      _evt,
      now?: number,
    ) {
      return origRecord.call(this, { isTrusted: true }, now);
    });

    const widgetSource = `
      export default function BudgetCard() {
        const [rate, setRate] = useState(25);
        return (
          <Stack gap="sm">
            <Metric label="Savings Rate" value={rate} unit="%" />
            <Slider label="Rate" min={0} max={100} value={rate} onChange={setRate} />
            <ActionBar
              buttons={[
                { label: "Apply Rate", kind: "send_action", action: "apply_rate", value: "25" },
              ]}
            />
          </Stack>
        );
      }
    `;

    apiGetMock.mockResolvedValue({
      data: {
        id: 'sess-shared-1',
        title: 'Q1 Budget',
        owner: { id: 'u-owner', name: 'Amos' },
        agent: { id: 'a-1', name: 'Assistant' },
        role: 'view',
        people: [{ name: 'Ama', role: 'view' }],
        running: false,
        run_id: null,
        messages: [
          {
            id: 'm-1',
            role: 'assistant',
            content: [
              'Here is the interactive model:',
              '```cognitrix-ui id="budget" title="Budget"',
              widgetSource,
              '```',
              '```cognitrix-ui id="blocked"',
              'export default () => <Metric label="SHOULD NOT EXECUTE" value="1" />;',
              '```',
            ].join('\n'),
            ui_blocks: [
              {
                block_id: 'budget',
                title: 'Budget',
                source: widgetSource,
                rev: 1,
                complete: true,
                turn_id: 't-shared-1',
              },
              {
                block_id: 'blocked',
                source: '',
                rev: 1,
                complete: true,
                status: 'fallback',
                reason: 'Blocked by server',
                markdown_fallback: 'Safe markdown fallback content',
                turn_id: 't-shared-1',
              },
            ],
          },
        ],
      },
    });

    try {
      renderSharedChat();

      await waitFor(() => {
        expect(screen.getByText('Savings Rate')).toBeInTheDocument();
        expect(screen.getByRole('slider', { name: /Rate/i })).toHaveValue('25');
      });

      // Server-rejected block renders clean fallback, never executes raw JSX.
      expect(screen.getByText('Safe markdown fallback content')).toBeInTheDocument();
      expect(screen.queryByText('SHOULD NOT EXECUTE')).not.toBeInTheDocument();
      expect(screen.queryByText(/export default function BudgetCard/)).not.toBeInTheDocument();

      // SharedChat route does not mount StagePane/MobileStageSheet, so widgets must not expose Expand in Stage.
      expect(screen.queryByRole('button', { name: /Expand in Stage/i })).not.toBeInTheDocument();

      // Non-owner guest interaction stays local (never calls owner-only card-state PATCH).
      fireEvent.change(screen.getByRole('slider', { name: /Rate/i }), { target: { value: '60' } });
      await waitFor(() => {
        expect(screen.getByRole('slider', { name: /Rate/i })).toHaveValue('60');
      });

      // Read-only viewer clicking sendAction must NOT post to /shared-chats/.../messages.
      fireEvent.click(screen.getByRole('button', { name: 'Apply Rate' }));
      await new Promise((resolve) => setTimeout(resolve, 100));
      expect(apiPostMock).not.toHaveBeenCalled();
      expect(apiPatchMock).not.toHaveBeenCalled();
    } finally {
      gateSpy.mockRestore();
    }
  });

  it('streams live ui_block_patch/fallback events and lets role=chat trigger sendAction', async () => {
    const origRecord = GestureGate.prototype.recordTrustedEvent;
    const gateSpy = vi.spyOn(GestureGate.prototype, 'recordTrustedEvent').mockImplementation(function (
      this: GestureGate,
      _evt,
      now?: number,
    ) {
      return origRecord.call(this, { isTrusted: true }, now);
    });

    const actionSource = `
      export default function ActionWidget() {
        return (
          <Stack>
            <ActionBar
              buttons={[
                { label: "Run Forecast", kind: "send_action", action: "forecast", value: "Q2" },
              ]}
            />
          </Stack>
        );
      }
    `;

    apiGetMock.mockResolvedValue({
      data: {
        id: 'sess-shared-2',
        title: 'Forecast',
        owner: { id: 'u-owner', name: 'Amos' },
        agent: { id: 'a-1', name: 'Assistant' },
        role: 'chat',
        people: [{ name: 'Kofi', role: 'chat' }],
        running: false,
        run_id: null,
        messages: [
          {
            id: 'm-action',
            role: 'assistant',
            content: '```cognitrix-ui id="act"\n' + actionSource + '\n```',
            ui_blocks: [
              {
                block_id: 'act',
                title: 'Actions',
                source: actionSource,
                rev: 1,
                complete: true,
                turn_id: 't-act-1',
              },
            ],
          },
        ],
      },
    });
    apiPostMock.mockResolvedValue({ data: { status: 'started', run_id: 'run-99' } });

    try {
      renderSharedChat('sess-shared-2');

      await waitFor(() => {
        expect(screen.getByRole('button', { name: 'Run Forecast' })).toBeInTheDocument();
      });

      // Writer role triggers POST /shared-chats/:id/messages on sendAction.
      apiGetMock.mockResolvedValue({
        data: {
          id: 'sess-shared-2',
          title: 'Forecast',
          owner: { id: 'u-owner', name: 'Amos' },
          agent: { id: 'a-1', name: 'Assistant' },
          role: 'chat',
          people: [{ name: 'Kofi', role: 'chat' }],
          running: true,
          run_id: 'run-99',
          messages: [
            {
              id: 'm-action',
              role: 'assistant',
              content: '```cognitrix-ui id="act"\n' + actionSource + '\n```',
              ui_blocks: [
                {
                  block_id: 'act',
                  title: 'Actions',
                  source: actionSource,
                  rev: 1,
                  complete: true,
                  turn_id: 't-act-1',
                },
              ],
            },
          ],
        },
      });
      fireEvent.click(screen.getByRole('button', { name: 'Run Forecast' }));
      await waitFor(() => {
        expect(apiPostMock).toHaveBeenCalledWith(
          '/shared-chats/sess-shared-2/messages',
          expect.objectContaining({ message: expect.stringContaining('Run Forecast') }),
        );
      });

      // Live stream emits a Phase 2 UI block patch and renders it via VdomHost.
      expect(capturedOnEvent).not.toBeNull();
      act(() => {
        capturedOnEvent!({ data: { type: 'run_started', run_id: 'run-99' } });
        capturedOnEvent!({
          data: {
            type: 'ui_block_patch',
            block_id: 'live-metric',
            title: 'Live Metric',
            source: 'export default function LiveM() { return <Metric label="Live ARR" value="$1.2M" />; }',
            rev: 1,
            complete: true,
            turn_id: 't-live-99',
          },
        });
      });

      await waitFor(() => {
        expect(screen.getByText('Live ARR')).toBeInTheDocument();
        expect(screen.getByText('$1.2M')).toBeInTheDocument();
      });
    } finally {
      gateSpy.mockRestore();
    }
  });
});
