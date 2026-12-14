import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { RecordingCard, RecordingCards } from './RecordingCard';
import type { Recording } from '@/lib/recordings';

const blob = vi.hoisted(() => vi.fn((_id: string, _v: string, enabled: boolean, endpoint?: string) =>
  ({ url: enabled ? `blob:${endpoint}` : null, state: enabled ? 'ready' : 'idle', retry: () => {} })));
vi.mock('@/hooks/useArtifactBlob', () => ({ useArtifactBlob: blob }));

const rec = (extra: Partial<Recording> = {}): Recording => ({
  id: 'r1', source: 'browser', run_id: 'run1', chat_id: null, started_at: '2026-12-14T10:00:00Z',
  duration_s: 75, size: 1000, mime: 'video/webm', status: 'ready', ...extra,
});

describe('RecordingCard', () => {
  it('plays a ready recording with native controls, labelled by where it was made', () => {
    const { container } = render(<RecordingCard recording={rec()} />);
    const video = container.querySelector('video')!;
    expect(video).toHaveAttribute('controls');
    expect(video).toHaveAttribute('preload', 'metadata');
    expect(video.getAttribute('src')).toBe('blob:/recordings/r1/video');  // fetched signed in, not a bare src
    expect(screen.getByRole('figure', { name: 'Recording from Your browser' })).toBeInTheDocument();
    expect(screen.getByText('1:15')).toBeInTheDocument();
  });

  it('shows the desktop label, the recording state and the failed state', () => {
    const { rerender, container } = render(<RecordingCard recording={rec({ source: 'desktop', status: 'recording' })} />);
    expect(screen.getByText('Sandbox desktop')).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent('Recording…');
    expect(container.querySelector('video')).toBeNull();
    rerender(<RecordingCard recording={rec({ status: 'failed' })} />);
    expect(screen.getByRole('note')).toHaveTextContent('This recording failed.');
  });

  it('says so when the video cannot be played', () => {
    const { container } = render(<RecordingCard recording={rec()} />);
    fireEvent.error(container.querySelector('video')!);
    expect(screen.getByRole('note')).toHaveTextContent("Couldn't play this recording.");
  });

  it('shows nothing for an empty list', () => {
    const { container } = render(<RecordingCards recordings={[]} />);
    expect(container).toBeEmptyDOMElement();
  });
});
