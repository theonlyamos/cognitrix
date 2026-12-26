import { StrictMode } from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ChangeNotice, ChangeNoticeGroup } from '@/components/ChangeNotice';
import { ChatMessageRow } from '@/components/ChatMessageRow';
import type { ChatMessage } from '@/context/SessionContext';
import { parseChatEntries, toChatMessages } from '@/lib/transcript';
import {
  isSafeInternalRoute,
  parseNoticesFromOutcome,
  parseWidgetsFromOutcome,
  subscribeLocalUiActions,
  subscribeUiSync,
  UI_SYNC_CHANNEL,
  type ChangeNoticePayload,
} from '@/lib/uiActions';

const apiPost = vi.hoisted(() => vi.fn());
const themeRefresh = vi.hoisted(() => vi.fn().mockResolvedValue(undefined));
const themeRestore = vi.hoisted(() => vi.fn().mockResolvedValue(undefined));

vi.mock('@/lib/api', () => ({
  api: {
    post: apiPost,
    get: vi.fn(),
  },
  errorMessage: (_err: unknown, fallback = 'Error') => fallback,
}));

vi.mock('@/context/ThemeContext', () => ({
  useOptionalTheme: () => ({
    refresh: themeRefresh,
    restore: themeRestore,
  }),
  useTheme: () => ({
    refresh: themeRefresh,
    restore: themeRestore,
  }),
}));

class FakeBroadcastChannel {
  static instances: FakeBroadcastChannel[] = [];
  readonly name: string;
  private listeners = new Set<(event: MessageEvent) => void>();
  closed = false;

  constructor(name: string) {
    this.name = name;
    FakeBroadcastChannel.instances.push(this);
  }

  postMessage(data: unknown) {
    for (const peer of FakeBroadcastChannel.instances) {
      if (peer === this || peer.closed || peer.name !== this.name) continue;
      const event = { data } as MessageEvent;
      for (const listener of peer.listeners) listener(event);
    }
  }

  addEventListener(type: string, listener: (event: MessageEvent) => void) {
    if (type === 'message') this.listeners.add(listener);
  }

  removeEventListener(type: string, listener: (event: MessageEvent) => void) {
    if (type === 'message') this.listeners.delete(listener);
  }

  close() {
    this.closed = true;
    this.listeners.clear();
  }
}

function makeHttpError(status: number, data?: unknown) {
  return {
    isAxiosError: true,
    response: { status, data },
  };
}

function renderWithRouter(ui: React.ReactElement) {
  return render(
    <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
      {ui}
    </MemoryRouter>,
  );
}

