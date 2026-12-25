import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { memo } from 'react';
import { MemoryRouter, useLocation, useNavigate } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { TOGGLE_LIVE_VOICE_EVENT } from '@/components/AmbientRail';
import { StageProvider, useStage, type StageContextValue } from '@/context/StageContext';
import type { ChatMessage } from '@/context/SessionContext';
import { requestOpenAppView } from '@/lib/appViews';
import { requestOpenArtifact } from '@/lib/artifactPages';
import { requestOpenFile } from '@/lib/producedFiles';
import { getShellMode, getUiMode, setShellMode } from '@/lib/uiMode';
import Home from './Home';

const harness = vi.hoisted(() => ({
  messages: [] as ChatMessage[],
  onMessage: null as null | ((event: Record<string, unknown>) => void),
  addMessage: vi.fn(),
  appendToLastMessage: vi.fn(),
  attachArtifactsToLatestUser: vi.fn(),
  setIsStreaming: vi.fn(),
  addToolCall: vi.fn(),
  resolveToolCall: vi.fn(),
  stopRunningTools: vi.fn(),
  failRunningTools: vi.fn(),
  markTurnDuration: vi.fn(),
  clearMessages: vi.fn(),
  setMessages: vi.fn(),
}));
const rowRenders = vi.hoisted(() => ({ count: 0 }));
const CHATS = vi.hoisted(() => [
  { id: 'c1', title: 'First chat', message_count: 2, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-11-01T10:00:00Z' },
  { id: 'c2', title: 'Second chat', message_count: 2, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-11-02T10:00:00Z' },
]);
const apiGet = vi.hoisted(() => vi.fn());
const apiPost = vi.hoisted(() => vi.fn().mockResolvedValue({ data: {} }));

vi.mock('@/lib/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  api: { get: apiGet, post: apiPost, delete: vi.fn().mockResolvedValue({ data: {} }) },
}));
vi.mock('@/context/SessionContext', () => ({ useSession: () => ({ ...harness }) }));
vi.mock('@/components/ChatMessageRow', () => ({
  ChatMessageRow: memo(function CountedRow({ message }: { message: ChatMessage }) {
    rowRenders.count += 1;
    return <div>{message.content}</div>;
  }),
}));
vi.mock('@/hooks/useResource', () => ({
  useResource: (path: string | null) => ({
    data: path === '/agents'
      ? [{ id: 'agent-1', name: 'Agent One' }]
      : path === '/sessions/chats' || path?.startsWith('/sessions/agents/') ? CHATS : [],
    loading: false,
    loadedPath: path,
    refetch: vi.fn(),
  }),
}));
vi.mock('@/hooks/useSSE', () => ({
  useSSE: ({ onMessage }: { onMessage?: (event: Record<string, unknown>) => void } = {}) => {
    harness.onMessage = onMessage ?? null;
    return { isConnected: true, error: null, reconnect: vi.fn(), streamId: 'stream-1' };
  },
}));

let go: (to: string) => void = () => {};
function Nav() {
  go = useNavigate();
  const location = useLocation();
  return <div data-testid="where">{location.pathname}{location.search}</div>;
}

let latestStage: StageContextValue | null = null;
function StageObserver() {
  latestStage = useStage();
  return null;
}

function renderHome(entry: string) {
  return render(
    <MemoryRouter initialEntries={[entry]} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
      <Nav />
      <Home />
    </MemoryRouter>,
  );
}

function renderHomeInStage(entry = '/home?chat=c1') {
  return render(
    <MemoryRouter initialEntries={[entry]} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
      <StageProvider>
        <Nav />
        <StageObserver />
        <Home />
      </StageProvider>
    </MemoryRouter>,
  );
}

const history = (text: string) => ({ data: [{ role: 'user', content: text }, { role: 'assistant', content: `${text} reply` }] });
const shown = () => ((harness.setMessages.mock.calls[harness.setMessages.mock.calls.length - 1]?.[0] as ChatMessage[] | undefined) ?? []).map((m) => m.content).join(' | ');

