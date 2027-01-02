import React, { type ReactNode } from 'react';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ARTIFACT_THEME_TOKENS, ArtifactFrame } from '@/components/artifacts/ArtifactFrame';
import { InteractiveStageView } from '@/components/stage/InteractiveStageView';
import StageHost, { type StageHostProps } from '@/components/stage/StageHost';
import StagePane from '@/components/stage/StagePane';
import { SessionProvider, useSession } from '@/context/SessionContext';
import { StageProvider, useStage, type StageContextValue } from '@/context/StageContext';
import { ThemeProvider } from '@/context/ThemeContext';
import { api } from '@/lib/api';
import {
  clearCardStateStoreForTests,
  getCardOverrides,
  setCardStateKey,
} from '@/lib/cardStateStore';
import type { Card } from '@/lib/cards';
import {
  clearInteractiveCardRegistry,
  getInteractiveCard,
  interactiveCardKey,
  registerInteractiveCard,
  renderCardToMarkdown,
  saveCardAsArtifact,
  useInteractiveCard,
} from '@/lib/interactiveCardRegistry';
import { QuickJsWorkerPool, type WorkerLike } from '@/lib/quickjsWorkerPool';
import {
  STAGE_KINDS,
  normalizeStageTarget,
  parseStageFromSearch,
  serializeStageToQuery,
  stageTargetKey,
  stageTargetLabel,
  stageTargetToCanonicalRoute,
} from '@/lib/stage';
import {
  registerUiBlock,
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

vi.mock('@/lib/artifactPages', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/artifactPages')>()),
  frameSrc: (u: string) => u,
}));

const SAMPLE_CARD: Card = {
  id: 'card_budget_1',
  title: 'Q4 Budget Explorer',
  subtitle: 'Interactive scenario',
  blocks: [
    { type: 'text', text: 'Adjust assumptions to inspect runway.' },
    {
      type: 'fields',
      items: [
        { label: 'Runway', value: '18 mo', change: '+2 mo', tone: 'good' },
        { label: 'Burn', value: '$120k', tone: 'neutral' },
      ],
    },
    {
      type: 'table',
      title: 'Breakdown',
      columns: ['Category', 'Amount'],
      rows: [
        ['Engineering', '$80k'],
        ['Infra', '$40k'],
      ],
      numeric: [false, true],
    },
  ],
};

beforeEach(() => {
  clearInteractiveCardRegistry();
  clearCardStateStoreForTests();
  localStorage.clear();
  document.documentElement.classList.remove('dark', 'reduce-motion');
  document.documentElement.removeAttribute('style');
});

afterEach(() => {
  cleanup();
  clearInteractiveCardRegistry();
  resetUiBlockRegistryForTest();
  clearCardStateStoreForTests();
  vi.restoreAllMocks();
  document.documentElement.classList.remove('dark', 'reduce-motion');
  document.documentElement.removeAttribute('style');
});

describe('interactive Stage kind', () => {
  it('includes interactive as the 16th StageKind and normalizes/serializes/parses cleanly', () => {
    expect(STAGE_KINDS).toHaveLength(16);
    expect(STAGE_KINDS).toContain('interactive');

    const normalized = normalizeStageTarget({
      kind: 'interactive',
      cardId: 'card_abc-1.2:x',
      sessionId: 'sess_42',
      title: 'Scenario Planner',
    });
    expect(normalized).toEqual({
      kind: 'interactive',
      cardId: 'card_abc-1.2:x',
      sessionId: 'sess_42',
      title: 'Scenario Planner',
    });

    expect(stageTargetKey(normalized!)).toBe('interactive:card_abc-1.2:x');
    expect(stageTargetLabel(normalized!)).toBe('Scenario Planner');
    expect(stageTargetLabel({ kind: 'interactive', cardId: 'card_1' })).toBe('Interactive View');
    expect(stageTargetLabel({ kind: 'interactive', cardId: 'card_1', title: 'T', label: 'L' })).toBe('L');
    expect(stageTargetToCanonicalRoute(normalized!)).toBeNull();

    const serialized = serializeStageToQuery(normalized!);
    expect(serialized).toEqual({ stage: 'interactive', stage_sub: 'card_abc-1.2:x' });

    const qs = new URLSearchParams({ stage: serialized.stage, stage_sub: serialized.stage_sub! });
    const parsed = parseStageFromSearch(`?${qs.toString()}`);
    expect(parsed).toEqual({
      target: { kind: 'interactive', cardId: 'card_abc-1.2:x' },
      hasParam: true,
      malformed: false,
    });
  });

  it('rejects missing or invalid interactive card IDs', () => {
    expect(normalizeStageTarget({ kind: 'interactive' })).toBeNull();
    expect(normalizeStageTarget({ kind: 'interactive', cardId: '' })).toBeNull();
    expect(normalizeStageTarget({ kind: 'interactive', cardId: '../secret' })).toBeNull();
    expect(normalizeStageTarget({ kind: 'interactive', cardId: 'bad/slash' })).toBeNull();
    expect(normalizeStageTarget({ kind: 'interactive', cardId: 'bad space' })).toBeNull();

    expect(parseStageFromSearch('?stage=interactive')).toEqual({
      target: null,
      hasParam: true,
      malformed: true,
    });
    expect(parseStageFromSearch('?stage=interactive&stage_sub=../escape')).toEqual({
      target: null,
      hasParam: true,
      malformed: true,
    });
    expect(parseStageFromSearch('?stage=interactive&stage_sub=bad/id')).toEqual({
      target: null,
      hasParam: true,
      malformed: true,
    });
    expect(parseStageFromSearch('?stage=interactive:a&stage_sub=b')).toEqual({
      target: null,
      hasParam: true,
      malformed: true,
    });
  });
});

