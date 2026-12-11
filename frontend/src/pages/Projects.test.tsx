import { describe, expect, it, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import Projects from './Projects';
import ProjectDetail from './ProjectDetail';

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), patch: vi.fn(), put: vi.fn(), delete: vi.fn() }));
vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api,
}));

const project = {
  id: 'p1', name: 'Shop website', description: 'The new storefront', instructions: '', color: 'green',
  agents: ['a1'], folders: [], knowledge: [], computer: 'sandbox', pc_folders: [], use_account_memory: true,
  pinned: false, archived: false, created: '2026-11-20 10:00:00', updated: '2026-11-20 10:00:00',
};

beforeEach(() => {
  Object.values(api).forEach((fn) => fn.mockReset());
  api.get.mockImplementation(async (path: string) => {
    if (path === '/projects') {
      return { data: {
        projects: [{ ...project, chats: 2, last_active: '', running: 1, waiting: 1 }],
        waiting: [{ id: 'w1', kind: 'approval', session_id: 's1', chat_title: 'Fix the cart', tool_name: 'Bash', agent_name: 'Coder', risk_level: 'medium', created_at: null, project_id: 'p1' }],
      } };
    }
    if (path === '/projects/p1') {
      return { data: {
        ...project,
        chats: [{ id: 's1', title: 'Fix the cart', agent_id: 'a1', team_id: null, kind: 'agent', pinned: false, archived: false, message_count: 4, updated_at: '', state: 'waiting' }],
        tasks: [],
        waiting: [{ id: 'w1', kind: 'approval', session_id: 's1', chat_title: 'Fix the cart', tool_name: 'Bash', agent_name: 'Coder', risk_level: 'medium', created_at: null }],
      } };
    }
    if (path === '/projects/p1/changes') {
      return { data: { files: 1, added: 3, removed: 1, pending: 1, chats: [{ session_id: 's1', title: 'Fix the cart', agent_id: 'a1', updated_at: '', files: 1, added: 3, removed: 1, pending: 1, sources: [] }] } };
    }
    if (path === '/sessions/s1/changes') return { data: { sources: [] } };
    if (path === '/agents') return { data: [{ id: 'a1', name: 'Coder' }] };
    if (path === '/computer/devices') return { data: { devices: [] } };
    return { data: [] };
  });
});

describe('Projects', () => {
  it('lists projects as rows with their state, chats, computer and agents', async () => {
    render(<MemoryRouter><Projects /></MemoryRouter>);
    expect(await screen.findByRole('link', { name: /Shop website/ })).toBeInTheDocument();
    expect(screen.getByText('2 chats')).toBeInTheDocument();
    expect(screen.getByText('Shared sandbox')).toBeInTheDocument();
    expect(screen.getByText('1 running')).toBeInTheDocument();
    expect(screen.getByText('1 need you')).toBeInTheDocument();
    await waitFor(() => expect(screen.getByText('Coder')).toBeInTheDocument());
  });

  it('puts what waits on the person first, linking to the chat', async () => {
    render(<MemoryRouter><Projects /></MemoryRouter>);
    const strip = await screen.findByRole('region', { name: 'Needs you' });
    expect(strip).toHaveTextContent('Coder wants to use Bash');
    expect(screen.getByRole('link', { name: 'Review' }).getAttribute('href')).toContain('s1');
  });

  it('creates a project from the dialog', async () => {
    api.post.mockResolvedValue({ data: { ...project, id: 'p2', name: 'Docs' } });
    render(<MemoryRouter><Projects /></MemoryRouter>);
    await screen.findByRole('link', { name: /Shop website/ });
    fireEvent.click(screen.getAllByRole('button', { name: 'New project' })[0]);
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Docs' } });
    fireEvent.click(screen.getByRole('button', { name: 'Next: Agents' }));
    fireEvent.click(screen.getByRole('button', { name: 'Next: Computer' }));
    expect(screen.getByRole('radio', { name: /Shared sandbox/ })).toHaveAttribute('aria-checked', 'true');
    fireEvent.click(screen.getByRole('button', { name: 'Create project' }));
    await waitFor(() => expect(api.post).toHaveBeenCalledWith('/projects', expect.objectContaining({ name: 'Docs', computer: 'sandbox' })));
  });

  it('shows the project page with its chats and a Changes tab', async () => {
    render(
      <MemoryRouter initialEntries={['/projects/p1/changes']}>
        <Routes><Route path="/projects/:projectId/:tab" element={<ProjectDetail />} /></Routes>
      </MemoryRouter>,
    );
    expect((await screen.findAllByRole('heading', { name: /Shop website/ })).length).toBeGreaterThan(0);
    expect(await screen.findByText('Fix the cart')).toBeInTheDocument();
    for (const tab of screen.getAllByRole('tab', { name: /Changes/ })) expect(tab).toHaveAttribute('aria-selected', 'true');
    await waitFor(() => expect(api.get).toHaveBeenCalledWith('/sessions/s1/changes'));
  });

  it('opens on an Overview of what needs the person and the recent chats', async () => {
    render(
      <MemoryRouter initialEntries={['/projects/p1']}>
        <Routes><Route path="/projects/:projectId" element={<ProjectDetail />} /></Routes>
      </MemoryRouter>,
    );
    const needs = await screen.findByRole('region', { name: 'Needs you' });
    expect(needs).toHaveTextContent('Coder wants to use Bash');
    await waitFor(() => expect(needs).toHaveTextContent('1 change to review'));
    expect(screen.getByText('Recent chats')).toBeInTheDocument();
    expect(screen.getAllByText('Needs you').length).toBeGreaterThan(1); // the chat's state tag too
  });
});
