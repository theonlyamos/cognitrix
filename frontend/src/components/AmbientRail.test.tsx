import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import AmbientRail, { TOGGLE_LIVE_VOICE_EVENT } from '@/components/AmbientRail';
import { TOGGLE_SIDEBAR_EVENT } from '@/components/Sidebar';
import { StageProvider, useStage } from '@/context/StageContext';
import { ThemeProvider } from '@/context/ThemeContext';
import { setChatNav } from '@/lib/chatNav';
import { resetSharedGets } from '@/lib/sharedGet';
import { getShellMode, setShellMode } from '@/lib/uiMode';
import type { Swarm } from '@/lib/swarms';

const apiGet = vi.hoisted(() => vi.fn());
const apiPost = vi.hoisted(() => vi.fn());

const notificationsState = vi.hoisted(() => ({
  notifications: [
    {
      id: 'n1',
      event: 'task_done',
      title: 'Nightly build finished',
      body: 'All checks passed',
      href: '/tasks/t-42',
      read: false,
      createdAt: Date.now() - 30_000,
    },
  ],
  inbox: [
    {
      id: 'i1',
      kind: 'approval',
      session_id: 'c1',
    },
  ],
  unread: 3,
  markAllRead: vi.fn(),
  markRead: vi.fn(),
  push: vi.fn(),
  refreshInbox: vi.fn(),
}));

vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>();
  return {
    ...actual,
    api: {
      ...actual.api,
      get: apiGet,
      post: apiPost,
      put: vi.fn().mockResolvedValue({ data: {} }),
      patch: vi.fn().mockResolvedValue({ data: {} }),
      delete: vi.fn().mockResolvedValue({ data: {} }),
    },
  };
});

vi.mock('@/context/AppContext', () => ({
  useUser: () => ({ user: { id: 'u1', name: 'Test User', email: 'test@example.com' }, logout: vi.fn() }),
}));

vi.mock('@/context/NotificationsContext', () => ({
  useNotifications: () => notificationsState,
  useOptionalNotifications: () => notificationsState,
}));

function makeSwarm(id: string, title = 'Deploy check'): Swarm {
  return {
    id,
    session_id: 'chat-1',
    agent_name: 'Lead',
    title,
    mode: 'fanout',
    status: 'running',
    stop_reason: '',
    judge: {},
    ledger: { total: 2, done: 1, failed: 0, stopped: 0, running: 1, queued: 0, tokens: 1200, token_budget: 0 },
    started_at: '2026-12-25T10:00:00Z',
    finished_at: '',
    workers: [],
  };
}

function LocationProbe() {
  const location = useLocation();
  return <div data-testid="location-probe">{location.pathname}{location.search}</div>;
}

function StageProbe() {
  const stage = useStage();
  return (
    <div data-testid="stage-probe">
      {stage.isOpen && stage.activeTarget ? JSON.stringify(stage.activeTarget) : 'closed'}
    </div>
  );
}

interface RenderOpts {
  path?: string;
  withStage?: boolean;
  mobileOpen?: boolean;
  onNavigate?: () => void;
  onOpenSearch?: () => void;
  searchOpen?: boolean;
  withComposer?: boolean;
}

function renderRail({
  path = '/home',
  withStage = true,
  mobileOpen = false,
  onNavigate,
  onOpenSearch,
  searchOpen = false,
  withComposer = false,
}: RenderOpts = {}) {
  const content = (
    <>
      <AmbientRail
        mobileOpen={mobileOpen}
        onNavigate={onNavigate}
        onOpenSearch={onOpenSearch}
        searchOpen={searchOpen}
      />
      {withComposer && (
        <main>
          <div data-testid="composer-box">
            <textarea aria-label="Composer input" />
          </div>
        </main>
      )}
      <LocationProbe />
      {withStage && <StageProbe />}
    </>
  );

  return render(
    <MemoryRouter initialEntries={[path]} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
      <ThemeProvider>
        {withStage ? <StageProvider>{content}</StageProvider> : content}
      </ThemeProvider>
    </MemoryRouter>,
  );
}