describe('interactiveCardRegistry', () => {
  it('stores cards by sessionId:cardId, notifies subscribers, and isolates sessions', () => {
    expect(interactiveCardKey(undefined, 'c1')).toBe('local:c1');
    expect(interactiveCardKey('sess-1', 'c1')).toBe('sess-1:c1');

    const { result } = renderHook(() => useInteractiveCard('sess-1', SAMPLE_CARD.id));
    expect(result.current).toBeUndefined();

    act(() => {
      registerInteractiveCard('sess-1', SAMPLE_CARD);
    });
    expect(result.current).toEqual(SAMPLE_CARD);
    expect(getInteractiveCard('sess-1', SAMPLE_CARD.id)).toEqual(SAMPLE_CARD);
    expect(getInteractiveCard('sess-2', SAMPLE_CARD.id)).toBeUndefined();

    const updated: Card = { ...SAMPLE_CARD, title: 'Q4 Budget Explorer (Updated)' };
    act(() => {
      registerInteractiveCard('sess-1', updated);
    });
    expect(result.current?.title).toBe('Q4 Budget Explorer (Updated)');
  });

  it('renders clean Markdown snapshots and saves via POST /artifact-pages', async () => {
    const markdown = renderCardToMarkdown(SAMPLE_CARD, { growthRate: 12, scenario: 'base' });
    expect(markdown).toContain('# Q4 Budget Explorer');
    expect(markdown).toContain('_Interactive scenario_');
    expect(markdown).toContain('- **Runway:** 18 mo (+2 mo)');
    expect(markdown).toContain('| Engineering | $80k |');
    expect(markdown).toContain('## Current State');
    expect(markdown).toContain('| growthRate | 12 |');

    const postSpy = vi.spyOn(api, 'post').mockResolvedValueOnce({
      data: { id: 'page-99' },
    } as never);

    const saved = await saveCardAsArtifact(SAMPLE_CARD, { growthRate: 12 });
    expect(postSpy).toHaveBeenCalledWith('/artifact-pages', {
      title: 'Q4 Budget Explorer',
      format: 'markdown',
      content: expect.stringContaining('# Q4 Budget Explorer'),
    });
    expect(saved).toEqual({ id: 'page-99', title: 'Q4 Budget Explorer' });
  });
});

