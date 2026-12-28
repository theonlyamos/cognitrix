import React, { type ReactNode } from 'react';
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
import {
  STAGE_KINDS,
  normalizeStageTarget,
  parseStageFromSearch,
  serializeStageToQuery,
  stageTargetKey,
  stageTargetLabel,
  stageTargetToCanonicalRoute,
} from '@/lib/stage';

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
  localStorage.clear();
  document.documentElement.classList.remove('dark', 'reduce-motion');
  document.documentElement.removeAttribute('style');
});

afterEach(() => {
  cleanup();
  clearInteractiveCardRegistry();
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
});