describe('AmbientRail, AccountMenu shell switcher, and Stage-aware NotificationPopover', () => {
  beforeEach(() => {
    localStorage.clear();
    resetSharedGets();
    setShellMode('stage');
    setChatNav({ activeChatId: null, runningIds: [] });
    notificationsState.inbox = [{ id: 'i1', kind: 'approval', session_id: 'c1' }];
    notificationsState.unread = 3;
    notificationsState.notifications = [
      {
        id: 'n1',
        event: 'task_done',
        title: 'Nightly build finished',
        body: 'All checks passed',
        href: '/tasks/t-42',
        read: false,
        createdAt: Date.now() - 30_000,
      },
    ];
    notificationsState.markAllRead.mockReset();
    notificationsState.markRead.mockReset();
    apiPost.mockReset().mockResolvedValue({ data: {} });
    apiGet.mockReset().mockImplementation(async (url: string) => {
      if (url === '/swarms') return { data: [] };
      if (url === '/projects') {
        return {
          data: {
            projects: [
              { id: 'p-1', name: 'Alpha', color: 'blue', pinned: false, archived: false },
              { id: 'p-2', name: 'Beta', color: 'green', pinned: true, archived: false },
              { id: 'p-3', name: 'Gamma', color: 'amber', pinned: false, archived: false },
              { id: 'p-4', name: 'Delta', color: 'red', pinned: false, archived: false },
              { id: 'p-5', name: 'Epsilon', color: 'violet', pinned: false, archived: false },
              { id: 'p-arch', name: 'Archived', color: 'slate', pinned: true, archived: true },
            ],
          },
        };
      }
      if (url === '/sessions/chats') {
        return {
          data: [
            {
              id: 'chat-1',
              title: 'Sprint planning',
              kind: 'agent',
              agent_id: 'a-1',
              team_id: null,
              updated_at: '2026-12-25T18:00:00Z',
              message_count: 4,
            },
          ],
        };
      }
      if (url === '/agents') return { data: [{ id: 'a-1', name: 'Coder' }] };
      if (url === '/teams') return { data: [] };
      if (url === '/shared/chats') return { data: [] };
      return { data: [] };
    });
  });

  it('maintains 52px desktop stacking discipline with md:transform-none and focuses composer from Brand/Home on /home', async () => {
    const user = userEvent.setup();
    renderRail({ path: '/home', withComposer: true });

    const rail = screen.getByTestId('ambient-rail');
    const classes = rail.className.split(/\s+/);
    expect(classes).toContain('w-[52px]');
    expect(classes).toContain('md:transform-none');
    expect(classes.filter((c) => c.startsWith('md:') && /translate|rotate|scale|skew/.test(c))).toEqual([]);

    const brand = screen.getByRole('link', { name: 'Cognitrix home' });
    expect(brand).toHaveAttribute('href', '/home');
    const composer = screen.getByRole('textbox', { name: 'Composer input' });
    expect(composer).not.toHaveFocus();

    await user.click(brand);
    expect(composer).toHaveFocus();

    const chatLink = screen.getByRole('link', { name: 'Assistant Chat' });
    expect(chatLink).toHaveAttribute('aria-current', 'page');
    expect(chatLink).toHaveClass('cx-rail-active');
    expect(screen.queryByTestId('assistant-live-dot')).toBeNull();
  });

  it('shows a 6px accent live dot on Assistant Chat when away from /home with live activity', async () => {
    apiGet.mockImplementation(async (url: string) => {
      if (url === '/swarms') return { data: [makeSwarm('sw-1')] };
      if (url === '/projects') return { data: { projects: [] } };
      return { data: [] };
    });

    renderRail({ path: '/tasks' });

    const dot = await screen.findByTestId('assistant-live-dot');
    expect(dot).toHaveClass('h-1.5', 'w-1.5', 'bg-accent');
    const chatLink = screen.getByRole('link', { name: 'Assistant Chat' });
    expect(chatLink).not.toHaveAttribute('aria-current');
  });

  it('toggles the 300px Projects & Threads flyout, supports TOGGLE_SIDEBAR_EVENT, pin persistence, and Escape/outside dismissal', async () => {
    const user = userEvent.setup();
    const { unmount } = renderRail({ path: '/home' });

    // Waiting > 0 -> bg-warn pulse dot.
    expect(screen.getByTestId('threads-pulse-dot')).toHaveClass('bg-warn');

    const threadsBtn = screen.getByRole('button', { name: 'Projects and chats' });
    expect(threadsBtn).toHaveAttribute('aria-expanded', 'false');

    // Open via TOGGLE_SIDEBAR_EVENT (⌘[).
    fireEvent(window, new Event(TOGGLE_SIDEBAR_EVENT));
    const flyout = await screen.findByTestId('threads-flyout');
    expect(flyout).toHaveClass('fixed', 'left-[58px]', 'w-[300px]', 'z-50');
    expect(within(flyout).getByRole('button', { name: 'New chat' })).toBeInTheDocument();
    expect(await within(flyout).findByTestId('row-done-chat-1')).toBeInTheDocument();

    // Unpinned closes on Escape and restores focus to trigger.
    await user.keyboard('{Escape}');
    expect(screen.queryByTestId('threads-flyout')).toBeNull();
    expect(threadsBtn).toHaveFocus();

    // Reopen and close on outside click when unpinned.
    await user.click(threadsBtn);
    expect(screen.getByTestId('threads-flyout')).toBeInTheDocument();
    fireEvent.mouseDown(document.body);
    expect(screen.queryByTestId('threads-flyout')).toBeNull();

    // Reopen, pin it, verify persistence and immunity to outside click + Escape.
    await user.click(threadsBtn);
    const pinBtn = screen.getByRole('button', { name: 'Pin drawer' });
    await user.click(pinBtn);
    expect(localStorage.getItem('cognitrix.rail.threadsPinned')).toBe('1');
    expect(screen.getByRole('button', { name: 'Unpin drawer' })).toHaveAttribute('aria-pressed', 'true');

    fireEvent.mouseDown(document.body);
    await user.keyboard('{Escape}');
    expect(screen.getByTestId('threads-flyout')).toBeInTheDocument();

    // Remount restores pinned open state.
    unmount();
    renderRail({ path: '/home' });
    expect(screen.getByTestId('threads-flyout')).toBeInTheDocument();
  });

  it('shows bg-accent pulse dot on Threads when waiting === 0 and swarms are running', async () => {
    notificationsState.inbox = [];
    notificationsState.unread = 0;
    apiGet.mockImplementation(async (url: string) => {
      if (url === '/swarms') return { data: [makeSwarm('sw-1')] };
      if (url === '/projects') return { data: { projects: [] } };
      return { data: [] };
    });

    renderRail({ path: '/home' });
    await waitFor(() => {
      expect(screen.getByTestId('threads-pulse-dot')).toHaveClass('bg-accent');
    });
  });

  it('handles Running Jobs & Swarms: summons Stage when 0 active, opens Live Activity popover with 9+ cap, Open in Stage, Stop, and Stop all when >0', async () => {
    const user = userEvent.setup();
    const { unmount } = renderRail({ path: '/home', withStage: true });

    // 0 active swarms -> summons { kind: 'swarm' } on Stage.
    const idleBtn = screen.getByRole('button', { name: 'Active swarms' });
    await user.click(idleBtn);
    expect(screen.getByTestId('stage-probe').textContent).toBe(JSON.stringify({ kind: 'swarm' }));
    unmount();

    // 0 active swarms without StageProvider -> navigates /swarms.
    const noStage = renderRail({ path: '/home', withStage: false });
    await user.click(screen.getByRole('button', { name: 'Active swarms' }));
    expect(screen.getByTestId('location-probe').textContent).toBe('/swarms');
    noStage.unmount();

    // 10 active swarms -> badge shows 9+ and pulse ring; popover supports Open in Stage, Stop, Stop all.
    const manySwarms = Array.from({ length: 10 }, (_, idx) => makeSwarm(`sw-${idx + 1}`, `Swarm ${idx + 1}`));
    apiGet.mockImplementation(async (url: string) => {
      if (url === '/swarms') return { data: manySwarms };
      if (url === '/projects') return { data: { projects: [] } };
      return { data: [] };
    });

    renderRail({ path: '/home', withStage: true });

    const badge = await screen.findByTestId('swarms-badge');
    expect(badge).toHaveTextContent('9+');
    expect(badge).toHaveClass('bg-accent');
    expect(screen.getByTestId('swarms-pulse-ring')).toBeInTheDocument();

    const activeBtn = screen.getByRole('button', { name: 'Active swarms: 10 active' });
    await user.click(activeBtn);

    const popover = screen.getByTestId('swarms-popover');
    expect(popover).toHaveClass('left-[58px]');

    const stopOneBtn = within(popover).getByRole('button', { name: 'Stop Swarm 1' });
    await user.click(stopOneBtn);
    expect(apiPost).toHaveBeenCalledWith('/swarms/sw-1/stop');

    const stopAllBtn = within(popover).getByRole('button', { name: 'Stop all' });
    await user.click(stopAllBtn);
    expect(apiPost).toHaveBeenCalledWith('/swarms/stop-all');

    const openInStageButtons = within(popover).getAllByRole('button', { name: 'Open in Stage' });
    await user.click(openInStageButtons[0]);
    expect(screen.getByTestId('stage-probe').textContent).toBe(JSON.stringify({ kind: 'swarm', id: 'sw-1' }));
  });

  it('falls back to /swarms?swarm=<id> when clicking Open in Stage without StageProvider', async () => {
    const user = userEvent.setup();
    apiGet.mockImplementation(async (url: string) => {
      if (url === '/swarms') return { data: [makeSwarm('sw-7', 'Build job')] };
      if (url === '/projects') return { data: { projects: [] } };
      return { data: [] };
    });

    renderRail({ path: '/home', withStage: false });
    const trigger = await screen.findByRole('button', { name: 'Active swarms: 1 active' });
    await user.click(trigger);
    await user.click(screen.getByRole('button', { name: 'Open in Stage' }));
    expect(screen.getByTestId('location-probe').textContent).toBe('/swarms?swarm=sw-7');
  });

  it('renders unified Inbox badge (warn for waiting, accent for unread, 9+ cap) and supports Shift+Click to summon inbox on Stage', async () => {
    const user = userEvent.setup();
    notificationsState.inbox = [];
    notificationsState.unread = 12;

    renderRail({ path: '/home', withStage: true });

    const badge = screen.getByTestId('inbox-badge');
    expect(badge).toHaveTextContent('9+');
    expect(badge).toHaveClass('bg-accent');

    const bell = screen.getByRole('button', { name: /Inbox, 12 new/i });
    fireEvent.click(bell, { shiftKey: true });
    expect(screen.getByTestId('stage-probe').textContent).toBe(JSON.stringify({ kind: 'inbox' }));
    expect(screen.queryByRole('dialog', { name: 'Notifications' })).toBeNull();

    // Plain click toggles NotificationPopover.
    await user.click(bell);
    expect(screen.getByRole('dialog', { name: 'Notifications' })).toBeInTheDocument();
  });

  it('highlights Summon/Omnibar when searchOpen and invokes onOpenSearch', async () => {
    const user = userEvent.setup();
    const onOpenSearch = vi.fn();
    renderRail({ path: '/home', searchOpen: true, onOpenSearch });

    const searchBtn = screen.getByRole('button', { name: 'Search' });
    expect(searchBtn).toHaveClass('border-accent-ink', 'bg-panel-2', 'text-fg');
    await user.click(searchBtn);
    expect(onOpenSearch).toHaveBeenCalledOnce();
  });

  it('renders top 4 active Project quick tiles (pinned first, excluding archived) and summons them on Stage', async () => {
    const user = userEvent.setup();
    renderRail({ path: '/home', withStage: true });

    const tiles = await screen.findByTestId('project-quick-tiles');
    const buttons = within(tiles).getAllByRole('button');
    expect(buttons).toHaveLength(4);
    expect(buttons.map((b) => b.getAttribute('aria-label'))).toEqual(['Beta', 'Alpha', 'Gamma', 'Delta']);

    await user.click(buttons[0]);
    expect(screen.getByTestId('stage-probe').textContent).toBe(JSON.stringify({ kind: 'project', id: 'p-2' }));
  });

  it('dispatches TOGGLE_LIVE_VOICE_EVENT on /home, navigates /home?voice=1 off /home, and handles Alt+V outside inputs', async () => {
    const user = userEvent.setup();
    const onVoice = vi.fn();
    window.addEventListener(TOGGLE_LIVE_VOICE_EVENT, onVoice);

    const { unmount } = renderRail({ path: '/home', withComposer: true });
    const voiceBtn = screen.getByRole('button', { name: 'Live Voice' });
    expect(voiceBtn).toHaveClass('chill-orb', 'rounded-full', 'h-[34px]', 'w-[34px]');

    await user.click(voiceBtn);
    expect(onVoice).toHaveBeenCalledTimes(1);

    // Alt+V outside inputs fires event.
    fireEvent.keyDown(document.body, { key: 'v', altKey: true });
    expect(onVoice).toHaveBeenCalledTimes(2);

    // Alt+V inside textarea is ignored.
    const textarea = screen.getByRole('textbox', { name: 'Composer input' });
    fireEvent.keyDown(textarea, { key: 'v', altKey: true });
    expect(onVoice).toHaveBeenCalledTimes(2);
    unmount();

    // Off /home -> navigates to /home?voice=1.
    renderRail({ path: '/tasks' });
    await user.click(screen.getByRole('button', { name: 'Live Voice' }));
    expect(screen.getByTestId('location-probe').textContent).toBe('/home?voice=1');

    window.removeEventListener(TOGGLE_LIVE_VOICE_EVENT, onVoice);
  });

  it('renders the mobile slide-over drawer with SidebarChats above a min-h-11 bottom dock when mobileOpen is true', async () => {
    const user = userEvent.setup();
    const onNavigate = vi.fn();
    const onOpenSearch = vi.fn();
    renderRail({ path: '/home', mobileOpen: true, onNavigate, onOpenSearch });

    const drawer = screen.getByTestId('ambient-mobile-drawer');
    expect(drawer).toHaveAttribute('id', 'primary-navigation');
    expect(drawer).toHaveClass('fixed', 'inset-y-0', 'left-0', 'z-50', 'md:hidden');

    expect(await within(drawer).findByTestId('row-done-chat-1')).toBeInTheDocument();

    const dock = within(drawer).getByTestId('ambient-mobile-dock');
    const dockNav = within(dock).getByRole('navigation', { name: 'Main' });
    const dockItems = [
      within(dockNav).getByRole('link', { name: 'Home' }),
      within(dockNav).getByRole('button', { name: 'Helpers' }),
      within(dockNav).getByRole('button', { name: 'Inbox' }),
      within(dockNav).getByRole('button', { name: 'Search' }),
      within(dockNav).getByRole('button', { name: 'Voice' }),
    ];
    for (const el of dockItems) {
      expect(el).toHaveClass('min-h-11');
    }
    expect(within(dock).getByRole('button', { name: 'Account menu' })).toBeInTheDocument();

    await user.click(within(dockNav).getByRole('button', { name: 'Search' }));
    expect(onOpenSearch).toHaveBeenCalledOnce();
    expect(onNavigate).toHaveBeenCalled();
  });

  it('switches Shell Mode in AccountMenu and opens Settings in Stage on /home while bypassing Stage on Ctrl+Click or Classic mode', async () => {
    const user = userEvent.setup();
    renderRail({ path: '/home', withStage: true });

    const accountBtn = screen.getByRole('button', { name: 'Account menu' });
    await user.click(accountBtn);

    const group = screen.getByRole('radiogroup', { name: 'Workspace mode' });
    const stageRadio = within(group).getByRole('radio', { name: 'Dynamic Stage' });
    const classicRadio = within(group).getByRole('radio', { name: 'Classic' });
    expect(stageRadio).toHaveAttribute('aria-checked', 'true');
    expect(classicRadio).toHaveAttribute('aria-checked', 'false');

    // Plain click on Settings in stage mode on /home opens Stage.
    await user.click(screen.getByRole('menuitem', { name: 'Settings' }));
    expect(screen.getByTestId('stage-probe').textContent).toBe(JSON.stringify({ kind: 'settings', section: 'account' }));
    expect(screen.queryByRole('menu')).toBeNull();

    // Ctrl+Click on Settings does NOT open Stage (keeps /settings link navigation).
    await user.click(accountBtn);
    const settingsLink = screen.getByRole('menuitem', { name: 'Settings' });
    expect(settingsLink).toHaveAttribute('href', '/settings');
    fireEvent.click(settingsLink, { ctrlKey: true });
    expect(screen.queryByRole('menu')).toBeNull();

    // Switching to Classic mode persists shellMode and plain click navigates /settings.
    await user.click(accountBtn);
    await user.click(within(screen.getByRole('radiogroup', { name: 'Workspace mode' })).getByRole('radio', { name: 'Classic' }));
    expect(getShellMode()).toBe('classic');
    await user.click(screen.getByRole('menuitem', { name: 'Settings' }));
    expect(screen.getByTestId('location-probe').textContent).toBe('/settings');
  });

  it('routes NotificationPopover clicks to Stage on /home in stage mode and preserves navigation with modifiers or classic mode', async () => {
    const user = userEvent.setup();
    renderRail({ path: '/home', withStage: true });

    const bell = screen.getByRole('button', { name: /Inbox: 1 waiting/i });

    // 1. Clicking notification row maps /tasks/t-42 -> { kind: 'task', id: 't-42' } on Stage.
    await user.click(bell);
    const dialog1 = screen.getByRole('dialog', { name: 'Notifications' });
    await user.click(within(dialog1).getByRole('button', { name: /Nightly build finished/i }));
    expect(notificationsState.markRead).toHaveBeenCalledWith('n1');
    expect(screen.getByTestId('stage-probe').textContent).toBe(JSON.stringify({ kind: 'task', id: 't-42' }));

    // 2. Clicking Needs-you banner opens { kind: 'inbox', tab: 'waiting' } on Stage.
    await user.click(bell);
    const dialog2 = screen.getByRole('dialog', { name: 'Notifications' });
    await user.click(within(dialog2).getByRole('link', { name: /Open your inbox to answer/i }));
    expect(screen.getByTestId('stage-probe').textContent).toBe(JSON.stringify({ kind: 'inbox', tab: 'waiting' }));

    // 3. Clicking All notifications opens { kind: 'inbox', tab: 'recent' } on Stage.
    await user.click(bell);
    const dialog3 = screen.getByRole('dialog', { name: 'Notifications' });
    await user.click(within(dialog3).getByRole('link', { name: 'All notifications and settings' }));
    expect(screen.getByTestId('stage-probe').textContent).toBe(JSON.stringify({ kind: 'inbox', tab: 'recent' }));

    // 4. Modifier click (Ctrl+Click) on notification row bypasses Stage and navigates to /tasks/t-42.
    await user.click(bell);
    const dialog4 = screen.getByRole('dialog', { name: 'Notifications' });
    fireEvent.click(within(dialog4).getByRole('button', { name: /Nightly build finished/i }), { ctrlKey: true });
    expect(screen.getByTestId('location-probe').textContent).toBe('/tasks/t-42');
  });

  it('uses classic navigation in NotificationPopover when shellMode is classic', async () => {
    const user = userEvent.setup();
    setShellMode('classic');
    renderRail({ path: '/home', withStage: true });

    const bell = screen.getByRole('button', { name: /Inbox: 1 waiting/i });
    await user.click(bell);
    const dialog = screen.getByRole('dialog', { name: 'Notifications' });
    await user.click(within(dialog).getByRole('button', { name: /Nightly build finished/i }));

    expect(screen.getByTestId('location-probe').textContent).toBe('/tasks/t-42');
    expect(screen.getByTestId('stage-probe').textContent).toBe('closed');
  });
});
