import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, useNavigate } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import Sidebar from '@/components/Sidebar';
import { ThemeProvider } from '@/context/ThemeContext';

const apiGet = vi.hoisted(() => vi.fn());
const apiPost = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>();
  return { ...actual, api: { ...actual.api, get: apiGet, post: apiPost } };
});
vi.mock('@/context/AppContext', () => ({
  useUser: () => ({ user: { id: 'u1', name: 'Test User', email: 'test@example.com' }, logout: vi.fn() }),
}));

function RouteDriver() {
  const navigate = useNavigate();
  return <button type="button" onClick={() => navigate('/tasks')}>Go tasks</button>;
}

describe('Sidebar active swarms trigger', () => {
  beforeEach(() => {
    localStorage.clear();
    apiGet.mockReset().mockImplementation(async (url: string) => {
      if (url === '/swarms') {
        return {
          data: [{
            id: 'sw-1',
            session_id: 'chat-1',
            agent_name: 'Lead',
            title: 'Deploy check',
            mode: 'fanout',
            status: 'running',
            stop_reason: '',
            judge: {},
            ledger: { total: 1, done: 0, failed: 0, stopped: 0, running: 1, queued: 0, tokens: 0, token_budget: 0 },
            started_at: '2026-12-14T09:00:00Z',
            finished_at: '',
            workers: [],
          }],
        };
      }
      return { data: [] };
    });
    apiPost.mockReset().mockResolvedValue({ data: {} });
  });

  it('sets aria-haspopup/aria-expanded, keeps 44px mobile touch height, and auto-closes on route change', async () => {
    render(
      <MemoryRouter initialEntries={['/home']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <ThemeProvider>
          <Sidebar />
          <RouteDriver />
        </ThemeProvider>
      </MemoryRouter>,
    );

    const trigger = await screen.findByRole('button', { name: 'Active swarms: 1 active' });
    expect(trigger).toHaveAttribute('aria-haspopup', 'dialog');
    expect(trigger).toHaveAttribute('aria-expanded', 'false');
    expect(trigger.className).toContain('min-h-11');

    fireEvent.click(trigger);
    expect(trigger).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByRole('dialog', { name: /active swarms/i })).toBeInTheDocument();

    // Navigating to a different route automatically closes the drawer.
    fireEvent.click(screen.getByRole('button', { name: 'Go tasks' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(trigger).toHaveAttribute('aria-expanded', 'false');
  });
});
