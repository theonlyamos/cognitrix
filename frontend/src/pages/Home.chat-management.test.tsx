import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Link, MemoryRouter } from 'react-router-dom';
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
const apiPut = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  api: { get: apiGet, post: apiPost, put: apiPut, patch: vi.fn(), delete: vi.fn().mockResolvedValue({ data: {} }) },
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
vi.mock('@/hooks/useSSE', () => ({
  useSSE: ({ onMessage }: { onMessage: (event: { type: string }) => void }) => {
    harness.onMessage = onMessage;
    return { isConnected: true, error: null, reconnect: vi.fn(), streamId: 'stream-1' };
  },
}));

function renderHome() {
  return render(
    <MemoryRouter initialEntries={['/home']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
      <Link to="/home?new=1">Start a fresh chat</Link>
      <Home />
    </MemoryRouter>,
  );
}

describe('Home edit and regenerate', () => {
  const history = [
    { role: 'user', type: 'text', content: 'First question' },
    { role: 'assistant', type: 'text', content: 'First answer' },
    { role: 'user', type: 'text', content: 'Second question' },
    { role: 'assistant', type: 'text', content: 'Second answer' },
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
      { id: 'm3', role: 'assistant', content: 'Second answer' },
    ];
    localStorage.clear();
    localStorage.setItem('selectedAgentId', 'agent-1');
    localStorage.setItem('chatSession:agent-1', 'c1');
  });

  it('regenerates the last reply by rewinding to the last question', async () => {
    renderHome();
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/sessions/c1/chat', { params: { limit: 50 } }));
    const regenerate = await screen.findAllByRole('button', { name: 'Regenerate' });
    expect(regenerate).toHaveLength(1);
    await userEvent.click(regenerate[0]);
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(
      '/sessions/c1/rewind', { turn: 1, expected: 'Second question' },
    ));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(
      '/agents/chat', expect.objectContaining({ message: 'Second question', session_id: 'c1' }),
    ));
    expect(harness.setMessages).toHaveBeenCalledWith(harness.messages.slice(0, 2));
  });

  it('puts an earlier message back in the box and replaces it on send', async () => {
    renderHome();
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/sessions/c1/chat', { params: { limit: 50 } }));
    const first = (await screen.findByText('First question')).closest('.group\\/msg') as HTMLElement;
    await userEvent.click(within(first).getByRole('button', { name: 'Edit' }));
    const box = screen.getByLabelText('Message the agent');
    expect(box).toHaveValue('First question');
    expect(screen.getByText(/Editing an earlier message/)).toBeInTheDocument();
    await userEvent.clear(box);
    await userEvent.type(box, 'A better question');
    await userEvent.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(
      '/sessions/c1/rewind', { turn: 0, expected: 'First question' },
    ));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(
      '/agents/chat', expect.objectContaining({ message: 'A better question' }),
    ));
  });
});

