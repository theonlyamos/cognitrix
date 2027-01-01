import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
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
const desktopEventControl = vi.hoisted(() => ({
  deferNext: false,
  pendingResolvers: [] as Array<() => void>,
  unsubscribed: [] as string[],
}));
const desktopSpies = vi.hoisted(() => ({
  hideQuickAsk: vi.fn(async () => null),
  hideQuickAskAndFocus: vi.fn<(...args: unknown[]) => Promise<boolean | null>>(async () => true),
  takeQuickAskOpen: vi.fn<() => Promise<unknown>>(async () => null),
  setQuickAskMode: vi.fn<(computerMode: boolean) => Promise<null>>(async () => null),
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
      takeQuickAskOpen: desktopSpies.takeQuickAskOpen,
      setQuickAskMode: desktopSpies.setQuickAskMode,
      showMain: desktopSpies.showMain,
      fitQuickAsk: desktopSpies.fitQuickAsk,
    },
    onDesktopEvent: (event: string, handler: (payload?: unknown) => void) => {
      const register = () => {
        desktopEvents.set(event, handler);
        return () => {
          desktopEventControl.unsubscribed.push(event);
          if (desktopEvents.get(event) === handler) desktopEvents.delete(event);
        };
      };
      if (desktopEventControl.deferNext) {
        return new Promise<() => void>((resolve) => {
          desktopEventControl.pendingResolvers.push(() => resolve(register()));
        });
      }
      return Promise.resolve(register());
    },
  };
});

