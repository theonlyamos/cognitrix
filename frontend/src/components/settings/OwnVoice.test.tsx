import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { OwnVoiceSettings } from './OwnVoice';
import { getSpeechPrefs } from '@/lib/speech';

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

function options(own: string[]) {
  return {
    data: {
      max_chars: 4000,
      providers: [{
        id: 'fish', label: 'Fish Audio', ready: true, custom_voices: true, voices: own, own_voices: own,
        voice_labels: Object.fromEntries(own.map((v) => [v, v === MINE ? 'Kofi' : 'Ama'])),
      }],
    },
  };
}

describe('OwnVoiceSettings', () => {
  beforeEach(() => {
    localStorage.clear();
    apiGet.mockReset().mockResolvedValue(options([MINE]));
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
    const make = screen.getByRole('button', { name: 'Make voice' });
    expect(make).toBeDisabled();
    fireEvent.click(screen.getByRole('checkbox'));
    apiGet.mockResolvedValue(options([MINE, NEW]));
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
    apiGet.mockResolvedValue(options([]));
    fireEvent.click(screen.getByRole('button', { name: 'Delete for good' }));
    await waitFor(() => expect(apiDelete).toHaveBeenCalledWith(`/audio/fish/voices/${MINE}`));
  });

  it('asks for a Fish Audio key first', async () => {
    apiGet.mockResolvedValue({ data: { max_chars: 0, providers: [{ id: 'fish', label: 'Fish Audio', ready: false, voices: [] }] } });
    render(<OwnVoiceSettings />);
    expect(await screen.findByText(/add its key under Voice input/)).toBeInTheDocument();
  });
});
