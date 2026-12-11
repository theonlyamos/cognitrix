import { describe, expect, it, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useNavigate } from 'react-router-dom';
import { ProjectFields } from '@/components/projects/ProjectForm';
import type { PairedDevice } from '@/lib/devices';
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
    expect(screen.getByText('1 needs you')).toBeInTheDocument();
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
    expect(screen.getByRole('radio', { name: /Shared sandbox/ })).toBeChecked();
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

  it("opens the clicked chat's changes from its Review card", async () => {
    const two = { files: 2, added: 4, removed: 1, pending: 2, chats: [
      { session_id: 's1', title: 'Fix the cart', agent_id: 'a1', updated_at: '', files: 1, added: 3, removed: 1, pending: 1, sources: [] },
      { session_id: 's2', title: 'New footer', agent_id: 'a1', updated_at: '', files: 1, added: 1, removed: 0, pending: 1, sources: [] },
    ] };
    const base = api.get.getMockImplementation()!;
    api.get.mockImplementation(async (path: string) => (path === '/projects/p1/changes' ? { data: two } : base(path)));
    render(
      <MemoryRouter initialEntries={['/projects/p1']}>
        <Routes>
          <Route path="/projects/:projectId" element={<ProjectDetail />} />
          <Route path="/projects/:projectId/:tab" element={<ProjectDetail />} />
        </Routes>
      </MemoryRouter>,
    );
    const needs = await screen.findByRole('region', { name: 'Needs you' });
    await waitFor(() => expect(needs).toHaveTextContent('New footer'));
    const card = screen.getByText('New footer').closest('li')!;
    fireEvent.click(card.querySelector('button')!);
    await waitFor(() => expect(api.get).toHaveBeenCalledWith('/sessions/s2/changes'));
    expect(api.get).not.toHaveBeenCalledWith('/sessions/s1/changes');
  });

  it("never shows one project's memories on another after switching", async () => {
    let finishAlpha: (v: unknown) => void = () => {};
    const base = api.get.getMockImplementation()!;
    api.get.mockImplementation(async (path: string) => {
      if (path === '/projects/p1/memories') return new Promise((resolve) => { finishAlpha = resolve; });
      if (path === '/projects/p2') return { data: { ...project, id: 'p2', name: 'Beta', chats: [], tasks: [], waiting: [] } };
      if (path === '/projects/p2/memories') return { data: { memories: [] } };
      if (path === '/projects/p2/changes') return { data: { files: 0, added: 0, removed: 0, pending: 0, chats: [] } };
      return base(path);
    });
    function Switch() {
      const navigate = useNavigate();
      return <button type="button" onClick={() => navigate('/projects/p2')}>to beta</button>;
    }
    render(
      <MemoryRouter initialEntries={['/projects/p1']}>
        <Switch />
        <Routes><Route path="/projects/:projectId" element={<ProjectDetail />} /></Routes>
      </MemoryRouter>,
    );
    await screen.findByRole('region', { name: 'Needs you' });
    fireEvent.click(screen.getByRole('button', { name: 'to beta' }));
    expect((await screen.findAllByRole('heading', { name: /Beta/ })).length).toBeGreaterThan(0);
    finishAlpha({ data: { memories: [{ id: 'm-alpha', content: 'Alpha secret', updated: '', pending: true }] } });
    await waitFor(() => expect(screen.getByText('Nothing is waiting on you here.')).toBeInTheDocument());
    expect(screen.queryByText('Alpha secret')).toBeNull();
  });

  it('says it could not check, instead of all clear, when a source fails', async () => {
    const base = api.get.getMockImplementation()!;
    api.get.mockImplementation(async (path: string) => {
      if (path === '/projects/p1/changes') throw new Error('down');
      return base(path);
    });
    render(
      <MemoryRouter initialEntries={['/projects/p1']}>
        <Routes><Route path="/projects/:projectId" element={<ProjectDetail />} /></Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByText(/Couldn't check everything waiting on you/)).toBeInTheDocument();
    expect(screen.queryByText('Nothing is waiting on you here.')).toBeNull();
  });

  it('keeps the chosen folders when the selected paired computer is picked again', () => {
    const onChange = vi.fn();
    const pc = { id: 'pc1', name: 'Desk PC', online: true, folders: [{ path: '/a' }, { path: '/b' }] } as unknown as PairedDevice;
    render(
      <ProjectFields value={{ name: 'X', computer: 'pc1', pc_folders: ['/a'] }} onChange={onChange}
        options={{ agents: [], collections: [], devices: [pc] }} section="computer" />,
    );
    fireEvent.click(screen.getByRole('radio', { name: /Desk PC/ }));
    expect(onChange).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('radio', { name: /Shared sandbox/ }));
    expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ computer: 'sandbox', pc_folders: [] }));
  });
});
