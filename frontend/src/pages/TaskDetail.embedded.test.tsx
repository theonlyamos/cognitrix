import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import TaskDetail from './TaskDetail';

const api = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
}));

vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api,
}));

vi.mock('@/hooks/useTaskRunEvents', () => ({
  useTaskRunEvents: () => ({
    isConnected: false,
    error: '',
    reconnect: vi.fn(),
  }),
}));

vi.mock('@/hooks/useRecordings', () => ({
  useRecordings: () => ({
    recordings: [],
  }),
}));

describe('TaskDetail embedded runId default transcript selection', () => {
  beforeEach(() => {
    Object.values(api).forEach((fn) => fn.mockReset());
    api.get.mockImplementation(async (path: string) => {
      if (path === '/tasks/task-1') {
        return {
          data: {
            id: 'task-1',
            title: 'Weekly digest',
            description: 'Compile updates',
            status: 'completed',
            agent_id: 'agent-1',
          },
        };
      }
      if (path === '/tasks/task-1/runs') {
        return {
          data: [
            {
              id: 'run-latest',
              task_id: 'task-1',
              status: 'completed',
              started_at: '2026-12-25T10:00:00Z',
              finished_at: '2026-12-25T10:01:00Z',
              plan: [{ index: 0, title: 'Step 1', status: 'completed', agent_id: 'agent-1' }],
            },
            {
              id: 'run-explicit',
              task_id: 'task-1',
              status: 'completed',
              started_at: '2026-12-24T10:00:00Z',
              finished_at: '2026-12-24T10:01:00Z',
              plan: [{ index: 0, title: 'Step 1', status: 'completed', agent_id: 'agent-1' }],
            },
          ],
        };
      }
      if (path === '/sessions/tasks/task-1') return { data: [] };
      if (path === '/sessions/runs/run-explicit') {
        return { data: [{ id: 'sess-synth-explicit', step_index: null }] };
      }
      if (path === '/sessions/runs/run-latest') {
        return { data: [{ id: 'sess-synth-latest', step_index: null }] };
      }
      if (path === '/sessions/sess-synth-explicit/chat') {
        return {
          data: [{ role: 'assistant', content: 'Explicit run synthesis transcript' }],
        };
      }
      if (path === '/sessions/sess-synth-latest/chat') {
        return {
          data: [{ role: 'assistant', content: 'Latest run synthesis transcript' }],
        };
      }
      if (path === '/tasks/task-1/runs/run-explicit/result') {
        return {
          data: {
            kind: 'text',
            summary: 'Explicit run final summary',
            body: 'Explicit run final summary',
          },
        };
      }
      if (path === '/tasks/task-1/runs/run-latest/result') {
        return {
          data: {
            kind: 'text',
            summary: 'Latest run final summary',
            body: 'Latest run final summary',
          },
        };
      }
      return { data: [] };
    });
  });

  it('selects and loads the default synthesis transcript when opened with an explicit runId', async () => {
    const { rerender } = render(
      <MemoryRouter>
        <TaskDetail embedded taskId="task-1" runId="run-explicit" />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(api.get).toHaveBeenCalledWith('/sessions/runs/run-explicit');
      expect(api.get).toHaveBeenCalledWith('/sessions/sess-synth-explicit/chat');
    });

    // Switching explicit runId prop also selects the new run's default transcript.
    rerender(
      <MemoryRouter>
        <TaskDetail embedded taskId="task-1" runId="run-latest" />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(api.get).toHaveBeenCalledWith('/sessions/runs/run-latest');
      expect(api.get).toHaveBeenCalledWith('/sessions/sess-synth-latest/chat');
    });
    expect(await screen.findByText('Weekly digest')).toBeInTheDocument();
  });

  it('consumes ?run= query parameter in full-page mode when popped out of Stage', async () => {
    render(
      <MemoryRouter initialEntries={['/tasks/task-1?run=run-explicit']}>
        <Routes>
          <Route path="/tasks/:taskId" element={<TaskDetail />} />
        </Routes>
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(api.get).toHaveBeenCalledWith('/sessions/runs/run-explicit');
      expect(api.get).toHaveBeenCalledWith('/sessions/sess-synth-explicit/chat');
    });
    expect(api.get).not.toHaveBeenCalledWith('/sessions/runs/run-latest');
  });

  it('fetches and preserves an explicit historical run outside the first runs page', async () => {
    const baseImpl = api.get.getMockImplementation()!;
    api.get.mockImplementation(async (path: string) => {
      if (path === '/tasks/task-1/runs/run-old-75') {
        return {
          data: {
            id: 'run-old-75',
            task_id: 'task-1',
            status: 'completed',
            started_at: '2026-10-01T10:00:00Z',
            finished_at: '2026-10-01T10:01:00Z',
            plan: [{ index: 0, title: 'Historical step', status: 'completed', agent_id: 'agent-1' }],
          },
        };
      }
      if (path === '/sessions/runs/run-old-75') {
        return { data: [{ id: 'sess-synth-old-75', step_index: null }] };
      }
      if (path === '/sessions/sess-synth-old-75/chat') {
        return { data: [{ role: 'assistant', content: 'Historical run #75 synthesis' }] };
      }
      if (path === '/tasks/task-1/runs/run-old-75/result') {
        return {
          data: {
            kind: 'text',
            summary: 'Historical run #75 summary',
            body: 'Historical run #75 summary',
          },
        };
      }
      return baseImpl(path);
    });

    render(
      <MemoryRouter initialEntries={['/tasks/task-1?run=run-old-75']}>
        <Routes>
          <Route path="/tasks/:taskId" element={<TaskDetail />} />
        </Routes>
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(api.get).toHaveBeenCalledWith('/tasks/task-1/runs/run-old-75');
      expect(api.get).toHaveBeenCalledWith('/sessions/runs/run-old-75');
      expect(api.get).toHaveBeenCalledWith('/sessions/sess-synth-old-75/chat');
    });
    expect(api.get).not.toHaveBeenCalledWith('/sessions/runs/run-latest');
  });

  it('falls back to the newest run when an explicit historical run fails to load', async () => {
    const baseImpl = api.get.getMockImplementation()!;
    api.get.mockImplementation(async (path: string) => {
      if (path === '/tasks/task-1/runs/run-missing') {
        throw new Error('Not found');
      }
      return baseImpl(path);
    });

    render(
      <MemoryRouter>
        <TaskDetail embedded taskId="task-1" runId="run-missing" />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(api.get).toHaveBeenCalledWith('/tasks/task-1/runs/run-missing');
      expect(api.get).toHaveBeenCalledWith('/sessions/runs/run-latest');
    });
  });

  it('preserves switching from one explicit historical run to another while a third run is active', async () => {
    api.get.mockImplementation(async (path: string) => {
      if (path === '/tasks/task-1') {
        return {
          data: {
            id: 'task-1',
            title: 'Weekly digest',
            description: 'Compile updates',
            status: 'in_progress',
            agent_id: 'agent-1',
          },
        };
      }
      if (path === '/tasks/task-1/runs') {
        return {
          data: [
            {
              id: 'run-live',
              task_id: 'task-1',
              status: 'running',
              started_at: '2026-12-25T12:00:00Z',
              finished_at: null,
              plan: [{ index: 0, title: 'Live step', status: 'running', agent_id: 'agent-1' }],
            },
            {
              id: 'run-hist-2',
              task_id: 'task-1',
              status: 'completed',
              started_at: '2026-12-24T10:00:00Z',
              finished_at: '2026-12-24T10:01:00Z',
              plan: [{ index: 0, title: 'Hist 2', status: 'completed', agent_id: 'agent-1' }],
            },
            {
              id: 'run-hist-1',
              task_id: 'task-1',
              status: 'completed',
              started_at: '2026-12-23T10:00:00Z',
              finished_at: '2026-12-23T10:01:00Z',
              plan: [{ index: 0, title: 'Hist 1', status: 'completed', agent_id: 'agent-1' }],
            },
          ],
        };
      }
      if (path === '/sessions/tasks/task-1') return { data: [] };
      if (path === '/sessions/runs/run-hist-1') return { data: [{ id: 'sess-h1', step_index: null }] };
      if (path === '/sessions/runs/run-hist-2') return { data: [{ id: 'sess-h2', step_index: null }] };
      if (path === '/sessions/runs/run-live') return { data: [{ id: 'sess-live', step_index: 0 }] };
      if (path === '/sessions/sess-h1/chat') return { data: [{ role: 'assistant', content: 'Hist 1 synthesis' }] };
      if (path === '/sessions/sess-h2/chat') return { data: [{ role: 'assistant', content: 'Hist 2 synthesis' }] };
      if (path === '/tasks/task-1/runs/run-hist-1/result') {
        return { data: { kind: 'text', summary: 'Hist 1 summary', body: 'Hist 1 summary' } };
      }
      if (path === '/tasks/task-1/runs/run-hist-2/result') {
        return { data: { kind: 'text', summary: 'Hist 2 summary', body: 'Hist 2 summary' } };
      }
      return { data: [] };
    });

    const { rerender } = render(
      <MemoryRouter>
        <TaskDetail embedded taskId="task-1" runId="run-hist-1" />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(api.get).toHaveBeenCalledWith('/sessions/runs/run-hist-1');
      expect(api.get).toHaveBeenCalledWith('/sessions/sess-h1/chat');
    });

    rerender(
      <MemoryRouter>
        <TaskDetail embedded taskId="task-1" runId="run-hist-2" />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(api.get).toHaveBeenCalledWith('/sessions/runs/run-hist-2');
      expect(api.get).toHaveBeenCalledWith('/sessions/sess-h2/chat');
    });
    expect(api.get).not.toHaveBeenCalledWith('/sessions/runs/run-live');
  });
});
