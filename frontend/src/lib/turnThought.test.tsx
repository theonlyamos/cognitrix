import { act, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ChatMessage } from '@/context/SessionContext';
import { answerWords, ThinkingBlock } from '@/components/ThinkingBlock';
import { ChillScreen, type ChillScreenProps } from '@/components/chill/ChillScreen';
import { chillStatus, turnThought } from '@/lib/turnThought';
import { withSavedReply, withThinkingTime } from '@/lib/savedReply';
import { parseChatEntries, toChatMessages } from '@/lib/transcript';

const status = (o: Partial<Parameters<typeof chillStatus>[0]>) => chillStatus({
  planning: null, doing: null, waiting: false, answer: null, thought: null, thinking: 'Thinking…', stillWorking: 'Still working…', ...o,
});

afterEach(() => vi.useRealTimers());

describe('Chill: the turn\'s thinking', () => {
  it('shows a second thought live under words already written', () => {
    const row: ChatMessage = { id: 'a', role: 'assistant', content: '<think>Look</think>\nFound it.\n<think>Now check the tests', thinkingMs: 3000, thinkingTimedBlocks: 1 };
    const thought = turnThought([row], row);
    expect(thought).toMatchObject({ live: true, key: 'a:2' });
    expect(status({ answer: 'Found it.', thought })).toBe('Thinking…');
    // Once that block is timed too, the line folds again and the status goes.
    const timed = turnThought([{ ...row, content: row.content + '</think>\n', thinkingMs: 5000, thinkingTimedBlocks: 2 }], row);
    expect(timed?.live).toBe(false);
    expect(status({ answer: 'Found it.', thought: timed })).toBeNull();
  });

  it('counts across a tool-separated turn and stops saying Thinking once done', () => {
    const first: ChatMessage = { id: 'a', role: 'assistant', content: '<think>Search</think>\n', thinkingMs: 2000, thinkingTimedBlocks: 1 };
    const tool: ChatMessage = { id: 't', role: 'tool', content: '', tools: [] };
    const second: ChatMessage = { id: 'b', role: 'assistant', content: '<think>Compare' };
    expect(turnThought([first, tool, second], second)).toMatchObject({ live: true, ms: 2000, key: 'b:1' });
    const done = turnThought([first, tool, { ...second, content: '<think>Compare</think>\n', thinkingMs: 4000, thinkingTimedBlocks: 1 }], null);
    expect(done).toMatchObject({ live: false, ms: 6000 });
    expect(status({ waiting: true, thought: done })).toBe('Still working…');
  });

  it('opens the line as soon as a block starts, before any thought text', () => {
    const row: ChatMessage = { id: 'a', role: 'assistant', content: '<think>' };
    expect(turnThought([row], row)).toMatchObject({ live: true, text: '' });
  });

  it('keeps the error a failed stream ended with in the answer, not the thought', () => {
    const row: ChatMessage = { id: 'a', role: 'assistant', content: '<think>Search\n</think>\nStreaming error: connection ended' };
    expect(answerWords(row.content)).toBe('Streaming error: connection ended');
  });

  it('keeps indented code and literal tags in the answer', () => {
    expect(answerWords('    npm test\n    npm run build')).toBe('    npm test\n    npm run build');
    expect(answerWords('<think>Plan</think>\n\n    npm test')).toBe('    npm test');
    expect(answerWords('Use the <think> tag, then continue.', true)).toBe('Use the <think> tag, then continue.');
  });
});

