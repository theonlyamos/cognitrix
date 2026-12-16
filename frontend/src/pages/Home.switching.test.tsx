import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { memo } from 'react';
import { MemoryRouter, useLocation, useNavigate } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { ChatMessage } from '@/context/SessionContext';
import { getUiMode } from '@/lib/uiMode';
import Home from './Home';

const harness = vi.hoisted(() => ({
  messages: [] as ChatMessage[],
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

vi.mock('@/lib/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  api: { get: apiGet, post: vi.fn().mockResolvedValue({ data: {} }), delete: vi.fn().mockResolvedValue({ data: {} }) },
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
  useSSE: () => ({ isConnected: true, error: null, reconnect: vi.fn(), streamId: 'stream-1' }),
}));

let go: (to: string) => void = () => {};
function Nav() {
  go = useNavigate();
  const location = useLocation();
  return <div data-testid="where">{location.pathname}{location.search}</div>;
}

function renderHome(entry: string) {
  return render(
    <MemoryRouter initialEntries={[entry]} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
      <Nav />
      <Home />
    </MemoryRouter>,
  );
}

const history = (text: string) => ({ data: [{ role: 'user', content: text }, { role: 'assistant', content: `${text} reply` }] });
const shown = () => ((harness.setMessages.mock.calls[harness.setMessages.mock.calls.length - 1]?.[0] as ChatMessage[] | undefined) ?? []).map((m) => m.content).join(' | ');

describe('Home switching chats and typing', () => {
  beforeEach(() => {
    apiGet.mockReset().mockResolvedValue({ data: [] });
    harness.setMessages.mockReset();
    harness.messages = [];
    rowRenders.count = 0;
    localStorage.clear();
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
    renderHome('/home?chat=c1');
    await screen.findByRole('combobox');

    expect(screen.getByRole('group', { name: /app mode/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /switch to chill mode/i })).toBeInTheDocument();

    fireEvent.keyDown(window, { ctrlKey: true, shiftKey: true, code: 'Period', key: '>' });

    await waitFor(() => expect(screen.getByTestId('where')).toHaveTextContent('/chill'));
    expect(getUiMode()).toBe('chill');
  });
});
