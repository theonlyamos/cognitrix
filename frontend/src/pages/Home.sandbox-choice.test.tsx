import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { memo } from 'react';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { ChatMessage } from '@/context/SessionContext';
import Home from './Home';

const harness = vi.hoisted(() => ({
  messages: [] as ChatMessage[],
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
const rowRenders = vi.hoisted(() => ({ count: 0 }));
const CHATS = vi.hoisted(() => [
  { id: 'c1', title: 'First chat', message_count: 2, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-11-01T10:00:00Z' },
  { id: 'c2', title: 'Second chat', message_count: 2, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-11-02T10:00:00Z' },
]);
const apiGet = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  api: { get: apiGet, post: vi.fn().mockResolvedValue({ data: {} }), delete: vi.fn().mockResolvedValue({ data: {} }) },
}));
vi.mock('@/context/SessionContext', () => ({ useSession: () => ({ ...harness }) }));
vi.mock('@/components/ChatMessageRow', () => ({
  ChatMessageRow: memo(function CountedRow({ message }: { message: ChatMessage }) {
    rowRenders.count += 1;
    return <div>{message.content}</div>;
  }),
}));
vi.mock('@/hooks/useResource', () => ({
  useResource: (path: string | null) => ({
    data: path === '/agents'
      ? [{ id: 'agent-1', name: 'Agent One' }]
      : path === '/sessions/chats' || path?.startsWith('/sessions/agents/') ? CHATS : [],
    loading: false,
    loadedPath: path,
    refetch: vi.fn(),
  }),
}));
const sandbox = vi.hoisted(() => ({ get: vi.fn(), set: vi.fn() }));
vi.mock('@/lib/sandbox', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/sandbox')>(),
  sandboxStatus: () => Promise.resolve({ enabled: true, desktops: [] }),
  getChatSandbox: sandbox.get,
  setChatSandbox: sandbox.set,
}));
vi.mock('@/hooks/useSSE', () => ({
  useSSE: () => ({ isConnected: true, error: null, reconnect: vi.fn(), streamId: 'stream-1' }),
}));


const view = (on: boolean) => ({ run_in_sandbox: on, agent_default: true, effective: on, available: true });

function renderHome(entry: string) {
  return render(
    <MemoryRouter initialEntries={[entry]} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
      <Home />
    </MemoryRouter>,
  );
}

async function sandboxSwitch() {
  const open = screen.queryByRole('menuitemcheckbox', { name: /run in sandbox/i });
  if (open) return open;
  fireEvent.click(await screen.findByRole('button', { name: /more options/i }));
  return screen.findByRole('menuitemcheckbox', { name: /run in sandbox/i });
}

describe('Home Run in sandbox choice', () => {
  beforeEach(() => {
    apiGet.mockReset().mockResolvedValue({ data: [] });
    sandbox.get.mockReset();
    sandbox.set.mockReset();
    localStorage.clear();
    localStorage.setItem('selectedAgentId', 'agent-1');
  });

  it("keeps a toggle's answer over a read that started before it", async () => {
    let answerRead!: (value: unknown) => void;
    sandbox.get.mockImplementation(() => new Promise((resolve) => { answerRead = resolve; }));
    sandbox.set.mockResolvedValue(view(false));
    renderHome('/home?chat=c1');
    await waitFor(() => expect(sandbox.get).toHaveBeenCalledWith('c1'));
    const toggle = await sandboxSwitch();
    // Nothing read yet: the agent's default (on) shows; turning it off saves off.
    await act(async () => { fireEvent.click(toggle); });
    expect(sandbox.set).toHaveBeenCalledWith('c1', false);
    await act(async () => answerRead(view(true)));  // the older read answers last
    expect(await sandboxSwitch()).toHaveAttribute('aria-checked', 'false');
  });

  it('shows the saved choice when the chat opens', async () => {
    sandbox.get.mockResolvedValue(view(false));
    renderHome('/home?chat=c1');
    await waitFor(() => expect(sandbox.get).toHaveBeenCalledWith('c1'));
    expect(await sandboxSwitch()).toHaveAttribute('aria-checked', 'false');
  });
});
