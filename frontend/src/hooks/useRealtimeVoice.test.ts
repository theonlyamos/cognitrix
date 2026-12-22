import { createElement } from 'react';
import { act, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { api } from '@/lib/api';
import { LiveVoicePanel } from '@/components/LiveVoice';
import {
  approvalToolResult,
  buildDesktopProgressFrame,
  fromPcm16,
  toPcm16,
  useRealtimeVoice,
} from '@/hooks/useRealtimeVoice';
import { getLiveVoicePrefs, setLiveVoicePrefs } from '@/lib/liveVoice';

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
});
