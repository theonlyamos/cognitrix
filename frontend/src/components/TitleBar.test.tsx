import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import TitleBar from './TitleBar';
import { __resetDesktopUpdateStoreForTests } from '@/hooks/useDesktopUpdate';
import type { UpdateProgress, UpdateStatus } from '@/lib/desktop';

const MB = 1024 * 1024;

type EventHandler = (event: { payload: unknown }) => void;

const tauriInvoke = vi.hoisted(() => vi.fn());
const eventListeners = vi.hoisted(() => new Map<string, Set<EventHandler>>());
const tauriListen = vi.hoisted(() =>
  vi.fn(async (event: string, handler: EventHandler) => {
    let set = eventListeners.get(event);
    if (!set) {
      set = new Set();
      eventListeners.set(event, set);
    }
    set.add(handler);
    return () => {
      set?.delete(handler);
    };
  }),
);

vi.mock('@tauri-apps/api/core', () => ({
  invoke: tauriInvoke,
}));

vi.mock('@tauri-apps/api/event', () => ({
  listen: tauriListen,
}));

function enableDesktop() {
  (window as unknown as { __TAURI_INTERNALS__?: Record<string, unknown> }).__TAURI_INTERNALS__ = {};
}

function emitDesktopEvent(event: string, payload: unknown) {
  const handlers = eventListeners.get(event);
  if (!handlers) return;
  for (const handler of Array.from(handlers)) {
    handler({ payload });
  }
}

function makeStatus(overrides: Partial<UpdateStatus> = {}): UpdateStatus {
  return {
    enabled: true,
    current: '0.7.36',
    phase: 'idle',
    version: null,
    notes: null,
    downloaded: 0,
    total: null,
    error: null,
    ...overrides,
  };
}

function mockStatusResponse(status: UpdateStatus | null, extras: Record<string, unknown> = {}) {
  tauriInvoke.mockImplementation(async (command: string) => {
    if (command === 'update_status') return status;
    if (command in extras) {
      const value = extras[command];
      return typeof value === 'function' ? (value as () => unknown)() : value;
    }
    return null;
  });
}