describe('Home chat device selection', () => {
  // The computer chip names the device running the chat instead of the usual computer.
  const HERE = /^Computer: (Sandbox|This Computer)$/;
  const route = '/devices/chats/c1/runs-on';
  const devices = [
    { id: 'laptop', name: 'Laptop', this: true, online: true },
    { id: 'remote', name: 'Remote', this: false, online: true },
  ];

  function openWithTarget(target: string | null, members = devices) {
    apiGet.mockImplementation(async (path: string) => {
      if (path === '/devices') return { data: { grouped: true, mine: true, devices: members } };
      if (path === route) return { data: { runs_on: target, running_on: null } };
      return { data: [] };
    });
    renderHome();
  }

  beforeEach(() => {
    localStorage.clear();
    localStorage.setItem('selectedAgentId', 'agent-1');
    localStorage.setItem('chatSession:agent-1', 'c1');
    apiGet.mockReset();
    apiPut.mockReset();
    apiPost.mockReset().mockResolvedValue({ data: {} });
    harness.messages = [];
  });

  it('starts a fresh chat on the sending device after viewing a remote chat', async () => {
    openWithTarget('remote');
    await screen.findByRole('button', { name: /^Computer: Remote$/ });
    await userEvent.click(screen.getByRole('link', { name: 'Start a fresh chat' }));
    await screen.findByRole('button', { name: HERE });
    await userEvent.type(screen.getByLabelText('Message the agent'), 'fresh draft{enter}');
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/chat', expect.objectContaining({ message: 'fresh draft' })));
    const payload = apiPost.mock.calls.find(([path]) => path === '/agents/chat')![1];
    expect(payload).not.toHaveProperty('session_id');
    expect(payload).not.toHaveProperty('runs_on');
  });

  it('keeps the explicitly pinned device when sending from it', async () => {
    openWithTarget('laptop');
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith(route));
    await screen.findByRole('button', { name: HERE });
    await userEvent.type(screen.getByLabelText('Message the agent'), 'continue{enter}');
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/chat', expect.objectContaining({ session_id: 'c1' })));
    expect(apiPost.mock.calls.find(([path]) => path === '/agents/chat')![1]).not.toHaveProperty('runs_on');
    expect(apiPut).not.toHaveBeenCalled();
  });

  it('clears a removed pin even when only this device remains in the group', async () => {
    apiPut.mockResolvedValue({ data: { runs_on: null, running_on: null } });
    openWithTarget('removed', [devices[0]]);
    await userEvent.click(await screen.findByRole('button', { name: /^Computer: Removed device$/ }));
    await userEvent.click(screen.getByRole('menuitemradio', { name: /^(Sandbox|This Computer)/ }));
    expect(apiPut).toHaveBeenCalledWith(route, { device: null, computer: null });
    await screen.findByRole('button', { name: HERE });
    await userEvent.type(screen.getByLabelText('Message the agent'), 'continue locally{enter}');
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/chat', expect.objectContaining({ session_id: 'c1' })));
  });

  it('keeps the draft when a send is waiting for a device choice that fails to save', async () => {
    let fail!: (error: Error) => void;
    apiPut.mockImplementation(() => new Promise((_resolve, reject) => { fail = reject; }));
    openWithTarget('laptop');
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith(route));
    await userEvent.click(await screen.findByRole('button', { name: HERE }));
    await userEvent.click(screen.getByRole('menuitemradio', { name: /Remote/ }));
    expect(apiPut).toHaveBeenCalledWith(route, { device: 'remote', computer: null });
    const composer = screen.getByLabelText('Message the agent');
    await userEvent.type(composer, 'keep this{enter}');
    expect(apiPost).not.toHaveBeenCalledWith('/agents/chat', expect.anything());
    await act(async () => fail(new Error('offline')));
    expect(await screen.findByRole('alert')).toBeVisible();
    await userEvent.type(composer, '{enter}');
    expect(composer).toHaveValue('keep this');
    expect(apiPost).not.toHaveBeenCalledWith('/agents/chat', expect.anything());
  });

  it('lets a pick of the usual computer clear a failed device save, and sends after it', async () => {
    apiPut.mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValue({ data: { runs_on: null, running_on: null, computer: null } });
    openWithTarget(null);
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith(route));
    await userEvent.click(await screen.findByRole('button', { name: HERE }));
    await userEvent.click(screen.getByRole('menuitemradio', { name: /Remote/ }));
    expect(await screen.findByRole('alert')).toBeVisible();
    await userEvent.click(screen.getByRole('button', { name: HERE }));
    await userEvent.click(screen.getByRole('menuitemradio', { name: /^(Sandbox|This Computer)/ }));
    await waitFor(() => expect(apiPut).toHaveBeenLastCalledWith(route, { device: null, computer: null }));
    await userEvent.type(screen.getByLabelText('Message the agent'), 'here then{enter}');
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/chat', expect.objectContaining({ session_id: 'c1' })));
  });

  it('sends a new chat\'s device pick with an explicit usual computer', async () => {
    localStorage.setItem('chatSession:agent-1', '');
    openWithTarget(null);
    await userEvent.click(await screen.findByRole('button', { name: HERE }));
    await userEvent.click(screen.getByRole('menuitemradio', { name: /Remote/ }));
    await userEvent.type(screen.getByLabelText('Message the agent'), 'over there{enter}');
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/chat',
      expect.objectContaining({ runs_on: 'remote', computer: null })));
    expect(apiPut).not.toHaveBeenCalled();
  });

  it('abandons a waiting send when the person switches to a new chat', async () => {
    let saved!: (response: unknown) => void;
    apiPut.mockImplementation(() => new Promise((resolve) => { saved = resolve; }));
    openWithTarget('laptop');
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith(route));
    await userEvent.click(await screen.findByRole('button', { name: HERE }));
    await userEvent.click(screen.getByRole('menuitemradio', { name: /Remote/ }));
    await userEvent.type(screen.getByLabelText('Message the agent'), 'old chat only{enter}');
    await userEvent.click(screen.getByRole('link', { name: 'Start a fresh chat' }));
    await act(async () => saved({ data: { runs_on: 'remote', running_on: null } }));
    expect(screen.getByRole('button', { name: HERE })).toBeEnabled();
    expect(apiPost).not.toHaveBeenCalledWith('/agents/chat', expect.anything());
  });

  it('drops a draft device choice when enabling incognito', async () => {
    localStorage.setItem('chatSession:agent-1', '');
    openWithTarget(null);
    await userEvent.click(await screen.findByRole('button', { name: HERE }));
    await userEvent.click(screen.getByRole('menuitemradio', { name: /Remote/ }));
    await userEvent.click(screen.getByRole('button', { name: 'More options' }));
    await userEvent.click(screen.getByRole('menuitemcheckbox', { name: 'Incognito' }));
    expect(screen.queryByRole('button', { name: /^Computer:/ })).not.toBeInTheDocument();
    await userEvent.type(screen.getByLabelText('Message the agent'), 'private{enter}');
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/chat', expect.objectContaining({ incognito: true })));
    expect(apiPost.mock.calls.find(([path]) => path === '/agents/chat')![1]).not.toHaveProperty('runs_on');
  });
});
