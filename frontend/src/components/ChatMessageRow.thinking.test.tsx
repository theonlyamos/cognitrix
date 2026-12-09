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
  it('says how long the model thought when the time was saved', async () => {
    render(
      <ChatMessageRow
        message={{ id: 'a3', role: 'assistant', content: '<think>Weigh the sources</think>\n\nIn many cases, yes.', thinkingMs: 14_200 }}
        isLast
        streaming={false}
      />,
    );
    const toggle = screen.getByRole('button', { name: /Thought for 14s/ });
    expect(screen.queryByText('Weigh the sources')).toBeNull();
    await userEvent.click(toggle);
    expect(screen.getByText('Weigh the sources')).toBeTruthy();
  });

  it('still shows the thinking of a step that went straight to its tools', () => {
    render(
      <ChatMessageRow
        message={{ id: 'a4', role: 'assistant', content: '<think>Search first</think>\n\n', thinkingMs: 3000 }}
        isLast={false}
        streaming={false}
      />,
    );
    expect(screen.getByRole('button', { name: /Thought for 3s/ })).toBeTruthy();
  });
});