describe('TitleBar', () => {
  beforeEach(() => {
    tauriInvoke.mockReset();
    tauriListen.mockClear();
    eventListeners.clear();
    sessionStorage.clear();
    __resetDesktopUpdateStoreForTests();
    delete (window as unknown as { __TAURI_INTERNALS__?: Record<string, unknown> }).__TAURI_INTERNALS__;
  });

  afterEach(() => {
    __resetDesktopUpdateStoreForTests();
    sessionStorage.clear();
    delete (window as unknown as { __TAURI_INTERNALS__?: Record<string, unknown> }).__TAURI_INTERNALS__;
  });

  it('renders nothing outside the desktop shell', () => {
    const { container } = render(<TitleBar />);
    expect(container.firstChild).toBeNull();
    expect(tauriInvoke).not.toHaveBeenCalled();
    expect(tauriListen).not.toHaveBeenCalled();
  });

  it('shows Cognitrix, current version, and optional popout button on the left', async () => {
    enableDesktop();
    mockStatusResponse(makeStatus({ current: '0.7.36', phase: 'idle' }));

    render(<TitleBar popout mainPath="/home?chat=c1" />);

    expect(screen.getByText('Cognitrix')).toBeInTheDocument();
    expect(await screen.findByText('v0.7.36')).toBeInTheDocument();

    const popoutBtn = screen.getByRole('button', { name: 'Open in main window' });
    await userEvent.click(popoutBtn);
    expect(tauriInvoke).toHaveBeenCalledWith('show_main_window', { path: '/home?chat=c1' });
  });

  it('falls back to desktop settings and active progress on older shells without update_status', async () => {
    enableDesktop();
    mockStatusResponse(null, {
      get_desktop_settings: {
        close_to_tray: true,
        notify_desktop: true,
        start_with_windows: false,
        working_folder: '/tmp',
        data_folder: '/tmp',
        quick_ask_shortcut: 'Alt+Space',
        version: '0.7.30',
      },
      update_progress: {
        phase: 'downloading',
        version: '0.7.31',
        downloaded: 25 * MB,
        total: 100 * MB,
      } satisfies UpdateProgress,
    });

    render(<TitleBar />);

    expect(await screen.findByText('v0.7.30')).toBeInTheDocument();
    expect(await screen.findByRole('button', { name: 'Downloading v0.7.31 · 25%' })).toBeInTheDocument();
  });

  it.each([
    ['idle', makeStatus({ phase: 'idle', enabled: true })],
    ['checking', makeStatus({ phase: 'checking', enabled: true })],
    ['disabled', makeStatus({ phase: 'ready', version: '0.7.37', enabled: false })],
  ])('hides the update pill when status is %s', async (_label, status) => {
    enableDesktop();
    mockStatusResponse(status);

    render(<TitleBar />);

    expect(await screen.findByText('v0.7.36')).toBeInTheDocument();
    // Only window controls (Minimize, Maximize, Close) should be rendered.
    const buttons = screen.getAllByRole('button');
    expect(buttons.map((b) => b.getAttribute('aria-label'))).toEqual(['Minimize', 'Maximize', 'Close']);
  });

  it('shows a downloading pill and opens a progress popover with background-download copy', async () => {
    enableDesktop();
    mockStatusResponse(
      makeStatus({
        phase: 'downloading',
        version: '0.7.37',
        downloaded: 12.4 * MB,
        total: 85 * MB,
      }),
    );

    render(
      <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <TitleBar />
      </MemoryRouter>,
    );

    const pill = await screen.findByRole('button', { name: 'Downloading v0.7.37 · 14%' });
    await userEvent.click(pill);

    const dialog = screen.getByRole('dialog');
    expect(within(dialog).getByText('Downloading Cognitrix v0.7.37')).toBeInTheDocument();
    const bar = within(dialog).getByRole('progressbar', { name: 'Update progress' });
    expect(bar).toHaveAttribute('aria-valuenow', '14');
    expect(within(dialog).getByText(/12\.4 MB of 85\.0 MB \(14%\)/)).toBeInTheDocument();
    expect(
      within(dialog).getByText('Downloading quietly in the background. Nothing restarts until you confirm.'),
    ).toBeInTheDocument();
    expect(within(dialog).getByRole('link', { name: 'Settings › Desktop app' })).toHaveAttribute(
      'href',
      '/settings/desktop',
    );
  });

  it('handles ready pill, confirmation popover, plain-text notes, Update & restart, Later deferral, dismissal, and new-version reset', async () => {
    enableDesktop();
    mockStatusResponse(
      makeStatus({
        current: '0.7.36',
        phase: 'ready',
        version: '0.7.37',
        notes: '<b>Faster startup</b>\n- Fixed tray icon',
      }),
    );

    render(
      <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <TitleBar />
      </MemoryRouter>,
    );

    // Prominent lime pill
    const readyPill = await screen.findByRole('button', { name: 'Update ready · v0.7.37' });
    expect(readyPill).toHaveClass('bg-accent', 'text-accent-foreground');

    // Click opens confirmation popover
    await userEvent.click(readyPill);
    const dialog = screen.getByRole('dialog');
    expect(within(dialog).getByText('Cognitrix v0.7.37 is ready')).toBeInTheDocument();
    expect(within(dialog).getByText('Downloaded & verified · currently v0.7.36')).toBeInTheDocument();
    // Plain text notes (HTML tags rendered literally, never injected)
    expect(within(dialog).getByText(/<b>Faster startup<\/b>/)).toBeInTheDocument();
    expect(dialog.querySelector('b')).toBeNull();
    expect(
      within(dialog).getByText('Installing restarts Cognitrix and the local engine. Open chats stay saved.'),
    ).toBeInTheDocument();
    expect(within(dialog).getByRole('link', { name: 'Settings › Desktop app' })).toHaveAttribute(
      'href',
      '/settings/desktop',
    );

    // Escape closes popover
    await userEvent.keyboard('{Escape}');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

    // Re-open and close via outside click
    await userEvent.click(readyPill);
    expect(screen.getByRole('dialog')).toBeInTheDocument();
    await userEvent.click(document.body);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

    // Re-open and click Later -> defers & closes, pill becomes muted
    await userEvent.click(readyPill);
    await userEvent.click(screen.getByRole('button', { name: 'Later' }));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(sessionStorage.getItem('cognitrix.update.deferredVersion')).toBe('0.7.37');

    const deferredPill = screen.getByRole('button', { name: 'v0.7.37 ready' });
    expect(deferredPill).toHaveClass('bg-panel-2', 'text-fg-dim');
    expect(deferredPill).not.toHaveClass('bg-accent');

    // Clicking muted pill re-opens confirmation popover
    await userEvent.click(deferredPill);
    expect(screen.getByRole('dialog')).toBeInTheDocument();

    // Arriving new version clears deferral and restores prominent lime pill
    act(() => {
      emitDesktopEvent(
        'update-status',
        makeStatus({
          current: '0.7.36',
          phase: 'ready',
          version: '0.7.38',
          notes: 'New hotfix release',
        }),
      );
    });

    expect(sessionStorage.getItem('cognitrix.update.deferredVersion')).toBeNull();
    const newReadyPill = await screen.findByRole('button', { name: 'Update ready · v0.7.38' });
    expect(newReadyPill).toHaveClass('bg-accent', 'text-accent-foreground');

    // Clicking Update & restart invokes install_update
    await userEvent.click(screen.getByRole('button', { name: 'Update & restart' }));
    await waitFor(() => expect(tauriInvoke).toHaveBeenCalledWith('install_update', undefined));
  });

  it('shows installing indicator and disables actions while installing', async () => {
    enableDesktop();
    mockStatusResponse(
      makeStatus({
        current: '0.7.36',
        phase: 'installing',
        version: '0.7.37',
        downloaded: 85 * MB,
        total: 85 * MB,
      }),
    );

    render(<TitleBar />);

    const pill = await screen.findByRole('button', { name: 'Installing v0.7.37…' });
    await userEvent.click(pill);

    const dialog = screen.getByRole('dialog');
    expect(within(dialog).getByText('Installing Cognitrix v0.7.37…')).toBeInTheDocument();
    expect(within(dialog).getByRole('progressbar', { name: 'Update progress' })).toHaveAttribute(
      'aria-valuenow',
      '100',
    );
    expect(within(dialog).getByRole('button', { name: 'Update & restart' })).toBeDisabled();
    expect(within(dialog).getByRole('button', { name: 'Later' })).toBeDisabled();
  });

  it('shows error pill, alert message, Retry update, Releases link, and Dismiss', async () => {
    enableDesktop();
    mockStatusResponse(
      makeStatus({
        current: '0.7.36',
        phase: 'error',
        version: '0.7.37',
        error: 'Signature check failed',
      }),
    );

    render(<TitleBar />);

    const errPill = await screen.findByRole('button', { name: 'Update failed' });
    expect(errPill).toHaveClass('text-danger-ink');

    await userEvent.click(errPill);
    const dialog = screen.getByRole('dialog');
    expect(within(dialog).getByRole('alert')).toHaveTextContent('Signature check failed');

    // Open releases link
    await userEvent.click(within(dialog).getByRole('button', { name: 'Open releases' }));
    expect(tauriInvoke).toHaveBeenCalledWith('open_external', {
      url: 'https://github.com/theonlyamos/cognitrix/releases/latest',
    });

    // Retry update invokes install_update
    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'install_update') throw new Error('Network offline');
      return null;
    });
    await userEvent.click(within(dialog).getByRole('button', { name: 'Retry update' }));
    await waitFor(() => expect(tauriInvoke).toHaveBeenCalledWith('install_update', undefined));
    expect(await within(screen.getByRole('dialog')).findByRole('alert')).toHaveTextContent('Network offline');

    // Dismiss closes popover and hides the error pill
    await userEvent.click(screen.getByRole('button', { name: 'Dismiss' }));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Update failed' })).not.toBeInTheDocument();
  });

  it('omits the Settings link when rendered outside a Router and responds to update-progress events', async () => {
    enableDesktop();
    mockStatusResponse(makeStatus({ current: '0.7.36', phase: 'idle' }));

    render(<TitleBar />);
    expect(await screen.findByText('v0.7.36')).toBeInTheDocument();

    act(() => {
      emitDesktopEvent('update-progress', {
        phase: 'downloading',
        version: '0.7.37',
        downloaded: 50 * MB,
        total: 100 * MB,
      } satisfies UpdateProgress);
    });

    const pill = await screen.findByRole('button', { name: 'Downloading v0.7.37 · 50%' });
    await userEvent.click(pill);
    const dialog = screen.getByRole('dialog');
    expect(within(dialog).queryByRole('link', { name: 'Settings › Desktop app' })).not.toBeInTheDocument();
  });

  it('syncs back to live downloading status if install_update fails because a newer download started', async () => {
    enableDesktop();
    mockStatusResponse(
      makeStatus({
        current: '0.7.36',
        phase: 'ready',
        version: '0.7.37',
      }),
    );

    render(<TitleBar />);

    const readyPill = await screen.findByRole('button', { name: 'Update ready · v0.7.37' });
    await userEvent.click(readyPill);

    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'install_update') throw new Error('The update is currently downloading.');
      if (command === 'update_status') {
        return makeStatus({
          current: '0.7.36',
          phase: 'downloading',
          version: '0.7.38',
          downloaded: 10 * MB,
          total: 100 * MB,
        });
      }
      return null;
    });

    await userEvent.click(screen.getByRole('button', { name: 'Update & restart' }));
    expect(await screen.findByRole('button', { name: 'Downloading v0.7.38 · 10%' })).toBeInTheDocument();
  });
});
