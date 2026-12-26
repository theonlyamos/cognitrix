import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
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
const apiPost = vi.hoisted(() => vi.fn().mockResolvedValue({ data: {} }));
const apiGet = vi.hoisted(() => vi.fn().mockResolvedValue({ data: [] }));

vi.mock('@/lib/api', () => ({
  api: { get: apiGet, post: apiPost, delete: vi.fn().mockResolvedValue({ data: {} }) },
}));
vi.mock('@/context/SessionContext', () => ({ useSession: () => ({ ...harness }) }));
vi.mock('@/hooks/useResource', () => ({
  useResource: (path: string | null) => ({
    data: path === '/agents' ? [{ id: 'agent-1', name: 'Agent One' }] : [],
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

function renderHome() {
  return render(
    <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
      <Home />
    </MemoryRouter>,
  );
}

describe('Home explicit execution mode', () => {
  afterEach(() => {
    vi.useRealTimers();
    harness.messages = [];
  });

  beforeEach(() => {
    apiPost.mockReset().mockResolvedValue({ data: {} });
    apiGet.mockReset().mockResolvedValue({ data: [] });
    localStorage.clear();
    localStorage.setItem('selectedAgentId', 'agent-1');
    localStorage.setItem('chatSession:agent-1', '');
  });

  it('quotes text picked in a reply into the next message', async () => {
    harness.messages = [
      { id: 'u1', role: 'user', content: 'Which port?' },
      { id: 'a1', role: 'assistant', content: 'Use port 8080 for the server.' },
    ] as ChatMessage[];
    try {
      const user = userEvent.setup();
      renderHome();
      // Wait for the Markdown view, so the picked text stays on the page.
      await waitFor(() => expect(document.querySelector('[data-reply-source] p')).not.toBeNull());
      const reply = document.querySelector('[data-reply-source] p')!;
      const range = document.createRange();
      range.selectNodeContents(reply);
      window.getSelection()!.removeAllRanges();
      window.getSelection()!.addRange(range);
      fireEvent.pointerUp(document);
      fireEvent.click(await screen.findByRole('button', { name: 'Reply' }));
      expect(await screen.findByRole('button', { name: 'Remove quote' })).toBeInTheDocument();
      await user.type(screen.getByRole('combobox', { name: 'Message the agent' }), 'why this one?{enter}');

      await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/chat', expect.objectContaining({
        message: '> Use port 8080 for the server.\n\nwhy this one?',
      })));
      expect(screen.queryByRole('button', { name: 'Remove quote' })).not.toBeInTheDocument();
    } finally {
      harness.messages = [];
    }
  });

  it('keeps the quote in the box when sending fails', async () => {
    harness.messages = [
      { id: 'a1', role: 'assistant', content: 'Use port 8080 for the server.' },
    ] as ChatMessage[];
    apiPost.mockImplementation((url: string) => (url === '/agents/chat' ? Promise.reject(new Error('down')) : Promise.resolve({ data: {} })));
    try {
      const user = userEvent.setup();
      renderHome();
      await waitFor(() => expect(document.querySelector('[data-reply-source] p')).not.toBeNull());
      const range = document.createRange();
      range.selectNodeContents(document.querySelector('[data-reply-source] p')!);
      window.getSelection()!.removeAllRanges();
      window.getSelection()!.addRange(range);
      fireEvent.pointerUp(document);
      fireEvent.click(await screen.findByRole('button', { name: 'Reply' }));
      await user.type(screen.getByRole('combobox', { name: 'Message the agent' }), 'why?{enter}');

      await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/chat', expect.objectContaining({
        message: '> Use port 8080 for the server.\n\nwhy?',
      })));
      expect(await screen.findByRole('button', { name: 'Remove quote' })).toBeInTheDocument();
      expect(screen.getByRole('combobox', { name: 'Message the agent' })).toHaveValue('why?');
    } finally {
      harness.messages = [];
    }
  });

  it('uses chat mode for Enter', async () => {
    const user = userEvent.setup();
    renderHome();
    await user.type(screen.getByRole('combobox', { name: 'Message the agent' }), 'hello{enter}');

    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/chat', expect.objectContaining({
      message: 'hello',
      execution_mode: 'chat',
    })));
  });

  it('sends the reasoning level picked in the + menu', async () => {
    const user = userEvent.setup();
    renderHome();
    await user.click(screen.getByRole('button', { name: 'More options' }));
    await user.click(screen.getByRole('radio', { name: 'high' }));
    await user.type(screen.getByRole('combobox', { name: 'Message the agent' }), 'think hard{enter}');

    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/chat', expect.objectContaining({
      message: 'think hard',
      reasoning_effort: 'high',
    })));
    expect(localStorage.getItem('chatReasoningEffort')).toBe('high');
  });

  it('uses task mode only for the Run as task action', async () => {
    const user = userEvent.setup();
    renderHome();
    await user.type(screen.getByRole('combobox', { name: 'Message the agent' }), 'prepare a report');
    await user.click(screen.getByRole('button', { name: 'More options' }));
    await user.click(screen.getByRole('menuitem', { name: 'Run as task' }));

    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/chat', expect.objectContaining({
      message: 'prepare a report',
      execution_mode: 'task',
    })));
  });

  it('disables task mode when an attachment is selected', async () => {
    renderHome();
    fireEvent.change(document.querySelector('input[type="file"]')!, {
      target: { files: [new File(['x'], 'note.txt', { type: 'text/plain' })] },
    });

    fireEvent.click(await screen.findByRole('button', { name: 'More options' }));
    expect(await screen.findByRole('menuitem', { name: 'Run as task' })).toBeDisabled();
  });

  it('renders and resolves an interactive question from the chat stream', async () => {
    const user = userEvent.setup();
    renderHome();
    await user.type(screen.getByRole('combobox', { name: 'Message the agent' }), 'Help me choose');
    await user.click(screen.getByRole('button', { name: 'Send' }));

    act(() => harness.onMessage?.({
      type: 'question_request',
      request_id: 'question-1',
      session_id: 'session-1',
      prompt: 'Run this in the background?',
      details: 'You can keep chatting while it runs.',
      options: [
        { id: 'background', label: 'Run in background' },
        { id: 'chat', label: 'Keep in chat' },
      ],
      allow_free_text: false,
      recommended_option_id: 'background',
      auto_submit_seconds: null,
      auto_submit_at: null,
    }));

    await user.click(screen.getByRole('radio', { name: /Run in background/i }));
    await user.click(screen.getByRole('button', { name: 'Submit answer' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/question', {
      request_id: 'question-1',
      action: 'answer',
      answers: [{ question_id: 'q1', option_ids: ['background'] }],
    }));
    expect(screen.queryByRole('group', { name: 'Run this in the background?' })).not.toBeInTheDocument();
  });
  it('answers an open question with words typed in the chat box', async () => {
    const user = userEvent.setup();
    renderHome();
    await user.type(screen.getByRole('combobox', { name: 'Message the agent' }), 'Help me choose');
    await user.click(screen.getByRole('button', { name: 'Send' }));
    act(() => harness.onMessage?.({
      type: 'question_request',
      request_id: 'question-2',
      session_id: 'session-1',
      prompt: 'Which one?',
      options: [{ id: 'a', label: 'A' }, { id: 'b', label: 'B' }],
      allow_free_text: false,
      recommended_option_id: null,
    }));
    const box = await screen.findByRole('combobox', { name: 'Message the agent' });
    expect(box).toHaveAttribute('placeholder', 'Answer above, or type here to reply instead…');
    await user.type(box, 'Neither, try C');
    await user.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/question', {
      request_id: 'question-2',
      action: 'answer',
      text: 'Neither, try C',
    }));
  });

  it('clears the question card and resumes waiting when question_resolved arrives from the server', async () => {
    harness.messages = [{ id: 'u1', role: 'user', content: 'Help me choose' }] as ChatMessage[];
    try {
      const user = userEvent.setup();
      renderHome();
      await user.type(screen.getByRole('combobox', { name: 'Message the agent' }), 'Help me choose');
      await user.click(screen.getByRole('button', { name: 'Send' }));

      act(() => harness.onMessage?.({
        type: 'question_request',
        request_id: 'question-3',
        session_id: 'session-1',
        prompt: 'Pick a default?',
        options: [{ id: 'a', label: 'A' }, { id: 'b', label: 'B' }],
        allow_free_text: false,
        recommended_option_id: 'a',
      }));
      expect(screen.getByRole('group', { name: 'Pick a default?' })).toBeVisible();
      expect(screen.queryByText(/Thinking/i)).not.toBeInTheDocument();

      // Unrelated resolution leaves the active card untouched.
      act(() => harness.onMessage?.({ type: 'question_resolved', request_id: 'other-id', session_id: 'session-1' }));
      expect(screen.getByRole('group', { name: 'Pick a default?' })).toBeVisible();
      expect(screen.queryByText(/Thinking/i)).not.toBeInTheDocument();

      act(() => harness.onMessage?.({ type: 'question_resolved', request_id: 'question-3', session_id: 'session-1' }));
      expect(screen.queryByRole('group', { name: 'Pick a default?' })).not.toBeInTheDocument();
      expect(screen.getByText(/Thinking/i)).toBeVisible();
    } finally {
      harness.messages = [];
    }
  });

  it('forwards auto_submitted on countdown expiry and handles 404 (clears + waits) vs 409 (keeps mounted without waiting)', async () => {
    harness.messages = [{ id: 'u1', role: 'user', content: 'Help me choose' }] as ChatMessage[];
    const user = userEvent.setup();
    renderHome();
    await user.type(screen.getByRole('combobox', { name: 'Message the agent' }), 'Help me choose');
    await user.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/chat', expect.anything()));

    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-07-20T12:00:00Z'));

    // 409 on auto-submit: question is still pending on server -> swallow silently, keep card mounted, do NOT set waiting.
    act(() => harness.onMessage?.({
      type: 'question_request',
      request_id: 'q-auto-409',
      session_id: 'session-1',
      prompt: 'Choose rollout?',
      options: [{ id: 'gradual', label: 'Gradual' }, { id: 'all', label: 'All at once' }],
      allow_free_text: false,
      recommended_option_id: 'gradual',
      auto_submit_seconds: 10,
      auto_submit_at: '2026-07-20T12:00:10Z',
    }));
    expect(screen.getByRole('group', { name: 'Choose rollout?' })).toBeVisible();

    apiPost.mockRejectedValueOnce({ isAxiosError: true, response: { status: 409, data: { detail: 'Timer stopped' } } });
    await act(async () => { vi.advanceTimersByTime(10_000); });
    expect(apiPost).toHaveBeenCalledWith('/agents/question', {
      request_id: 'q-auto-409',
      action: 'answer',
      answers: [{ question_id: 'q1', option_ids: ['gradual'] }],
      auto_submitted: true,
    });
    expect(screen.getByRole('group', { name: 'Choose rollout?' })).toBeVisible();
    expect(screen.queryByText(/Thinking/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/could not be sent/i)).not.toBeInTheDocument();

    // 404 on auto-submit: already resolved on server -> clear card and resume waiting.
    act(() => harness.onMessage?.({
      type: 'question_request',
      request_id: 'q-auto-404',
      session_id: 'session-1',
      prompt: 'Choose region?',
      options: [{ id: 'us', label: 'US' }, { id: 'eu', label: 'EU' }],
      allow_free_text: false,
      recommended_option_id: 'us',
      auto_submit_seconds: 5,
      auto_submit_at: '2026-07-20T12:00:15Z',
    }));
    expect(screen.getByRole('group', { name: 'Choose region?' })).toBeVisible();

    apiPost.mockRejectedValueOnce({ isAxiosError: true, response: { status: 404, data: { detail: 'Not found' } } });
    await act(async () => { vi.advanceTimersByTime(5_000); });
    expect(apiPost).toHaveBeenCalledWith('/agents/question', {
      request_id: 'q-auto-404',
      action: 'answer',
      answers: [{ question_id: 'q1', option_ids: ['us'] }],
      auto_submitted: true,
    });
    expect(screen.queryByRole('group', { name: 'Choose region?' })).not.toBeInTheDocument();
    expect(screen.getByText(/Thinking/i)).toBeVisible();
  });

  it('surfaces errors and keeps the card mounted on manual answer or cancel 404 and 500', async () => {
    const user = userEvent.setup();
    renderHome();
    await user.type(screen.getByRole('combobox', { name: 'Message the agent' }), 'Help me choose');
    await user.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/chat', expect.anything()));

    act(() => harness.onMessage?.({
      type: 'question_request',
      request_id: 'q-manual-err',
      session_id: 'session-1',
      prompt: 'Pick a branch?',
      options: [{ id: 'main', label: 'Main' }, { id: 'dev', label: 'Dev' }],
      allow_free_text: false,
      recommended_option_id: 'main',
    }));

    // Manual answer 404: must NOT swallow; card stays mounted with error.
    apiPost.mockRejectedValueOnce({ isAxiosError: true, response: { status: 404, data: { detail: 'Not found' } } });
    await user.click(screen.getByRole('button', { name: 'Submit answer' }));
    expect(await screen.findByText('Could not send your answer. Try again.')).toBeVisible();
    expect(screen.getByRole('group', { name: 'Pick a branch?' })).toBeVisible();

    // Manual answer 500: must NOT swallow; card stays mounted with error.
    apiPost.mockRejectedValueOnce({ isAxiosError: true, response: { status: 500, data: { detail: 'Server error' } } });
    await user.click(screen.getByRole('button', { name: 'Submit answer' }));
    expect(await screen.findByText('Could not send your answer. Try again.')).toBeVisible();
    expect(screen.getByRole('group', { name: 'Pick a branch?' })).toBeVisible();

    // Cancel 404: must NOT swallow; card stays mounted with cancel error.
    apiPost.mockRejectedValueOnce({ isAxiosError: true, response: { status: 404, data: { detail: 'Not found' } } });
    await user.click(screen.getByRole('button', { name: 'Cancel question' }));
    expect(await screen.findByText('Could not cancel the question. Try again.')).toBeVisible();
    expect(screen.getByRole('group', { name: 'Pick a branch?' })).toBeVisible();

    // Cancel 500: must NOT swallow; card stays mounted with cancel error.
    apiPost.mockRejectedValueOnce({ isAxiosError: true, response: { status: 500, data: { detail: 'Server error' } } });
    await user.click(screen.getByRole('button', { name: 'Cancel question' }));
    expect(await screen.findByText('Could not cancel the question. Try again.')).toBeVisible();
    expect(screen.getByRole('group', { name: 'Pick a branch?' })).toBeVisible();
  });

  it('keeps the card open and only clears the countdown on stop_timer 404 without setting waiting', async () => {
    harness.messages = [{ id: 'u1', role: 'user', content: 'Help me choose' }] as ChatMessage[];
    const user = userEvent.setup();
    renderHome();
    await user.type(screen.getByRole('combobox', { name: 'Message the agent' }), 'Help me choose');
    await user.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/chat', expect.anything()));

    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-07-20T12:00:00Z'));

    act(() => harness.onMessage?.({
      type: 'question_request',
      request_id: 'q-stop-404',
      session_id: 'session-1',
      prompt: 'Deploy now?',
      options: [{ id: 'yes', label: 'Yes' }, { id: 'no', label: 'No' }],
      allow_free_text: false,
      recommended_option_id: 'yes',
      auto_submit_seconds: 30,
      auto_submit_at: '2026-07-20T12:00:30Z',
    }));
    expect(screen.getByRole('timer')).toBeInTheDocument();

    apiPost.mockRejectedValueOnce({ isAxiosError: true, response: { status: 404, data: { detail: 'Timer already stopped' } } });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Stop countdown' }));
    });

    expect(apiPost).toHaveBeenCalledWith('/agents/question', {
      request_id: 'q-stop-404',
      action: 'stop_timer',
    });
    expect(screen.getByRole('group', { name: 'Deploy now?' })).toBeVisible();
    expect(screen.queryByRole('timer')).not.toBeInTheDocument();
    expect(screen.queryByText(/Thinking/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Could not stop the countdown/i)).not.toBeInTheDocument();
  });

  it('does not set waiting on cancel or when questionRef was already cleared before post resolves', async () => {
    harness.messages = [{ id: 'u1', role: 'user', content: 'Help me choose' }] as ChatMessage[];
    const user = userEvent.setup();
    renderHome();
    await user.type(screen.getByRole('combobox', { name: 'Message the agent' }), 'Help me choose');
    await user.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/chat', expect.anything()));

    // Cancel clears the card without setting waiting.
    act(() => harness.onMessage?.({
      type: 'question_request',
      request_id: 'q-cancel',
      session_id: 'session-1',
      prompt: 'Cancel me?',
      options: [{ id: 'a', label: 'A' }],
      allow_free_text: false,
      recommended_option_id: 'a',
    }));
    await user.click(screen.getByRole('button', { name: 'Cancel question' }));
    await waitFor(() => expect(screen.queryByRole('group', { name: 'Cancel me?' })).not.toBeInTheDocument());
    expect(screen.queryByText(/Thinking/i)).not.toBeInTheDocument();

    // Answer resolving AFTER turn_complete already cleared questionRef must NOT call setWaiting(true).
    act(() => harness.onMessage?.({
      type: 'question_request',
      request_id: 'q-stale',
      session_id: 'session-1',
      prompt: 'Stale answer?',
      options: [{ id: 'a', label: 'A' }],
      allow_free_text: false,
      recommended_option_id: 'a',
    }));
    let resolveAnswer!: (v: unknown) => void;
    apiPost.mockImplementationOnce(() => new Promise((resolve) => { resolveAnswer = resolve; }));
    await user.click(screen.getByRole('button', { name: 'Submit answer' }));

    // Turn finishes while POST is in flight, clearing questionRef.
    act(() => harness.onMessage?.({ type: 'turn_complete', session_id: 'session-1' }));
    expect(screen.queryByRole('group', { name: 'Stale answer?' })).not.toBeInTheDocument();
    expect(screen.queryByText(/Thinking/i)).not.toBeInTheDocument();

    await act(async () => { resolveAnswer({ data: {} }); });
    expect(screen.queryByText(/Thinking/i)).not.toBeInTheDocument();
  });
});
