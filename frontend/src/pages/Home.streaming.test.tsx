import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, useNavigate } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ChatMessage } from '@/context/SessionContext';
import { SessionProvider } from '@/context/SessionContext';
import Home from './Home';

// The real chat state (SessionProvider) with its grouped streamed words; the
// server, the live streams and the notifications are stand-ins.
const harness = vi.hoisted(() => ({
  onMessage: null as null | ((event: Record<string, unknown>) => void),
  onRunEvent: null as null | ((event: Record<string, unknown>) => void),
  push: vi.fn(),
}));
const CHATS = vi.hoisted(() => [
  { id: 'c1', title: 'First chat', message_count: 2, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-11-01T10:00:00Z' },
]);
const apiGet = vi.hoisted(() => vi.fn());
const apiPost = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  api: { get: apiGet, post: apiPost, delete: vi.fn().mockResolvedValue({ data: {} }) },
}));
vi.mock('@/components/ChatMessageRow', () => ({
  ChatMessageRow: ({ message }: { message: ChatMessage }) => <div data-testid="row">{message.content}</div>,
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
  useSSE: ({ onMessage }: { onMessage: (event: Record<string, unknown>) => void }) => {
    harness.onMessage = onMessage;
    return { isConnected: true, error: null, reconnect: vi.fn(), streamId: 'stream-1' };
  },
}));
vi.mock('@/hooks/useEventStream', () => ({
  useEventStream: ({ onEvent, enabled }: { onEvent: (frame: { data: Record<string, unknown> }) => void; enabled?: boolean }) => {
    if (enabled) harness.onRunEvent = (data) => onEvent({ data });
    return { isConnected: true, isConnecting: false, error: null, reconnect: vi.fn() };
  },
}));
vi.mock('@/context/NotificationsContext', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/context/NotificationsContext')>(),
  useOptionalNotifications: () => ({ push: harness.push }),
}));

let go: (to: string) => void = () => {};
function Nav() {
  go = useNavigate();
  return null;
}

function renderHome(entry = '/home') {
  return render(
    <MemoryRouter initialEntries={[entry]} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
      <SessionProvider>
        <Nav />
        <Home />
      </SessionProvider>
    </MemoryRouter>,
  );
}

/** A saved chat of `turns` question-and-answer pairs. */
const saved = (turns: number, extra: Array<{ role: string; content: string }> = []) => ({
  data: [
    ...Array.from({ length: turns }, (_, i) => [
      { role: 'user', type: 'text', content: `question ${i}` },
      { role: 'assistant', type: 'text', content: `answer ${i}` },
    ]).flat(),
    ...extra,
  ],
});
const rows = () => screen.queryAllByTestId('row').length;

