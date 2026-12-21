import { act, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { ChatMessageRow } from '@/components/ChatMessageRow';

describe('thinking in a reply', () => {
  it('shows the moving bars while the model is still thinking, and opens to the reasoning', async () => {
    const { container } = render(
      <ChatMessageRow
        message={{ id: 'a1', role: 'assistant', content: '<think>Check the logs first\nThen the config' }}
        isLast
        streaming
      />,
    );
    expect(container.querySelector('.think-bars')).toBeTruthy();
    const toggle = screen.getByRole('button', { name: /Thinking…/ });
    expect(screen.queryByText('Check the logs first')).toBeNull();
    await userEvent.click(toggle);
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(screen.getByText(/Check the logs first/)).toBeTruthy();
  });

  it('keeps the reasoning folded above a finished reply', async () => {
    const { container } = render(
      <ChatMessageRow
        message={{ id: 'a2', role: 'assistant', content: '<think>Plan A then B</think>\nAll done.' }}
        isLast
        streaming={false}
      />,
    );
    expect(container.querySelector('.think-bars')).toBeNull();
    expect(screen.getByText('All done.')).toBeTruthy();
    await userEvent.click(screen.getByRole('button', { name: /Thought it through/ }));
    expect(screen.getByText('Plan A then B')).toBeTruthy();
  });
});

describe('finished thinking', () => {
  it('says how long the model thought when the server timed it', async () => {
    render(
      <ChatMessageRow
        message={{ id: 'a3', role: 'assistant', content: 'In many cases, yes.', thinking: 'Weigh the sources', thinkingMs: 14_200 }}
        isLast
        streaming={false}
      />,
    );
    const toggle = screen.getByRole('button', { name: /Thought for 14s/ });
    expect(screen.queryByText('Weigh the sources')).toBeNull();
    await userEvent.click(toggle);
    expect(screen.getByText('Weigh the sources')).toBeTruthy();
  });

  it('never says "Thinking" on a finished block without a time', () => {
    render(
      <ChatMessageRow
        message={{ id: 'a5', role: 'assistant', content: '<think>Plan</think>\nDone.' }}
        isLast
        streaming={false}
      />,
    );
    expect(screen.getByRole('button', { name: /^Thought it through$/ })).toBeTruthy();
    expect(screen.queryByText(/Thinking/)).toBeNull();
  });

  it('shows saved words as they are, even when they mention a think tag', () => {
    render(
      <ChatMessageRow
        message={{ id: 'a6', role: 'assistant', content: 'Wrap it in a <think> tag.', thinking: 'Explain the tag', plain: true }}
        isLast
        streaming={false}
      />,
    );
    expect(screen.getByText(/Wrap it in a <think> tag\./)).toBeTruthy();
  });

  it('rounds a sub-second think up instead of reading as still thinking', () => {
    render(
      <ChatMessageRow
        message={{ id: 'a7', role: 'assistant', content: 'Next.', thinking: 'Try another source', thinkingMs: 762, plain: true }}
        isLast={false}
        streaming={false}
      />,
    );
    expect(screen.getByRole('button', { name: /Thought for 1s/ })).toBeTruthy();
  });

  it('still shows the thinking of a step that went straight to its tools, without a message timestamp below it', () => {
    const { container } = render(
      <ChatMessageRow
        message={{
          id: 'a4',
          role: 'assistant',
          content: '',
          thinking: 'Search first',
          thinkingMs: 3000,
          timestamp: '2026-12-21T18:11:00.000Z',
          durationMs: 3000,
        }}
        isLast={false}
        streaming={false}
      />,
    );
    expect(screen.getByRole('button', { name: /Thought for 3s/ })).toBeTruthy();
    expect(container.querySelector('time')).toBeNull();
    expect(screen.queryByText(/took/)).toBeNull();
  });

  it('hides the message timestamp below a live thought before any reply words arrive', () => {
    const { container } = render(
      <ChatMessageRow
        message={{
          id: 'a8',
          role: 'assistant',
          content: '<think>Weigh the options',
          timestamp: '2026-12-21T18:11:00.000Z',
        }}
        isLast
        streaming
      />,
    );
    expect(screen.getByRole('button', { name: /Thinking…/ })).toBeTruthy();
    expect(container.querySelector('time')).toBeNull();
  });

  it('keeps the message timestamp when a reply has both thinking and words', () => {
    const { container } = render(
      <ChatMessageRow
        message={{
          id: 'a9',
          role: 'assistant',
          content: 'Done.',
          thinking: 'Check the logs',
          thinkingMs: 3000,
          timestamp: '2026-12-21T18:11:00.000Z',
          durationMs: 4000,
        }}
        isLast
        streaming={false}
      />,
    );
    expect(screen.getByRole('button', { name: /Thought for 3s/ })).toBeTruthy();
    expect(container.querySelector('time')).toBeTruthy();
    expect(screen.getByText('took 4.0s')).toBeTruthy();
  });
});

describe('thinking that has ended while the turn goes on', () => {
  it('says "Thought for" once timed, even before any words (a tool call next)', () => {
    const { container } = render(
      <ChatMessageRow
        message={{ id: 'b1', role: 'assistant', content: '<think>Search two sites</think>\n', thinkingMs: 12_000 }}
        isLast
        streaming
      />,
    );
    expect(container.querySelector('.think-bars')).toBeNull();
    expect(screen.getByRole('button', { name: /Thought for 12s/ })).toBeTruthy();
    expect(container.querySelector('[data-thought-preview]')).toBeNull();
  });

  it('stops saying "Thinking" when the block closes, timed or not', () => {
    const { container } = render(
      <ChatMessageRow
        message={{ id: 'b2', role: 'assistant', content: '<think>Run the tests</think>\n' }}
        isLast
        streaming
      />,
    );
    expect(container.querySelector('.think-bars')).toBeNull();
    expect(screen.queryByText(/Thinking/)).toBeNull();
  });

  it('shows the latest thought under the line while thinking, and hides it once opened', async () => {
    const { container } = render(
      <ChatMessageRow
        message={{ id: 'b3', role: 'assistant', content: '<think>Three options, cheapest first.\nKeep only flights that land on Friday.' }}
        isLast
        streaming
      />,
    );
    const preview = container.querySelector('[data-thought-preview]');
    expect(preview?.textContent).toBe('Keep only flights that land on Friday.');
    await userEvent.click(screen.getByRole('button', { name: /Thinking…/ }));
    expect(container.querySelector('[data-thought-preview]')).toBeNull();
  });
});

describe('the live count', () => {
  it('counts the seconds up while thinking', () => {
    vi.useFakeTimers();
    try {
      render(
        <ChatMessageRow message={{ id: 'c1', role: 'assistant', content: '<think>Weigh it up' }} isLast streaming />,
      );
      expect(screen.getByRole('button', { name: /^Thinking…/ })).toBeTruthy();
      act(() => { vi.advanceTimersByTime(8_000); });
      expect(screen.getByRole('button', { name: /Thinking · 8s/ })).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('a second thinking block in the same row', () => {
  it('goes live again when the CLI thinks again after some words', () => {
    const { container } = render(
      <ChatMessageRow
        message={{ id: 'd1', role: 'assistant', content: '<think>Look</think>\nFound it.\n<think>Now check the tests', thinkingMs: 3000, thinkingTimedBlocks: 1 }}
        isLast
        streaming
      />,
    );
    expect(container.querySelector('.think-bars')).toBeTruthy();
    expect(screen.queryByText(/Thought for/)).toBeNull();
  });
});
