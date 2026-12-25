import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import SidebarChats, { loadChatListMode } from './SidebarChats';
import { NotificationsProvider } from '@/context/NotificationsContext';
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
const lists = vi.hoisted(() => ({
  extraChats: [] as Record<string, unknown>[],
  projects: [{ id: 'p1', name: 'Cognitrix', color: 'green', agents: ['agent-1'] }] as Record<string, unknown>[],
  errors: {} as Record<string, string | null>,
  failRefetch: false,
}));
const apiDelete = vi.hoisted(() => vi.fn());

vi.mock('@tauri-apps/api/core', () => ({
  invoke: tauriInvoke,
}));
vi.mock('@/context/AppContext', () => ({
  useUser: () => ({ user: { id: 'u1', email: 'a@example.com' } }),
}));
vi.mock('@/lib/api', () => ({
  api: { get: vi.fn().mockResolvedValue({ data: [] }), post: apiPost, patch: apiPatch, delete: apiDelete },
  errorMessage: (_e: unknown, fallback = 'error') => fallback,
}));
vi.mock('@/hooks/useResource', () => ({
  useResource: (path: string | null) => ({
    data: path === '/agents' ? [{ id: 'agent-1', name: 'Agent One' }, { id: 'agent-2', name: 'Writer' }]
      : path === '/teams' ? [{ id: 'team-1', name: 'Launch crew' }]
        : path === '/sessions/chats' ? (lists.extraChats.length ? [...CHATS, ...lists.extraChats] : CHATS)
          : path === '/projects' ? { projects: lists.projects } : [],
    loading: false,
    error: (path && lists.errors[path]) || null,
    loadedPath: path,
    refetch: (opts?: { silent?: boolean; throwOnError?: boolean }) => {
      refetchOf(path, opts);
      if (path === '/sessions/chats' && lists.failRefetch) {
        return opts?.throwOnError ? Promise.reject(new Error('offline')) : Promise.resolve();
      }
      return refetch(opts);
    },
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
const listTitles = (name: string) =>
  within(screen.getByRole('list', { name })).getAllByRole('listitem').map((li) => li.textContent || '');
const visibleNonPinnedTitles = () =>
  ['Running / Waiting', 'Today', 'Yesterday', 'Earlier'].flatMap((name) => {
    const list = screen.queryByRole('list', { name });
    return list ? within(list).getAllByRole('listitem').map((li) => li.textContent || '') : [];
  });

describe('SidebarChats', () => {
  beforeEach(() => {
    tauriInvoke.mockReset().mockResolvedValue(undefined);
    apiPost.mockReset().mockResolvedValue({ data: {} });
    apiPatch.mockReset().mockResolvedValue({ data: {} });
    refetch.mockReset().mockResolvedValue(undefined);
    refetchOf.mockReset();
    lists.extraChats = [];
    lists.projects = [{ id: 'p1', name: 'Cognitrix', color: 'green', agents: ['agent-1'] }];
    lists.errors = {};
    lists.failRefetch = false;
    apiDelete.mockReset().mockResolvedValue({ data: {} });
    localStorage.clear();
    setChatNav({ activeChatId: null, runningIds: [] });
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    delete (window as unknown as { __TAURI_INTERNALS__?: unknown }).__TAURI_INTERNALS__;
  });

  afterEach(() => {
    delete (window as unknown as { __TAURI_INTERNALS__?: unknown }).__TAURI_INTERNALS__;
  });

  it('lists pinned, running/waiting, and chronological groups separately with archived tucked away', async () => {
    renderList();
    expect(pinnedTitles()[0]).toContain('Budget review');
    expect(listTitles('Running / Waiting')[0]).toContain('Blog titles');
    const earlier = listTitles('Earlier');
    expect(earlier[0]).toContain('Trip to Accra');
    expect(earlier.some((t) => t.includes('Launch kickoff'))).toBe(true);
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
      expect(visibleNonPinnedTitles().some((t) => t.includes('Check build'))).toBe(false);

      await act(async () => { vi.advanceTimersByTime(2_200); });
      expect(screen.queryByRole('button', { name: 'Snoozed (1)' })).not.toBeInTheDocument();
      expect(visibleNonPinnedTitles().some((t) => t.includes('Check build'))).toBe(true);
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

  it('keeps re-reading the list while a chat is running somewhere, but pauses when document.hidden is true', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const hiddenDesc = Object.getOwnPropertyDescriptor(document, 'hidden');
    let isHidden = false;
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => isHidden });
    try {
      renderList();
      refetch.mockClear();
      await act(async () => { vi.advanceTimersByTime(4_100); });
      expect(refetch).toHaveBeenCalledWith({ silent: true });

      refetch.mockClear();
      isHidden = true;
      await act(async () => { vi.advanceTimersByTime(4_100); });
      expect(refetch).not.toHaveBeenCalled();
    } finally {
      if (hiddenDesc) Object.defineProperty(document, 'hidden', hiddenDesc);
      else delete (document as unknown as { hidden?: boolean }).hidden;
      vi.useRealTimers();
    }
  });

  it('re-reads the list through useResource refetch when version changes, and retries after a failed refetch', async () => {
    const get = vi.mocked(api.get);
    let version = 'v1';
    get.mockImplementation(async (path: string) => {
      if (path === '/sessions/chats/version') return { data: { version } } as never;
      return { data: [] } as never;
    });
    const chatRefetches = () => refetchOf.mock.calls.filter(([path]) => path === '/sessions/chats').length;
    CHATS[4].running = false;
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      renderList();
      await act(async () => { await Promise.resolve(); });
      // Nothing changed: no re-read.
      await act(async () => { vi.advanceTimersByTime(4_100); });
      expect(get).toHaveBeenCalledWith('/sessions/chats/version');
      expect(chatRefetches()).toBe(0);
      // Never bypasses useResource with a raw /sessions/chats call.
      expect(get.mock.calls.filter(([path]) => path === '/sessions/chats')).toHaveLength(0);
      // An agent started a chat elsewhere, but the re-read fails.
      version = 'v2';
      lists.failRefetch = true;
      await act(async () => { vi.advanceTimersByTime(4_100); });
      expect(chatRefetches()).toBe(1);
      // The failed re-read is tried again on the next tick.
      lists.failRefetch = false;
      await act(async () => { vi.advanceTimersByTime(4_100); });
      expect(chatRefetches()).toBe(2);
      // Once it succeeded, a stable token means no more re-reads.
      await act(async () => { vi.advanceTimersByTime(4_100); });
      expect(chatRefetches()).toBe(2);
    } finally {
      vi.useRealTimers();
      CHATS[4].running = true;
      lists.failRefetch = false;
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
    await userEvent.click(screen.getByRole('button', { name: 'List chats by: Recent' }));
    await userEvent.click(screen.getByRole('menuitemradio', { name: 'By agent' }));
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
  describe('devices', () => {
    const PC = { kind: 'paired', id: 'pc-1', name: 'DESKTOP-97FVSRU', at: '2026-11-04T10:00:00Z' };
    const SERVER = { kind: 'server', id: '', name: '', at: '2026-11-04T10:00:00Z' };
    const SANDBOX = { kind: 'sandbox', id: 'sandbox', name: 'Sandbox', at: '2026-11-04T10:00:00Z' };
    const MAC = { kind: 'device', id: 'mac-1', name: 'Mac mini', at: '2026-11-04T10:00:00Z' };
    const chat = (id: string, title: string, updated: string, extra: Record<string, unknown> = {}) =>
      ({ id, title, message_count: 2, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: updated, ...extra });
    const rowOf = (title: string) => screen.getByText(title).closest('[data-chat-row]') as HTMLElement;

    it('picks the layout from an accessible "Recent" menu and remembers By device', async () => {
      const user = userEvent.setup();
      renderList();
      const trigger = screen.getByRole('button', { name: 'List chats by: Recent' });
      expect(trigger).toHaveAttribute('aria-haspopup', 'menu');
      expect(trigger).toHaveTextContent('Recent');
      await user.click(trigger);
      const menu = screen.getByRole('menu', { name: 'List chats by' });
      expect(within(menu).getAllByRole('menuitemradio').map((el) => el.textContent)).toEqual(['Recent', 'By agent', 'By device']);
      expect(within(menu).getByRole('menuitemradio', { name: 'Recent' })).toHaveAttribute('aria-checked', 'true');
      // The checked item takes focus; arrows move it, Enter picks.
      expect(within(menu).getByRole('menuitemradio', { name: 'Recent' })).toHaveFocus();
      await user.keyboard('{ArrowDown}{ArrowDown}');
      expect(within(menu).getByRole('menuitemradio', { name: 'By device' })).toHaveFocus();
      await user.keyboard('{Enter}');
      expect(screen.queryByRole('menu')).not.toBeInTheDocument();
      expect(localStorage.getItem('chatList.mode')).toBe('device');
      const after = screen.getByRole('button', { name: 'List chats by: By device' });
      expect(after).toHaveFocus();
      // Escape closes without changing anything.
      await user.click(after);
      await user.keyboard('{Escape}');
      expect(screen.queryByRole('menu')).not.toBeInTheDocument();
      expect(localStorage.getItem('chatList.mode')).toBe('device');
    });

    it('reads a saved device mode back and falls back to Recent for anything else', () => {
      localStorage.setItem('chatList.mode', 'device');
      expect(loadChatListMode()).toBe('device');
      localStorage.setItem('chatList.mode', 'agent');
      expect(loadChatListMode()).toBe('agent');
      localStorage.setItem('chatList.mode', 'by-moon');
      expect(loadChatListMode()).toBe('recent');
      localStorage.removeItem('chatList.mode');
      expect(loadChatListMode()).toBe('recent');
    });

    it('shows a concise PC / SBX device chip only for chats that ran somewhere other than the server', () => {
      lists.extraChats = [
        chat('d-pc', 'On my PC', '2026-11-04T10:00:00Z', { ran_on: PC }),
        chat('d-server', 'On the server', '2026-11-04T09:00:00Z', { ran_on: SERVER }),
        chat('d-mac', 'On the Mac', '2026-11-04T08:00:00Z', { ran_on: MAC }),
        chat('d-sbx', 'In sandbox', '2026-11-04T07:00:00Z', { ran_on: SANDBOX }),
      ];
      renderList();
      const pc = within(rowOf('On my PC')).getByRole('img', { name: 'Ran on DESKTOP-97FVSRU' });
      expect(pc).toHaveAttribute('title', 'Ran on DESKTOP-97FVSRU');
      expect(pc).toHaveAttribute('data-device-chip', 'full');
      expect(pc).toHaveTextContent('PC');
      const sbx = within(rowOf('In sandbox')).getByRole('img', { name: 'Ran on Sandbox' });
      expect(sbx).toHaveTextContent('SBX');
      expect(within(rowOf('On the Mac')).getByRole('img', { name: 'Ran on Mac mini' })).toBeInTheDocument();
      expect(rowOf('On the server').querySelector('[data-device-chip]')).toBeNull();
      // Chats from before devices were recorded get no chip either.
      expect(rowOf('Trip to Accra').querySelector('[data-device-chip]')).toBeNull();
    });

    it('shrinks the chip to its icon next to a project or snooze chip, keeping the name for screen readers', async () => {
      lists.extraChats = [
        chat('d-proj', 'Project work', '2026-11-04T10:00:00Z', { ran_on: SANDBOX, project_id: 'p1', pinned: true }),
        chat('d-snz', 'Later on the PC', '2026-11-04T09:00:00Z', { ran_on: PC, snoozed_until: new Date(Date.now() + 3_600_000).toISOString() }),
      ];
      renderList();
      const proj = within(rowOf('Project work')).getByRole('img', { name: 'Ran on Sandbox' });
      expect(proj).toHaveAttribute('data-device-chip', 'icon');
      expect(proj).toHaveAttribute('title', 'Ran on Sandbox');
      expect(proj).not.toHaveTextContent('SBX');
      expect(rowOf('Project work')).toHaveTextContent('Cognitrix');
      await userEvent.click(screen.getByRole('button', { name: 'Snoozed (1)' }));
      const snoozed = within(rowOf('Later on the PC')).getByRole('img', { name: 'Ran on DESKTOP-97FVSRU' });
      expect(snoozed).toHaveAttribute('data-device-chip', 'icon');
    });

    it('groups By device: server, paired PCs, other devices, Sandbox, then a closed Older chats', async () => {
      lists.extraChats = [
        chat('d-sbx', 'Sandbox job', '2026-11-05T10:00:00Z', { ran_on: SANDBOX }),
        chat('d-mac', 'Mac job', '2026-11-05T09:00:00Z', { ran_on: MAC }),
        chat('d-pc', 'PC job', '2026-11-04T10:00:00Z', { ran_on: PC }),
        chat('d-server', 'Server job', '2026-11-01T10:00:00Z', { ran_on: SERVER }),
        chat('d-pin', 'Pinned on PC', '2026-11-05T11:00:00Z', { ran_on: PC, pinned: true }),
      ];
      localStorage.setItem('chatList.mode', 'device');
      const { container } = renderList();
      const keys = [...container.querySelectorAll('[data-chat-section]')].map((el) => el.getAttribute('data-chat-section'));
      expect(keys).toEqual(['device:server', 'device:paired:pc-1', 'device:device:mac-1', 'device:sandbox', 'device:older']);
      expect(screen.getByRole('region', { name: 'DESKTOP-97FVSRU chats' })).toHaveTextContent('PC job');
      expect(screen.getByRole('region', { name: 'This server chats' })).toHaveTextContent('Server job');
      // Rows under a device show their agent, not the device again.
      expect(rowOf('PC job').querySelector('[data-device-chip]')).toBeNull();
      expect(within(rowOf('PC job')).getByRole('button', { name: /^Agent One: PC job/ })).toBeInTheDocument();
      // Pinned stays on top, outside the device sections, with its chip.
      expect(pinnedTitles().some((t) => t.includes('Pinned on PC'))).toBe(true);
      expect(within(rowOf('Pinned on PC')).getByRole('img', { name: 'Ran on DESKTOP-97FVSRU' })).toBeInTheDocument();
      // Archived stays tucked away as before.
      expect(screen.getByRole('button', { name: 'Archived (1)' })).toBeInTheDocument();

      // Chats with no recorded device wait in a closed Older chats section.
      const older = screen.getByRole('region', { name: 'Older chats chats' });
      const toggle = within(older).getByRole('button', { name: /Older chats/ });
      expect(toggle).toHaveAttribute('aria-expanded', 'false');
      expect(screen.queryByText('Trip to Accra')).not.toBeInTheDocument();
      await userEvent.click(toggle);
      expect(toggle).toHaveAttribute('aria-expanded', 'true');
      expect(older).toHaveTextContent('Trip to Accra');
      expect(older).toHaveTextContent('Launch kickoff');
      // Other sections close as usual and are remembered.
      await userEvent.click(screen.getByRole('button', { name: /^DESKTOP-97FVSRU/, expanded: true }));
      expect(screen.queryByText('PC job')).not.toBeInTheDocument();
      expect(JSON.parse(localStorage.getItem('chatList.closedSections') || '[]')).toContain('device:paired:pc-1');
    });

    it('picks each chip and section icon from the device, with the OS only in the tooltip and label', async () => {
      const LAPTOP = { ...MAC, id: 'mbp-1', name: 'MacBook', platform: 'Darwin', role: 'desktop', form: 'laptop' };
      const TOWER = { ...MAC, id: 'pc-9', name: 'Tower', platform: 'Windows', role: 'desktop', form: 'desktop' };
      lists.extraChats = [
        chat('d-lap', 'On the laptop', '2026-11-05T10:00:00Z', { ran_on: LAPTOP }),
        chat('d-tow', 'On the tower', '2026-11-05T09:00:00Z', { ran_on: TOWER }),
        chat('d-mac', 'On the Mac', '2026-11-05T08:00:00Z', { ran_on: MAC }),
        chat('d-pc', 'On my PC', '2026-11-05T07:00:00Z', { ran_on: PC }),
        chat('d-sbx', 'In the sandbox', '2026-11-05T06:00:00Z', { ran_on: SANDBOX }),
      ];
      const { unmount } = renderList();
      const icon = (title: string) => rowOf(title).querySelector('[data-device-icon]')?.getAttribute('data-device-icon');
      expect(icon('On the laptop')).toBe('laptop');
      expect(icon('On the tower')).toBe('monitor');
      expect(icon('On the Mac')).toBe('monitor');
      expect(icon('On my PC')).toBe('monitor');
      expect(icon('In the sandbox')).toBe('cloud');
      const lap = within(rowOf('On the laptop')).getByRole('img', { name: 'Ran on MacBook (macOS)' });
      expect(lap).toHaveAttribute('title', 'Ran on MacBook (macOS)');
      expect(lap).toHaveTextContent(/^PC$/);
      expect(within(rowOf('On the tower')).getByRole('img', { name: 'Ran on Tower (Windows)' })).toBeInTheDocument();
      unmount();

      lists.extraChats = [...lists.extraChats, chat('d-srv', 'On the server', '2026-11-05T05:00:00Z', { ran_on: SERVER })];
      localStorage.setItem('chatList.mode', 'device');
      const { container } = renderList();
      const sectionIcons = Object.fromEntries([...container.querySelectorAll('[data-chat-section]')].map((el) => [
        el.getAttribute('data-chat-section'), el.querySelector('[data-device-icon]')?.getAttribute('data-device-icon')]));
      expect(sectionIcons).toEqual({
        'device:server': 'server', 'device:paired:pc-1': 'monitor', 'device:device:mbp-1': 'laptop',
        'device:device:pc-9': 'monitor', 'device:device:mac-1': 'monitor', 'device:sandbox': 'cloud', 'device:older': 'history',
      });
      expect(screen.getByRole('region', { name: 'MacBook chats' })).toBeInTheDocument();
      expect(container.querySelector('[data-chat-section="device:device:mbp-1"] [title]')).toHaveAttribute('title', 'MacBook (macOS)');
    });

    it('labels a collapsed device tile with its OS', () => {
      lists.extraChats = [chat('d-tow', 'Tower job', '2026-11-04T10:00:00Z',
        { ran_on: { ...MAC, id: 'pc-9', name: 'Tower', platform: 'Windows', role: 'desktop', form: 'desktop' } })];
      localStorage.setItem('chatList.mode', 'device');
      renderList(true);
      const tile = screen.getByRole('button', { name: 'Tower (Windows), 1 chat' });
      expect(tile.querySelector('[title]')).toHaveAttribute('title', 'Tower (Windows)');
      expect(tile.querySelector('[data-device-icon]')).toHaveAttribute('data-device-icon', 'monitor');
    });

    it('shows one rail tile per device when collapsed in By device', async () => {
      lists.extraChats = [chat('d-pc', 'PC job', '2026-11-04T10:00:00Z', { ran_on: PC })];
      localStorage.setItem('chatList.mode', 'device');
      renderList(true);
      expect(screen.getByRole('button', { name: 'DESKTOP-97FVSRU, 1 chat' })).toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Older chats, 3 chats' })).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: /^Agent One, / })).not.toBeInTheDocument();
      await userEvent.click(screen.getByRole('button', { name: 'DESKTOP-97FVSRU, 1 chat' }));
      const flyout = screen.getByRole('dialog', { name: 'DESKTOP-97FVSRU chats' });
      expect(within(flyout).queryByRole('button', { name: /^New chat with/ })).not.toBeInTheDocument();
      await userEvent.click(within(flyout).getByRole('button', { name: /PC job/ }));
      expect(screen.getByTestId('where')).toHaveTextContent('/home?chat=d-pc');
    });
  });

  describe('Option A v3 workspace features & ordering', () => {
    it('sorts chats by parsed epoch-ms instant rather than raw string comparison', () => {
      const todayBase = new Date();
      const iso = (offsetSec: number) => new Date(todayBase.getTime() - offsetSec * 1000).toISOString();
      const wholeSec = iso(120).replace(/\.\d+Z$/, 'Z');
      const newerFrac = wholeSec.replace('Z', '.500000+00:00');
      const newestSpace = iso(30).replace('T', ' ');
      lists.extraChats = [
        { id: 'ord-whole', title: 'Whole second chat', kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: wholeSec },
        { id: 'ord-frac', title: 'Fractional newer chat', kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: newerFrac },
        { id: 'ord-space', title: 'Space newest chat', kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: newestSpace },
      ];
      renderList();
      const today = listTitles('Today');
      expect(today.map((t) => t.replace(/^Agent One: /, ''))).toEqual([
        expect.stringContaining('Space newest chat'),
        expect.stringContaining('Fractional newer chat'),
        expect.stringContaining('Whole second chat'),
      ]);
    });

    it('renders expandable project accordions with 1-click chat switching and inline + new project chat', async () => {
      lists.extraChats = [
        { id: 'p-chat-1', title: 'Dual-rail build', kind: 'agent', agent_id: 'agent-1', team_id: null, project_id: 'p1', updated_at: '2026-11-04T10:00:00Z' },
      ];
      renderList();
      const accordion = screen.getByRole('region', { name: 'Projects' });
      expect(within(accordion).getByText('Cognitrix')).toBeInTheDocument();
      expect(within(accordion).getByText('Dual-rail build')).toBeInTheDocument();

      // 1-click chat switching inside project accordion.
      await userEvent.click(within(accordion).getByRole('button', { name: /^Agent One: Dual-rail build/ }));
      expect(screen.getByTestId('where')).toHaveTextContent('/home?chat=p-chat-1');

      // Inline + starts a new chat directly in that project.
      await userEvent.click(within(accordion).getByRole('button', { name: 'New chat in Cognitrix' }));
      expect(screen.getByTestId('where')).toHaveTextContent('/home?new=agent%3Aagent-1&project=p1');

      // Collapse project accordion hides its children.
      await userEvent.click(within(accordion).getByRole('button', { name: /Cognitrix/, expanded: true }));
      expect(screen.queryByText('Dual-rail build')).not.toBeInTheDocument();
    });

    it('filters by All / Projects / Unread with unread count and Wait badge', async () => {
      lists.extraChats = [
        { id: 'p-chat-1', title: 'Project thread', kind: 'agent', agent_id: 'agent-1', team_id: null, project_id: 'p1', updated_at: '2026-11-04T10:00:00Z' },
        { id: 'wait-chat', title: 'Approval needed thread', kind: 'agent', agent_id: 'agent-1', team_id: null, waiting: true, updated_at: '2026-11-04T11:00:00Z' },
      ];
      renderList();

      // Running / Waiting shows both Run and Wait pills.
      expect(screen.getByTestId('running-c5')).toHaveTextContent('Run');
      expect(screen.getByTestId('waiting-wait-chat')).toHaveTextContent('Wait');

      // Unread tab shows count 1 and filters down to unread/waiting threads.
      const unreadTab = screen.getByRole('tab', { name: /Unread/ });
      expect(unreadTab).toHaveTextContent('1');
      await userEvent.click(unreadTab);
      expect(screen.getByText('Approval needed thread')).toBeInTheDocument();
      expect(screen.queryByText('Trip to Accra')).not.toBeInTheDocument();

      // Projects tab shows project accordions only.
      await userEvent.click(screen.getByRole('tab', { name: 'Projects' }));
      expect(screen.getByText('Project thread')).toBeInTheDocument();
      expect(screen.queryByText('Trip to Accra')).not.toBeInTheDocument();
    });

    it('supports quick Pin action on hover overlay without shifting row button padding or cluttering selected rows at rest', async () => {
      setChatNav({ activeChatId: 'c1', runningIds: [] });
      renderList();
      const row = screen.getByText('Trip to Accra').closest('[data-chat-row]') as HTMLElement;
      const mainBtn = within(row).getByRole('button', { name: /^Agent One: Trip to Accra/ });
      // Zero text-shift: no hover padding-right jump class on the row button.
      expect(mainBtn.className).not.toContain('group-hover:pr-');
      // Even selected rows stay uncluttered at rest until hovered/focused on desktop.
      expect(screen.getByTestId('row-actions-c1')).toHaveClass('md:opacity-0', 'md:group-hover:opacity-100');
      await userEvent.click(screen.getByTestId('row-pin-c1'));
      await waitFor(() => expect(apiPatch).toHaveBeenCalledWith('/sessions/c1', { pinned: true }));
    });

    it('resets filter back to All when picking a list mode from the Recent menu', async () => {
      lists.extraChats = [
        { id: 'p-chat-1', title: 'Project thread', kind: 'agent', agent_id: 'agent-1', team_id: null, project_id: 'p1', updated_at: '2026-11-04T10:00:00Z' },
      ];
      renderList();
      await userEvent.click(screen.getByRole('tab', { name: 'Projects' }));
      expect(screen.queryByText('Trip to Accra')).not.toBeInTheDocument();

      await userEvent.click(screen.getByRole('button', { name: 'List chats by: Recent' }));
      await userEvent.click(screen.getByRole('menuitemradio', { name: 'By agent' }));
      expect(screen.getByRole('tab', { name: 'All' })).toHaveAttribute('aria-selected', 'true');
      expect(screen.getByRole('region', { name: 'Agent One chats' })).toHaveTextContent('Trip to Accra');
    });

    it('shows quick project-dot flyouts in collapsed Rail-Only Focus Mode', async () => {
      lists.extraChats = [
        { id: 'p-chat-1', title: 'Dual-rail build', kind: 'agent', agent_id: 'agent-1', team_id: null, project_id: 'p1', updated_at: '2026-11-04T10:00:00Z' },
      ];
      renderList(true);
      await userEvent.click(screen.getByRole('button', { name: 'Cognitrix, 1 chat' }));
      const flyout = screen.getByRole('dialog', { name: 'Cognitrix chats' });
      expect(within(flyout).getByText('Dual-rail build')).toBeInTheDocument();
      await userEvent.click(within(flyout).getByRole('button', { name: 'New chat in Cognitrix' }));
      expect(screen.getByTestId('where')).toHaveTextContent('/home?new=agent%3Aagent-1&project=p1');
    });

    it('keeps mobile touch targets >= 44px and shows explicit + buttons on project rows without hover dependency', () => {
      lists.extraChats = [
        { id: 'p-chat-1', title: 'Mobile touch thread', kind: 'agent', agent_id: 'agent-1', team_id: null, project_id: 'p1', updated_at: '2026-11-04T10:00:00Z' },
        { id: 'c-done-1', title: 'Finished thread', kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-11-02T10:00:00Z', settled: true },
      ];
      renderList();

      // Filter pills and Recent mode trigger are >= 44px on mobile.
      for (const tab of screen.getAllByRole('tab')) {
        expect(tab).toHaveClass('min-h-11');
      }
      expect(screen.getByRole('button', { name: 'List chats by: Recent' })).toHaveClass('min-h-11');

      // Explicit + button on project row is 44×44 on mobile and never hidden without md: breakpoint.
      const addInProject = screen.getByRole('button', { name: 'New chat in Cognitrix' });
      expect(addInProject).toHaveClass('h-11', 'w-11');
      expect(addInProject.className.split(/\s+/)).not.toContain('opacity-0');

      // Chat rows and their ⋯ menu triggers are >= 44px on mobile.
      const rowBtn = screen.getByRole('button', { name: /^Agent One: Mobile touch thread/ });
      expect(rowBtn).toHaveClass('min-h-11', 'pr-12');
      const moreMenuBtn = screen.getByRole('button', { name: 'More actions for Mobile touch thread' });
      expect(moreMenuBtn).toHaveClass('h-11', 'w-11');

      // Bottom bucket strip trigger is >= 44px on mobile.
      expect(screen.getByRole('button', { name: 'Done (1)' })).toHaveClass('min-h-11');

      // Filter tablist can scroll horizontally within narrow/localized drawers so mode menu stays inside.
      const tablist = screen.getByRole('tablist', { name: 'Filter threads' });
      expect(tablist).toHaveClass('min-w-0', 'overflow-x-auto');
    });

    it('portals ChatRowMenu into document.body with fixed clamping and flips upward near the bottom edge', async () => {
      const user = userEvent.setup();
      const origHeight = window.innerHeight;
      Object.defineProperty(window, 'innerHeight', { configurable: true, writable: true, value: 600 });
      try {
        renderList();
        const trigger = screen.getByRole('button', { name: 'More actions for Trip to Accra' });
        vi.spyOn(trigger, 'getBoundingClientRect').mockReturnValue({
          top: 540, bottom: 564, left: 200, right: 224, width: 24, height: 24, x: 200, y: 540, toJSON: () => ({}),
        });
        await user.click(trigger);

        const menu = screen.getByRole('menu', { name: 'More actions for Trip to Accra' });
        expect(menu.parentElement).toBe(document.body);
        expect(menu).toHaveClass('fixed', 'z-[60]', 'overflow-y-auto');
        expect(menu.style.bottom).not.toBe('');
        expect(menu.style.top).toBe('');
      } finally {
        Object.defineProperty(window, 'innerHeight', { configurable: true, writable: true, value: origHeight });
      }
    });

    it('reopens a previously collapsed project accordion when expanded from ChatRail', async () => {
      localStorage.setItem('chatList.closedSections', JSON.stringify(['project:p1']));
      lists.extraChats = [
        { id: 'p-chat-1', title: 'Dual-rail build', kind: 'agent', agent_id: 'agent-1', team_id: null, project_id: 'p1', updated_at: '2026-11-04T10:00:00Z' },
      ];
      const onExpand = vi.fn();
      const { rerender } = renderList(true, '/dashboard', onExpand);

      await userEvent.click(screen.getByRole('button', { name: 'Cognitrix, 1 chat' }));
      const flyout = screen.getByRole('dialog', { name: 'Cognitrix chats' });
      await userEvent.click(within(flyout).getByRole('button', { name: /Expand panel/ }));
      expect(onExpand).toHaveBeenCalledOnce();
      expect(JSON.parse(localStorage.getItem('chatList.closedSections') || '[]')).not.toContain('project:p1');

      // Re-rendering expanded shows the reopened project's chat rows.
      rerender(
        <MemoryRouter initialEntries={['/dashboard']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
          <SidebarChats collapsed={false} onExpand={onExpand} />
          <Routes><Route path="*" element={<Where />} /></Routes>
        </MemoryRouter>,
      );
      expect(screen.getByText('Dual-rail build')).toBeInTheDocument();
    });

    it('prioritizes the Wait badge over Run when a running chat awaits approval/input, while keeping mutations disabled', async () => {
      const user = userEvent.setup();
      setChatNav({ activeChatId: null, runningIds: ['c-wait-run'] });
      lists.extraChats = [
        {
          id: 'c-wait-run',
          title: 'Awaiting approval thread',
          kind: 'agent',
          agent_id: 'agent-1',
          team_id: null,
          running: true,
          waiting: true,
          updated_at: '2026-11-04T11:30:00Z',
        },
      ];
      renderList();

      expect(screen.getByTestId('waiting-c-wait-run')).toHaveTextContent('Wait');
      expect(screen.queryByTestId('running-c-wait-run')).not.toBeInTheDocument();

      // Mutations remain disabled while the run is still active.
      await user.click(screen.getByRole('button', { name: 'More actions for Awaiting approval thread' }));
      const menu = screen.getByRole('menu', { name: 'More actions for Awaiting approval thread' });
      expect(within(menu).getByRole('menuitem', { name: 'Rename' })).toBeDisabled();
      expect(within(menu).getByRole('menuitem', { name: 'Delete' })).toBeDisabled();
    });

    it('refreshes chronological Today/Yesterday sections across midnight even with no snoozed threads', () => {
      vi.useFakeTimers();
      try {
        const beforeMidnight = new Date(2026, 10, 4, 23, 59, 0);
        vi.setSystemTime(beforeMidnight);
        lists.extraChats = [
          {
            id: 'c-midnight',
            title: 'Late evening thread',
            kind: 'agent',
            agent_id: 'agent-1',
            team_id: null,
            updated_at: new Date(2026, 10, 4, 20, 0, 0).toISOString(),
          },
        ];

        renderList();
        const todayHeader = screen.getByText('Today').closest('div') as HTMLElement;
        expect(todayHeader.nextElementSibling).toHaveTextContent('Late evening thread');

        act(() => {
          vi.advanceTimersByTime(65_000);
        });

        const yesterdayHeader = screen.getByText('Yesterday').closest('div') as HTMLElement;
        expect(yesterdayHeader.nextElementSibling).toHaveTextContent('Late evening thread');
        expect(screen.queryByText('Today')).not.toBeInTheDocument();
      } finally {
        vi.useRealTimers();
      }
    });

    it('advances relative timestamps during the day for expanded rows and collapsed rail flyouts without snoozes', () => {
      vi.useFakeTimers();
      try {
        const morning = new Date(2026, 10, 4, 10, 0, 0);
        vi.setSystemTime(morning);
        lists.extraChats = [
          {
            id: 'c-fresh',
            title: 'Fresh daytime thread',
            kind: 'agent',
            agent_id: 'agent-1',
            team_id: null,
            updated_at: morning.toISOString(),
          },
        ];

        const { unmount } = renderList();
        const row = screen.getByText('Fresh daytime thread').closest('[data-chat-row]') as HTMLElement;
        expect(row).toHaveTextContent('Now');

        act(() => {
          vi.advanceTimersByTime(2 * 60_000);
        });
        expect(row).toHaveTextContent('2m');
        expect(row).not.toHaveTextContent('Now');

        act(() => {
          vi.advanceTimersByTime(2 * 60 * 60_000);
        });
        expect(row).toHaveTextContent('2h');

        unmount();

        // Collapsed rail flyout also advances relative timestamps during the day.
        const afternoon = new Date(2026, 10, 4, 14, 0, 0);
        vi.setSystemTime(afternoon);
        lists.extraChats = [
          {
            id: 'c-fresh-rail',
            title: 'Fresh rail thread',
            kind: 'agent',
            agent_id: 'agent-1',
            team_id: null,
            updated_at: afternoon.toISOString(),
          },
        ];
        renderList(true);
        fireEvent.click(screen.getByRole('button', { name: /Agent One, / }));
        const flyout = screen.getByRole('dialog', { name: 'Agent One chats' });
        expect(within(flyout).getByRole('button', { name: /Fresh rail thread/ })).toHaveTextContent('Now');

        act(() => {
          vi.advanceTimersByTime(2 * 60_000);
        });
        expect(within(flyout).getByRole('button', { name: /Fresh rail thread/ })).toHaveTextContent('2m');
      } finally {
        vi.useRealTimers();
      }
    });

    it('persists read state when opening an unread chat while retaining pending-input Wait state', async () => {
      localStorage.setItem('cognitrix.notifications:u1', JSON.stringify([
        {
          id: 'n-c1',
          event: 'agent_alert',
          title: 'Reply in Trip to Accra',
          body: 'Done',
          href: '/home?chat=c1',
          createdAt: Date.now() - 60_000,
          read: false,
        },
        {
          id: 'n-c4',
          event: 'agent_alert',
          title: 'Reply in Launch kickoff',
          body: 'Done',
          href: '/home?team=team-1&chat=c4',
          createdAt: Date.now() - 30_000,
          read: false,
        },
      ]));
      lists.extraChats = [
        { id: 'wait-chat', title: 'Approval needed thread', kind: 'agent', agent_id: 'agent-1', team_id: null, waiting: true, updated_at: '2026-11-04T11:00:00Z' },
      ];

      render(
        <MemoryRouter initialEntries={['/dashboard']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
          <NotificationsProvider suppressBackground>
            <SidebarChats collapsed={false} onExpand={vi.fn()} />
            <Routes><Route path="*" element={<Where />} /></Routes>
          </NotificationsProvider>
        </MemoryRouter>,
      );

      const unreadTab = screen.getByRole('tab', { name: /Unread/ });
      expect(unreadTab).toHaveTextContent('3');

      // Open Trip to Accra (unread notification) and activate it.
      await userEvent.click(screen.getByRole('button', { name: /^Agent One: Trip to Accra/ }));
      act(() => { setChatNav({ activeChatId: 'c1', runningIds: [] }); });
      expect(screen.getByTestId('where')).toHaveTextContent('/home?chat=c1');

      // Switch away to Budget review (c2): Trip to Accra must NOT return to Unread.
      await userEvent.click(screen.getByRole('button', { name: /^Agent One: Budget review/ }));
      act(() => { setChatNav({ activeChatId: 'c2', runningIds: [] }); });
      expect(unreadTab).toHaveTextContent('2');

      await userEvent.click(unreadTab);
      expect(screen.queryByText('Trip to Accra')).not.toBeInTheDocument();
      expect(screen.getByText('Launch kickoff')).toBeInTheDocument();
      expect(screen.getByText('Approval needed thread')).toBeInTheDocument();

      // Persisted read state in localStorage.
      const saved = JSON.parse(localStorage.getItem('cognitrix.notifications:u1') || '[]') as { id: string; read: boolean }[];
      expect(saved.find((n) => n.id === 'n-c1')?.read).toBe(true);
      expect(saved.find((n) => n.id === 'n-c4')?.read).toBe(false);

      // Opening and leaving the waiting thread retains its pending-input Wait state.
      await userEvent.click(screen.getByRole('button', { name: /^Agent One: Approval needed thread/ }));
      act(() => { setChatNav({ activeChatId: 'wait-chat', runningIds: [] }); });
      await userEvent.click(screen.getByRole('tab', { name: 'All' }));
      await userEvent.click(screen.getByRole('button', { name: /^Agent One: Budget review/ }));
      act(() => { setChatNav({ activeChatId: 'c2', runningIds: [] }); });
      expect(screen.getByTestId('waiting-wait-chat')).toHaveTextContent('Wait');
      expect(unreadTab).toHaveTextContent('2');
    });

    it('sorts projects in the Projects filter by latest activity across all project chats while keeping pinned chats first', async () => {
      const origProjects = lists.projects;
      lists.projects = [
        { id: 'p-alpha', name: 'Alpha', color: 'green', agents: ['agent-1'] },
        { id: 'p-beta', name: 'Beta', color: 'blue', agents: ['agent-1'] },
      ];
      lists.extraChats = [
        { id: 'alpha-pinned-old', title: 'Old pinned spec', kind: 'agent', agent_id: 'agent-1', team_id: null, project_id: 'p-alpha', pinned: true, updated_at: '2026-10-15T10:00:00Z' },
        { id: 'alpha-active-new', title: 'Fresh active chat', kind: 'agent', agent_id: 'agent-1', team_id: null, project_id: 'p-alpha', updated_at: '2026-11-04T12:00:00Z' },
        { id: 'beta-yesterday', title: 'Yesterday work', kind: 'agent', agent_id: 'agent-1', team_id: null, project_id: 'p-beta', updated_at: '2026-11-03T12:00:00Z' },
      ];
      try {
        renderList();
        await userEvent.click(screen.getByRole('tab', { name: 'Projects' }));

        const accordions = screen.getByTestId('project-accordions');
        const alphaAccordion = accordions.querySelector('[data-project-accordion="p-alpha"]') as HTMLElement;
        const betaAccordion = accordions.querySelector('[data-project-accordion="p-beta"]') as HTMLElement;
        expect(alphaAccordion).toBeTruthy();
        expect(betaAccordion).toBeTruthy();
        // Alpha has the newest activity (Nov 4) so it must sort before Beta (Nov 3),
        // even though Alpha's first (pinned) chat is older (Oct 15).
        expect(alphaAccordion.compareDocumentPosition(betaAccordion) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

        // Pinned-first ordering inside Alpha's accordion is preserved.
        const alphaRows = within(alphaAccordion).getAllByRole('button', { name: /^Agent One:/ });
        expect(alphaRows.map((b) => b.textContent)).toEqual([
          expect.stringContaining('Old pinned spec'),
          expect.stringContaining('Fresh active chat'),
        ]);
      } finally {
        lists.projects = origProjects;
      }
    });
  });
});