describe('ChangeNotice', () => {
  const originalBroadcastChannel = globalThis.BroadcastChannel;

  beforeEach(() => {
    apiPost.mockReset();
    themeRefresh.mockClear();
    themeRestore.mockClear();
    FakeBroadcastChannel.instances = [];
    vi.stubGlobal('BroadcastChannel', FakeBroadcastChannel);
  });

  afterEach(() => {
    vi.useRealTimers();
    if (originalBroadcastChannel) {
      vi.stubGlobal('BroadcastChannel', originalBroadcastChannel);
    } else {
      vi.unstubAllGlobals();
    }
  });

  it('undoes a single notice, refreshes theme when requested, and broadcasts cross-tab sync', async () => {
    const user = userEvent.setup();
    const received: unknown[] = [];
    const peer = new FakeBroadcastChannel(UI_SYNC_CHANNEL);
    peer.addEventListener('message', (e) => received.push(e.data));

    let resolveUndo!: (val: unknown) => void;
    apiPost.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveUndo = resolve;
        }),
    );

    const notice: ChangeNoticePayload = {
      undo_id: 'undo-theme-1',
      category: 'theme',
      label: 'Theme changed to Nord',
      detail: 'dark: nord',
      stage_link: { label: 'Appearance', route: '/settings/appearance' },
    };

    renderWithRouter(<ChangeNotice notice={notice} />);

    const statusRegion = screen.getByRole('status');
    expect(statusRegion).toHaveAttribute('aria-live', 'polite');
    expect(screen.getByText('◐')).toBeInTheDocument();
    expect(screen.getByText('Theme changed to Nord')).toBeInTheDocument();
    expect(screen.getByText('dark: nord')).toBeInTheDocument();

    const undoButton = screen.getByRole('button', { name: 'Undo' });
    expect(undoButton).toHaveClass('min-h-[44px]', 'sm:min-h-0');
    expect(screen.getByRole('link', { name: 'Appearance' })).toHaveAttribute(
      'href',
      '/settings/appearance',
    );

    await user.click(undoButton);
    const busyButton = screen.getByRole('button', { name: 'Undoing…' });
    expect(busyButton).toBeDisabled();
    expect(busyButton).toHaveAttribute('aria-busy', 'true');

    resolveUndo({
      data: {
        status: 'undone',
        undone: true,
        already_undone: false,
        undo_id: 'undo-theme-1',
        refresh_stores: ['theme'],
      },
    });

    await waitFor(() => expect(screen.getByText('Undone')).toBeInTheDocument());
    expect(screen.queryByText('Undid:')).not.toBeInTheDocument();
    expect(screen.getByText('Theme changed to Nord')).toHaveClass('line-through', 'text-fg-dim');
    expect(screen.getByRole('link', { name: 'Appearance' })).toBeInTheDocument();

    expect(apiPost).toHaveBeenCalledWith('/app-control/undo/undo-theme-1', {});
    expect(themeRefresh).toHaveBeenCalledTimes(1);
    expect(received).toEqual([
      { type: 'undo_settled', undo_id: 'undo-theme-1', state: 'undone' },
      { type: 'refresh_store', stores: ['theme'] },
    ]);
    peer.close();
  });

  it('invokes onOpenStage when stage_link provides stage target', async () => {
    const user = userEvent.setup();
    const onOpenStage = vi.fn();
    const link = { label: 'Open in Stage', stage: { kind: 'settings', section: 'assistant' } };

    renderWithRouter(
      <ChangeNotice
        notice={{
          undo_id: 'undo-stage-1',
          category: 'setting',
          label: 'Quiet hours updated',
          stage_link: link,
        }}
        onOpenStage={onOpenStage}
      />,
    );

    expect(screen.getByText('⚙')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Open in Stage' }));
    expect(onOpenStage).toHaveBeenCalledWith({ kind: 'settings', section: 'assistant' }, link);
  });

  it('handles 409 stale_undo and forces revert when Revert anyway is clicked', async () => {
    const user = userEvent.setup();
    apiPost
      .mockRejectedValueOnce(
        makeHttpError(409, {
          detail: {
            code: 'stale_undo',
            message: 'Changed since then — Quiet hours is now 22:00–06:00 UTC.',
            stage_link: { label: 'Review in Stage', route: '/settings/assistant' },
          },
        }),
      )
      .mockResolvedValueOnce({
        data: {
          status: 'undone',
          undone: true,
          undo_id: 'undo-stale-1',
        },
      });

    renderWithRouter(
      <ChangeNotice
        notice={{
          undo_id: 'undo-stale-1',
          category: 'setting',
          label: 'Quiet hours set to 23:00–07:00 UTC',
        }}
      />,
    );

    await user.click(screen.getByRole('button', { name: 'Undo' }));

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('▲');
    expect(alert).toHaveTextContent('Changed since then — Quiet hours is now 22:00–06:00 UTC.');
    expect(screen.getByRole('link', { name: 'Review in Stage' })).toHaveAttribute(
      'href',
      '/settings/assistant',
    );

    await user.click(screen.getByRole('button', { name: 'Revert anyway' }));

    await waitFor(() => expect(screen.getByText('Undone')).toBeInTheDocument());
    expect(apiPost).toHaveBeenNthCalledWith(1, '/app-control/undo/undo-stale-1', {});
    expect(apiPost).toHaveBeenNthCalledWith(2, '/app-control/undo/undo-stale-1', { force: true });
  });

  it('marks expired on 410 response and broadcasts undo_settled expired', async () => {
    const user = userEvent.setup();
    const received: unknown[] = [];
    const peer = new FakeBroadcastChannel(UI_SYNC_CHANNEL);
    peer.addEventListener('message', (e) => received.push(e.data));

    apiPost.mockRejectedValueOnce(makeHttpError(410, { detail: { code: 'expired' } }));

    renderWithRouter(
      <ChangeNotice
        notice={{
          undo_id: 'undo-410',
          category: 'memory',
          label: 'Memory preference saved',
        }}
      />,
    );

    expect(screen.getByText('◆')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Undo' }));

    expect(await screen.findByText('Undo expired')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Undo' })).not.toBeInTheDocument();
    expect(received).toEqual([{ type: 'undo_settled', undo_id: 'undo-410', state: 'expired' }]);
    peer.close();
  });

  it('ignores unsafe stage_link routes directly in StageLinkControl and isSafeInternalRoute', () => {
    expect(isSafeInternalRoute('/settings/appearance')).toBe(true);
    expect(isSafeInternalRoute('/settings/assistant?tab=1')).toBe(true);
    expect(isSafeInternalRoute('https://evil.com')).toBe(false);
    expect(isSafeInternalRoute('//evil.com')).toBe(false);
    expect(isSafeInternalRoute('/a/../b')).toBe(false);
    expect(isSafeInternalRoute('/a/%2e%2e/b')).toBe(false);

    for (const unsafeRoute of ['https://evil.com', '//evil.com', '/a/../b']) {
      const { unmount } = renderWithRouter(
        <ChangeNotice
          notice={{
            undo_id: `undo-unsafe-${unsafeRoute}`,
            category: 'setting',
            label: 'Unsafe link check',
            stage_link: { label: 'Bad Link', route: unsafeRoute },
          }}
        />,
      );
      expect(screen.queryByRole('link', { name: 'Bad Link' })).not.toBeInTheDocument();
      unmount();
    }
  });

  it('resets local view state when notice.undo_id changes', async () => {
    const user = userEvent.setup();
    apiPost.mockRejectedValueOnce(makeHttpError(500, { detail: 'Boom' }));

    const { rerender } = renderWithRouter(
      <ChangeNotice
        notice={{
          undo_id: 'undo-a',
          category: 'setting',
          label: 'First setting',
        }}
      />,
    );

    await user.click(screen.getByRole('button', { name: 'Undo' }));
    expect(await screen.findByRole('alert')).toBeInTheDocument();

    rerender(
      <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <ChangeNotice
          notice={{
            undo_id: 'undo-b',
            category: 'setting',
            label: 'Second setting',
          }}
        />
      </MemoryRouter>,
    );

    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Undo' })).toBeInTheDocument();
  });

  it('expires client-side when expires_at is already past or elapses on timer', () => {
    vi.useFakeTimers();
    const now = new Date('2026-12-25T12:00:00.000Z');
    vi.setSystemTime(now);

    const { unmount } = renderWithRouter(
      <ChangeNotice
        notice={{
          undo_id: 'undo-past',
          category: 'thread',
          label: 'Thread pinned',
          expires_at: '2026-12-25T11:59:59.000Z',
        }}
      />,
    );

    expect(screen.getByText('≡')).toBeInTheDocument();
    expect(screen.getByText('Undo expired')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Undo' })).not.toBeInTheDocument();
    unmount();

    renderWithRouter(
      <ChangeNotice
        notice={{
          undo_id: 'undo-soon',
          category: 'ui',
          label: 'Language changed',
          expires_at: '2026-12-25T12:00:05.000Z',
        }}
      />,
    );

    expect(screen.getByText('✦')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Undo' })).toBeInTheDocument();

    act(() => {
      vi.advanceTimersByTime(5_000);
    });

    expect(screen.getByText('Undo expired')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Undo' })).not.toBeInTheDocument();
  });

  it('shows forbidden alert on 403', async () => {
    const user = userEvent.setup();
    apiPost.mockRejectedValueOnce(makeHttpError(403, { detail: 'Admin required' }));

    renderWithRouter(
      <ChangeNotice
        notice={{
          undo_id: 'undo-403',
          category: 'setting',
          label: 'Updated speed setting',
        }}
      />,
    );

    await user.click(screen.getByRole('button', { name: 'Undo' }));

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Admin access is required to undo this change.');
    expect(alert).toHaveClass('text-danger-ink');
  });

  it('shows retryable error alert on 500 and succeeds on Retry', async () => {
    const user = userEvent.setup();
    apiPost
      .mockRejectedValueOnce(makeHttpError(500, { detail: 'Internal error' }))
      .mockResolvedValueOnce({
        data: { status: 'undone', undone: true, undo_id: 'undo-500' },
      });

    renderWithRouter(
      <ChangeNotice
        notice={{
          undo_id: 'undo-500',
          category: 'setting',
          label: 'Notifications updated',
        }}
      />,
    );

    await user.click(screen.getByRole('button', { name: 'Undo' }));

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Could not undo right now. Your setting was not changed.');
    expect(alert).toHaveClass('text-danger-ink');

    await user.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(screen.getByText('Undone')).toBeInTheDocument());
    expect(apiPost).toHaveBeenCalledTimes(2);
  });

  it('marks matching undo_id as undone when another tab broadcasts undo_settled', async () => {
    renderWithRouter(
      <ChangeNotice
        notice={{
          undo_id: 'undo-cross-tab',
          category: 'setting',
          label: 'Swarm cap updated',
        }}
      />,
    );

    expect(screen.getByRole('button', { name: 'Undo' })).toBeInTheDocument();

    const otherTab = new FakeBroadcastChannel(UI_SYNC_CHANNEL);
    act(() => {
      otherTab.postMessage({
        type: 'undo_settled',
        undo_id: 'undo-cross-tab',
        state: 'undone',
      });
    });

    await waitFor(() => expect(screen.getByText('Undone')).toBeInTheDocument());
    expect(screen.queryByRole('button', { name: 'Undo' })).not.toBeInTheDocument();
    otherTab.close();
  });
});

describe('ChangeNoticeGroup', () => {
  beforeEach(() => {
    apiPost.mockReset();
    themeRefresh.mockClear();
    FakeBroadcastChannel.instances = [];
    vi.stubGlobal('BroadcastChannel', FakeBroadcastChannel);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('hydrates batch statuses on mount and runs Undo all in strict LIFO order', async () => {
    const user = userEvent.setup();
    const callOrder: string[] = [];

    apiPost.mockImplementation(async (url: string) => {
      if (url === '/app-control/undo/status') {
        return {
          data: {
            states: {
              'u-1': 'applied',
              'u-2': 'applied',
              'u-3': 'applied',
            },
          },
        };
      }
      callOrder.push(url);
      return {
        data: {
          status: 'undone',
          undone: true,
          undo_id: url.split('/').pop(),
          refresh_stores: url.endsWith('u-1') ? ['theme'] : [],
        },
      };
    });

    const notices: ChangeNoticePayload[] = [
      { undo_id: 'u-1', category: 'theme', label: 'First change' },
      { undo_id: 'u-2', category: 'setting', label: 'Second change' },
      { undo_id: 'u-3', category: 'thread', label: 'Third change' },
    ];

    renderWithRouter(<ChangeNoticeGroup notices={notices} />);

    await waitFor(() =>
      expect(apiPost).toHaveBeenCalledWith('/app-control/undo/status', {
        undo_ids: ['u-1', 'u-2', 'u-3'],
      }),
    );

    const toggle = screen.getByRole('button', { name: /3 changes applied/i });
    expect(toggle).toHaveAttribute('aria-expanded', 'false');

    await user.click(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByText('First change')).toBeInTheDocument();
    expect(screen.getByText('Second change')).toBeInTheDocument();
    expect(screen.getByText('Third change')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Undo all' }));

    await waitFor(() => expect(screen.getByText('3 changes undone')).toBeInTheDocument());
    expect(callOrder).toEqual([
      '/app-control/undo/u-3',
      '/app-control/undo/u-2',
      '/app-control/undo/u-1',
    ]);
    expect(themeRefresh).toHaveBeenCalledTimes(1);
  });

  it('stops LIFO Undo all cleanly on 409 conflict and expands the conflicted notice', async () => {
    const callOrder: string[] = [];

    apiPost.mockImplementation(async (url: string) => {
      if (url === '/app-control/undo/status') {
        return { data: { states: { 'u-1': 'applied', 'u-2': 'applied', 'u-3': 'applied' } } };
      }
      callOrder.push(url);
      if (url.endsWith('u-2')) {
        throw makeHttpError(409, {
          code: 'stale_undo',
          detail: 'Second change was edited manually.',
        });
      }
      return { data: { status: 'undone', undone: true, undo_id: url.split('/').pop() } };
    });

    renderWithRouter(
      <ChangeNoticeGroup
        notices={[
          { undo_id: 'u-1', category: 'setting', label: 'First' },
          { undo_id: 'u-2', category: 'setting', label: 'Second' },
          { undo_id: 'u-3', category: 'setting', label: 'Third' },
        ]}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Undo all' }));

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Second change was edited manually.');
    expect(screen.getByRole('button', { name: 'Revert anyway' })).toBeInTheDocument();
    // u-3 succeeded, u-2 failed with 409, u-1 was NOT called.
    expect(callOrder).toEqual(['/app-control/undo/u-3', '/app-control/undo/u-2']);
  });

  it('does not nest ARIA live regions inside expanded ChangeNoticeGroup', async () => {
    const user = userEvent.setup();
    apiPost.mockResolvedValue({ data: { states: {} } });

    renderWithRouter(
      <ChangeNoticeGroup
        notices={[
          { undo_id: 'u-live-1', category: 'setting', label: 'First' },
          { undo_id: 'u-live-2', category: 'setting', label: 'Second' },
        ]}
      />,
    );

    await user.click(screen.getByRole('button', { name: /2 changes applied/i }));
    expect(screen.getAllByRole('status')).toHaveLength(1);
  });

  it('does not let delayed fetchUndoStatuses hydration downgrade a locally undone item back to applied', async () => {
    const user = userEvent.setup();
    let resolveStatus!: (val: unknown) => void;

    apiPost.mockImplementation((url: string) => {
      if (url === '/app-control/undo/status') {
        return new Promise((resolve) => {
          resolveStatus = resolve;
        });
      }
      return Promise.resolve({
        data: { status: 'undone', undone: true, undo_id: url.split('/').pop() },
      });
    });

    renderWithRouter(
      <ChangeNoticeGroup
        notices={[
          { undo_id: 'u-race-1', category: 'setting', label: 'First' },
          { undo_id: 'u-race-2', category: 'setting', label: 'Second' },
        ]}
      />,
    );

    await user.click(screen.getByRole('button', { name: /2 changes applied/i }));
    const undoButtons = screen.getAllByRole('button', { name: 'Undo' });
    await user.click(undoButtons[0]);

    await waitFor(() => expect(screen.getByText('Undone')).toBeInTheDocument());

    await act(async () => {
      resolveStatus({
        data: { states: { 'u-race-1': 'applied', 'u-race-2': 'applied' } },
      });
    });

    expect(screen.getByText('Undone')).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: 'Undo' })).toHaveLength(1);
  });

  it('disables child Undo buttons while Undo all is in flight', async () => {
    const user = userEvent.setup();
    let resolveFirstUndo!: (val: unknown) => void;

    apiPost.mockImplementation((url: string) => {
      if (url === '/app-control/undo/status') {
        return Promise.resolve({
          data: { states: { 'u-busy-1': 'applied', 'u-busy-2': 'applied' } },
        });
      }
      if (url.endsWith('u-busy-2')) {
        return new Promise((resolve) => {
          resolveFirstUndo = resolve;
        });
      }
      return Promise.resolve({
        data: { status: 'undone', undone: true, undo_id: url.split('/').pop() },
      });
    });

    renderWithRouter(
      <ChangeNoticeGroup
        notices={[
          { undo_id: 'u-busy-1', category: 'setting', label: 'First' },
          { undo_id: 'u-busy-2', category: 'setting', label: 'Second' },
        ]}
      />,
    );

    await user.click(screen.getByRole('button', { name: /2 changes applied/i }));
    await user.click(screen.getByRole('button', { name: 'Undo all' }));

    const childUndoButtons = screen.getAllByRole('button', { name: 'Undo' });
    expect(childUndoButtons).toHaveLength(2);
    for (const btn of childUndoButtons) {
      expect(btn).toBeDisabled();
    }

    await act(async () => {
      resolveFirstUndo({
        data: { status: 'undone', undone: true, undo_id: 'u-busy-2' },
      });
    });

    await waitFor(() => expect(screen.getByText('2 changes undone')).toBeInTheDocument());
  });

  it('broadcasts undo_settled expired when Undo all hits a 410 expired item', async () => {
    const user = userEvent.setup();
    const received: unknown[] = [];
    const peer = new FakeBroadcastChannel(UI_SYNC_CHANNEL);
    peer.addEventListener('message', (e) => received.push(e.data));

    apiPost.mockImplementation(async (url: string) => {
      if (url === '/app-control/undo/status') {
        return { data: { states: { 'u-exp-1': 'applied', 'u-exp-2': 'applied' } } };
      }
      if (url.endsWith('u-exp-2')) {
        throw makeHttpError(410, { detail: { code: 'expired' } });
      }
      return { data: { status: 'undone', undone: true, undo_id: url.split('/').pop() } };
    });

    renderWithRouter(
      <ChangeNoticeGroup
        notices={[
          { undo_id: 'u-exp-1', category: 'setting', label: 'First' },
          { undo_id: 'u-exp-2', category: 'setting', label: 'Second' },
        ]}
      />,
    );

    await user.click(screen.getByRole('button', { name: 'Undo all' }));

    expect(await screen.findByText('Undo expired')).toBeInTheDocument();
    expect(received).toEqual([{ type: 'undo_settled', undo_id: 'u-exp-2', state: 'expired' }]);
    peer.close();
  });

  it('preserves parent state, theme refresh, and broadcasts when an expanded child unmounts mid-undo', async () => {
    const user = userEvent.setup();
    const received: unknown[] = [];
    const peer = new FakeBroadcastChannel(UI_SYNC_CHANNEL);
    peer.addEventListener('message', (e) => received.push(e.data));

    let resolveUndo!: (v: unknown) => void;
    apiPost.mockImplementation((url: string) => {
      if (url === '/app-control/undo/status') {
        return Promise.resolve({ data: { states: { 'u-col-1': 'applied', 'u-col-2': 'applied' } } });
      }
      if (url.endsWith('u-col-1')) {
        return new Promise((resolve) => {
          resolveUndo = resolve;
        });
      }
      return Promise.resolve({ data: { status: 'undone', undone: true } });
    });

    renderWithRouter(
      <ChangeNoticeGroup
        notices={[
          { undo_id: 'u-col-1', category: 'theme', label: 'Theme changed to Nord' },
          { undo_id: 'u-col-2', category: 'setting', label: 'Quiet hours updated' },
        ]}
      />,
    );

    const toggle = screen.getByRole('button', { name: /2 changes applied/i });
    await user.click(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'true');

    // Start individual Undo on the first notice, then collapse the group so the child unmounts.
    const undoButtons = screen.getAllByRole('button', { name: 'Undo' });
    await user.click(undoButtons[0]);
    await user.click(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'false');

    // Resolve the in-flight undo after the child notice has unmounted.
    await act(async () => {
      resolveUndo({
        data: { status: 'undone', undone: true, undo_id: 'u-col-1', refresh_stores: ['theme'] },
      });
    });

    expect(themeRefresh).toHaveBeenCalledTimes(1);
    expect(received).toEqual([
      { type: 'undo_settled', undo_id: 'u-col-1', state: 'undone' },
      { type: 'refresh_store', stores: ['theme'] },
    ]);

    // Reopening the group shows the first change as undone and leaves only the second undoable.
    await user.click(toggle);
    expect(screen.getByText('Undone')).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: 'Undo' })).toHaveLength(1);
    peer.close();
  });

  it('propagates 410 expired state and broadcast when an expanded child unmounts mid-undo', async () => {
    const user = userEvent.setup();
    const received: unknown[] = [];
    const peer = new FakeBroadcastChannel(UI_SYNC_CHANNEL);
    peer.addEventListener('message', (e) => received.push(e.data));

    let rejectUndo!: (err: unknown) => void;
    apiPost.mockImplementation((url: string) => {
      if (url === '/app-control/undo/status') {
        return Promise.resolve({ data: { states: { 'u-cexp-1': 'applied', 'u-cexp-2': 'applied' } } });
      }
      if (url.endsWith('u-cexp-1')) {
        return new Promise((_resolve, reject) => {
          rejectUndo = reject;
        });
      }
      return Promise.resolve({ data: { status: 'undone', undone: true } });
    });

    renderWithRouter(
      <ChangeNoticeGroup
        notices={[
          { undo_id: 'u-cexp-1', category: 'setting', label: 'First setting' },
          { undo_id: 'u-cexp-2', category: 'setting', label: 'Second setting' },
        ]}
      />,
    );

    const toggle = screen.getByRole('button', { name: /2 changes applied/i });
    await user.click(toggle);
    await user.click(screen.getAllByRole('button', { name: 'Undo' })[0]);
    await user.click(toggle);

    await act(async () => {
      rejectUndo(makeHttpError(410, { detail: { code: 'expired' } }));
    });

    expect(received).toEqual([{ type: 'undo_settled', undo_id: 'u-cexp-1', state: 'expired' }]);

    await user.click(toggle);
    expect(screen.getByText('Undo expired')).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: 'Undo' })).toHaveLength(1);
    peer.close();
  });
});