describe('InteractiveStageView, StageHost, and StagePane', () => {
  it('renders empty state when missing and renders registered card + Save as Artifact inside cui-container', async () => {
    const { rerender } = render(
      React.createElement(InteractiveStageView, {
        target: { kind: 'interactive', cardId: SAMPLE_CARD.id, sessionId: 'sess-9' },
      }),
    );
    expect(screen.getByTestId('interactive-stage-empty')).toBeInTheDocument();

    act(() => {
      registerInteractiveCard('sess-9', SAMPLE_CARD);
    });
    rerender(
      React.createElement(InteractiveStageView, {
        target: { kind: 'interactive', cardId: SAMPLE_CARD.id, sessionId: 'sess-9' },
      }),
    );

    const view = screen.getByTestId('interactive-stage-view');
    const container = view.querySelector('.cui-container') as HTMLElement | null;
    expect(container).not.toBeNull();
    expect(container?.style.containerType).toBe('inline-size');
    expect(screen.getByTestId('info-card')).toBeInTheDocument();

    const postSpy = vi.spyOn(api, 'post').mockResolvedValueOnce({
      data: { id: 'art-55', title: 'Q4 Budget Explorer' },
    } as never);

    fireEvent.click(screen.getByRole('button', { name: 'Save as Artifact' }));
    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith('/artifact-pages', expect.objectContaining({
        title: 'Q4 Budget Explorer',
        format: 'markdown',
      }));
    });
    expect(await screen.findByText('Saved as Artifact')).toBeInTheDocument();
  });

  it('mounts InteractiveStageView via StageHost and wraps StagePane content in cui-container', async () => {
    Object.defineProperty(window, 'innerWidth', { configurable: true, writable: true, value: 1280 });
    registerInteractiveCard('sess-pane', SAMPLE_CARD);

    const ctxRef: { current: StageContextValue | null } = { current: null };
    function Harness() {
      ctxRef.current = useStage();
      return React.createElement(StagePane);
    }

    render(
      React.createElement(
        MemoryRouter,
        { initialEntries: ['/home'], future: { v7_startTransition: true, v7_relativeSplatPath: true } },
        React.createElement(StageProvider, null, React.createElement(Harness)),
      ),
    );

    act(() => {
      ctxRef.current!.openStage({
        kind: 'interactive',
        cardId: SAMPLE_CARD.id,
        sessionId: 'sess-pane',
        title: SAMPLE_CARD.title,
      });
    });

    expect(await screen.findByTestId('interactive-stage-view', {}, { timeout: 5000 })).toBeInTheDocument();
    const stageAside = document.getElementById('dynamic-stage');
    const paneWrapper = stageAside?.querySelector(':scope > .cui-container') as HTMLElement | null;
    expect(paneWrapper).not.toBeNull();
    expect(paneWrapper?.style.containerType).toBe('inline-size');

    // Direct StageHost override also resolves interactive target.
    render(
      React.createElement(
        MemoryRouter,
        { initialEntries: ['/home'], future: { v7_startTransition: true, v7_relativeSplatPath: true } },
        React.createElement(
          StageProvider,
          null,
          React.createElement<StageHostProps>(StageHost, {
            target: { kind: 'interactive', cardId: SAMPLE_CARD.id, sessionId: 'sess-pane' },
          }),
        ),
      ),
    );
    expect((await screen.findAllByTestId('interactive-stage-view', {}, { timeout: 5000 })).length).toBeGreaterThanOrEqual(2);
  });
});

describe('ArtifactFrame full CSS token theme bridge', () => {
  it('posts resolved CSS custom property tokens + reduceMotion on ready and on documentElement mutations', async () => {
    localStorage.setItem('darkMode', 'false');
    document.documentElement.style.setProperty('--bg', '#f7f7f4');
    document.documentElement.style.setProperty('--accent', '#c6f24e');
    document.documentElement.style.setProperty('--font-ui', 'Space Grotesk, sans-serif');
    document.documentElement.style.setProperty('--chart-1', '#336699');

    let reduced = true;
    const matchMediaSpy = vi.spyOn(window, 'matchMedia').mockImplementation((query: string) => ({
      matches: query === '(prefers-reduced-motion: reduce)' ? reduced : false,
      media: query,
      onchange: null,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }) as unknown as MediaQueryList);

    render(
      React.createElement(
        ThemeProvider,
        null,
        React.createElement(ArtifactFrame, {
          url: '/api/v1/artifact-frame/tok',
          title: 'Token bridge frame',
        }),
      ),
    );

    const iframe = screen.getByTitle('Token bridge frame') as HTMLIFrameElement;
    const win = iframe.contentWindow!;
    const posted: Array<Record<string, unknown>> = [];
    vi.spyOn(win, 'postMessage').mockImplementation((msg: unknown) => {
      posted.push(msg as Record<string, unknown>);
    });

    act(() => {
      window.dispatchEvent(
        new MessageEvent('message', { data: { cognitrix: 1, type: 'ready' }, source: win }),
      );
    });

    const themeMsg = posted.find((m) => m.type === 'theme');
    expect(themeMsg).toBeDefined();
    expect(themeMsg?.cognitrix).toBe(1);
    expect(themeMsg?.theme).toBe('light');
    expect(themeMsg?.reduceMotion).toBe(true);
    const tokens = themeMsg?.tokens as Record<string, string>;
    for (const tokenName of ARTIFACT_THEME_TOKENS) {
      expect(tokens).toHaveProperty(tokenName);
    }
    expect(tokens['--bg']).toBe('#f7f7f4');
    expect(tokens['--accent']).toBe('#c6f24e');
    expect(tokens['--font-ui']).toBe('Space Grotesk, sans-serif');
    expect(tokens['--chart-1']).toBe('#336699');

    // Mutating style / class on document.documentElement re-posts updated tokens & reduceMotion.
    posted.length = 0;
    reduced = false;
    act(() => {
      document.documentElement.style.setProperty('--accent', '#ff5500');
    });

    await waitFor(() => {
      const updatedMsg = posted.find((m) => m.type === 'theme');
      expect(updatedMsg).toBeDefined();
      expect((updatedMsg?.tokens as Record<string, string>)['--accent']).toBe('#ff5500');
      expect(updatedMsg?.reduceMotion).toBe(false);
    });

    // Adding reduce-motion class on <html> flips reduceMotion to true and re-posts.
    posted.length = 0;
    act(() => {
      document.documentElement.classList.add('reduce-motion');
    });

    await waitFor(() => {
      const classMsg = posted.find((m) => m.type === 'theme');
      expect(classMsg).toBeDefined();
      expect(classMsg?.reduceMotion).toBe(true);
    });

    matchMediaSpy.mockRestore();
  });
});

