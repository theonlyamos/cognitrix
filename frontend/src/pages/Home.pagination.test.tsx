import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, useNavigate } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { SessionProvider } from '@/context/SessionContext';
import Home from './Home';

const CHATS = vi.hoisted(() => [
  { id: 'c1', title: 'Long chat', message_count: 100, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-12-16T08:00:00Z' },
  { id: 'c2', title: 'Other chat', message_count: 2, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-12-16T08:05:00Z' },
]);
const apiGet = vi.hoisted(() => vi.fn());
const apiPost = vi.hoisted(() => vi.fn());
const runStream = vi.hoisted(() => ({ onEvent: null as ((msg: { data: Record<string, unknown> }) => void) | null }));

vi.mock('@/lib/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  api: {
    get: apiGet,
    post: apiPost,
    delete: vi.fn().mockResolvedValue({ data: {} }),
  },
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
vi.mock('@/hooks/useEventStream', () => ({
  useEventStream: ({ onEvent, enabled }: { onEvent: (msg: { data: Record<string, unknown> }) => void; enabled?: boolean }) => {
    runStream.onEvent = enabled ? onEvent : null;
  },
}));

let go: (to: string) => void = () => {};
function Nav() {
  go = useNavigate();
  return null;
}

function renderHome(entry = '/home?chat=c1') {
  return render(
    <SessionProvider>
      <MemoryRouter initialEntries={[entry]} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <Nav />
        <Home />
      </MemoryRouter>
    </SessionProvider>,
  );
}

describe('Home paginated transcript', () => {
  beforeEach(() => {
    apiGet.mockReset().mockResolvedValue({ data: [] });
    apiPost.mockReset().mockResolvedValue({ data: {} });
    runStream.onEvent = null;
    localStorage.clear();
    localStorage.setItem('selectedAgentId', 'agent-1');
  });

  it('fetches only the latest page on open, loads older pages on demand, and preserves scroll position', async () => {
    apiGet.mockImplementation((path: string, config?: { params?: { limit?: number; before?: number } }) => {
      if (path === '/sessions/c1/chat' && config?.params?.before === undefined) {
        return Promise.resolve({
          data: {
            messages: [
              { role: 'user', type: 'text', content: 'Recent question' },
              { role: 'assistant', type: 'text', content: 'Recent answer' },
            ],
            total: 4,
            has_more: true,
            next_before: 2,
            start_index: 2,
            prior_turns: 1,
          },
        });
      }
      if (path === '/sessions/c1/chat' && config?.params?.before === 2) {
        return Promise.resolve({
          data: {
            messages: [
              { role: 'user', type: 'text', content: 'Older question' },
              { role: 'assistant', type: 'text', content: 'Older answer' },
            ],
            total: 4,
            has_more: false,
            next_before: null,
            start_index: 0,
            prior_turns: 0,
          },
        });
      }
      return Promise.resolve({ data: [] });
    });

    const { container } = renderHome('/home?chat=c1');
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/sessions/c1/chat', { params: { limit: 50 } }));
    expect(await screen.findByText('Recent question')).toBeInTheDocument();
    expect(screen.queryByText('Older question')).not.toBeInTheDocument();

    const showEarlierBtn = screen.getByRole('button', { name: 'Show earlier messages' });
    const sentinel = showEarlierBtn.parentElement as HTMLElement;
    const scroller = container.querySelector('.overflow-y-auto') as HTMLElement;
    const anchorRow = sentinel.nextElementSibling as HTMLElement;
    expect(scroller).toBeTruthy();
    expect(anchorRow).toBeTruthy();

    // Simulate the user scrolled up (not pinned at bottom) so scroll anchoring runs.
    Object.defineProperty(scroller, 'scrollHeight', { value: 2000, configurable: true });
    Object.defineProperty(scroller, 'clientHeight', { value: 600, configurable: true });
    scroller.scrollTop = 200;
    fireEvent.wheel(scroller, { deltaY: -100 });

    // Anchor sits at top=50 before older rows mount and shifts to top=450 once older rows are in the DOM (+400px).
    vi.spyOn(scroller, 'getBoundingClientRect').mockReturnValue({ top: 0 } as DOMRect);
    vi.spyOn(anchorRow, 'getBoundingClientRect').mockImplementation(() => ({
      top: scroller.textContent?.includes('Older question') ? 450 : 50,
    } as DOMRect));

    await userEvent.click(showEarlierBtn);
    expect(await screen.findByText('Older question')).toBeInTheDocument();
    expect(apiGet).toHaveBeenCalledWith('/sessions/c1/chat', { params: { limit: 50, before: 2 } });
    // Scroll position compensated by the +400px height of prepended rows.
    expect(scroller.scrollTop).toBe(600);
    // All pages loaded: button disappears.
    expect(screen.queryByRole('button', { name: 'Show earlier messages' })).not.toBeInTheDocument();
  });

  it('offsets rewind turn numbers by prior_turns when earlier pages are not yet loaded', async () => {
    apiGet.mockImplementation((path: string) => {
      if (path === '/sessions/c1/chat') {
        return Promise.resolve({
          data: {
            messages: [
              { role: 'user', type: 'text', content: 'Turn fifty question' },
              { role: 'assistant', type: 'text', content: 'Turn fifty answer' },
            ],
            total: 102,
            has_more: true,
            next_before: 100,
            start_index: 100,
            prior_turns: 50,
          },
        });
      }
      return Promise.resolve({ data: [] });
    });

    renderHome('/home?chat=c1');
    expect(await screen.findByText('Turn fifty question')).toBeInTheDocument();
    const regen = await screen.findByRole('button', { name: 'Regenerate' });
    await userEvent.click(regen);
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(
      '/sessions/c1/rewind',
      { turn: 50, expected: 'Turn fifty question' },
    ));
  });

  it('slices live run reattach history using start_index offset without duplicating checkpointed turns', async () => {
    apiGet.mockImplementation((path: string) => {
      if (path === '/agents/runs') {
        return Promise.resolve({
          data: {
            runs: [{
              run_id: 'run-1',
              session_id: 'c1',
              agent_id: 'agent-1',
              status: 'running',
              started_at: '2026-12-16T08:00:00Z',
              history_len: 102,
            }],
          },
        });
      }
      if (path === '/sessions/c1/chat') {
        return Promise.resolve({
          data: {
            messages: [
              { role: 'user', type: 'text', content: 'Earlier tail Q' },
              { role: 'assistant', type: 'text', content: 'Earlier tail A' },
              { role: 'user', type: 'text', content: 'Live turn prompt' },
              { role: 'assistant', type: 'text', content: 'Partial saved reply' },
            ],
            total: 104,
            has_more: true,
            next_before: 100,
            start_index: 100,
            prior_turns: 50,
          },
        });
      }
      return Promise.resolve({ data: [] });
    });

    renderHome('/home?chat=c1');
    await waitFor(() => expect(runStream.onEvent).not.toBeNull());
    act(() => {
      runStream.onEvent!({
        data: { type: 'run_attached', session_id: 'c1', run_id: 'run-1', prompt: 'Live turn prompt' },
      });
      runStream.onEvent!({
        data: { type: 'generate', session_id: 'c1', content: 'Streamed reply' },
      });
    });

    expect(await screen.findByText('Earlier tail Q')).toBeInTheDocument();
    expect(screen.getAllByText('Live turn prompt')).toHaveLength(1);
    expect(screen.getByText('Streamed reply')).toBeInTheDocument();
    expect(screen.queryByText('Partial saved reply')).not.toBeInTheDocument();
  });

  it('ignores an in-flight older page response after switching to another chat', async () => {
    let resolveOlder!: (v: unknown) => void;
    apiGet.mockImplementation((path: string, config?: { params?: { before?: number } }) => {
      if (path === '/sessions/c1/chat' && config?.params?.before === undefined) {
        return Promise.resolve({
          data: {
            messages: [{ role: 'user', type: 'text', content: 'Chat 1 tail' }],
            total: 10,
            has_more: true,
            next_before: 9,
            start_index: 9,
            prior_turns: 4,
          },
        });
      }
      if (path === '/sessions/c1/chat' && config?.params?.before === 9) {
        return new Promise((r) => { resolveOlder = r; });
      }
      if (path === '/sessions/c2/chat') {
        return Promise.resolve({
          data: {
            messages: [{ role: 'user', type: 'text', content: 'Chat 2 message' }],
            total: 1,
            has_more: false,
            next_before: null,
            start_index: 0,
            prior_turns: 0,
          },
        });
      }
      return Promise.resolve({ data: [] });
    });

    renderHome('/home?chat=c1');
    expect(await screen.findByText('Chat 1 tail')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Show earlier messages' }));
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/sessions/c1/chat', { params: { limit: 50, before: 9 } }));

    act(() => go('/home?chat=c2'));
    expect(await screen.findByText('Chat 2 message')).toBeInTheDocument();

    await act(async () => {
      resolveOlder({
        data: {
          messages: [{ role: 'user', type: 'text', content: 'Stale chat 1 older' }],
          total: 10,
          has_more: false,
          next_before: null,
          start_index: 0,
          prior_turns: 0,
        },
      });
    });

    expect(screen.getByText('Chat 2 message')).toBeInTheDocument();
    expect(screen.queryByText('Stale chat 1 older')).not.toBeInTheDocument();
  });
});
