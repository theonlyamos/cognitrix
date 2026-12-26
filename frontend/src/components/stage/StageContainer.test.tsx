import { useEffect, useRef } from 'react';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { StageProvider, useStage, type StageContextValue } from '@/context/StageContext';
import type { StageTarget } from '@/lib/stage';
import { stageSwarmsSignature, type Swarm } from '@/lib/swarms';
import StageHost from '@/components/stage/StageHost';
import StagePane from '@/components/stage/StagePane';
import MobileStageSheet from '@/components/stage/MobileStageSheet';

// jsdom has no PointerEvent: without it pointer events lose their button and coordinates.
if (typeof window !== 'undefined' && !('PointerEvent' in window)) {
  class FakePointerEvent extends MouseEvent {
    pointerId: number;
    pointerType: string;
    constructor(type: string, init: PointerEventInit = {}) {
      super(type, init);
      this.pointerId = init.pointerId ?? 1;
      this.pointerType = init.pointerType ?? 'mouse';
    }
  }
  Object.assign(window, { PointerEvent: FakePointerEvent });
}

const mockCrashState = { shouldThrow: false };

vi.mock('@/components/artifacts/ArtifactViewer', () => ({
  ArtifactViewer: (props: Record<string, unknown>) => (
    <div data-testid="mock-artifact-viewer" data-props={JSON.stringify({ pageId: props.pageId, variant: props.variant, initialThread: props.initialThread })} />
  ),
}));

vi.mock('@/components/files/FileViewer', () => ({
  FileViewer: (props: Record<string, unknown>) => (
    <div data-testid="mock-file-viewer" data-props={JSON.stringify({ fileId: props.fileId, hasQuote: Boolean(props.onQuote) })} />
  ),
}));

vi.mock('@/components/appviews/AppViewPanel', () => ({
  AppViewPanel: (props: Record<string, unknown>) => (
    <div data-testid="mock-app-view-panel" data-props={JSON.stringify({ viewId: props.viewId, hasSend: Boolean(props.onSendMessage) })} />
  ),
}));

vi.mock('@/components/ComputerPanel', () => ({
  ComputerPanel: (props: Record<string, unknown>) => (
    <div
      data-testid="mock-computer-panel"
      data-props={JSON.stringify({
        agents: props.agents,
        focusAgentId: props.focusAgentId,
        requestedDesktop: props.requestedDesktop,
      })}
    />
  ),
}));

vi.mock('@/pages/Settings', () => ({
  default: (props: Record<string, unknown>) => {
    if (mockCrashState.shouldThrow) {
      throw new Error('Boom in Settings');
    }
    return <div data-testid="mock-settings" data-props={JSON.stringify(props)} />;
  },
}));

vi.mock('@/pages/TaskDetail', () => ({
  default: (props: Record<string, unknown>) => (
    <div data-testid="mock-task-detail" data-props={JSON.stringify(props)} />
  ),
}));

vi.mock('@/pages/Tasks', () => ({
  default: (props: Record<string, unknown>) => (
    <div data-testid="mock-tasks" data-props={JSON.stringify(props)} />
  ),
}));

vi.mock('@/pages/Swarms', () => ({
  default: (props: Record<string, unknown>) => (
    <div data-testid="mock-swarms" data-props={JSON.stringify(props)} />
  ),
}));

vi.mock('@/pages/ProjectDetail', () => ({
  default: (props: Record<string, unknown>) => (
    <div data-testid="mock-project-detail" data-props={JSON.stringify(props)} />
  ),
}));

vi.mock('@/pages/Projects', () => ({
  default: (props: Record<string, unknown>) => (
    <div data-testid="mock-projects" data-props={JSON.stringify(props)} />
  ),
}));

vi.mock('@/pages/Inbox', () => ({
  default: (props: Record<string, unknown>) => (
    <div data-testid="mock-inbox" data-props={JSON.stringify(props)} />
  ),
}));

vi.mock('@/pages/AgentDetail', () => ({
  default: (props: Record<string, unknown>) => (
    <div data-testid="mock-agent-detail" data-props={JSON.stringify(props)} />
  ),
}));

vi.mock('@/pages/Agents', () => ({
  default: (props: Record<string, unknown>) => (
    <div data-testid="mock-agents" data-props={JSON.stringify(props)} />
  ),
}));