describe('SessionContext card_delta handling', () => {
  function wrapper({ children }: { children: ReactNode }) {
    return React.createElement(SessionProvider, null, children);
  }

  it('patches the running show_card tool in-place (preserving message id) and registers the card', () => {
    const { result } = renderHook(() => useSession(), { wrapper });

    act(() => {
      result.current.addToolCall('Show_Card', { id: 'call_card_1' });
    });

    const initialMessageId = result.current.messages[0].id;
    expect(result.current.messages[0].tools?.[0].status).toBe('running');
    expect(result.current.messages[0].tools?.[0].card).toBeUndefined();

    act(() => {
      result.current.applyCardDelta({
        type: 'card_delta',
        tool_call_id: 'call_card_1',
        session_id: 'sess-delta',
        card: SAMPLE_CARD,
        seq: 1,
      });
    });

    expect(result.current.messages[0].id).toBe(initialMessageId);
    expect(result.current.messages[0].tools?.[0].status).toBe('running');
    expect(result.current.messages[0].tools?.[0].card).toEqual(SAMPLE_CARD);
    expect(getInteractiveCard('sess-delta', SAMPLE_CARD.id)).toEqual(SAMPLE_CARD);

    // Subsequent delta updates the card in-place without changing message id.
    const nextCard: Card = { ...SAMPLE_CARD, title: 'Q4 Budget Explorer v2' };
    act(() => {
      result.current.applyCardDelta({
        type: 'card_delta',
        tool_call_id: 'call_card_1',
        session_id: 'sess-delta',
        card: nextCard,
        seq: 2,
      });
    });

    expect(result.current.messages[0].id).toBe(initialMessageId);
    expect(result.current.messages[0].tools?.[0].card?.title).toBe('Q4 Budget Explorer v2');
    expect(getInteractiveCard('sess-delta', SAMPLE_CARD.id)?.title).toBe('Q4 Budget Explorer v2');

    // Once resolved, stale card_delta does not overwrite the completed tool entry.
    const finalCard: Card = { ...SAMPLE_CARD, title: 'Q4 Budget Final' };
    act(() => {
      result.current.resolveToolCall('Show_Card', 'done', {
        id: 'call_card_1',
        sessionId: 'sess-delta',
        card: finalCard,
      });
      result.current.applyCardDelta({
        type: 'card_delta',
        tool_call_id: 'call_card_1',
        session_id: 'sess-delta',
        card: { ...SAMPLE_CARD, title: 'Stale Delta' },
        seq: 1,
      });
    });

    expect(result.current.messages[0].tools?.[0].status).toBe('done');
    expect(result.current.messages[0].tools?.[0].card?.title).toBe('Q4 Budget Final');
    expect(getInteractiveCard('sess-delta', SAMPLE_CARD.id)?.title).toBe('Q4 Budget Final');
  });

  it('synthesizes a running show_card chip when card_delta arrives before tool started and deduplicates addToolCall in-place (FE-1)', () => {
    const { result } = renderHook(() => useSession(), { wrapper });

    act(() => {
      result.current.applyCardDelta({
        type: 'card_delta',
        tool_call_id: 'call_early_1',
        session_id: 'sess-early',
        card: SAMPLE_CARD,
        seq: 1,
      });
    });

    expect(result.current.messages).toHaveLength(1);
    expect(result.current.messages[0].tools).toHaveLength(1);
    expect(result.current.messages[0].tools?.[0]).toMatchObject({
      id: 'call_early_1',
      name: 'show_card',
      status: 'running',
      card: SAMPLE_CARD,
    });
    const rowId = result.current.messages[0].id;

    // Subsequent addToolCall with matching id updates the chip in-place, preserving streamed card
    act(() => {
      result.current.addToolCall('Show_Card', { id: 'call_early_1', params: '{"title":"Q4"}' });
    });

    expect(result.current.messages).toHaveLength(1);
    expect(result.current.messages[0].id).toBe(rowId);
    expect(result.current.messages[0].tools).toHaveLength(1);
    expect(result.current.messages[0].tools?.[0]).toMatchObject({
      id: 'call_early_1',
      name: 'Show_Card',
      status: 'running',
      params: '{"title":"Q4"}',
      card: SAMPLE_CARD,
    });
  });

  it('enforces seq monotonicity, settles tools on stop/fail without registry overwrite, and migrates state on card.id flip (FE-2, FE-4)', () => {
    const { result } = renderHook(() => useSession(), { wrapper });

    // Out-of-order and duplicate seq dropped
    act(() => {
      result.current.applyCardDelta({
        type: 'card_delta',
        tool_call_id: 'call_seq_1',
        session_id: 'sess-seq',
        card: { ...SAMPLE_CARD, id: 'tmp-card-id', title: 'Seq 2' },
        seq: 2,
      });
      result.current.applyCardDelta({
        type: 'card_delta',
        tool_call_id: 'call_seq_1',
        session_id: 'sess-seq',
        card: { ...SAMPLE_CARD, id: 'tmp-card-id', title: 'Stale Seq 1' },
        seq: 1,
      });
      result.current.applyCardDelta({
        type: 'card_delta',
        tool_call_id: 'call_seq_1',
        session_id: 'sess-seq',
        card: { ...SAMPLE_CARD, id: 'tmp-card-id', title: 'Dup Seq 2' },
        seq: 2,
      });
    });

    expect(result.current.messages[0].tools?.[0].card?.title).toBe('Seq 2');
    expect(getInteractiveCard('sess-seq', 'tmp-card-id')?.title).toBe('Seq 2');

    // User edits card state under tmp-card-id, then resolveToolCall flips to final-card-id
    setCardStateKey('sess-seq', 'tmp-card-id', 'qty', 9);
    act(() => {
      result.current.resolveToolCall('show_card', 'done', {
        id: 'call_seq_1',
        sessionId: 'sess-seq',
        card: { ...SAMPLE_CARD, id: 'final-card-id', title: 'Final Card' },
      });
    });

    expect(getCardOverrides('sess-seq', 'tmp-card-id')).toEqual({});
    expect(getCardOverrides('sess-seq', 'final-card-id')).toEqual({ qty: 9 });
    expect(getInteractiveCard('sess-seq', 'tmp-card-id')).toBeUndefined();
    expect(getInteractiveCard('sess-seq', 'final-card-id')?.title).toBe('Final Card');

    // stopRunningTools and failRunningTools settle running tool IDs so late deltas are ignored
    act(() => {
      result.current.applyCardDelta({
        type: 'card_delta',
        tool_call_id: 'call_stop_1',
        session_id: 'sess-stop',
        card: { ...SAMPLE_CARD, id: 'stop-card', title: 'Before Stop' },
        seq: 1,
      });
      result.current.stopRunningTools();
      result.current.applyCardDelta({
        type: 'card_delta',
        tool_call_id: 'call_stop_1',
        session_id: 'sess-stop',
        card: { ...SAMPLE_CARD, id: 'stop-card', title: 'After Stop Stale' },
        seq: 2,
      });
    });

    expect(getInteractiveCard('sess-stop', 'stop-card')?.title).toBe('Before Stop');

    act(() => {
      result.current.applyCardDelta({
        type: 'card_delta',
        tool_call_id: 'call_fail_1',
        session_id: 'sess-fail',
        card: { ...SAMPLE_CARD, id: 'fail-card', title: 'Before Fail' },
        seq: 1,
      });
      result.current.failRunningTools('Network error');
      result.current.applyCardDelta({
        type: 'card_delta',
        tool_call_id: 'call_fail_1',
        session_id: 'sess-fail',
        card: { ...SAMPLE_CARD, id: 'fail-card', title: 'After Fail Stale' },
        seq: 2,
      });
    });

    expect(getInteractiveCard('sess-fail', 'fail-card')?.title).toBe('Before Fail');
  });
});

