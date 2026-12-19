import { fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { RecordingCard, RecordingCards } from './RecordingCard';
import type { Recording } from '@/lib/recordings';

const readyBlob = vi.hoisted(() => (_id: string, _v: string, enabled: boolean, endpoint?: string) =>
  ({ url: enabled ? `blob:${endpoint}` : null, state: enabled ? 'ready' : 'idle', retry: () => {} }));
const blob = vi.hoisted(() => vi.fn(readyBlob));
vi.mock('@/hooks/useArtifactBlob', () => ({ useArtifactBlob: blob }));

const rec = (extra: Partial<Recording> = {}): Recording => ({
  id: 'r1', source: 'browser', run_id: 'run1', chat_id: null, started_at: '2026-12-14T10:00:00Z',
  duration_s: 75, size: 1000, mime: 'video/webm', status: 'ready', ...extra,
});

describe('RecordingCard', () => {
  beforeEach(() => blob.mockReset().mockImplementation(readyBlob));

  it('downloads nothing until Play is pressed, then plays it with native controls', () => {
    const { container } = render(<RecordingCard recording={rec()} />);
    expect(container.querySelector('video')).toBeNull();
    expect(blob.mock.calls.every(([, , enabled]) => !enabled)).toBe(true);
    expect(screen.getByRole('figure', { name: 'Recording from Your browser' })).toBeInTheDocument();
    expect(screen.getByText('1:15')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /^Play recording from / }));
    expect(blob).toHaveBeenLastCalledWith('r1', 'original', true, '/recordings/r1/video');
    const video = container.querySelector('video')!;
    expect(video).toHaveAttribute('controls');
    expect(video.autoplay).toBe(true);
    expect(video.getAttribute('src')).toBe('blob:/recordings/r1/video');  // fetched signed in, not a bare src
    expect(screen.queryByRole('button', { name: /^Play recording from / })).toBeNull();
  });

  it('names each Play button by where and when it was recorded', () => {
    render(<>
      <RecordingCard recording={rec()} />
      <RecordingCard recording={rec({ id: 'r2', source: 'sandbox', started_at: '2026-12-13T09:00:00Z' })} />
    </>);
    const names = screen.getAllByRole('button').map((b) => b.getAttribute('aria-label'));
    expect(names[0]).toMatch(/^Play recording from Your browser, .+/);
    expect(names[1]).toMatch(/^Play recording from Sandbox desktop, .+/);
    expect(new Set(names).size).toBe(2);
    for (const button of screen.getAllByRole('button')) expect(button).toHaveTextContent('Play');
  });

  it('shows a loading status while the video downloads', () => {
    blob.mockImplementation((_id: string, _v: string, enabled: boolean) =>
      ({ url: null, state: enabled ? 'loading' : 'idle', retry: () => {} }) as ReturnType<typeof readyBlob>);
    render(<RecordingCard recording={rec()} />);
    fireEvent.click(screen.getByRole('button', { name: /^Play recording from / }));
    expect(screen.getByRole('status', { name: 'Recording from Your browser' })).toHaveAttribute('aria-busy', 'true');
  });

  it('never offers Play for a recording still in progress', () => {
    render(<RecordingCard recording={rec({ status: 'recording' })} />);
    expect(screen.queryByRole('button', { name: /^Play recording from / })).toBeNull();
    expect(blob.mock.calls.every(([, , enabled]) => !enabled)).toBe(true);
  });

  it('shows the desktop label, the recording state and the failed state', () => {
    const { rerender, container } = render(<RecordingCard recording={rec({ source: 'sandbox', status: 'recording' })} />);
    expect(screen.getByText('Sandbox desktop')).toBeInTheDocument();
    rerender(<RecordingCard recording={rec({ source: 'desktop', status: 'recording' })} />);
    expect(screen.getByText('Paired computer screen')).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent('Recording…');
    expect(container.querySelector('video')).toBeNull();
    rerender(<RecordingCard recording={rec({ status: 'failed' })} />);
    expect(screen.getByRole('note')).toHaveTextContent('This recording failed.');
  });

  it('says when part of a recording is missing', () => {
    render(<RecordingCard recording={rec({ incomplete: true })} />);
    expect(screen.getByRole('note')).toHaveTextContent('Part of this recording is missing.');
  });

  it('says so when the video cannot be played', () => {
    const { container } = render(<RecordingCard recording={rec()} />);
    fireEvent.click(screen.getByRole('button', { name: /^Play recording from / }));
    fireEvent.error(container.querySelector('video')!);
    expect(screen.getByRole('note')).toHaveTextContent("Couldn't play this recording.");
  });

  it('shows nothing for an empty list', () => {
    const { container } = render(<RecordingCards recordings={[]} />);
    expect(container).toBeEmptyDOMElement();
  });
});
