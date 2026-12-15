import { act, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import RunningSwarmsDrawer from '@/components/RunningSwarmsDrawer';
import { useRunningSwarms, type Swarm, type SwarmWorker } from '@/lib/swarms';

const apiGet = vi.hoisted(() => vi.fn());
const apiPost = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  api: { get: apiGet, post: apiPost },
}));

function makeWorker(overrides: Partial<SwarmWorker> = {}): SwarmWorker {
  return {
    id: 'w-1',
    name: 'researcher',
    role: 'Research',
    agent_id: 'a-1',
    agent_name: 'Atlas',
    model: 'gpt-5',
    brief: 'Gather notes',
    depends_on: [],
    may_edit: false,
    status: 'running',
    stalled: false,
    chat_id: 'worker-chat-1',
    summary: '',
    error: '',
    tokens: 1200,
    review: '',
    changed: 0,
    branch: '',
    merged: false,
    added_by: '',
    last_step: 'search',
    ...overrides,
  };
}

function makeSwarm(overrides: Partial<Swarm> = {}): Swarm {
  return {
    id: 'swarm-1',
    session_id: 'parent-chat-1',
    agent_name: 'Lead Agent',
    title: 'Refactor auth flow',
    mode: 'fanout',
    status: 'running',
    stop_reason: '',
    judge: {},
    ledger: { total: 2, done: 1, failed: 0, stopped: 0, running: 1, queued: 0, tokens: 4500, token_budget: 0 },
    started_at: '2026-12-14T09:00:00Z',
    finished_at: '',
    workers: [
      makeWorker({ id: 'w-1', name: 'backend-worker', status: 'done', chat_id: 'chat-w1' }),
      makeWorker({ id: 'w-2', name: 'frontend-worker', status: 'running', chat_id: 'chat-w2' }),
    ],
    ...overrides,
  };
}

function renderDrawer(props: Partial<React.ComponentProps<typeof RunningSwarmsDrawer>> = {}) {
  const onClose = props.onClose ?? vi.fn();
  return {
    onClose,
    ...render(
      <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <RunningSwarmsDrawer open swarms={[makeSwarm()]} onClose={onClose} {...props} />
      </MemoryRouter>,
    ),
  };
}