describe('FE-5 InteractiveStageView loading indicator & save race guard + FE-8 ArtifactFrame guards', () => {
  it('shows loading indicator while chat history is loading and guards async save across card switches (FE-5)', async () => {
    const ctxRef: { current: StageContextValue | null } = { current: null };
    const cardA: Card = { ...SAMPLE_CARD, id: 'card_a', title: 'Card A' };
    const cardB: Card = { ...SAMPLE_CARD, id: 'card_b', title: 'Card B' };
    registerInteractiveCard('sess-fe5', cardA);
    registerInteractiveCard('sess-fe5', cardB);

    function Harness({ loadingHistory, cardId }: { loadingHistory: boolean; cardId: string }) {
      const stage = useStage();
      ctxRef.current = stage;
      const registerChatSlots = stage.registerChatSlots;
      React.useEffect(() => {
        return registerChatSlots({ sessionId: 'sess-fe5', loadingHistory });
      }, [registerChatSlots, loadingHistory]);
      return React.createElement<StageHostProps>(StageHost, {
        target: { kind: 'interactive', cardId, sessionId: 'sess-fe5' },
      });
    }

    const { rerender } = render(
      React.createElement(
        MemoryRouter,
        { initialEntries: ['/home'], future: { v7_startTransition: true, v7_relativeSplatPath: true } },
        React.createElement(StageProvider, null, React.createElement(Harness, { loadingHistory: true, cardId: 'unloaded_card' })),
      ),
    );

    expect(await screen.findByTestId('interactive-stage-loading', {}, { timeout: 5000 })).toBeInTheDocument();

    rerender(
      React.createElement(
        MemoryRouter,
        { initialEntries: ['/home'], future: { v7_startTransition: true, v7_relativeSplatPath: true } },
        React.createElement(StageProvider, null, React.createElement(Harness, { loadingHistory: false, cardId: 'unloaded_card' })),
      ),
    );
    expect(await screen.findByTestId('interactive-stage-empty')).toBeInTheDocument();

    // Switch to Card A, start async save, switch to Card B before it resolves -> must NOT leak saved badge or open artifact
    let resolveSave!: (val: unknown) => void;
    vi.spyOn(api, 'post').mockImplementationOnce(
      () => new Promise((resolve) => { resolveSave = resolve; }) as never,
    );

    rerender(
      React.createElement(
        MemoryRouter,
        { initialEntries: ['/home'], future: { v7_startTransition: true, v7_relativeSplatPath: true } },
        React.createElement(StageProvider, null, React.createElement(Harness, { loadingHistory: false, cardId: 'card_a' })),
      ),
    );
    const saveBtn = await screen.findByRole('button', { name: 'Save as Artifact' });
    fireEvent.click(saveBtn);

    // Switch to Card B while Card A save is still pending
    rerender(
      React.createElement(
        MemoryRouter,
        { initialEntries: ['/home'], future: { v7_startTransition: true, v7_relativeSplatPath: true } },
        React.createElement(StageProvider, null, React.createElement(Harness, { loadingHistory: false, cardId: 'card_b' })),
      ),
    );
    expect(await screen.findByRole('heading', { name: 'Card B' })).toBeInTheDocument();

    resolveSave({ data: { id: 'art-stale', title: 'Card A' } });
    await Promise.resolve();
    await Promise.resolve();

    expect(screen.queryByText('Saved as Artifact')).toBeNull();
    expect(ctxRef.current?.activeTarget).toBeNull();
  });

  it('ignores ArtifactFrame messages with null source, non-object data, or non-string id/kind (FE-8)', () => {
    render(
      React.createElement(
        ThemeProvider,
        null,
        React.createElement(ArtifactFrame, {
          url: '/api/v1/artifact-frame/guard',
          title: 'Guarded frame',
        }),
      ),
    );

    const iframe = screen.getByTitle('Guarded frame') as HTMLIFrameElement;
    const win = iframe.contentWindow!;
    const postSpy = vi.spyOn(win, 'postMessage');

    // Null source, primitive data, non-string kind/id must all be ignored without throwing
    act(() => {
      window.dispatchEvent(new MessageEvent('message', { data: { cognitrix: 1, type: 'ready' }, source: null }));
      window.dispatchEvent(new MessageEvent('message', { data: 'not-an-object', source: win }));
      window.dispatchEvent(new MessageEvent('message', { data: null, source: win }));
      window.dispatchEvent(new MessageEvent('message', { data: { cognitrix: 1, type: 'call', id: '1', kind: 12345 }, source: win }));
      window.dispatchEvent(new MessageEvent('message', { data: { cognitrix: 1, type: 'call', id: 99, kind: 'download' }, source: win }));
    });

    expect(postSpy).not.toHaveBeenCalled();
  });
});

