import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ChatMessage } from '@/context/SessionContext';
import { ThreadDoneToast } from '@/components/ThreadDone';
import { dismissDoneToast } from '@/lib/threadDone';
import Home from './Home';

const harness = vi.hoisted(() => ({
  messages: [] as ChatMessage[],
  chats: [
    {
      id: 'c1',
      title: 'Breadcrumb switcher build',
      message_count: 2,
      kind: 'agent' as const,
      agent_id: 'agent-1',
      team_id: null,
      project_id: 'proj-1',
      updated_at: '2026-12-25T08:00:00Z',
      settled: false,
    },
    {
      id: 'c2',
      title: 'Phone drawer targets',
      message_count: 2,
      kind: 'agent' as const,
      agent_id: 'agent-1',
      team_id: null,
      project_id: 'proj-1',
      updated_at: '2026-12-25T07:00:00Z',
      settled: false,
    },
  ],
  projects: [
    {
      id: 'proj-1',
      name: 'Cognitrix',
      description: '',
      instructions: '',
      color: 'green',
      agents: ['agent-1'],
      folders: [],
      knowledge: [],
      computer: null,
      pc_folders: [],
      use_account_memory: true,
      pinned: true,
      archived: false,
      created: '2026-12-01T00:00:00Z',
      updated: '2026-12-25T08:00:00Z',
    },
  ],
}));

const apiGet = vi.hoisted(() => vi.fn());
const apiPost = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  api: { get: apiGet, post: apiPost, put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}));
vi.mock('@/context/SessionContext', () => ({
  useSession: () => ({
    messages: harness.messages,
    addMessage: vi.fn(),
    appendToLastMessage: vi.fn(),
    attachArtifactsToLatestUser: vi.fn(),
    setIsStreaming: vi.fn(),
    addToolCall: vi.fn(),
    resolveToolCall: vi.fn(),
    stopRunningTools: vi.fn(),
    failRunningTools: vi.fn(),
    markTurnDuration: vi.fn(),
    clearMessages: vi.fn(),
    setMessages: vi.fn(),
  }),
}));
vi.mock('@/hooks/useResource', () => ({
  useResource: (path: string | null) => ({
    data: path === '/agents'
      ? [{ id: 'agent-1', name: 'Coder' }]
      : path === '/sessions/chats' || path?.startsWith('/sessions/agents/')
        ? harness.chats
        : [],
    loading: false,
    loadedPath: path,
    refetch: vi.fn(),
    setData: vi.fn(),
  }),
}));
vi.mock('@/hooks/useSSE', () => ({
  useSSE: () => ({ isConnected: true, error: null, reconnect: vi.fn(), streamId: 'stream-1' }),
}));

function LocationProbe() {
  const loc = useLocation();
  return <div data-testid="loc">{loc.pathname}{loc.search}</div>;
}

function renderHome() {
  return render(
    <MemoryRouter initialEntries={['/home?chat=c1']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
      <LocationProbe />
      <Routes>
        <Route path="/home" element={<><Home /><ThreadDoneToast /></>} />
        <Route path="/projects/:id" element={<div>Project overview page</div>} />
      </Routes>
    </MemoryRouter>,
  );
}

describe('Home in-chat project breadcrumb and Done banner integration', () => {
  const originalWidth = window.innerWidth;

  beforeEach(() => {
    Object.defineProperty(window, 'innerWidth', { configurable: true, writable: true, value: 1280 });
    fireEvent(window, new Event('resize'));
    dismissDoneToast();
    localStorage.clear();
    localStorage.setItem('selectedAgentId', 'agent-1');
    localStorage.setItem('chatSession:agent-1', 'c1');
    harness.chats[0].settled = false;
    harness.messages = [
      { id: 'm1', role: 'user', content: 'Hi' },
      { id: 'm2', role: 'assistant', content: 'Hello' },
    ];
    apiPost.mockReset().mockResolvedValue({ data: {} });
    apiGet.mockReset().mockImplementation(async (path: string) => {
      if (path === '/projects') return { data: { projects: harness.projects } };
      if (path === '/projects/proj-1') return { data: harness.projects[0] };
      if (path === '/sessions/c1/chat' || path === '/sessions/c2/chat') {
        return { data: [{ role: 'user', type: 'text', content: 'Hi' }] };
      }
      return { data: [] };
    });
  });

  afterEach(() => {
    Object.defineProperty(window, 'innerWidth', { configurable: true, writable: true, value: originalWidth });
    fireEvent(window, new Event('resize'));
  });

  it('shows the project breadcrumb paired with ✓ Done and switches sibling chats, creates new project chat, and opens project overview', async () => {
    const user = userEvent.setup();
    renderHome();

    const trigger = await screen.findByTestId('project-breadcrumb-trigger');
    expect(trigger).toHaveTextContent('Cognitrix');
    const doneBtn = screen.getByTestId('thread-done-button');
    expect(doneBtn).toBeInTheDocument();

    // Clicking ✓ Done settles the thread and shows the Undo toast; Undo reopens it.
    await user.click(doneBtn);
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/sessions/c1/settle'));
    const toast = await screen.findByTestId('thread-done-toast');
    expect(toast).toHaveTextContent('Marked as done');
    await user.click(within(toast).getByRole('button', { name: 'Undo' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/sessions/c1/reopen'));

    // Open breadcrumb popover and switch to sibling chat c2.
    await user.click(trigger);
    const popover = screen.getByTestId('project-breadcrumb-popover');
    await user.click(within(popover).getByRole('button', { name: /Phone drawer targets/ }));
    await waitFor(() => expect(screen.getByTestId('loc')).toHaveTextContent('/home?chat=c2'));

    // Reopen and navigate to Project Overview.
    await user.click(screen.getByTestId('project-breadcrumb-trigger'));
    await user.click(within(screen.getByTestId('project-breadcrumb-popover')).getByRole('button', { name: 'Project Overview' }));
    expect(await screen.findByText('Project overview page')).toBeInTheDocument();
  });

  it('pairs the Done banner with Reopen and Done button on a settled project chat, and opens the bottom sheet on phone', async () => {
    Object.defineProperty(window, 'innerWidth', { configurable: true, writable: true, value: 390 });
    fireEvent(window, new Event('resize'));
    harness.chats[0].settled = true;
    const user = userEvent.setup();
    renderHome();

    const trigger = await screen.findByTestId('project-breadcrumb-trigger');
    const banner = await screen.findByTestId('thread-done-banner');
    expect(banner).toHaveTextContent('Thread marked as done.');
    expect(screen.getByTestId('thread-done-button')).toHaveTextContent('Reopen');

    // Clicking Reopen on the banner calls /sessions/c1/reopen.
    await user.click(within(banner).getByRole('button', { name: 'Reopen' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/sessions/c1/reopen'));

    // Tapping the 1-tap header breadcrumb on phone opens the bottom sheet switcher.
    await user.click(trigger);
    expect(screen.getByTestId('project-breadcrumb-sheet')).toBeInTheDocument();
    await user.click(within(screen.getByTestId('project-breadcrumb-sheet')).getByRole('button', { name: 'New in Cognitrix' }));
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/projects/proj-1'));
    await waitFor(() => expect(screen.getByRole('heading', { name: 'New chat' })).toBeInTheDocument());
    expect(screen.getByTestId('project-breadcrumb-trigger')).toHaveTextContent('Cognitrix');
  });
});
