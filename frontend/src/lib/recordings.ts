import { API_BASE } from '@/lib/api';
import { parseServerTime } from '@/lib/plain';

// Screen recordings of an agent's run: the person's own browser, the sandbox
// desktop or a paired computer's screen, kept as a video the run's page and
// the chat can play.

/** 'desktop' is a paired computer's whole screen; 'sandbox' the sandbox desktop. */
export type RecordingSource = 'browser' | 'desktop' | 'sandbox';
export type RecordingStatus = 'recording' | 'ready' | 'failed';

export interface Recording {
  id: string;
  source: RecordingSource;
  run_id: string | null;
  chat_id: string | null;
  started_at: string | null;
  duration_s: number | null;
  size: number | null;
  mime: string | null;
  status: RecordingStatus;
  /** Ready, but not all of the video reached the server. */
  incomplete?: boolean;
}

/** `GET /recordings?run_id=…` or `?chat_id=…`. */
export const recordingsPath = (by: { runId?: string | null; chatId?: string | null }): string | null => {
  if (by.runId) return `/recordings?run_id=${encodeURIComponent(by.runId)}`;
  if (by.chatId) return `/recordings?chat_id=${encodeURIComponent(by.chatId)}`;
  return null;
};

/** The video itself, for a `<video src>` (the server answers Range requests). */
export const recordingVideoUrl = (id: string): string => `${API_BASE}/recordings/${encodeURIComponent(id)}/video`;

const str = (v: unknown): string | null => (typeof v === 'string' && v ? v : null);
const num = (v: unknown): number | null => (typeof v === 'number' && Number.isFinite(v) ? v : null);

/** The server's list, keeping only well-formed rows, oldest first. */
export function parseRecordings(data: unknown): Recording[] {
  const rows = (data as { recordings?: unknown } | null)?.recordings;
  if (!Array.isArray(rows)) return [];
  const out: Recording[] = [];
  for (const row of rows) {
    if (!row || typeof row !== 'object') continue;
    const r = row as Record<string, unknown>;
    const id = str(r.id);
    if (!id) continue;
    out.push({
      id,
      source: r.source === 'desktop' || r.source === 'sandbox' ? r.source : 'browser',
      run_id: str(r.run_id),
      chat_id: str(r.chat_id),
      started_at: str(r.started_at),
      duration_s: num(r.duration_s),
      size: num(r.size),
      mime: str(r.mime),
      status: r.status === 'recording' || r.status === 'failed' ? r.status : 'ready',
      incomplete: r.incomplete === true,
    });
  }
  const at = (r: Recording) => parseServerTime(r.started_at)?.getTime() ?? 0;
  return out.sort((a, b) => at(a) - at(b));
}

/** Live stream event: `{type: 'recording', id, state: 'started' | 'stopped'}`. */
export function parseRecordingEvent(event: { type?: unknown; id?: unknown; state?: unknown }): { id: string; state: 'started' | 'stopped' } | null {
  if (event.type !== 'recording') return null;
  const id = str(event.id);
  if (!id || (event.state !== 'started' && event.state !== 'stopped')) return null;
  return { id, state: event.state };
}

const CLOCK_SKEW_MS = 5_000;

interface PlaceableMessage {
  id: string;
  role: string;
  timestamp?: string;
  steered?: boolean;
}

/**
 * Which message each recording shows under: the last message of the turn that
 * was running when it started. A turn begins at a message the person sent
 * (messages slipped in while the agent worked don't start one). A recording
 * with no readable start time, or one from before the first timed turn, goes
 * to the turn it can best be placed in: the latest one.
 */
export function placeRecordings<M extends PlaceableMessage>(messages: M[], recordings: Recording[]): Map<string, Recording[]> {
  const placed = new Map<string, Recording[]>();
  if (!messages.length || !recordings.length) return placed;
  const starts: number[] = [];
  messages.forEach((m, i) => {
    if (m.role === 'user' && !m.steered) starts.push(i);
  });
  if (!starts.length || starts[0] !== 0) starts.unshift(0);
  // Each turn's last message, and when the turn started (if known).
  const turns = starts.map((start, t) => ({
    lastId: messages[(starts[t + 1] ?? messages.length) - 1].id,
    at: parseServerTime(messages[start].timestamp)?.getTime() ?? null,
  }));
  for (const recording of recordings) {
    const at = parseServerTime(recording.started_at)?.getTime() ?? null;
    let index = turns.length - 1;
    if (at !== null) {
      // The last turn that had started by then. A message sent from this
      // page is stamped by this device's clock, so allow it to run a little
      // ahead of the server's.
      let found = -1;
      turns.forEach((t, i) => {
        if (t.at !== null && t.at <= at + CLOCK_SKEW_MS) found = i;
      });
      // Turns after it with no time at all may be the one running now.
      if (found >= 0 && turns.slice(found + 1).some((t) => t.at !== null)) index = found;
    }
    const turn = turns[index];
    const list = placed.get(turn.lastId) ?? [];
    list.push(recording);
    placed.set(turn.lastId, list);
  }
  return placed;
}