describe('RunningSwarmsDrawer', () => {
  beforeEach(() => {
    apiGet.mockReset().mockResolvedValue({ data: [] });
    apiPost.mockReset().mockResolvedValue({ data: { stopped: 1 } });
  });

  it('renders nothing when closed', () => {
    renderDrawer({ open: false });
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('renders swarms, progress, parent chat link, and compact worker rows', () => {
    renderDrawer();
    expect(screen.getByRole('dialog', { name: /active swarms/i })).toBeInTheDocument();
    expect(screen.getByText('Refactor auth flow')).toBeInTheDocument();
    expect(screen.getByText('1 of 2 done')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /open parent chat/i })).toHaveAttribute('href', '/home?chat=parent-chat-1');
    expect(screen.getByText('backend-worker')).toBeInTheDocument();
    expect(screen.getByText('frontend-worker')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Open backend-worker chat' })).toHaveAttribute('href', '/home?chat=chat-w1');
    expect(screen.getByRole('link', { name: 'Open frontend-worker chat' })).toHaveAttribute('href', '/home?chat=chat-w2');
  });

  it('links task-started swarms to /tasks/{task_id}', () => {
    renderDrawer({ swarms: [makeSwarm({ session_id: '', task_id: 'task/42' })] });
    expect(screen.getByRole('link', { name: /open task/i })).toHaveAttribute('href', '/tasks/task%2F42');
  });

  it('calls POST /swarms/{id}/stop when clicking Stop on a swarm', async () => {
    renderDrawer();
    fireEvent.click(screen.getByRole('button', { name: 'Stop Refactor auth flow' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/swarms/swarm-1/stop'));
  });

  it('tracks concurrent per-row stopping independently with a Set', async () => {
    const resolvers = new Map<string, () => void>();
    const onStopOne = vi.fn((id: string) => new Promise<void>((resolve) => { resolvers.set(id, resolve); }));
    renderDrawer({
      swarms: [
        makeSwarm({ id: 's1', title: 'Alpha' }),
        makeSwarm({ id: 's2', title: 'Beta' }),
      ],
      onStopOne,
    });

    const stopAlpha = screen.getByRole('button', { name: 'Stop Alpha' });
    const stopBeta = screen.getByRole('button', { name: 'Stop Beta' });
    fireEvent.click(stopAlpha);
    fireEvent.click(stopBeta);

    expect(stopAlpha).toBeDisabled();
    expect(stopBeta).toBeDisabled();

    await act(async () => { resolvers.get('s1')?.(); });
    expect(stopAlpha).toBeEnabled();
    expect(stopBeta).toBeDisabled();

    await act(async () => { resolvers.get('s2')?.(); });
    expect(stopBeta).toBeEnabled();
  });

  it('preserves error banners when onClose identity changes during polling re-renders', async () => {
    const onStopOne = vi.fn().mockRejectedValue(new Error('network down'));
    const { rerender } = render(
      <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <RunningSwarmsDrawer open swarms={[makeSwarm()]} onClose={() => undefined} onStopOne={onStopOne} />
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Stop Refactor auth flow' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not stop swarm. Please try again.');

    // Simulate a poll re-render with a new inline onClose callback.
    rerender(
      <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <RunningSwarmsDrawer open swarms={[makeSwarm()]} onClose={() => undefined} onStopOne={onStopOne} />
      </MemoryRouter>,
    );
    expect(screen.getByRole('alert')).toHaveTextContent('Could not stop swarm. Please try again.');
  });

  it('manages focus on open, traps Tab inside the dialog, and restores focus on close', () => {
    const trigger = document.createElement('button');
    trigger.textContent = 'Trigger';
    document.body.appendChild(trigger);
    trigger.focus();

    const { rerender, unmount } = render(
      <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <RunningSwarmsDrawer open swarms={[makeSwarm()]} onClose={vi.fn()} />
      </MemoryRouter>,
    );

    const dialog = screen.getByRole('dialog');
    expect(dialog.contains(document.activeElement)).toBe(true);

    const focusables = dialog.querySelectorAll<HTMLElement>('a[href], button:not([disabled])');
    const first = focusables[0];
    const last = focusables[focusables.length - 1];

    last.focus();
    fireEvent.keyDown(window, { key: 'Tab' });
    expect(document.activeElement).toBe(first);

    first.focus();
    fireEvent.keyDown(window, { key: 'Tab', shiftKey: true });
    expect(document.activeElement).toBe(last);

    rerender(
      <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <RunningSwarmsDrawer open={false} swarms={[makeSwarm()]} onClose={vi.fn()} />
      </MemoryRouter>,
    );
    expect(document.activeElement).toBe(trigger);

    unmount();
    trigger.remove();
  });

  it('calls POST /swarms/stop-all when clicking Stop all', async () => {
    renderDrawer();
    fireEvent.click(screen.getByRole('button', { name: /stop all/i }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/swarms/stop-all'));
  });

  it('closes on Escape key and backdrop click', () => {
    const onClose = vi.fn();
    renderDrawer({ onClose });
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(onClose).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByTestId('running-swarms-backdrop'));
    expect(onClose).toHaveBeenCalledTimes(2);
  });

  it('focuses Close, not the destructive Stop all, when it opens', () => {
    renderDrawer();
    expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Close' }));
  });

  it('keeps Escape from also reaching handlers underneath', () => {
    const onClose = vi.fn();
    const below = vi.fn();
    window.addEventListener('keydown', below);
    document.addEventListener('keydown', below);
    try {
      renderDrawer({ onClose });
      fireEvent.keyDown(document.body, { key: 'Escape' });
      expect(onClose).toHaveBeenCalledTimes(1);
      expect(below).not.toHaveBeenCalled();
    } finally {
      window.removeEventListener('keydown', below);
      document.removeEventListener('keydown', below);
    }
  });

  it('stays open on modifier or middle clicks on parent links', () => {
    const onClose = vi.fn();
    renderDrawer({ onClose });
    const link = screen.getByRole('link', { name: /open parent chat/i });
    fireEvent.click(link, { ctrlKey: true });
    fireEvent.click(link, { metaKey: true });
    fireEvent.click(link, { shiftKey: true });
    fireEvent.click(link, { button: 1 });
    expect(onClose).not.toHaveBeenCalled();
    fireEvent.click(link);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('pluralizes the progress line', () => {
    renderDrawer({ swarms: [makeSwarm({ ledger: { total: 1, done: 0, failed: 1, stopped: 2, running: 0, queued: 0, tokens: 0, token_budget: 0 } })] });
    expect(screen.getByText('0 of 1 done, 1 failed, 2 stopped')).toBeInTheDocument();
  });

  it('renders an empty state and disables Stop all when no swarms are running', () => {
    renderDrawer({ swarms: [] });
    expect(screen.getByText('No active swarms')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /stop all/i })).toBeDisabled();
  });
});

describe('useRunningSwarms', () => {
  beforeEach(() => {
    apiGet.mockReset().mockResolvedValue({ data: [] });
    apiPost.mockReset().mockResolvedValue({ data: { stopped: 1 } });
  });

  it('avoids duplicate initial fetch when mounted open and keeps a constant empty array when idle', async () => {
    const { result } = renderHook(() => useRunningSwarms(true));
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(apiGet).toHaveBeenCalledTimes(1);
    const firstEmpty = result.current.swarms;
    expect(firstEmpty).toEqual([]);

    await act(async () => { await result.current.refresh(); });
    expect(result.current.swarms).toBe(firstEmpty);
  });

  it('guards against out-of-order responses with a request sequence number', async () => {
    let resolveFirst!: (v: { data: Swarm[] }) => void;
    let resolveSecond!: (v: { data: Swarm[] }) => void;
    apiGet
      .mockImplementationOnce(() => new Promise((r) => { resolveFirst = r; }))
      .mockImplementationOnce(() => new Promise((r) => { resolveSecond = r; }));

    const { result } = renderHook(() => useRunningSwarms(false));
    let secondRefresh: Promise<void> = Promise.resolve();
    act(() => { secondRefresh = result.current.refresh(); });

    const newer = makeSwarm({ id: 'newer', title: 'Newer swarm' });
    const stale = makeSwarm({ id: 'stale', title: 'Stale swarm' });

    await act(async () => {
      resolveSecond({ data: [newer] });
      await secondRefresh;
    });
    expect(result.current.swarms.map((s) => s.id)).toEqual(['newer']);

    await act(async () => {
      resolveFirst({ data: [stale] });
    });
    expect(result.current.swarms.map((s) => s.id)).toEqual(['newer']);
  });
});
