import { act, render, screen, waitFor } from '@testing-library/react';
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

describe('Home folders on the device a chat runs on', () => {
  const devices = [
    { id: 'laptop', name: 'Laptop', this: true, online: true },
    { id: 'remote', name: 'Remote', this: false, online: true },
  ];
  const SITE = { path: '/srv/site', access: 'write', name: 'site', primary: true };

  function serve(over: Record<string, () => unknown> = {}) {
    apiGet.mockImplementation(async (path: string) => {
      if (over[path]) return over[path]();
      if (path === '/devices') return { data: { grouped: true, mine: true, devices } };
      if (path === '/devices/chats/c1/runs-on') return { data: { runs_on: 'remote', running_on: null } };
      if (path === '/devices/chats/c1/folders') return { data: { folders: [SITE], defaults: null, device: 'remote' } };
      if (path === '/devices/remote/folders/defaults') return { data: { defaults: [], device: 'remote' } };
      return { data: [] };
    });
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

  it('shows the remote list, named for that device, and saves changes there', async () => {
    serve();
    apiPut.mockResolvedValue({ data: { folders: [], defaults: null, device: 'remote' } });
    renderHome();
    await userEvent.click(await screen.findByRole('button', { name: 'Folders: site. Change' }));
    expect(screen.getByText('FOLDERS ON REMOTE')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Remove site' }));
    expect(apiPut).toHaveBeenCalledWith('/devices/chats/c1/folders', { folders: [], device: 'remote' });
    expect(apiGet).toHaveBeenCalledWith('/devices/chats/c1/folders', { params: { device: 'remote' } });
  });

  it('waits for a folder removal to save before sending', async () => {
    serve();
    let done!: (value: unknown) => void;
    apiPut.mockImplementation((path: string) => (path === '/devices/chats/c1/folders'
      ? new Promise((resolve) => { done = resolve; }) : Promise.resolve({ data: {} })));
    renderHome();
    await userEvent.click(await screen.findByRole('button', { name: 'Folders: site. Change' }));
    await userEvent.click(screen.getByRole('button', { name: 'Remove site' }));
    await userEvent.type(screen.getByLabelText('Message the agent'), 'go{enter}');
    expect(apiPost).not.toHaveBeenCalledWith('/agents/chat', expect.anything());
    await act(async () => done({ data: { folders: [], defaults: null, device: 'remote' } }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/chat', expect.objectContaining({ session_id: 'c1' })));
  });

  it('never edits a list it could not read, and offers to try again', async () => {
    let fail = true;
    serve({
      '/devices/chats/c1/folders': () => (fail
        ? Promise.reject(Object.assign(new Error('offline'), { response: { status: 503, data: { detail: 'Remote is offline.' } } }))
        : { data: { folders: [SITE], defaults: null, device: 'remote' } }),
    });
    renderHome();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Add a folder' }))
      .toHaveAttribute('title', "Couldn't read the folders on Remote."));
    await userEvent.click(screen.getByRole('button', { name: 'Add a folder' }));
    expect(await screen.findByText("Couldn't read the folders on Remote.")).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Browse folders on Remote/ })).toBeNull();
    fail = false;
    await userEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByText('/srv/site')).toBeInTheDocument();
    expect(apiPut).not.toHaveBeenCalled();
  });

  it('holds the folder picker while the chat\'s device is still being read', async () => {
    let answer!: (value: unknown) => void;
    serve({
      '/devices/chats/c1/runs-on': () => new Promise((resolve) => { answer = resolve; }),
      '/folders/sessions/c1': () => ({ data: { folders: [{ path: '/local/work', access: 'write', name: 'local-work', primary: true }] } }),
    });
    renderHome();
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/devices/chats/c1/runs-on'));
    // Neither this install's folders nor the other device's yet.
    expect(screen.queryByRole('button', { name: /Add a folder|Folders:/ })).toBeNull();
    await act(async () => answer({ data: { runs_on: 'remote', running_on: null } }));
    expect(await screen.findByRole('button', { name: 'Folders: site. Change' })).toBeInTheDocument();
    expect(screen.queryByText('local-work')).toBeNull();
  });

  it('sends a new chat\'s picks with its first message, and drops them for the next new chat', async () => {
    localStorage.setItem('chatSession:agent-1', '');
    serve();
    apiPost.mockImplementation(async (path: string, body: { path?: string }) => (path === '/devices/remote/folders/check'
      ? { data: { path: body.path, access: 'write', name: 'one', primary: false } } : { data: {} }));
    renderHome();
    const pickRemote = async () => {
      await userEvent.click(await screen.findByRole('button', { name: /^Computer: / }));
      await userEvent.click(screen.getByRole('menuitemradio', { name: /Remote/ }));
    };
    await pickRemote();
    await userEvent.click(await screen.findByRole('button', { name: 'Add a folder' }));
    await userEvent.type(screen.getByPlaceholderText('or paste a folder path on Remote'), '/srv/one{enter}');
    expect(apiPost).toHaveBeenCalledWith('/devices/remote/folders/check', { path: '/srv/one' });
    await screen.findByRole('button', { name: 'Folders: one. Change' });

    // A fresh chat before sending: the picks stay with the discarded draft.
    await userEvent.click(screen.getByRole('link', { name: 'Start a fresh chat' }));
    await pickRemote();
    await screen.findByRole('button', { name: 'Add a folder' });
    await userEvent.type(screen.getByLabelText('Message the agent'), 'unrelated{enter}');
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/chat', expect.objectContaining({ message: 'unrelated' })));
    const sent = apiPost.mock.calls.find(([path]) => path === '/agents/chat')![1];
    expect(sent.runs_on).toBe('remote');
    expect(sent).not.toHaveProperty('device_folders');
  });

  it('sends picked folders with a new chat\'s first message', async () => {
    localStorage.setItem('chatSession:agent-1', '');
    serve();
    apiPost.mockImplementation(async (path: string, body: { path?: string }) => (path === '/devices/remote/folders/check'
      ? { data: { path: body.path, access: 'write', name: 'one', primary: false } } : { data: {} }));
    renderHome();
    await userEvent.click(await screen.findByRole('button', { name: /^Computer: / }));
    await userEvent.click(screen.getByRole('menuitemradio', { name: /Remote/ }));
    await userEvent.click(await screen.findByRole('button', { name: 'Add a folder' }));
    await userEvent.type(screen.getByPlaceholderText('or paste a folder path on Remote'), '/srv/one{enter}');
    await screen.findByRole('button', { name: 'Folders: one. Change' });
    await userEvent.type(screen.getByLabelText('Message the agent'), 'start{enter}');
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/chat', expect.objectContaining({
      message: 'start', runs_on: 'remote', device_folders: [expect.objectContaining({ path: '/srv/one', primary: true })],
    })));
  });

  it('saves a new chat\'s picks before resending when its first message never reached the device', async () => {
    localStorage.setItem('chatSession:agent-1', '');
    serve({
      '/devices/chats/c9/runs-on': () => ({ data: { runs_on: 'remote', running_on: null } }),
      '/devices/chats/c9/folders': () => ({ data: { folders: null, defaults: [], device: 'remote' } }),
    });
    apiPost.mockImplementation(async (path: string, body: { path?: string }) => (path === '/devices/remote/folders/check'
      ? { data: { path: body.path, access: 'write', name: 'one', primary: false } } : { data: {} }));
    apiPut.mockResolvedValue({ data: { folders: [{ path: '/srv/one', access: 'write', name: 'one', primary: true }], defaults: null, device: 'remote' } });
    renderHome();
    await userEvent.click(await screen.findByRole('button', { name: /^Computer: / }));
    await userEvent.click(screen.getByRole('menuitemradio', { name: /Remote/ }));
    await userEvent.click(await screen.findByRole('button', { name: 'Add a folder' }));
    await userEvent.type(screen.getByPlaceholderText('or paste a folder path on Remote'), '/srv/one{enter}');
    await screen.findByRole('button', { name: 'Folders: one. Change' });
    await userEvent.type(screen.getByLabelText('Message the agent'), 'start{enter}');
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/chat', expect.objectContaining({ message: 'start' })));
    // The chat was made here, but Remote was offline: the turn never ran there.
    await act(async () => harness.onMessage?.({ type: 'error', content: 'Remote is offline.', session_id: 'c9' }));
    expect(await screen.findByRole('button', { name: 'Folders: one. Change' })).toBeInTheDocument();
    apiPost.mockClear();
    await userEvent.type(screen.getByLabelText('Message the agent'), 'again{enter}');
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/chat', expect.objectContaining({ session_id: 'c9' })));
    expect(apiPut).toHaveBeenCalledWith('/devices/chats/c9/folders', {
      folders: [expect.objectContaining({ path: '/srv/one' })], device: 'remote',
    });
    expect(apiPut.mock.invocationCallOrder[0]).toBeLessThan(apiPost.mock.invocationCallOrder[0]);
  });
});
