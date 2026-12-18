import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { SessionProvider } from '@/context/SessionContext';
import { requestOpenFile, type FilePreview, type ProducedFileDetails } from '@/lib/producedFiles';
import Home from './Home';

const harness = vi.hoisted(() => ({
  onMessage: null as null | ((event: Record<string, unknown>) => void),
  onRunEvent: null as null | ((event: Record<string, unknown>) => void),
  push: vi.fn(),
}));

const CHATS = vi.hoisted(() => [
  { id: 'c1', title: 'First chat', message_count: 2, kind: 'agent', agent_id: 'agent-1', team_id: null, updated_at: '2026-12-16T08:00:00Z' },
]);

const apiGet = vi.hoisted(() => vi.fn());
const apiPost = vi.hoisted(() => vi.fn());
const apiPatch = vi.hoisted(() => vi.fn());
const apiDelete = vi.hoisted(() => vi.fn());

const fileMocks = vi.hoisted(() => ({
  loadDetails: vi.fn(),
  getPreview: vi.fn(),
}));

vi.mock('@/lib/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  api: { get: apiGet, post: apiPost, patch: apiPatch, delete: apiDelete },
}));

vi.mock('@/lib/producedFiles', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/producedFiles')>(),
  loadDetails: fileMocks.loadDetails,
  getPreview: fileMocks.getPreview,
}));

