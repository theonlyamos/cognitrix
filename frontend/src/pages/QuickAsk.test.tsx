import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mockAgents = vi.hoisted(() => ({
  value: [{ id: 'agent-1', name: 'Assistant' }] as Array<{ id: string; name: string; is_main_assistant?: boolean }>,
}));

vi.mock('@/hooks/useResource', () => ({
  useResource: (path: string | null) => ({
    data: path === '/agents' ? mockAgents.value : [],
    loading: false,
    loadedPath: path,
    error: null,
    refetch: vi.fn(),
  }),
}));

const voice = vi.hoisted(() => ({
  onText: null as null | ((text: string) => void),
  start: vi.fn(async () => undefined),
  cancel: vi.fn(),
  refreshSettings: vi.fn(async () => null),
  status: 'idle' as string,
  needsSetup: false,
}));

// For the tests that run the real useVoiceInput: the settings fetch and the
// recorder underneath it.
const real = vi.hoisted(() => ({
  on: false,
  getVoiceSettings: vi.fn(),
  recorderStart: vi.fn<(opts?: unknown) => Promise<void>>(async () => undefined),
  recorderCancel: vi.fn(),
}));

vi.mock('@/lib/voice', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/voice')>()),
  getVoiceSettings: real.getVoiceSettings,
}));

vi.mock('@/hooks/useVoiceRecorder', async () => {
  const { useState } = await import('react');
  return {
    micErrorMessage: () => 'mic error',
    recordingErrorMessage: () => 'recording error',
    useVoiceRecorder: () => {
      const [state, setState] = useState<'idle' | 'recording'>('idle');
      return {
        state,
        elapsed: 0,
        analyser: null,
        start: async (opts?: unknown) => { await real.recorderStart(opts); setState('recording'); },
        stop: vi.fn(async () => null),
        cancel: () => { real.recorderCancel(); setState('idle'); },
      };
    },
  };
});

vi.mock('@/components/VoiceInput', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/components/VoiceInput')>();
  return {
    Waveform: () => <div data-testid="wave" />,
    useVoiceInput: (opts: Parameters<typeof actual.useVoiceInput>[0]) => {
      // Fixed per test, so the hook order never changes within a render tree.
      if (real.on) return actual.useVoiceInput(opts);
      const { onText } = opts;
      voice.onText = onText;
      return {
        status: voice.status,
        active: voice.status === 'recording',
        elapsed: 0,
        maxSeconds: 600,
        analyser: null,
        error: null,
        needsSetup: voice.needsSetup,
        dismiss: vi.fn(),
        refreshSettings: voice.refreshSettings,
        start: voice.start,
        stop: vi.fn(async () => undefined),
        cancel: voice.cancel,
      };
    },
  };
});

const desktopEvents = vi.hoisted(() => new Map<string, (payload?: unknown) => void>());
const desktopSpies = vi.hoisted(() => ({
  hideQuickAsk: vi.fn(async () => null),
  hideQuickAskAndFocus: vi.fn(async () => null),
  showMain: vi.fn(async () => null),
  fitQuickAsk: vi.fn(async () => null),
}));

vi.mock('@/lib/desktop', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/desktop')>();
  return {
    ...actual,
    desktop: {
      ...actual.desktop,
      hideQuickAsk: desktopSpies.hideQuickAsk,
      hideQuickAskAndFocus: desktopSpies.hideQuickAskAndFocus,
      showMain: desktopSpies.showMain,
      fitQuickAsk: desktopSpies.fitQuickAsk,
    },
    onDesktopEvent: async (event: string, handler: (payload?: unknown) => void) => {
      desktopEvents.set(event, handler);
      return () => desktopEvents.delete(event);
    },
  };
});

import QuickAsk from './QuickAsk';

