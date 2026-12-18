import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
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
  { id: 'c1', title: 'Plain chat', message_count: 2, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-11-01T10:00:00Z' },
  {
    id: 'c2', title: 'Find the release date', message_count: 2, kind: 'agent', agent_id: 'agent-1', team_id: null,
    updated_at: '2026-11-02T10:00:00Z', started_by: { agent_id: 'agent-2', agent_name: 'Boss', session_id: 'c0' },
  },
]);
const apiPost = vi.hoisted(() => vi.fn().mockResolvedValue({ data: {} }));
const apiGet = vi.hoisted(() => vi.fn().mockResolvedValue({ data: [] }));

vi.mock('@/lib/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  api: { get: apiGet, post: apiPost, delete: vi.fn().mockResolvedValue({ data: {} }) },
}));
vi.mock('@/context/SessionContext', () => ({ useSession: () => ({ ...harness }) }));
vi.mock('@/hooks/useResource', () => ({
  useResource: (path: string | null) => ({
    data: path === '/agents'
      ? [{ id: 'agent-1', name: 'Agent One' }, { id: 'agent-2', name: 'Boss' }]
      : path === '/sessions/chats' ? CHATS : [],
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

function renderHome(entry = '/home') {
  return render(
    <MemoryRouter initialEntries={[entry]} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
      <Home />
    </MemoryRouter>,
  );
}

describe('Home chats started by agents', () => {
  beforeEach(() => {
    apiGet.mockReset().mockResolvedValue({ data: [] });
    apiPost.mockReset().mockResolvedValue({ data: {} });
    harness.messages = [];
    localStorage.clear();
    localStorage.setItem('selectedAgentId', 'agent-1');
    localStorage.setItem('chatSession:agent-1', '');
  });

  it('keeps a pairing card open with sign-in guidance and lets the person deny it', async () => {
    harness.messages = [{ id: 'm1', role: 'user', content: 'Pair my computer' }];
    const detail = 'Sign out and in again on this device, then approve it.';
    let rejectApproval!: (reason: unknown) => void;
    const pending = new Promise((_resolve, reject) => { rejectApproval = reject; });
    apiPost.mockImplementation((path: string, body: { approved?: boolean }) =>
      path === '/agents/approval' && body.approved ? pending : Promise.resolve({ data: {} }));
    renderHome('/home?chat=c2');
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/sessions/c2/chat', { params: { limit: 50 } }));
    act(() => harness.onMessage!({
      type: 'approval_request', request_id: 'pair', tool_name: 'manage_paired_computers',
      risk_level: 'high', always_ask: true,
    }));
    const approve = await screen.findByRole('button', { name: /^approve$/i });
    fireEvent.click(approve);
    expect(approve).toBeDisabled();
    fireEvent.click(approve);
    expect(apiPost.mock.calls.filter(([path]) => path === '/agents/approval')).toHaveLength(1);
    await act(async () => rejectApproval({ isAxiosError: true, response: { status: 409, data: { detail } } }));
    expect(await screen.findByText(detail)).toBeVisible();
    expect(approve).toBeEnabled();
    fireEvent.click(screen.getByRole('button', { name: /^deny$/i }));
    await waitFor(() => expect(approve).not.toBeInTheDocument());
    expect(apiPost).toHaveBeenCalledWith('/agents/approval', { request_id: 'pair', approved: false, remember: false });
  });

  it('directs device-bound approvals to the runner until it resolves the card', async () => {
    harness.messages = [{ id: 'm1', role: 'user', content: 'Pair my computer' }];
    renderHome('/home?chat=c2');
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/sessions/c2/chat', { params: { limit: 50 } }));
    act(() => harness.onMessage!({
      type: 'approval_request', request_id: 'pair', tool_name: 'manage_paired_computers',
      risk_level: 'high', answer_on_device: 'Laptop',
    }));
    const notice = await screen.findByText('Open this chat on Laptop to answer this request.');
    expect(screen.queryByRole('button', { name: /^approve$/i })).not.toBeInTheDocument();
    act(() => harness.onMessage!({ type: 'approval_resolved', request_id: 'pair' }));
    expect(notice).not.toBeInTheDocument();
  });

  it('opens the chat named in the link', async () => {
    renderHome('/home?chat=c2');
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/sessions/c2/chat', { params: { limit: 50 } }));
  });

  it('shows a parent-chat back-link banner when started_by has a session_id', async () => {
    renderHome('/home?chat=c2');
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/sessions/c2/chat', { params: { limit: 50 } }));
    const banner = await screen.findByRole('region', { name: 'Parent chat' });
    expect(banner).toHaveTextContent('Started by Boss');
    const backLink = screen.getByRole('link', { name: /back to parent chat/i });
    expect(backLink).toHaveAttribute('href', '/home?chat=c0');
  });

  it('omits the parent-chat banner for chats without started_by', async () => {
    renderHome('/home?chat=c1');
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/sessions/c1/chat', { params: { limit: 50 } }));
    expect(screen.queryByRole('region', { name: 'Parent chat' })).toBeNull();
  });

  it('opens a swarm worker deep link via GET /sessions/{id} fallback when omitted from /sessions/chats', async () => {
    apiGet.mockImplementation(async (url: string) => {
      if (url === '/sessions/chats') return { data: CHATS };
      if (url === '/sessions/worker-chat-99') {
        return {
          data: {
            id: 'worker-chat-99',
            title: 'Worker task',
            agent_id: 'agent-1',
            started_by: { agent_id: 'agent-2', agent_name: 'Boss', session_id: 'c1' },
          },
        };
      }
      return { data: [] };
    });

    renderHome('/home?chat=worker-chat-99');
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/sessions/worker-chat-99'));
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/sessions/worker-chat-99/chat', { params: { limit: 50 } }));

    const banner = await screen.findByRole('region', { name: 'Parent chat' });
    expect(banner).toHaveTextContent('Started by Boss');
    const backLink = screen.getByRole('link', { name: /back to parent chat/i });
    expect(backLink).toHaveAttribute('href', '/home?chat=c1');

    // Clicking "Back to parent chat" immediately navigates back to c1 without a 200 ms no-op.
    fireEvent.click(backLink);
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/sessions/c1/chat', { params: { limit: 50 } }));
  });
});
