import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import AppLayout from '@/components/AppLayout';
import { ChillChatScreen } from '@/pages/ChatScreen';
import { useNotifications } from '@/context/NotificationsContext';
import { ThemeProvider } from '@/context/ThemeContext';
import { api } from '@/lib/api';

const appSource = readFileSync(resolve(process.cwd(), 'src/App.tsx'), 'utf8');
const cssSource = readFileSync(resolve(process.cwd(), 'src/app.css'), 'utf8');

vi.mock('@/components/stage/StageHost', async () => {
  const { useOptionalStage } = await import('@/context/StageContext');
  function StageHostStub() {
    const stage = useOptionalStage();
    return (
      <div data-testid="stage-host-stub" data-stage-kind={stage?.activeTarget?.kind ?? ''}>
        Stage: {stage?.activeTarget?.kind ?? 'empty'}
      </div>
    );
  }
  return { default: StageHostStub, StageHost: StageHostStub };
});

vi.mock('@/context/AppContext', () => ({
  useOptionalUser: () => ({ id: 'user-1', name: 'Test User', email: 'test@example.com' }),
  useUser: () => ({
    user: {
      id: 'user-1',
      name: 'Test User',
      email: 'test@example.com',
    },
    isLoading: false,
    login: vi.fn(),
    logout: vi.fn(),
    checkAuth: vi.fn().mockResolvedValue(undefined),
  }),
}));

