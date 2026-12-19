import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import SidebarChats from './SidebarChats';
import { api } from '@/lib/api';
import { CHATS_EDITED, setChatNav } from '@/lib/chatNav';

const tauriInvoke = vi.hoisted(() => vi.fn());
const CHATS = vi.hoisted(() => [
  { id: 'c1', title: 'Trip to Accra', message_count: 4, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-11-03T10:00:00Z', started_by: { agent_id: 'agent-2', agent_name: 'Writer' } },
  { id: 'c2', title: 'Budget review', message_count: 2, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-11-01T10:00:00Z', pinned: true },
  { id: 'c3', title: 'Old notes', message_count: 2, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-10-01T10:00:00Z', archived: true },
  { id: 'c4', title: 'Launch kickoff', message_count: 2, kind: 'team', agent_id: null, team_id: 'team-1', updated_at: '2026-11-02T10:00:00Z' },
  { id: 'c5', title: 'Blog titles', message_count: 2, kind: 'agent', agent_id: 'agent-2', team_id: null, updated_at: '2026-11-02T12:00:00Z', running: true },
]);
const apiPost = vi.hoisted(() => vi.fn());
const apiPatch = vi.hoisted(() => vi.fn());
const refetch = vi.hoisted(() => vi.fn());
// Which list each re-read was for, and what a test wants the lists to say.
const refetchOf = vi.hoisted(() => vi.fn());
const lists = vi.hoisted(() => ({ extraChats: [] as Record<string, unknown>[], errors: {} as Record<string, string | null> }));
const apiDelete = vi.hoisted(() => vi.fn());

vi.mock('@tauri-apps/api/core', () => ({
  invoke: tauriInvoke,
}));
vi.mock('@/lib/api', () => ({
  api: { get: vi.fn().mockResolvedValue({ data: [] }), post: apiPost, patch: apiPatch, delete: apiDelete },
  errorMessage: (_e: unknown, fallback = 'error') => fallback,
}));
vi.mock('@/hooks/useResource', () => ({
  useResource: (path: string | null) => ({
    data: path === '/agents' ? [{ id: 'agent-1', name: 'Agent One' }, { id: 'agent-2', name: 'Writer' }]
      : path === '/teams' ? [{ id: 'team-1', name: 'Launch crew' }]
        : path === '/sessions/chats' ? (lists.extraChats.length ? [...CHATS, ...lists.extraChats] : CHATS) : [],
    loading: false,
    error: (path && lists.errors[path]) || null,
    loadedPath: path,
    refetch: (opts?: unknown) => { refetchOf(path, opts); return refetch(opts); },
    setData: vi.fn(),
  }),
}));

function Where() {
  const location = useLocation();
  return <div data-testid="where">{location.pathname}{location.search}</div>;
}

function renderList(collapsed = false, initialEntry = '/dashboard', onExpand = vi.fn()) {
  return {
    onExpand,
    ...render(
      <MemoryRouter initialEntries={[initialEntry]} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <SidebarChats collapsed={collapsed} onExpand={onExpand} />
        <Routes><Route path="*" element={<Where />} /></Routes>
      </MemoryRouter>,
    ),
  };
}

const pinnedTitles = () =>
  within(screen.getByRole('list', { name: 'Pinned chats' })).getAllByRole('listitem').map((li) => li.textContent || '');
const activeTitles = () =>
  within(screen.getByRole('list', { name: 'Active chats' })).getAllByRole('listitem').map((li) => li.textContent || '');

describe('SidebarChats', () => {
  beforeEach(() => {
    tauriInvoke.mockReset().mockResolvedValue(undefined);
    apiPost.mockReset().mockResolvedValue({ data: {} });
    apiPatch.mockReset().mockResolvedValue({ data: {} });
    refetchOf.mockReset();
    lists.extraChats = [];
    lists.errors = {};
    apiDelete.mockReset().mockResolvedValue({ data: {} });
    localStorage.clear();
    setChatNav({ activeChatId: null, runningIds: [] });
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    delete (window as unknown as { __TAURI_INTERNALS__?: unknown }).__TAURI_INTERNALS__;
  });

  afterEach(() => {
    delete (window as unknown as { __TAURI_INTERNALS__?: unknown }).__TAURI_INTERNALS__;
  });

  it('lists pinned and active groups separately with archived tucked away', async () => {
    renderList();
    expect(pinnedTitles()[0]).toContain('Budget review');
    const active = activeTitles();
    expect(active[0]).toContain('Trip to Accra');
    expect(active.some((t) => t.includes('Launch kickoff'))).toBe(true);
    expect(screen.queryByText('Old notes')).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Archived (1)' }));
    expect(screen.getByText('Old notes')).toBeInTheDocument();
  });

  it('shows collapsible Snoozed (with wake-up time) and Done groups and supports snooze, unsnooze, settle, and reopen', async () => {
    const wakeIso = new Date(Date.now() + 2 * 60 * 60 * 1000).toISOString();
    lists.extraChats = [
      { id: 'c-snoozed', title: 'Follow up Friday', message_count: 2, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-11-03T08:00:00Z', snoozed_until: wakeIso },
      { id: 'c-settled', title: 'Shipped v1', message_count: 6, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-11-02T08:00:00Z', settled: true, settled_at: '2026-11-03T09:00:00Z' },
    ];
    renderList();

    // Snoozed and Done start collapsed and stay out of Active.
    expect(screen.queryByText('Follow up Friday')).not.toBeInTheDocument();
    expect(screen.queryByText('Shipped v1')).not.toBeInTheDocument();

    // Expand Snoozed -> displays wake-up time badge & Unsnooze menu action.
    await userEvent.click(screen.getByRole('button', { name: 'Snoozed (1)' }));
    const snoozedList = screen.getByRole('list', { name: 'Snoozed chats' });
    expect(within(snoozedList).getByText('Follow up Friday')).toBeInTheDocument();
    expect(within(snoozedList).getByTitle(/^Snoozed until /)).toBeInTheDocument();

    await userEvent.click(screen.getByRole('button', { name: 'More actions for Follow up Friday' }));
    await userEvent.click(screen.getByRole('menuitem', { name: 'Unsnooze' }));
    await waitFor(() => expect(apiDelete).toHaveBeenCalledWith('/sessions/c-snoozed/snooze'));

    // Expand Done -> supports Reopen action.
    await userEvent.click(screen.getByRole('button', { name: 'Done (1)' }));
    const settledList = screen.getByRole('list', { name: 'Done chats' });
    expect(within(settledList).getByText('Shipped v1')).toBeInTheDocument();

    await userEvent.click(screen.getByRole('button', { name: 'More actions for Shipped v1' }));
    await userEvent.click(screen.getByRole('menuitem', { name: 'Reopen' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/sessions/c-settled/reopen'));

    // Snooze an active thread via preset in the snooze dialog.
    await userEvent.click(screen.getByRole('button', { name: 'More actions for Trip to Accra' }));
    await userEvent.click(screen.getByRole('menuitem', { name: 'Snooze…' }));
    const dialog = screen.getByRole('dialog', { name: 'Snooze Trip to Accra' });
    await userEvent.click(within(dialog).getByRole('button', { name: 'In 1 hour' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/sessions/c1/snooze', { preset: '1h' }));

    // Settle an active team thread -> hits the team chat settle endpoint.
    await userEvent.click(screen.getByRole('button', { name: 'More actions for Launch kickoff' }));
    await userEvent.click(screen.getByRole('menuitem', { name: 'Mark as done' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/teams/team-1/chats/c4/settle'));
  });

  it('automatically resurfaces a snoozed thread into Active once its wake-up time passes', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const wakeSoon = new Date(Date.now() + 2_000).toISOString();
      lists.extraChats = [
        { id: 'c-wake', title: 'Check build', message_count: 1, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-11-03T11:00:00Z', snoozed_until: wakeSoon },
      ];
      renderList();
      expect(screen.getByRole('button', { name: 'Snoozed (1)' })).toBeInTheDocument();
      expect(activeTitles().some((t) => t.includes('Check build'))).toBe(false);

      await act(async () => { vi.advanceTimersByTime(2_200); });
      expect(screen.queryByRole('button', { name: 'Snoozed (1)' })).not.toBeInTheDocument();
      expect(activeTitles().some((t) => t.includes('Check build'))).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });

  it('offers Open in new window only in the desktop app and invokes the Tauri bridge', async () => {
    // Web browser: action is hidden.
    const { unmount } = renderList();
    await userEvent.click(screen.getByRole('button', { name: 'More actions for Trip to Accra' }));
    expect(screen.queryByRole('menuitem', { name: 'Open in new window' })).not.toBeInTheDocument();
    unmount();

    // Desktop app: action appears and calls open_thread_window for agent & team threads.
    (window as unknown as { __TAURI_INTERNALS__?: Record<string, unknown> }).__TAURI_INTERNALS__ = {};
    renderList();
    await userEvent.click(screen.getByRole('button', { name: 'More actions for Trip to Accra' }));
    await userEvent.click(screen.getByRole('menuitem', { name: 'Open in new window' }));
    await waitFor(() => expect(tauriInvoke).toHaveBeenCalledWith('open_thread_window', {
      sessionId: 'c1',
      title: 'Trip to Accra',
      teamId: null,
    }));

    await userEvent.click(screen.getByRole('button', { name: 'More actions for Launch kickoff' }));
    await userEvent.click(screen.getByRole('menuitem', { name: 'Open in new window' }));
    await waitFor(() => expect(tauriInvoke).toHaveBeenCalledWith('open_thread_window', {
      sessionId: 'c4',
      title: 'Launch kickoff',
      teamId: 'team-1',
    }));
  });

  it('says when an agent started a chat', () => {
    renderList();
    expect(screen.getByRole('button', { name: /^Agent One: Trip to Accra/ })).toHaveAttribute('title', 'Trip to Accra · started by Writer');
  });

  it('shows which chat is open and which are running', () => {
    setChatNav({ activeChatId: 'c1', runningIds: ['c2'] });
    renderList();
    expect(screen.getByRole('button', { current: 'page' })).toHaveTextContent('Trip to Accra');
    expect(screen.getByTestId('running-c2')).toBeInTheDocument();
    // Running on the server with another agent.
    expect(screen.getByTestId('running-c5')).toBeInTheDocument();
  });

  it('keeps re-reading the list while a chat is running somewhere', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      renderList();
      refetch.mockClear();
      await act(async () => { vi.advanceTimersByTime(4_100); });
      expect(refetch).toHaveBeenCalledWith({ silent: true });
    } finally {
      vi.useRealTimers();
    }
  });

  it('re-reads the list when a chat is made elsewhere, e.g. by another agent', async () => {
    const get = vi.mocked(api.get);
    let version = 'v1';
    let listFails = false;
    get.mockImplementation(async (path: string) => {
      if (path === '/sessions/chats/version') return { data: { version } } as never;
      if (path === '/sessions/chats' && listFails) throw new Error('offline');
      return { data: [] } as never;
    });
    const listReads = () => get.mock.calls.filter(([path]) => path === '/sessions/chats').length;
    CHATS[4].running = false;
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      renderList();
      await act(async () => { await Promise.resolve(); });
      // Nothing changed: no re-read.
      await act(async () => { vi.advanceTimersByTime(4_100); });
      expect(get).toHaveBeenCalledWith('/sessions/chats/version');
      expect(listReads()).toBe(0);
      // An agent started a chat with another agent, but the re-read fails.
      version = 'v2';
      listFails = true;
      await act(async () => { vi.advanceTimersByTime(4_100); });
      expect(listReads()).toBe(1);
      // The failed re-read is tried again on the next tick.
      listFails = false;
      await act(async () => { vi.advanceTimersByTime(4_100); });
      expect(listReads()).toBe(2);
      // Once it succeeded, a stable token means no more re-reads.
      await act(async () => { vi.advanceTimersByTime(4_100); });
      expect(listReads()).toBe(2);
    } finally {
      vi.useRealTimers();
      CHATS[4].running = true;
      get.mockReset().mockResolvedValue({ data: [] });
    }
  });

  it('re-reads agents and teams for unknown owners even when an agent and a team share an id', () => {
    lists.extraChats = [
      { id: 'n1', title: 'New agent chat', message_count: 1, kind: 'agent', agent_id: 'same-id', team_id: null, updated_at: '2026-11-04T10:00:00Z' },
      { id: 'n2', title: 'New team chat', message_count: 1, kind: 'team', agent_id: null, team_id: 'same-id', updated_at: '2026-11-04T11:00:00Z' },
    ];
    renderList();
    const reads = (path: string) => refetchOf.mock.calls.filter(([p]) => p === path).length;
    expect(reads('/agents')).toBe(1);
    expect(reads('/teams')).toBe(1);
  });

  it('tries an unknown agent again later when reading the agents failed', async () => {
    lists.extraChats = [
      { id: 'n1', title: 'New agent chat', message_count: 1, kind: 'agent', agent_id: 'agent-new', team_id: null, updated_at: '2026-11-04T10:00:00Z' },
    ];
    lists.errors = { '/agents': 'offline' };
    const reads = () => refetchOf.mock.calls.filter(([p]) => p === '/agents').length;
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      renderList();
      expect(reads()).toBe(1);
      await act(async () => { vi.advanceTimersByTime(5_000); });
      expect(reads()).toBe(1);
      await act(async () => { vi.advanceTimersByTime(11_000); });
      expect(reads()).toBe(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it('opens a chat on the chat page, team chats included', async () => {
    renderList();
    await userEvent.click(screen.getByRole('button', { name: /^Agent One: Trip to Accra/ }));
    expect(screen.getByTestId('where')).toHaveTextContent('/home?chat=c1');
    await userEvent.click(screen.getByRole('button', { name: /^Launch crew: Launch kickoff/ }));
    expect(screen.getByTestId('where')).toHaveTextContent('/home?team=team-1&chat=c4');
  });

  it('groups chats by agent and remembers the choice and closed sections', async () => {
    renderList();
    await userEvent.click(screen.getByRole('button', { name: 'By agent' }));
    expect(localStorage.getItem('chatList.mode')).toBe('agent');
    expect(screen.getByRole('region', { name: 'Agent One chats' })).toHaveTextContent('Trip to Accra');
    expect(screen.getByRole('region', { name: 'Launch crew chats' })).toHaveTextContent('Launch kickoff');
    await userEvent.click(screen.getByRole('button', { name: /^Agent One/, expanded: true }));
    expect(screen.queryByText('Trip to Accra')).not.toBeInTheDocument();
    expect(JSON.parse(localStorage.getItem('chatList.closedSections') || '[]')).toContain('agent:agent-1');
    // Pinned chats stay on top even with their agent's section closed.
    expect(screen.getByText('Budget review')).toBeInTheDocument();
  });

  it('starts a new chat with an agent from its section', async () => {
    localStorage.setItem('chatList.mode', 'agent');
    renderList();
    await userEvent.click(screen.getByRole('button', { name: 'New chat with Writer' }));
    expect(screen.getByTestId('where')).toHaveTextContent('/home?new=agent%3Aagent-2');
  });

  it('marks a row done with its one-click ✓ and reopens a done row the same way', async () => {
    lists.extraChats = [
      { id: 'c-done', title: 'Shipped v1', message_count: 6, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-11-02T08:00:00Z', settled: true, settled_at: '2026-11-03T09:00:00Z' },
    ];
    renderList();

    // Active rows get ✓; archived and running rows don't mark done.
    await userEvent.click(screen.getByRole('button', { name: 'Mark "Trip to Accra" as done' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/sessions/c1/settle'));
    expect(screen.getByRole('button', { name: 'Mark "Blog titles" as done' })).toBeDisabled();
    // A team chat's ✓ uses the team chat route.
    await userEvent.click(screen.getByRole('button', { name: 'Mark "Launch kickoff" as done' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/teams/team-1/chats/c4/settle'));

    // A done row offers Reopen in the same spot.
    await userEvent.click(screen.getByRole('button', { name: 'Done (1)' }));
    expect(screen.queryByRole('button', { name: 'Mark "Shipped v1" as done' })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Reopen "Shipped v1"' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/sessions/c-done/reopen'));
  });

  it('renames, pins, archives and deletes from the row menu and tells the chat page', async () => {
    const edited = vi.fn();
    window.addEventListener(CHATS_EDITED, edited);
    renderList();
    await userEvent.click(screen.getByRole('button', { name: 'More actions for Trip to Accra' }));
    await userEvent.click(screen.getByRole('menuitem', { name: 'Pin to top' }));
    await waitFor(() => expect(apiPatch).toHaveBeenCalledWith('/sessions/c1', { pinned: true }));
    await waitFor(() => expect(edited).toHaveBeenCalled());

    await userEvent.click(screen.getByRole('button', { name: 'More actions for Trip to Accra' }));
    await userEvent.click(screen.getByRole('menuitem', { name: 'Rename' }));
    const box = screen.getByRole('textbox', { name: 'Chat name' });
    await userEvent.clear(box);
    await userEvent.type(box, 'Ghana holiday{Enter}');
    await waitFor(() => expect(apiPatch).toHaveBeenCalledWith('/sessions/c1', { title: 'Ghana holiday' }));

    await userEvent.click(screen.getByRole('button', { name: 'More actions for Budget review' }));
    expect(screen.getByRole('menuitem', { name: 'Unpin' })).toBeInTheDocument();
    await userEvent.click(screen.getByRole('menuitem', { name: 'Archive' }));
    await waitFor(() => expect(apiPatch).toHaveBeenCalledWith('/sessions/c2', { archived: true }));

    edited.mockClear();
    await userEvent.click(screen.getByRole('button', { name: 'More actions for Trip to Accra' }));
    await userEvent.click(screen.getByRole('menuitem', { name: 'Delete' }));
    await waitFor(() => expect(apiDelete).toHaveBeenCalledWith('/sessions/c1'));
    await waitFor(() => expect((edited.mock.calls[0][0] as CustomEvent).detail).toEqual({ deletedId: 'c1' }));
    window.removeEventListener(CHATS_EDITED, edited);
  });

  it('collapses to agent thumbnails that open a flyout of chats', async () => {
    renderList(true);
    await userEvent.click(screen.getByRole('button', { name: 'Writer, 1 chat' }));
    const flyout = screen.getByRole('dialog', { name: 'Writer chats' });
    await userEvent.click(within(flyout).getByRole('button', { name: /Blog titles/ }));
    expect(screen.getByTestId('where')).toHaveTextContent('/home?chat=c5');
  });

  it('shows snoozed and settled buttons in the collapsed rail and opens those sections on expand', async () => {
    const wakeIso = new Date(Date.now() + 2 * 60 * 60 * 1000).toISOString();
    lists.extraChats = [
      { id: 'c-snoozed', title: 'Follow up Friday', message_count: 2, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-11-03T08:00:00Z', snoozed_until: wakeIso },
      { id: 'c-settled', title: 'Shipped v1', message_count: 6, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-11-02T08:00:00Z', settled: true, settled_at: '2026-11-03T09:00:00Z' },
    ];
    const onExpand = vi.fn();
    renderList(true, '/dashboard', onExpand);

    await userEvent.click(screen.getByRole('button', { name: 'Snoozed, 1 chat' }));
    expect(onExpand).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('list', { name: 'Snoozed chats' })).toHaveTextContent('Follow up Friday');

    await userEvent.click(screen.getByRole('button', { name: 'Done, 1 chat' }));
    expect(onExpand).toHaveBeenCalledTimes(2);
    expect(screen.getByRole('list', { name: 'Done chats' })).toHaveTextContent('Shipped v1');
  });

  it('preserves popout=1 when opening agent or team chats from a pop-out URL', async () => {
    renderList(false, '/home?chat=c2&popout=1');
    await userEvent.click(screen.getByRole('button', { name: /^Agent One: Trip to Accra/ }));
    expect(screen.getByTestId('where')).toHaveTextContent('/home?chat=c1&popout=1');
    await userEvent.click(screen.getByRole('button', { name: /^Launch crew: Launch kickoff/ }));
    expect(screen.getByTestId('where')).toHaveTextContent('/home?team=team-1&chat=c4&popout=1');
  });
});