describe('subscribeUiSync BroadcastChannel multiplexing', () => {
  beforeEach(() => {
    FakeBroadcastChannel.instances = [];
    vi.stubGlobal('BroadcastChannel', FakeBroadcastChannel);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('multiplexes multiple subscribers onto a single BroadcastChannel and closes it when all unsubscribe', () => {
    const received1: unknown[] = [];
    const received2: unknown[] = [];

    const unsub1 = subscribeUiSync((msg) => received1.push(msg));
    const unsub2 = subscribeUiSync((msg) => received2.push(msg));

    expect(FakeBroadcastChannel.instances).toHaveLength(1);
    const sharedChannel = FakeBroadcastChannel.instances[0];
    expect(sharedChannel.closed).toBe(false);

    const peer = new FakeBroadcastChannel(UI_SYNC_CHANNEL);
    peer.postMessage({ type: 'refresh_store', stores: ['theme'] });

    expect(received1).toEqual([{ type: 'refresh_store', stores: ['theme'], entity_id: null }]);
    expect(received2).toEqual([{ type: 'refresh_store', stores: ['theme'], entity_id: null }]);

    unsub1();
    expect(sharedChannel.closed).toBe(false);

    unsub2();
    expect(sharedChannel.closed).toBe(true);
    peer.close();
  });
});

describe('ChatMessageRow ChangeNoticeGroup vs ThemeNotice fallback', () => {
  beforeEach(() => {
    apiPost.mockReset();
    apiPost.mockResolvedValue({ data: { states: {} } });
    themeRefresh.mockClear();
  });

  it('renders ChangeNoticeGroup instead of ThemeNotice when structured notices are present, even when foldSteps is true', () => {
    const message: ChatMessage = {
      id: 'tool-theme-new',
      role: 'tool',
      content: '',
      tools: [
        {
          id: 'call-1',
          name: 'set_theme',
          status: 'done',
          result:
            'Theme changed: Nord (light: Signal, dark: Nord, mode: dark). Previous: {"mode":"","light":"signal","dark":"signal"}',
          notices: [
            {
              undo_id: 'undo-theme-new',
              category: 'theme',
              label: 'Theme changed to Nord',
              stage_link: { label: 'Customize', route: '/settings/appearance' },
            },
          ],
        },
      ],
    };

    renderWithRouter(<ChatMessageRow message={message} isLast streaming={false} foldSteps />);

    expect(screen.getByRole('status')).toHaveTextContent('Theme changed to Nord');
    expect(screen.getAllByRole('button', { name: 'Undo' })).toHaveLength(1);
    expect(screen.queryByRole('note')).not.toBeInTheDocument();
  });

  it('falls back to legacy ThemeNotice when tool.notices is absent', () => {
    const message: ChatMessage = {
      id: 'tool-theme-legacy',
      role: 'tool',
      content: '',
      tools: [
        {
          id: 'call-legacy',
          name: 'set_theme',
          status: 'done',
          result:
            'Theme changed: Tokyo Night (light: Tokyo Night, dark: Tokyo Night, mode: dark). Previous: {"mode":"","light":"signal","dark":"signal"}',
        },
      ],
    };

    renderWithRouter(<ChatMessageRow message={message} isLast streaming={false} />);

    expect(screen.getByRole('note')).toHaveTextContent('Tokyo Night');
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });

  it('hydrates server undo statuses reliably under React StrictMode double-effect mounts', async () => {
    apiPost.mockResolvedValueOnce({ data: { states: { 'u-strict': 'undone' } } });
    apiPost.mockResolvedValueOnce({ data: { states: { 'u-strict': 'undone' } } });

    render(
      <StrictMode>
        <MemoryRouter>
          <ChangeNoticeGroup
            notices={[
              {
                undo_id: 'u-strict',
                category: 'setting',
                label: 'Proactivity updated',
                state: 'applied',
              },
            ]}
          />
        </MemoryRouter>
      </StrictMode>,
    );

    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent('Undone');
    });
    expect(screen.queryByRole('button', { name: /undo/i })).not.toBeInTheDocument();
    expect(apiPost).toHaveBeenCalledWith('/app-control/undo/status', {
      undo_ids: ['u-strict'],
    });
  });
});