vi.mock('@/pages/AppDetail', () => ({
  default: (props: Record<string, unknown>) => (
    <div data-testid="mock-app-detail" data-props={JSON.stringify(props)} />
  ),
}));

vi.mock('@/pages/Apps', () => ({
  default: (props: Record<string, unknown>) => (
    <div data-testid="mock-apps" data-props={JSON.stringify(props)} />
  ),
}));

vi.mock('@/pages/Meetings', () => ({
  default: (props: Record<string, unknown>) => (
    <div data-testid="mock-meetings" data-props={JSON.stringify(props)} />
  ),
}));

vi.mock('@/pages/Board', () => ({
  default: (props: Record<string, unknown>) => (
    <div data-testid="mock-board" data-props={JSON.stringify(props)} />
  ),
}));

vi.mock('@/pages/ArenaMatch', () => ({
  default: (props: Record<string, unknown>) => (
    <div data-testid="mock-arena-match" data-props={JSON.stringify(props)} />
  ),
}));

vi.mock('@/pages/Arena', () => ({
  default: (props: Record<string, unknown>) => (
    <div data-testid="mock-arena" data-props={JSON.stringify(props)} />
  ),
}));

function setViewportWidth(width: number) {
  Object.defineProperty(window, 'innerWidth', {
    configurable: true,
    writable: true,
    value: width,
  });
}

function mountChrome(options: { width?: number; popout?: boolean; initialPath?: string } = {}) {
  setViewportWidth(options.width ?? 1280);
  const ctxRef: { current: StageContextValue | null } = { current: null };
  const locRef: { current: { pathname: string; search: string; hash: string } | null } = {
    current: null,
  };

  function Harness() {
    ctxRef.current = useStage();
    const loc = useLocation();
    locRef.current = { pathname: loc.pathname, search: loc.search, hash: loc.hash };
    return (
      <>
        <StagePane popout={options.popout} />
        <MobileStageSheet />
      </>
    );
  }

  const view = render(
    <MemoryRouter
      initialEntries={[options.initialPath ?? '/home']}
      future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
    >
      <StageProvider>
        <Harness />
      </StageProvider>
    </MemoryRouter>,
  );

  return {
    get stage() {
      return ctxRef.current!;
    },
    get location() {
      return locRef.current!;
    },
    ...view,
  };
}