describe('Home switching chats and typing', () => {
  beforeEach(() => {
    apiGet.mockReset().mockResolvedValue({ data: [] });
    apiPost.mockReset().mockResolvedValue({ data: {} });
    harness.onMessage = null;
    harness.setMessages.mockReset();
    harness.messages = [];
    latestStage = null;
    rowRenders.count = 0;
    localStorage.clear();
    sessionStorage.clear();
    localStorage.setItem('selectedAgentId', 'agent-1');
  });

  it('shows the chat clicked last even when an earlier chat answers later', async () => {
    let answerFirst!: (value: unknown) => void;
    apiGet.mockImplementation((path: string) => {
      if (path === '/sessions/c1/chat') return new Promise((resolve) => { answerFirst = resolve; });
      if (path === '/sessions/c2/chat') return Promise.resolve(history('second'));
      return Promise.resolve({ data: [] });
    });
    renderHome('/home?chat=c1');
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/sessions/c1/chat', { params: { limit: 50 } }));
    act(() => go('/home?chat=c2'));
    await waitFor(() => expect(shown()).toContain('second'));
    await act(async () => answerFirst(history('first')));
    expect(shown()).toContain('second');
  });

  it("doesn't open the agent's last chat in place of a linked one", async () => {
    localStorage.setItem('chatSession:agent-1', 'c1');
    apiGet.mockImplementation((path: string) => Promise.resolve(
      path === '/sessions/c1/chat' ? history('first') : path === '/sessions/c2/chat' ? history('second') : { data: [] },
    ));
    renderHome('/home?chat=c2');
    await waitFor(() => expect(shown()).toContain('second'));
    expect(apiGet).not.toHaveBeenCalledWith('/sessions/c1/chat', expect.anything());
  });

  it("ends on the agent's last chat when the linked chat is gone", async () => {
    localStorage.setItem('chatSession:agent-1', 'c1');
    apiGet.mockImplementation((path: string) => Promise.resolve(path === '/sessions/c1/chat' ? history('first') : { data: [] }));
    renderHome('/home?chat=gone');
    await waitFor(() => expect(shown()).toContain('first'));
    expect(apiGet).not.toHaveBeenCalledWith('/sessions/gone/chat', expect.anything());
  });

  it('opens a linked chat the list only has after reading it again', async () => {
    const made = { id: 'c3', title: 'Just made', message_count: 2, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-11-03T10:00:00Z' };
    apiGet.mockImplementation((path: string) => {
      if (path === '/sessions/chats' && !CHATS.includes(made)) CHATS.push(made);
      return Promise.resolve(path === '/sessions/c3/chat' ? history('third') : path === '/sessions/chats' ? { data: CHATS } : { data: [] });
    });
    try {
      renderHome('/home?chat=c3');
      await waitFor(() => expect(shown()).toContain('third'));
    } finally {
      CHATS.splice(CHATS.indexOf(made), 1);
    }
  });

  it('re-draws only the box, not the transcript, on each key press', async () => {
    harness.messages = [
      { id: 'm1', role: 'user', content: 'Hello' },
      { id: 'm2', role: 'assistant', content: 'Hi there' },
    ];
    renderHome('/home?chat=c1');
    const box = await screen.findByRole('combobox');
    await waitFor(() => expect(rowRenders.count).toBeGreaterThan(0));
    await act(async () => { await new Promise((r) => setTimeout(r, 300)); });
    const before = rowRenders.count;
    for (const text of ['h', 'he', 'hel', 'hell', 'hello']) fireEvent.change(box, { target: { value: text } });
    expect(box).toHaveValue('hello');
    expect(rowRenders.count).toBe(before);
    expect(screen.getByRole('button', { name: /^send$/i })).toBeEnabled();
  });

  it('preserves popout=1 when openChat navigates to a team chat', async () => {
    const teamChat = { id: 'tc1', title: 'Team sync', message_count: 2, kind: 'team', agent_id: null, team_id: 'team-1', updated_at: '2026-11-04T10:00:00Z' };
    CHATS.push(teamChat as unknown as (typeof CHATS)[number]);
    try {
      renderHome('/home?chat=tc1&popout=1');
      await waitFor(() => expect(screen.getByTestId('where')).toHaveTextContent('/home?team=team-1&chat=tc1&popout=1'));
    } finally {
      const idx = CHATS.indexOf(teamChat as unknown as (typeof CHATS)[number]);
      if (idx >= 0) CHATS.splice(idx, 1);
    }
  });

  it('hides chill-mode controls and ignores Ctrl+Shift+. in a pop-out window', async () => {
    localStorage.setItem('uiMode', 'full');
    renderHome('/home?chat=c1&popout=1');
    await screen.findByRole('combobox');

    expect(screen.queryByRole('group', { name: /app mode/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /switch to chill mode/i })).not.toBeInTheDocument();

    fireEvent.keyDown(window, { ctrlKey: true, shiftKey: true, code: 'Period', key: '>' });

    expect(screen.getByTestId('where')).toHaveTextContent('/home?chat=c1&popout=1');
    expect(getUiMode()).toBe('full');
    expect(localStorage.getItem('uiMode')).toBe('full');
  });

  it('shows chill-mode controls and lets Ctrl+Shift+. switch to chill mode in a normal window', async () => {
    localStorage.setItem('shellMode', 'classic');
    renderHome('/home?chat=c1');
    await screen.findByRole('combobox');

    expect(screen.getByRole('group', { name: /app mode/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /switch to chill mode/i })).toBeInTheDocument();

    fireEvent.keyDown(window, { ctrlKey: true, shiftKey: true, code: 'Period', key: '>' });

    await waitFor(() => expect(screen.getByTestId('where')).toHaveTextContent('/chill'));
    expect(getUiMode()).toBe('chill');
  });
});

describe('Home Dynamic Stage integration', () => {
  const initialInnerWidth = window.innerWidth;

  beforeEach(() => {
    apiGet.mockReset().mockImplementation((path: string) => Promise.resolve(
      path === '/sessions/c1/chat' ? history('first') : { data: [] },
    ));
    apiPost.mockReset().mockResolvedValue({ data: {} });
    harness.onMessage = null;
    harness.setMessages.mockReset();
    harness.messages = [];
    latestStage = null;
    rowRenders.count = 0;
    localStorage.clear();
    sessionStorage.clear();
    localStorage.setItem('selectedAgentId', 'agent-1');
    localStorage.setItem('shellMode', 'stage');
    Object.defineProperty(window, 'innerWidth', { configurable: true, writable: true, value: 1280 });
  });

  afterEach(() => {
    Object.defineProperty(window, 'innerWidth', { configurable: true, writable: true, value: initialInnerWidth });
  });

  it('registers chatSlots with StageContext without churning on typing, and clears them in classic mode or on unmount', async () => {
    const view = renderHomeInStage('/home?chat=c1');
    const box = await screen.findByRole('combobox');

    await waitFor(() => expect(latestStage?.chatSlots?.sessionId).toBe('c1'));
    const registered = latestStage?.chatSlots;
    expect(registered).toMatchObject({
      sessionId: 'c1',
      agentId: 'agent-1',
      agents: [{ id: 'agent-1', name: 'Agent One' }],
    });
    expect(typeof registered?.onQuoteFromFile).toBe('function');
    expect(typeof registered?.onSendMessage).toBe('function');
    expect(typeof registered?.renderArtifact).toBe('function');
    expect(typeof registered?.renderAppView).toBe('function');
    expect(typeof registered?.renderFile).toBe('function');
    expect(typeof registered?.renderChanges).toBe('function');
    expect(typeof registered?.renderComputer).toBe('function');
    expect(typeof registered?.renderInspector).toBe('function');

    // Typing in the composer must not churn StageContext chatSlots.
    for (const text of ['h', 'he', 'hel', 'hello']) {
      fireEvent.change(box, { target: { value: text } });
    }
    expect(latestStage?.chatSlots).toBe(registered);

    // Switching to Classic mode clears registered chatSlots.
    act(() => setShellMode('classic'));
    await waitFor(() => expect(latestStage?.chatSlots).toBeNull());

    // Switching back re-registers, and unmounting cleans up.
    act(() => setShellMode('stage'));
    await waitFor(() => expect(latestStage?.chatSlots?.sessionId).toBe('c1'));
    view.unmount();
  });

  it('suppresses legacy ModeSwitch, Ctrl+Shift+. handler, and legacy right asides while preserving Done button', async () => {
    const { container } = renderHomeInStage('/home?chat=c1');
    await screen.findByRole('combobox');
    await waitFor(() => expect(latestStage?.chatSlots?.sessionId).toBe('c1'));

    expect(screen.queryByRole('group', { name: /app mode/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /switch to chill mode/i })).not.toBeInTheDocument();
    expect(screen.getByTestId('thread-done-button')).toBeInTheDocument();

    // Home skips its Ctrl+Shift+. listener when mounted inside StageProvider (AppLayout handles it).
    fireEvent.keyDown(window, { ctrlKey: true, shiftKey: true, code: 'Period', key: '>' });
    expect(screen.getByTestId('where')).not.toHaveTextContent('/chill');

    // Panel triggers route to StageContext rather than rendering legacy <aside> drawers in Home.
    act(() => {
      requestOpenArtifact('art-1');
      requestOpenFile('file-1');
      requestOpenAppView('view-1');
    });
    await waitFor(() => expect(latestStage?.activeTarget).toEqual({ kind: 'hosted_app', id: 'view-1', source: 'mcp_view' }));
    expect(container.querySelectorAll('aside')).toHaveLength(0);
  });

  it('routes Inspector toggle, artifact/file/appView events, and ui_action bus commands to StageContext', async () => {
    renderHomeInStage('/home?chat=c1');
    await screen.findByRole('combobox');
    await waitFor(() => expect(latestStage?.chatSlots?.sessionId).toBe('c1'));

    // Header Inspector toggle opens and closes Stage files:inspector.
    const sidebarBtn = screen.getByRole('button', { name: /chat sidebar/i });
    expect(sidebarBtn).toHaveAttribute('aria-pressed', 'false');
    fireEvent.click(sidebarBtn);
    await waitFor(() => expect(latestStage?.activeTarget).toEqual({ kind: 'files', mode: 'inspector' }));
    expect(latestStage?.isOpen).toBe(true);
    expect(sidebarBtn).toHaveAttribute('aria-pressed', 'true');

    fireEvent.click(sidebarBtn);
    await waitFor(() => expect(latestStage?.isOpen).toBe(false));
    expect(sidebarBtn).toHaveAttribute('aria-pressed', 'false');

    // Artifact open event routes into StageContext.
    act(() => { requestOpenArtifact('art-42'); });
    await waitFor(() => expect(latestStage?.activeTarget).toEqual({ kind: 'artifact', id: 'art-42' }));
    expect(latestStage?.isOpen).toBe(true);

    // ui_action open_stage routes with source: 'assistant' and expanded flag.
    act(() => {
      harness.onMessage?.({
        type: 'ui_action',
        action_id: 'act-open-1',
        seq: 1,
        action: 'open_stage',
        session_id: 'c1',
        ephemeral: true,
        emitted_at: '2026-12-25T19:00:00Z',
        payload: { target: { kind: 'settings', section: 'models' }, expanded: true },
      });
    });
    await waitFor(() => expect(latestStage?.activeTarget).toEqual({ kind: 'settings', section: 'models' }));
    expect(latestStage?.desktopMode).toBe('expanded');
    expect(latestStage?.syncedByAssistantAt).not.toBeNull();

    // ui_action close_stage with kind filter closes settings and falls back to artifact tab.
    act(() => {
      harness.onMessage?.({
        type: 'ui_action',
        action_id: 'act-close-1',
        seq: 2,
        action: 'close_stage',
        session_id: 'c1',
        ephemeral: true,
        emitted_at: '2026-12-25T19:00:01Z',
        payload: { kind: 'settings' },
      });
    });
    await waitFor(() => expect(latestStage?.activeTarget).toEqual({ kind: 'artifact', id: 'art-42' }));

    // ui_action close_stage without filter closes Stage completely.
    act(() => {
      harness.onMessage?.({
        type: 'ui_action',
        action_id: 'act-close-2',
        seq: 3,
        action: 'close_stage',
        session_id: 'c1',
        ephemeral: true,
        emitted_at: '2026-12-25T19:00:02Z',
        payload: {},
      });
    });
    await waitFor(() => expect(latestStage?.isOpen).toBe(false));

    // ui_action set_ui sidebarOpen opens and closes Stage inspector; shellMode updates shellMode store.
    act(() => {
      harness.onMessage?.({
        type: 'ui_action',
        action_id: 'act-set-sidebar-1',
        seq: 4,
        action: 'set_ui',
        session_id: 'c1',
        ephemeral: true,
        emitted_at: '2026-12-25T19:00:03Z',
        payload: { key: 'sidebarOpen', value: true },
      });
    });
    await waitFor(() => expect(latestStage?.activeTarget).toEqual({ kind: 'files', mode: 'inspector' }));
    expect(latestStage?.isOpen).toBe(true);

    act(() => {
      harness.onMessage?.({
        type: 'ui_action',
        action_id: 'act-set-sidebar-2',
        seq: 5,
        action: 'set_ui',
        session_id: 'c1',
        ephemeral: true,
        emitted_at: '2026-12-25T19:00:04Z',
        payload: { key: 'sidebarOpen', value: false },
      });
    });
    await waitFor(() => expect(latestStage?.isOpen).toBe(false));

    act(() => {
      harness.onMessage?.({
        type: 'ui_action',
        action_id: 'act-set-shell-1',
        seq: 6,
        action: 'set_ui',
        session_id: 'c1',
        ephemeral: true,
        emitted_at: '2026-12-25T19:00:05Z',
        payload: { key: 'shellMode', value: 'classic' },
      });
    });
    await waitFor(() => expect(getShellMode()).toBe('classic'));
  });

  it('shows the mobile Stage pill when tabs exist and sheet is closed, and re-opens peek on click', async () => {
    Object.defineProperty(window, 'innerWidth', { configurable: true, writable: true, value: 390 });
    renderHomeInStage('/home?chat=c1');
    await screen.findByRole('combobox');
    await waitFor(() => expect(latestStage?.isMobileViewport).toBe(true));

    act(() => {
      latestStage?.openStage({ kind: 'settings', section: 'models' }, { source: 'user' });
    });
    await waitFor(() => expect(latestStage?.mobileState).toBe('full'));
    expect(screen.queryByRole('button', { name: /Stage ·/ })).not.toBeInTheDocument();

    act(() => {
      latestStage?.setMobileState('closed');
    });
    const pill = await screen.findByRole('button', { name: 'Stage · 1 ↗' });
    expect(pill.className).toContain('min-h-11');

    fireEvent.click(pill);
    await waitFor(() => expect(latestStage?.mobileState).toBe('peek'));
  });

  it('toggles Live Voice on TOGGLE_LIVE_VOICE_EVENT unless in a pop-out window', async () => {
    const view = renderHomeInStage('/home?chat=c1');
    await screen.findByRole('combobox');

    expect(screen.queryByRole('region', { name: /live voice mode/i })).not.toBeInTheDocument();
    act(() => {
      window.dispatchEvent(new CustomEvent(TOGGLE_LIVE_VOICE_EVENT));
    });
    await waitFor(() => expect(screen.getByRole('region', { name: /live voice mode/i })).toBeInTheDocument());

    act(() => {
      window.dispatchEvent(new CustomEvent(TOGGLE_LIVE_VOICE_EVENT));
    });
    await waitFor(() => expect(screen.queryByRole('region', { name: /live voice mode/i })).not.toBeInTheDocument());

    view.unmount();

    // Pop-out windows ignore TOGGLE_LIVE_VOICE_EVENT.
    renderHomeInStage('/home?chat=c1&popout=1');
    await screen.findByRole('combobox');
    act(() => {
      window.dispatchEvent(new CustomEvent(TOGGLE_LIVE_VOICE_EVENT));
    });
    expect(screen.queryByRole('region', { name: /live voice mode/i })).not.toBeInTheDocument();
  });

  it('consumes /home?voice=1 to start Live Voice and strips the query param (ignored in popout)', async () => {
    const view = renderHomeInStage('/home?chat=c1&voice=1');
    await screen.findByRole('combobox');

    await waitFor(() => expect(screen.getByRole('region', { name: /live voice mode/i })).toBeInTheDocument());
    await waitFor(() => expect(screen.getByTestId('where').textContent).not.toContain('voice=1'));
    view.unmount();

    renderHomeInStage('/home?chat=c1&popout=1&voice=1');
    await screen.findByRole('combobox');
    await waitFor(() => expect(screen.getByTestId('where').textContent).not.toContain('voice=1'));
    expect(screen.queryByRole('region', { name: /live voice mode/i })).not.toBeInTheDocument();
  });

  it('reports Stage activeView snapshot (shell_mode, activeTarget, sidebar_open) on chat send', async () => {
    harness.messages = [{ id: 'm1', role: 'user', content: 'Hi' }];
    renderHomeInStage('/home?chat=c1');
    await screen.findByRole('combobox');
    await waitFor(() => expect(latestStage?.chatSlots?.sessionId).toBe('c1'));

    act(() => {
      latestStage?.openStage({ kind: 'settings', section: 'models' }, { source: 'user' });
    });
    await waitFor(() => expect(latestStage?.activeTarget).toEqual({ kind: 'settings', section: 'models' }));

    fireEvent.change(screen.getByRole('combobox'), { target: { value: 'Check my models' } });
    fireEvent.click(screen.getByRole('button', { name: /^send$/i }));

    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(
      '/agents/chat',
      expect.objectContaining({
        active_view: expect.objectContaining({
          shell_mode: 'stage',
          stage: { kind: 'settings', section: 'models' },
          sidebar_open: false,
        }),
      }),
    ));

    // Finish turn, open Inspector in Stage, and verify sidebar_open: true + files:inspector stage.
    act(() => { harness.onMessage?.({ type: 'turn_stopped', session_id: 'c1' }); });
    apiPost.mockClear();
    act(() => {
      latestStage?.openStage({ kind: 'files', mode: 'inspector' }, { source: 'user' });
    });
    await waitFor(() => expect(latestStage?.activeTarget).toEqual({ kind: 'files', mode: 'inspector' }));

    fireEvent.change(screen.getByRole('combobox'), { target: { value: 'Check inspector' } });
    fireEvent.click(screen.getByRole('button', { name: /^send$/i }));

    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(
      '/agents/chat',
      expect.objectContaining({
        active_view: expect.objectContaining({
          shell_mode: 'stage',
          stage: { kind: 'files', mode: 'inspector' },
          sidebar_open: true,
        }),
      }),
    ));
  });
});
