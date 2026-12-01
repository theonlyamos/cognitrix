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
    await waitFor(() => expect(apiDelete).toHaveBeenCalledWith(`/audio/fish/voices/${MINE}`));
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
});
