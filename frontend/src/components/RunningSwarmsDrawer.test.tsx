import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import RunningSwarmsDrawer from '@/components/RunningSwarmsDrawer';
import type { Swarm, SwarmWorker } from '@/lib/swarms';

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

  it('calls POST /swarms/{id}/stop when clicking Stop on a swarm', async () => {
    renderDrawer();
    fireEvent.click(screen.getByRole('button', { name: 'Stop Refactor auth flow' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/swarms/swarm-1/stop'));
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

  it('renders an empty state and disables Stop all when no swarms are running', () => {
    renderDrawer({ swarms: [] });
    expect(screen.getByText('No active swarms')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /stop all/i })).toBeDisabled();
  });
});