describe('saved words with a literal <think>', () => {
  it('reads the same after a reload as live', () => {
    const words = 'Use the <think> tag, then continue.';
    const live = withSavedReply([{ id: 'u', role: 'user', content: 'How?' }, { id: 'a', role: 'assistant', content: words }], { words });
    const reloaded = toChatMessages(parseChatEntries([
      { role: 'user', type: 'text', content: 'How?' },
      { role: 'assistant', type: 'text', content: words, words_only: true },
    ]));
    expect(answerWords(live[1].content, live[1].plain)).toBe(words);
    expect(answerWords(reloaded[1].content, reloaded[1].plain)).toBe(words);
    // Older chats with inline thinking still fold it.
    const older = toChatMessages(parseChatEntries([{ role: 'assistant', type: 'text', content: '<think>Plan</think>\nDone.' }]));
    expect(answerWords(older[0].content, older[0].plain)).toBe('Done.');
  });

  it('a CLI reply with its thinking saved beside the words shows it after a reload', () => {
    const [row] = toChatMessages(parseChatEntries([
      { role: 'assistant', type: 'text', content: 'Four.', reasoning: 'Weigh it.', reasoning_ms: 1200 },
    ]));
    expect(row).toMatchObject({ content: 'Four.', thinking: 'Weigh it.', thinkingMs: 1200, plain: true });
  });

  it('a time sent after its row lands on that row', () => {
    const rows = withThinkingTime([{ id: 'u', role: 'user', content: 'Go' }, { id: 'a', role: 'assistant', content: '<think>Search' }], 0);
    expect(rows[1]).toMatchObject({ thinkingMs: 0, thinkingTimedBlocks: 1 });
  });

  it('uses thinkingBlocks for clock key and ignores literal <think> in separated streaming content', () => {
    const row: ChatMessage = {
      id: 'sep',
      role: 'assistant',
      content: 'Use <think> literally.',
      thinking: 'Block 1\n\nBlock 2',
      thinkingStream: 'live',
      thinkingBlocks: 2,
      thinkingMs: 3000,
      thinkingTimedBlocks: 1,
    };
    expect(turnThought([row], row)).toMatchObject({
      text: 'Block 1\n\nBlock 2',
      live: true,
      key: 'sep:2',
    });

    const doneRow: ChatMessage = { ...row, thinkingStream: 'done' };
    expect(turnThought([doneRow], doneRow)).toMatchObject({
      text: 'Block 1\n\nBlock 2',
      live: false,
      key: 'sep:2',
    });
  });
});

describe('the live count', () => {
  it('keeps counting from the block\'s start when the line is drawn again', () => {
    vi.useFakeTimers();
    const view = render(<ThinkingBlock text="Weigh it" live clockKey="m1:1" />);
    act(() => { vi.advanceTimersByTime(8_000); });
    expect(screen.getByRole('button', { name: /Thinking · 8s/ })).toBeTruthy();
    view.unmount();
    act(() => { vi.advanceTimersByTime(3_000); });
    render(<ThinkingBlock text="Weigh it" live clockKey="m1:1" />);
    expect(screen.getByRole('button', { name: /Thinking · 11s/ })).toBeTruthy();
  });

  it('keeps the spoken status steady in Chill while the seconds move', () => {
    vi.useFakeTimers();
    const props = {
      empty: false, name: 'A', assistantName: 'J', composer: null, stage: null, question: 'Q', answer: null, streaming: true,
      thinking: 'Thinking…', thought: { text: 'Weigh it', live: true, key: 'm2:1' }, helper: null, listening: null, cards: null,
      rail: [{ key: 'answer', kind: 'answer', label: 'Answer' }], railActive: 'answer', onRail: () => {}, suggestions: [],
      onSuggestion: () => {}, onNewChat: () => {}, chats: [], activeChatId: null, onOpenChat: () => {}, onFullMode: () => {},
    } as unknown as ChillScreenProps;
    render(<ChillScreen {...props} />);
    const spoken = () => Array.from(screen.getByRole('status').querySelectorAll(':not([aria-hidden])'))
      .filter((n) => !n.closest('[aria-hidden]')).map((n) => n.textContent).join('');
    const before = spoken();
    act(() => { vi.advanceTimersByTime(5_000); });
    expect(screen.getByRole('status').textContent).toContain('Thinking · 5s');
    expect(spoken()).toBe(before);
    expect(before).toContain('Thinking…');
  });
});
