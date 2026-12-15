import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { OwnVoiceSettings } from './OwnVoice';
import { getSpeechPrefs, setSpeechPrefs } from '@/lib/speech';

const apiGet = vi.hoisted(() => vi.fn());
const apiPost = vi.hoisted(() => vi.fn());
const apiPut = vi.hoisted(() => vi.fn());
const apiDelete = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api', () => ({
  api: { get: apiGet, post: apiPost, put: apiPut, delete: apiDelete },
  errorMessage: (_e: unknown, fallback: string) => fallback,
}));

const MINE = 'a'.repeat(32);
const NEW = 'c'.repeat(32);

function options(own: string[], states: Record<string, string> = {}) {
  return {
    data: {
      max_chars: 4000,
      providers: [{
        id: 'fish', label: 'Fish Audio', ready: true, custom_voices: true,
        voices: own.filter((v) => (states[v] ?? 'trained') === 'trained'), own_voices: own, voice_states: states,
        voice_labels: Object.fromEntries(own.map((v) => [v, v === MINE ? 'Kofi' : 'Ama'])),
      }],
    },
  };
}

/** Speech options, the meeting settings and a voice's status, by URL. */
function serve(opts: () => unknown, engine = 'speech', status: () => string = () => 'trained') {
  apiGet.mockImplementation(async (url: string) => {
    if (url === '/meetings/settings') return { data: { voice_engine: engine } };
    if (url.startsWith('/audio/fish/voices/')) return { data: { id: url.split('/').pop(), state: status() } };
    return opts();
  });
}

