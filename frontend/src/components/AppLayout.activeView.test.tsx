import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import AppLayout from '@/components/AppLayout';
import { ACTIVE_VIEW_STORAGE_KEY, readMirroredActiveView, useActiveView } from '@/context/ActiveViewContext';
import { useOptionalStage } from '@/context/StageContext';
import { ThemeProvider } from '@/context/ThemeContext';
import { dismissDoneToast, markThreadDone } from '@/lib/threadDone';

const apiPost = vi.hoisted(() => vi.fn().mockResolvedValue({ data: {} }));
const apiGet = vi.hoisted(() => vi.fn().mockResolvedValue({ data: [] }));

vi.mock('@/components/stage/StageHost', async () => {
  const { useOptionalStage: useOptStage } = await import('@/context/StageContext');
  function StageHostStub() {
    const stage = useOptStage();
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
    user: { id: 'user-1', name: 'Test User', email: 'test@example.com' },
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
  api: {
    get: apiGet,
    post: apiPost,
    patch: vi.fn().mockResolvedValue({ data: {} }),
    delete: vi.fn().mockResolvedValue({ data: {} }),
  },
  errorMessage: (_e: unknown, fallback = 'error') => fallback,
}));

function ActiveViewProbe() {
  const activeView = useActiveView();
  const stage = useOptionalStage();
  return (
    <div>
      <div data-testid="av-route">{activeView.snapshot.route}</div>
      <div data-testid="av-shell-mode">{activeView.snapshot.shell_mode ?? ''}</div>
      <div data-testid="av-stage-kind">{activeView.snapshot.stage?.kind ?? ''}</div>
      <div data-testid="av-stage-section">{activeView.snapshot.stage?.section ?? ''}</div>
      <div data-testid="av-sidebar-open">{String(activeView.snapshot.sidebar_open)}</div>
      <div data-testid="av-summary">{activeView.summary}</div>
      <button
        type="button"
        onClick={() => stage?.openStage({ kind: 'settings', section: 'models', label: 'Models' }, { source: 'user' })}
      >
        Open Models Stage
      </button>
    </div>
  );
}

function renderWithAppLayout(initialEntries: string[] = ['/home']) {
  return render(
    <MemoryRouter
      initialEntries={initialEntries}
      future={{ v7_relativeSplatPath: true, v7_startTransition: true }}
    >
      <ThemeProvider>
        <Routes>
          <Route element={<AppLayout />}>
            <Route path="/home" element={<ActiveViewProbe />} />
            <Route path="/dashboard" element={<ActiveViewProbe />} />
            <Route path="/projects/:id" element={<ActiveViewProbe />} />
            <Route path="/chill" element={<ActiveViewProbe />} />
          </Route>
        </Routes>
      </ThemeProvider>
    </MemoryRouter>,
  );
}

