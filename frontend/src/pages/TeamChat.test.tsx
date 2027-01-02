import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { chatsEdited } from '@/lib/chatNav';
import { clearCardStateStoreForTests } from '@/lib/cardStateStore';
import { QuickJsWorkerPool, type WorkerLike } from '@/lib/quickjsWorkerPool';
import {
  resetUiBlockRegistryForTest,
  setSharedQuickJsWorkerPoolForTest,
} from '@/lib/uiBlockRegistry';
import type { WorkerRequest } from '@/lib/vdomProtocol';
import { QuickJsSandboxEngine } from '@/workers/quickjsSandboxEngine';
import TeamChat from './TeamChat';
import ChatScreen, { TeamChatLink } from './ChatScreen';

const nodeRequire = createRequire(import.meta.url);
let cachedWasmModule: WebAssembly.Module | null = null;

function createRealQuickJsTestWorker(): WorkerLike {
  if (!cachedWasmModule) {
    const wasmPath = nodeRequire.resolve('@jitl/quickjs-wasmfile-release-sync/wasm');
    cachedWasmModule = new WebAssembly.Module(readFileSync(wasmPath));
  }
  const engine = new QuickJsSandboxEngine({ wasmModule: cachedWasmModule });
  let terminated = false;
  let queue: Promise<void> = Promise.resolve();
  const worker: WorkerLike = {
    onmessage: null,
    onerror: null,
    postMessage(req: WorkerRequest) {
      if (terminated) return;
      queue = queue.then(async () => {
        if (terminated) return;
        const res = await engine.handleRequest(req);
        if (!terminated) worker.onmessage?.({ data: res });
      });
    },
    terminate() {
      terminated = true;
      engine.dispose();
    },
  };
  return worker;
}

const apiGet = vi.hoisted(() => vi.fn());
const apiPost = vi.hoisted(() => vi.fn());
vi.mock('@/lib/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  api: { get: apiGet, post: apiPost, delete: vi.fn().mockResolvedValue({ data: {} }) },
}));
vi.mock('@/pages/Home', () => ({ default: () => <div>one-agent chat</div> }));
type EmitFrame = (frame: { data: Record<string, unknown> }) => void;
const stream = vi.hoisted((): { emit: EmitFrame } => ({ emit: () => {} }));
vi.mock('@/hooks/useEventStream', () => ({
  useEventStream: ({ onEvent }: { onEvent: typeof stream.emit }) => {
    stream.emit = onEvent;
    return { isConnected: true, isConnecting: false, error: null, reconnect: vi.fn() };
  },
}));

function Where() {
  const location = useLocation();
  return <div data-testid="where">{location.search}</div>;
}

function renderTeamChat(search = '?chat=tc1') {
  return render(
    <MemoryRouter initialEntries={[`/teams/team-1/chat${search}`]} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
      <Routes>
        <Route path="/teams/:teamId/chat" element={<><TeamChat /><Where /></>} />
      </Routes>
    </MemoryRouter>,
  );
}