describe('OwnVoiceSettings', () => {
  beforeEach(() => {
    localStorage.clear();
    apiGet.mockReset();
    serve(() => options([MINE]));
    apiPost.mockReset();
    apiPut.mockReset().mockResolvedValue({ data: {} });
    apiDelete.mockReset().mockResolvedValue({ data: { status: 'deleted' } });
  });

  it('makes a voice from an uploaded recording only with consent, then reads in it', async () => {
    apiPost.mockResolvedValue({ data: { id: NEW, title: 'Ama', state: 'trained' } });
    render(<OwnVoiceSettings />);
    await screen.findByText('Kofi');
    const file = new File([new Uint8Array(200_000)], 'me.mp3', { type: 'audio/mpeg' });
    fireEvent.change(screen.getByLabelText('Recording of your voice'), { target: { files: [file] } });
    await screen.findByText('me.mp3');
    const make = screen.getByRole('button', { name: 'Make voice' });
    expect(make).toBeDisabled();
    fireEvent.click(screen.getByRole('checkbox'));
    serve(() => options([MINE, NEW]));
    fireEvent.click(make);
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/meetings/settings', { speech_provider: 'fish', speech_voice: NEW }));
    expect(apiPost.mock.calls[0][0]).toBe('/audio/fish/voices');
    expect(apiPost.mock.calls[0][2].params).toEqual({ title: 'My voice', consent: true });
    expect(getSpeechPrefs()).toMatchObject({ provider: 'fish', voice: NEW });
  });

  it('deletes one of your voices after asking again', async () => {
    render(<OwnVoiceSettings />);
    await screen.findByText('Kofi');
    fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
    serve(() => options([]));
    fireEvent.click(screen.getByRole('button', { name: 'Delete for good' }));
    await waitFor(() => expect(apiDelete).toHaveBeenCalledWith(`/audio/fish/voices/${MINE}`, undefined));
  });

  it('asks for a Fish Audio key first', async () => {
    serve(() => ({ data: { max_chars: 0, providers: [{ id: 'fish', label: 'Fish Audio', ready: false, voices: [] }] } }));
    render(<OwnVoiceSettings />);
    expect(await screen.findByText(/add its key under Voice input/)).toBeInTheDocument();
  });

  it('keeps the voice in use until a new one finishes training, then switches', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      setSpeechPrefs({ provider: 'fish', voice: MINE });
      let state = 'training';
      apiPost.mockResolvedValue({ data: { id: NEW, title: 'Ama', state: 'training' } });
      render(<OwnVoiceSettings />);
      await screen.findByText('Kofi');
      fireEvent.change(screen.getByLabelText('Recording of your voice'), {
        target: { files: [new File([new Uint8Array(200_000)], 'me.mp3', { type: 'audio/mpeg' })] },
      });
      await screen.findByText('me.mp3');
      fireEvent.click(screen.getByRole('checkbox'));
      serve(() => options([MINE, NEW], { [NEW]: state }), 'speech', () => state);
      fireEvent.click(screen.getByRole('button', { name: 'Make voice' }));
      expect(await screen.findByText('Getting ready…')).toBeInTheDocument();
      expect(apiPut).not.toHaveBeenCalled();
      expect(getSpeechPrefs()).toMatchObject({ voice: MINE });
      await vi.advanceTimersByTimeAsync(4100);
      expect(apiPut).not.toHaveBeenCalled();
      state = 'trained';
      await vi.advanceTimersByTimeAsync(4100);
      await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/meetings/settings', { speech_provider: 'fish', speech_voice: NEW }));
      expect(getSpeechPrefs()).toMatchObject({ provider: 'fish', voice: NEW });
    } finally {
      vi.useRealTimers();
    }
  });

  it('says meetings talking live will not use the voice', async () => {
    serve(() => options([MINE]), 'realtime');
    render(<OwnVoiceSettings />);
    await screen.findByText('Kofi');
    fireEvent.click(screen.getByRole('button', { name: 'Use this voice' }));
    expect(await screen.findByText(/switch meetings to Read aloud/)).toBeInTheDocument();
  });

  it('drops the last file when a new one is turned down', async () => {
    render(<OwnVoiceSettings />);
    await screen.findByText('Kofi');
    const input = screen.getByLabelText('Recording of your voice');
    fireEvent.change(input, { target: { files: [new File([new Uint8Array(200_000)], 'ok.mp3', { type: 'audio/mpeg' })] } });
    expect(await screen.findByText('ok.mp3')).toBeInTheDocument();
    const huge = new File([new Uint8Array(8)], 'huge.mp3', { type: 'audio/mpeg' });
    Object.defineProperty(huge, 'size', { value: 30 * 1024 * 1024 });
    fireEvent.change(input, { target: { files: [huge] } });
    await waitFor(() => expect(screen.queryByText('ok.mp3')).not.toBeInTheDocument());
    fireEvent.click(screen.getByRole('checkbox'));
    expect(screen.getByRole('button', { name: 'Make voice' })).toBeDisabled();
  });

  it('only takes a voice on another Fish account off the list', async () => {
    serve(() => options([MINE], { [MINE]: 'elsewhere' }));
    render(<OwnVoiceSettings />);
    expect(await screen.findByText(/Not on the Fish Audio account you use now/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Use this voice' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
    fireEvent.click(screen.getByRole('button', { name: 'Remove from list' }));
    await waitFor(() => expect(apiDelete).toHaveBeenCalledWith(`/audio/fish/voices/${MINE}`, { params: { local_only: true } }));
  });

  it('keeps the newest file when an older one finishes reading later', async () => {
    const slow: Array<(n: number) => void> = [];
    class FakeContext {
      decodeAudioData() { return new Promise<{ duration: number }>((resolve) => slow.push((n) => resolve({ duration: n }))); }
      close() { return Promise.resolve(); }
    }
    (window as unknown as { AudioContext: unknown }).AudioContext = FakeContext;
    try {
      render(<OwnVoiceSettings />);
      await screen.findByText('Kofi');
      const input = screen.getByLabelText('Recording of your voice');
      const file = (name: string) => Object.assign(new File([new Uint8Array(100)], name, { type: 'audio/mpeg' }),
        { arrayBuffer: () => Promise.resolve(new ArrayBuffer(8)) });
      fireEvent.change(input, { target: { files: [file('a.mp3')] } });
      fireEvent.change(input, { target: { files: [file('b.mp3')] } });
      await waitFor(() => expect(slow).toHaveLength(2));
      slow[1](30);  // B is read first
      expect(await screen.findByText('Recorded 0:30')).toBeInTheDocument();
      slow[0](20);  // then A, which was replaced
      await new Promise((r) => setTimeout(r, 20));
      expect(screen.getByText('Recorded 0:30')).toBeInTheDocument();
      expect(screen.queryByText('Recorded 0:20')).not.toBeInTheDocument();
    } finally {
      delete (window as unknown as { AudioContext?: unknown }).AudioContext;
    }
  });

  it('a voice picked by hand wins over one that finishes training later', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      let state = 'training';
      apiPost.mockResolvedValue({ data: { id: NEW, title: 'Ama', state: 'training' } });
      render(<OwnVoiceSettings />);
      await screen.findByText('Kofi');
      fireEvent.change(screen.getByLabelText('Recording of your voice'), {
        target: { files: [new File([new Uint8Array(200_000)], 'me.mp3', { type: 'audio/mpeg' })] },
      });
      await screen.findByText('me.mp3');
      fireEvent.click(screen.getByRole('checkbox'));
      serve(() => options([MINE, NEW], { [NEW]: state }), 'speech', () => state);
      fireEvent.click(screen.getByRole('button', { name: 'Make voice' }));
      await screen.findByText('Getting ready…');
      fireEvent.click(screen.getByRole('button', { name: 'Use this voice' }));  // Kofi, by hand
      await waitFor(() => expect(getSpeechPrefs()).toMatchObject({ voice: MINE }));
      state = 'trained';
      await vi.advanceTimersByTimeAsync(9000);
      expect(getSpeechPrefs()).toMatchObject({ voice: MINE });
      expect(apiPut).not.toHaveBeenCalledWith('/meetings/settings', { speech_provider: 'fish', speech_voice: NEW });
    } finally {
      vi.useRealTimers();
    }
  });

  it('checks on a voice still training when the page opens', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      let state = 'training';
      serve(() => options([MINE, NEW], { [NEW]: state }), 'speech', () => state);
      render(<OwnVoiceSettings />);
      await screen.findByText('Getting ready…');
      state = 'trained';
      await vi.advanceTimersByTimeAsync(4100);
      await waitFor(() => expect(screen.queryByText('Getting ready…')).not.toBeInTheDocument());
      expect(screen.getAllByRole('button', { name: 'Use this voice' })).toHaveLength(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it('offers to try meetings again when saving there failed', async () => {
    apiPut.mockRejectedValueOnce(new Error('offline'));
    render(<OwnVoiceSettings />);
    await screen.findByText('Kofi');
    fireEvent.click(screen.getByRole('button', { name: 'Use this voice' }));
    const retry = await screen.findByRole('button', { name: 'Try meetings again' });
    fireEvent.click(retry);
    await waitFor(() => expect(apiPut).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Try meetings again' })).not.toBeInTheDocument());
  });

  it('records uncompressed audio (preferCompressed: false) for Fish voice cloning', async () => {
    const mediaRecorderCtor = vi.fn();
    class SpyMediaRecorder {
      static isTypeSupported = vi.fn(() => true);
      constructor(...args: unknown[]) { mediaRecorderCtor(...args); }
    }
    const stopTrack = vi.fn();
    Object.defineProperty(navigator, 'mediaDevices', {
      configurable: true,
      value: { getUserMedia: vi.fn(async () => ({ getTracks: () => [{ stop: stopTrack }] })) },
    });
    class FakeAudioContext {
      sampleRate = 16000;
      state = 'running';
      destination = {};
      audioWorklet = { addModule: vi.fn(async () => { throw new Error('no worklet'); }) };
      resume = vi.fn(async () => undefined);
      close = vi.fn(async () => undefined);
      createMediaStreamSource = vi.fn(() => ({ connect: vi.fn(), disconnect: vi.fn() }));
      createAnalyser = vi.fn(() => ({ fftSize: 0 }));
      createGain = vi.fn(() => ({ gain: { value: 1 }, connect: vi.fn(), disconnect: vi.fn() }));
      createScriptProcessor = vi.fn(() => ({ connect: vi.fn(), disconnect: vi.fn(), onaudioprocess: null }));
    }
    vi.stubGlobal('MediaRecorder', SpyMediaRecorder);
    vi.stubGlobal('AudioContext', FakeAudioContext);
    try {
      render(<OwnVoiceSettings />);
      await screen.findByText('Kofi');
      fireEvent.click(screen.getByRole('button', { name: 'Record' }));
      await screen.findByRole('button', { name: 'Stop' });
      expect(mediaRecorderCtor).not.toHaveBeenCalled();
      expect(SpyMediaRecorder.isTypeSupported).not.toHaveBeenCalled();
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
