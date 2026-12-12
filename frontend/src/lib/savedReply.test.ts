import { describe, expect, it } from 'vitest';
import type { ChatMessage } from '@/context/SessionContext';
import { chatToMarkdown } from '@/lib/chatExport';
import { thinkingLive, withSavedReply, withThinkingTime } from '@/lib/savedReply';
import { speakableText } from '@/lib/speech';

const user: ChatMessage = { id: 'u', role: 'user', content: 'Is it true?' };

describe('saved reply steps', () => {
  it('replaces a streamed row with its saved words and thinking, then starts a new row', () => {
    let rows: ChatMessage[] = [user, { id: 'a', role: 'assistant', content: '<think>Explain </think> tags</think>\nUse <think>x</think>.' }];
    rows = withThinkingTime(rows, 4000);
    rows = withSavedReply(rows, { words: 'Use <think>x</think>.', thinking: 'Explain </think> tags', ms: 4000 });
    expect(rows[1]).toMatchObject({ content: 'Use <think>x</think>.', thinking: 'Explain </think> tags', thinkingMs: 4000, plain: true, closed: true });
    // A time that comes after the row is closed belongs to the next one.
    expect(withThinkingTime(rows, 9000)).toBe(rows);
  });

  it('gives a round that only thought a row of its own', () => {
    const rows = withSavedReply([user, { id: 't', role: 'tool', content: '', tools: [] }], { words: '', thinking: 'Still unsure', ms: 2000 }, 'Writer');
    expect(rows[2]).toMatchObject({ role: 'assistant', content: '', thinking: 'Still unsure', speaker: 'Writer', closed: true });
  });

  it('keeps saved words as they are in export and read-aloud', () => {
    const saved: ChatMessage = { id: 'a', role: 'assistant', content: 'Write <think>VISIBLE_SAMPLE</think> here.', plain: true, thinking: 'Plan' };
    expect(chatToMarkdown('T', 'Agent', [saved])).toContain('VISIBLE_SAMPLE');
    expect(speakableText(saved.content, { plain: true })).toContain('VISIBLE_SAMPLE');
    // Inline thinking (older chats, coding agent CLIs) is still left out.
    const inline: ChatMessage = { id: 'b', role: 'assistant', content: '<think>Plan</think>\nDone.' };
    expect(chatToMarkdown('T', 'Agent', [inline])).not.toContain('Plan');
    expect(speakableText(inline.content)).not.toContain('Plan');
  });
});

describe('timing each thinking block', () => {
  it('records which blocks a time covers, so a later block is live again', () => {
    let rows: ChatMessage[] = [user, { id: 'a', role: 'assistant', content: '<think>Look' }];
    rows = withThinkingTime(rows, 2000);
    expect(thinkingLive(rows[1])).toBe(false);
    rows = [user, { ...rows[1], content: '<think>Look</think>\nFound it.\n<think>Again' }];
    expect(thinkingLive(rows[1])).toBe(true);
    rows = withThinkingTime(rows, 5000);
    expect(rows[1]).toMatchObject({ thinkingMs: 5000, thinkingTimedBlocks: 2 });
    expect(thinkingLive(rows[1])).toBe(false);
  });
});