describe('TeamChat and the app sidebar', () => {
  afterEach(() => {
    vi.useRealTimers();
    setSharedQuickJsWorkerPoolForTest(null);
    resetUiBlockRegistryForTest();
    clearCardStateStoreForTests();
  });

  beforeEach(() => {
    Element.prototype.scrollTo = vi.fn();
    apiPost.mockReset().mockResolvedValue({ data: {} });
    apiGet.mockReset().mockImplementation((path: string) => Promise.resolve({
      data: path === '/teams/team-1/chats'
        ? { team: { id: 'team-1', name: 'Launch crew' }, members: [{ id: 'a1', name: 'Writer', handle: 'writer', lead: true }], chats: [{ id: 'tc1', title: 'Plan', message_count: 2 }] }
        : { id: 'tc1', title: 'Plan', message_count: 2, messages: [{ role: 'user', type: 'text', content: 'Draft the launch post' }] },
    }));
  });

  it('shows a rejected approval on its team-chat card until it is resolved', async () => {
    renderTeamChat();
    await screen.findByText('Draft the launch post');
    act(() => stream.emit({ data: {
      type: 'approval_request', request_id: 'pair', tool_name: 'manage_paired_computers',
      risk_level: 'high', always_ask: true,
    } }));
    const detail = 'Sign out and in again on this device, then approve it.';
    apiPost.mockRejectedValueOnce({ isAxiosError: true, response: { status: 409, data: { detail } } });
    const approve = screen.getByRole('button', { name: /^approve$/i });
    fireEvent.click(approve);
    expect(await screen.findByText(detail)).toBeVisible();
    expect(approve).toBeEnabled();

    let rejectApproval!: (reason: unknown) => void;
    apiPost.mockImplementationOnce(() => new Promise((_resolve, reject) => { rejectApproval = reject; }));
    fireEvent.click(approve);
    act(() => stream.emit({ data: { type: 'approval_resolved', request_id: 'pair' } }));
    await act(async () => rejectApproval({ isAxiosError: true, response: { status: 409, data: { detail } } }));
    expect(approve).not.toBeInTheDocument();
    expect(screen.queryByText(detail)).not.toBeInTheDocument();
  });

  it('clears a pending question card when question_resolved matches its request_id', async () => {
    renderTeamChat();
    await screen.findByText('Draft the launch post');
    act(() => stream.emit({ data: {
      type: 'question_request',
      request_id: 'q-team-1',
      prompt: 'Which channel?',
      options: [{ id: 'blog', label: 'Blog' }, { id: 'email', label: 'Email' }],
      allow_free_text: false,
      recommended_option_id: 'blog',
    } }));
    expect(screen.getByRole('group', { name: 'Which channel?' })).toBeVisible();

    act(() => stream.emit({ data: { type: 'question_resolved', request_id: 'other' } }));
    expect(screen.getByRole('group', { name: 'Which channel?' })).toBeVisible();

    act(() => stream.emit({ data: { type: 'question_resolved', request_id: 'q-team-1' } }));
    expect(screen.queryByRole('group', { name: 'Which channel?' })).not.toBeInTheDocument();
  });

  it('clears a pending question card silently on auto-submit 404 and keeps it mounted silently on auto-submit 409', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-07-20T12:00:00Z'));
    renderTeamChat();
    await act(async () => { await Promise.resolve(); });
    expect(screen.getByText('Draft the launch post')).toBeVisible();

    // 409 on auto-submit: question still pending on server -> card stays mounted with no error.
    act(() => stream.emit({ data: {
      type: 'question_request',
      request_id: 'q-team-409',
      prompt: 'Which channel?',
      options: [{ id: 'blog', label: 'Blog' }, { id: 'email', label: 'Email' }],
      allow_free_text: false,
      recommended_option_id: 'blog',
      auto_submit_seconds: 10,
      auto_submit_at: '2026-07-20T12:00:10Z',
    } }));
    expect(screen.getByRole('group', { name: 'Which channel?' })).toBeVisible();

    apiPost.mockRejectedValueOnce({ isAxiosError: true, response: { status: 409, data: { detail: 'Timer stopped' } } });
    await act(async () => { vi.advanceTimersByTime(10_000); });
    expect(apiPost).toHaveBeenCalledWith('/agents/question', {
      request_id: 'q-team-409',
      action: 'answer',
      answers: [{ question_id: 'q1', option_ids: ['blog'] }],
      auto_submitted: true,
    });
    expect(screen.getByRole('group', { name: 'Which channel?' })).toBeVisible();
    expect(screen.queryByText(/could not be sent/i)).not.toBeInTheDocument();

    // 404 on auto-submit: already resolved on server -> card clears silently with no error.
    act(() => stream.emit({ data: {
      type: 'question_request',
      request_id: 'q-team-404',
      prompt: 'Which audience?',
      options: [{ id: 'all', label: 'Everyone' }, { id: 'beta', label: 'Beta' }],
      allow_free_text: false,
      recommended_option_id: 'all',
      auto_submit_seconds: 5,
      auto_submit_at: '2026-07-20T12:00:15Z',
    } }));
    expect(screen.getByRole('group', { name: 'Which audience?' })).toBeVisible();

    apiPost.mockRejectedValueOnce({ isAxiosError: true, response: { status: 404, data: { detail: 'Not found' } } });
    await act(async () => { vi.advanceTimersByTime(5_000); });
    expect(apiPost).toHaveBeenCalledWith('/agents/question', {
      request_id: 'q-team-404',
      action: 'answer',
      answers: [{ question_id: 'q1', option_ids: ['all'] }],
      auto_submitted: true,
    });
    expect(screen.queryByRole('group', { name: 'Which audience?' })).not.toBeInTheDocument();
    expect(screen.queryByText(/could not be sent/i)).not.toBeInTheDocument();
  });

  it('keeps the question card mounted and surfaces error text on manual 404 and 500, and keeps it open on stop_timer 404', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-07-20T12:00:00Z'));
    renderTeamChat();
    await act(async () => { await Promise.resolve(); });
    expect(screen.getByText('Draft the launch post')).toBeVisible();

    act(() => stream.emit({ data: {
      type: 'question_request',
      request_id: 'q-team-manual',
      prompt: 'Which tone?',
      options: [{ id: 'warm', label: 'Warm' }, { id: 'direct', label: 'Direct' }],
      allow_free_text: false,
      recommended_option_id: 'warm',
      auto_submit_seconds: 30,
      auto_submit_at: '2026-07-20T12:00:30Z',
    } }));
    const card = screen.getByRole('group', { name: 'Which tone?' });
    expect(card).toBeVisible();

    // Manual answer 404 -> card stays mounted and shows aria-live error message.
    apiPost.mockRejectedValueOnce({ isAxiosError: true, response: { status: 404, data: { detail: 'Not found' } } });
    await act(async () => {
      fireEvent.click(within(card).getByRole('button', { name: 'Submit answer' }));
    });
    expect(screen.getByRole('group', { name: 'Which tone?' })).toBeVisible();
    const err404 = within(card).getByText('Could not send your answer. Try again.');
    expect(err404).toBeVisible();
    expect(err404).toHaveAttribute('aria-live', 'polite');

    // Manual answer 500 -> card stays mounted and shows aria-live error message.
    apiPost.mockRejectedValueOnce({ isAxiosError: true, response: { status: 500, data: { detail: 'Server error' } } });
    await act(async () => {
      fireEvent.click(within(card).getByRole('button', { name: 'Submit answer' }));
    });
    expect(screen.getByRole('group', { name: 'Which tone?' })).toBeVisible();
    expect(within(card).getByText('Could not send your answer. Try again.')).toBeVisible();

    // stop_timer 404 -> card stays mounted, countdown removed, no error shown.
    apiPost.mockRejectedValueOnce({ isAxiosError: true, response: { status: 404, data: { detail: 'Timer already stopped' } } });
    await act(async () => {
      fireEvent.click(within(card).getByRole('button', { name: 'Stop countdown' }));
    });
    expect(apiPost).toHaveBeenCalledWith('/agents/question', {
      request_id: 'q-team-manual',
      action: 'stop_timer',
    });
    expect(screen.getByRole('group', { name: 'Which tone?' })).toBeVisible();
    expect(within(card).queryByRole('timer')).not.toBeInTheDocument();
    expect(within(card).queryByText(/Could not/i)).not.toBeInTheDocument();
  });

  it('times the first speaker\'s thinking while the next one works', async () => {
    renderTeamChat();
    await screen.findByText('Draft the launch post');
    act(() => {
      stream.emit({ data: { type: 'group_speaker', name: 'Writer' } });
      stream.emit({ data: { type: 'generate', content: '<think>Plan the post' } });
      stream.emit({ data: { type: 'generate', content: '\n</think>\nDraft ready.' } });
      stream.emit({ data: { type: 'thinking_time', ms: 23_000 } });
      stream.emit({ data: { type: 'reply_saved', words: 'Draft ready.', thinking: 'Plan the post', ms: 23_000 } });
      stream.emit({ data: { type: 'group_speaker', name: 'Editor' } });
      stream.emit({ data: { type: 'generate', content: 'Reading it now' } });
    });
    expect(await screen.findByRole('button', { name: /Thought for 23s/ })).toBeVisible();
    expect(screen.getByText('Draft ready.')).toBeVisible();
  });

  it('drops streamed words still waiting when the chat is left, so they never land in the next one', async () => {
    renderTeamChat();
    await screen.findByText('Draft the launch post');
    act(() => {
      stream.emit({ data: { type: 'group_speaker', name: 'Writer' } });
      stream.emit({ data: { type: 'generate', content: 'First words. ' } });
      // Arrives inside the grouping wait, so it is still waiting when the chat is left.
      stream.emit({ data: { type: 'generate', content: 'Leftover words' } });
    });
    expect(screen.getByText(/First words\./)).toBeInTheDocument();
    act(() => chatsEdited({ deletedId: 'tc1' }));
    await waitFor(() => expect(screen.queryByText('Draft the launch post')).not.toBeInTheDocument());
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 150)); });
    expect(screen.queryByText(/Leftover words/)).not.toBeInTheDocument();
  });

  it('leaves the chat on screen when the sidebar deletes it', async () => {
    renderTeamChat();
    expect(await screen.findByText('Draft the launch post')).toBeInTheDocument();
    act(() => chatsEdited({ deletedId: 'tc1' }));
    await waitFor(() => expect(screen.getByTestId('where')).toHaveTextContent(/^$/));
    await waitFor(() => expect(screen.queryByText('Draft the launch post')).not.toBeInTheDocument());
  });

  it('keeps the chat when the sidebar deletes a different one', async () => {
    renderTeamChat();
    expect(await screen.findByText('Draft the launch post')).toBeInTheDocument();
    act(() => chatsEdited({ deletedId: 'other' }));
    expect(screen.getByTestId('where')).toHaveTextContent('?chat=tc1');
  });

  it('opens on the main chat screen and keeps the team in the address', async () => {
    render(
      <MemoryRouter initialEntries={['/teams/team-1/chat?chat=tc1']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <Routes>
          <Route path="/teams/:teamId/chat" element={<TeamChatLink />} />
          <Route path="/home" element={<><ChatScreen /><Where /></>} />
        </Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByText('Draft the launch post')).toBeInTheDocument();
    expect(screen.getByTestId('where')).toHaveTextContent('?team=team-1&chat=tc1');
    expect(screen.getByRole('heading', { level: 1 })).toHaveTextContent('Plan');
    // "New chat" leaves the chat but stays with the team.
    fireEvent.click(screen.getByRole('button', { name: 'New chat' }));
    await waitFor(() => expect(screen.getByTestId('where')).toHaveTextContent(/^\?team=team-1$/));
    expect(await screen.findByRole('heading', { name: 'Talk to the whole team' })).toBeInTheDocument();
    expect(screen.queryByText('one-agent chat')).not.toBeInTheDocument();
  });

  it('shows the one-agent chat when no team is in the address', async () => {
    render(
      <MemoryRouter initialEntries={['/home']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <Routes><Route path="/home" element={<ChatScreen />} /></Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByText('one-agent chat')).toBeInTheDocument();
  });

  it('offers who should answer from the Mention button', async () => {
    renderTeamChat('');
    fireEvent.click(await screen.findByRole('button', { name: /Mention$/ }));
    expect(await screen.findByRole('listbox', { name: 'Mention a teammate' })).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByRole('option', { name: /Writer/ }));
    expect(screen.getByRole('combobox', { name: 'Message the team' })).toHaveValue('@writer ');
  });

  it('sends attached files with the message and lists them on it', async () => {
    URL.createObjectURL = vi.fn(() => 'blob:preview');
    URL.revokeObjectURL = vi.fn();
    apiPost.mockResolvedValue({ data: { session_id: 'tc1', run_id: 'r1' } });
    renderTeamChat();
    await screen.findByText('Draft the launch post');
    const picker = screen.getByLabelText('Attach files', { selector: 'input' });
    const plan = new File(['The code name is Heron.'], 'launch-plan.txt', { type: 'text/plain' });
    const picture = new File([new Uint8Array([137, 80, 78, 71])], 'shapes.png', { type: 'image/png' });
    fireEvent.change(picker, { target: { files: [plan, picture] } });
    expect(await screen.findByText('launch-plan.txt')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Remove shapes.png' }));
    expect(screen.queryByText('shapes.png')).not.toBeInTheDocument();
    // Files alone are enough to send.
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalled());
    const [path, body] = apiPost.mock.calls[0];
    expect(path).toBe('/teams/team-1/chats');
    expect(body).toBeInstanceOf(FormData);
    expect((body as FormData).getAll('files').map((f) => (f as File).name)).toEqual(['launch-plan.txt']);
    const sent = await new Promise<string>((resolve) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result));
      reader.readAsText((body as FormData).get('payload') as Blob);
    });
    expect(JSON.parse(sent)).toEqual({ message: '', session_id: 'tc1' });
    expect(await screen.findByText('📎 launch-plan.txt')).toBeInTheDocument();
  });

  it('refuses a kind of file agents cannot read', async () => {
    renderTeamChat();
    await screen.findByText('Draft the launch post');
    fireEvent.change(screen.getByLabelText('Attach files', { selector: 'input' }), {
      target: { files: [new File(['x'], 'setup.exe', { type: 'application/octet-stream' })] },
    });
    expect(await screen.findByRole('alert')).toBeInTheDocument();
    expect(screen.queryByText('setup.exe')).not.toBeInTheDocument();
  });

  it('shows a saved chat with the names the files had when they were sent', async () => {
    apiGet.mockImplementation((path: string) => Promise.resolve({
      data: path === '/teams/team-1/chats'
        ? { team: { id: 'team-1', name: 'Launch crew' }, members: [{ id: 'a1', name: 'Writer', handle: 'writer', lead: true }], chats: [{ id: 'tc1', title: 'Plan', message_count: 3 }] }
        : { id: 'tc1', title: 'Plan', message_count: 3, messages: [
          { role: 'User', type: 'text', content: 'What is the code name?' },
          { role: 'User', type: 'image', content: '[Current image artifact: img_1]', artifact: { id: 'img_1', mime_type: 'image/png' } },
          { role: 'User', type: 'text', content: '[User uploaded files, readable with your file tools:]\nuploads/tc1/f_abc.txt', attachment_names: ['launch-plan.txt'] },
        ] },
    }));
    renderTeamChat();
    expect(await screen.findByText(/What is the code name\?\s+📎 launch-plan\.txt/)).toBeInTheDocument();
    expect(screen.queryByText(/f_abc/)).not.toBeInTheDocument();
    expect(screen.queryByText(/readable with your file tools/)).not.toBeInTheDocument();
  });

  it('preserves popout=1 across TeamChatLink redirects, new team chats, and switching to a 1:1 chat', async () => {
    render(
      <MemoryRouter initialEntries={['/teams/team-1/chat?chat=tc1&popout=1']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <Routes>
          <Route path="/teams/:teamId/chat" element={<TeamChatLink />} />
          <Route path="/home" element={<><ChatScreen /><Where /></>} />
        </Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByText('Draft the launch post')).toBeInTheDocument();
    expect(screen.getByTestId('where')).toHaveTextContent('?team=team-1&chat=tc1&popout=1');

    // "New chat" drops chat id but keeps team and popout=1.
    fireEvent.click(screen.getByRole('button', { name: 'New chat' }));
    await waitFor(() => expect(screen.getByTestId('where')).toHaveTextContent('?team=team-1&popout=1'));

    // Switching to a one-to-one chat keeps popout=1.
    fireEvent.click(await screen.findByRole('button', { name: 'Start a chat with an agent' }));
    await waitFor(() => expect(screen.getByTestId('where')).toHaveTextContent('?new=1&popout=1'));
  });

  it('renders Tier2ApprovalCard for app_control approvals without bypass buttons or nested alert/fieldset', async () => {
    renderTeamChat();
    await screen.findByText('Draft the launch post');

    act(() => stream.emit({
      data: {
        type: 'approval_request',
        request_id: 'req-team-t2',
        tool_name: 'manage_settings',
        categories: ['app_control'],
        risk_level: 'high',
        details: 'Scope: assistant; quiet_hours: off -> 22:00-07:00',
        params: { section: 'assistant', before: 'off', after: '22:00-07:00' },
        full_shell: true,
        always: { kind: 'tool', label: 'manage_settings' },
      },
    }));

    const heading = await screen.findByText('TIER 2 · PERSON-ONLY APPROVAL');
    const card = heading.closest('[data-tier="2"]') as HTMLElement;
    expect(card).not.toBeNull();
    expect(card.closest('fieldset')).toBeNull();
    expect(card.parentElement?.closest('[role="alert"]')).toBeNull();

    expect(within(card).getByRole('button', { name: 'Approve once' })).toBeInTheDocument();
    expect(within(card).getByRole('button', { name: 'Deny' })).toBeInTheDocument();
    expect(within(card).queryByRole('button', { name: /Approve for session/i })).not.toBeInTheDocument();
    expect(within(card).queryByRole('button', { name: /Always allow/i })).not.toBeInTheDocument();
    expect(within(card).queryByRole('button', { name: /Allow all commands/i })).not.toBeInTheDocument();

    const detail = 'Re-authenticate before approving.';
    apiPost.mockRejectedValueOnce({ isAxiosError: true, response: { status: 409, data: { detail } } });
    fireEvent.click(within(card).getByRole('button', { name: 'Approve once' }));
    expect(await screen.findByText(detail)).toBeVisible();
    expect(screen.getAllByText(detail)).toHaveLength(1);

    fireEvent.click(within(card).getByRole('button', { name: 'Approve once' }));
    await waitFor(() => {
      expect(apiPost).toHaveBeenLastCalledWith('/agents/approval', {
        request_id: 'req-team-t2',
        approved: true,
        remember: false,
      });
    });
  });

  it('resets live gist, steps, preview, and previewDismissed across group_speaker handoffs', async () => {
    renderTeamChat();
    await screen.findByText('Draft the launch post');

    act(() => {
      stream.emit({ data: { type: 'run_attached', run_id: 'r1' } });
      stream.emit({ data: { type: 'group_speaker', name: 'Writer' } });
      stream.emit({ data: { type: 'tool', tool_name: 'click_in_window', tool_call_id: 't1', status: 'started' } });
      stream.emit({ data: { type: 'run_gist', gist: 'Writer inspecting Chrome' } });
      stream.emit({ data: { type: 'run_steps', steps: [{ title: 'Writer step', status: 'in_progress' }] } });
      stream.emit({
        data: {
          type: 'run_preview',
          window_id: 1,
          window_label: 'Chrome',
          image: 'data:image/png;base64,AAAA',
        },
      });
    });

    expect(screen.getByText(/Writer inspecting Chrome/)).toBeInTheDocument();
    expect(screen.getByText('Writer step')).toBeInTheDocument();
    expect(screen.getByRole('img', { name: 'Chrome' })).toBeInTheDocument();

    // Dismiss Agent A's preview so we also verify previewDismissed resets on handoff.
    fireEvent.click(screen.getByRole('button', { name: /Dismiss preview/i }));
    expect(screen.queryByRole('img', { name: 'Chrome' })).not.toBeInTheDocument();

    // Hand off to Agent B: Agent A's live activity must not bleed over.
    act(() => {
      stream.emit({ data: { type: 'tool', tool_name: 'click_in_window', tool_call_id: 't1', status: 'done', result: 'ok' } });
      stream.emit({ data: { type: 'group_speaker', name: 'Editor' } });
    });

    expect(screen.queryByText(/Writer inspecting Chrome/)).not.toBeInTheDocument();
    expect(screen.queryByText('Writer step')).not.toBeInTheDocument();

    // Agent B emits its own preview: it must render (previewDismissed was cleared).
    act(() => {
      stream.emit({
        data: {
          type: 'run_preview',
          window_id: 2,
          window_label: 'Editor App',
          image: 'data:image/png;base64,BBBB',
        },
      });
    });
    expect(screen.getByRole('img', { name: 'Editor App' })).toBeInTheDocument();
  });

  it('passes plain: false through reply_saved so legacy inline reasoning remains folded', async () => {
    const { container } = renderTeamChat();
    await screen.findByText('Draft the launch post');

    act(() => {
      stream.emit({ data: { type: 'group_speaker', name: 'Writer' } });
      stream.emit({
        data: {
          type: 'reply_saved',
          words: '<think>**Drafting**\nHidden draft reasoning</think>\nPublished copy.',
          plain: false,
        },
      });
    });

    expect(screen.getByText('Published copy.')).toBeVisible();
    expect(screen.queryByText(/Hidden draft reasoning/)).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Thought it through/i })).toBeVisible();
    expect(container.querySelector('[data-reply-source]')?.textContent).not.toContain('<think>');
  });

  it('handles live ui_block_patch, ui_hydrate, ui_block_fallback, and reply_saved ui_blocks across speakers', async () => {
    const pool = new QuickJsWorkerPool({
      workerFactory: createRealQuickJsTestWorker,
    });
    setSharedQuickJsWorkerPoolForTest(pool);

    const writerSource = `
      export default function RevenueChart() {
        const rev = useHydration("tc_rev");
        const total = rev && rev.data && rev.data.data ? rev.data.data.total : rev.status;
        return <Metric label="Writer Total" value={String(total)} />;
      }
    `;
    const editorSource = `
      export default function EditorCard() {
        return <Metric label="Editor Verdict" value="Approved" />;
      }
    `;

    try {
      renderTeamChat();
      await screen.findByText('Draft the launch post');

      act(() => {
        stream.emit({ data: { type: 'run_attached', run_id: 'r-ui' } });
        stream.emit({ data: { type: 'group_speaker', name: 'Writer' } });
        stream.emit({
          data: {
            type: 'generate',
            content: [
              '```cognitrix-ui id="summary" title="Writer Summary"',
              writerSource,
              '```',
              '```cognitrix-ui id="blocked"',
              'export default () => <Metric label="BLOCKED_EXEC" value="1" />;',
              '```',
            ].join('\n'),
          },
        });
        stream.emit({
          data: {
            type: 'ui_block_patch',
            session_id: 'tc1',
            block_id: 'summary',
            title: 'Writer Summary',
            source: writerSource,
            rev: 1,
            complete: true,
            turn_id: 'turn-w1',
          },
        });
        stream.emit({
          data: {
            type: 'ui_hydrate',
            session_id: 'tc1',
            block_id: 'summary',
            turn_id: 'turn-w1',
            node_id: 'tc_rev',
            status: 'ready',
            data: { data: { total: 420 } },
          },
        });
        stream.emit({
          data: {
            type: 'ui_block_fallback',
            session_id: 'tc1',
            block_id: 'blocked',
            turn_id: 'turn-w1',
            reason: 'Rejected by validator',
            markdown_fallback: 'Safe fallback table',
          },
        });
        stream.emit({
          data: {
            type: 'reply_saved',
            session_id: 'tc1',
            words: [
              '```cognitrix-ui id="summary" title="Writer Summary"',
              writerSource,
              '```',
              '```cognitrix-ui id="blocked"',
              'export default () => <Metric label="BLOCKED_EXEC" value="1" />;',
              '```',
            ].join('\n'),
            ui_blocks: [
              {
                block_id: 'summary',
                title: 'Writer Summary',
                source: writerSource,
                rev: 1,
                complete: true,
                turn_id: 'turn-w1',
                hydrations: {
                  tc_rev: { node_id: 'tc_rev', status: 'ready', data: { data: { total: 420 } } },
                },
              },
              {
                block_id: 'blocked',
                source: '',
                rev: 1,
                complete: true,
                status: 'fallback',
                reason: 'Rejected by validator',
                markdown_fallback: 'Safe fallback table',
                turn_id: 'turn-w1',
              },
            ],
          },
        });
      });

      await waitFor(() => {
        expect(screen.getByText('Writer Total')).toBeInTheDocument();
        expect(screen.getByText('420')).toBeInTheDocument();
      });
      expect(screen.getByText('Safe fallback table')).toBeInTheDocument();
      expect(screen.queryByText('BLOCKED_EXEC')).not.toBeInTheDocument();

      // Second speaker emits a block with the SAME block_id ("summary"): must not clobber Writer's block.
      act(() => {
        stream.emit({ data: { type: 'group_speaker', name: 'Editor' } });
        stream.emit({
          data: {
            type: 'generate',
            content: '```cognitrix-ui id="summary" title="Editor Summary"\n' + editorSource + '\n```',
          },
        });
        stream.emit({
          data: {
            type: 'ui_block_patch',
            session_id: 'tc1',
            block_id: 'summary',
            title: 'Editor Summary',
            source: editorSource,
            rev: 1,
            complete: true,
            turn_id: 'turn-e1',
          },
        });
      });

      await waitFor(() => {
        expect(screen.getByText('Editor Verdict')).toBeInTheDocument();
        expect(screen.getByText('Approved')).toBeInTheDocument();
      });
      expect(screen.getByText('Writer Total')).toBeInTheDocument();
      expect(screen.getByText('420')).toBeInTheDocument();
    } finally {
      pool.dispose();
    }
  });

  it('renders persisted ui_blocks and hydrates session card states when opening a saved team chat', async () => {
    const pool = new QuickJsWorkerPool({
      workerFactory: createRealQuickJsTestWorker,
    });
    setSharedQuickJsWorkerPoolForTest(pool);

    const savedSource = `
      export default function SavedMetric() {
        const hydrated = useHydration("n1");
        const val = hydrated && hydrated.data && hydrated.data.data ? hydrated.data.data.score : hydrated.status;
        return <Metric label="Saved Score" value={String(val)} />;
      }
    `;

    apiGet.mockImplementation((path: string) => {
      if (path === '/teams/team-1/chats') {
        return Promise.resolve({
          data: {
            team: { id: 'team-1', name: 'Launch crew' },
            members: [{ id: 'a1', name: 'Writer', handle: 'writer', lead: true }],
            chats: [{ id: 'tc1', title: 'Plan', message_count: 2 }],
          },
        });
      }
      if (path === '/sessions/tc1/cards/state') {
        return Promise.resolve({ data: { states: {} } });
      }
      return Promise.resolve({
        data: {
          id: 'tc1',
          title: 'Plan',
          message_count: 2,
          messages: [
            { role: 'user', type: 'text', content: 'Show the score' },
            {
              role: 'assistant',
              type: 'text',
              speaker: 'Writer',
              content: '```cognitrix-ui id="score"\n' + savedSource + '\n```',
              ui_blocks: [
                {
                  block_id: 'score',
                  title: 'Score',
                  source: savedSource,
                  rev: 1,
                  complete: true,
                  turn_id: 't-saved',
                  hydrations: {
                    n1: { node_id: 'n1', status: 'ready', data: { data: { score: 99 } } },
                  },
                },
              ],
            },
          ],
        },
      });
    });

    try {
      renderTeamChat();
      await waitFor(() => {
        expect(screen.getByText('Saved Score')).toBeInTheDocument();
        expect(screen.getByText('99')).toBeInTheDocument();
      });
      expect(apiGet).toHaveBeenCalledWith('/sessions/tc1/cards/state');
    } finally {
      pool.dispose();
    }
  });

  it('routes Stage card/widget actions dispatched via requestCardAction to the team chat', async () => {
    const { requestCardAction } = await import('@/lib/cards');
    apiPost.mockResolvedValueOnce({ data: { session_id: 'tc1', run_id: 'run-stage-1' } });

    renderTeamChat();
    await screen.findByText('Draft the launch post');

    let resultPromise: Promise<boolean> | null = null;
    await act(async () => {
      resultPromise = requestCardAction('Approve launch copy');
      await resultPromise;
    });

    expect(resultPromise).not.toBeNull();
    await expect(resultPromise).resolves.toBe(true);
    expect(apiPost).toHaveBeenCalledWith('/teams/team-1/chats', {
      message: 'Approve launch copy',
      session_id: 'tc1',
    });

    // While the team run is in progress, further card actions return false and do not double-post.
    let busyResult: Promise<boolean> | null = null;
    await act(async () => {
      busyResult = requestCardAction('Duplicate click');
      await busyResult;
    });
    expect(busyResult).not.toBeNull();
    await expect(busyResult).resolves.toBe(false);
    expect(apiPost).toHaveBeenCalledTimes(1);
  });

  it('registers the active team session with Stage so sessionless Stage widget links restore after reload', async () => {
    const { StageProvider } = await import('@/context/StageContext');
    const { InteractiveStageView } = await import('@/components/stage/InteractiveStageView');

    const pool = new QuickJsWorkerPool({
      workerFactory: createRealQuickJsTestWorker,
    });
    setSharedQuickJsWorkerPoolForTest(pool);

    const savedSource = `
      export default function StageScore() {
        return <Metric label="Stage Restored Score" value="77" />;
      }
    `;

    let resolveChat!: (value: unknown) => void;
    const pendingChat = new Promise((resolve) => {
      resolveChat = resolve;
    });

    apiGet.mockImplementation((path: string) => {
      if (path === '/teams/team-1/chats') {
        return Promise.resolve({
          data: {
            team: { id: 'team-1', name: 'Launch crew' },
            members: [{ id: 'a1', name: 'Writer', handle: 'writer', lead: true }],
            chats: [{ id: 'tc1', title: 'Plan', message_count: 2 }],
          },
        });
      }
      if (path === '/sessions/tc1/cards/state') {
        return Promise.resolve({ data: { states: {} } });
      }
      if (path === '/teams/team-1/chats/tc1') {
        return pendingChat;
      }
      return Promise.resolve({ data: {} });
    });

    try {
      render(
        <MemoryRouter
          initialEntries={['/home?team=team-1&chat=tc1']}
          future={{ v7_relativeSplatPath: true, v7_startTransition: true }}
        >
          <StageProvider disabled>
            <Routes>
              <Route
                path="/home"
                element={(
                  <>
                    <TeamChat teamId="team-1" />
                    <div data-testid="stage-host">
                      <InteractiveStageView
                        target={{
                          kind: 'interactive',
                          uiBlockId: 'score',
                          uiBlockScope: 't-stage',
                          title: 'Score',
                        }}
                      />
                    </div>
                  </>
                )}
              />
            </Routes>
          </StageProvider>
        </MemoryRouter>,
      );

      const stageHost = screen.getByTestId('stage-host');
      await waitFor(() => {
        expect(within(stageHost).getByTestId('interactive-stage-loading')).toBeInTheDocument();
      });

      await act(async () => {
        resolveChat({
          data: {
            id: 'tc1',
            title: 'Plan',
            message_count: 2,
            messages: [
              { role: 'user', type: 'text', content: 'Show the score' },
              {
                role: 'assistant',
                type: 'text',
                speaker: 'Writer',
                content: '```cognitrix-ui id="score"\n' + savedSource + '\n```',
                ui_blocks: [
                  {
                    block_id: 'score',
                    title: 'Score',
                    source: savedSource,
                    rev: 1,
                    complete: true,
                    turn_id: 't-stage',
                    hydrations: {},
                  },
                ],
              },
            ],
          },
        });
        await pendingChat;
      });

      await waitFor(() => {
        expect(within(stageHost).getByText('Stage Restored Score')).toBeInTheDocument();
        expect(within(stageHost).getByText('77')).toBeInTheDocument();
      });
      expect(within(stageHost).queryByTestId('interactive-stage-empty')).not.toBeInTheDocument();
    } finally {
      pool.dispose();
    }
  });
});