vi.mock('@/components/MarkdownMessage', () => ({
  default: ({ content }: { content: string }) => <div>{content}</div>,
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

vi.mock('@/hooks/useSSE', () => ({
  useSSE: ({ onMessage }: { onMessage: (event: Record<string, unknown>) => void }) => {
    harness.onMessage = onMessage;
    return { isConnected: true, error: null, reconnect: vi.fn(), streamId: 'stream-1' };
  },
}));

vi.mock('@/hooks/useEventStream', () => ({
  useEventStream: ({ onEvent, enabled }: { onEvent: (frame: { data: Record<string, unknown> }) => void; enabled?: boolean }) => {
    if (enabled) harness.onRunEvent = (data) => onEvent({ data });
    return { isConnected: true, isConnecting: false, error: null, reconnect: vi.fn() };
  },
}));

vi.mock('@/context/NotificationsContext', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/context/NotificationsContext')>(),
  useOptionalNotifications: () => ({ push: harness.push }),
}));

const flushFrame = () => act(async () => { await new Promise((r) => requestAnimationFrame(() => r(null))); });

function renderHome(entry = '/home?chat=c1') {
  return render(
    <MemoryRouter initialEntries={[entry]} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
      <SessionProvider>
        <Home />
      </SessionProvider>
    </MemoryRouter>,
  );
}

function savedChat(entries: Array<{ role: string; type?: string; content: string }>) {
  return {
    data: entries.map((e) => ({ type: 'text', ...e })),
  };
}

function makeCodeFile(): ProducedFileDetails {
  return {
    id: 'file-1',
    name: 'main.py',
    kind: 'code',
    mime_type: 'text/x-python',
    size: 256,
    source: 'sandbox',
    shared: true,
    shown: true,
    created: '2026-12-16T08:00:00Z',
    session_id: 'c1',
    task_id: '',
    agent: { id: 'agent-1', name: 'Agent One' },
    path: '/workspace/main.py',
    available: true,
  };
}

describe('Home Tier 2 Item 7 UX power-ups', () => {
  beforeEach(() => {
    harness.onMessage = null;
    harness.onRunEvent = null;
    harness.push.mockReset();
    apiGet.mockReset().mockResolvedValue({ data: [] });
    apiPost.mockReset().mockResolvedValue({ data: {} });
    apiPatch.mockReset().mockResolvedValue({ data: { status: 'reordered', messages: [] } });
    apiDelete.mockReset().mockResolvedValue({ data: {} });
    fileMocks.loadDetails.mockReset().mockResolvedValue(makeCodeFile());
    fileMocks.getPreview.mockReset().mockResolvedValue({
      kind: 'text',
      text: 'def alpha():\n    return 1\ndef beta():\n    return 2',
    } satisfies FilePreview);
    localStorage.clear();
    localStorage.setItem('selectedAgentId', 'agent-1');
    Element.prototype.scrollTo = vi.fn();
    Element.prototype.scrollIntoView = vi.fn();
    window.getSelection()?.removeAllRanges();
    vi.stubGlobal('IntersectionObserver', class {
      observe() {}
      unobserve() {}
      disconnect() {}
      takeRecords() { return []; }
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('quotes selected lines from FileViewer into composer quote chips and focuses composer', async () => {
    apiGet.mockImplementation((path: string) => Promise.resolve(
      path === '/sessions/c1/chat'
        ? savedChat([{ role: 'user', content: 'hi' }, { role: 'assistant', content: 'Ready.' }])
        : { data: [] },
    ));
    renderHome();
    await waitFor(() => expect(screen.getByText('Ready.')).toBeInTheDocument());

    act(() => { requestOpenFile('file-1'); });
    await waitFor(() => expect(document.querySelector('[data-file-line="2"]')).not.toBeNull());

    const line1 = document.querySelector('[data-file-line="1"] [data-file-line-text]')!.firstChild!;
    const line2 = document.querySelector('[data-file-line="2"] [data-file-line-text]')!.firstChild!;
    const range = document.createRange();
    range.setStart(line1, 0);
    range.setEnd(line2, line2.textContent!.length);
    const sel = window.getSelection()!;
    sel.removeAllRanges();
    sel.addRange(range);
    fireEvent.pointerUp(document);
    await flushFrame();

    fireEvent.click(screen.getByRole('button', { name: 'Quote' }));
    expect(window.getSelection()?.isCollapsed).toBe(true);
    expect(window.getSelection()?.toString()).toBe('');
    await flushFrame();

    const expectedQuote = 'main.py:L1-L2\ndef alpha():\n    return 1';
    expect(screen.getByTitle(expectedQuote, { normalizer: (s) => s })).toBeInTheDocument();
    expect(window.getSelection()?.isCollapsed).toBe(true);
    expect(screen.getByRole('combobox', { name: 'Message the agent' })).toHaveFocus();
  });

  it('reorders queued messages optimistically, rolls back on API failure, and syncs inbox_reordered events', async () => {
    apiGet.mockImplementation((path: string) => Promise.resolve(
      path === '/sessions/c1/chat'
        ? savedChat([{ role: 'user', content: 'start' }, { role: 'assistant', content: 'working' }])
        : { data: [] },
    ));
    let resolvePatch!: (v: unknown) => void;
    apiPatch.mockImplementationOnce(() => new Promise((r) => { resolvePatch = r; }));

    renderHome();
    expect(await screen.findByText('working')).toBeInTheDocument();

    // Put chat in busy state with two waiting messages.
    fireEvent.change(screen.getByRole('combobox', { name: 'Message the agent' }), { target: { value: 'do long work' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    act(() => {
      harness.onMessage!({ type: 'message_queued', session_id: 'c1', id: 'm1', content: 'First follow-up' });
      harness.onMessage!({ type: 'message_queued', session_id: 'c1', id: 'm2', content: 'Second follow-up' });
    });

    const waitingContainer = screen.getByLabelText('Messages waiting for the agent');
    expect(waitingContainer.textContent).toMatch(/First follow-up.*Second follow-up/);

    // Move first item down -> optimistic update immediately, PATCH sent.
    const downButtons = screen.getAllByRole('button', { name: 'Move down' });
    fireEvent.click(downButtons[0]);
    expect(waitingContainer.textContent).toMatch(/Second follow-up.*First follow-up/);
    expect(apiPatch).toHaveBeenCalledWith('/agents/runs/c1/inbox/order', { order: ['m2', 'm1'] });

    await act(async () => {
      resolvePatch({
        data: {
          status: 'reordered',
          messages: [
            { id: 'm2', content: 'Second follow-up' },
            { id: 'm1', content: 'First follow-up' },
          ],
        },
      });
    });
    expect(waitingContainer.textContent).toMatch(/Second follow-up.*First follow-up/);

    // Next reorder fails -> rolls back to ['m2', 'm1'] and shows error.
    apiPatch.mockRejectedValueOnce(new Error('network error'));
    const upButtons = screen.getAllByRole('button', { name: 'Move up' });
    fireEvent.click(upButtons[1]);
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent(/Could not reorder waiting messages/i));
    expect(waitingContainer.textContent).toMatch(/Second follow-up.*First follow-up/);

    // Incoming inbox_reordered WS/SSE event updates queue order.
    act(() => {
      harness.onMessage!({
        type: 'inbox_reordered',
        session_id: 'c1',
        messages: [
          { id: 'm1', content: 'First follow-up' },
          { id: 'm2', content: 'Second follow-up' },
        ],
      });
    });
    expect(waitingContainer.textContent).toMatch(/First follow-up.*Second follow-up/);
  });

  it('syncs inbox_reordered on reattached run event stream', async () => {
    apiGet.mockImplementation((path: string) => Promise.resolve(
      path === '/sessions/c1/chat'
        ? savedChat([{ role: 'user', content: 'start' }, { role: 'assistant', content: 'prior' }])
        : path === '/agents/runs'
          ? {
            data: {
              runs: [{
                run_id: 'r1',
                session_id: 'c1',
                history_len: 2,
                inbox: [
                  { id: 'a', content: 'Alpha queued' },
                  { id: 'b', content: 'Beta queued' },
                ],
              }],
            },
          }
          : { data: [] },
    ));
    renderHome();
    await waitFor(() => expect(harness.onRunEvent).not.toBeNull());
    act(() => harness.onRunEvent!({ type: 'run_attached', session_id: 'c1', run_id: 'r1', prompt: 'run now' }));
    const waitingContainer = screen.getByLabelText('Messages waiting for the agent');
    expect(waitingContainer.textContent).toMatch(/Alpha queued.*Beta queued/);

    act(() => {
      harness.onRunEvent!({
        type: 'inbox_reordered',
        session_id: 'c1',
        messages: [
          { id: 'b', content: 'Beta queued' },
          { id: 'a', content: 'Alpha queued' },
        ],
      });
    });
    expect(waitingContainer.textContent).toMatch(/Beta queued.*Alpha queued/);
  });

  it('stops an active turn on global Esc, respects overlays/menus/modifiers, and never double-fires from composer', async () => {
    apiGet.mockImplementation((path: string) => Promise.resolve(
      path === '/sessions/c1/chat'
        ? savedChat([{ role: 'user', content: 'hi' }, { role: 'assistant', content: 'ready' }])
        : path === '/skills'
          ? { data: [{ name: 'review', description: 'Review code' }] }
          : { data: [] },
    ));
    renderHome();
    expect(await screen.findByText('ready')).toBeInTheDocument();

    // Start an active turn.
    const composer = screen.getByRole('combobox', { name: 'Message the agent' });
    fireEvent.change(composer, { target: { value: 'run task' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/chat', expect.anything()));
    apiPost.mockClear();

    // Blocked by modifiers, repeat, isComposing, and defaultPrevented.
    fireEvent.keyDown(document.body, { key: 'Escape', shiftKey: true });
    fireEvent.keyDown(document.body, { key: 'Escape', ctrlKey: true });
    fireEvent.keyDown(document.body, { key: 'Escape', repeat: true });
    fireEvent.keyDown(document.body, { key: 'Escape', isComposing: true });
    const prevented = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true });
    prevented.preventDefault();
    act(() => { document.body.dispatchEvent(prevented); });
    expect(apiPost).not.toHaveBeenCalled();

    // Blocked when a dialog or aria-modal or menu popover is open.
    const dialog = document.createElement('div');
    dialog.setAttribute('role', 'dialog');
    dialog.setAttribute('aria-modal', 'true');
    document.body.appendChild(dialog);
    fireEvent.keyDown(document.body, { key: 'Escape' });
    expect(apiPost).not.toHaveBeenCalled();
    dialog.remove();

    const menu = document.createElement('div');
    menu.setAttribute('role', 'menu');
    document.body.appendChild(menu);
    fireEvent.keyDown(document.body, { key: 'Escape' });
    expect(apiPost).not.toHaveBeenCalled();
    menu.remove();

    // Blocked when FileViewer is expanded (Esc shrinks fileExpanded instead of stopping).
    act(() => { requestOpenFile('file-1'); });
    const widenBtn = await screen.findByRole('button', { name: 'Widen' });
    fireEvent.click(widenBtn);
    expect(screen.getByRole('button', { name: 'Shrink' })).toBeInTheDocument();
    fireEvent.keyDown(document.body, { key: 'Escape' });
    expect(apiPost).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Widen' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));

    // Blocked when skill slash menu is open (Esc closes menu instead of stopping).
    fireEvent.change(composer, { target: { value: '/rev', selectionStart: 4 } });
    await waitFor(() => expect(screen.getByRole('listbox')).toBeInTheDocument());
    fireEvent.keyDown(composer, { key: 'Escape' });
    expect(apiPost).not.toHaveBeenCalled();
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument();

    // Global Esc from body when busy & no overlay stops the turn once.
    document.body.focus();
    fireEvent.keyDown(document.body, { key: 'Escape' });
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/stop', expect.anything()));
    expect(apiPost.mock.calls.filter(([p]) => p === '/agents/stop')).toHaveLength(1);

    // Finish turn, start a second turn, and test composer Esc does NOT double-fire with global Esc.
    act(() => { harness.onMessage!({ type: 'turn_stopped', session_id: 'c1' }); });
    apiPost.mockClear();
    fireEvent.change(composer, { target: { value: 'second turn' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/chat', expect.anything()));
    apiPost.mockClear();

    composer.focus();
    fireEvent.keyDown(composer, { key: 'Escape' });
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/stop', expect.anything()));
    expect(apiPost.mock.calls.filter(([p]) => p === '/agents/stop')).toHaveLength(1);
  });

  it('does not stop on global Esc from non-composer inputs or while SelectionReply is mounted, while composer and body still stop', async () => {
    apiGet.mockImplementation((path: string) => Promise.resolve(
      path === '/sessions/c1/chat'
        ? savedChat([{ role: 'user', content: 'hi' }, { role: 'assistant', content: 'ready' }])
        : { data: [] },
    ));
    renderHome();
    expect(await screen.findByText('ready')).toBeInTheDocument();

    const composer = screen.getByRole('combobox', { name: 'Message the agent' });
    fireEvent.change(composer, { target: { value: 'run task' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/chat', expect.anything()));
    apiPost.mockClear();

    // Esc inside a non-composer <input> (e.g. sidebar rename input) must not stop the running turn.
    const externalInput = document.createElement('input');
    document.body.appendChild(externalInput);
    externalInput.focus();
    fireEvent.keyDown(externalInput, { key: 'Escape' });
    expect(apiPost).not.toHaveBeenCalled();
    externalInput.remove();

    // Esc while [data-selection-reply] is mounted must not stop the running turn (from body or composer).
    const selectionReply = document.createElement('button');
    selectionReply.setAttribute('data-selection-reply', '');
    document.body.appendChild(selectionReply);
    document.body.focus();
    fireEvent.keyDown(document.body, { key: 'Escape' });
    composer.focus();
    fireEvent.keyDown(composer, { key: 'Escape' });
    expect(apiPost).not.toHaveBeenCalled();
    selectionReply.remove();

    // Esc in composer still stops the running turn once.
    composer.focus();
    fireEvent.keyDown(composer, { key: 'Escape' });
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/stop', expect.anything()));
    expect(apiPost.mock.calls.filter(([p]) => p === '/agents/stop')).toHaveLength(1);

    // Start another turn and verify Esc in a non-interactive area still stops once.
    act(() => { harness.onMessage!({ type: 'turn_stopped', session_id: 'c1' }); });
    apiPost.mockClear();
    fireEvent.change(composer, { target: { value: 'run again' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/chat', expect.anything()));
    apiPost.mockClear();

    const transcript = screen.getByRole('log');
    fireEvent.keyDown(transcript, { key: 'Escape' });
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/agents/stop', expect.anything()));
    expect(apiPost.mock.calls.filter(([p]) => p === '/agents/stop')).toHaveLength(1);
  });

  it('accepts Next step on plain Space when idle at bottom, and blocks when focused, scrolled up, busy, or overlay open', async () => {
    apiGet.mockImplementation((path: string) => Promise.resolve(
      path === '/sessions/c1/chat'
        ? savedChat([
          { role: 'user', content: 'Check tests' },
          { role: 'assistant', content: 'All checks passed.\n\nNext step: Deploy to staging' },
        ])
        : { data: [] },
    ));
    renderHome();
    expect(await screen.findByRole('button', { name: /Deploy to staging/i })).toBeInTheDocument();

    const composer = screen.getByRole('combobox', { name: 'Message the agent' });
    const transcript = screen.getByRole('log');

    // Blocked when typing in textarea (composer).
    composer.focus();
    fireEvent.keyDown(composer, { key: ' ' });
    expect(apiPost).not.toHaveBeenCalled();

    // Blocked when focus is on input, button, link, select, contenteditable, role=textbox, role=button, role=menuitem.
    const probes: HTMLElement[] = [];
    const addProbe = (tag: string, attrs: Record<string, string> = {}) => {
      const el = document.createElement(tag);
      for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
      el.tabIndex = 0;
      document.body.appendChild(el);
      probes.push(el);
      return el;
    };
    const interactiveElements = [
      addProbe('input'),
      addProbe('select'),
      addProbe('button'),
      addProbe('a', { href: '#x' }),
      addProbe('div', { contenteditable: 'true' }),
      addProbe('div', { role: 'textbox' }),
      addProbe('div', { role: 'button' }),
      addProbe('div', { role: 'menuitem' }),
    ];
    for (const el of interactiveElements) {
      el.focus();
      fireEvent.keyDown(el, { key: ' ' });
      expect(apiPost).not.toHaveBeenCalled();
    }
    probes.forEach((p) => p.remove());

    // Blocked on modifiers, repeat, isComposing, defaultPrevented.
    document.body.focus();
    fireEvent.keyDown(document.body, { key: ' ', shiftKey: true });
    fireEvent.keyDown(document.body, { key: ' ', ctrlKey: true });
    fireEvent.keyDown(document.body, { key: ' ', repeat: true });
    fireEvent.keyDown(document.body, { key: ' ', isComposing: true });
    const preventedSpace = new KeyboardEvent('keydown', { key: ' ', bubbles: true, cancelable: true });
    preventedSpace.preventDefault();
    act(() => { document.body.dispatchEvent(preventedSpace); });
    expect(apiPost).not.toHaveBeenCalled();

    // Blocked when a dialog/modal is open.
    const modal = document.createElement('div');
    modal.setAttribute('role', 'dialog');
    modal.setAttribute('aria-modal', 'true');
    document.body.appendChild(modal);
    fireEvent.keyDown(document.body, { key: ' ' });
    expect(apiPost).not.toHaveBeenCalled();
    modal.remove();

    // Blocked when scrolled up away from the bottom.
    Object.defineProperty(transcript, 'scrollHeight', { configurable: true, value: 1200 });
    Object.defineProperty(transcript, 'clientHeight', { configurable: true, value: 400 });
    Object.defineProperty(transcript, 'scrollTop', { configurable: true, writable: true, value: 100 });
    fireEvent.wheel(transcript, { deltaY: -120 });
    fireEvent.scroll(transcript);
    fireEvent.keyDown(document.body, { key: ' ' });
    expect(apiPost).not.toHaveBeenCalled();

    // Scroll back to the bottom -> plain Space prevents default and sends Next step!
    transcript.scrollTop = 790;
    fireEvent.scroll(transcript);
    const spaceEvent = new KeyboardEvent('keydown', { key: ' ', bubbles: true, cancelable: true });
    act(() => { document.body.dispatchEvent(spaceEvent); });
    expect(spaceEvent.defaultPrevented).toBe(true);
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(
      '/agents/chat',
      expect.objectContaining({ message: 'Yes, go ahead: Deploy to staging' }),
    ));

    // While busy (turn now running), another Space does not re-trigger.
    apiPost.mockClear();
    fireEvent.keyDown(document.body, { key: ' ' });
    expect(apiPost).not.toHaveBeenCalled();
  });
});
