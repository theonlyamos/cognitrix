import { describe, expect, it } from 'vitest';
import type { ChatMessage } from '@/context/SessionContext';
import { chatToMarkdown } from '@/lib/chatExport';
import { appendThinking, parseSavedReply, thinkingLive, withSavedReply, withThinkingTime } from '@/lib/savedReply';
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
    // Code-quoted <think> in non-plain replies stays intact in export.
    const codeMention: ChatMessage = { id: 'c', role: 'assistant', content: '<think>Hidden</think>\nUse `<think>` tags.' };
    const exported = chatToMarkdown('T', 'Agent', [codeMention]);
    expect(exported).not.toContain('Hidden');
    expect(exported).toContain('Use `<think>` tags.');
  });

  it('parses plain flag in parseSavedReply and preserves plain: false on legacy inline replies', () => {
    expect(parseSavedReply({ words: '<think>Plan</think>\nDone.', plain: false })).toEqual({
      words: '<think>Plan</think>\nDone.',
      plain: false,
    });
    expect(parseSavedReply({ words: 'Clean', plain: true, thinking: 'Notes', ms: 1500 })).toEqual({
      words: 'Clean',
      thinking: 'Notes',
      ms: 1500,
      plain: true,
    });
    expect(parseSavedReply({ words: 'Legacy event without plain' })).toEqual({
      words: 'Legacy event without plain',
    });

    const legacy = withSavedReply(
      [user, { id: 'a', role: 'assistant', content: '<think>Plan</think>\nDone.', thinkingStream: 'done' }],
      { words: '<think>Plan</think>\nDone.', plain: false },
    );
    expect(legacy[1]).toMatchObject({ content: '<think>Plan</think>\nDone.', plain: false, closed: true });
    expect(legacy[1].thinkingStream).toBeUndefined();

    // When saved.thinking is truthy, plain is forced true even if plain: false was passed.
    const separated = withSavedReply(
      [user, { id: 'a', role: 'assistant', content: 'Answer', thinkingStream: 'live' }],
      { words: 'Answer', thinking: 'Notes', plain: false },
    );
    expect(separated[1]).toMatchObject({ content: 'Answer', thinking: 'Notes', plain: true, closed: true });
    expect(separated[1].thinkingStream).toBeUndefined();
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

  it('ignores <think> inside backticks, fenced code blocks, and plain replies', () => {
    expect(thinkingLive({ id: 'a1', role: 'assistant', content: 'Use `<think>` in Markdown.' })).toBe(false);
    expect(thinkingLive({ id: 'a2', role: 'assistant', content: '```xml\n<think>code\n```' })).toBe(false);
    expect(thinkingLive({ id: 'a3', role: 'assistant', content: 'Bare <think> tag.', plain: true })).toBe(false);
  });
});

describe('appendThinking', () => {
  it('appends dedicated thinking deltas onto an open assistant row without touching content', () => {
    let rows: ChatMessage[] = [user];
    rows = appendThinking(rows, 'Checking ', 'Coder');
    expect(rows).toHaveLength(2);
    expect(rows[1]).toMatchObject({ role: 'assistant', content: '', thinking: 'Checking ', speaker: 'Coder' });

    rows = appendThinking(rows, 'files.');
    expect(rows).toHaveLength(2);
    expect(rows[1].thinking).toBe('Checking files.');
    expect(rows[1].content).toBe('');
  });

  it('starts a new assistant row when the previous row is closed or a tool row', () => {
    const closedRow: ChatMessage = { id: 'a1', role: 'assistant', content: 'Step 1', closed: true, plain: true };
    const rows = appendThinking([user, closedRow], 'Next thought', 'Planner');
    expect(rows).toHaveLength(3);
    expect(rows[2]).toMatchObject({
      role: 'assistant',
      content: '',
      thinking: 'Next thought',
      thinkingStream: 'live',
      thinkingBlocks: 1,
      speaker: 'Planner',
    });
    expect(appendThinking(rows, '')).toBe(rows);
  });

  it('tracks thinkingStream and thinkingBlocks across multiple separated thinking blocks', () => {
    let rows: ChatMessage[] = [user];
    rows = appendThinking(rows, 'First thought');
    expect(rows[1]).toMatchObject({ thinkingStream: 'live', thinkingBlocks: 1 });
    expect(thinkingLive(rows[1])).toBe(true);

    // Timing flips thinkingStream to done and records thinkingTimedBlocks = 1.
    rows = withThinkingTime(rows, 2500);
    expect(rows[1]).toMatchObject({ thinkingMs: 2500, thinkingTimedBlocks: 1, thinkingStream: 'done' });
    expect(thinkingLive(rows[1])).toBe(false);

    // A second separated thinking block joins with \n\n, re-enters live, and increments thinkingBlocks.
    rows = [user, { ...rows[1], content: 'Partial answer.' }];
    rows = appendThinking(rows, 'Second thought');
    expect(rows[1]).toMatchObject({
      thinking: 'First thought\n\nSecond thought',
      thinkingStream: 'live',
      thinkingBlocks: 2,
    });
    expect(thinkingLive(rows[1])).toBe(true);

    rows = withThinkingTime(rows, 5000);
    expect(rows[1]).toMatchObject({ thinkingMs: 5000, thinkingTimedBlocks: 2, thinkingStream: 'done' });
    expect(thinkingLive(rows[1])).toBe(false);
  });
});