function sse(...events: Array<[string, Record<string, unknown>]>) {
  const body = events.map(([event, data]) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`).join('');
  return new Response(new ReadableStream({
    start(controller) {
      controller.enqueue(new TextEncoder().encode(body));
      controller.close();
    },
  }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
}

function fetchBody(call: unknown[]): Record<string, unknown> {
  const init = call[1] as RequestInit | undefined;
  return JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>;
}

function setDesktopRuntime(enabled: boolean) {
  const win = window as unknown as { __TAURI_INTERNALS__?: Record<string, unknown> };
  if (enabled) {
    win.__TAURI_INTERNALS__ = {};
    vi.stubGlobal('ResizeObserver', class {
      observe() {}
      unobserve() {}
      disconnect() {}
    });
  } else {
    delete win.__TAURI_INTERNALS__;
  }
}

describe('QuickAsk', () => {
  beforeEach(() => {
    localStorage.clear();
    setDesktopRuntime(false);
    mockAgents.value = [{ id: 'agent-1', name: 'Assistant' }];
    voice.status = 'idle';
    voice.needsSetup = false;
    voice.start.mockClear();
    voice.cancel.mockClear();
    voice.refreshSettings.mockClear();
    real.on = false;
    real.getVoiceSettings.mockReset();
    real.recorderStart.mockClear();
    real.recorderCancel.mockClear();
    desktopEvents.clear();
    desktopSpies.hideQuickAsk.mockClear();
    desktopSpies.hideQuickAskAndFocus.mockClear();
    desktopSpies.showMain.mockClear();
    desktopSpies.fitQuickAsk.mockClear();
  });
  afterEach(() => {
    setDesktopRuntime(false);
    vi.unstubAllGlobals();
  });

  it('opens listening, with a button to switch to the keyboard', async () => {
    render(<QuickAsk />);
    await waitFor(() => expect(voice.start).toHaveBeenCalled());
    expect(screen.queryByRole('textbox')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /type instead/i }));
    expect(screen.getByRole('textbox')).toBeInTheDocument();
    expect(voice.cancel).toHaveBeenCalled();
    expect(localStorage.getItem('quickAskMode')).toBe('keyboard');
  });

  it('remembers the keyboard and does not open the mic', () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    render(<QuickAsk />);
    expect(screen.getByRole('textbox')).toBeInTheDocument();
    expect(voice.start).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: /talk instead/i }));
    expect(screen.queryByRole('textbox')).toBeNull();
    expect(localStorage.getItem('quickAskMode')).toBe('voice');
  });

  it('switches to the keyboard when you start typing, keeping the letter', () => {
    render(<QuickAsk />);
    fireEvent.keyDown(document, { key: 'h' });
    expect(screen.getByRole('textbox')).toHaveValue('h');
  });

  it('asks the agent what was said and shows the answer as a card', async () => {
    const fetchMock = vi.fn(async () => sse(['chunk', { content: 'You have **3** open pull requests.' }]));
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);
    await act(async () => voice.onText?.('How many open PRs?'));
    expect(await screen.findByText('How many open PRs?')).toBeInTheDocument();
    expect(await screen.findByText(/open pull requests/)).toBeInTheDocument();
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toContain('/agents/agent-1/quick-ask');
    const body = JSON.parse(init.body as string);
    expect(body.message).toBe('How many open PRs?');
    expect(body.mode).toBe('fast');
    expect(body.input_source).toBe('voice');
    expect(body.retry_full).toBe(false);
  });

  it('keeps the voice pill and offers setup when speech-to-text is not set up', () => {
    voice.needsSetup = true;
    render(<QuickAsk />);
    expect(screen.queryByRole('textbox')).toBeNull();
    expect(screen.getByRole('button', { name: /set up voice/i })).toBeInTheDocument();
    expect(voice.start).not.toHaveBeenCalled();
  });

  it('starts a new chat when the one it was using is gone', async () => {
    let calls = 0;
    const fetchMock = vi.fn(async (_url: string, init: RequestInit) => {
      calls += 1;
      const sent = JSON.parse(init.body as string);
      if (calls === 1) return sse(['chunk', { content: 'First answer.', session_id: 'old' }]);
      if (sent.session_id === 'old') return new Response(JSON.stringify({ detail: 'Session not found' }), { status: 404 });
      return sse(['chunk', { content: 'Fresh answer.', session_id: 'new' }]);
    });
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);
    await act(async () => voice.onText?.('One'));
    expect(await screen.findByText('First answer.')).toBeInTheDocument();
    await act(async () => voice.onText?.('Two'));
    expect(await screen.findByText('Fresh answer.')).toBeInTheDocument();
    const bodies = fetchMock.mock.calls.map((c) => JSON.parse((c[1] as RequestInit).body as string).session_id);
    expect(bodies).toEqual([null, 'old', null]);
  });

  it('starts a new chat on every Alt+Space, but keeps it for follow-ups', async () => {
    let calls = 0;
    const fetchMock = vi.fn(async () => {
      calls += 1;
      return sse(['chunk', { content: `Answer ${calls}.`, session_id: calls < 3 ? 'first' : 'second' }]);
    });
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);
    await act(async () => voice.onText?.('One'));
    expect(await screen.findByText('Answer 1.')).toBeInTheDocument();
    await act(async () => voice.onText?.('Two'));
    expect(await screen.findByText('Answer 2.')).toBeInTheDocument();
    await act(async () => desktopEvents.get('quick-ask-open')?.());
    expect(screen.queryByText('Answer 1.')).toBeNull();
    await act(async () => voice.onText?.('Three'));
    expect(await screen.findByText('Answer 3.')).toBeInTheDocument();
    await act(async () => voice.onText?.('Four'));
    expect(await screen.findByText('Answer 4.')).toBeInTheDocument();
    const sessions = fetchMock.mock.calls.map((c) => JSON.parse(((c as unknown as [string, RequestInit])[1]).body as string).session_id);
    expect(sessions).toEqual([null, 'first', null, 'second']);
  });

  it('refreshes voice settings when QuickAsk opens or gains focus', async () => {
    render(<QuickAsk />);
    await waitFor(() => expect(desktopEvents.has('quick-ask-open')).toBe(true));
    voice.refreshSettings.mockClear();

    await act(async () => desktopEvents.get('quick-ask-open')?.());
    expect(voice.refreshSettings).toHaveBeenCalledTimes(1);

    act(() => { window.dispatchEvent(new Event('focus')); });
    expect(voice.refreshSettings).toHaveBeenCalledTimes(2);
  });

  it('normalizes object and array detail payloads from HTTP error responses', async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({
        detail: [{ type: 'value_error', loc: ['body', 'message'], msg: 'Value error, Message is too long' }],
      }), { status: 422, headers: { 'Content-Type': 'application/json' } }))
      .mockResolvedValueOnce(new Response(JSON.stringify({
        detail: { message: 'Agent is busy right now.' },
      }), { status: 409, headers: { 'Content-Type': 'application/json' } }))
      .mockResolvedValueOnce(new Response(JSON.stringify({
        detail: { code: 503 },
      }), { status: 503, headers: { 'Content-Type': 'application/json' } }));
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    await act(async () => voice.onText?.('First'));
    expect(await screen.findByRole('alert')).toHaveTextContent('Message is too long');
    expect(screen.queryByText(/\[object Object\]/)).toBeNull();

    await act(async () => voice.onText?.('Second'));
    expect(await screen.findByText('Agent is busy right now.')).toBeInTheDocument();

    await act(async () => voice.onText?.('Third'));
    expect(await screen.findByText(/503/)).toBeInTheDocument();
    expect(screen.queryByText(/\[object Object\]/)).toBeNull();
  });

  it('normalizes object and array detail payloads from SSE error events without crashing React', async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(sse(['error', { detail: [{ msg: 'Value error, Rate limit hit' }] }]))
      .mockResolvedValueOnce(sse(['error', { detail: { message: 'Provider unavailable' } }]))
      .mockResolvedValueOnce(sse(['error', { detail: { code: 99 } }]));
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    await act(async () => voice.onText?.('One'));
    expect(await screen.findByText('Rate limit hit')).toBeInTheDocument();

    await act(async () => voice.onText?.('Two'));
    expect(await screen.findByText('Provider unavailable')).toBeInTheDocument();

    await act(async () => voice.onText?.('Three'));
    expect(await screen.findByText(/Something went wrong/i)).toBeInTheDocument();
    expect(screen.queryByText(/\[object Object\]/)).toBeNull();
  });

  it('handles quick-ask-open computer payload, target window switching, and clearing', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    const fetchMock = vi.fn(async (url: string) => {
      if (url.includes('/computer/quick-targets')) {
        return new Response(JSON.stringify({
          windows: [
            { window_id: 101, app: 'Chrome', title: 'GitHub — PR #366' },
            { window_id: 202, app: 'VS Code', title: 'QuickAsk.tsx' },
          ],
          foreground_window_id: 101,
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return sse(['done', { session_id: 's-comp', escalated: false }]);
    });
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);
    await waitFor(() => expect(desktopEvents.has('quick-ask-open')).toBe(true));

    await act(async () => desktopEvents.get('quick-ask-open')?.({
      mode: 'computer',
      target: { window_id: 101, app: 'Chrome', title: 'GitHub — PR #366' },
    }));

    expect(screen.getByRole('button', { name: /computer mode/i })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByText('Chrome')).toBeInTheDocument();
    expect(screen.getByText('GitHub — PR #366')).toBeInTheDocument();
    expect(screen.getByPlaceholderText('Do in Chrome…')).toBeInTheDocument();

    // Open target window switcher popover and pick VS Code
    fireEvent.click(screen.getByRole('button', { name: /switch target window/i }));
    const listbox = await screen.findByRole('listbox', { name: /open windows/i });
    const vsCodeOption = await within(listbox).findByRole('option', { name: /VS Code/i });
    fireEvent.click(vsCodeOption);
    expect(screen.getByPlaceholderText('Do in VS Code…')).toBeInTheDocument();

    // Submit a command in computer mode
    const input = screen.getByRole('textbox');
    fireEvent.change(input, { target: { value: 'Run tests' } });
    fireEvent.submit(input.closest('form')!);

    await waitFor(() => {
      const quickAskCall = (fetchMock.mock.calls as unknown[][]).find(([u]) => String(u).includes('/quick-ask'));
      expect(quickAskCall).toBeTruthy();
      expect(fetchBody(quickAskCall!)).toMatchObject({
        message: 'Run tests',
        mode: 'computer',
        input_source: 'keyboard',
        target_window: { window_id: 202, app: 'VS Code', title: 'QuickAsk.tsx' },
        retry_full: false,
      });
    });

    // Clearing target window while computerMode is active shows "Pick window"
    fireEvent.click(screen.getByRole('button', { name: /clear target window/i }));
    expect(screen.getByRole('button', { name: /pick window/i })).toBeInTheDocument();

    // Backwards-compatible null payload resets computer mode and target
    await act(async () => desktopEvents.get('quick-ask-open')?.(null));
    expect(screen.getByRole('button', { name: /computer mode/i })).toHaveAttribute('aria-pressed', 'false');
    expect(screen.queryByRole('button', { name: /pick window/i })).toBeNull();
  });

  it('defaults Fast mode ON for main Assistant and OFF for specialist agents', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    mockAgents.value = [
      { id: 'agent-1', name: 'Assistant', is_main_assistant: true },
      { id: 'agent-2', name: 'Coder', is_main_assistant: false },
      { id: 'agent-3', name: 'Researcher' },
    ];
    const fetchMock = vi.fn(async () => sse(['chunk', { content: 'Done.' }], ['done', { session_id: 's1' }]));
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    const fastBtn = screen.getByRole('button', { name: /fast mode/i });
    expect(fastBtn).toHaveAttribute('aria-pressed', 'true');

    // Switch to Coder (explicit is_main_assistant: false) -> Fast defaults OFF
    fireEvent.click(screen.getByRole('button', { name: /change agent/i }));
    fireEvent.click(screen.getByRole('option', { name: 'Coder' }));
    expect(screen.getByRole('button', { name: /fast mode/i })).toHaveAttribute('aria-pressed', 'false');

    const input = screen.getByRole('textbox');
    fireEvent.change(input, { target: { value: 'Fix bug' } });
    fireEvent.submit(input.closest('form')!);
    await screen.findByText('Done.');
    expect(fetchBody(fetchMock.mock.calls[0]).mode).toBe('deep');

    // Switch to Researcher (undefined is_main_assistant, non-Assistant name) -> Fast defaults OFF
    fireEvent.click(screen.getByRole('button', { name: /change agent/i }));
    fireEvent.click(screen.getByRole('option', { name: 'Researcher' }));
    expect(screen.getByRole('button', { name: /fast mode/i })).toHaveAttribute('aria-pressed', 'false');

    // User can manually enable Fast for a specialist agent
    fireEvent.click(screen.getByRole('button', { name: /fast mode/i }));
    expect(screen.getByRole('button', { name: /fast mode/i })).toHaveAttribute('aria-pressed', 'true');
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Quick fact' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    expect(fetchBody(fetchMock.mock.calls[1]).mode).toBe('fast');

    // Switch back to main Assistant -> Fast defaults ON
    fireEvent.click(screen.getByRole('button', { name: /change agent/i }));
    fireEvent.click(screen.getByRole('option', { name: 'Assistant' }));
    expect(screen.getByRole('button', { name: /fast mode/i })).toHaveAttribute('aria-pressed', 'true');
  });

  it('uses name and single-agent fallbacks when is_main_assistant is undefined', () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    mockAgents.value = [{ id: 'agent-solo', name: 'Jarvis' }];
    const { unmount } = render(<QuickAsk />);
    expect(screen.getByRole('button', { name: /fast mode/i })).toHaveAttribute('aria-pressed', 'true');
    unmount();

    mockAgents.value = [
      { id: 'agent-1', name: 'Assistant' },
      { id: 'agent-2', name: 'Designer' },
    ];
    localStorage.setItem('selectedAgentId', 'agent-2');
    render(<QuickAsk />);
    expect(screen.getByRole('button', { name: /fast mode/i })).toHaveAttribute('aria-pressed', 'false');
    fireEvent.click(screen.getByRole('button', { name: /change agent/i }));
    fireEvent.click(screen.getByRole('option', { name: 'Assistant' }));
    expect(screen.getByRole('button', { name: /fast mode/i })).toHaveAttribute('aria-pressed', 'true');
  });

  it('supports Fast toggle button, Computer toggle button, and Alt+S shortcut', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    const fetchMock = vi.fn(async () => sse(['chunk', { content: 'Ok.' }], ['done', { session_id: 's1' }]));
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    const fastBtn = screen.getByRole('button', { name: /fast mode/i });
    const computerBtn = screen.getByRole('button', { name: /computer mode/i });
    expect(fastBtn).toHaveAttribute('aria-pressed', 'true');
    expect(computerBtn).toHaveAttribute('aria-pressed', 'false');

    // Toggle Fast OFF -> sends mode: 'deep'
    fireEvent.click(fastBtn);
    expect(fastBtn).toHaveAttribute('aria-pressed', 'false');
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Deep question' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    await screen.findByText('Ok.');
    expect(fetchBody(fetchMock.mock.calls[0]).mode).toBe('deep');

    // Alt+S toggles Computer mode ON -> shows Pick window & sends mode: 'computer'
    fireEvent.keyDown(document, { key: 's', altKey: true });
    expect(computerBtn).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByRole('button', { name: /pick window/i })).toBeInTheDocument();

    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Click submit' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    expect(fetchBody(fetchMock.mock.calls[1]).mode).toBe('computer');

    // Alt+S toggles Computer mode OFF
    fireEvent.keyDown(document, { key: 's', altKey: true });
    expect(computerBtn).toHaveAttribute('aria-pressed', 'false');
  });

  it('sends /do and /show prefixes and calls hideQuickAskAndFocus on computer_started', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    setDesktopRuntime(true);
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(sse(
        ['computer_started', { session_id: 's-do', run_id: 'r1', window_id: 4242, app: 'Chrome', goal: 'Export CSV', kind: 'do' }],
        ['done', { session_id: 's-do', escalated: false }],
      ))
      .mockResolvedValueOnce(sse(
        ['computer_started', { session_id: 's-show', run_id: 'r2', window_id: 5151, app: 'Settings', goal: 'Webhook settings', kind: 'show' }],
        ['done', { session_id: 's-show', escalated: false }],
      ));
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    fireEvent.change(screen.getByRole('textbox'), { target: { value: '/do Export CSV' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);

    expect(await screen.findByText('Working in Chrome')).toBeInTheDocument();
    expect(screen.getByText('Export CSV')).toBeInTheDocument();
    expect(JSON.parse((fetchMock.mock.calls[0][1] as RequestInit).body as string).mode).toBe('computer');
    expect(desktopSpies.hideQuickAskAndFocus).toHaveBeenCalledWith(4242);

    fireEvent.change(screen.getByRole('textbox'), { target: { value: '/show Where are webhook settings?' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);

    expect(await screen.findByText('Showing in Settings')).toBeInTheDocument();
    expect(JSON.parse((fetchMock.mock.calls[1][1] as RequestInit).body as string).mode).toBe('show');
    expect(desktopSpies.hideQuickAskAndFocus).toHaveBeenCalledWith(5151);
  });

  it('renders upgrading banner and streams inline upgraded answer', async () => {
    const fetchMock = vi.fn(async () => sse(
      ['meta', { session_id: 's-up', mode: 'fast', model: 'claude-haiku-5-5' }],
      ['upgrading', { reason: 'Needs architecture tradeoff analysis', model: 'claude-opus-4-6' }],
      ['chunk', { content: 'Here is the full tradeoff analysis.' }],
      ['done', { session_id: 's-up', escalated: true }],
    ));
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    await act(async () => voice.onText?.('Compare X vs Y architecture'));
    expect(await screen.findByText('Upgraded to claude-opus-4-6')).toBeInTheDocument();
    expect(screen.getByText(/Needs architecture tradeoff analysis/)).toBeInTheDocument();
    expect(screen.getByText('Here is the full tradeoff analysis.')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /deep retry/i })).toBeNull();
  });

  it('renders handoff card with Open live chat and Dismiss actions', async () => {
    setDesktopRuntime(true);
    const fetchMock = vi.fn(async () => sse(
      ['handoff', { session_id: 's-bg', run_id: 'run-9', summary: 'Handed to Assistant in background', agent_name: 'Assistant' }],
      ['done', { session_id: 's-bg', escalated: true }],
    ));
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    await act(async () => voice.onText?.('Audit PR #366 and fix CI'));
    expect(await screen.findByText('Handed to Assistant in background')).toBeInTheDocument();

    const openBtn = screen.getByRole('button', { name: /open live chat \(ctrl\+enter\)/i });
    const dismissBtn = screen.getByRole('button', { name: /dismiss \(esc\)/i });

    fireEvent.click(dismissBtn);
    expect(desktopSpies.hideQuickAsk).toHaveBeenCalledTimes(1);

    fireEvent.click(openBtn);
    expect(localStorage.getItem('chatSession:agent-1')).toBe('s-bg');
    expect(desktopSpies.showMain).toHaveBeenCalledWith('/home');
  });

  it('shows fast badge and supports Deep retry via Shift+Enter and button click', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(sse(
        ['meta', { session_id: 's-fast', mode: 'fast', model: 'claude-haiku-5-5' }],
        ['chunk', { content: 'Quick short answer.' }],
        ['done', { session_id: 's-fast', escalated: false }],
      ))
      .mockResolvedValueOnce(sse(
        ['meta', { session_id: 's-fast', mode: 'deep', model: 'claude-opus-4-6' }],
        ['chunk', { content: 'Thorough deep answer.' }],
        ['done', { session_id: 's-fast', escalated: false }],
      ))
      .mockResolvedValueOnce(sse(
        ['meta', { session_id: 's-fast', mode: 'fast', model: 'gpt-5.4-mini' }],
        ['chunk', { content: 'Second fast answer.' }],
        ['done', { session_id: 's-fast', escalated: false }],
      ))
      .mockResolvedValueOnce(sse(
        ['meta', { session_id: 's-fast', mode: 'deep', model: 'gpt-5.4' }],
        ['chunk', { content: 'Second deep answer.' }],
        ['done', { session_id: 's-fast', escalated: false }],
      ));
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    // First turn: fast answer -> retry via Shift+Enter
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Explain Raft' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    expect(await screen.findByText('Quick short answer.')).toBeInTheDocument();
    expect(screen.getByText('claude-haiku-5-5')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /deep retry/i })).toBeInTheDocument();

    fireEvent.keyDown(document, { key: 'Enter', shiftKey: true });
    expect(await screen.findByText('Thorough deep answer.')).toBeInTheDocument();
    const retryBody = JSON.parse((fetchMock.mock.calls[1][1] as RequestInit).body as string);
    expect(retryBody).toMatchObject({
      message: 'Explain Raft',
      session_id: 's-fast',
      mode: 'deep',
      retry_full: true,
    });
    expect(screen.queryByRole('button', { name: /deep retry/i })).toBeNull();

    // Second turn: fast answer -> retry via clicking Deep retry button
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Explain Paxos' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    expect(await screen.findByText('Second fast answer.')).toBeInTheDocument();
    expect(screen.getByText('gpt-5.4-mini')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /deep retry/i }));
    expect(await screen.findByText('Second deep answer.')).toBeInTheDocument();
    const clickRetryBody = JSON.parse((fetchMock.mock.calls[3][1] as RequestInit).body as string);
    expect(clickRetryBody).toMatchObject({
      message: 'Explain Paxos',
      session_id: 's-fast',
      mode: 'deep',
      retry_full: true,
    });
  });

  describe('with the real voice input', () => {
    const ready = { provider: '', model: '', effective: { provider: 'groq', model: 'w', ready: true }, max_seconds: 600, providers: [] };
    let resolveSettings: (v: unknown) => void = () => undefined;
    beforeEach(() => {
      real.on = true;
      real.getVoiceSettings.mockReturnValue(new Promise((r) => { resolveSettings = r; }));
    });

    it('hiding while voice settings load never opens the mic', async () => {
      render(<QuickAsk />);
      await waitFor(() => expect(desktopEvents.has('quick-ask-hide')).toBe(true));
      await act(async () => desktopEvents.get('quick-ask-hide')?.());
      await act(async () => { resolveSettings(ready); });
      expect(real.recorderStart).not.toHaveBeenCalled();
    });

    it('closing the window while voice settings load never opens the mic', async () => {
      const { unmount } = render(<QuickAsk />);
      await waitFor(() => expect(real.getVoiceSettings).toHaveBeenCalled());
      unmount();
      await act(async () => { resolveSettings(ready); });
      expect(real.recorderStart).not.toHaveBeenCalled();
    });

    it('re-renders while voice settings load start the mic only once', async () => {
      render(<QuickAsk />);
      await waitFor(() => expect(desktopEvents.has('quick-ask-open')).toBe(true));
      act(() => { window.dispatchEvent(new Event('focus')); });
      await act(async () => { resolveSettings(ready); });
      await waitFor(() => expect(real.recorderStart).toHaveBeenCalled());
      expect(real.recorderStart).toHaveBeenCalledTimes(1);
    });
  });
});
