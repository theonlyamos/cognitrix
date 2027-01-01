import type { ChatMessage } from '@/context/SessionContext';
import { findThinkRanges, hasOpenThinkBlock } from '@/components/ThinkingBlock';

/** A reply step the server just saved: its words and its thinking, apart. */
export interface SavedReply {
  words: string;
  thinking?: string;
  ms?: number;
  plain?: boolean;
}

/** Reads a `reply_saved` stream event (sessions/base.py). */
export function parseSavedReply(event: { words?: unknown; thinking?: unknown; ms?: unknown; plain?: unknown }): SavedReply | null {
  if (typeof event.words !== 'string') return null;
  return {
    words: event.words,
    ...(typeof event.thinking === 'string' && event.thinking.trim() ? { thinking: event.thinking } : {}),
    ...(typeof event.ms === 'number' && event.ms > 0 ? { ms: event.ms } : {}),
    ...(typeof event.plain === 'boolean' ? { plain: event.plain } : {}),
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
  const blocks = last.thinkingBlocks ?? thinkBlocks(last.content);
  const nextStream = last.thinkingStream ? ('done' as const) : undefined;
  if (last.thinkingMs === ms && last.thinkingTimedBlocks === blocks && last.thinkingStream === nextStream) return rows;
  return [
    ...rows.slice(0, -1),
    {
      ...last,
      thinkingMs: ms,
      thinkingTimedBlocks: blocks,
      ...(last.thinkingStream ? { thinkingStream: 'done' as const } : {}),
    },
  ];
}

/** How many <think> blocks a streamed row has opened (outside Markdown code). */
export const thinkBlocks = (content: string) => findThinkRanges(content).length;

/**
 * The row is inside a thinking block the server hasn't timed yet: still
 * thinking, so the line counts up instead of saying "Thought for".
 */
export function thinkingLive(message: ChatMessage): boolean {
  if (message.plain) return false;
  if (message.thinkingStream) return !message.closed && message.thinkingStream === 'live';
  if (hasOpenThinkBlock(message.content)) {
    if (message.thinkingMs === undefined) return true;
    return thinkBlocks(message.content) > (message.thinkingTimedBlocks ?? 0);
  }
  return !message.closed && message.thinkingMs === undefined && !message.content.trim() && !!message.thinking?.trim();
}

/**
 * Append a dedicated `thinking` SSE delta onto the active assistant row's
 * `thinking` field without touching `content`. Starts a new assistant row
 * when there isn't an open one.
 */
export function appendThinking(rows: ChatMessage[], delta: string, speaker?: string): ChatMessage[] {
  if (!delta) return rows;
  const last = rows[rows.length - 1];
  if (last && last.role === 'assistant' && !last.closed) {
    if (last.thinkingStream === 'done') {
      const existing = last.thinking ?? '';
      return [
        ...rows.slice(0, -1),
        {
          ...last,
          thinking: existing ? `${existing}\n\n${delta}` : delta,
          thinkingStream: 'live',
          thinkingBlocks: (last.thinkingBlocks ?? 1) + 1,
        },
      ];
    }
    return [
      ...rows.slice(0, -1),
      {
        ...last,
        thinking: (last.thinking ?? '') + delta,
        thinkingStream: 'live',
        thinkingBlocks: last.thinkingBlocks ?? 1,
      },
    ];
  }
  return [...rows, {
    id: `thinking-${Date.now()}-${rows.length}`,
    role: 'assistant',
    content: '',
    thinking: delta,
    thinkingStream: 'live',
    thinkingBlocks: 1,
    timestamp: new Date().toISOString(),
    ...(speaker ? { speaker } : {}),
  }];
}

/**
 * The step being written was saved: its row now holds exactly what was saved
 * (words apart from thinking, as a reload shows it) and is closed, so the
 * next words start a row of their own. A step that only thought, with no row
 * yet, gets one.
 */
export function withSavedReply(rows: ChatMessage[], saved: SavedReply, speaker?: string): ChatMessage[] {
  const last = rows[rows.length - 1];
  const plain = saved.thinking ? true : (saved.plain ?? true);
  const fields = {
    content: saved.words,
    plain,
    closed: true,
    thinkingStream: undefined,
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