describe('Home streaming, chat switching and the long-chat window', () => {
  beforeEach(() => {
    harness.onMessage = null;
    harness.onRunEvent = null;
    harness.push.mockReset();
    apiGet.mockReset().mockResolvedValue({ data: [] });
    apiPost.mockReset().mockResolvedValue({ data: {} });
    localStorage.clear();
    localStorage.setItem('selectedAgentId', 'agent-1');
    Element.prototype.scrollTo = vi.fn();
    // Scrolling is watched, but the top of a long chat never comes near by itself.
    vi.stubGlobal('IntersectionObserver', class {
      observe() {}
      unobserve() {}
      disconnect() {}
      takeRecords() { return []; }
    });
  });
  afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

  it('notifies a background reply with its last words, not what was drawn before them', async () => {
    vi.spyOn(document, 'hasFocus').mockReturnValue(false);
    apiGet.mockImplementation((path: string) => Promise.resolve(path === '/sessions/c1/chat' ? saved(1) : { data: [] }));
    apiPost.mockImplementation((path: string) => Promise.resolve(
      path === '/agents/chat' ? { data: { session_id: 'c1', status: 'started' } } : { data: {} },
    ));
    renderHome('/home?chat=c1');
    expect(await screen.findByText('answer 0')).toBeInTheDocument();
    fireEvent.change(screen.getByRole('combobox', { name: 'Message the agent' }), { target: { value: 'Say hello' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    expect(await screen.findByText('Say hello')).toBeInTheDocument();
    act(() => {
      harness.onMessage!({ type: 'generate', content: 'Hello ' });
      // Inside the grouping wait: still waiting when the turn ends.
      harness.onMessage!({ type: 'generate', content: 'world' });
      harness.onMessage!({ type: 'turn_complete' });
    });
    await waitFor(() => expect(harness.push).toHaveBeenCalledTimes(1));
    expect(harness.push.mock.calls[0][0]).toMatchObject({ event: 'chat_reply', body: 'Hello world' });
  });

  it('switches back from "Thinking" when a reconnected run writes straight away', async () => {
    apiGet.mockImplementation((path: string) => Promise.resolve(
      path === '/sessions/c1/chat' ? saved(1)
        : path === '/agents/runs' ? { data: { runs: [{ run_id: 'r1', session_id: 'c1', history_len: 2 }] } }
          : { data: [] },
    ));
    renderHome('/home?chat=c1');
    await waitFor(() => expect(harness.onRunEvent).not.toBeNull());
    act(() => harness.onRunEvent!({ type: 'run_attached', session_id: 'c1', run_id: 'r1', prompt: 'next question' }));
    act(() => harness.onRunEvent!({ type: 'generate', session_id: 'c1', content: 'Part one' }));
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
    // The stream reconnects and the run writes again before the page is drawn.
    act(() => {
      harness.onRunEvent!({ type: 'run_attached', session_id: 'c1', run_id: 'r1', prompt: 'next question' });
      harness.onRunEvent!({ type: 'generate', session_id: 'c1', content: 'Part one again' });
    });
    expect(await screen.findByText('Part one again')).toBeInTheDocument();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });

  it('reads a chat again when it is reopened after New chat left its first read behind', async () => {
    let answerFirst!: (value: unknown) => void;
    let reads = 0;
    apiGet.mockImplementation((path: string) => {
      if (path === '/sessions/c1/chat') {
        reads += 1;
        if (reads === 1) return new Promise((resolve) => { answerFirst = resolve; });
        return Promise.resolve(saved(1));
      }
      return Promise.resolve({ data: [] });
    });
    renderHome('/home?chat=c1');
    await waitFor(() => expect(reads).toBe(1));
    act(() => go('/home?new=1'));
    // New chat settles (the address drops the chat), then the chat is clicked again.
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 400)); });
    act(() => go('/home?chat=c1'));
    await waitFor(() => expect(reads).toBe(2));
    expect(await screen.findByText('answer 0')).toBeInTheDocument();
    // The first, abandoned read answering late changes nothing.
    await act(async () => answerFirst(saved(1, [{ role: 'user', content: 'stale' }])));
    expect(screen.queryByText('stale')).not.toBeInTheDocument();
  });

  it('keeps the earlier messages shown when the same chat reloads after a send', async () => {
    let turns = 50;
    apiGet.mockImplementation((path: string) => Promise.resolve(path === '/sessions/c1/chat' ? saved(turns) : { data: [] }));
    apiPost.mockImplementation((path: string) => Promise.resolve(
      path === '/agents/chat' ? { data: { session_id: 'c1', status: 'started' } } : { data: {} },
    ));
    renderHome('/home?chat=c1');
    expect(await screen.findByText('answer 49')).toBeInTheDocument();
    expect(rows()).toBe(30);

    fireEvent.click(screen.getByRole('button', { name: 'Show earlier messages' }));
    expect(rows()).toBe(60);
    // Sending goes back to the newest messages.
    fireEvent.change(screen.getByRole('combobox', { name: 'Message the agent' }), { target: { value: 'question 50' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    expect(await screen.findByText('question 50')).toBeInTheDocument();
    expect(rows()).toBeLessThanOrEqual(31);
    fireEvent.click(screen.getByRole('button', { name: 'Show earlier messages' }));
    const shown = rows();
    expect(shown).toBeGreaterThan(50);

    // The turn ends and the chat is read again: its messages get new ids,
    // which is not a new message sent.
    turns = 51;
    act(() => harness.onMessage!({ type: 'run_resync', session_id: 'c1' }));
    expect(await screen.findByText('answer 50')).toBeInTheDocument();
    expect(rows()).toBeGreaterThanOrEqual(shown);
  });
});