describe('Phase 2 uiBlockId Stage integration', () => {
  it('normalizes, serializes, parses, and validates interactive uiBlockId targets without breaking cardId targets', () => {
    const normalized = normalizeStageTarget({
      kind: 'interactive',
      uiBlockId: 'budget-ui_1.2',
      sessionId: 'sess-ui',
      title: 'Budget Explorer',
    });
    expect(normalized).toEqual({
      kind: 'interactive',
      uiBlockId: 'budget-ui_1.2',
      sessionId: 'sess-ui',
      title: 'Budget Explorer',
    });
    expect(stageTargetKey(normalized!)).toBe('interactive:ui:budget-ui_1.2');
    expect(stageTargetLabel(normalized!)).toBe('Budget Explorer');

    const serialized = serializeStageToQuery(normalized!);
    expect(serialized).toEqual({ stage: 'interactive:ui', stage_sub: 'budget-ui_1.2' });

    const qs = new URLSearchParams({ stage: serialized.stage, stage_sub: serialized.stage_sub! });
    expect(parseStageFromSearch(`?${qs.toString()}`)).toEqual({
      target: { kind: 'interactive', uiBlockId: 'budget-ui_1.2' },
      hasParam: true,
      malformed: false,
    });

    // Reject traversal / invalid uiBlockId
    expect(normalizeStageTarget({ kind: 'interactive', uiBlockId: '../secret' })).toBeNull();
    expect(normalizeStageTarget({ kind: 'interactive', cardId: 'ok', uiBlockId: '../secret' })).toBeNull();
    expect(parseStageFromSearch('?stage=interactive:ui')).toEqual({
      target: null,
      hasParam: true,
      malformed: true,
    });
    expect(parseStageFromSearch('?stage=interactive:ui&stage_sub=../escape')).toEqual({
      target: null,
      hasParam: true,
      malformed: true,
    });
  });

  it('renders Phase 2 uiBlock via VdomHost in InteractiveStageView with shared QuickJS state and Save as Artifact', async () => {
    const pool = new QuickJsWorkerPool({ workerFactory: () => createRealQuickJsTestWorker() });
    setSharedQuickJsWorkerPoolForTest(pool);

    const source = `
      export default function StageApp() {
        const [rate, setRate] = useState(15);
        return (
          <Stack gap="md">
            <Metric label="Growth" value={rate} unit="%" />
            <Slider label="Rate" min={0} max={100} value={rate} onChange={setRate} />
          </Stack>
        );
      }
    `;

    registerUiBlock({
      blockId: 'stage-blk-1',
      sessionId: 'sess-stage-ui',
      title: 'Stage Live Widget',
      source,
      rev: 2,
      complete: true,
      stateSnapshot: { 'root#0': 65 },
    });

    try {
      render(
        React.createElement(InteractiveStageView, {
          target: {
            kind: 'interactive',
            uiBlockId: 'stage-blk-1',
            sessionId: 'sess-stage-ui',
            title: 'Stage Live Widget',
          },
        }),
      );

      expect(screen.getByTestId('interactive-stage-view')).toBeInTheDocument();
      await waitFor(() => {
        expect(screen.getByText('Growth')).toBeInTheDocument();
        expect(screen.getAllByText('65').length).toBeGreaterThanOrEqual(1);
      });

      const host = screen.getByTestId('vdom-host');
      expect(host).toHaveAttribute('data-layout-mode', 'stage');

      const postSpy = vi.spyOn(api, 'post').mockResolvedValueOnce({
        data: { id: 'art-ui-88', title: 'Stage Live Widget' },
      } as never);

      // Save as Artifact in InteractiveStageView header
      const saveButtons = screen.getAllByRole('button', { name: 'Save as Artifact' });
      fireEvent.click(saveButtons[0]);

      await waitFor(() => {
        expect(postSpy).toHaveBeenCalledWith(
          '/artifact-pages',
          expect.objectContaining({
            title: 'Stage Live Widget',
            format: 'markdown',
            content: expect.stringContaining('65'),
          }),
        );
      });
      expect(await screen.findByText('Saved as Artifact')).toBeInTheDocument();
    } finally {
      pool.dispose();
    }
  });
});

