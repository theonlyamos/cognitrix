import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, useNavigate } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ChatMessageRow } from '@/components/ChatMessageRow';
import { ActiveViewProvider, useActiveView } from '@/context/ActiveViewContext';
import { StageProvider, useStage } from '@/context/StageContext';
import type { ChatMessage } from '@/context/SessionContext';
import {
  saveChatAutoSend,
  saveChatDraft,
  saveChatPendingActiveView,
} from '@/lib/chatDraft';
import type { ActiveViewSnapshot } from '@/lib/uiActions';
import { setShellMode } from '@/lib/uiMode';
import Home from './Home';

const harness = vi.hoisted(() => ({
  messages: [] as ChatMessage[],
  onMessage: null as null | ((event: Record<string, unknown> & { type: string }) => void),
  addMessage: vi.fn(),
  appendToLastMessage: vi.fn(),
  attachArtifactsToLatestUser: vi.fn(),
  setIsStreaming: vi.fn(),
  addToolCall: vi.fn(),
  resolveToolCall: vi.fn(),
  attachFilesMade: vi.fn(),
  stopRunningTools: vi.fn(),
  failRunningTools: vi.fn(),
  markTurnDuration: vi.fn(),
  markThinkingTime: vi.fn(),
  markReplySaved: vi.fn(),
  clearMessages: vi.fn(),
  setMessages: vi.fn(),
}));

const CHATS = vi.hoisted(() => [
  {
    id: 'chat-pr23',
    title: 'Control plane test',
    message_count: 1,
    kind: 'agent',
    agent_id: 'agent-1',
    team_id: null,
    project_id: 'proj-42',
    updated_at: '2026-12-26T10:00:00Z',
  },
  {
    id: 'chat-pr23-other',
    title: 'Other chat',
    message_count: 1,
    kind: 'agent',
    agent_id: 'agent-1',
    team_id: null,
    project_id: 'proj-99',
    updated_at: '2026-12-26T09:00:00Z',
  },
]);

const apiGet = vi.hoisted(() => vi.fn());
const apiPost = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api: {
    get: apiGet,
    post: apiPost,
    put: vi.fn().mockResolvedValue({ data: {} }),
    patch: vi.fn().mockResolvedValue({ data: {} }),
    delete: vi.fn().mockResolvedValue({ data: {} }),
    request: vi.fn().mockResolvedValue({ data: {} }),
  },
}));

vi.mock('@/components/MarkdownMessage', () => ({
  default: ({ content }: { content: string }) => <div>{content}</div>,
}));

vi.mock('@/context/SessionContext', () => ({
  useSession: () => ({ ...harness }),
}));

vi.mock('@/hooks/useResource', () => ({
  useResource: (path: string | null) => ({
    data:
      path === '/agents'
        ? [{ id: 'agent-1', name: 'Assistant' }]
        : path === '/sessions/chats' || path?.startsWith('/sessions/agents/')
          ? CHATS
          : [],
    loading: false,
    loadedPath: path,
    error: null,
    refetch: vi.fn(),
  }),
}));

vi.mock('@/hooks/useSSE', () => ({
  useSSE: ({ onMessage }: { onMessage: (event: Record<string, unknown> & { type: string }) => void }) => {
    harness.onMessage = onMessage;
    return { isConnected: true, error: null, reconnect: vi.fn(), rotateStream: vi.fn(), streamId: 'stream-pr23' };
  },
}));

function ActiveViewEcho() {
  const { snapshot } = useActiveView();
  return <pre data-testid="active-view-echo">{JSON.stringify(snapshot)}</pre>;
}

