import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import { ChatMessageRow } from '@/components/ChatMessageRow';

describe('thinking in a reply', () => {
  it('shows the moving bars while the model is still thinking, and opens to the reasoning', async () => {
    const { container } = render(
      <ChatMessageRow
        message={{ id: 'a1', role: 'assistant', content: '<think>Check the logs first' }}
        isLast
        streaming
      />,
    );
    expect(container.querySelector('.think-bars')).toBeTruthy();
    const toggle = screen.getByRole('button', { name: /Thinking…/ });
    expect(screen.queryByText('Check the logs first')).toBeNull();
    await userEvent.click(toggle);
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(screen.getByText('Check the logs first')).toBeTruthy();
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
    await userEvent.click(screen.getByRole('button', { name: /Thinking/ }));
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

  it('says only "Thinking" without a server time', () => {
    render(
      <ChatMessageRow
        message={{ id: 'a5', role: 'assistant', content: '<think>Plan</think>\nDone.' }}
        isLast
        streaming={false}
      />,
    );
    expect(screen.getByRole('button', { name: /^Thinking$/ })).toBeTruthy();
    expect(screen.queryByText(/Thought for/)).toBeNull();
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

  it('still shows the thinking of a step that went straight to its tools', () => {
    render(
      <ChatMessageRow
        message={{ id: 'a4', role: 'assistant', content: '', thinking: 'Search first', thinkingMs: 3000 }}
        isLast={false}
        streaming={false}
      />,
    );
    expect(screen.getByRole('button', { name: /Thought for 3s/ })).toBeTruthy();
  });
});
