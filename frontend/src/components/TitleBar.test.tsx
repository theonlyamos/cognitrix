import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import TitleBar from './TitleBar';
import { __resetDesktopUpdateStoreForTests } from '@/hooks/useDesktopUpdate';
import { RELEASES_URL, type UpdateProgress, type UpdateStatus } from '@/lib/desktop';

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
    ['ready with null version', makeStatus({ phase: 'ready', version: null, enabled: true })],
    ['ready with whitespace version', makeStatus({ phase: 'ready', version: '   ', enabled: true })],
  ])('hides the update pill when status is %s', async (_label, status) => {
    enableDesktop();
    mockStatusResponse(status);

    render(<TitleBar />);

    expect(await screen.findByText('v0.7.36')).toBeInTheDocument();
    const buttons = screen.getAllByRole('button');
    expect(buttons.map((b) => b.getAttribute('aria-label'))).toEqual(['Minimize', 'Maximize', 'Close']);
  });

  it('shows a downloading pill (determinate & indeterminate) and portals the popover into document.body', async () => {
    enableDesktop();
    mockStatusResponse(
      makeStatus({
        phase: 'downloading',
        version: '0.7.37',
        downloaded: 12.4 * MB,
        total: 85 * MB,
      }),
    );

    const { container } = render(
      <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <TitleBar />
      </MemoryRouter>,
    );

    const pill = await screen.findByRole('button', { name: 'Downloading v0.7.37 · 14%' });
    expect(pill).toHaveAttribute('aria-expanded', 'false');
    expect(pill).not.toHaveAttribute('aria-controls');

    await userEvent.click(pill);

    const dialog = screen.getByRole('dialog');
    // Portaled outside <header> directly into document.body (H3).
    expect(container.querySelector('header')?.contains(dialog)).toBe(false);
    expect(dialog.parentElement).toBe(document.body);
    expect(pill).toHaveAttribute('aria-expanded', 'true');
    expect(pill).toHaveAttribute('aria-controls', dialog.id);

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

    // Indeterminate download (total: null) omits aria-valuenow and uses generic downloading pill label.
    act(() => {
      emitDesktopEvent(
        'update-status',
        makeStatus({
          phase: 'downloading',
          version: '0.7.37',
          downloaded: 4 * MB,
          total: null,
        }),
      );
    });

    expect(await screen.findByRole('button', { name: 'Downloading update…' })).toBeInTheDocument();
    const indeterminateBar = within(screen.getByRole('dialog')).getByRole('progressbar', { name: 'Update progress' });
    expect(indeterminateBar).not.toHaveAttribute('aria-valuenow');
    expect(within(screen.getByRole('dialog')).getByText(/4\.0 MB so far/)).toBeInTheDocument();
  });

  it('handles ready pill, metaNoCurrent, focus management (open, Escape, Later, blur), deferral, auto-close, and install', async () => {
    enableDesktop();
    mockStatusResponse(
      makeStatus({
        current: '',
        phase: 'ready',
        version: '0.7.37',
        notes: '<b>Faster startup</b>\n- Fixed tray icon',
      }),
    );

    render(
      <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <TitleBar />
        <button type="button">Outside target</button>
      </MemoryRouter>,
    );

    const readyPill = await screen.findByRole('button', { name: 'Update ready · v0.7.37' });

    // Click opens confirmation popover and moves focus into the dialog (M5).
    await userEvent.click(readyPill);
    const dialog = screen.getByRole('dialog');
    expect(dialog).toHaveFocus();
    expect(within(dialog).getByText('Cognitrix v0.7.37 is ready')).toBeInTheDocument();
    expect(within(dialog).getByText('Downloaded & verified')).toBeInTheDocument();
    expect(within(dialog).getByText(/<b>Faster startup<\/b>/)).toBeInTheDocument();
    expect(dialog.querySelector('b')).toBeNull();
    expect(
      within(dialog).getByText('Installing restarts Cognitrix and the local engine. Open chats stay saved.'),
    ).toBeInTheDocument();
    expect(within(dialog).getByRole('link', { name: 'Settings › Desktop app' })).toHaveAttribute(
      'href',
      '/settings/desktop',
    );

    // Escape closes popover and restores focus to trigger.
    await userEvent.keyboard('{Escape}');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(readyPill).toHaveFocus();

    // Re-open and close via outside click.
    await userEvent.click(readyPill);
    expect(screen.getByRole('dialog')).toBeInTheDocument();
    await userEvent.click(document.body);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

    // Re-open and close via blur to an outside focusable element.
    await userEvent.click(readyPill);
    const openDialog = screen.getByRole('dialog');
    const outsideBtn = screen.getByRole('button', { name: 'Outside target' });
    fireEvent.blur(openDialog, { relatedTarget: outsideBtn });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

    // Re-open and click Later -> defers, closes, restores focus to trigger, pill switches to muted label.
    await userEvent.click(readyPill);
    await userEvent.click(screen.getByRole('button', { name: 'Later' }));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(sessionStorage.getItem('cognitrix.update.deferredVersion')).toBe('0.7.37');

    const deferredPill = screen.getByRole('button', { name: 'v0.7.37 ready' });
    expect(deferredPill).toHaveFocus();

    // Clicking deferred pill re-opens confirmation popover; transitioning to idle auto-closes it.
    await userEvent.click(deferredPill);
    expect(screen.getByRole('dialog')).toBeInTheDocument();

    act(() => {
      emitDesktopEvent('update-status', makeStatus({ current: '0.7.36', phase: 'idle', version: null }));
    });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

    // Arriving new version clears deferral, shows meta with current version, and installs on click.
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
    await userEvent.click(newReadyPill);
    expect(within(screen.getByRole('dialog')).getByText('Downloaded & verified · currently v0.7.36')).toBeInTheDocument();

    await userEvent.click(screen.getByRole('button', { name: 'Update & restart' }));
    await waitFor(() => expect(tauriInvoke).toHaveBeenCalledWith('install_update', undefined));
  });

  it('opens Settings in the main window from popout mode instead of navigating in-place (M4)', async () => {
    enableDesktop();
    mockStatusResponse(makeStatus({ current: '0.7.36', phase: 'ready', version: '0.7.37' }));

    render(
      <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <TitleBar popout mainPath="/home?chat=c1" />
      </MemoryRouter>,
    );

    const pill = await screen.findByRole('button', { name: 'Update ready · v0.7.37' });
    await userEvent.click(pill);

    const dialog = screen.getByRole('dialog');
    expect(within(dialog).queryByRole('link', { name: 'Settings › Desktop app' })).not.toBeInTheDocument();

    const settingsBtn = within(dialog).getByRole('button', { name: 'Settings › Desktop app' });
    await userEvent.click(settingsBtn);

    expect(tauriInvoke).toHaveBeenCalledWith('show_main_window', { path: '/settings/desktop' });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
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

  it('shows error pill, alert message, Retry update, Releases link, and Dismiss calling dismiss_update_error', async () => {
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
    await userEvent.click(errPill);
    const dialog = screen.getByRole('dialog');
    expect(within(dialog).getByRole('alert')).toHaveTextContent('Signature check failed');

    await userEvent.click(within(dialog).getByRole('button', { name: 'Open releases' }));
    expect(tauriInvoke).toHaveBeenCalledWith('open_external', { url: RELEASES_URL });

    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'install_update') throw new Error('Network offline');
      if (command === 'dismiss_update_error') {
        return makeStatus({ current: '0.7.36', phase: 'idle', version: null, error: null });
      }
      return null;
    });
    await userEvent.click(within(dialog).getByRole('button', { name: 'Retry update' }));
    await waitFor(() => expect(tauriInvoke).toHaveBeenCalledWith('install_update', undefined));
    expect(await within(screen.getByRole('dialog')).findByRole('alert')).toHaveTextContent('Network offline');

    await userEvent.click(screen.getByRole('button', { name: 'Dismiss' }));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Update failed' })).not.toBeInTheDocument();
    await waitFor(() => expect(tauriInvoke).toHaveBeenCalledWith('dismiss_update_error', undefined));
  });

  it('announces transitions to ready and error in a polite live region when closed (L9)', async () => {
    enableDesktop();
    mockStatusResponse(makeStatus({ current: '0.7.36', phase: 'idle' }));

    const { container } = render(<TitleBar />);
    expect(await screen.findByText('v0.7.36')).toBeInTheDocument();

    const live = container.querySelector('[aria-live="polite"]');
    expect(live).not.toBeNull();
    expect(live).toHaveTextContent('');

    act(() => {
      emitDesktopEvent('update-status', makeStatus({ current: '0.7.36', phase: 'ready', version: '0.7.37' }));
    });
    await waitFor(() => expect(live).toHaveTextContent('Cognitrix v0.7.37 is ready'));

    act(() => {
      emitDesktopEvent('update-status', makeStatus({ current: '0.7.36', phase: 'error', version: '0.7.37', error: 'Oops' }));
    });
    await waitFor(() => expect(live).toHaveTextContent('Update failed'));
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

  it('clamps popover left and width within narrow viewports and keeps max-width guard', async () => {
    enableDesktop();
    mockStatusResponse(makeStatus({ current: '0.7.36', phase: 'ready', version: '0.7.37' }));

    const originalInnerWidth = window.innerWidth;
    const setViewportWidth = (w: number) => {
      Object.defineProperty(window, 'innerWidth', { configurable: true, writable: true, value: w });
    };
    const makeRect = (right: number, bottom = 30): DOMRect =>
      ({
        x: right - 120,
        y: bottom - 22,
        left: right - 120,
        top: bottom - 22,
        right,
        bottom,
        width: 120,
        height: 22,
        toJSON: () => ({}),
      }) as DOMRect;

    try {
      setViewportWidth(360);
      render(<TitleBar />);

      const pill = await screen.findByRole('button', { name: 'Update ready · v0.7.37' });
      let currentRect = makeRect(356);
      vi.spyOn(pill, 'getBoundingClientRect').mockImplementation(() => currentRect);

      await userEvent.click(pill);
      const dialog = screen.getByRole('dialog');
      expect(dialog.className).toContain('max-w-[calc(100vw-24px)]');
      expect(parseFloat(dialog.style.left)).toBe(16);
      expect(parseFloat(dialog.style.width)).toBe(332);
      expect(parseFloat(dialog.style.left) + parseFloat(dialog.style.width)).toBeLessThanOrEqual(360 - 12);

      // Ultra-narrow viewport shrinks width below POPOVER_WIDTH and clamps left to VIEWPORT_MARGIN.
      setViewportWidth(300);
      currentRect = makeRect(120);
      act(() => {
        fireEvent(window, new Event('resize'));
      });
      expect(parseFloat(dialog.style.left)).toBe(12);
      expect(parseFloat(dialog.style.width)).toBe(276);
      expect(parseFloat(dialog.style.left) + parseFloat(dialog.style.width)).toBeLessThanOrEqual(300 - 12);

      // Medium-narrow 520px viewport with trigger flush right stays inside right margin.
      setViewportWidth(520);
      currentRect = makeRect(515);
      act(() => {
        fireEvent(window, new Event('resize'));
      });
      expect(parseFloat(dialog.style.left)).toBe(176);
      expect(parseFloat(dialog.style.width)).toBe(332);
      expect(parseFloat(dialog.style.left) + parseFloat(dialog.style.width)).toBeLessThanOrEqual(520 - 12);
    } finally {
      setViewportWidth(originalInnerWidth);
    }
  });

  it('renders generic installing copy cleanly when installing with version: null', async () => {
    enableDesktop();
    mockStatusResponse(
      makeStatus({
        current: '0.7.36',
        phase: 'installing',
        version: null,
        downloaded: 0,
        total: null,
      }),
    );

    render(<TitleBar />);

    const pill = await screen.findByRole('button', { name: 'Installing update…' });
    await userEvent.click(pill);

    const dialog = screen.getByRole('dialog');
    expect(within(dialog).getByRole('heading', { name: 'Installing update…' })).toBeInTheDocument();
    const bar = within(dialog).getByRole('progressbar', { name: 'Update progress' });
    expect(bar).toHaveAttribute('aria-valuenow', '100');
    expect(bar).toHaveAttribute('aria-valuetext', 'Installing update…');
    expect(within(dialog).queryByText(/Installing Cognitrix v\s*…/)).not.toBeInTheDocument();
    expect(within(dialog).queryByText(/Installing version \./)).not.toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Update & restart' })).toBeDisabled();
    expect(within(dialog).getByRole('button', { name: 'Later' })).toBeDisabled();
  });
});
