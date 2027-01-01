import type { ChatMessage } from '@/context/SessionContext';
import { thinkingText } from '@/components/ThinkingBlock';
import { thinkBlocks, thinkingLive } from '@/lib/savedReply';

/** A turn's thinking, as Chill shows it: all of it, timed together. */
export interface TurnThought {
  text: string;
  /** The newest row is inside a thinking block the server hasn't timed yet. */
  live: boolean;
  ms?: number;
  /** The live line's clock key: the same as the Full view's, so switching keeps the count. */
  key: string;
}

/**
 * The thinking of one turn's replies. ``liveRow`` is the row being streamed
 * now (the chat's last, while it streams and the turn is on screen), or null.
 */
export function turnThought(replies: ChatMessage[], liveRow: ChatMessage | null): TurnThought | null {
  const parts: string[] = [];
  let ms = 0;
  let timed = false;
  let live = false;
  let key = '';
  for (const m of replies) {
    if (m.role !== 'assistant') continue;
    const separated = Boolean(m.plain || m.thinkingStream);
    const text = m.thinking?.trim() || (separated ? '' : thinkingText(m.content));
    const rowLive = m === liveRow && thinkingLive(m);
    // A block that just opened has no words yet but is already thinking.
    if (!text && !rowLive) continue;
    if (text) parts.push(text);
    if (m.thinkingMs) { ms += m.thinkingMs; timed = true; }
    live = rowLive;
    key = `${m.id}:${m.thinkingBlocks ?? thinkBlocks(m.content)}`;
  }
  return parts.length || live ? { text: parts.join('\n\n'), live, ms: timed ? ms : undefined, key } : null;
}

/**
 * Chill's status line while the turn runs (null: none). Planning or a tool
 * at work says so; otherwise "Thinking…" only while it really is, and
 * "Still working…" once thinking is done and the words haven't come.
 */
export function chillStatus(o: {
  planning: string | null; doing: string | null; waiting: boolean; answer: string | null; thought: TurnThought | null;
  thinking: string; stillWorking: string;
}): string | null {
  if (o.planning || o.doing) return o.planning || o.doing;
  if (o.waiting || !o.answer) return o.thought && !o.thought.live ? o.stillWorking : o.thinking;
  // Thinking again after some words: the live line shows under them.
  return o.thought?.live ? o.thinking : null;
}
