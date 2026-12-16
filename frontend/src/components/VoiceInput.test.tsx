import { act, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useState } from 'react';
import { MicButton, VoiceBar, VoiceNotice, useVoiceInput } from './VoiceInput';
import { VoiceSettingsCard } from './VoiceSettingsCard';
import { encodeWav, resample } from '@/lib/wav';
import { formatDuration, insertTranscript, notifyVoiceSettingsChanged } from '@/lib/voice';

const apiGet = vi.hoisted(() => vi.fn());
const apiPost = vi.hoisted(() => vi.fn());
const apiPut = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api', () => ({
  api: { get: apiGet, post: apiPost, put: apiPut },
  API_BASE: '/api/v1',
  errorMessage: (e: unknown, fallback: string) =>
    (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail || fallback,
}));

const recorder = vi.hoisted(() => ({
  start: vi.fn(),
  stop: vi.fn(),
  cancel: vi.fn(),
  state: 'idle' as 'idle' | 'starting' | 'recording',
  lastOpts: null as { preferCompressed?: boolean; onError?: (err: unknown) => void } | null,
}));

vi.mock('@/hooks/useVoiceRecorder', async () => {
  const { useState: useReactState } = await import('react');
  const micErrorMessage = (err?: unknown) =>
    (err as { name?: string })?.name === 'NotReadableError'
      ? 'The microphone is in use by another app.'
      : 'Microphone access is blocked.';
  return {
    micErrorMessage,
    recordingErrorMessage: (err?: unknown) =>
      (err as { name?: string })?.name === 'RecordingTimeoutError'
        ? 'The recording did not finish saving. Try again.'
        : micErrorMessage(err),
    useVoiceRecorder: (opts?: { preferCompressed?: boolean; onError?: (err: unknown) => void }) => {
      recorder.lastOpts = opts ?? null;
      const [state, setState] = useReactState<'idle' | 'starting' | 'recording'>('idle');
      return {
        state,
        elapsed: 3,
        analyser: null,
        start: async (startOpts?: { preferCompressed?: boolean }) => {
          await recorder.start(startOpts);
          setState('recording');
        },
        stop: async () => { setState('idle'); return recorder.stop(); },
        cancel: () => { recorder.cancel(); setState('idle'); },
      };
    },
  };
});

const providers = [
  { id: 'openai', label: 'OpenAI', models: ['gpt-transcribe', 'whisper-1'], default_model: 'gpt-transcribe', needs_key: true, server_key: false, user_key: false, key_hint: null, key_url: 'https://example.com' },
  { id: 'groq', label: 'Groq', models: ['whisper-large-v3-turbo'], default_model: 'whisper-large-v3-turbo', needs_key: true, server_key: true, user_key: false, key_hint: null, key_url: 'https://example.com' },
  {
    id: 'local',
    label: 'Local (Whisper)',
    models: ['tiny', 'base', 'small'],
    default_model: 'base',
    needs_key: false,
    server_key: false,
    user_key: false,
    key_hint: null,
    key_url: '',
    local: {
      available: true,
      backend: 'faster-whisper' as const,
      faster_whisper_installed: true,
      whisper_cpp_configured: false,
      whisper_cpp_found: false,
      models: { tiny: { downloaded: false }, base: { downloaded: false }, small: { downloaded: false } },
      selected_downloaded: false,
    },
  },
];

const settings = (over: Record<string, unknown> = {}) => ({
  provider: '',
  model: '',
  effective: { provider: 'groq', model: 'whisper-large-v3-turbo', ready: true },
  max_seconds: 600,
  providers,
  ...over,
});

function Composer({ initial = '' }: { initial?: string }) {
  const [value, setValue] = useState(initial);
  const voice = useVoiceInput({ onText: (text) => setValue((v) => insertTranscript(v, text).value) });
  return (
    <MemoryRouter>
      {voice.active && <VoiceBar voice={voice} />}
      <textarea aria-label="Message" value={value} onChange={(e) => setValue(e.target.value)} />
      {!voice.active && <MicButton voice={voice} />}
      <VoiceNotice voice={voice} />
    </MemoryRouter>
  );
}

