import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import ProjectDetail from './ProjectDetail';

const api = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
}));

const projectApi = vi.hoisted(() => ({
  getProject: vi.fn(),
  listProjects: vi.fn(),
  projectChanges: vi.fn(),
  updateProject: vi.fn(),
  deleteProject: vi.fn(),
  startProjectChat: vi.fn(),
  projectMemory: vi.fn(),
  deleteProjectMemory: vi.fn(),
  approveProjectMemory: vi.fn(),
  addProjectMemory: vi.fn(),
  projectSwatch: () => '#4f46e5',
}));

vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api,
}));

vi.mock('@/lib/projects', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/projects')>()),
  ...projectApi,
}));

vi.mock('@/hooks/useProjectOptions', () => ({
  useProjectOptions: () => ({
    agents: [],
    devices: [],
    loading: false,
    error: '',
    refetch: vi.fn(),
  }),
}));

describe('ProjectDetail embedded tab synchronization', () => {
  beforeEach(() => {
    Object.values(api).forEach((fn) => fn.mockReset());
    Object.values(projectApi).forEach((fn) => {
      if (typeof fn === 'function' && 'mockReset' in fn) fn.mockReset();
    });
    projectApi.getProject.mockResolvedValue({
      id: 'proj-1',
      name: 'Cognitrix',
      description: 'Agent platform',
      instructions: 'Keep it crisp',
      agents: [],
      folders: [],
      pc_folders: [],
      repos: [],
      computer: 'sandbox',
      archived: false,
      chats: [],
    });
    projectApi.projectChanges.mockResolvedValue({
      files: 0,
      added: 0,
      removed: 0,
      chats: [],
    });
    projectApi.projectMemory.mockResolvedValue([]);
    api.get.mockResolvedValue({ data: { pull_requests: [], watch_prs: false, github_connected: false } });
  });

  it('resets back to Overview when an embedded target omits initialTab after an explicit tab', async () => {
    const { rerender } = render(
      <MemoryRouter>
        <ProjectDetail embedded projectId="proj-1" initialTab="settings" />
      </MemoryRouter>,
    );

    const settingsTab = await screen.findByRole('tab', { name: /settings/i });
    expect(settingsTab).toHaveAttribute('aria-selected', 'true');

    rerender(
      <MemoryRouter>
        <ProjectDetail embedded projectId="proj-1" />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByRole('tab', { name: /overview/i })).toHaveAttribute('aria-selected', 'true');
      expect(screen.getByRole('tab', { name: /settings/i })).toHaveAttribute('aria-selected', 'false');
    });
  });
});