import QuickAsk from './QuickAsk';
import { ACTIVE_VIEW_STORAGE_KEY } from '@/context/ActiveViewContext';
import { getShellMode, setShellMode } from '@/lib/uiMode';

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
    desktopEventControl.deferNext = false;
    desktopEventControl.pendingResolvers.length = 0;
    desktopEventControl.unsubscribed.length = 0;
    desktopSpies.hideQuickAsk.mockReset().mockResolvedValue(null);
    desktopSpies.hideQuickAskAndFocus.mockReset().mockResolvedValue(true);
    desktopSpies.takeQuickAskOpen.mockReset().mockResolvedValue(null);
    desktopSpies.setQuickAskMode.mockReset().mockResolvedValue(null);
    desktopSpies.showMain.mockReset().mockResolvedValue(null);
    desktopSpies.fitQuickAsk.mockReset().mockResolvedValue(null);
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

  it('defaults to text mode when speech-to-text is not set up and offers setup if user taps mic', () => {
    voice.needsSetup = true;
    render(<QuickAsk />);
    expect(screen.getByRole('textbox')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /set up voice/i })).toBeNull();
    expect(voice.start).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: /talk instead/i }));
    expect(screen.getByRole('button', { name: /set up voice/i })).toBeInTheDocument();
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
    let askCall = 0;
    const fetchMock = vi.fn(async (url: string, _init?: RequestInit) => {
      if (String(url).endsWith('/quick-ask/warm')) return new Response(null, { status: 204 });
      askCall += 1;
      if (askCall === 1) {
        return sse(
          ['computer_started', { session_id: 's-do', run_id: 'r1', window_id: 4242, app: 'Chrome', goal: 'Export CSV', kind: 'do' }],
          ['done', { session_id: 's-do', escalated: false }],
        );
      }
      return sse(
        ['computer_started', { session_id: 's-show', run_id: 'r2', window_id: 5151, app: 'Settings', goal: 'Webhook settings', kind: 'show' }],
        ['done', { session_id: 's-show', escalated: false }],
      );
    });
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    fireEvent.change(screen.getByRole('textbox'), { target: { value: '/do Export CSV' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);

    expect(await screen.findByText('Working in Chrome')).toBeInTheDocument();
    expect(screen.getByText('Export CSV')).toBeInTheDocument();
    const askCalls1 = fetchMock.mock.calls.filter(([u]) => String(u).endsWith('/quick-ask'));
    expect(fetchBody(askCalls1[0]).mode).toBe('computer');
    expect(desktopSpies.hideQuickAskAndFocus).toHaveBeenCalledWith(4242);

    fireEvent.change(screen.getByRole('textbox'), { target: { value: '/show Where are webhook settings?' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);

    expect(await screen.findByText('Showing in Settings')).toBeInTheDocument();
    const askCalls2 = fetchMock.mock.calls.filter(([u]) => String(u).endsWith('/quick-ask'));
    expect(fetchBody(askCalls2[1]).mode).toBe('show');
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

  it('parses SSE events when CRLF splits across chunks, handles lone CR, and flushes EOF blocks', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    const chunks = [
      'event: chunk\r\ndata: {"content":"Hello "}\r\n\r',
      '\nevent: chunk\rdata: {"content":"from "}\r\r',
      'event: chunk\r\ndata: {"content":"EOF!"}',
    ];
    const fetchMock = vi.fn(async () => new Response(new ReadableStream({
      start(controller) {
        const enc = new TextEncoder();
        for (const piece of chunks) controller.enqueue(enc.encode(piece));
        controller.close();
      },
    }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } }));
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Test SSE' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);

    expect(await screen.findByText('Hello from EOF!')).toBeInTheDocument();
  });

  it('clears fast preamble text on upgrading, handoff, and computer_started, and hides default sentinel reason', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(sse(
        ['meta', { session_id: 's-1', mode: 'fast', model: 'fast-mini' }],
        ['chunk', { content: 'Discarded fast preamble.' }],
        ['upgrading', { reason: 'Switching to full model', model: 'full-pro' }],
        ['chunk', { content: 'Real upgraded answer.' }],
        ['done', { session_id: 's-1', escalated: true }],
      ))
      .mockResolvedValueOnce(sse(
        ['chunk', { content: 'Discarded handoff preamble.' }],
        ['handoff', { session_id: 's-1', run_id: 'r-1', summary: 'Running in background', agent_name: 'Assistant' }],
        ['done', { session_id: 's-1', escalated: true }],
      ))
      .mockResolvedValueOnce(sse(
        ['chunk', { content: 'Discarded skydive preamble.' }],
        ['computer_started', { session_id: 's-1', window_id: 55, app: 'Chrome', goal: 'Open tab', kind: 'do' }],
        ['done', { session_id: 's-1', escalated: false }],
      ));
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'First' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    expect(await screen.findByText('Real upgraded answer.')).toBeInTheDocument();
    expect(screen.queryByText(/Discarded fast preamble/)).toBeNull();
    expect(screen.getByText('Upgraded to full-pro')).toBeInTheDocument();
    expect(screen.queryByText(/· Switching to full model/)).toBeNull();

    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Second' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    expect(await screen.findByText('Running in background')).toBeInTheDocument();
    expect(screen.queryByText(/Discarded handoff preamble/)).toBeNull();

    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Third' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    expect(await screen.findByText('Working in Chrome')).toBeInTheDocument();
    expect(screen.queryByText(/Discarded skydive preamble/)).toBeNull();
  });

  it('ignores stale SSE events and session updates after switching agents mid-stream', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    setDesktopRuntime(true);
    mockAgents.value = [
      { id: 'agent-1', name: 'Assistant', is_main_assistant: true },
      { id: 'agent-2', name: 'Coder', is_main_assistant: false },
    ];
    let streamController: ReadableStreamDefaultController<Uint8Array> | null = null;
    let firstSignal: AbortSignal | undefined;
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (String(url).endsWith('/quick-ask/warm')) return new Response(null, { status: 204 });
      if (!streamController) {
        firstSignal = init?.signal ?? undefined;
        return new Response(new ReadableStream({
          start(controller) {
            streamController = controller;
          },
        }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
      }
      return sse(['chunk', { content: 'Coder reply.' }], ['done', { session_id: 'coder-sess' }]);
    });
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Slow ask' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    await waitFor(() => expect(streamController).not.toBeNull());

    // Switch to Coder while Agent 1's stream is still open
    fireEvent.click(screen.getByRole('button', { name: /change agent/i }));
    fireEvent.click(screen.getByRole('option', { name: 'Coder' }));
    expect(firstSignal?.aborted).toBe(true);

    // Emit stale events on Agent 1's stream
    await act(async () => {
      const enc = new TextEncoder();
      streamController?.enqueue(enc.encode(
        'event: chunk\ndata: {"content":"Stale reply","session_id":"stale-sess"}\n\n' +
        'event: computer_started\ndata: {"window_id":999,"app":"Chrome","goal":"Stale","kind":"do","session_id":"stale-sess"}\n\n' +
        'event: done\ndata: {"session_id":"stale-sess"}\n\n',
      ));
      streamController?.close();
    });

    expect(screen.queryByText(/Stale reply/)).toBeNull();
    expect(desktopSpies.hideQuickAskAndFocus).not.toHaveBeenCalled();

    // New ask on Coder must start a fresh session (session_id: null)
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Build it' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    expect(await screen.findByText('Coder reply.')).toBeInTheDocument();
    const askCalls = fetchMock.mock.calls.filter(([u]) => String(u).endsWith('/quick-ask'));
    expect(fetchBody(askCalls[1]).session_id).toBeNull();
  });

  it('cancels active voice on quick-ask-open and preserves draft, turns, and session on visible computer toggle', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(sse(['chunk', { content: 'Prior answer.' }], ['done', { session_id: 'keep-sess' }]))
      .mockResolvedValueOnce(sse(['chunk', { content: 'Follow-up done.' }], ['done', { session_id: 'keep-sess' }]));
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);
    await waitFor(() => expect(desktopEvents.has('quick-ask-open')).toBe(true));

    // Create a turn so turns + sessionId are populated
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'First question' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    expect(await screen.findByText('Prior answer.')).toBeInTheDocument();

    // Type a draft before toggling Computer Mode via quick-ask-open while visible
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Draft command' } });
    voice.cancel.mockClear();

    await act(async () => desktopEvents.get('quick-ask-open')?.({
      mode: 'computer',
      target: { window_id: 77, app: 'Slack', title: 'General' },
    }));

    expect(voice.cancel).toHaveBeenCalled();
    expect(screen.getByRole('button', { name: /computer mode/i })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByText('Prior answer.')).toBeInTheDocument();
    expect(screen.getByRole('textbox')).toHaveValue('Draft command');
    expect(screen.getByText('Slack')).toBeInTheDocument();

    // Submitting continues the preserved session in computer mode
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    expect(await screen.findByText('Follow-up done.')).toBeInTheDocument();
    expect(fetchBody(fetchMock.mock.calls[1])).toMatchObject({
      message: 'Draft command',
      session_id: 'keep-sess',
      mode: 'computer',
      target_window: { window_id: 77, app: 'Slack', title: 'General' },
    });
  });

  it('applies pending takeQuickAskOpen on mount, syncs setQuickAskMode, and cleans up late desktop listeners', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    setDesktopRuntime(true);
    desktopSpies.takeQuickAskOpen.mockResolvedValueOnce({
      mode: 'computer',
      target: { window_id: 88, app: 'Notes', title: 'Todo' },
    });

    const { unmount } = render(<QuickAsk />);
    expect(await screen.findByText('Notes')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /computer mode/i })).toHaveAttribute('aria-pressed', 'true');
    await waitFor(() => expect(desktopSpies.setQuickAskMode).toHaveBeenCalledWith(true));

    // Toggle Computer Mode off via button -> syncs false
    fireEvent.click(screen.getByRole('button', { name: /computer mode/i }));
    await waitFor(() => expect(desktopSpies.setQuickAskMode).toHaveBeenCalledWith(false));
    unmount();

    // Late-resolving onDesktopEvent listener unsubscribes immediately on unmount
    desktopEventControl.deferNext = true;
    const second = render(<QuickAsk />);
    second.unmount();
    await act(async () => {
      for (const resolve of desktopEventControl.pendingResolvers) resolve();
    });
    expect(desktopEventControl.unsubscribed).toEqual(expect.arrayContaining(['quick-ask-open', 'quick-ask-hide']));
  });

  it('falls back to hideQuickAsk if hideQuickAskAndFocus rejects, validates window_id, and skips desktop hide in browser mode', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');

    // Browser mode: computer_started does not invoke desktop hide helpers
    const browserFetch = vi.fn(async () => sse(
      ['computer_started', { session_id: 's-web', window_id: 321, app: 'Figma', goal: 'Align layers', kind: 'do' }],
      ['done', { session_id: 's-web' }],
    ));
    vi.stubGlobal('fetch', browserFetch);
    const { unmount } = render(<QuickAsk />);
    fireEvent.change(screen.getByRole('textbox'), { target: { value: '/do Align layers' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    expect(await screen.findByText('Working in Figma')).toBeInTheDocument();
    expect(desktopSpies.hideQuickAskAndFocus).not.toHaveBeenCalled();
    expect(desktopSpies.hideQuickAsk).not.toHaveBeenCalled();
    unmount();

    // Desktop mode: invalid window_id coerces to null, and rejection falls back to hideQuickAsk
    setDesktopRuntime(true);
    desktopSpies.hideQuickAskAndFocus.mockRejectedValueOnce(new Error('unknown command'));
    const desktopFetch = vi.fn(async () => sse(
      ['computer_started', { session_id: 's-desk', window_id: -5, app: 'Chrome', goal: 'Click save', kind: 'do' }],
      ['done', { session_id: 's-desk' }],
    ));
    vi.stubGlobal('fetch', desktopFetch);
    render(<QuickAsk />);
    fireEvent.change(screen.getByRole('textbox'), { target: { value: '/do Click save' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    expect(await screen.findByText('Working in Chrome')).toBeInTheDocument();
    await waitFor(() => expect(desktopSpies.hideQuickAskAndFocus).toHaveBeenCalledWith(null));
    await waitFor(() => expect(desktopSpies.hideQuickAsk).toHaveBeenCalledTimes(1));
  });

  it('strictly validates target window ids and falls back to #window_id when app and title are empty', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({
      windows: [
        { window_id: 0, app: 'Zero', title: 'Invalid' },
        { window_id: -1, app: 'Neg', title: 'Invalid' },
        { window_id: 1.5, app: 'Float', title: 'Invalid' },
        { window_id: '1e2', app: 'Sci', title: 'Invalid' },
        { window_id: true, app: 'Bool', title: 'Invalid' },
        { window_id: '', app: 'Empty', title: 'Invalid' },
        { window_id: '9007199254740993', app: 'Unsafe', title: 'Invalid' },
        { window_id: '42', app: '', title: '' },
        { window_id: 99, app: 'Safari', title: 'Docs' },
      ],
    }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);
    await waitFor(() => expect(desktopEvents.has('quick-ask-open')).toBe(true));

    // Invalid target on quick-ask-open is rejected (shows Pick window)
    await act(async () => desktopEvents.get('quick-ask-open')?.({
      mode: 'computer',
      target: { window_id: 0 as number, app: 'Bad', title: 'Bad' },
    }));
    expect(screen.getByRole('button', { name: /pick window/i })).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /pick window/i }));
    const listbox = await screen.findByRole('listbox', { name: /open windows/i });
    const options = within(listbox).getAllByRole('option');
    expect(options).toHaveLength(2);
    expect(options[0]).toHaveTextContent('#42');
    expect(options[1]).toHaveTextContent('Safari');
  });

  it('supports Escape closing window picker with focus restore, arrow navigation, click-outside, ARIA states, and voice Tab guard', async () => {
    mockAgents.value = [
      { id: 'agent-1', name: 'Assistant', is_main_assistant: true },
      { id: 'agent-2', name: 'Coder', is_main_assistant: false },
    ];
    let resolveWindows: (res: Response) => void = () => undefined;
    const fetchMock = vi.fn((url: string) => {
      if (String(url).endsWith('/quick-ask/warm')) return Promise.resolve(new Response(null, { status: 204 }));
      return new Promise<Response>((resolve) => { resolveWindows = resolve; });
    });
    vi.stubGlobal('fetch', fetchMock);
    setDesktopRuntime(true);
    render(<QuickAsk />);

    // Voice mode: Tab does NOT switch to keyboard when focus is on a control
    const fastBtn = screen.getByRole('button', { name: /fast mode/i });
    fastBtn.focus();
    fireEvent.keyDown(fastBtn, { key: 'Tab' });
    expect(screen.queryByRole('textbox')).toBeNull();

    // Open Agent popover: role="none" on <li>, ArrowDown/Up navigation, Escape restores trigger focus
    const agentTrigger = screen.getByRole('button', { name: /change agent/i });
    fireEvent.click(agentTrigger);
    const agentListbox = screen.getByRole('listbox', { name: /agent/i });
    expect(agentListbox.querySelectorAll('li[role="none"]')).toHaveLength(2);
    const assistantOpt = within(agentListbox).getByRole('option', { name: 'Assistant' });
    const coderOpt = within(agentListbox).getByRole('option', { name: 'Coder' });
    expect(document.activeElement).toBe(assistantOpt);
    fireEvent.keyDown(document, { key: 'ArrowDown' });
    expect(document.activeElement).toBe(coderOpt);
    fireEvent.keyDown(document, { key: 'ArrowUp' });
    expect(document.activeElement).toBe(assistantOpt);

    // Tab while popover open does not switch to keyboard
    fireEvent.keyDown(document, { key: 'Tab' });
    expect(screen.queryByRole('textbox')).toBeNull();

    // Escape closes Agent popover and restores focus without hiding QuickAsk
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(screen.queryByRole('listbox', { name: /agent/i })).toBeNull();
    expect(document.activeElement).toBe(agentTrigger);
    expect(desktopSpies.hideQuickAsk).not.toHaveBeenCalled();

    // Enable computer mode and open Window Picker
    fireEvent.click(screen.getByRole('button', { name: /computer mode/i }));
    const pickTrigger = screen.getByRole('button', { name: /pick window/i });
    fireEvent.click(pickTrigger);

    // Loading status sits outside role="listbox" and container reports aria-busy="true"
    const loadingStatus = screen.getByText(/loading windows/i);
    expect(loadingStatus).toHaveAttribute('role', 'status');
    expect(loadingStatus.closest('[role="listbox"]')).toBeNull();
    expect(loadingStatus.parentElement).toHaveAttribute('aria-busy', 'true');

    await act(async () => {
      resolveWindows(new Response(JSON.stringify({
        windows: [
          { window_id: 10, app: 'Chrome', title: 'PR' },
          { window_id: 20, app: 'Terminal', title: 'bash' },
        ],
      }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
    });

    const winListbox = await screen.findByRole('listbox', { name: /open windows/i });
    expect(winListbox.parentElement).toHaveAttribute('aria-busy', 'false');
    const chromeOpt = within(winListbox).getByRole('option', { name: /Chrome/i });
    const termOpt = within(winListbox).getByRole('option', { name: /Terminal/i });
    expect(document.activeElement).toBe(chromeOpt);
    fireEvent.keyDown(document, { key: 'ArrowDown' });
    expect(document.activeElement).toBe(termOpt);

    // Escape closes Window Picker and restores focus to trigger without hiding QuickAsk
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(screen.queryByRole('listbox', { name: /open windows/i })).toBeNull();
    expect(document.activeElement).toBe(pickTrigger);
    expect(desktopSpies.hideQuickAsk).not.toHaveBeenCalled();

    // Click outside dismisses Agent popover
    fireEvent.click(agentTrigger);
    expect(screen.getByRole('listbox', { name: /agent/i })).toBeInTheDocument();
    fireEvent.mouseDown(document.body);
    expect(screen.queryByRole('listbox', { name: /agent/i })).toBeNull();

    // Voice mode: Tab with body focus and no popover switches to keyboard mode
    (document.activeElement as HTMLElement | null)?.blur?.();
    fireEvent.keyDown(document, { key: 'Tab' });
    expect(screen.getByRole('textbox')).toBeInTheDocument();
  });

  it('guards Shift+Enter deep retry when input has text, turn is busy, popover is open, or turn is not fast', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    let finishFirst: (() => void) | null = null;
    const fetchMock = vi.fn()
      .mockImplementationOnce(async () => new Response(new ReadableStream({
        start(controller) {
          const enc = new TextEncoder();
          controller.enqueue(enc.encode('event: meta\ndata: {"session_id":"s1","mode":"fast","model":"mini"}\n\n'));
          controller.enqueue(enc.encode('event: chunk\ndata: {"content":"Fast answer."}\n\n'));
          finishFirst = () => {
            controller.enqueue(enc.encode('event: done\ndata: {"session_id":"s1","escalated":false}\n\n'));
            controller.close();
          };
        },
      }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } }))
      .mockResolvedValueOnce(sse(
        ['meta', { session_id: 's1', mode: 'deep', model: 'opus' }],
        ['chunk', { content: 'Deep answer.' }],
        ['done', { session_id: 's1', escalated: false }],
      ));
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    const input = screen.getByRole('textbox');
    fireEvent.change(input, { target: { value: 'Check guards' } });
    fireEvent.submit(input.closest('form')!);
    expect(await screen.findByText('Fast answer.')).toBeInTheDocument();

    // 1. Busy turn: Shift+Enter must NOT retry
    fireEvent.keyDown(document, { key: 'Enter', shiftKey: true });
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Finish stream
    await act(async () => finishFirst?.());
    await waitFor(() => expect(screen.getByRole('button', { name: /deep retry/i })).toBeInTheDocument());

    // 2. Non-empty input: Shift+Enter must NOT retry
    fireEvent.change(input, { target: { value: 'Draft follow-up' } });
    fireEvent.keyDown(document, { key: 'Enter', shiftKey: true });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    fireEvent.change(input, { target: { value: '' } });

    // 3. Open popover: Shift+Enter must NOT retry
    fireEvent.click(screen.getByRole('button', { name: /change agent/i }));
    fireEvent.keyDown(document, { key: 'Enter', shiftKey: true });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    fireEvent.keyDown(document, { key: 'Escape' });

    // 4. Valid Shift+Enter retries in deep mode
    fireEvent.keyDown(document, { key: 'Enter', shiftKey: true });
    expect(await screen.findByText('Deep answer.')).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(2);

    // 5. Already deep turn: Shift+Enter must NOT retry again
    fireEvent.keyDown(document, { key: 'Enter', shiftKey: true });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('merges mirrored main-window active_view into quick-ask requests and falls back to /quick when absent', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    setShellMode('stage');
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(sse(['chunk', { content: 'Fallback ok.' }], ['done', { session_id: 's-qa-1' }]))
      .mockResolvedValueOnce(sse(['chunk', { content: 'Mirrored ok.' }], ['done', { session_id: 's-qa-1' }]));
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    // 1. No mirrored view -> fallback route '/quick' + getShellMode()
    const input = screen.getByRole('textbox');
    fireEvent.change(input, { target: { value: 'First ask' } });
    fireEvent.submit(input.closest('form')!);
    expect(await screen.findByText('Fallback ok.')).toBeInTheDocument();
    expect(fetchBody(fetchMock.mock.calls[0]).active_view).toMatchObject({
      route: '/quick',
      shell_mode: 'stage',
      language: 'en',
    });

    // 2. Mirrored main-window view present -> preserved route/stage/project_id, merged session_id
    localStorage.setItem(
      ACTIVE_VIEW_STORAGE_KEY,
      JSON.stringify({
        route: '/home',
        shell_mode: 'stage',
        stage: { kind: 'settings', section: 'assistant' },
        project_id: 'proj-9',
        summary: 'MUST NOT LEAK',
      }),
    );
    fireEvent.change(input, { target: { value: 'Second ask' } });
    fireEvent.submit(input.closest('form')!);
    expect(await screen.findByText('Mirrored ok.')).toBeInTheDocument();
    const mergedView = fetchBody(fetchMock.mock.calls[1]).active_view as Record<string, unknown>;
    expect(mergedView).toMatchObject({
      route: '/home',
      shell_mode: 'stage',
      stage: { kind: 'settings', section: 'assistant' },
      project_id: 'proj-9',
      session_id: 's-qa-1',
      language: 'en',
    });
    expect(mergedView).not.toHaveProperty('summary');
  });

  it('hands off open_stage to /home?stage=...&chat=... in stage mode, falls back to full route in classic mode, and updates shellMode via setShellMode', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    sessionStorage.clear();
    setShellMode('stage');
    setDesktopRuntime(true);
    let stageAskCall = 0;
    const fetchMock = vi.fn(async (url: string) => {
      if (String(url).endsWith('/quick-ask/warm')) return new Response(null, { status: 204 });
      stageAskCall += 1;
      if (stageAskCall === 1) {
        return sse(
          ['ui_action', {
            action_id: 'act-open-stage-1',
            seq: 1,
            action: 'open_stage',
            payload: { target: { kind: 'settings', section: 'assistant' } },
            session_id: 'sess-stage-1',
            ephemeral: true,
            emitted_at: '2026-12-26T00:00:00Z',
          }],
          ['done', { session_id: 'sess-stage-1' }],
        );
      }
      return sse(
        ['ui_action', {
          action_id: 'act-set-shell-1',
          seq: 1,
          action: 'set_ui',
          payload: { key: 'shellMode', value: 'classic' },
          session_id: 'sess-stage-2',
          ephemeral: true,
          emitted_at: '2026-12-26T00:00:01Z',
        }],
        ['ui_action', {
          action_id: 'act-open-classic-1',
          seq: 2,
          action: 'open_stage',
          payload: { target: { kind: 'settings', section: 'voice' } },
          session_id: 'sess-stage-2',
          ephemeral: true,
          emitted_at: '2026-12-26T00:00:02Z',
        }],
        ['done', { session_id: 'sess-stage-2' }],
      );
    });
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);
    await waitFor(() => expect(desktopEvents.has('quick-ask-open')).toBe(true));

    // Show QuickAsk and submit in stage mode -> hands off to /home?stage=settings&stage_sub=assistant&chat=sess-stage-1
    await act(async () => desktopEvents.get('quick-ask-open')?.());
    const input = screen.getByRole('textbox');
    fireEvent.change(input, { target: { value: 'Open assistant settings' } });
    fireEvent.submit(input.closest('form')!);

    await waitFor(() => {
      expect(desktopSpies.showMain).toHaveBeenCalledWith(
        '/home?stage=settings&stage_sub=assistant&chat=sess-stage-1',
      );
    });

    // Reopen QuickAsk, set shellMode to classic via set_ui, then open_stage falls back to stageTargetToRoute
    desktopSpies.showMain.mockClear();
    await act(async () => desktopEvents.get('quick-ask-open')?.());
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Switch to classic and open voice' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);

    await waitFor(() => {
      expect(getShellMode()).toBe('classic');
      expect(desktopSpies.showMain).toHaveBeenCalledWith('/settings/voice');
    });
  });

  it('suppresses hijack open_stage and navigate when hidden mid-turn while still allowing refresh_store and set_ui', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    sessionStorage.clear();
    setShellMode('stage');
    setDesktopRuntime(true);

    let streamController: ReadableStreamDefaultController<Uint8Array> | null = null;
    const fetchMock = vi.fn(async (url: string) => {
      if (String(url).endsWith('/quick-ask/warm')) return new Response(null, { status: 204 });
      return new Response(new ReadableStream({
        start(controller) {
          streamController = controller;
        },
      }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
    });
    vi.stubGlobal('fetch', fetchMock);

    const refreshSpy = vi.fn();
    window.addEventListener('cognitrix:refresh-store', refreshSpy);

    try {
      render(<QuickAsk />);
      await waitFor(() => expect(desktopEvents.has('quick-ask-hide')).toBe(true));
      await act(async () => desktopEvents.get('quick-ask-open')?.());

      const input = screen.getByRole('textbox');
      fireEvent.change(input, { target: { value: 'Run background changes' } });
      fireEvent.submit(input.closest('form')!);
      await waitFor(() => expect(streamController).not.toBeNull());

      // Hide QuickAsk mid-turn
      await act(async () => desktopEvents.get('quick-ask-hide')?.());
      desktopSpies.showMain.mockClear();

      // Emit hijack open_stage + navigate AND allowed set_ui + refresh_store
      await act(async () => {
        const enc = new TextEncoder();
        const events = [
          ['ui_action', {
            action_id: 'hidden-open-stage',
            seq: 1,
            action: 'open_stage',
            payload: { target: { kind: 'inbox' } },
            session_id: 's-hidden',
            ephemeral: true,
            emitted_at: '2026-12-26T00:00:00Z',
          }],
          ['ui_action', {
            action_id: 'hidden-navigate',
            seq: 2,
            action: 'navigate',
            payload: { path: '/swarms' },
            session_id: 's-hidden',
            ephemeral: true,
            emitted_at: '2026-12-26T00:00:01Z',
          }],
          ['ui_action', {
            action_id: 'hidden-set-ui',
            seq: 3,
            action: 'set_ui',
            payload: { key: 'shellMode', value: 'classic' },
            session_id: 's-hidden',
            ephemeral: true,
            emitted_at: '2026-12-26T00:00:02Z',
          }],
          ['ui_action', {
            action_id: 'hidden-refresh',
            seq: 4,
            action: 'refresh_store',
            payload: { stores: ['inbox'] },
            session_id: 's-hidden',
            ephemeral: true,
            emitted_at: '2026-12-26T00:00:03Z',
          }],
          ['done', { session_id: 's-hidden' }],
        ]
          .map(([ev, data]) => `event: ${ev}\ndata: ${JSON.stringify(data)}\n\n`)
          .join('');
        streamController?.enqueue(enc.encode(events));
        streamController?.close();
      });

      await waitFor(() => expect(refreshSpy).toHaveBeenCalledTimes(1));
      expect(getShellMode()).toBe('classic');
      expect(desktopSpies.showMain).not.toHaveBeenCalled();
    } finally {
      window.removeEventListener('cognitrix:refresh-store', refreshSpy);
    }
  });

  it('prefers fresh getShellMode() over stale mirrored shell_mode and omits main-window session_id on turn 1', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    setShellMode('classic');
    localStorage.setItem(
      ACTIVE_VIEW_STORAGE_KEY,
      JSON.stringify({
        route: '/home',
        shell_mode: 'stage',
        session_id: 'main-window-chat-99',
        project_id: 'proj-7',
        _mirrored_at: Date.now(),
      }),
    );

    const fetchMock = vi.fn()
      .mockResolvedValueOnce(sse(['chunk', { content: 'Turn 1 ok.' }], ['done', { session_id: 'qa-sess-1' }]))
      .mockResolvedValueOnce(sse(['chunk', { content: 'Turn 2 ok.' }], ['done', { session_id: 'qa-sess-1' }]));
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    const input = screen.getByRole('textbox');
    // Turn 1: top-level session_id is null -> active_view must NOT leak main-window-chat-99, and shell_mode must be fresh 'classic'
    fireEvent.change(input, { target: { value: 'First turn' } });
    fireEvent.submit(input.closest('form')!);
    expect(await screen.findByText('Turn 1 ok.')).toBeInTheDocument();

    const turn1Body = fetchBody(fetchMock.mock.calls[0]);
    expect(turn1Body.session_id).toBeNull();
    const turn1View = turn1Body.active_view as Record<string, unknown>;
    expect(turn1View).toMatchObject({
      route: '/home',
      shell_mode: 'classic',
      project_id: 'proj-7',
    });
    expect(turn1View).not.toHaveProperty('session_id');

    // Turn 2: QuickAsk now has qa-sess-1 -> active_view.session_id matches qa-sess-1
    fireEvent.change(input, { target: { value: 'Second turn' } });
    fireEvent.submit(input.closest('form')!);
    expect(await screen.findByText('Turn 2 ok.')).toBeInTheDocument();

    const turn2Body = fetchBody(fetchMock.mock.calls[1]);
    expect(turn2Body.session_id).toBe('qa-sess-1');
    expect(turn2Body.active_view).toMatchObject({
      route: '/home',
      shell_mode: 'classic',
      project_id: 'proj-7',
      session_id: 'qa-sess-1',
    });
  });

  it('shows live status inside the turn card while busy and clears it on chunk or done', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    let controller1: ReadableStreamDefaultController<Uint8Array> | null = null;
    let controller2: ReadableStreamDefaultController<Uint8Array> | null = null;
    const enc = new TextEncoder();
    const fetchMock = vi.fn()
      .mockImplementationOnce(async () => new Response(new ReadableStream({
        start(c) { controller1 = c; },
      }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } }))
      .mockImplementationOnce(async () => new Response(new ReadableStream({
        start(c) { controller2 = c; },
      }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } }));
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    // First turn: status breaks waiting bubble immediately, then clears when chunk arrives
    const input = screen.getByRole('textbox');
    fireEvent.change(input, { target: { value: 'Check build status' } });
    fireEvent.submit(input.closest('form')!);
    await waitFor(() => expect(controller1).not.toBeNull());

    await act(async () => {
      controller1?.enqueue(enc.encode('event: status\ndata: {"content":"Checking memory…","session_id":"s-stat"}\n\n'));
    });
    expect(await screen.findByText('Checking memory…')).toBeInTheDocument();
    expect(screen.getByRole('article')).toBeInTheDocument();

    await act(async () => {
      controller1?.enqueue(enc.encode('event: chunk\ndata: {"content":"Build is green."}\n\n'));
    });
    expect(await screen.findByText('Build is green.')).toBeInTheDocument();
    expect(screen.queryByText('Checking memory…')).toBeNull();

    await act(async () => {
      controller1?.enqueue(enc.encode('event: done\ndata: {"session_id":"s-stat"}\n\n'));
      controller1?.close();
    });

    // Second turn: status clears on done even when no chunk arrives
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Silent status' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    await waitFor(() => expect(controller2).not.toBeNull());

    await act(async () => {
      controller2?.enqueue(enc.encode('event: status\ndata: {"content":"Reading files…"}\n\n'));
    });
    expect(await screen.findByText('Reading files…')).toBeInTheDocument();

    await act(async () => {
      controller2?.enqueue(enc.encode('event: done\ndata: {"session_id":"s-stat"}\n\n'));
      controller2?.close();
    });
    await waitFor(() => expect(screen.queryByText('Reading files…')).toBeNull());
  });

  it('shows live tool_status inside the turn card and clears on matching done/error or tool events', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    let controller: ReadableStreamDefaultController<Uint8Array> | null = null;
    const enc = new TextEncoder();
    const fetchMock = vi.fn(async () => new Response(new ReadableStream({
      start(c) { controller = c; },
    }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } }));
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    const input = screen.getByRole('textbox');
    fireEvent.change(input, { target: { value: 'Find open issues' } });
    fireEvent.submit(input.closest('form')!);
    await waitFor(() => expect(controller).not.toBeNull());

    // tool_status started breaks waiting state and shows label
    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: tool_status\ndata: {"tool_name":"search_knowledge","label":"Searching knowledge","status":"started","tool_call_id":"tc-1"}\n\n',
      ));
    });
    expect(await screen.findByText('Searching knowledge')).toBeInTheDocument();
    expect(screen.getByRole('article')).toBeInTheDocument();

    // Non-matching tool_call_id done must NOT clear tc-1
    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: tool_status\ndata: {"tool_name":"other","status":"done","tool_call_id":"tc-other"}\n\n',
      ));
    });
    expect(screen.getByText('Searching knowledge')).toBeInTheDocument();

    // Matching tool_call_id done clears indicator
    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: tool_status\ndata: {"tool_name":"search_knowledge","status":"done","tool_call_id":"tc-1"}\n\n',
      ));
    });
    await waitFor(() => expect(screen.queryByText('Searching knowledge')).toBeNull());

    // Also tolerates `event: tool` with tool_name fallback and clears on error
    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: tool\ndata: {"tool_name":"look_at_window","status":"started","tool_call_id":"tc-2"}\n\n',
      ));
    });
    expect(await screen.findByText('look_at_window')).toBeInTheDocument();

    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: tool\ndata: {"tool_name":"look_at_window","status":"error","tool_call_id":"tc-2"}\n\n' +
        'event: chunk\ndata: {"content":"Finished checking."}\n\n' +
        'event: done\ndata: {"session_id":"s-tool"}\n\n',
      ));
      controller?.close();
    });
    expect(await screen.findByText('Finished checking.')).toBeInTheDocument();
    expect(screen.queryByText('look_at_window')).toBeNull();
  });

  it('renders inline approval_request with seen ping, Approve/Deny POSTs, 409 error handling, and Open in main window', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    localStorage.setItem('token', 'tok-abc');
    setDesktopRuntime(true);

    let streamController: ReadableStreamDefaultController<Uint8Array> | null = null;
    let resolveApprovePost: ((res: Response) => void) | null = null;
    const enc = new TextEncoder();
    const approvalCalls: Array<{ url: string; init?: RequestInit }> = [];

    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      const sUrl = String(url);
      if (sUrl.endsWith('/quick-ask/warm')) return new Response(null, { status: 204 });
      if (sUrl.endsWith('/agents/approval/seen')) {
        approvalCalls.push({ url: sUrl, init });
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }
      if (sUrl.endsWith('/agents/approval')) {
        approvalCalls.push({ url: sUrl, init });
        const body = JSON.parse(String(init?.body ?? '{}')) as { request_id?: string; approved?: boolean };
        if (body.request_id === 'req-approve') {
          return new Promise<Response>((resolve) => { resolveApprovePost = resolve; });
        }
        if (body.request_id === 'req-deny') {
          return new Response(JSON.stringify({ ok: true }), { status: 200 });
        }
        return new Response(JSON.stringify({ detail: 'Approve this action on your paired desktop.' }), {
          status: 409,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(new ReadableStream({
        start(c) { streamController = c; },
      }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
    });
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    const input = screen.getByRole('textbox');
    fireEvent.change(input, { target: { value: 'Run migration' } });
    fireEvent.submit(input.closest('form')!);
    await waitFor(() => expect(streamController).not.toBeNull());

    // 1. approval_request breaks waiting bubble, renders summary + reason, and fires /agents/approval/seen
    await act(async () => {
      streamController?.enqueue(enc.encode(
        'event: approval_request\ndata: {"request_id":"req-approve","tool_name":"bash","title":"Run pytest","reason":"Needs shell access","session_id":"s-appr"}\n\n',
      ));
    });

    expect(await screen.findByText('Run pytest')).toBeInTheDocument();
    expect(screen.getByText('Needs shell access')).toBeInTheDocument();
    await waitFor(() => {
      const seen = approvalCalls.find((c) => c.url.endsWith('/agents/approval/seen'));
      expect(seen).toBeTruthy();
      expect(JSON.parse(String(seen?.init?.body))).toEqual({ request_id: 'req-approve' });
      expect((seen?.init?.headers as Record<string, string>).Authorization).toBe('Bearer tok-abc');
    });

    // Clicking Approve disables Approve/Deny while in-flight and clears on 200
    const approveBtn = screen.getByRole('button', { name: /^approve$/i });
    const denyBtn = screen.getByRole('button', { name: /^deny$/i });
    fireEvent.click(approveBtn);
    expect(approveBtn).toBeDisabled();
    expect(denyBtn).toBeDisabled();

    await act(async () => {
      resolveApprovePost?.(new Response(JSON.stringify({ ok: true }), { status: 200 }));
    });
    await waitFor(() => expect(screen.queryByText('Run pytest')).toBeNull());
    const approveCall = approvalCalls.find((c) => c.url.endsWith('/agents/approval'));
    expect(JSON.parse(String(approveCall?.init?.body))).toEqual({ request_id: 'req-approve', approved: true });

    // 2. Second approval_request -> clicking Deny sends approved: false and clears
    await act(async () => {
      streamController?.enqueue(enc.encode(
        'event: approval_request\ndata: {"request_id":"req-deny","command":"rm -rf build","session_id":"s-appr"}\n\n',
      ));
    });
    expect(await screen.findByText('rm -rf build')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /^deny$/i }));
    await waitFor(() => expect(screen.queryByText('rm -rf build')).toBeNull());
    const denyCall = approvalCalls.filter((c) => c.url.endsWith('/agents/approval'))[1];
    expect(JSON.parse(String(denyCall?.init?.body))).toEqual({ request_id: 'req-deny', approved: false });

    // 3. Third approval_request -> 409 error shows inline alert and Open in main window works
    await act(async () => {
      streamController?.enqueue(enc.encode(
        'event: approval_request\ndata: {"request_id":"req-409","tool_name":"manage_paired_computers","session_id":"s-appr"}\n\n',
      ));
    });
    expect(await screen.findByText('manage_paired_computers')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /^approve$/i }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Approve this action on your paired desktop.');

    fireEvent.click(screen.getByRole('button', { name: /open in main window/i }));
    expect(localStorage.getItem('chatSession:agent-1')).toBe('s-appr');
    expect(desktopSpies.showMain).toHaveBeenCalledWith('/home');

    await act(async () => {
      streamController?.enqueue(enc.encode('event: done\ndata: {"session_id":"s-appr"}\n\n'));
      streamController?.close();
    });
  });

  it('renders inline question_request and question prompts with Open in main window button', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    setDesktopRuntime(true);

    let streamController: ReadableStreamDefaultController<Uint8Array> | null = null;
    const enc = new TextEncoder();
    const fetchMock = vi.fn(async (url: string) => {
      if (String(url).endsWith('/quick-ask/warm')) return new Response(null, { status: 204 });
      return new Response(new ReadableStream({
        start(c) { streamController = c; },
      }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
    });
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    const input = screen.getByRole('textbox');
    fireEvent.change(input, { target: { value: 'Deploy app' } });
    fireEvent.submit(input.closest('form')!);
    await waitFor(() => expect(streamController).not.toBeNull());

    // question_request with questions[] array breaks waiting bubble
    await act(async () => {
      streamController?.enqueue(enc.encode(
        'event: question_request\ndata: {"request_id":"q-1","questions":[{"question":"Which environment should I deploy to?"}],"session_id":"s-q"}\n\n',
      ));
    });
    expect(await screen.findByText('Which environment should I deploy to?')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /open in main window/i }));
    expect(localStorage.getItem('chatSession:agent-1')).toBe('s-q');
    expect(desktopSpies.showMain).toHaveBeenCalledWith('/home');

    // Next chunk clears pendingQuestion
    await act(async () => {
      streamController?.enqueue(enc.encode('event: chunk\ndata: {"content":"Deploying to staging."}\n\n'));
    });
    expect(await screen.findByText('Deploying to staging.')).toBeInTheDocument();
    expect(screen.queryByText('Which environment should I deploy to?')).toBeNull();

    // Bare `question` event falls back to localized "Needs your input" and clears on done
    await act(async () => {
      streamController?.enqueue(enc.encode('event: question\ndata: {"request_id":"q-2"}\n\n'));
    });
    expect(await screen.findByText('Needs your input')).toBeInTheDocument();

    await act(async () => {
      streamController?.enqueue(enc.encode('event: done\ndata: {"session_id":"s-q"}\n\n'));
      streamController?.close();
    });
    await waitFor(() => expect(screen.queryByText('Needs your input')).toBeNull());
  });

  it('formats harness provider_label + model badge in fast footer and supports Shift+Enter Deep retry', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(sse(
        ['meta', { session_id: 's-h', mode: 'fast', provider: 'claude-code', provider_label: 'Claude Code', model: 'claude-haiku-5-5' }],
        ['chunk', { content: 'Fast harness reply.' }],
        ['done', { session_id: 's-h', escalated: false }],
      ))
      .mockResolvedValueOnce(sse(
        ['meta', { session_id: 's-h', mode: 'deep', provider: 'claude-code', provider_label: 'Claude Code', model: 'claude-opus-5-6' }],
        ['chunk', { content: 'Deep harness reply.' }],
        ['done', { session_id: 's-h', escalated: false }],
      ))
      .mockResolvedValueOnce(sse(
        ['meta', { session_id: 's-h', mode: 'fast', provider: 'codex', model: 'gpt-5.4-mini' }],
        ['chunk', { content: 'Codex fast reply.' }],
        ['done', { session_id: 's-h', escalated: false }],
      ));
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    // 1. provider_label + model renders "Claude Code · claude-haiku-5-5"
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Summarize diff' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    expect(await screen.findByText('Fast harness reply.')).toBeInTheDocument();
    expect(screen.getByText('Claude Code · claude-haiku-5-5')).toBeInTheDocument();

    // Shift+Enter retries in Deep mode
    fireEvent.keyDown(document, { key: 'Enter', shiftKey: true });
    expect(await screen.findByText('Deep harness reply.')).toBeInTheDocument();
    expect(fetchBody(fetchMock.mock.calls[1])).toMatchObject({
      message: 'Summarize diff',
      session_id: 's-h',
      mode: 'deep',
      retry_full: true,
    });

    // 2. Harness provider without provider_label formats via providerLabel()
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Quick check' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    expect(await screen.findByText('Codex fast reply.')).toBeInTheDocument();
    expect(screen.getByText('Codex · gpt-5.4-mini')).toBeInTheDocument();
  });

  it('pre-warms the active agent on desktop open and agent switch, throttles duplicates, and ignores errors', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    localStorage.setItem('token', 'tok-warm');
    mockAgents.value = [
      { id: 'agent-1', name: 'Assistant', is_main_assistant: true },
      { id: 'agent-2', name: 'Coder', is_main_assistant: false },
    ];

    const nowSpy = vi.spyOn(Date, 'now').mockReturnValue(100_000);
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => new Response(null, { status: 503 }));
    vi.stubGlobal('fetch', fetchMock);

    try {
      // Browser mode (non-desktop) does not pre-warm
      const webView = render(<QuickAsk />);
      expect(fetchMock).not.toHaveBeenCalled();
      webView.unmount();

      // Desktop mode: hidden mount does not pre-warm until quick-ask-open fires
      setDesktopRuntime(true);
      const desktopView = render(<QuickAsk />);
      await waitFor(() => expect(desktopEvents.has('quick-ask-open')).toBe(true));
      expect(fetchMock).not.toHaveBeenCalled();

      await act(async () => desktopEvents.get('quick-ask-open')?.());
      await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
      const [firstUrl, firstInit] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
      expect(firstUrl).toContain('/agents/agent-1/quick-ask/warm');
      expect(firstInit.method).toBe('POST');
      expect((firstInit.headers as Record<string, string>).Authorization).toBe('Bearer tok-warm');

      // Duplicate open & focus within 15s are throttled
      nowSpy.mockReturnValue(105_000);
      await act(async () => desktopEvents.get('quick-ask-open')?.());
      act(() => { window.dispatchEvent(new Event('focus')); });
      expect(fetchMock).toHaveBeenCalledTimes(1);

      // Switching to another agent while shown fires pre-warm for agent-2 immediately
      fireEvent.click(screen.getByRole('button', { name: /change agent/i }));
      fireEvent.click(screen.getByRole('option', { name: 'Coder' }));
      await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
      expect(String(fetchMock.mock.calls[1][0])).toContain('/agents/agent-2/quick-ask/warm');

      // After 15s elapses, re-opening pre-warms agent-2 again and ignores rejected fetch
      fetchMock.mockRejectedValueOnce(new Error('offline'));
      nowSpy.mockReturnValue(125_000);
      await act(async () => desktopEvents.get('quick-ask-open')?.());
      await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(3));
      expect(String(fetchMock.mock.calls[2][0])).toContain('/agents/agent-2/quick-ask/warm');
      expect(screen.queryByRole('alert')).toBeNull();
      desktopView.unmount();

      // Initial desktop show when window already has focus pre-warms immediately on mount
      const hasFocusSpy = vi.spyOn(document, 'hasFocus').mockReturnValue(true);
      try {
        fetchMock.mockClear();
        render(<QuickAsk />);
        await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
        expect(String(fetchMock.mock.calls[0][0])).toContain('/agents/agent-1/quick-ask/warm');
      } finally {
        hasFocusSpy.mockRestore();
      }
    } finally {
      nowSpy.mockRestore();
    }
  });

  it('clears liveTool on completed and failed statuses for tool and tool_status events', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    let controller: ReadableStreamDefaultController<Uint8Array> | null = null;
    const enc = new TextEncoder();
    const fetchMock = vi.fn(async () => new Response(new ReadableStream({
      start(c) { controller = c; },
    }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } }));
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Run checks' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    await waitFor(() => expect(controller).not.toBeNull());

    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: tool\ndata: {"tool_name":"bash","label":"Running tests","status":"started","tool_call_id":"tc-a"}\n\n',
      ));
    });
    expect(await screen.findByText('Running tests')).toBeInTheDocument();

    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: tool\ndata: {"tool_name":"bash","status":"completed","tool_call_id":"tc-a"}\n\n',
      ));
    });
    await waitFor(() => expect(screen.queryByText('Running tests')).toBeNull());

    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: tool_status\ndata: {"tool_name":"read_file","label":"Reading config","status":"started","tool_call_id":"tc-b"}\n\n',
      ));
    });
    expect(await screen.findByText('Reading config')).toBeInTheDocument();

    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: tool_status\ndata: {"tool_name":"read_file","status":"failed","tool_call_id":"tc-b"}\n\n' +
        'event: done\ndata: {"session_id":"s-tools-2"}\n\n',
      ));
      controller?.close();
    });
    await waitFor(() => expect(screen.queryByText('Reading config')).toBeNull());
  });

  it('clears matching pendingApprovals on approval_resolved, preserves them across chunk until done, and clears pendingQuestion on question_resolved', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    let controller: ReadableStreamDefaultController<Uint8Array> | null = null;
    const enc = new TextEncoder();
    const fetchMock = vi.fn(async (url: string) => {
      if (String(url).endsWith('/agents/approval/seen')) {
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }
      return new Response(new ReadableStream({
        start(c) { controller = c; },
      }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
    });
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Interactive turn' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    await waitFor(() => expect(controller).not.toBeNull());

    // 1. approval_resolved ignores non-matching request_id, clears matching request_id
    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: approval_request\ndata: {"request_id":"appr-1","title":"Run deploy"}\n\n',
      ));
    });
    expect(await screen.findByText('Run deploy')).toBeInTheDocument();

    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: approval_resolved\ndata: {"request_id":"appr-other"}\n\n',
      ));
    });
    expect(screen.getByText('Run deploy')).toBeInTheDocument();

    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: approval_resolved\ndata: {"request_id":"appr-1"}\n\n',
      ));
    });
    await waitFor(() => expect(screen.queryByText('Run deploy')).toBeNull());

    // 2. question_resolved ignores non-matching request_id, clears matching request_id
    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: question_request\ndata: {"request_id":"q-10","prompt":"Confirm branch?"}\n\n',
      ));
    });
    expect(await screen.findByText('Confirm branch?')).toBeInTheDocument();

    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: question_resolved\ndata: {"request_id":"q-other"}\n\n',
      ));
    });
    expect(screen.getByText('Confirm branch?')).toBeInTheDocument();

    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: question_resolved\ndata: {"request_id":"q-10"}\n\n',
      ));
    });
    await waitFor(() => expect(screen.queryByText('Confirm branch?')).toBeNull());

    // 3. chunk preserves still-pending approvals, while done clears remaining approvals
    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: approval_request\ndata: {"request_id":"appr-2","title":"Edit file"}\n\n',
      ));
    });
    expect(await screen.findByText('Edit file')).toBeInTheDocument();

    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: chunk\ndata: {"content":"Proceeding now."}\n\n',
      ));
    });
    expect(await screen.findByText('Proceeding now.')).toBeInTheDocument();
    expect(screen.getByText('Edit file')).toBeInTheDocument();

    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: done\ndata: {"session_id":"s-res"}\n\n',
      ));
      controller?.close();
    });
    await waitFor(() => expect(screen.queryByText('Edit file')).toBeNull());
  });

  it('clears pendingApproval and pendingQuestion on abrupt SSE EOF without done', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    let controller: ReadableStreamDefaultController<Uint8Array> | null = null;
    const enc = new TextEncoder();
    const fetchMock = vi.fn(async (url: string) => {
      if (String(url).endsWith('/agents/approval/seen')) {
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }
      return new Response(new ReadableStream({
        start(c) { controller = c; },
      }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
    });
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Abrupt stream' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    await waitFor(() => expect(controller).not.toBeNull());

    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: approval_request\ndata: {"request_id":"appr-eof","title":"Stale approval"}\n\n' +
        'event: question_request\ndata: {"request_id":"q-eof","prompt":"Stale question"}\n\n',
      ));
    });
    expect(await screen.findByText('Stale approval')).toBeInTheDocument();
    expect(screen.getByText('Stale question')).toBeInTheDocument();

    // Close stream abruptly with NO done event
    await act(async () => {
      controller?.close();
    });
    await waitFor(() => {
      expect(screen.queryByText('Stale approval')).toBeNull();
      expect(screen.queryByText('Stale question')).toBeNull();
    });
  });

  it('clears stale providerLabel on meta provider switches and upgrading events', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    const fetchMock = vi.fn()
      // 1. meta switches provider from claude-code (with label) to openai (without provider_label)
      .mockResolvedValueOnce(sse(
        ['meta', { session_id: 's-prov', mode: 'fast', provider: 'claude-code', provider_label: 'Claude Code', model: 'claude-haiku-5-5' }],
        ['meta', { session_id: 's-prov', mode: 'fast', provider: 'openai', model: 'gpt-5.4-mini' }],
        ['chunk', { content: 'Fallback API reply.' }],
        ['done', { session_id: 's-prov', escalated: false }],
      ))
      // 2. upgrading resets stale provider/providerLabel before subsequent meta
      .mockResolvedValueOnce(sse(
        ['meta', { session_id: 's-prov', mode: 'fast', provider: 'claude-code', provider_label: 'Claude Code', model: 'claude-haiku-5-5' }],
        ['upgrading', { reason: 'Needs deeper analysis', model: 'gpt-5.4' }],
        ['meta', { session_id: 's-prov', mode: 'fast', model: 'gpt-5.4' }],
        ['chunk', { content: 'Upgraded reply.' }],
        ['done', { session_id: 's-prov', escalated: false }],
      ));
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Provider switch test' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    expect(await screen.findByText('Fallback API reply.')).toBeInTheDocument();
    expect(screen.getByText('gpt-5.4-mini')).toBeInTheDocument();
    expect(screen.queryByText(/Claude Code/)).toBeNull();

    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Upgrading reset test' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    expect(await screen.findByText('Upgraded reply.')).toBeInTheDocument();
    expect(screen.getByText('gpt-5.4')).toBeInTheDocument();
    expect(screen.queryByText(/Claude Code/)).toBeNull();
  });

  it('navigates via router on openInChat in browser mode and resets seenApprovalsRef on fresh open', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    setDesktopRuntime(false);

    const seenIds: string[] = [];
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (String(url).endsWith('/agents/approval/seen')) {
        const body = JSON.parse(String(init?.body ?? '{}')) as { request_id?: string };
        if (body.request_id) seenIds.push(body.request_id);
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }
      return sse(
        ['approval_request', { request_id: 'req-repeat', title: 'Run check', session_id: 's-web' }],
        ['chunk', { content: 'Web answer.', session_id: 's-web' }],
        ['done', { session_id: 's-web' }],
      );
    });
    vi.stubGlobal('fetch', fetchMock);

    render(
      <MemoryRouter initialEntries={['/quick']}>
        <Routes>
          <Route path="/quick" element={<QuickAsk />} />
          <Route path="/home" element={<div data-testid="home-page">Main Chat</div>} />
        </Routes>
      </MemoryRouter>,
    );

    // First conversation emits req-repeat -> /agents/approval/seen called once
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'First ask' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    expect(await screen.findByText('Web answer.')).toBeInTheDocument();
    expect(seenIds).toEqual(['req-repeat']);

    // Fresh quick-ask-open resets seenApprovalsRef so req-repeat can be reported again
    await act(async () => desktopEvents.get('quick-ask-open')?.(null));
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Second ask' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    expect(await screen.findByText('Web answer.')).toBeInTheDocument();
    expect(seenIds).toEqual(['req-repeat', 'req-repeat']);

    // Clicking "Ctrl Enter · open in full" navigates to /home via React Router in browser mode
    fireEvent.click(screen.getByRole('button', { name: /open in full/i }));
    expect(await screen.findByTestId('home-page')).toBeInTheDocument();
    expect(localStorage.getItem('chatSession:agent-1')).toBe('s-web');
    expect(desktopSpies.showMain).not.toHaveBeenCalled();
  });

  it('displays tool name, risk level, and full JSON params before inline Approve for non-shell, shell, and browser script approvals', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    let controller: ReadableStreamDefaultController<Uint8Array> | null = null;
    const enc = new TextEncoder();
    const fetchMock = vi.fn(async (url: string) => {
      if (String(url).endsWith('/agents/approval/seen')) {
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }
      return new Response(new ReadableStream({
        start(c) { controller = c; },
      }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
    });
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Send email' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    await waitFor(() => expect(controller).not.toBeNull());

    // 1. Non-shell destructive/external-send approval shows tool name, risk level, and full JSON params above Approve
    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: approval_request\ndata: ' +
        JSON.stringify({
          request_id: 'req-email',
          tool_name: 'send_email',
          details: 'Sends or publishes something outside the app',
          risk_level: 'high',
          params: {
            to: 'alice@example.com',
            subject: 'Wire transfer',
            body: 'Transfer $500',
          },
          session_id: 's-args',
        }) + '\n\n',
      ));
    });

    const region = await screen.findByRole('region', { name: /approval needed/i });
    expect(within(region).getByText('send_email')).toBeInTheDocument();
    expect(within(region).getByText('high')).toBeInTheDocument();
    expect(within(region).getByText('Sends or publishes something outside the app')).toBeInTheDocument();
    const pre = region.querySelector('pre');
    expect(pre).not.toBeNull();
    expect(pre?.textContent).toContain('alice@example.com');
    expect(pre?.textContent).toContain('Wire transfer');
    expect(pre?.textContent).toContain('Transfer $500');
    const approveBtn = within(region).getByRole('button', { name: /^approve$/i });
    expect(Boolean(pre && (pre.compareDocumentPosition(approveBtn) & Node.DOCUMENT_POSITION_FOLLOWING))).toBe(true);

    // 2. Shell approval with extra params (e.g. cwd) shows full JSON params including cwd
    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: approval_resolved\ndata: {"request_id":"req-email"}\n\n' +
        'event: approval_request\ndata: ' +
        JSON.stringify({
          request_id: 'req-shell',
          tool_name: 'bash',
          risk_level: 'high',
          params: {
            command: 'rm -rf build',
            cwd: '/srv/app',
          },
          session_id: 's-args',
        }) + '\n\n',
      ));
    });

    const shellRegion = await screen.findByRole('region', { name: /approval needed/i });
    expect(within(shellRegion).getByText('bash')).toBeInTheDocument();
    const shellPre = shellRegion.querySelector('pre');
    expect(shellPre?.textContent).toContain('rm -rf build');
    expect(shellPre?.textContent).toContain('/srv/app');
    expect(within(shellRegion).getByRole('button', { name: /^approve$/i })).toBeInTheDocument();

    // 3. Browser script approval shows script preview and full JSON params
    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: approval_resolved\ndata: {"request_id":"req-shell"}\n\n' +
        'event: approval_request\ndata: ' +
        JSON.stringify({
          request_id: 'req-script',
          tool_name: 'run_page_script',
          categories: ['browser_script'],
          params: {
            code: 'return document.title;',
            tab_id: 7,
          },
          session_id: 's-args',
        }) + '\n\n',
      ));
    });

    const scriptRegion = await screen.findByRole('region', { name: /approval needed/i });
    const pres = scriptRegion.querySelectorAll('pre');
    expect(pres.length).toBe(2);
    expect(pres[0].textContent).toBe('return document.title;');
    expect(pres[1].textContent).toContain('"tab_id": 7');

    await act(async () => {
      controller?.enqueue(enc.encode('event: done\ndata: {"session_id":"s-args"}\n\n'));
      controller?.close();
    });
  });

  it('hides inline Approve for specialized main-window approvals while keeping Deny and Open in main window', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    let controller: ReadableStreamDefaultController<Uint8Array> | null = null;
    const enc = new TextEncoder();
    const fetchMock = vi.fn(async (url: string) => {
      if (String(url).endsWith('/agents/approval/seen')) {
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }
      return new Response(new ReadableStream({
        start(c) { controller = c; },
      }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
    });
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Change settings' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    await waitFor(() => expect(controller).not.toBeNull());

    const specializedPayloads = [
      {
        request_id: 'req-tier2-tool',
        tool_name: 'manage_settings',
        params: { key: 'theme', after: 'dark' },
        session_id: 's-spec',
      },
      {
        request_id: 'req-tier2-cat',
        tool_name: 'custom_control',
        categories: ['app_control'],
        params: { scope: 'app' },
        session_id: 's-spec',
      },
      {
        request_id: 'req-access',
        tool_name: 'request_access',
        access: { kind: 'connection', id: 'github', label: 'GitHub' },
        session_id: 's-spec',
      },
      {
        request_id: 'req-takeover',
        tool_name: 'ask_to_take_over',
        takeover: { desktop: 'main', reason: 'Complete sign-in' },
        session_id: 's-spec',
      },
      {
        request_id: 'req-device',
        tool_name: 'bash',
        answer_on_device: 'laptop-1',
        params: { command: 'whoami' },
        session_id: 's-spec',
      },
    ];

    for (const payload of specializedPayloads) {
      await act(async () => {
        controller?.enqueue(enc.encode(`event: approval_request\ndata: ${JSON.stringify(payload)}\n\n`));
      });
      const region = await screen.findByRole('region', { name: /approval needed/i });
      expect(within(region).queryByRole('button', { name: /^approve$/i })).toBeNull();
      expect(within(region).getByRole('button', { name: /^deny$/i })).toBeInTheDocument();
      expect(within(region).getByRole('button', { name: /open in main window/i })).toBeInTheDocument();
      await act(async () => {
        controller?.enqueue(enc.encode(`event: approval_resolved\ndata: ${JSON.stringify({ request_id: payload.request_id })}\n\n`));
      });
      await waitFor(() => expect(screen.queryByRole('region', { name: /approval needed/i })).toBeNull());
    }

    await act(async () => {
      controller?.enqueue(enc.encode('event: done\ndata: {"session_id":"s-spec"}\n\n'));
      controller?.close();
    });
  });

  it('retains concurrent approval_request cards, removes only resolved/answered ones, keeps them across chunks, and clears on done', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    let controller: ReadableStreamDefaultController<Uint8Array> | null = null;
    const enc = new TextEncoder();
    const approvalPosts: Array<{ request_id?: string; approved?: boolean }> = [];

    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      const sUrl = String(url);
      if (sUrl.endsWith('/agents/approval/seen')) {
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }
      if (sUrl.endsWith('/agents/approval')) {
        const body = JSON.parse(String(init?.body ?? '{}')) as { request_id?: string; approved?: boolean };
        approvalPosts.push(body);
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }
      return new Response(new ReadableStream({
        start(c) { controller = c; },
      }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
    });
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Run parallel tools' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    await waitFor(() => expect(controller).not.toBeNull());

    // Two concurrent approval_request events render simultaneously in arrival order
    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: approval_request\ndata: {"request_id":"req-a","tool_name":"bash","title":"Run migration","session_id":"s-conc"}\n\n' +
        'event: approval_request\ndata: {"request_id":"req-b","tool_name":"bash","title":"Push branch","session_id":"s-conc"}\n\n',
      ));
    });

    await waitFor(() => {
      expect(screen.getAllByRole('region', { name: /approval needed/i })).toHaveLength(2);
    });
    const regions = screen.getAllByRole('region', { name: /approval needed/i });
    expect(within(regions[0]).getByText('Run migration')).toBeInTheDocument();
    expect(within(regions[1]).getByText('Push branch')).toBeInTheDocument();

    // A chunk arriving while approvals are pending does NOT wipe pending approvals
    await act(async () => {
      controller?.enqueue(enc.encode('event: chunk\ndata: {"content":"Working on step 1."}\n\n'));
    });
    expect(await screen.findByText('Working on step 1.')).toBeInTheDocument();
    expect(screen.getAllByRole('region', { name: /approval needed/i })).toHaveLength(2);
    expect(screen.getByText('Run migration')).toBeInTheDocument();
    expect(screen.getByText('Push branch')).toBeInTheDocument();

    // approval_resolved for req-b removes only req-b; req-a remains actionable
    await act(async () => {
      controller?.enqueue(enc.encode('event: approval_resolved\ndata: {"request_id":"req-b"}\n\n'));
    });
    await waitFor(() => expect(screen.queryByText('Push branch')).toBeNull());
    const remainingRegion = screen.getByRole('region', { name: /approval needed/i });
    expect(within(remainingRegion).getByText('Run migration')).toBeInTheDocument();

    // Approving req-a removes req-a
    fireEvent.click(within(remainingRegion).getByRole('button', { name: /^approve$/i }));
    await waitFor(() => expect(screen.queryByText('Run migration')).toBeNull());
    expect(approvalPosts).toEqual([{ request_id: 'req-a', approved: true }]);

    // Another concurrent pair: denying req-d removes only req-d, chunk keeps req-c, done clears req-c
    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: approval_request\ndata: {"request_id":"req-c","title":"Inspect logs","session_id":"s-conc"}\n\n' +
        'event: approval_request\ndata: {"request_id":"req-d","title":"Delete temp files","session_id":"s-conc"}\n\n',
      ));
    });
    await waitFor(() => {
      expect(screen.getAllByRole('region', { name: /approval needed/i })).toHaveLength(2);
    });
    const pairRegions = screen.getAllByRole('region', { name: /approval needed/i });
    fireEvent.click(within(pairRegions[1]).getByRole('button', { name: /^deny$/i }));
    await waitFor(() => expect(screen.queryByText('Delete temp files')).toBeNull());
    expect(screen.getByText('Inspect logs')).toBeInTheDocument();
    expect(approvalPosts).toEqual([
      { request_id: 'req-a', approved: true },
      { request_id: 'req-d', approved: false },
    ]);

    await act(async () => {
      controller?.enqueue(enc.encode('event: chunk\ndata: {"content":" Still checking."}\n\n'));
    });
    expect(screen.getByText('Inspect logs')).toBeInTheDocument();

    await act(async () => {
      controller?.enqueue(enc.encode('event: done\ndata: {"session_id":"s-conc"}\n\n'));
      controller?.close();
    });
    await waitFor(() => expect(screen.queryByText('Inspect logs')).toBeNull());
  });

  it('scopes a failed approval POST error to only that concurrent approval card', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    let controller: ReadableStreamDefaultController<Uint8Array> | null = null;
    const enc = new TextEncoder();
    const approvalPosts: Array<{ request_id?: string; approved?: boolean }> = [];

    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      const sUrl = String(url);
      if (sUrl.endsWith('/agents/approval/seen')) {
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }
      if (sUrl.endsWith('/agents/approval')) {
        const body = JSON.parse(String(init?.body ?? '{}')) as { request_id?: string; approved?: boolean };
        approvalPosts.push(body);
        if (body.request_id === 'req-err') {
          return new Response(JSON.stringify({ detail: 'Approve this action on your paired desktop.' }), {
            status: 409,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }
      return new Response(new ReadableStream({
        start(c) { controller = c; },
      }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
    });
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Two approvals' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    await waitFor(() => expect(controller).not.toBeNull());

    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: approval_request\ndata: {"request_id":"req-err","title":"Desktop action","session_id":"s-err"}\n\n' +
        'event: approval_request\ndata: {"request_id":"req-ok","title":"Local check","session_id":"s-err"}\n\n',
      ));
    });
    await waitFor(() => {
      expect(screen.getAllByRole('region', { name: /approval needed/i })).toHaveLength(2);
    });

    const [errRegion, okRegion] = screen.getAllByRole('region', { name: /approval needed/i });
    fireEvent.click(within(errRegion).getByRole('button', { name: /^approve$/i }));

    // Error appears only on req-err; req-ok stays unaffected and actionable
    expect(await within(errRegion).findByRole('alert')).toHaveTextContent(
      'Approve this action on your paired desktop.',
    );
    expect(within(okRegion).queryByRole('alert')).toBeNull();
    expect(within(okRegion).getByRole('button', { name: /^approve$/i })).not.toBeDisabled();
    expect(within(okRegion).getByRole('button', { name: /^deny$/i })).not.toBeDisabled();

    fireEvent.click(within(okRegion).getByRole('button', { name: /^approve$/i }));
    await waitFor(() => expect(screen.queryByText('Local check')).toBeNull());
    expect(screen.getByText('Desktop action')).toBeInTheDocument();
    expect(approvalPosts).toEqual([
      { request_id: 'req-err', approved: true },
      { request_id: 'req-ok', approved: true },
    ]);

    await act(async () => {
      controller?.enqueue(enc.encode('event: done\ndata: {"session_id":"s-err"}\n\n'));
      controller?.close();
    });
    await waitFor(() => expect(screen.queryByText('Desktop action')).toBeNull());
  });

  it('upserts duplicate approval_request events by request_id without creating duplicate cards', async () => {
    localStorage.setItem('quickAskMode', 'keyboard');
    let controller: ReadableStreamDefaultController<Uint8Array> | null = null;
    const enc = new TextEncoder();
    const seenIds: string[] = [];

    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      const sUrl = String(url);
      if (sUrl.endsWith('/agents/approval/seen')) {
        const body = JSON.parse(String(init?.body ?? '{}')) as { request_id?: string };
        if (body.request_id) seenIds.push(body.request_id);
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }
      return new Response(new ReadableStream({
        start(c) { controller = c; },
      }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
    });
    vi.stubGlobal('fetch', fetchMock);
    render(<QuickAsk />);

    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Duplicate request' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    await waitFor(() => expect(controller).not.toBeNull());

    await act(async () => {
      controller?.enqueue(enc.encode(
        'event: approval_request\ndata: {"request_id":"req-dup","title":"Initial title","session_id":"s-dup"}\n\n' +
        'event: approval_request\ndata: {"request_id":"req-second","title":"Second card","session_id":"s-dup"}\n\n' +
        'event: approval_request\ndata: {"request_id":"req-dup","title":"Updated title","session_id":"s-dup"}\n\n',
      ));
    });

    await waitFor(() => {
      expect(screen.getAllByRole('region', { name: /approval needed/i })).toHaveLength(2);
    });
    const regions = screen.getAllByRole('region', { name: /approval needed/i });
    expect(within(regions[0]).getByText('Updated title')).toBeInTheDocument();
    expect(screen.queryByText('Initial title')).toBeNull();
    expect(within(regions[1]).getByText('Second card')).toBeInTheDocument();
    expect(seenIds).toEqual(['req-dup', 'req-second']);

    await act(async () => {
      controller?.enqueue(enc.encode('event: done\ndata: {"session_id":"s-dup"}\n\n'));
      controller?.close();
    });
    await waitFor(() => expect(screen.queryAllByRole('region', { name: /approval needed/i })).toHaveLength(0));
  });
});
