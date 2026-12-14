import { describe, expect, it } from 'vitest';
import { parseRecordingEvent, parseRecordings, placeRecordings, recordingVideoUrl, recordingsPath, type Recording } from './recordings';

const rec = (id: string, started_at: string | null, extra: Partial<Recording> = {}): Recording => ({
  id, source: 'browser', run_id: null, chat_id: 'c1', started_at, duration_s: 12, size: 100, mime: 'video/webm', status: 'ready', ...extra,
});

describe('recordings', () => {
  it('builds the list path and the video link', () => {
    expect(recordingsPath({ runId: 'r 1' })).toBe('/recordings?run_id=r%201');
    expect(recordingsPath({ chatId: 'c1' })).toBe('/recordings?chat_id=c1');
    expect(recordingsPath({})).toBeNull();
    expect(recordingVideoUrl('a/b')).toMatch(/\/api\/v1\/recordings\/a%2Fb\/video$/);
  });

  it('keeps well-formed rows, oldest first, with safe defaults', () => {
    const list = parseRecordings({
      recordings: [
        { id: 'b', source: 'desktop', started_at: '2026-12-14 10:05:00', status: 'recording' },
        { id: 'a', source: 'weird', started_at: '2026-12-14T10:00:00Z', status: 'odd', duration_s: 'x' },
        { source: 'browser' },
        null,
      ],
    });
    expect(list.map((r) => [r.id, r.source, r.status, r.duration_s])).toEqual([
      ['a', 'browser', 'ready', null],
      ['b', 'desktop', 'recording', null],
    ]);
    expect(parseRecordings(null)).toEqual([]);
    expect(parseRecordings([])).toEqual([]);
  });

  it('reads the live event', () => {
    expect(parseRecordingEvent({ type: 'recording', id: 'x', state: 'started' })).toEqual({ id: 'x', state: 'started' });
    expect(parseRecordingEvent({ type: 'recording', id: 'x', state: 'paused' })).toBeNull();
    expect(parseRecordingEvent({ type: 'tool', id: 'x', state: 'started' })).toBeNull();
  });

  it('places each recording under the last message of the turn it started in', () => {
    const messages = [
      { id: 'u1', role: 'user', timestamp: '2026-12-14T10:00:00Z' },
      { id: 't1', role: 'tool' },
      { id: 'a1', role: 'assistant' },
      { id: 's1', role: 'user', steered: true, timestamp: '2026-12-14T10:02:00Z' },
      { id: 'a1b', role: 'assistant' },
      { id: 'u2', role: 'user', timestamp: '2026-12-14T10:10:00Z' },
      { id: 'a2', role: 'assistant' },
    ];
    const placed = placeRecordings(messages, [
      rec('first', '2026-12-14 10:01:00'),
      rec('second', '2026-12-14 10:11:00'),
      rec('unknown', null),
      rec('before', '2026-12-14 09:00:00'),
      // Two seconds before the person's message: this device's clock is ahead.
      rec('skew', '2026-12-14 10:09:58'),
    ]);
    expect(placed.get('a1b')?.map((r) => r.id)).toEqual(['first']);
    expect(placed.get('a2')?.map((r) => r.id)).toEqual(['second', 'unknown', 'before', 'skew']);
  });

  it('puts a new recording in the running turn when that turn has no time yet', () => {
    const messages = [
      { id: 'u1', role: 'user', timestamp: '2026-12-14T10:00:00Z' },
      { id: 'a1', role: 'assistant' },
      { id: 'u2', role: 'user' },
      { id: 'a2', role: 'assistant' },
    ];
    const placed = placeRecordings(messages, [rec('now', '2026-12-14 10:30:00')]);
    expect(placed.get('a2')?.map((r) => r.id)).toEqual(['now']);
  });
});
