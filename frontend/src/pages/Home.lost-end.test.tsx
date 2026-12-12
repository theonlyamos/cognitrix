import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ChatMessage } from '@/context/SessionContext';
import type { ChatRunSummary } from '@/hooks/useChatRuns';
import Home from './Home';

const harness = vi.hoisted(() => ({
  messages: [] as ChatMessage[],
  onMessage: null as null | ((event: Record<string, unknown> & { type: string }) => void),
  setRuns: null as null | ((runs: ChatRunSummary[]) => void),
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
const CHATS = vi.hoisted(() => [
  { id: 'c1', title: 'Plain chat', message_count: 2, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-11-01T10:00:00Z' },
]);
const apiGet = vi.hoisted(() => vi.fn().mockResolvedValue({ data: [] }));
const apiPost = vi.hoisted(() => vi.fn().mockResolvedValue({ data: {} }));

vi.mock('@/lib/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  api: { get: apiGet, post: apiPost, delete: vi.fn().mockResolvedValue({ data: {} }) },
}));
vi.mock('@/context/SessionContext', () => ({ useSession: () => ({ ...harness }) }));
vi.mock('@/hooks/useResource', () => ({
  useResource: (path: string | null) => ({
    data: path === '/agents' ? [{ id: 'agent-1', name: 'Agent One' }] : path === '/sessions/chats' ? CHATS : [],
    loading: false,
    loadedPath: path,
    refetch: vi.fn(),
  }),
}));
vi.mock('@/hooks/useSSE', () => ({
  useSSE: ({ onMessage }: { onMessage: (event: { type: string }) => void }) => {
    harness.onMessage = onMessage;
    return { isConnected: true, error: null, reconnect: vi.fn(), streamId: 'stream-1' };
  },
}));
vi.mock('@/hooks/useChatRuns', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/hooks/useChatRuns')>(),
  useChatRuns: () => {
    const [runs, setRuns] = useState<ChatRunSummary[]>([]);
    harness.setRuns = setRuns;
    return { runs, runningIds: new Set(runs.map((r) => r.session_id)), refresh: vi.fn() };
  },
}));

const chatLoads = () => apiGet.mock.calls.filter(([path]) => path === '/sessions/c1/chat').length;

describe('Home turn whose end never arrived', () => {
  let now = Date.parse('2026-12-12T12:00:00Z');
  beforeEach(() => {
    apiGet.mockReset().mockResolvedValue({ data: [] });
    apiPost.mockReset().mockResolvedValue({ data: {} });
    harness.messages = [];
    harness.setIsStreaming.mockReset();
    localStorage.clear();
    localStorage.setItem('selectedAgentId', 'agent-1');
    vi.spyOn(Date, 'now').mockImplementation(() => now);
  });
  afterEach(() => vi.restoreAllMocks());

  it('ends a busy turn the run poll never listed once it has been busy a while', async () => {
    render(
      <MemoryRouter initialEntries={['/home?chat=c1']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <Home />
      </MemoryRouter>,
    );
    await waitFor(() => expect(chatLoads()).toBe(1));
    // Words arrive, then the stream goes quiet and its end is lost.
    act(() => harness.onMessage!({ type: 'generate', content: 'Done.', session_id: 'c1' }));
    // Polls right away find nothing: too early to call it over.
    act(() => harness.setRuns!([]));
    act(() => harness.setRuns!([]));
    expect(chatLoads()).toBe(1);
    now += 20_000;
    act(() => harness.setRuns!([]));
    expect(chatLoads()).toBe(1);
    act(() => harness.setRuns!([]));
    await waitFor(() => expect(chatLoads()).toBe(2));
    expect(harness.setIsStreaming).toHaveBeenLastCalledWith(false);
  });

  it('keeps waiting while the poll lists the run', async () => {
    render(
      <MemoryRouter initialEntries={['/home?chat=c1']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <Home />
      </MemoryRouter>,
    );
    await waitFor(() => expect(chatLoads()).toBe(1));
    act(() => harness.onMessage!({ type: 'generate', content: 'Working', session_id: 'c1' }));
    const run = { run_id: 'r1', session_id: 'c1', agent_id: 'agent-1', status: 'running', started_at: '' };
    now += 60_000;
    act(() => harness.setRuns!([run]));
    act(() => harness.setRuns!([{ ...run }]));
    act(() => harness.setRuns!([{ ...run }]));
    expect(chatLoads()).toBe(1);
  });

  it('leaves a message that is still uploading alone', async () => {
    // The server lists the run only once it has the whole message.
    apiPost.mockImplementation((path: string) => (path === '/agents/chat' ? new Promise(() => {}) : Promise.resolve({ data: {} })));
    render(
      <MemoryRouter initialEntries={['/home?chat=c1']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <Home />
      </MemoryRouter>,
    );
    await waitFor(() => expect(chatLoads()).toBe(1));
    const user = userEvent.setup();
    await user.type(screen.getByRole('combobox', { name: 'Message the agent' }), 'Here is a big file{enter}');
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/chat', expect.anything()));
    harness.setIsStreaming.mockClear();
    now += 20_000;
    act(() => harness.setRuns!([]));
    now += 15_000;
    act(() => harness.setRuns!([]));
    expect(chatLoads()).toBe(1);
    expect(harness.setIsStreaming).not.toHaveBeenCalledWith(false);
  });
});
