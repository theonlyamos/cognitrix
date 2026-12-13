import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, useNavigate } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { ChatMessage } from '@/context/SessionContext';
import Home from './Home';

const harness = vi.hoisted(() => ({
  messages: [] as ChatMessage[],
  onMessage: null as null | ((event: Record<string, unknown>) => void),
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
  agents: [{ id: 'agent-1', name: 'Agent One', llm: { provider: 'openai', model: 'gpt-6.2-sol' } }] as unknown[],
  conversations: [] as Array<{ id: string; title: string; message_count: number; updated_at?: string }>,
}));
const apiPost = vi.hoisted(() => vi.fn().mockResolvedValue({ data: {} }));
const apiGet = vi.hoisted(() => vi.fn());
const apiDelete = vi.hoisted(() => vi.fn().mockResolvedValue({ data: {} }));

vi.mock('@/hooks/useIsPhone', () => ({ useIsPhone: () => true }));
vi.mock('@/lib/api', () => ({ api: { get: apiGet, post: apiPost, delete: apiDelete } }));
vi.mock('@/context/SessionContext', () => ({ useSession: () => ({ ...harness }) }));
// One stable list per conversations array, like a real fetch result.
const chatsCache = new WeakMap<object, unknown[]>();
function allChats() {
  let list = chatsCache.get(harness.conversations);
  if (!list) {
    list = harness.conversations.map((c) => ({ ...c, agent_id: 'agent-1', kind: 'agent' }));
    chatsCache.set(harness.conversations, list);
  }
  return list;
}
vi.mock('@/hooks/useResource', () => ({
  useResource: (path: string | null) => ({
    data: path === '/agents'
      ? harness.agents
      : path?.startsWith('/sessions/agents/')
        ? harness.conversations
        : path === '/sessions/chats'
          ? allChats()
          : [],
    loading: false,
    loadedPath: path,
    refetch: vi.fn(),
  }),
}));
vi.mock('@/hooks/useSSE', () => ({
  useSSE: ({ onMessage }: { onMessage: (event: Record<string, unknown>) => void }) => {
    harness.onMessage = onMessage;
    return { isConnected: true, error: null, reconnect: vi.fn(), streamId: 'stream-1' };
  },
}));

function Nav() {
  useNavigate();
  return null;
}

function renderHome() {
  return render(<MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}><Nav /><Home /></MemoryRouter>);
}



describe('Phone chat box rests as one line and grows on tap', () => {
  beforeEach(() => {
    harness.messages = [];
    harness.conversations = [{ id: 'conversation-1', title: 'Current', message_count: 2 }];
    localStorage.clear();
    localStorage.setItem('selectedAgentId', 'agent-1');
    localStorage.setItem('chatSession:agent-1', 'conversation-1');
    apiGet.mockReset().mockResolvedValue({ data: [] });
  });

  it('rests with only +, text, mic and Send, then opens on focus and closes on a tap outside', async () => {
    renderHome();
    const box = await screen.findByTestId('composer-box');
    expect(box).toHaveAttribute('data-resting', 'true');
    expect(screen.getByTestId('composer-location').className).toContain('!hidden');
    expect(screen.getByRole('button', { name: 'More options' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Send' })).toBeInTheDocument();

    await userEvent.click(screen.getByRole('combobox', { name: 'Message the agent' }));
    expect(box).not.toHaveAttribute('data-resting');
    expect(screen.getByTestId('composer-location').className).not.toContain('!hidden');

    await userEvent.click(document.body);
    expect(box).toHaveAttribute('data-resting', 'true');
  });

  it('stays open while there is text in it', async () => {
    renderHome();
    const box = await screen.findByTestId('composer-box');
    await userEvent.type(screen.getByRole('combobox', { name: 'Message the agent' }), 'draft');
    await userEvent.click(document.body);
    expect(box).not.toHaveAttribute('data-resting');
  });
});