vi.mock('@tauri-apps/api/core', () => ({
  invoke: vi.fn().mockResolvedValue(null),
}));
vi.mock('@tauri-apps/api/event', () => ({
  listen: vi.fn().mockResolvedValue(() => {}),
}));
vi.mock('@/lib/api', () => ({
  api: { get: vi.fn().mockResolvedValue({ data: [] }), post: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  errorMessage: (_e: unknown, fallback = 'error') => fallback,
}));

function renderShell(initialEntries: string[] = ['/home']) {
  return render(
    <MemoryRouter
      initialEntries={initialEntries}
      future={{ v7_relativeSplatPath: true, v7_startTransition: true }}
    >
      <ThemeProvider>
        <Routes>
          <Route element={<AppLayout />}>
            <Route path="/home" element={<div>Authenticated home</div>} />
            <Route path="/dashboard" element={<div>Authenticated dashboard</div>} />
            <Route path="/agents" element={<div>Authenticated agents</div>} />
            <Route path="/projects" element={<div>Authenticated projects</div>} />
            <Route path="/inbox" element={<div>Authenticated inbox</div>} />
          </Route>
        </Routes>
      </ThemeProvider>
    </MemoryRouter>,
  );
}

describe('AppLayout', () => {
  beforeEach(() => {
    localStorage.clear();
  });

  afterEach(() => {
    localStorage.clear();
  });

  it('opts the production BrowserRouter into both React Router v7 future flags and routes signed-in PublicRoute by shellMode', () => {
    const browserRouterTag = /<BrowserRouter[^>]*>/.exec(appSource)?.[0];

    expect(browserRouterTag).toContain(
      'future={{ v7_relativeSplatPath: true, v7_startTransition: true }}',
    );
    expect(appSource).toContain("getShellMode() === 'stage' ? '/home' : '/dashboard'");
  });

  it('mounts AmbientRail (not Classic Sidebar) by default in Stage mode and keeps legacy uiMode=chill on /home', () => {
    localStorage.setItem('uiMode', 'chill');
    renderShell();

    expect(screen.getByText('Authenticated home')).toBeInTheDocument();
    expect(screen.getByTestId('ambient-rail')).toBeInTheDocument();
    expect(screen.getByTestId('ambient-rail')).not.toHaveAttribute('data-collapsed');
    expect(screen.queryByRole('link', { name: 'Agents' })).not.toBeInTheDocument();
  });

  it('opens and closes the AmbientRail mobile drawer with Escape in Stage mode', async () => {
    renderShell();
    const trigger = screen.getByRole('button', { name: 'Open navigation' });
    expect(trigger).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByTestId('ambient-mobile-drawer')).not.toBeInTheDocument();

    await userEvent.click(trigger);

    expect(trigger).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByTestId('ambient-mobile-drawer')).toBeInTheDocument();

    await userEvent.keyboard('{Escape}');

    expect(trigger).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByTestId('ambient-mobile-drawer')).not.toBeInTheDocument();
  });

  it('toggles shellMode between stage and classic with Ctrl+Shift+. and ignores it in ?popout=1', async () => {
    const view = renderShell();
    expect(screen.getByTestId('ambient-rail')).toBeInTheDocument();

    await userEvent.keyboard('{Control>}{Shift>}.{/Shift}{/Control}');

    expect(localStorage.getItem('shellMode')).toBe('classic');
    expect(screen.queryByTestId('ambient-rail')).not.toBeInTheDocument();
    expect(screen.getByRole('complementary', { name: 'Primary navigation' })).toHaveAttribute(
      'data-collapsed',
    );

    await userEvent.keyboard('{Control>}{Shift>}.{/Shift}{/Control}');

    expect(localStorage.getItem('shellMode')).toBe('stage');
    expect(screen.getByTestId('ambient-rail')).toBeInTheDocument();
    view.unmount();

    // Ignored in ?popout=1
    renderShell(['/home?chat=c1&popout=1']);
    await userEvent.keyboard('{Control>}{Shift>}.{/Shift}{/Control}');
    expect(localStorage.getItem('shellMode')).toBe('stage');
  });

  it('summons Stage with G A / G P / G I on /home, navigates Stage history, expands with Ctrl+Shift+\\, and closes with Escape', async () => {
    renderShell();
    const main = screen.getByRole('main');
    expect(main).not.toHaveClass('lg:min-w-[380px]');

    // G A opens Agent in Stage
    await userEvent.keyboard('ga');
    expect(await screen.findByTestId('stage-host-stub')).toHaveAttribute('data-stage-kind', 'agent');
    expect(main).toHaveClass('lg:min-w-[380px]');

    // G P opens Project in Stage
    await userEvent.keyboard('gp');
    expect(await screen.findByTestId('stage-host-stub')).toHaveAttribute('data-stage-kind', 'project');

    // G I opens Inbox in Stage
    await userEvent.keyboard('gi');
    expect(await screen.findByTestId('stage-host-stub')).toHaveAttribute('data-stage-kind', 'inbox');

    // Alt+ArrowLeft / Alt+ArrowRight navigates Stage history
    await userEvent.keyboard('{Alt>}{ArrowLeft}{/Alt}');
    expect(screen.getByTestId('stage-host-stub')).toHaveAttribute('data-stage-kind', 'project');
    await userEvent.keyboard('{Alt>}{ArrowRight}{/Alt}');
    expect(screen.getByTestId('stage-host-stub')).toHaveAttribute('data-stage-kind', 'inbox');

    // Ctrl+Shift+\ toggles expand on the open Stage
    const expandBtn = screen.getByRole('button', { name: 'Expand' });
    expect(expandBtn).toHaveAttribute('aria-pressed', 'false');
    await userEvent.keyboard('{Control>}{Shift>}\\{/Shift}{/Control}');
    expect(screen.getByRole('button', { name: 'Restore' })).toHaveAttribute('aria-pressed', 'true');
    await userEvent.keyboard('{Control>}{Shift>}\\{/Shift}{/Control}');
    expect(screen.getByRole('button', { name: 'Expand' })).toHaveAttribute('aria-pressed', 'false');

    // Escape is ignored while a dialog is open in the document
    const fakeDialog = document.createElement('div');
    fakeDialog.setAttribute('role', 'dialog');
    document.body.appendChild(fakeDialog);
    try {
      await userEvent.keyboard('{Escape}');
      expect(screen.getByTestId('stage-host-stub')).toBeInTheDocument();
    } finally {
      fakeDialog.remove();
    }

    // Escape closes the open desktop Stage when no modal/menu is open
    await userEvent.keyboard('{Escape}');
    await waitFor(() => {
      expect(screen.queryByTestId('stage-host-stub')).not.toBeInTheDocument();
    });
    expect(main).not.toHaveClass('lg:min-w-[380px]');
  });

  it('navigates with G D to /dashboard in Stage mode, and falls back to routes for G A / G P / G I off /home', async () => {
    renderShell();

    await userEvent.keyboard('gd');
    expect(await screen.findByText('Authenticated dashboard')).toBeInTheDocument();

    await userEvent.keyboard('ga');
    expect(await screen.findByText('Authenticated agents')).toBeInTheDocument();

    await userEvent.keyboard('gp');
    expect(await screen.findByText('Authenticated projects')).toBeInTheDocument();

    await userEvent.keyboard('gi');
    expect(await screen.findByText('Authenticated inbox')).toBeInTheDocument();
  });

  it('redirects ChillChatScreen /chill?new=1 to /home?new=1 and sets shellMode to stage', async () => {
    localStorage.setItem('shellMode', 'classic');
    function Where() {
      const { pathname, search } = useLocation();
      return <div data-testid="where">{pathname}{search}</div>;
    }
    render(
      <MemoryRouter initialEntries={['/chill?new=1']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <ThemeProvider>
          <Routes>
            <Route element={<AppLayout />}>
              <Route path="/chill" element={<ChillChatScreen />} />
              <Route path="/home" element={<Where />} />
            </Route>
          </Routes>
        </ThemeProvider>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('where')).toHaveTextContent('/home?new=1');
    expect(localStorage.getItem('shellMode')).toBe('stage');
    expect(screen.getByTestId('ambient-rail')).toBeInTheDocument();
  });

  it('opens and closes primary navigation on mobile in Classic mode', async () => {
    localStorage.setItem('shellMode', 'classic');
    renderShell();
    const trigger = screen.getByRole('button', { name: 'Open navigation' });
    expect(trigger).toHaveAttribute('aria-expanded', 'false');

    await userEvent.click(trigger);

    expect(trigger).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByRole('complementary', { name: 'Primary navigation' })).toHaveAttribute(
      'data-mobile-open',
      'true',
    );

    await userEvent.keyboard('{Escape}');

    expect(trigger).toHaveAttribute('aria-expanded', 'false');
  });

  it('closes mobile navigation after following a route in Classic mode', async () => {
    localStorage.setItem('shellMode', 'classic');
    renderShell();
    await userEvent.click(screen.getByRole('button', { name: 'Open navigation' }));

    await userEvent.click(screen.getByRole('link', { name: 'Agents' }));

    expect(screen.getByRole('button', { name: 'Open navigation' })).toHaveAttribute(
      'aria-expanded',
      'false',
    );
  });

  it('keeps the closed mobile drawer non-interactive with a desktop visibility override in Classic mode', async () => {
    localStorage.setItem('shellMode', 'classic');
    renderShell();
    const navigation = screen.getByRole('complementary', { name: 'Primary navigation' });

    expect(navigation).toHaveClass('invisible', '-translate-x-full', 'md:visible');

    await userEvent.click(screen.getByRole('button', { name: 'Open navigation' }));

    expect(navigation).toHaveClass('visible', 'translate-x-0', 'md:visible');
    expect(navigation).not.toHaveClass('invisible');
  });

  it('does not expose an inactive search control', () => {
    localStorage.setItem('shellMode', 'classic');
    renderShell();

    expect(screen.queryByRole('button', { name: /Search & run/i })).not.toBeInTheDocument();
  });

  it('uses 44px mobile touch targets with compact desktop overrides in Classic mode', () => {
    localStorage.setItem('shellMode', 'classic');
    renderShell();
    const navigation = screen.getByRole('complementary', { name: 'Primary navigation' });

    expect(screen.getByRole('button', { name: 'Open navigation' })).toHaveClass('h-11', 'w-11');
    for (const link of within(navigation).getAllByRole('link')) {
      expect(link).toHaveClass('min-h-11');
      expect(link.className).toMatch(/md:min-h-(0|\[34px\])/);
    }
    expect(within(navigation).getByRole('button', { name: 'Account menu' })).toHaveClass(
      'min-h-11',
      'md:min-h-0',
    );
  });

  it('leaves shell focus styling to the global semantic focus contract', async () => {
    localStorage.setItem('shellMode', 'classic');
    renderShell();
    const navigation = screen.getByRole('complementary', { name: 'Primary navigation' });
    const shellControls = [
      screen.getByRole('button', { name: 'Open navigation' }),
      ...within(navigation).getAllByRole('link'),
      ...within(navigation).getAllByRole('button'),
    ];

    expect(cssSource).toContain(
      ':focus-visible { outline: 2px solid var(--focus); outline-offset: 2px; }',
    );
    for (const control of shellControls) {
      expect(control.className).not.toContain('focus-visible:outline');
    }

    await userEvent.click(screen.getByRole('button', { name: 'Open navigation' }));

    expect(screen.getByRole('button', { name: 'Close navigation' }).className).not.toContain(
      'focus-visible:outline',
    );
  });

  it('renders authenticated content in a named main landmark', () => {
    renderShell();

    expect(screen.getByRole('main')).toHaveAttribute('id', 'main-content');
  });

  it('scopes document scroll locking to the authenticated shell lifetime', () => {
    const view = renderShell();

    expect(document.documentElement).toHaveClass('app-scroll-locked');

    view.unmount();

    expect(document.documentElement).not.toHaveClass('app-scroll-locked');
  });

  it('hides the sidebar and suppresses background inbox/task polling and OS notifications in a pop-out thread window (?popout=1)', async () => {
    const tauriInvoke = vi.fn().mockResolvedValue(null);
    const win = window as unknown as {
      __TAURI_INTERNALS__?: Record<string, unknown>;
      __TAURI_EVENT_PLUGIN_INTERNALS__?: Record<string, unknown>;
    };
    win.__TAURI_INTERNALS__ = {
      invoke: tauriInvoke,
      transformCallback: vi.fn().mockReturnValue(1),
    };
    win.__TAURI_EVENT_PLUGIN_INTERNALS__ = {
      unregisterListener: vi.fn(),
    };
    vi.mocked(api.get).mockClear();

    function PopoutProbe() {
      const notifications = useNotifications();
      return (
        <div>
          <div>Pop-out thread</div>
          <button
            type="button"
            onClick={() => notifications.push({ event: 'approval', title: 'Local alert', body: 'In popout' })}
          >
            Trigger local alert
          </button>
          <span data-testid="popout-notifs">{notifications.notifications.length}</span>
        </div>
      );
    }

    const view = render(
      <MemoryRouter initialEntries={['/home?chat=c1&popout=1']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <ThemeProvider>
          <Routes>
            <Route element={<AppLayout />}>
              <Route path="/home" element={<PopoutProbe />} />
            </Route>
          </Routes>
        </ThemeProvider>
      </MemoryRouter>,
    );
    try {
      expect(screen.getByText('Pop-out thread')).toBeInTheDocument();
      expect(screen.queryByRole('complementary', { name: 'Primary navigation' })).not.toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Open in main window' })).toBeInTheDocument();
      await new Promise((resolve) => setTimeout(resolve, 20));
      const fetched = vi.mocked(api.get).mock.calls.map(([path]) => path);
      expect(fetched).not.toContain('/inbox');
      expect(fetched).not.toContain('/tasks');

      await userEvent.click(screen.getByRole('button', { name: 'Trigger local alert' }));
      expect(screen.getByTestId('popout-notifs')).toHaveTextContent('1');
      expect(tauriInvoke).not.toHaveBeenCalledWith('desktop_notify', expect.anything());
    } finally {
      view.unmount();
      await new Promise((resolve) => setTimeout(resolve, 10));
      delete win.__TAURI_INTERNALS__;
      delete win.__TAURI_EVENT_PLUGIN_INTERNALS__;
    }
  });

  it('toggles Rail-Only Focus Mode with Ctrl/Cmd+[ and navigates with G D / G A / G P / G I chords in Classic mode', async () => {
    localStorage.setItem('shellMode', 'classic');
    localStorage.removeItem('sidebar.collapsed');
    renderShell();
    const navigation = screen.getByRole('complementary', { name: 'Primary navigation' });
    expect(navigation).toHaveAttribute('data-collapsed', 'false');

    await userEvent.keyboard('{Control>}[[{/Control}');
    expect(navigation).toHaveAttribute('data-collapsed', 'true');

    await userEvent.keyboard('{Meta>}[[{/Meta}');
    expect(navigation).toHaveAttribute('data-collapsed', 'false');

    // G D -> /dashboard, G A -> /agents, G P -> /projects, G I -> /inbox
    await userEvent.keyboard('gd');
    expect(await screen.findByText('Authenticated dashboard')).toBeInTheDocument();

    await userEvent.keyboard('ga');
    expect(await screen.findByText('Authenticated agents')).toBeInTheDocument();

    await userEvent.keyboard('gp');
    expect(await screen.findByText('Authenticated projects')).toBeInTheDocument();

    await userEvent.keyboard('gi');
    expect(await screen.findByText('Authenticated inbox')).toBeInTheDocument();
  });

  it('ignores G-chord shortcuts while typing inside an input field', async () => {
    render(
      <MemoryRouter initialEntries={['/home']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <ThemeProvider>
          <Routes>
            <Route element={<AppLayout />}>
              <Route path="/home" element={<input aria-label="Draft box" />} />
              <Route path="/agents" element={<div>Authenticated agents</div>} />
            </Route>
          </Routes>
        </ThemeProvider>
      </MemoryRouter>,
    );
    const input = screen.getByRole('textbox', { name: 'Draft box' });
    await userEvent.click(input);
    await userEvent.type(input, 'ga');
    expect(input).toHaveValue('ga');
    expect(screen.queryByText('Authenticated agents')).not.toBeInTheDocument();
    expect(screen.queryByTestId('stage-host-stub')).not.toBeInTheDocument();
  });

  it('navigates desktop Ctrl/Cmd+N to /home?new=1 and preserves popout=1', async () => {
    const win = window as unknown as {
      __TAURI_INTERNALS__?: Record<string, unknown>;
      __TAURI_EVENT_PLUGIN_INTERNALS__?: Record<string, unknown>;
    };
    win.__TAURI_INTERNALS__ = { invoke: vi.fn().mockResolvedValue(null), transformCallback: vi.fn().mockReturnValue(1) };
    win.__TAURI_EVENT_PLUGIN_INTERNALS__ = { unregisterListener: vi.fn() };
    function Where() {
      const { pathname, search } = useLocation();
      return <div data-testid="where">{pathname}{search}</div>;
    }
    let second: ReturnType<typeof render> | null = null;
    try {
      const first = render(
        <MemoryRouter initialEntries={['/agents']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
          <ThemeProvider>
            <Routes>
              <Route element={<AppLayout />}>
                <Route path="/home" element={<Where />} />
                <Route path="/agents" element={<Where />} />
              </Route>
            </Routes>
          </ThemeProvider>
        </MemoryRouter>,
      );
      await userEvent.keyboard('{Control>}n{/Control}');
      expect(screen.getByTestId('where')).toHaveTextContent('/home?new=1');
      first.unmount();

      second = render(
        <MemoryRouter initialEntries={['/home?chat=c1&popout=1']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
          <ThemeProvider>
            <Routes>
              <Route element={<AppLayout />}>
                <Route path="/home" element={<Where />} />
              </Route>
            </Routes>
          </ThemeProvider>
        </MemoryRouter>,
      );
      await userEvent.keyboard('{Meta>}n{/Meta}');
      expect(screen.getByTestId('where')).toHaveTextContent('/home?new=1&popout=1');
    } finally {
      second?.unmount();
      await new Promise((resolve) => setTimeout(resolve, 10));
      delete win.__TAURI_INTERNALS__;
      delete win.__TAURI_EVENT_PLUGIN_INTERNALS__;
    }
  });

  it('ignores Ctrl/Cmd+[ inside editable fields and respects defaultPrevented on Ctrl/Cmd+[ and G chords', async () => {
    localStorage.setItem('shellMode', 'classic');
    localStorage.removeItem('sidebar.collapsed');
    render(
      <MemoryRouter initialEntries={['/home']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <ThemeProvider>
          <Routes>
            <Route element={<AppLayout />}>
              <Route path="/home" element={<textarea aria-label="Editor" />} />
              <Route path="/dashboard" element={<div>Authenticated dashboard</div>} />
            </Route>
          </Routes>
        </ThemeProvider>
      </MemoryRouter>,
    );
    const navigation = screen.getByRole('complementary', { name: 'Primary navigation' });
    const editor = screen.getByRole('textbox', { name: 'Editor' });
    await userEvent.click(editor);
    expect(navigation).toHaveAttribute('data-collapsed', 'false');

    await userEvent.keyboard('{Control>}[[{/Control}');
    expect(navigation).toHaveAttribute('data-collapsed', 'false');

    // Outside an editor, defaultPrevented events are also ignored.
    editor.blur();
    const stopAll = (e: KeyboardEvent) => e.preventDefault();
    document.addEventListener('keydown', stopAll, { capture: true });
    try {
      await userEvent.keyboard('{Control>}[[{/Control}');
      expect(navigation).toHaveAttribute('data-collapsed', 'false');

      await userEvent.keyboard('gd');
      expect(screen.queryByText('Authenticated dashboard')).not.toBeInTheDocument();
    } finally {
      document.removeEventListener('keydown', stopAll, { capture: true });
    }
  });
});
