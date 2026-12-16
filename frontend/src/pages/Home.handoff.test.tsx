import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { ChatMessage, ToolArtifact } from '@/context/SessionContext';
import Home from './Home';

const harness = vi.hoisted(() => ({
  messages: [] as ChatMessage[],
  onMessage: null as null | ((event: Record<string, unknown> & { type: string; artifacts?: ToolArtifact[] }) => void),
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
}));
const CHATS = vi.hoisted(() => [
  { id: 'c1', title: 'Coding session', message_count: 2, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-12-16T10:00:00Z' },
]);
const apiGet = vi.hoisted(() => vi.fn());
const apiPost = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  api: { get: apiGet, post: apiPost, put: vi.fn(), patch: vi.fn(), delete: vi.fn().mockResolvedValue({ data: {} }) },
}));
vi.mock('@/context/SessionContext', () => ({ useSession: () => ({ ...harness }) }));
vi.mock('@/hooks/useResource', () => ({
  useResource: (path: string | null) => ({
    data: path === '/agents' ? [{ id: 'agent-1', name: 'Coder' }]
      : path === '/sessions/chats' || path?.startsWith('/sessions/agents/') ? CHATS : [],
    loading: false,
    loadedPath: path,
    refetch: vi.fn(),
  }),
}));
vi.mock('@/hooks/useSSE', () => ({
  useSSE: ({ onMessage }: { onMessage: (event: { type: string }) => void }) => {
    harness.onMessage = onMessage;
    return { isConnected: true, error: null, reconnect: vi.fn(), streamId: 'stream-1' };
  },
}));

describe('Home header Continue on another machine action', () => {
  beforeEach(() => {
    localStorage.clear();
    localStorage.setItem('selectedAgentId', 'agent-1');
    localStorage.setItem('chatSession:agent-1', 'c1');
    apiGet.mockReset();
    apiPost.mockReset();
    harness.messages = [];
  });

  it('opens the handoff dialog from the chat header when another paired device exists', async () => {
    apiGet.mockImplementation(async (path: string) => {
      if (path === '/devices') {
        return {
          data: {
            grouped: true,
            mine: true,
            devices: [
              { id: 'laptop', name: 'Laptop', this: true, online: true },
              { id: 'desktop', name: 'Workstation', this: false, online: true, supports_calls: true },
            ],
          },
        };
      }
      if (path === '/devices/chats/c1/runs-on') return { data: { runs_on: null, running_on: null } };
      if (path === '/devices/chats/c1/handoff/inspect') {
        return {
          data: {
            session_id: 'c1',
            this_device: { id: 'laptop', name: 'Laptop' },
            devices: [{ id: 'desktop', name: 'Workstation', platform: 'linux', online: true, supports_calls: true }],
            source_candidates: ['/work/app'],
            source: {
              path: '/work/app',
              repo: { name: 'app', origin_url: '', origin_canonical: '', root_commits: ['a'.repeat(40)] },
              branch: 'main',
              head_sha: 'a'.repeat(40),
              base_head_sha: 'a'.repeat(40),
              commit_count: 0,
              commits: [],
              staged: [],
              unstaged: [],
              untracked: [{ path: 'wip.py', size: 10 }],
              excluded_secrets: [],
              include_secrets: false,
              estimated_bytes: 10,
              ready: true,
              blockers: [],
            },
            target_device: 'desktop',
            target: {
              device_id: 'desktop',
              device_name: 'Workstation',
              target: {
                path: '/srv/app',
                exists: true,
                is_git_repo: true,
                clean: true,
                repo_matches: true,
                current_branch: 'main',
                ready: true,
                blockers: [],
              },
              candidates: [],
            },
          },
        };
      }
      return { data: [] };
    });

    render(
      <MemoryRouter initialEntries={['/home']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <Home />
      </MemoryRouter>,
    );

    const button = await screen.findByRole('button', { name: 'Continue on another machine' });
    await userEvent.click(button);

    expect(await screen.findByRole('dialog', { name: 'Continue on another machine' })).toBeInTheDocument();
    expect(await screen.findByText('Branch: main')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Transfer to Workstation' })).toBeEnabled();
  });
});