describe('Phase 2 turn-scoped uiBlock Stage targets (H2)', () => {
  it('keeps uiBlockScope on interactive targets and gives each turn its own Stage key', () => {
    const turnA = normalizeStageTarget({
      kind: 'interactive',
      uiBlockId: 'ui-block-1',
      uiBlockScope: 'tturna',
      sessionId: 'sess-ui',
    });
    const turnB = normalizeStageTarget({
      kind: 'interactive',
      uiBlockId: 'ui-block-1',
      ui_block_scope: 'tturnb',
      sessionId: 'sess-ui',
    });
    expect(turnA).toEqual({ kind: 'interactive', uiBlockId: 'ui-block-1', uiBlockScope: 'tturna', sessionId: 'sess-ui' });
    expect(turnB).toMatchObject({ uiBlockScope: 'tturnb' });
    expect(stageTargetKey(turnA!)).toBe('interactive:ui:tturna/ui-block-1');
    expect(stageTargetKey(turnA!)).not.toBe(stageTargetKey(turnB!));
    // Unscoped targets keep their existing key; an unsafe scope is rejected.
    expect(stageTargetKey(normalizeStageTarget({ kind: 'interactive', uiBlockId: 'ui-block-1' })!)).toBe(
      'interactive:ui:ui-block-1',
    );
    expect(
      normalizeStageTarget({ kind: 'interactive', uiBlockId: 'ui-block-1', uiBlockScope: '../escape' }),
    ).toBeNull();

    // URL serialization & parsing preserve uiBlockScope across reloads and reject malformed scopes.
    const serializedScoped = serializeStageToQuery(turnA!);
    expect(serializedScoped).toEqual({ stage: 'interactive:ui:tturna', stage_sub: 'ui-block-1' });
    const scopedQs = new URLSearchParams({
      stage: serializedScoped.stage,
      stage_sub: serializedScoped.stage_sub!,
    });
    expect(parseStageFromSearch(`?${scopedQs.toString()}`)).toEqual({
      target: { kind: 'interactive', uiBlockId: 'ui-block-1', uiBlockScope: 'tturna' },
      hasParam: true,
      malformed: false,
    });
    expect(parseStageFromSearch('?stage=interactive:ui:&stage_sub=ui-block-1')).toEqual({
      target: null,
      hasParam: true,
      malformed: true,
    });
    expect(parseStageFromSearch('?stage=interactive:ui:../bad&stage_sub=ui-block-1')).toEqual({
      target: null,
      hasParam: true,
      malformed: true,
    });
  });

  it('renders the Stage record of the originating turn when two turns both emitted ui-block-1', async () => {
    const pool = new QuickJsWorkerPool({ workerFactory: () => createRealQuickJsTestWorker() });
    setSharedQuickJsWorkerPoolForTest(pool);
    const source = `
      export default function StageApp() {
        const [rate, setRate] = useState(15);
        return (
          <Stack gap="md">
            <Metric label="Growth" value={rate} unit="%" />
            <Slider label="Rate" min={0} max={100} value={rate} onChange={setRate} />
          </Stack>
        );
      }
    `;
    registerUiBlock({
      blockId: 'ui-block-1', sessionId: 'sess-turns', scope: 'tturna', title: 'Turn A',
      source, rev: 1, complete: true, stateSnapshot: { 'root#0': 65 },
    });
    registerUiBlock({
      blockId: 'ui-block-1', sessionId: 'sess-turns', scope: 'tturnb', title: 'Turn B',
      source, rev: 1, complete: true, stateSnapshot: { 'root#0': 20 },
    });

    try {
      const { unmount } = render(
        React.createElement(InteractiveStageView, {
          target: { kind: 'interactive', uiBlockId: 'ui-block-1', uiBlockScope: 'tturna', sessionId: 'sess-turns' },
        }),
      );
      await waitFor(() => {
        expect(screen.getByRole('slider', { name: /Rate/i })).toHaveValue('65');
      });
      unmount();

      render(
        React.createElement(InteractiveStageView, {
          target: { kind: 'interactive', uiBlockId: 'ui-block-1', uiBlockScope: 'tturnb', sessionId: 'sess-turns' },
        }),
      );
      await waitFor(() => {
        expect(screen.getByRole('slider', { name: /Rate/i })).toHaveValue('20');
      });
      expect(getCardOverrides('sess-turns', uiBlockCardStateId('ui-block-1', 'tturna'))).toEqual({ 'root#0': 65 });
      expect(getCardOverrides('sess-turns', uiBlockCardStateId('ui-block-1', 'tturnb'))).toEqual({ 'root#0': 20 });
    } finally {
      pool.dispose();
    }
  });
});
