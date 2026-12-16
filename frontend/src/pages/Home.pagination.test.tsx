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
const runStream = vi.hoisted(() => ({
  onEvent: null as ((msg: { data: Record<string, unknown> }) => void) | null,
  onError: null as (() => void) | null,
}));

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
  useEventStream: ({
    onEvent,
    onError,
    enabled,
  }: {
    onEvent: (msg: { data: Record<string, unknown> }) => void;
    onError?: () => void;
    enabled?: boolean;
  }) => {
    runStream.onEvent = enabled ? onEvent : null;
    runStream.onError = enabled ? (onError ?? null) : null;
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
    runStream.onError = null;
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

  it('preserves already-loaded older pages across a same-chat turn-end reload when history_version matches', async () => {
    let tailCalls = 0;
    apiGet.mockImplementation((path: string, config?: { params?: { before?: number } }) => {
      if (path === '/sessions/c1/chat' && config?.params?.before === undefined) {
        tailCalls += 1;
        if (tailCalls === 1) {
          return Promise.resolve({
            data: {
              messages: [
                { role: 'user', type: 'text', content: 'Recent Q' },
                { role: 'assistant', type: 'text', content: 'Recent A' },
              ],
              total: 4,
              has_more: true,
              next_before: 2,
              start_index: 2,
              prior_turns: 1,
              history_version: 'ver-1',
            },
          });
        }
        // Turn-end reload returns only the latest tail window (seq 2..5) with same history_version.
        return Promise.resolve({
          data: {
            messages: [
              { role: 'user', type: 'text', content: 'Recent Q' },
              { role: 'assistant', type: 'text', content: 'Recent A' },
              { role: 'user', type: 'text', content: 'New turn Q' },
              { role: 'assistant', type: 'text', content: 'New turn A' },
            ],
            total: 6,
            has_more: true,
            next_before: 2,
            start_index: 2,
            prior_turns: 1,
            history_version: 'ver-1',
          },
        });
      }
      if (path === '/sessions/c1/chat' && config?.params?.before === 2) {
        return Promise.resolve({
          data: {
            messages: [
              { role: 'user', type: 'text', content: 'Older Q' },
              { role: 'assistant', type: 'text', content: 'Older A' },
            ],
            total: 4,
            has_more: false,
            next_before: null,
            start_index: 0,
            prior_turns: 0,
            history_version: 'ver-1',
          },
        });
      }
      if (path === '/agents/runs') {
        return Promise.resolve({
          data: {
            runs: tailCalls === 1
              ? [{ run_id: 'r1', session_id: 'c1', agent_id: 'agent-1', status: 'running', started_at: '2026-12-16T08:00:00Z' }]
              : [],
          },
        });
      }
      return Promise.resolve({ data: [] });
    });

    renderHome('/home?chat=c1');
    expect(await screen.findByText('Recent Q')).toBeInTheDocument();

    // Load older page (seq 0..1) while viewing c1.
    await userEvent.click(screen.getByRole('button', { name: 'Show earlier messages' }));
    expect(await screen.findByText('Older Q')).toBeInTheDocument();

    // Followed run ends on the server -> run stream disconnects -> Home reloads c1.
    await waitFor(() => expect(runStream.onError).not.toBeNull());
    act(() => {
      runStream.onError!();
    });

    // Both the newly saved turn AND the previously loaded older page remain visible.
    expect(await screen.findByText('New turn A')).toBeInTheDocument();
    expect(screen.getByText('Older Q')).toBeInTheDocument();
    expect(screen.getAllByText('Recent Q')).toHaveLength(1);
    expect(screen.queryByRole('button', { name: 'Show earlier messages' })).not.toBeInTheDocument();
  });

  it('does not clobber pager refs when a stale turn-end reload is rejected by generation mismatch', async () => {
    let stopTriggered = false;
    let resolveStaleReload: ((v: unknown) => void) | null = null;
    apiGet.mockImplementation((path: string, config?: { params?: { before?: number } }) => {
      if (path === '/sessions/c1/chat' && config?.params?.before === undefined) {
        if (stopTriggered) {
          // Deferred reload that returns DIFFERENT pager bounds (198 / prior_turns=99) — must be ignored once superseded.
          return new Promise((r) => { resolveStaleReload = r; });
        }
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
            history_version: 'ver-1',
          },
        });
      }
      if (path === '/sessions/c1/chat' && config?.params?.before === 100) {
        return Promise.resolve({
          data: {
            messages: [
              { role: 'user', type: 'text', content: 'Turn forty-nine question' },
              { role: 'assistant', type: 'text', content: 'Turn forty-nine answer' },
            ],
            total: 102,
            has_more: true,
            next_before: 98,
            start_index: 98,
            prior_turns: 49,
            history_version: 'ver-1',
          },
        });
      }
      if (path === '/agents/runs') {
        return Promise.resolve({
          data: {
            runs: stopTriggered
              ? []
              : [{ run_id: 'r-stale', session_id: 'c1', agent_id: 'agent-1', status: 'running', started_at: '2026-12-16T08:00:00Z' }],
          },
        });
      }
      return Promise.resolve({ data: [] });
    });
    apiPost.mockImplementation((path: string) => {
      if (path === '/agents/stop') {
        stopTriggered = true;
        return Promise.reject({ response: { status: 409 } });
      }
      return Promise.resolve({ data: {} });
    });

    renderHome('/home?chat=c1');
    expect(await screen.findByText('Turn fifty question')).toBeInTheDocument();

    // Stop receives 409 -> finishTurn('stopped') + loadConversation('c1', terminalGeneration).
    await userEvent.click(await screen.findByRole('button', { name: 'Stop response' }));
    await waitFor(() => expect(resolveStaleReload).not.toBeNull());

    // User immediately starts a new turn -> bumps turnGenerationRef before the stale reload resolves.
    const box = screen.getByLabelText('Message the agent');
    await userEvent.type(box, 'Next question');
    await userEvent.click(screen.getByRole('button', { name: 'Send' }));

    // Now the stale stop-reconcile reload resolves with next_before=198 / prior_turns=99 -> MUST be rejected cleanly.
    await act(async () => {
      resolveStaleReload!({
        data: {
          messages: [
            { role: 'user', type: 'text', content: 'Stale reloaded Q' },
            { role: 'assistant', type: 'text', content: 'Stale reloaded A' },
          ],
          total: 200,
          has_more: true,
          next_before: 198,
          start_index: 198,
          prior_turns: 99,
          history_version: 'ver-1',
        },
      });
    });

    // Original displayed messages AND original pager cursor (before=100, NOT 198) remain intact.
    expect(screen.getByText('Turn fifty question')).toBeInTheDocument();
    expect(screen.queryByText('Stale reloaded Q')).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Show earlier messages' }));
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith(
      '/sessions/c1/chat',
      { params: { limit: 50, before: 100 } },
    ));
    expect(await screen.findByText('Turn forty-nine question')).toBeInTheDocument();
  });

  it('resets cleanly when Show earlier messages sees a changed history_version after compaction fold', async () => {
    apiGet.mockImplementation((path: string, config?: { params?: { before?: number } }) => {
      if (path === '/sessions/c1/chat' && config?.params?.before === undefined) {
        return Promise.resolve({
          data: {
            messages: [
              { role: 'user', type: 'text', content: 'Pre-fold tail Q' },
              { role: 'assistant', type: 'text', content: 'Pre-fold tail A' },
            ],
            total: 100,
            has_more: true,
            next_before: 98,
            start_index: 98,
            prior_turns: 49,
            history_version: 'before-fold',
          },
        });
      }
      if (path === '/sessions/c1/chat' && config?.params?.before === 98) {
        return Promise.resolve({
          data: {
            messages: [
              { role: 'user', type: 'summary', content: '[Summary of earlier turns]' },
              { role: 'user', type: 'text', content: 'Post-fold Q' },
              { role: 'assistant', type: 'text', content: 'Post-fold A' },
            ],
            total: 3,
            has_more: false,
            next_before: null,
            start_index: 0,
            prior_turns: 0,
            history_version: 'after-fold',
          },
        });
      }
      return Promise.resolve({ data: [] });
    });

    renderHome('/home?chat=c1');
    expect(await screen.findByText('Pre-fold tail Q')).toBeInTheDocument();

    await userEvent.click(screen.getByRole('button', { name: 'Show earlier messages' }));
    expect(await screen.findByText('Post-fold Q')).toBeInTheDocument();
    expect(screen.queryByText('Pre-fold tail Q')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Show earlier messages' })).not.toBeInTheDocument();
  });
});