describe('PR 2.3 Home & ChatMessageRow wiring', () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    localStorage.setItem('selectedAgentId', 'agent-1');
    localStorage.setItem('chatSession:agent-1', 'chat-pr23');
    harness.messages = [];
    harness.onMessage = null;
    apiGet.mockReset();
    apiPost.mockReset();
    apiGet.mockResolvedValue({ data: [] });
    apiPost.mockResolvedValue({ data: { ok: true } });
    Element.prototype.scrollIntoView = vi.fn();
  });

  afterEach(() => {
    cleanup();
  });

  it('ChatMessageRow forwards activeApprovalIds to inline inbox_stack widgets and suppresses duplicates', () => {
    const toolMessage: ChatMessage = {
      id: 'msg-tool-inbox',
      role: 'tool',
      content: '',
      tools: [
        {
          id: 'tc-inbox',
          name: 'manage_inbox',
          status: 'done',
          result: 'Showing pending inbox items.',
          widgets: [
            {
              widget_id: 'w_inbox_1',
              kind: 'inbox_stack',
              title: 'Needs your review',
              data: {
                items: [
                  {
                    id: 'req-dup',
                    kind: 'approval',
                    tool_name: 'manage_settings',
                    details: 'Duplicate active approval',
                    risk_level: 'high',
                  },
                  {
                    id: 'req-other',
                    kind: 'approval',
                    tool_name: 'manage_connections',
                    details: 'Remaining inbox approval',
                    risk_level: 'high',
                  },
                ],
              },
            },
          ],
        },
      ],
    };

    const { rerender } = render(
      <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <ChatMessageRow
          message={toolMessage}
          isLast={false}
          streaming={false}
          activeApprovalIds={new Set(['req-dup'])}
        />
      </MemoryRouter>,
    );

    expect(screen.queryByText('Duplicate active approval')).not.toBeInTheDocument();
    expect(screen.getByText('Remaining inbox approval')).toBeInTheDocument();

    // When all inbox approvals are active in the chat, inbox_stack suppresses all duplicates.
    rerender(
      <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <ChatMessageRow
          message={toolMessage}
          isLast={false}
          streaming={false}
          activeApprovalIds={new Set(['req-dup', 'req-other'])}
        />
      </MemoryRouter>,
    );

    expect(screen.queryByText('Duplicate active approval')).not.toBeInTheDocument();
    expect(screen.queryByText('Remaining inbox approval')).not.toBeInTheDocument();
    expect(screen.getByText('✓ All caught up')).toBeInTheDocument();
  });

  it('Home renders Tier2ApprovalCard for app_control approvals (no session/always allow) and standard PanelCard for normal approvals', async () => {
    const user = userEvent.setup();
    render(
      <MemoryRouter initialEntries={['/home?chat=chat-pr23']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <Home />
      </MemoryRouter>,
    );

    // Wait for initial chat loadConversation() to settle so it doesn't clear approvals mid-test.
    await waitFor(() => expect(apiGet).toHaveBeenCalled());
    await act(async () => {
      await Promise.resolve();
    });

    // Emit an app_control (Tier 2) approval request via SSE.
    act(() => {
      harness.onMessage?.({
        type: 'approval_request',
        request_id: 'req-tier2',
        tool_name: 'manage_settings',
        categories: ['app_control'],
        risk_level: 'high',
        details: 'Scope: assistant; quiet_hours: off -> 22:00-07:00',
        params: { section: 'assistant', before: 'off', after: '22:00-07:00' },
        always: { kind: 'tool', label: 'manage_settings' },
      });
    });

    const tier2Card = await screen.findByText('TIER 2 · PERSON-ONLY APPROVAL');
    const tier2Container = tier2Card.closest('[data-tier="2"]') as HTMLElement;
    expect(tier2Container).not.toBeNull();
    expect(within(tier2Container).getByRole('button', { name: 'Approve once' })).toBeInTheDocument();
    expect(within(tier2Container).getByRole('button', { name: 'Deny' })).toBeInTheDocument();
    expect(within(tier2Container).queryByRole('button', { name: /Approve for session/i })).not.toBeInTheDocument();
    expect(within(tier2Container).queryByRole('button', { name: /Always allow/i })).not.toBeInTheDocument();

    // Emit a normal non-app-control approval alongside it.
    act(() => {
      harness.onMessage?.({
        type: 'approval_request',
        request_id: 'req-normal',
        tool_name: 'bash',
        categories: ['shell'],
        risk_level: 'high',
        details: 'Run ls -la',
        params: { command: 'ls -la' },
        always: { kind: 'tool', label: 'bash' },
      });
    });

    expect(await screen.findByRole('button', { name: /Approve for session/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Always allow/i })).toBeInTheDocument();

    // Approving the Tier 2 card submits a single-use approval (remember: false).
    await user.click(within(tier2Container).getByRole('button', { name: 'Approve once' }));
    await waitFor(() => {
      expect(apiPost).toHaveBeenCalledWith('/agents/approval', {
        request_id: 'req-tier2',
        approved: true,
        remember: false,
      });
    });
  });

  it('Home publishes live session_id and project_id to ActiveViewContext', async () => {
    render(
      <MemoryRouter initialEntries={['/home?chat=chat-pr23']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <ActiveViewProvider>
          <Home />
          <ActiveViewEcho />
        </ActiveViewProvider>
      </MemoryRouter>,
    );

    await waitFor(() => {
      const snapshot = JSON.parse(screen.getByTestId('active-view-echo').textContent || '{}') as ActiveViewSnapshot;
      expect(snapshot.session_id).toBe('chat-pr23');
      expect(snapshot.project_id).toBe('proj-42');
    });
  });

  it('handles cognitrix:chat-draft-ready + takeChatPendingActiveView handoff by auto-sending with the pending active_view snapshot', async () => {
    render(
      <MemoryRouter initialEntries={['/home?chat=chat-pr23']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <Home />
      </MemoryRouter>,
    );

    // Wait for initial chat hydration effects to settle.
    await waitFor(() => expect(harness.onMessage).not.toBeNull());

    const pendingSnapshot: ActiveViewSnapshot = {
      route: '/settings/assistant',
      shell_mode: 'stage',
      stage: { kind: 'settings', section: 'assistant' },
      color_mode: 'dark',
      viewport: 'desktop',
    };

    act(() => {
      saveChatDraft('Turn off quiet hours');
      saveChatAutoSend(true);
      saveChatPendingActiveView(pendingSnapshot);
      window.dispatchEvent(new CustomEvent('cognitrix:chat-draft-ready'));
    });

    await waitFor(() => {
      expect(apiPost).toHaveBeenCalledWith(
        '/agents/chat',
        expect.objectContaining({
          message: 'Turn off quiet hours',
          active_view: expect.objectContaining({
            route: '/settings/assistant',
            shell_mode: 'stage',
            stage: { kind: 'settings', section: 'assistant' },
            session_id: 'chat-pr23',
            project_id: 'proj-42',
          }),
        }),
      );
    });
  });

  it('honors detached screen context (saveChatPendingActiveView(null)) on cognitrix:chat-draft-ready by omitting active_view', async () => {
    render(
      <MemoryRouter initialEntries={['/home?chat=chat-pr23']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <Home />
      </MemoryRouter>,
    );

    await waitFor(() => expect(harness.onMessage).not.toBeNull());

    act(() => {
      saveChatDraft('General question without view context');
      saveChatAutoSend(true);
      saveChatPendingActiveView(null);
      window.dispatchEvent(new CustomEvent('cognitrix:chat-draft-ready'));
    });

    await waitFor(() => {
      expect(apiPost).toHaveBeenCalledWith(
        '/agents/chat',
        expect.objectContaining({
          message: 'General question without view context',
        }),
      );
    });

    const chatCall = apiPost.mock.calls.find(([url]) => url === '/agents/chat');
    expect(chatCall).toBeDefined();
    expect(chatCall?.[1]).not.toHaveProperty('active_view');
  });

  it('respects prefers-reduced-motion in onHighlightWidget and clears highlight timers on unmount', async () => {
    const clearTimeoutSpy = vi.spyOn(window, 'clearTimeout');
    const scrollSpy = vi.fn();
    Element.prototype.scrollIntoView = scrollSpy;
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      writable: true,
      value: vi.fn().mockImplementation((query: string) => ({
        matches: query === '(prefers-reduced-motion: reduce)',
        media: query,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        addListener: vi.fn(),
        removeListener: vi.fn(),
        dispatchEvent: vi.fn(),
      })),
    });

    const targetEl = document.createElement('div');
    targetEl.setAttribute('data-widget-id', 'w_highlight_1');
    document.body.appendChild(targetEl);

    try {
      const { unmount } = render(
        <MemoryRouter initialEntries={['/home?chat=chat-pr23']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
          <ActiveViewProvider>
            <Home />
            <ActiveViewEcho />
          </ActiveViewProvider>
        </MemoryRouter>,
      );

      // Wait until Home has adopted ?chat=chat-pr23 as activeSessionId.
      await waitFor(() => {
        const snapshot = JSON.parse(screen.getByTestId('active-view-echo').textContent || '{}') as ActiveViewSnapshot;
        expect(snapshot.session_id).toBe('chat-pr23');
      });

      clearTimeoutSpy.mockClear();

      act(() => {
        harness.onMessage?.({
          type: 'ui_action',
          action_id: 'act-highlight-1',
          action: 'highlight_widget',
          seq: 1,
          session_id: 'chat-pr23',
          payload: { widget_id: 'w_highlight_1', duration_ms: 4000 },
        });
      });

      expect(scrollSpy).toHaveBeenCalledWith({ behavior: 'auto', block: 'center' });
      expect(targetEl.dataset.widgetHighlight).toBe('true');

      // Unmounting immediately clears the pending highlight timer and removes highlight styling.
      unmount();
      expect(clearTimeoutSpy).toHaveBeenCalled();
      expect(targetEl.dataset.widgetHighlight).toBeUndefined();
      expect(targetEl.classList.contains('ring-2')).toBe(false);
    } finally {
      clearTimeoutSpy.mockRestore();
      targetEl.remove();
    }
  });

  it('renders Tier2ApprovalCard directly without nested fieldset/alert or duplicate error text', async () => {
    const user = userEvent.setup();
    render(
      <MemoryRouter initialEntries={['/home?chat=chat-pr23']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <Home />
      </MemoryRouter>,
    );

    await waitFor(() => expect(apiGet).toHaveBeenCalled());
    await act(async () => {
      await Promise.resolve();
    });

    act(() => {
      harness.onMessage?.({
        type: 'approval_request',
        request_id: 'req-tier2-err',
        tool_name: 'manage_settings',
        categories: ['app_control'],
        risk_level: 'high',
        details: 'Scope: assistant; quiet_hours: off -> 22:00-07:00',
        params: { section: 'assistant', before: 'off', after: '22:00-07:00' },
      });
    });

    const tier2Card = await screen.findByText('TIER 2 · PERSON-ONLY APPROVAL');
    const tier2Container = tier2Card.closest('[data-tier="2"]') as HTMLElement;
    expect(tier2Container).not.toBeNull();
    expect(tier2Container.closest('fieldset')).toBeNull();
    expect(tier2Container.parentElement?.closest('[role="alert"]')).toBeNull();
    expect(tier2Container.querySelectorAll('fieldset')).toHaveLength(1);

    const detail = 'Approval rejected by server.';
    apiPost.mockRejectedValueOnce({ isAxiosError: true, response: { status: 409, data: { detail } } });
    await user.click(within(tier2Container).getByRole('button', { name: 'Approve once' }));

    expect(await screen.findByText(detail)).toBeVisible();
    expect(screen.getAllByText(detail)).toHaveLength(1);
  });

  it('clears queued chat-draft-ready autosend and pending active_view when switching chats while busy', async () => {
    const user = userEvent.setup();

    function SwitchChatTrigger() {
      const navigate = useNavigate();
      return (
        <button type="button" onClick={() => navigate('/home?chat=chat-pr23-other')}>
          Switch to other chat
        </button>
      );
    }

    render(
      <MemoryRouter initialEntries={['/home?chat=chat-pr23']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <ActiveViewProvider>
          <Home />
          <ActiveViewEcho />
          <SwitchChatTrigger />
        </ActiveViewProvider>
      </MemoryRouter>,
    );

    await waitFor(() => {
      const snapshot = JSON.parse(screen.getByTestId('active-view-echo').textContent || '{}') as ActiveViewSnapshot;
      expect(snapshot.session_id).toBe('chat-pr23');
    });

    // Trigger an in-flight turn on chat-pr23 so busy becomes true.
    act(() => {
      saveChatDraft('Initial turn');
      saveChatAutoSend(true);
      window.dispatchEvent(new CustomEvent('cognitrix:chat-draft-ready'));
    });

    await waitFor(() => {
      expect(apiPost).toHaveBeenCalledWith(
        '/agents/chat',
        expect.objectContaining({ message: 'Initial turn', session_id: 'chat-pr23' }),
      );
    });

    // While still busy on chat-pr23, queue a new draft + pending active_view via chat-draft-ready.
    const staleSnapshot: ActiveViewSnapshot = {
      route: '/settings/assistant',
      shell_mode: 'stage',
      stage: { kind: 'settings', section: 'assistant' },
    };
    act(() => {
      saveChatDraft('Queued while busy');
      saveChatAutoSend(true);
      saveChatPendingActiveView(staleSnapshot);
      window.dispatchEvent(new CustomEvent('cognitrix:chat-draft-ready'));
    });

    // Switch explicitly to chat-pr23-other while busy; queued autosend must NOT fire into the new chat.
    await user.click(screen.getByRole('button', { name: 'Switch to other chat' }));
    await waitFor(() => {
      const snapshot = JSON.parse(screen.getByTestId('active-view-echo').textContent || '{}') as ActiveViewSnapshot;
      expect(snapshot.session_id).toBe('chat-pr23-other');
    });

    const chatCallsAfterSwitch = apiPost.mock.calls.filter(([url]) => url === '/agents/chat');
    expect(chatCallsAfterSwitch).toHaveLength(1);

    // Manually sending in the new chat must NOT inherit the stale pending active_view from chat-pr23.
    await user.click(screen.getByRole('button', { name: /^Send/i }));
    await waitFor(() => {
      const calls = apiPost.mock.calls.filter(([url]) => url === '/agents/chat');
      expect(calls).toHaveLength(2);
    });

    const secondChatCall = apiPost.mock.calls.filter(([url]) => url === '/agents/chat')[1];
    expect(secondChatCall[1]).toEqual(
      expect.objectContaining({
        session_id: 'chat-pr23-other',
        active_view: expect.objectContaining({
          route: '/home',
          session_id: 'chat-pr23-other',
          project_id: 'proj-99',
        }),
      }),
    );
    expect((secondChatCall[1] as { active_view?: ActiveViewSnapshot }).active_view?.stage).toBeUndefined();
  });

  it('preserves pendingActiveViewRef on failed send so retrying keeps the attached active_view context', async () => {
    const user = userEvent.setup();
    apiPost.mockRejectedValueOnce(new Error('network error'));

    render(
      <MemoryRouter initialEntries={['/home?chat=chat-pr23']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <ActiveViewProvider>
          <Home />
          <ActiveViewEcho />
        </ActiveViewProvider>
      </MemoryRouter>,
    );

    await waitFor(() => {
      const snapshot = JSON.parse(screen.getByTestId('active-view-echo').textContent || '{}') as ActiveViewSnapshot;
      expect(snapshot.session_id).toBe('chat-pr23');
    });

    const pendingSnapshot: ActiveViewSnapshot = {
      route: '/settings/assistant',
      shell_mode: 'stage',
      stage: { kind: 'settings', section: 'assistant' },
    };

    act(() => {
      saveChatDraft('Retry with view context');
      saveChatAutoSend(true);
      saveChatPendingActiveView(pendingSnapshot);
      window.dispatchEvent(new CustomEvent('cognitrix:chat-draft-ready'));
    });

    // First attempt fails and restores composer draft + pendingActiveViewRef.
    await waitFor(() => {
      expect(apiPost).toHaveBeenCalledTimes(1);
    });

    // Retry sending manually from the restored composer draft.
    const sendButton = await screen.findByRole('button', { name: /^Send/i });
    await user.click(sendButton);

    await waitFor(() => {
      expect(apiPost).toHaveBeenCalledTimes(2);
    });

    expect(apiPost.mock.calls[1]).toEqual([
      '/agents/chat',
      expect.objectContaining({
        message: 'Retry with view context',
        active_view: expect.objectContaining({
          route: '/settings/assistant',
          shell_mode: 'stage',
          stage: { kind: 'settings', section: 'assistant' },
          session_id: 'chat-pr23',
          project_id: 'proj-42',
        }),
      }),
    ]);
  });

  it('clears published stage when switching from Stage mode to Classic mode with no classic panel open', async () => {
    setShellMode('stage');
    let openStageFn: ReturnType<typeof useStage>['openStage'] | null = null;

    function StageController() {
      const stage = useStage();
      openStageFn = stage.openStage;
      return null;
    }

    render(
      <MemoryRouter initialEntries={['/home?chat=chat-pr23']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <StageProvider>
          <ActiveViewProvider>
            <StageController />
            <Home />
            <ActiveViewEcho />
          </ActiveViewProvider>
        </StageProvider>
      </MemoryRouter>,
    );

    await waitFor(() => {
      const snapshot = JSON.parse(screen.getByTestId('active-view-echo').textContent || '{}') as ActiveViewSnapshot;
      expect(snapshot.session_id).toBe('chat-pr23');
    });

    act(() => {
      openStageFn?.({ kind: 'settings', section: 'assistant' });
    });

    await waitFor(() => {
      const snapshot = JSON.parse(screen.getByTestId('active-view-echo').textContent || '{}') as ActiveViewSnapshot;
      expect(snapshot.stage).toEqual({ kind: 'settings', section: 'assistant' });
    });

    act(() => {
      setShellMode('classic');
    });

    await waitFor(() => {
      const snapshot = JSON.parse(screen.getByTestId('active-view-echo').textContent || '{}') as ActiveViewSnapshot;
      expect(snapshot.shell_mode).toBe('classic');
      expect(snapshot.stage).toBeUndefined();
    });

    setShellMode('stage');
  });
});