describe('transcript.ts notice and widget hydration', () => {
  it('merges outcome.notices and outcome.undo with undo_id deduplication and hydrates widgets', () => {
    const entries = parseChatEntries([
      {
        role: 'assistant',
        type: 'tool_calls',
        content: '',
        tool_calls: [{ name: 'run_code', arguments: {}, tool_call_id: 'call-rc' }],
      },
      {
        role: 'tool',
        tool_call_id: 'call-rc',
        content: 'Updated settings',
        outcome: {
          status: 'success',
          notices: [
            {
              undo_id: 'u-1',
              category: 'setting',
              label: 'Quiet hours updated',
              detail: '23:00–07:00 UTC',
            },
            {
              undo_id: 'u-2',
              category: 'theme',
              label: 'Theme changed to Nord',
              stage_link: { label: 'Appearance', route: '/settings/appearance' },
            },
          ],
          undo: {
            undo_id: 'u-1',
            category: 'setting',
            label: 'Duplicate should be skipped',
          },
          widgets: [{ widget_id: 'w-1', kind: 'settings_card', title: 'Appearance' }],
          widget: { widget_id: 'w-2', kind: 'live_run_strip', target: 'swarm-1' },
        },
      },
    ]);

    const messages = toChatMessages(entries);
    const tool = messages[0].tools?.[0];
    expect(tool?.notices).toEqual([
      {
        undo_id: 'u-1',
        category: 'setting',
        label: 'Quiet hours updated',
        detail: '23:00–07:00 UTC',
      },
      {
        undo_id: 'u-2',
        category: 'theme',
        label: 'Theme changed to Nord',
        stage_link: { label: 'Appearance', route: '/settings/appearance' },
      },
    ]);
    expect(tool?.widgets).toEqual([
      { widget_id: 'w-1', kind: 'settings_card', title: 'Appearance' },
      { widget_id: 'w-2', kind: 'live_run_strip', target: 'swarm-1' },
    ]);
  });

  it('rejects unsafe external stage_link routes and invalid shapes cleanly', () => {
    expect(
      parseNoticesFromOutcome({
        undo: {
          undo_id: 'u-x',
          category: 'setting',
          label: 'Safe label',
          stage_link: { label: 'Evil', route: 'https://evil.example/phish' },
        },
      }),
    ).toEqual([{ undo_id: 'u-x', category: 'setting', label: 'Safe label' }]);

    expect(parseWidgetsFromOutcome({ widgets: [{ title: 'missing kind' }, { kind: 'inbox_stack' }] })).toEqual([
      { kind: 'inbox_stack' },
    ]);
  });

  it('preserves stale state from notice payload and renders stale review banner with Revert anyway', async () => {
    const parsed = parseNoticesFromOutcome({
      notices: [
        {
          undo_id: 'u-stale-1',
          category: 'setting',
          label: 'Notifications updated',
          state: 'stale',
          stage_link: { label: 'Notifications', route: '/settings/notifications' },
        },
      ],
    });
    expect(parsed).toHaveLength(1);
    expect(parsed[0].state).toBe('stale');

    render(
      <MemoryRouter>
        <ChangeNotice notice={parsed[0]} />
      </MemoryRouter>,
    );
    expect(screen.getByRole('alert')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Revert anyway' })).toBeInTheDocument();
  });

  it('dispatches ui_actions returned by single Undo and bulk Undo all', async () => {
    const user = userEvent.setup();
    const onUiActions = vi.fn();

    // 1. Single Undo dispatches returned ui_actions
    apiPost.mockResolvedValueOnce({
      data: {
        status: 'undone',
        undone: true,
        undo_id: 'undo-ui-single',
        ui_actions: [{ action: 'close_stage', payload: { kind: 'settings', id: null } }],
      },
    });
    const { unmount } = renderWithRouter(
      <ChangeNotice
        notice={{
          undo_id: 'undo-ui-single',
          category: 'ui',
          label: 'Opened Settings on Stage',
        }}
        onUiActions={onUiActions}
      />,
    );
    await user.click(screen.getByRole('button', { name: 'Undo' }));
    await waitFor(() => expect(onUiActions).toHaveBeenCalledTimes(1));
    expect(onUiActions).toHaveBeenCalledWith([
      { action: 'close_stage', payload: { kind: 'settings', id: null } },
    ]);
    unmount();

    // 2. Bulk Undo all collects and dispatches ui_actions in LIFO order
    onUiActions.mockClear();
    apiPost
      .mockResolvedValueOnce({ data: { states: { 'u-nav': 'applied', 'u-pref': 'applied' } } })
      .mockResolvedValueOnce({
        data: {
          status: 'undone',
          undone: true,
          undo_id: 'u-pref',
          ui_actions: [{ action: 'set_ui', payload: { key: 'language', value: 'en' } }],
        },
      })
      .mockResolvedValueOnce({
        data: {
          status: 'undone',
          undone: true,
          undo_id: 'u-nav',
          ui_actions: [{ action: 'navigate', payload: { path: '/home', replace: true } }],
        },
      });

    renderWithRouter(
      <ChangeNoticeGroup
        notices={[
          { undo_id: 'u-nav', category: 'ui', label: 'Navigated to Settings' },
          { undo_id: 'u-pref', category: 'ui', label: 'Changed language' },
        ]}
        onUiActions={onUiActions}
      />,
    );
    await user.click(screen.getByRole('button', { name: 'Undo all' }));
    await waitFor(() => expect(onUiActions).toHaveBeenCalledTimes(1));
    expect(onUiActions).toHaveBeenCalledWith([
      { action: 'set_ui', payload: { key: 'language', value: 'en' } },
      { action: 'navigate', payload: { path: '/home', replace: true } },
    ]);
  });

  it('dispatches refresh_store locally for single and bulk Undo responses returning refresh_stores', async () => {
    const user = userEvent.setup();
    const onUiActions = vi.fn();

    // 1. Single Undo with refresh_stores dispatches refresh_store via onUiActions
    apiPost.mockResolvedValueOnce({
      data: {
        status: 'undone',
        undone: true,
        undo_id: 'undo-thread-1',
        refresh_stores: ['sessions'],
      },
    });
    const first = renderWithRouter(
      <ChangeNotice
        notice={{
          undo_id: 'undo-thread-1',
          category: 'thread',
          label: 'Renamed thread',
        }}
        onUiActions={onUiActions}
      />,
    );
    await user.click(screen.getByRole('button', { name: 'Undo' }));
    await waitFor(() => expect(onUiActions).toHaveBeenCalledTimes(1));
    expect(onUiActions).toHaveBeenCalledWith([
      { action: 'refresh_store', payload: { stores: ['sessions'] } },
    ]);
    first.unmount();

    // 2. Bulk Undo all deduplicates refresh_stores and dispatches locally via subscribeLocalUiActions
    const localDispatched: unknown[][] = [];
    const unsubscribe = subscribeLocalUiActions((actions) => {
      localDispatched.push(actions);
    });
    try {
      apiPost
        .mockResolvedValueOnce({
          data: { states: { 'u-rename': 'applied', 'u-move': 'applied' } },
        })
        .mockResolvedValueOnce({
          data: {
            status: 'undone',
            undone: true,
            undo_id: 'u-move',
            refresh_stores: ['sessions', 'projects'],
          },
        })
        .mockResolvedValueOnce({
          data: {
            status: 'undone',
            undone: true,
            undo_id: 'u-rename',
            refresh_stores: ['sessions'],
          },
        });

      renderWithRouter(
        <ChangeNoticeGroup
          notices={[
            { undo_id: 'u-rename', category: 'thread', label: 'Renamed thread' },
            { undo_id: 'u-move', category: 'thread', label: 'Moved thread' },
          ]}
        />,
      );
      await user.click(screen.getByRole('button', { name: 'Undo all' }));
      await waitFor(() => expect(localDispatched).toHaveLength(1));
      expect(localDispatched[0]).toEqual([
        { action: 'refresh_store', payload: { stores: ['sessions', 'projects'] } },
      ]);
    } finally {
      unsubscribe();
    }
  });
});
