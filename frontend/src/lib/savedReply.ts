import type { ChatMessage } from '@/context/SessionContext';

/** A reply step the server just saved: its words and its thinking, apart. */
export interface SavedReply {
  words: string;
  thinking?: string;
  ms?: number;
}

/** Reads a `reply_saved` stream event (sessions/base.py). */
export function parseSavedReply(event: { words?: unknown; thinking?: unknown; ms?: unknown }): SavedReply | null {
  if (typeof event.words !== 'string') return null;
  return {
    words: event.words,
    ...(typeof event.thinking === 'string' && event.thinking.trim() ? { thinking: event.thinking } : {}),
    ...(typeof event.ms === 'number' && event.ms > 0 ? { ms: event.ms } : {}),
  };
}

/**
 * The server's time for the thinking of the reply being written now. It comes
 * right after the reply's first words (or before its tools), so the reply it
 * times is the last row.
 */
export function withThinkingTime(rows: ChatMessage[], ms: number): ChatMessage[] {
  const last = rows[rows.length - 1];
  if (!Number.isFinite(ms) || ms < 0 || !last || last.role !== 'assistant' || last.closed || last.thinkingMs === ms) return rows;
  return [...rows.slice(0, -1), { ...last, thinkingMs: ms }];
}

/**
 * The step being written was saved: its row now holds exactly what was saved
 * (words apart from thinking, as a reload shows it) and is closed, so the
 * next words start a row of their own. A step that only thought, with no row
 * yet, gets one.
 */
export function withSavedReply(rows: ChatMessage[], saved: SavedReply, speaker?: string): ChatMessage[] {
  const last = rows[rows.length - 1];
  const fields = {
    content: saved.words,
    plain: true,
    closed: true,
    ...(saved.thinking ? { thinking: saved.thinking } : {}),
    ...(saved.ms ? { thinkingMs: saved.ms } : {}),
  };
  if (last && last.role === 'assistant' && !last.closed) {
    return [...rows.slice(0, -1), { ...last, ...fields }];
  }
  if (!saved.words.trim() && !saved.thinking) return rows;
  return [...rows, {
    id: `saved-${Date.now()}-${rows.length}`,
    role: 'assistant',
    timestamp: new Date().toISOString(),
    ...(speaker ? { speaker } : {}),
    ...fields,
  }];
}
