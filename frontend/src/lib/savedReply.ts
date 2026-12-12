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
  if (!Number.isFinite(ms) || ms < 0 || !last || last.role !== 'assistant' || last.closed) return rows;
  // Which of the row's thinking blocks the time covers: one opened after it
  // (a CLI thinking again after some words) is still live.
  const blocks = thinkBlocks(last.content);
  if (last.thinkingMs === ms && last.thinkingTimedBlocks === blocks) return rows;
  return [...rows.slice(0, -1), { ...last, thinkingMs: ms, thinkingTimedBlocks: blocks }];
}

/** How many <think> blocks a streamed row has opened. */
export const thinkBlocks = (content: string) => content.split('<think>').length - 1;

/**
 * The row is inside a thinking block the server hasn't timed yet: still
 * thinking, so the line counts up instead of saying "Thought for".
 */
export function thinkingLive(message: ChatMessage): boolean {
  if (!/<think>(?![\s\S]*<\/think>)/.test(message.content)) return false;
  if (message.thinkingMs === undefined) return true;
  return thinkBlocks(message.content) > (message.thinkingTimedBlocks ?? 0);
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