describe('StageHost', () => {
  beforeEach(() => {
    localStorage.clear();
    mockCrashState.shouldThrow = false;
    setViewportWidth(1280);
  });

  afterEach(() => {
    mockCrashState.shouldThrow = false;
    vi.restoreAllMocks();
  });

  it('mounts all 15 StageKind targets with matching embedded props', async () => {
    const cases: Array<{
      target: StageTarget;
      testId: string;
      expected: Record<string, unknown>;
    }> = [
      {
        target: { kind: 'artifact', id: 'art-1', threadId: 'thr-2' },
        testId: 'mock-artifact-viewer',
        expected: { pageId: 'art-1', variant: 'panel', initialThread: 'thr-2' },
      },
      {
        target: { kind: 'hosted_app', id: 'app-7' },
        testId: 'mock-app-detail',
        expected: { embedded: true, appId: 'app-7' },
      },
      {
        target: { kind: 'hosted_app', tab: 'pages' },
        testId: 'mock-apps',
        expected: { embedded: true, initialTab: 'pages' },
      },
      {
        target: { kind: 'hosted_app', id: 'view-3', source: 'mcp_view' },
        testId: 'mock-app-view-panel',
        expected: { viewId: 'view-3', hasSend: false },
      },
      {
        target: { kind: 'computer', desktop: 'desk-1' },
        testId: 'mock-computer-panel',
        expected: { agents: [], focusAgentId: '', requestedDesktop: 'desk-1' },
      },
      {
        target: { kind: 'settings', section: 'models', anchor: 'keys', highlightKeys: ['openai'] },
        testId: 'mock-settings',
        expected: { embedded: true, initialSection: 'models', anchor: 'keys', highlightKeys: ['openai'] },
      },
      {
        target: { kind: 'task', id: 't-1', runId: 'r-9' },
        testId: 'mock-task-detail',
        expected: { embedded: true, taskId: 't-1', runId: 'r-9' },
      },
      {
        target: { kind: 'task', filter: 'scheduled' },
        testId: 'mock-tasks',
        expected: { embedded: true, initialFilter: 'scheduled' },
      },
      {
        target: { kind: 'swarm', id: 'sw-1', workerName: 'coder' },
        testId: 'mock-swarms',
        expected: { embedded: true, swarmId: 'sw-1', workerName: 'coder' },
      },
      {
        target: { kind: 'project', id: 'p-1', tab: 'tasks' },
        testId: 'mock-project-detail',
        expected: { embedded: true, projectId: 'p-1', initialTab: 'tasks' },
      },
      {
        target: { kind: 'project' },
        testId: 'mock-projects',
        expected: { embedded: true },
      },
      {
        target: { kind: 'inbox', tab: 'recent', itemId: 'inb-4' },
        testId: 'mock-inbox',
        expected: { embedded: true, initialTab: 'recent', itemId: 'inb-4' },
      },
      {
        target: { kind: 'usage', focus: 'limits' },
        testId: 'mock-settings',
        expected: { embedded: true, initialSection: 'usage', anchor: 'limits' },
      },
      {
        target: { kind: 'connections', subtab: 'channels' },
        testId: 'mock-settings',
        expected: { embedded: true, initialSection: 'apps', anchor: 'chat-apps' },
      },
      {
        target: { kind: 'connections', subtab: 'email' },
        testId: 'mock-settings',
        expected: { embedded: true, initialSection: 'apps', anchor: 'agent-email' },
      },
      {
        target: { kind: 'connections', subtab: 'signins' },
        testId: 'mock-settings',
        expected: { embedded: true, initialSection: 'apps', anchor: 'saved-sign-ins' },
      },
      {
        target: { kind: 'connections', subtab: 'mcp' },
        testId: 'mock-settings',
        expected: { embedded: true, initialSection: 'apps', anchor: 'mcp-servers' },
      },
      {
        target: { kind: 'agent', id: 'ag-1', tab: 'tools' },
        testId: 'mock-agent-detail',
        expected: { embedded: true, agentId: 'ag-1', initialTab: 'tools' },
      },
      {
        target: { kind: 'agent' },
        testId: 'mock-agents',
        expected: { embedded: true },
      },
      {
        target: { kind: 'meeting', id: 'm-1' },
        testId: 'mock-meetings',
        expected: { embedded: true, meetingId: 'm-1' },
      },
      {
        target: { kind: 'meeting', callId: 'call-9' },
        testId: 'mock-meetings',
        expected: { embedded: true, callId: 'call-9' },
      },
      {
        target: { kind: 'board', boardKey: 'agents', postId: 'post-2' },
        testId: 'mock-board',
        expected: { embedded: true, boardKey: 'agents', postId: 'post-2' },
      },
      {
        target: { kind: 'arena', id: 'match-5' },
        testId: 'mock-arena-match',
        expected: { embedded: true, matchId: 'match-5' },
      },
      {
        target: { kind: 'arena' },
        testId: 'mock-arena',
        expected: { embedded: true },
      },
      {
        target: { kind: 'files', mode: 'file', fileId: 'file-1' },
        testId: 'mock-file-viewer',
        expected: { fileId: 'file-1', hasQuote: false },
      },
    ];

    const { rerender } = render(
      <MemoryRouter initialEntries={['/home']} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <StageProvider>
          <StageHost target={cases[0].target} />
        </StageProvider>
      </MemoryRouter>,
    );

    for (const item of cases) {
      rerender(
        <MemoryRouter initialEntries={['/home']} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
          <StageProvider>
            <StageHost target={item.target} />
          </StageProvider>
        </MemoryRouter>,
      );
      const node = await screen.findByTestId(item.testId);
      expect(JSON.parse(node.getAttribute('data-props') ?? '{}')).toEqual(item.expected);
    }
  });

  it('uses chatSlots overrides for artifact, mcp_view, computer, and files modes with empty-card fallbacks', async () => {
    const h = mountChrome();

    act(() => {
      h.stage.registerChatSlots({
        agentId: 'ag-9',
        agents: [{ id: 'ag-9', name: 'Coder' }],
        renderArtifact: (t) => <div data-testid="slot-artifact">{t.id}</div>,
        renderAppView: (t) => <div data-testid="slot-appview">{t.id}</div>,
        renderComputer: (t) => <div data-testid="slot-computer">{t.desktop}</div>,
        renderFile: (t) => <div data-testid="slot-file">{t.fileId}</div>,
        renderChanges: (t) => <div data-testid="slot-changes">{t.source}</div>,
        renderInspector: () => <div data-testid="slot-inspector">inspector</div>,
      });
      h.stage.openStage({ kind: 'artifact', id: 'a-10' });
    });
    expect(await screen.findByTestId('slot-artifact')).toHaveTextContent('a-10');

    act(() => {
      h.stage.openStage({ kind: 'hosted_app', id: 'v-10', source: 'mcp_view' });
    });
    expect(await screen.findByTestId('slot-appview')).toHaveTextContent('v-10');

    act(() => {
      h.stage.openStage({ kind: 'computer', desktop: 'd-10' });
    });
    expect(await screen.findByTestId('slot-computer')).toHaveTextContent('d-10');

    act(() => {
      h.stage.openStage({ kind: 'files', mode: 'changes', source: 'sandbox' });
    });
    expect(await screen.findByTestId('slot-changes')).toHaveTextContent('sandbox');

    act(() => {
      h.stage.openStage({ kind: 'files', mode: 'inspector' });
    });
    expect(await screen.findByTestId('slot-inspector')).toHaveTextContent('inspector');

    // Without chatSlots, files changes/inspector/empty file render clean empty cards.
    act(() => {
      h.stage.registerChatSlots(null);
      h.stage.openStage({ kind: 'files', mode: 'changes' });
    });
    expect(await screen.findByText('No file changes available in this view')).toBeInTheDocument();

    act(() => {
      h.stage.openStage({ kind: 'files', mode: 'file' });
    });
    expect(await screen.findByText('No file selected')).toBeInTheDocument();
  });

  it('refreshes Stage Inspector when swarm worker or ledger data changes without changing swarm id or status', async () => {
    const makeSwarm = (workerStatus: 'running' | 'done', merged: boolean, doneCount: number): Swarm => ({
      id: 'swarm-1',
      session_id: 'sess-1',
      agent_name: 'Assistant',
      title: 'Fix PR findings',
      mode: 'fanout',
      status: 'running',
      stop_reason: '',
      judge: {},
      ledger: {
        total: 2,
        done: doneCount,
        failed: 0,
        stopped: 0,
        running: 2 - doneCount,
        queued: 0,
        tokens: 1200,
        token_budget: 100000,
      },
      started_at: '2026-12-26T00:00:00Z',
      finished_at: '',
      workers: [
        {
          id: 'w-1',
          name: 'backend-fix',
          role: 'Coder',
          agent_id: 'ag-1',
          agent_name: 'Coder',
          model: '',
          brief: 'Fix settings validation',
          depends_on: [],
          may_edit: true,
          status: workerStatus,
          stalled: false,
          chat_id: 'chat-w1',
          summary: workerStatus === 'done' ? 'Done' : '',
          error: '',
          tokens: 600,
          review: '',
          changed: workerStatus === 'done' ? 2 : 0,
          branch: 'swarm/w-1',
          merged,
          added_by: 'lead',
          last_step: workerStatus === 'done' ? 'Finished' : 'Running tests',
        },
      ],
    });

    const runningSwarm = makeSwarm('running', false, 0);
    const workerDoneSwarm = makeSwarm('done', false, 1);
    const workerMergedSwarm = makeSwarm('done', true, 1);

    expect(stageSwarmsSignature([runningSwarm])).toBe(stageSwarmsSignature([makeSwarm('running', false, 0)]));
    expect(stageSwarmsSignature([workerDoneSwarm])).not.toBe(stageSwarmsSignature([runningSwarm]));
    expect(stageSwarmsSignature([workerMergedSwarm])).not.toBe(stageSwarmsSignature([workerDoneSwarm]));

    function InspectorBridge({ swarms }: { swarms: Swarm[] }) {
      const stage = useStage();
      const swarmsRef = useRef(swarms);
      swarmsRef.current = swarms;
      const sig = stageSwarmsSignature(swarms);
      useEffect(() => {
        const unregister = stage.registerChatSlots({
          agentId: 'ag-1',
          renderInspector: () => (
            <div data-testid="stage-swarm-inspector">
              {swarmsRef.current.map((s) => (
                <div key={s.id}>
                  <span data-testid="ledger-done">{s.ledger.done}/{s.ledger.total}</span>
                  {s.workers.map((w) => (
                    <div key={w.id}>
                      <span data-testid="worker-status">{w.status}</span>
                      {w.status === 'done' && w.may_edit && !w.merged && (
                        <button type="button">Merge {w.name}</button>
                      )}
                    </div>
                  ))}
                </div>
              ))}
            </div>
          ),
        });
        return unregister;
      }, [stage.registerChatSlots, sig]);
      useEffect(() => {
        stage.openStage({ kind: 'files', mode: 'inspector' });
      }, [stage.openStage]);
      return null;
    }

    const { rerender } = render(
      <MemoryRouter initialEntries={['/']}>
        <StageProvider>
          <InspectorBridge swarms={[runningSwarm]} />
          <StagePane />
        </StageProvider>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('worker-status')).toHaveTextContent('running');
    expect(screen.getByTestId('ledger-done')).toHaveTextContent('0/2');
    expect(screen.queryByRole('button', { name: 'Merge backend-fix' })).not.toBeInTheDocument();

    rerender(
      <MemoryRouter initialEntries={['/']}>
        <StageProvider>
          <InspectorBridge swarms={[workerDoneSwarm]} />
          <StagePane />
        </StageProvider>
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByTestId('worker-status')).toHaveTextContent('done');
      expect(screen.getByTestId('ledger-done')).toHaveTextContent('1/2');
      expect(screen.getByRole('button', { name: 'Merge backend-fix' })).toBeInTheDocument();
    });

    rerender(
      <MemoryRouter initialEntries={['/']}>
        <StageProvider>
          <InspectorBridge swarms={[workerMergedSwarm]} />
          <StagePane />
        </StageProvider>
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.queryByRole('button', { name: 'Merge backend-fix' })).not.toBeInTheDocument();
    });
  });

  it('catches render errors in ErrorBoundary, supports Retry and Close Stage, and resets on target key change', async () => {
    const errSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    const h = mountChrome();

    mockCrashState.shouldThrow = true;
    act(() => {
      h.stage.openStage({ kind: 'settings', section: 'models' });
    });

    expect(await screen.findByText('This item is no longer available')).toBeInTheDocument();

    // Retry succeeds once the fault clears.
    mockCrashState.shouldThrow = false;
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByTestId('mock-settings')).toBeInTheDocument();

    // Fault again, then switch to a different target key -> boundary auto-resets.
    mockCrashState.shouldThrow = true;
    act(() => {
      h.stage.openStage({ kind: 'settings', section: 'voice' });
    });
    expect(await screen.findByText('This item is no longer available')).toBeInTheDocument();

    act(() => {
      h.stage.openStage({ kind: 'inbox' });
    });
    expect(await screen.findByTestId('mock-inbox')).toBeInTheDocument();

    // Fault again, click "Close Stage" -> closes Stage.
    act(() => {
      h.stage.openStage({ kind: 'settings', section: 'account' });
    });
    expect(await screen.findByText('This item is no longer available')).toBeInTheDocument();

    fireEvent.click(within(screen.getByRole('alert')).getByRole('button', { name: 'Close Stage' }));
    expect(h.stage.isOpen).toBe(false);
    errSpy.mockRestore();
  });
});