describe('voice input', () => {
  beforeEach(() => {
    apiGet.mockReset();
    apiPost.mockReset();
    apiPut.mockReset();
    recorder.start.mockReset();
    recorder.stop.mockReset();
    recorder.cancel.mockReset();
  });

  it('records, stops, and puts the transcript in the box without sending', async () => {
    apiGet.mockResolvedValue({ data: settings() });
    recorder.stop.mockResolvedValue(new Blob(['x'], { type: 'audio/wav' }));
    apiPost.mockResolvedValue({ data: { text: 'hello there' } });
    render(<Composer initial="Say" />);

    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/audio/settings'));
    fireEvent.click(screen.getByRole('button', { name: 'Voice input' }));
    const stop = await screen.findByRole('button', { name: 'Stop recording' });
    expect(screen.getByText('0:03')).toBeInTheDocument();

    fireEvent.click(stop);
    await waitFor(() => expect(screen.getByLabelText('Message')).toHaveValue('Say hello there'));
    expect(apiPost).toHaveBeenCalledTimes(1);
    expect(apiPost.mock.calls[0][0]).toBe('/audio/transcriptions');
    expect(screen.getByRole('button', { name: 'Voice input' })).toBeInTheDocument();
  });

  it('Escape cancels without transcribing', async () => {
    apiGet.mockResolvedValue({ data: settings() });
    render(<Composer />);
    await waitFor(() => expect(apiGet).toHaveBeenCalled());
    fireEvent.click(screen.getByRole('button', { name: 'Voice input' }));
    await screen.findByRole('button', { name: 'Stop recording' });

    act(() => { window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' })); });
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Stop recording' })).not.toBeInTheDocument());
    expect(recorder.cancel).toHaveBeenCalled();
    expect(apiPost).not.toHaveBeenCalled();
  });

  it('points to Settings when no provider has a key', async () => {
    apiGet.mockResolvedValue({ data: settings({ effective: { provider: '', model: '', ready: false } }) });
    render(<Composer />);
    await waitFor(() => expect(apiGet).toHaveBeenCalled());
    fireEvent.click(screen.getByRole('button', { name: 'Voice input' }));

    expect(await screen.findByRole('link', { name: 'Set it up in Settings' })).toHaveAttribute('href', '/settings/voice');
    expect(recorder.start).not.toHaveBeenCalled();
  });

  it('shows mic and transcription errors', async () => {
    apiGet.mockResolvedValue({ data: settings() });
    recorder.start.mockRejectedValueOnce(Object.assign(new Error('no'), { name: 'NotAllowedError' }));
    render(<Composer />);
    await waitFor(() => expect(apiGet).toHaveBeenCalled());
    fireEvent.click(screen.getByRole('button', { name: 'Voice input' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Microphone access is blocked.');

    recorder.stop.mockResolvedValue(new Blob(['x']));
    apiPost.mockRejectedValue({ response: { data: { detail: 'OpenAI rejected the API key.' } } });
    fireEvent.click(screen.getByRole('button', { name: 'Voice input' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Stop recording' }));
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('OpenAI rejected the API key.'));
  });

  it('uses preferCompressed: false when settings are unavailable or provider is google, and refreshes when settings change', async () => {
    apiGet.mockRejectedValueOnce(new Error('offline')).mockRejectedValueOnce(new Error('offline'));
    render(<Composer />);
    await waitFor(() => expect(apiGet).toHaveBeenCalledTimes(1));
    expect(recorder.lastOpts?.preferCompressed).toBe(false);

    fireEvent.click(screen.getByRole('button', { name: 'Voice input' }));
    await waitFor(() => expect(recorder.start).toHaveBeenCalledWith({ preferCompressed: false }));
    act(() => { window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' })); });

    // Switching to Google Gemini keeps preferCompressed: false.
    apiGet.mockResolvedValueOnce({ data: settings({ effective: { provider: 'google', model: 'gemini-2.5-flash', ready: true } }) });
    act(() => notifyVoiceSettingsChanged());
    await waitFor(() => expect(apiGet).toHaveBeenCalledTimes(3));
    expect(recorder.lastOpts?.preferCompressed).toBe(false);

    // Switching to Groq enables compressed uploads.
    apiGet.mockResolvedValueOnce({ data: settings({ effective: { provider: 'groq', model: 'whisper-large-v3-turbo', ready: true } }) });
    act(() => notifyVoiceSettingsChanged());
    await waitFor(() => expect(recorder.lastOpts?.preferCompressed).toBe(true));

    recorder.start.mockClear();
    fireEvent.click(screen.getByRole('button', { name: 'Voice input' }));
    await waitFor(() => expect(recorder.start).toHaveBeenCalledWith({ preferCompressed: true }));
  });

  it('surfaces mid-recording MediaRecorder errors via onError', async () => {
    apiGet.mockResolvedValue({ data: settings() });
    render(<Composer />);
    await waitFor(() => expect(apiGet).toHaveBeenCalled());
    act(() => {
      recorder.lastOpts?.onError?.(Object.assign(new Error('busy'), { name: 'NotReadableError' }));
    });
    expect(await screen.findByRole('alert')).toHaveTextContent('The microphone is in use by another app.');
  });

  it('cancel while voice settings are still loading never opens the mic', async () => {
    let resolve: (v: unknown) => void = () => undefined;
    apiGet.mockReturnValue(new Promise((r) => { resolve = r; }));
    const { result } = renderHook(() => useVoiceInput({ onText: vi.fn() }));
    let started: Promise<void> = Promise.resolve();
    act(() => { started = result.current.start(); });
    expect(result.current.status).toBe('starting');
    act(() => result.current.cancel());
    expect(result.current.status).toBe('idle');
    await act(async () => { resolve({ data: settings() }); await started; });
    expect(recorder.start).not.toHaveBeenCalled();
    expect(result.current.error).toBeNull();
  });

  it('unmounting while voice settings are still loading never opens the mic', async () => {
    let resolve: (v: unknown) => void = () => undefined;
    apiGet.mockReturnValue(new Promise((r) => { resolve = r; }));
    const { result, unmount } = renderHook(() => useVoiceInput({ onText: vi.fn() }));
    let started: Promise<void> = Promise.resolve();
    act(() => { started = result.current.start(); });
    unmount();
    await act(async () => { resolve({ data: settings() }); await started; });
    expect(recorder.start).not.toHaveBeenCalled();
  });

  it('a second start() while settings load supersedes the first: the mic opens once', async () => {
    let resolve: (v: unknown) => void = () => undefined;
    apiGet.mockReturnValue(new Promise((r) => { resolve = r; }));
    const { result } = renderHook(() => useVoiceInput({ onText: vi.fn() }));
    let first: Promise<void> = Promise.resolve();
    let second: Promise<void> = Promise.resolve();
    act(() => { first = result.current.start(); });
    act(() => { second = result.current.start(); });
    await act(async () => { resolve({ data: settings() }); await Promise.all([first, second]); });
    expect(recorder.start).toHaveBeenCalledTimes(1);
    expect(result.current.status).toBe('recording');
  });

  it('reports a stop timeout with a recording-specific message', async () => {
    apiGet.mockResolvedValue({ data: settings() });
    render(<Composer />);
    await waitFor(() => expect(apiGet).toHaveBeenCalled());
    act(() => {
      recorder.lastOpts?.onError?.(Object.assign(new Error('slow'), { name: 'RecordingTimeoutError' }));
    });
    expect(await screen.findByRole('alert')).toHaveTextContent('The recording did not finish saving.');
  });
});

describe('voice settings', () => {
  beforeEach(() => {
    apiGet.mockReset();
    apiPut.mockReset();
  });

  it('saves the provider, then a key for it, without showing the key back', async () => {
    apiGet.mockResolvedValue({ data: settings() });
    apiPut
      .mockResolvedValueOnce({ data: settings({ provider: 'openai', effective: { provider: 'openai', model: 'gpt-transcribe', ready: false } }) })
      .mockResolvedValueOnce({
        data: settings({
          provider: 'openai',
          effective: { provider: 'openai', model: 'gpt-transcribe', ready: true },
          providers: [{ ...providers[0], user_key: true, key_hint: '…1234' }, providers[1]],
        }),
      });
    render(<VoiceSettingsCard />);

    const provider = await screen.findByLabelText(/PROVIDER/);
    expect(provider).toHaveDisplayValue('Auto (Groq)');
    fireEvent.change(provider, { target: { value: 'openai' } });
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/audio/settings', { provider: 'openai' }));
    expect(await screen.findByText(/No OpenAI key on this engine yet/)).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('OpenAI API key for voice input'), { target: { value: 'sk-abc1234' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save key' }));
    await waitFor(() => expect(apiPut).toHaveBeenLastCalledWith('/audio/settings', { provider: 'openai', api_key: 'sk-abc1234' }));
    expect(await screen.findByText('…1234')).toBeInTheDocument();
    expect(screen.getByLabelText('OpenAI API key for voice input')).toHaveValue('');
  });

  it('saves a custom model on Enter', async () => {
    apiGet.mockResolvedValue({ data: settings({ provider: 'groq', model: '' }) });
    apiPut.mockResolvedValue({ data: settings({ provider: 'groq', model: 'whisper-large-v3' }) });
    render(<VoiceSettingsCard />);

    const model = await screen.findByLabelText(/MODEL/);
    fireEvent.change(model, { target: { value: 'whisper-large-v3' } });
    fireEvent.keyDown(model, { key: 'Enter' });
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/audio/settings', { provider: 'groq', model: 'whisper-large-v3' }));
  });

  it('selects Local (Whisper), picks model size, downloads the model, and hides API key inputs', async () => {
    apiGet.mockResolvedValue({ data: settings() });
    const localBaseSettings = settings({
      provider: 'local',
      model: '',
      effective: { provider: 'local', model: 'base', ready: true },
    });
    const localSmallSettings = settings({
      provider: 'local',
      model: 'small',
      effective: { provider: 'local', model: 'small', ready: true },
    });
    const localSmallDownloaded = settings({
      provider: 'local',
      model: 'small',
      effective: { provider: 'local', model: 'small', ready: true },
      providers: [
        providers[0],
        providers[1],
        {
          ...providers[2],
          local: {
            ...providers[2].local!,
            models: { tiny: { downloaded: false }, base: { downloaded: false }, small: { downloaded: true } },
            selected_downloaded: true,
          },
        },
      ],
    });
    apiPut
      .mockResolvedValueOnce({ data: localBaseSettings })
      .mockResolvedValueOnce({ data: localSmallSettings });
    apiPost.mockResolvedValueOnce({
      data: { model: 'small', backend: 'faster-whisper', downloaded: true, already_present: false, settings: localSmallDownloaded },
    });

    render(<VoiceSettingsCard />);
    const provider = await screen.findByLabelText(/PROVIDER/);
    fireEvent.change(provider, { target: { value: 'local' } });
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/audio/settings', { provider: 'local' }));

    // No API key input for Local (Whisper).
    expect(screen.queryByRole('button', { name: 'Save key' })).not.toBeInTheDocument();
    expect(await screen.findByText(/no API key/i)).toBeInTheDocument();

    // Pick model size 'small'.
    const sizeSelect = screen.getByLabelText(/MODEL SIZE/);
    fireEvent.change(sizeSelect, { target: { value: 'small' } });
    await waitFor(() => expect(apiPut).toHaveBeenLastCalledWith('/audio/settings', { provider: 'local', model: 'small' }));

    // Download the selected model.
    const downloadBtn = await screen.findByRole('button', { name: 'Download model' });
    fireEvent.click(downloadBtn);
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/audio/local/download', { model: 'small' }, { timeout: 600_000 }));
    expect(await screen.findByText(/Model small is downloaded and runs offline/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Download model' })).not.toBeInTheDocument();
  });

  it('hides the Local (Whisper) download button when can_download is false', async () => {
    apiGet.mockResolvedValue({
      data: settings({
        provider: 'local',
        model: 'base',
        effective: { provider: 'local', model: 'base', ready: true },
        providers: [
          providers[0],
          providers[1],
          {
            ...providers[2],
            local: { ...providers[2].local!, can_download: false },
          },
        ],
      }),
    });

    render(<VoiceSettingsCard />);
    expect(await screen.findByText(/Model base will download once/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Download model' })).not.toBeInTheDocument();
  });

  it('dictates in one click with Local (Whisper) using WAV audio', async () => {
    apiGet.mockResolvedValue({
      data: settings({
        provider: 'local',
        model: 'tiny',
        effective: { provider: 'local', model: 'tiny', ready: true },
      }),
    });
    recorder.stop.mockResolvedValue(new Blob(['wav'], { type: 'audio/wav' }));
    apiPost.mockResolvedValue({ data: { text: 'offline dictation works' } });

    render(<Composer />);
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/audio/settings'));
    fireEvent.click(screen.getByRole('button', { name: 'Voice input' }));
    await waitFor(() => expect(recorder.start).toHaveBeenCalledWith({ preferCompressed: false }));
    fireEvent.click(await screen.findByRole('button', { name: 'Stop recording' }));
    await waitFor(() => expect(screen.getByLabelText('Message')).toHaveValue('offline dictation works'));
  });
});

describe('audio helpers', () => {
  it('encodes 16-bit mono WAV', async () => {
    const wav = encodeWav(new Float32Array([0, 1, -1, 0.5]));
    const buffer = await new Promise<ArrayBuffer>((resolve) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result as ArrayBuffer);
      reader.readAsArrayBuffer(wav);
    });
    const bytes = new DataView(buffer);
    expect(wav.type).toBe('audio/wav');
    expect(bytes.byteLength).toBe(44 + 8);
    expect(bytes.getUint32(24, true)).toBe(16000);
    expect(bytes.getInt16(46, true)).toBe(32767);
    expect(bytes.getInt16(48, true)).toBe(-32768);
  });

  it('downsamples 48 kHz to 16 kHz', () => {
    const out = resample(new Float32Array(48000).fill(0.25), 48000);
    expect(out.length).toBe(16000);
    expect(out[100]).toBeCloseTo(0.25);
  });

  it('inserts at the cursor with spacing and formats time', () => {
    expect(insertTranscript('', 'hi')).toEqual({ value: 'hi', cursor: 2 });
    expect(insertTranscript('Hello world', 'big', 6, 6)).toEqual({ value: 'Hello big world', cursor: 9 });
    expect(insertTranscript('ab', '  ')).toEqual({ value: 'ab', cursor: 2 });
    expect(formatDuration(65)).toBe('1:05');
  });
});