describe('AppLayout ActiveViewProvider & ThreadDoneToast polish', () => {
  beforeEach(() => {
    localStorage.clear();
    apiGet.mockReset().mockResolvedValue({ data: [] });
    apiPost.mockReset().mockResolvedValue({ data: {} });
    dismissDoneToast();
  });

  afterEach(() => {
    dismissDoneToast();
    localStorage.clear();
  });

  it('mounts ActiveViewProvider inside StageProvider so Outlet children receive live route, shell mode, and open Stage', async () => {
    renderWithAppLayout(['/home']);

    expect(screen.getByTestId('av-route')).toHaveTextContent('/home');
    expect(screen.getByTestId('av-shell-mode')).toHaveTextContent('stage');
    expect(screen.getByTestId('av-stage-kind')).toBeEmptyDOMElement();
    expect(screen.getByTestId('av-summary')).toHaveTextContent('Assistant');

    // Opening a Stage view updates ActiveViewContext inside Outlet
    await userEvent.click(screen.getByRole('button', { name: 'Open Models Stage' }));
    await waitFor(() => {
      expect(screen.getByTestId('av-stage-kind')).toHaveTextContent('settings');
      expect(screen.getByTestId('av-stage-section')).toHaveTextContent('models');
      expect(screen.getByTestId('av-summary')).toHaveTextContent('Models');
    });

    // Toggling shell mode updates ActiveViewContext shell_mode to classic (clearing hidden stage) and back
    await userEvent.keyboard('{Control>}{Shift>}.{/Shift}{/Control}');
    await waitFor(() => {
      expect(screen.getByTestId('av-shell-mode')).toHaveTextContent('classic');
      expect(screen.getByTestId('av-stage-kind')).toBeEmptyDOMElement();
      expect(screen.getByTestId('av-summary')).toHaveTextContent('Assistant');
    });
    await userEvent.keyboard('{Control>}{Shift>}.{/Shift}{/Control}');
    await waitFor(() => {
      expect(screen.getByTestId('av-shell-mode')).toHaveTextContent('stage');
      expect(screen.getByTestId('av-stage-kind')).toHaveTextContent('settings');
      expect(screen.getByTestId('av-summary')).toHaveTextContent('Models');
    });
  });

  it('opens CommandPalette on Ctrl+K / Cmd+K showing the live Context: pill for route and open Stage', async () => {
    // 1. Route context (/projects/proj-1)
    const routeView = renderWithAppLayout(['/projects/proj-1']);
    expect(screen.getByTestId('av-route')).toHaveTextContent('/projects/proj-1');
    expect(screen.getByTestId('av-summary')).toHaveTextContent('Project');

    await userEvent.keyboard('{Control>}k{/Control}');
    expect(await screen.findByRole('dialog', { name: 'Command palette' })).toBeInTheDocument();
    expect(screen.getByText('Context: Project')).toBeInTheDocument();

    // Close palette and unmount
    await userEvent.keyboard('{Escape}');
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'Command palette' })).not.toBeInTheDocument();
    });
    routeView.unmount();

    // 2. Open Stage context on /home via Cmd+K
    renderWithAppLayout(['/home']);
    await userEvent.click(screen.getByRole('button', { name: 'Open Models Stage' }));
    await waitFor(() => {
      expect(screen.getByTestId('av-summary')).toHaveTextContent('Models');
    });

    await userEvent.keyboard('{Meta>}k{/Meta}');
    expect(await screen.findByRole('dialog', { name: 'Command palette' })).toBeInTheDocument();
    expect(screen.getByText('Context: Models')).toBeInTheDocument();
  });

  it('works cleanly without regressions in popout, classic, and chill modes', () => {
    // Popout mode
    const popoutView = renderWithAppLayout(['/home?chat=c1&popout=1']);
    expect(screen.getByTestId('av-route')).toHaveTextContent('/home');
    expect(screen.getByTestId('av-stage-kind')).toBeEmptyDOMElement();
    expect(screen.queryByTestId('ambient-rail')).not.toBeInTheDocument();
    popoutView.unmount();

    // Classic mode
    localStorage.setItem('shellMode', 'classic');
    const classicView = renderWithAppLayout(['/dashboard']);
    expect(screen.getByTestId('av-route')).toHaveTextContent('/dashboard');
    expect(screen.getByTestId('av-shell-mode')).toHaveTextContent('classic');
    expect(screen.getByTestId('av-summary')).toHaveTextContent('Dashboard');
    classicView.unmount();

    // Chill mode
    localStorage.setItem('shellMode', 'stage');
    const chillView = renderWithAppLayout(['/chill']);
    expect(screen.getByTestId('av-route')).toHaveTextContent('/chill');
    expect(screen.queryByTestId('ambient-rail')).not.toBeInTheDocument();
    chillView.unmount();
  });

  it('renders ThreadDoneToast with safe-area bottom positioning, z-[60], and 44px mobile touch targets', async () => {
    renderWithAppLayout(['/home']);

    await act(async () => {
      await markThreadDone({ id: 'chat-1', kind: 'agent', team_id: null });
    });

    const toast = await screen.findByTestId('thread-done-toast');
    expect(toast).toHaveClass('bottom-[calc(6rem+env(safe-area-inset-bottom,0px))]', 'z-[60]');
    expect(toast).not.toHaveClass('bottom-24', 'z-50');

    const undoBtn = screen.getByRole('button', { name: 'Undo' });
    expect(undoBtn).toHaveClass('h-11', 'min-w-11');

    const dismissBtn = screen.getByRole('button', { name: 'Dismiss' });
    expect(dismissBtn).toHaveClass('h-11', 'w-11');
  });

  it('does not overwrite localStorage cognitrix.activeView when mounted in popout=1 mode', () => {
    const existing = {
      route: '/projects/main-proj',
      shell_mode: 'stage',
      project_id: 'main-proj',
      _mirrored_at: Date.now(),
    };
    localStorage.setItem(ACTIVE_VIEW_STORAGE_KEY, JSON.stringify(existing));

    renderWithAppLayout(['/home?chat=c1&popout=1']);

    // Local consumer inside popout still receives live snapshot
    expect(screen.getByTestId('av-route')).toHaveTextContent('/home');
    // Main window's mirrored snapshot in localStorage is preserved untouched
    expect(readMirroredActiveView()).toMatchObject({
      route: '/projects/main-proj',
      project_id: 'main-proj',
    });
  });

  it('syncs same-tab Sidebar collapse and AmbientRail pin clicks into ActiveViewContext without toggle loops', async () => {
    // 1. Classic mode: clicking Collapse / Expand sidebar updates sidebar_open in the same tab
    localStorage.setItem('shellMode', 'classic');
    const classicView = renderWithAppLayout(['/dashboard']);
    expect(screen.getByTestId('av-sidebar-open')).toHaveTextContent('true');

    await userEvent.click(screen.getByRole('button', { name: /collapse/i }));
    await waitFor(() => {
      expect(screen.getByTestId('av-sidebar-open')).toHaveTextContent('false');
    });

    await userEvent.click(screen.getByRole('button', { name: /expand/i }));
    await waitFor(() => {
      expect(screen.getByTestId('av-sidebar-open')).toHaveTextContent('true');
    });
    classicView.unmount();

    // 2. Stage mode off /home: pinning/unpinning AmbientRail threads drawer updates sidebar_open in the same tab
    localStorage.setItem('shellMode', 'stage');
    renderWithAppLayout(['/dashboard']);
    expect(screen.getByTestId('av-sidebar-open')).toHaveTextContent('false');

    await userEvent.click(screen.getByRole('button', { name: /projects and chats/i }));
    await userEvent.click(screen.getByRole('button', { name: 'Pin drawer' }));
    await waitFor(() => {
      expect(screen.getByTestId('av-sidebar-open')).toHaveTextContent('true');
    });

    await userEvent.click(screen.getByRole('button', { name: 'Unpin drawer' }));
    await waitFor(() => {
      expect(screen.getByTestId('av-sidebar-open')).toHaveTextContent('false');
    });
  });
});