describe('StagePane', () => {
  beforeEach(() => {
    localStorage.clear();
    mockCrashState.shouldThrow = false;
    setViewportWidth(1280);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('supports desktop split pane, pointer & keyboard resize, expand/popout, tabs, pin, history, sync pill, and pop out', async () => {
    const h = mountChrome({ width: 1280 });
    expect(document.getElementById('dynamic-stage')).toBeNull();

    act(() => {
      h.stage.openStage({ kind: 'settings', section: 'models', label: 'Models' }, { source: 'assistant' });
    });

    const aside = document.getElementById('dynamic-stage');
    expect(aside).not.toBeNull();
    expect(aside?.className).toContain('w-[clamp(380px,56vw,calc(100vw-52px-380px))]');
    expect(screen.getByText('Synced by Assistant · just now')).toHaveAttribute('aria-live', 'polite');

    // Pointer drag resize on left-edge separator.
    const resizer = screen.getByRole('separator', { name: 'Resize Stage' });
    expect(resizer).toHaveAttribute('aria-orientation', 'vertical');
    fireEvent.pointerDown(resizer, { clientX: 700, pointerId: 1 });
    fireEvent.pointerMove(window, { clientX: 600, pointerId: 1 });
    fireEvent.pointerUp(window, { clientX: 600, pointerId: 1 });
    expect(h.stage.stageWidth).toBe(680);
    expect(aside?.style.width).toBe('680px');

    // Keyboard resize +/- 32px.
    fireEvent.keyDown(resizer, { key: 'ArrowLeft' });
    expect(h.stage.stageWidth).toBe(712);
    fireEvent.keyDown(resizer, { key: 'ArrowRight' });
    expect(h.stage.stageWidth).toBe(680);

    // Shrinking desktop viewport re-clamps rendered Stage width to available space.
    act(() => {
      Object.defineProperty(window, 'innerWidth', { configurable: true, writable: true, value: 1050 });
      window.dispatchEvent(new Event('resize'));
    });
    expect(h.stage.stageWidth).toBe(618);
    expect(aside?.style.width).toBe('618px');
    act(() => {
      Object.defineProperty(window, 'innerWidth', { configurable: true, writable: true, value: 1280 });
      window.dispatchEvent(new Event('resize'));
    });
    expect(h.stage.stageWidth).toBe(680);

    // Pin tab + open second tab + test Back / Forward + non-canonical Pop out disable.
    const pinBtn = screen.getByRole('button', { name: 'Pin' });
    fireEvent.click(pinBtn);
    expect(screen.getByRole('button', { name: 'Unpin' })).toHaveAttribute('aria-pressed', 'true');

    act(() => {
      h.stage.openStage({ kind: 'computer', desktop: 'desk-1', label: 'Computer' });
    });
    expect(await screen.findByTestId('mock-computer-panel')).toBeInTheDocument();
    expect(screen.queryByText('Synced by Assistant · just now')).toBeNull();

    const popOutBtn = screen.getByRole('button', { name: 'Pop out' });
    expect(popOutBtn).toBeDisabled();

    // Navigate back to Models tab.
    const backBtn = screen.getByRole('button', { name: 'Back' });
    const forwardBtn = screen.getByRole('button', { name: 'Forward' });
    expect(backBtn).toBeEnabled();
    expect(forwardBtn).toBeDisabled();

    fireEvent.click(backBtn);
    expect(await screen.findByTestId('mock-settings')).toBeInTheDocument();
    expect(forwardBtn).toBeEnabled();
    expect(popOutBtn).toBeEnabled();

    // Expand toggle changes layout to fixed overlay with left-[52px].
    fireEvent.click(screen.getByRole('button', { name: 'Expand' }));
    expect(h.stage.desktopMode).toBe('expanded');
    expect(document.getElementById('dynamic-stage')?.className).toContain('fixed');
    expect(document.getElementById('dynamic-stage')?.className).toContain('left-[52px]');
    expect(screen.queryByRole('separator', { name: 'Resize Stage' })).toBeNull();

    // Restore back to open.
    fireEvent.click(screen.getByRole('button', { name: 'Restore' }));
    expect(h.stage.desktopMode).toBe('open');

    // Pop out navigates to canonical route and closes Stage.
    fireEvent.click(popOutBtn);
    await waitFor(() => {
      expect(h.location.pathname).toBe('/settings/models');
    });
    expect(h.stage.isOpen).toBe(false);
  });

  it('uses left-0 in expanded desktop mode when popout=true', () => {
    const h = mountChrome({ width: 1280, popout: true });
    act(() => {
      h.stage.openStage({ kind: 'inbox' }, { expanded: true });
    });
    const aside = document.getElementById('dynamic-stage');
    expect(aside?.className).toContain('left-0');
    expect(aside?.className).not.toContain('left-[52px]');
  });

  it('renders tablet drawer with backdrop scrim that closes Stage and hides Expand', () => {
    const h = mountChrome({ width: 900 });
    act(() => {
      h.stage.openStage({ kind: 'inbox' });
    });

    const scrim = screen.getByTestId('stage-tablet-scrim');
    expect(scrim.className).toContain('bg-bg/50');
    expect(document.getElementById('dynamic-stage')?.className).toContain('w-[min(86vw,640px)]');
    expect(screen.queryByRole('button', { name: 'Expand' })).toBeNull();

    fireEvent.click(scrim);
    expect(h.stage.isOpen).toBe(false);
    expect(document.getElementById('dynamic-stage')).toBeNull();
  });
});

describe('MobileStageSheet', () => {
  beforeEach(() => {
    localStorage.clear();
    mockCrashState.shouldThrow = false;
    setViewportWidth(390);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('renders peek (non-modal) and full (modal + scrim), supports drag/toggle, tab switcher, and 44px touch targets', async () => {
    const h = mountChrome({ width: 390 });

    // Assistant open defaults to mobile peek.
    act(() => {
      h.stage.openStage({ kind: 'inbox', label: 'Inbox' }, { source: 'assistant' });
    });

    const sheet = document.getElementById('dynamic-stage')!;
    expect(sheet).not.toBeNull();
    expect(sheet.getAttribute('data-stage-sheet')).toBe('true');
    expect(sheet.className).toContain('cx-mobile-sheet');
    expect(sheet.className).toContain('sheet-safe');
    expect(sheet.className).toContain('h-[46dvh]');
    expect(sheet.getAttribute('role')).not.toBe('dialog');
    expect(sheet.getAttribute('aria-modal')).toBeNull();
    expect(screen.queryByTestId('mobile-stage-scrim')).toBeNull();
    expect(screen.queryByRole('tablist')).toBeNull();

    // Every button in the mobile sheet header has >=44px touch target classes.
    const headerButtons = sheet.querySelectorAll('button');
    expect(headerButtons.length).toBeGreaterThanOrEqual(6);
    for (const btn of headerButtons) {
      expect(btn.className).toContain('min-h-11');
      expect(btn.className).toContain('min-w-11');
    }

    // Drag up on handle promotes peek -> full.
    const handle = screen.getByRole('button', { name: 'Toggle Stage height' });
    fireEvent.pointerDown(handle, { clientY: 400, pointerId: 1 });
    fireEvent.pointerMove(handle, { clientY: 320, pointerId: 1 });
    fireEvent.pointerUp(handle, { clientY: 320, pointerId: 1 });

    expect(h.stage.mobileState).toBe('full');
    expect(sheet.className).toContain('h-[92dvh]');
    expect(sheet.getAttribute('role')).toBe('dialog');
    expect(sheet.getAttribute('aria-modal')).toBe('true');
    expect(screen.getByTestId('mobile-stage-scrim').className).toContain('bg-bg/50');

    // Open a second tab -> tab switcher appears with 44px tab buttons.
    act(() => {
      h.stage.openStage({ kind: 'meetings' as never }); // invalid ignored
      h.stage.openStage({ kind: 'meeting', label: 'Meetings' });
    });
    expect(await screen.findByTestId('mock-meetings')).toBeInTheDocument();
    const tablist = screen.getByRole('tablist', { name: 'Stage tabs' });
    const tabButtons = tablist.querySelectorAll('[role="tab"]');
    expect(tabButtons).toHaveLength(2);
    for (const tabBtn of tabButtons) {
      expect(tabBtn.className).toContain('min-h-11');
      expect(tabBtn.className).toContain('min-w-11');
    }

    // Switch back to Inbox tab via tab switcher.
    fireEvent.click(screen.getByRole('tab', { name: 'Inbox' }));
    expect(await screen.findByTestId('mock-inbox')).toBeInTheDocument();

    // Click drag handle to collapse full -> peek.
    fireEvent.click(handle);
    expect(h.stage.mobileState).toBe('peek');

    // Drag down from peek closes Stage.
    fireEvent.pointerDown(handle, { clientY: 400, pointerId: 2 });
    fireEvent.pointerMove(handle, { clientY: 480, pointerId: 2 });
    fireEvent.pointerUp(handle, { clientY: 480, pointerId: 2 });
    expect(h.stage.mobileState).toBe('closed');
    expect(document.getElementById('dynamic-stage')).toBeNull();
  });
});
