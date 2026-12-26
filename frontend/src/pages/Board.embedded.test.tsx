import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import Board from './Board';
import type { BoardPost } from '@/lib/board';

const api = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
}));

vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api,
}));

function makePost(over: Partial<BoardPost>): BoardPost {
  return {
    id: 'p1',
    board: 'agents',
    kind: 'finding',
    text: 'Default post text.',
    tags: [],
    author_kind: 'agent',
    author_id: 'a1',
    author_name: 'Researcher',
    chat_id: 'c1',
    to_name: '',
    to_id: '',
    status: '',
    pinned: false,
    replies: [],
    wake: {},
    posted_at: '2026-11-23T10:00:00.000Z',
    changed_at: '2026-11-23T10:00:00.000Z',
    ...over,
  };
}

const agentPosts = [
  makePost({
    id: 'p1',
    board: 'agents',
    kind: 'finding',
    thread: 'thread-alpha',
    thread_title: 'Alpha thread',
    text: 'Alpha thread update.',
  }),
  makePost({
    id: 'p2',
    board: 'agents',
    kind: 'decision',
    thread: 'thread-beta',
    thread_title: 'Beta thread',
    text: 'Beta thread notification post.',
  }),
];

const originalScrollIntoView = Element.prototype.scrollIntoView;

beforeEach(() => {
  Element.prototype.scrollIntoView = vi.fn();
  Object.values(api).forEach((fn) => fn.mockReset());
  api.get.mockImplementation((path: string) => Promise.resolve({
    data: path.startsWith('/board/posts') ? agentPosts
      : path === '/board/boards' ? [
        { key: 'agents', kind: 'agents', title: 'All agents', status: '', open: 0, total: 2, latest: '' },
      ]
      : path === '/board/follows' ? []
      : path.startsWith('/board/mentions') ? []
      : path.startsWith('/board/schedules') ? []
      : path === '/board/commands' ? { commands: [], suggested: [] }
      : path.startsWith('/board/mirrors') ? { slack_connected: false, mirrors: [] }
      : {},
  }));
});

afterEach(() => {
  Element.prototype.scrollIntoView = originalScrollIntoView;
});

describe('Board embedded mode', () => {
  it('resets localThread when postId changes on the same board so the requested post is visible', async () => {
    const view = render(
      <MemoryRouter>
        <Board embedded boardKey="agents" postId="p1" />
      </MemoryRouter>,
    );

    expect(await screen.findByText('Alpha thread update.')).toBeInTheDocument();
    expect(screen.getByText('Beta thread notification post.')).toBeInTheDocument();

    const threadsGroup = screen.getByRole('group', { name: 'Threads' });
    fireEvent.click(within(threadsGroup).getByRole('button', { name: 'Alpha thread' }));

    await waitFor(() => {
      expect(screen.queryByText('Beta thread notification post.')).not.toBeInTheDocument();
    });
    expect(within(threadsGroup).getByRole('button', { name: 'Alpha thread' })).toHaveAttribute('aria-pressed', 'true');

    // Opening a notification for p2 on the same board clears the thread filter.
    view.rerender(
      <MemoryRouter>
        <Board embedded boardKey="agents" postId="p2" />
      </MemoryRouter>,
    );

    expect(await screen.findByText('Beta thread notification post.')).toBeInTheDocument();
    expect(screen.getByText('Alpha thread update.')).toBeInTheDocument();
    expect(within(screen.getByRole('group', { name: 'Threads' })).getByRole('button', { name: 'All' })).toHaveAttribute('aria-pressed', 'true');
    expect(within(screen.getByRole('group', { name: 'Threads' })).getByRole('button', { name: 'Alpha thread' })).toHaveAttribute('aria-pressed', 'false');
  });

  it('keeps interactive thread filtering active when postId is unchanged', async () => {
    const view = render(
      <MemoryRouter>
        <Board embedded boardKey="agents" postId="p1" />
      </MemoryRouter>,
    );

    expect(await screen.findByText('Alpha thread update.')).toBeInTheDocument();
    expect(screen.getByText('Beta thread notification post.')).toBeInTheDocument();

    const threadsGroup = screen.getByRole('group', { name: 'Threads' });
    fireEvent.click(within(threadsGroup).getByRole('button', { name: 'Alpha thread' }));

    await waitFor(() => {
      expect(screen.queryByText('Beta thread notification post.')).not.toBeInTheDocument();
    });

    // Re-rendering with the same boardKey and postId preserves the active thread filter.
    view.rerender(
      <MemoryRouter>
        <Board embedded boardKey="agents" postId="p1" />
      </MemoryRouter>,
    );

    expect(screen.getByText('Alpha thread update.')).toBeInTheDocument();
    expect(screen.queryByText('Beta thread notification post.')).not.toBeInTheDocument();
    expect(within(screen.getByRole('group', { name: 'Threads' })).getByRole('button', { name: 'Alpha thread' })).toHaveAttribute('aria-pressed', 'true');
  });

  it('resets active filter, search, and query when postId changes so the requested post is visible', async () => {
    api.get.mockImplementation((path: string) => {
      if (path.startsWith('/board/posts')) {
        const q = new URL(path, 'http://localhost').searchParams.get('q') || '';
        const filtered = q
          ? agentPosts.filter((p) => p.text.toLowerCase().includes(q.toLowerCase()))
          : agentPosts;
        return Promise.resolve({ data: filtered });
      }
      return Promise.resolve({
        data: path === '/board/boards'
          ? [{ key: 'agents', kind: 'agents', title: 'All agents', status: '', open: 0, total: 2, latest: '' }]
          : path === '/board/follows' ? []
          : path.startsWith('/board/mentions') ? []
          : path.startsWith('/board/schedules') ? []
          : path === '/board/commands' ? { commands: [], suggested: [] }
          : path.startsWith('/board/mirrors') ? { slack_connected: false, mirrors: [] }
          : {},
      });
    });

    const view = render(
      <MemoryRouter>
        <Board embedded boardKey="agents" postId="p1" />
      </MemoryRouter>,
    );

    expect(await screen.findByText('Alpha thread update.')).toBeInTheDocument();
    expect(screen.getByText('Beta thread notification post.')).toBeInTheDocument();

    // Apply both a kind filter and a debounced search query that hide p2 (decision).
    const filterGroup = screen.getByRole('tablist', { name: 'Show' });
    fireEvent.click(within(filterGroup).getByRole('tab', { name: /Finding/i }));
    const searchInput = screen.getByRole('searchbox', { name: 'Search the board' });
    fireEvent.change(searchInput, { target: { value: 'Alpha' } });

    await waitFor(() => {
      expect(api.get).toHaveBeenCalledWith(expect.stringContaining('/board/posts?board=agents&q=Alpha'));
    });
    expect(screen.queryByText('Beta thread notification post.')).not.toBeInTheDocument();

    // Changing postId to p2 resets filter to All and clears search + query.
    view.rerender(
      <MemoryRouter>
        <Board embedded boardKey="agents" postId="p2" />
      </MemoryRouter>,
    );

    expect(await screen.findByText('Beta thread notification post.')).toBeInTheDocument();
    expect(searchInput).toHaveValue('');
    expect(within(screen.getByRole('tablist', { name: 'Show' })).getByRole('tab', { name: 'All' })).toHaveAttribute('aria-selected', 'true');
  });
});
