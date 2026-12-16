import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { ChatMessage, ToolArtifact } from '@/context/SessionContext';
import Home from './Home';

const harness = vi.hoisted(() => ({
  messages: [] as ChatMessage[],
  onMessage: null as null | ((event: Record<string, unknown> & { type: string; artifacts?: ToolArtifact[] }) => void),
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
  { id: 'c1', title: 'Trip to Accra', message_count: 4, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-11-03T10:00:00Z' },
  { id: 'c2', title: 'Budget review', message_count: 2, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-11-01T10:00:00Z', pinned: true },
  { id: 'c3', title: 'Old notes', message_count: 2, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-10-01T10:00:00Z', archived: true },
]);
const apiPost = vi.hoisted(() => vi.fn());
const apiGet = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api', () => ({
  api: { get: apiGet, post: apiPost, patch: vi.fn(), delete: vi.fn().mockResolvedValue({ data: {} }) },
}));
vi.mock('@/context/SessionContext', () => ({ useSession: () => ({ ...harness }) }));
vi.mock('@/hooks/useResource', () => ({
  useResource: (path: string | null) => ({
    data: path === '/agents' ? [{ id: 'agent-1', name: 'Agent One' }]
      : path === '/sessions/chats' || path?.startsWith('/sessions/agents/') ? CHATS : [],
    loading: false,
    loadedPath: path,
    refetch: vi.fn(),
  }),
}));
vi.mock('@/components/HarnessLimits', () => ({
  LimitsGauge: () => null,
  OutOfUsageCard: ({ onUse, failedTurn }: { onUse: (m: { provider: string; model: string }) => void; failedTurn: unknown }) => (
    <button type="button" data-failed={JSON.stringify(failedTurn)} onClick={() => onUse({ provider: 'codex', model: 'gpt-6.2-sol' })}>use codex</button>
  ),
}));
vi.mock('@/hooks/useSSE', () => ({
  useSSE: ({ onMessage }: { onMessage: (event: { type: string }) => void }) => {
    harness.onMessage = onMessage;
    return { isConnected: true, error: null, reconnect: vi.fn(), streamId: 'stream-1' };
  },
}));

function renderHome() {
  return render(
    <MemoryRouter initialEntries={['/home']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
      <Home />
    </MemoryRouter>,
  );
}

describe('Home answering a turn that ran out of usage', () => {
  const history = [
    { role: 'user', type: 'text', content: 'First question' },
    { role: 'assistant', type: 'text', content: 'First answer' },
    { role: 'user', type: 'text', content: 'Second question' },
    { role: 'assistant', type: 'text', content: '[No answer: this request failed. limit]', turn_error: true },
  ];

  beforeEach(() => {
    apiPost.mockReset().mockResolvedValue({ data: {} });
    apiGet.mockReset().mockImplementation((path: string) =>
      Promise.resolve({ data: path === '/sessions/c1/chat' ? history : [] }));
    harness.setMessages.mockReset();
    harness.addMessage.mockReset();
    harness.messages = [
      { id: 'm0', role: 'user', content: 'First question' },
      { id: 'm1', role: 'assistant', content: 'First answer' },
      { id: 'm2', role: 'user', content: 'Second question' },
      { id: 'm3', role: 'assistant', content: '[No answer: this request failed. limit]', failed: true },
    ];
    localStorage.clear();
    localStorage.setItem('selectedAgentId', 'agent-1');
    localStorage.setItem('chatSession:agent-1', 'c1');
  });

  it('retries the failed turn itself, leaving an open edit and the draft alone', async () => {
    renderHome();
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/sessions/c1/chat', { params: { limit: 50 } }));
    const first = (await screen.findByText('First question')).closest('.group\\/msg') as HTMLElement;
    await userEvent.click(within(first).getByRole('button', { name: 'Edit' }));
    const box = screen.getByLabelText('Message the agent');
    await userEvent.clear(box);
    await userEvent.type(box, 'A draft in progress');
    await userEvent.click(screen.getByRole('button', { name: 'use codex' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(
      '/sessions/c1/rewind', { turn: 1, expected: 'Second question' },
    ));
    expect(apiPost).not.toHaveBeenCalledWith('/sessions/c1/rewind', expect.objectContaining({ turn: 0 }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(
      '/agents/chat', expect.objectContaining({ message: 'Second question', session_id: 'c1' }),
    ));
    expect(box).toHaveValue('A draft in progress');
    expect(screen.getByText(/Editing an earlier message/)).toBeInTheDocument();
  });

  it('only switches the model when the last turn was answered', async () => {
    harness.messages = harness.messages.slice(0, 2);
    renderHome();
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/sessions/c1/chat', { params: { limit: 50 } }));
    await userEvent.click(await screen.findByRole('button', { name: 'use codex' }));
    await new Promise((r) => setTimeout(r, 0));
    expect(apiPost).not.toHaveBeenCalledWith('/agents/chat', expect.anything());
    expect(apiPost).not.toHaveBeenCalledWith('/sessions/c1/rewind', expect.anything());
  });
});
