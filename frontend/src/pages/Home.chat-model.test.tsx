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



const OPUS = { provider: 'anthropic', model: 'claude-opus-5-5' };

function chatPosts() {
  return apiPost.mock.calls.filter(([path]) => path === '/agents/chat').map(([, body]) => body as Record<string, unknown>);
}

async function send(text: string) {
  await userEvent.type(screen.getByRole('combobox', { name: 'Message the agent' }), text);
  await userEvent.click(screen.getByRole('button', { name: 'Send' }));
}

/** The chat's model as the server has it; ``hold`` keeps the answer back until released. */
function serverModel(value: unknown, hold = false) {
  let release: () => void = () => {};
  const gate = hold ? new Promise<void>((resolve) => { release = resolve; }) : Promise.resolve();
  apiGet.mockReset().mockImplementation(async (path: string) => {
    if (path === '/sessions/conversation-1/model') {
      await gate;
      return { data: { chat_model: value } };
    }
    return { data: [] };
  });
  return () => release();
}

describe('Home chat model follows the chat, not the tab', () => {
  beforeEach(() => {
    harness.messages = [];
    harness.onMessage = null;
    harness.conversations = [{ id: 'conversation-1', title: 'Current', message_count: 2 }];
    localStorage.clear();
    localStorage.setItem('selectedAgentId', 'agent-1');
    localStorage.setItem('chatSession:agent-1', 'conversation-1');
    apiPost.mockClear();
    apiPost.mockResolvedValue({ data: {} });
  });

  it('follows the agent\'s switch and sends no model back with the next message', async () => {
    serverModel({});
    renderHome();
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/sessions/conversation-1/model'));
    act(() => harness.onMessage!({ type: 'chat_model', session_id: 'conversation-1', chat_model: OPUS }));
    expect(JSON.parse(localStorage.getItem('chatModel:conversation-1') || 'null')).toEqual(OPUS);
    await send('next step');
    await waitFor(() => expect(chatPosts()).toHaveLength(1));
    expect(chatPosts()[0]).not.toHaveProperty('model');
  });

  it('never lets an older lookup replace a newer switch', async () => {
    const release = serverModel({}, true);
    renderHome();
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/sessions/conversation-1/model'));
    act(() => harness.onMessage!({ type: 'chat_model', session_id: 'conversation-1', chat_model: OPUS }));
    await act(async () => { release(); await Promise.resolve(); });
    expect(JSON.parse(localStorage.getItem('chatModel:conversation-1') || 'null')).toEqual(OPUS);
  });

  it('sends nothing while the chat\'s model is still being looked up', async () => {
    localStorage.setItem('chatModel:conversation-1', JSON.stringify({ provider: 'openai', model: 'gpt-5.4-mini' }));
    serverModel(OPUS, true);
    renderHome();
    await send('quick');
    await waitFor(() => expect(chatPosts()).toHaveLength(1));
    expect(chatPosts()[0]).not.toHaveProperty('model');
  });

  it('sends a pick the person made once, and an older browser pick once for chats the server never saw', async () => {
    localStorage.setItem('chatModel:conversation-1', JSON.stringify(OPUS));
    serverModel(null);
    renderHome();
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/sessions/conversation-1/model'));
    await act(async () => { await Promise.resolve(); });
    await send('one');
    await waitFor(() => expect(chatPosts()).toHaveLength(1));
    expect(chatPosts()[0].model).toEqual(OPUS);
    act(() => harness.onMessage!({ type: 'turn_complete', session_id: 'conversation-1' }));
    await send('two');
    await waitFor(() => expect(chatPosts()).toHaveLength(2));
    expect(chatPosts()[1]).not.toHaveProperty('model');
  });
});
