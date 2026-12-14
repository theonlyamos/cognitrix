import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ChatMessage } from '@/context/SessionContext';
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
  stopRunningTools: vi.fn(),
  failRunningTools: vi.fn(),
  markTurnDuration: vi.fn(),
  clearMessages: vi.fn(),
  setMessages: vi.fn(),
}));
const CHATS = vi.hoisted(() => [
  { id: 'c1', title: 'Plain chat', message_count: 2, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-11-01T10:00:00Z' },
]);
const RECORDINGS = vi.hoisted(() => ({
  recordings: [
    { id: 'rec-1', source: 'desktop', run_id: 'run-1', chat_id: 'c1', started_at: '2026-12-14T10:00:30Z', duration_s: 42, size: 1000, mime: 'video/webm', status: 'ready' },
  ],
}));
const apiGet = vi.hoisted(() => vi.fn().mockResolvedValue({ data: [] }));
const apiPost = vi.hoisted(() => vi.fn().mockResolvedValue({ data: {} }));
const apiPatch = vi.hoisted(() => vi.fn().mockResolvedValue({ data: {} }));

vi.mock('@/lib/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  api: { get: apiGet, post: apiPost, patch: apiPatch, delete: vi.fn().mockResolvedValue({ data: {} }) },
}));
const blob = vi.hoisted(() => vi.fn((_id: string, _v: string, enabled: boolean, endpoint?: string) =>
  ({ url: enabled ? `blob:${endpoint}` : null, state: enabled ? 'ready' : 'idle', retry: () => {} })));
vi.mock('@/hooks/useArtifactBlob', () => ({ useArtifactBlob: blob }));
vi.mock('@/context/SessionContext', () => ({ useSession: () => ({ ...harness }) }));
vi.mock('@/hooks/useResource', () => ({
  useResource: (path: string | null) => ({
    data: path === '/agents' ? [{ id: 'agent-1', name: 'Agent One' }]
      : path === '/sessions/chats' ? CHATS
        : path === '/recordings?chat_id=c1' ? RECORDINGS : [],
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

const chatLoads = () => apiGet.mock.calls.filter(([path]) => path === '/sessions/c1/chat').length;
const renderHome = () => render(
  <MemoryRouter initialEntries={['/home?chat=c1']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
    <Home />
  </MemoryRouter>,
);

describe('Home recordings', () => {
  beforeEach(() => {
    apiGet.mockReset().mockResolvedValue({ data: [] });
    apiPatch.mockReset().mockResolvedValue({ data: {} });
    blob.mockClear();
    harness.messages = [
      { id: 'u1', role: 'user', content: 'Check the site', timestamp: '2026-12-14T10:00:00Z' },
      { id: 'a1', role: 'assistant', content: 'Done, it loads.' },
    ];
    localStorage.clear();
    localStorage.setItem('selectedAgentId', 'agent-1');
  });
  afterEach(() => vi.restoreAllMocks());

  it('shows a red Recording mark in the header from started until stopped', async () => {
    renderHome();
    await waitFor(() => expect(chatLoads()).toBe(1));
    const header = screen.getByRole('banner');
    expect(within(header).queryByTitle('This chat is being recorded')).toBeNull();
    act(() => harness.onMessage!({ type: 'recording', id: 'rec-2', state: 'started', session_id: 'c1' }));
    expect(within(header).getByTitle('This chat is being recorded')).toHaveTextContent('Recording');
    act(() => harness.onMessage!({ type: 'recording', id: 'rec-2', state: 'stopped', session_id: 'c1' }));
    expect(within(header).queryByTitle('This chat is being recorded')).toBeNull();
  });

  it('drops the mark when the server lists the recording as finished, even if the stop was missed', async () => {
    renderHome();
    await waitFor(() => expect(chatLoads()).toBe(1));
    // rec-1 is listed as ready: a late "started" for it doesn't light the mark.
    act(() => harness.onMessage!({ type: 'recording', id: 'rec-1', state: 'started', session_id: 'c1' }));
    expect(within(screen.getByRole('banner')).queryByTitle('This chat is being recorded')).toBeNull();
  });

  it('shows the chat\'s recording under the turn that made it', async () => {
    renderHome();
    await waitFor(() => expect(chatLoads()).toBe(1));
    const card = await screen.findByRole('figure', { name: 'Recording from Sandbox desktop' });
    expect(within(card).getByText('0:42')).toBeInTheDocument();
    // Nothing downloads until the person asks to watch it.
    expect(card.querySelector('video')).toBeNull();
    expect(blob.mock.calls.some(([, , enabled]) => enabled)).toBe(false);
    await userEvent.setup().click(within(card).getByRole('button', { name: /^Play recording from / }));
    expect(blob).toHaveBeenLastCalledWith('rec-1', 'original', true, '/recordings/rec-1/video');
    expect(card.querySelector('video')).toHaveAttribute('src', 'blob:/recordings/rec-1/video');
  });

  it('saves "Record this chat" on the chat', async () => {
    renderHome();
    await waitFor(() => expect(chatLoads()).toBe(1));
    const user = userEvent.setup();
    if (!screen.queryByRole('switch', { name: 'Record this chat' })) {
      await user.click(screen.getByRole('button', { name: 'Chat sidebar' }));
    }
    const toggle = await screen.findByRole('switch', { name: 'Record this chat' });
    expect(toggle).toHaveAttribute('aria-checked', 'false');
    await user.click(toggle);
    await waitFor(() => expect(apiPatch).toHaveBeenCalledWith('/sessions/c1', { record: true }));
    expect(toggle).toHaveAttribute('aria-checked', 'true');
  });
});
