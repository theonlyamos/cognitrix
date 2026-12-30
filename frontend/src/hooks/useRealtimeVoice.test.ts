import { createElement } from 'react';
import { act, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { api } from '@/lib/api';
import { LiveVoicePanel } from '@/components/LiveVoice';
import { SessionProvider } from '@/context/SessionContext';
import Home from '@/pages/Home';
import {
  approvalToolResult,
  buildDesktopProgressFrame,
  fromPcm16,
  toPcm16,
  useRealtimeVoice,
} from '@/hooks/useRealtimeVoice';
import { getLiveVoicePrefs, setLiveVoicePrefs } from '@/lib/liveVoice';

const homeHarness = vi.hoisted(() => ({
  onMessage: null as null | ((event: Record<string, unknown>) => void),
  emptyList: [] as unknown[],
  refetch: vi.fn(),
  setData: vi.fn(),
  agents: [{ id: 'agent-1', name: 'Ada', llm: { provider: 'openai', model: 'gpt-6.2-sol' } }],
  chats: [{ id: 'c1', title: 'Voice Desktop', message_count: 2, kind: 'agent', agent_id: 'agent-1', team_id: null }],
}));

vi.mock('@/hooks/useResource', () => ({
  useResource: (path: string | null) => ({
    data: path === '/agents'
      ? homeHarness.agents
      : path === '/sessions/chats' || path?.startsWith('/sessions/agents/')
        ? homeHarness.chats
        : homeHarness.emptyList,
    loading: false,
    error: null,
    loadedPath: path,
    refetch: homeHarness.refetch,
    setData: homeHarness.setData,
  }),
}));

vi.mock('@/hooks/useSSE', () => ({
  useSSE: ({ onMessage }: { onMessage: (event: Record<string, unknown>) => void }) => {
    homeHarness.onMessage = onMessage;
    return { isConnected: true, error: null, reconnect: vi.fn(), streamId: 'stream-1' };
  },
}));

vi.mock('@/components/MarkdownMessage', () => ({
  default: ({ content }: { content: string }) => createElement('div', null, content),
}));

class FakeWebSocket {
  static OPEN = 1;
  static CLOSED = 3;
  static instances: FakeWebSocket[] = [];
  readyState = FakeWebSocket.OPEN;
  binaryType = 'blob';
  sent: Array<string | ArrayBuffer> = [];
  onmessage: ((e: MessageEvent) => void) | null = null;
  onclose: (() => void) | null = null;
  url: string;

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.instances.push(this);
  }

  send(data: string | ArrayBuffer) {
    this.sent.push(data);
  }

  close() {
    this.readyState = FakeWebSocket.CLOSED;
  }

  emitJson(payload: Record<string, unknown>) {
    this.onmessage?.({ data: JSON.stringify(payload) } as MessageEvent);
  }
}

function makeFakeAudioEnv() {
  const stopTrack = vi.fn();
  const getUserMedia = vi.fn().mockResolvedValue({
    getTracks: () => [{ stop: stopTrack }],
  });
  Object.defineProperty(navigator, 'mediaDevices', {
    configurable: true,
    value: { getUserMedia },
  });

  class FakeAudioContext {
    state = 'running';
    sampleRate = 16000;
    currentTime = 0;
    destination = {};
    createMediaStreamSource() { return { connect: vi.fn(), disconnect: vi.fn() }; }
    createAnalyser() { return { fftSize: 1024, connect: vi.fn(), disconnect: vi.fn() }; }
    createScriptProcessor() { return { onaudioprocess: null, connect: vi.fn(), disconnect: vi.fn() }; }
    createGain() { return { gain: { value: 0 }, connect: vi.fn(), disconnect: vi.fn() }; }
    close() { return Promise.resolve(); }
    resume() { return Promise.resolve(); }
  }
  vi.stubGlobal('AudioContext', FakeAudioContext);
  vi.stubGlobal('WebSocket', FakeWebSocket);
}

describe('realtime voice', () => {
  afterEach(() => {
    FakeWebSocket.instances = [];
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    localStorage.removeItem('liveVoicePrefs');
  });

  it('turns samples into 16-bit PCM and back', () => {
    const pcm = toPcm16(new Float32Array([0, 0.5, -0.5, 1, -1, 2]));
    expect(Array.from(new Int16Array(pcm))).toEqual([0, 16383, -16384, 32767, -32768, 32767]);
    const back = fromPcm16(pcm);
    expect(back[1]).toBeCloseTo(0.5, 3);
    expect(back[4]).toBe(-1);
  });

  it('passes an approval on only when the person said the same', () => {
    expect(approvalToolResult(true, 'yes go ahead').result).toBe('yes');
    expect(approvalToolResult(false, 'no thanks').result).toBe('no');
    expect(approvalToolResult(true, 'no').result).toBeNull();
    expect(approvalToolResult(true, 'hmm what is it').result).toBeNull();
    const high = approvalToolResult(true, 'yes', 'high');
    expect(high.result).toBeNull();
    expect(high.output).toContain('approve');
    expect(approvalToolResult(true, 'approve', 'high').result).toBe('yes');
  });

  it('defaults to the live model and keeps the service and model picked', () => {
    localStorage.removeItem('liveVoicePrefs');
    expect(getLiveVoicePrefs()).toMatchObject({ engine: 'realtime', liveProvider: '', liveModel: '', desktopMode: false });
    setLiveVoicePrefs({ engine: 'classic', liveProvider: 'google', liveModel: 'gemini-4-live', desktopMode: true });
    expect(getLiveVoicePrefs()).toMatchObject({ engine: 'classic', liveProvider: 'google', liveModel: 'gemini-4-live', desktopMode: true });
    localStorage.setItem('liveVoicePrefs', JSON.stringify({ engine: 'x', liveProvider: 'fish', desktopMode: 'bad' }));
    expect(getLiveVoicePrefs()).toMatchObject({ engine: 'realtime', liveProvider: '', desktopMode: false });
  });

  it('builds desktop progress frames only when desktopMode and busy are active', () => {
    expect(buildDesktopProgressFrame({ name: 'open_app', label: 'Gmail' }, { desktopMode: true, busy: true }))
      .toEqual({ type: 'progress', tool: 'open_app', label: 'Gmail' });
    expect(buildDesktopProgressFrame({ name: 'open_app', label: 'Gmail' }, { desktopMode: false, busy: true }))
      .toBeNull();
    expect(buildDesktopProgressFrame({ name: 'open_app', label: 'Gmail' }, { desktopMode: true, busy: false }))
      .toBeNull();
    expect(buildDesktopProgressFrame(null, { desktopMode: true, busy: true })).toBeNull();
  });

  it('falls back to classic mode cleanly when /audio/live returns mode="classic"', async () => {
    makeFakeAudioEnv();
    vi.spyOn(api, 'post').mockResolvedValue({
      data: {
        mode: 'classic',
        path: '',
        provider: 'classic',
        stt_provider: 'local',
        stt_ready: true,
        tts_provider: 'local',
        reason: 'No realtime voice API key is configured; using classic voice mode.',
      },
    } as never);

    const onFallback = vi.fn();
    renderHook(() => useRealtimeVoice({
      enabled: true,
      busy: false,
      approvals: [],
      question: null,
      agentName: 'Ada',
      lastReply: null,
      onSend: vi.fn().mockResolvedValue(true),
      onStop: vi.fn(),
      onApproval: vi.fn(),
      onAnswer: vi.fn(),
      onExit: vi.fn(),
      onFallback,
    }));

    await waitFor(() => expect(onFallback).toHaveBeenCalledTimes(1));
    expect(onFallback.mock.calls[0][0]).toMatch(/classic voice mode/i);
    expect(FakeWebSocket.instances.length).toBe(0);
  });

  it('passes desktop_mode to /audio/live, handles partial_user_text, and forwards progress frames', async () => {
    makeFakeAudioEnv();
    setLiveVoicePrefs({ desktopMode: true });
    const postSpy = vi.spyOn(api, 'post').mockResolvedValue({
      data: {
        path: 'audio/live/socket?ticket=t1',
        provider: 'openai',
        model: 'gpt-realtime',
        voice: 'marin',
        input_rate: 24000,
        output_rate: 24000,
        desktop_mode: true,
      },
    } as never);

    const baseOpts = {
      enabled: true,
      busy: false,
      approvals: [],
      question: null,
      agentName: 'Ada',
      lastReply: null,
      onSend: vi.fn().mockResolvedValue(true),
      onStop: vi.fn(),
      onApproval: vi.fn(),
      onAnswer: vi.fn(),
      onExit: vi.fn(),
      onFallback: vi.fn(),
      activeTool: null as { name: string; label?: string } | null,
    };

    const { result, rerender } = renderHook((props) => useRealtimeVoice(props), {
      initialProps: baseOpts,
    });

    await waitFor(() => expect(FakeWebSocket.instances.length).toBe(1));
    expect(postSpy).toHaveBeenCalledWith('/audio/live', expect.objectContaining({ desktop_mode: true }));
    expect(result.current.desktopMode).toBe(true);

    const ws = FakeWebSocket.instances[0];
    act(() => {
      ws.emitJson({
        type: 'ready',
        provider: 'openai',
        model: 'gpt-realtime',
        input_rate: 24000,
        output_rate: 24000,
        desktop_mode: true,
      });
    });

    act(() => {
      ws.emitJson({ type: 'partial_user_text', text: 'check open windows' });
    });
    expect(result.current.heard).toBe('check open windows');

    // Forward progress frame when busy + activeTool + desktopMode.
    rerender({ ...baseOpts, busy: true, activeTool: { name: 'open_app', label: 'Gmail' } });
    await waitFor(() => {
      expect(ws.sent).toContain(JSON.stringify({ type: 'progress', tool: 'open_app', label: 'Gmail' }));
    });

    // Re-rendering with the same tool doesn't duplicate the progress frame.
    const countAfterFirst = ws.sent.length;
    rerender({ ...baseOpts, busy: true, activeTool: { name: 'open_app', label: 'Gmail' } });
    expect(ws.sent.length).toBe(countAfterFirst);

    // Changing tool sends the new progress frame.
    rerender({ ...baseOpts, busy: true, activeTool: { name: 'click_element', label: 'Submit' } });
    await waitFor(() => {
      expect(ws.sent).toContain(JSON.stringify({ type: 'progress', tool: 'click_element', label: 'Submit' }));
    });
  });

  it('toggles Desktop mode in LiveVoicePanel options drawer and persists preference', () => {
    const live = {
      phase: 'listening' as const,
      muted: false,
      heard: '',
      said: '',
      error: null,
      needsSetup: false,
      analyser: null,
      toggleMute: vi.fn(),
      interrupt: vi.fn(),
      retry: vi.fn(),
      say: vi.fn().mockResolvedValue(undefined),
      engine: { provider: 'openai', model: 'gpt-realtime' },
      fallback: null,
      desktopMode: false,
    };

    render(
      createElement(
        MemoryRouter,
        null,
        createElement(LiveVoicePanel, { live, approvals: [], question: null, onExit: vi.fn() }),
      ),
    );

    const optionsBtn = screen.getByRole('button', { name: /options/i });
    fireEvent.click(optionsBtn);

    expect(
      screen.getByText('Narrate desktop actions and pre-fetch read-only context while you speak'),
    ).toBeTruthy();

    const checkbox = screen.getByLabelText(/Desktop mode/i) as HTMLInputElement;
    expect(checkbox.checked).toBe(false);
    fireEvent.click(checkbox);
    expect(checkbox.checked).toBe(true);
    expect(getLiveVoicePrefs().desktopMode).toBe(true);
  });

  it('wires active running tool from Home SSE events to realtime Desktop mode progress frames', async () => {
    makeFakeAudioEnv();
    setLiveVoicePrefs({ engine: 'realtime', desktopMode: true });
    localStorage.setItem('selectedAgentId', 'agent-1');
    localStorage.setItem('chatSession:agent-1', 'c1');
    Element.prototype.scrollTo = vi.fn();
    Element.prototype.scrollIntoView = vi.fn();
    vi.stubGlobal('IntersectionObserver', class {
      observe() {}
      unobserve() {}
      disconnect() {}
      takeRecords() { return []; }
    });

    vi.spyOn(api, 'get').mockImplementation(async (path: string) => {
      if (path === '/sessions/c1/chat') {
        return { data: [{ role: 'user', type: 'text', content: 'Open Gmail' }] } as never;
      }
      if (path === '/sessions/c1/model') return { data: { chat_model: {} } } as never;
      return { data: [] } as never;
    });
    vi.spyOn(api, 'post').mockImplementation(async (path: string) => {
      if (path === '/audio/live') {
        return {
          data: {
            path: 'audio/live/socket?ticket=t-home',
            provider: 'openai',
            model: 'gpt-realtime',
            voice: 'marin',
            input_rate: 24000,
            output_rate: 24000,
            desktop_mode: true,
          },
        } as never;
      }
      return { data: { session_id: 'c1' } } as never;
    });

    await import('@/components/MarkdownMessage');

    render(
      createElement(
        MemoryRouter,
        { initialEntries: ['/home?chat=c1'], future: { v7_relativeSplatPath: true, v7_startTransition: true } },
        createElement(SessionProvider, null, createElement(Home)),
      ),
    );

    await waitFor(() => expect(screen.getByText('Open Gmail')).toBeInTheDocument(), { timeout: 5000 });

    // Start live voice mode from the composer button.
    fireEvent.click(screen.getByRole('button', { name: 'Live voice mode' }));
    await waitFor(() => expect(FakeWebSocket.instances.length).toBe(1), { timeout: 5000 });
    const ws = FakeWebSocket.instances[0];

    act(() => {
      ws.emitJson({
        type: 'ready',
        provider: 'openai',
        model: 'gpt-realtime',
        input_rate: 24000,
        output_rate: 24000,
        desktop_mode: true,
      });
    });

    // Simulate the live model invoking ask_agent so Home becomes busy, then a tool starts via SSE.
    act(() => {
      ws.emitJson({
        type: 'tool',
        call_id: 'call-1',
        name: 'ask_agent',
        args: { request: 'Open Gmail for me' },
      });
    });

    await waitFor(() => expect(api.post).toHaveBeenCalledWith(
      '/agents/chat',
      expect.objectContaining({ message: 'Open Gmail for me' }),
    ), { timeout: 5000 });

    act(() => {
      homeHarness.onMessage?.({
        type: 'tool',
        session_id: 'c1',
        status: 'started',
        tool_name: 'open_app',
        tool_call_id: 'tc-1',
        params: JSON.stringify({ app: 'Gmail' }),
      });
    });

    await waitFor(() => {
      expect(ws.sent).toContain(JSON.stringify({
        type: 'progress',
        tool: 'open_app',
        label: 'Gmail',
        details: { app: 'Gmail' },
      }));
    }, { timeout: 5000 });
  });
});
