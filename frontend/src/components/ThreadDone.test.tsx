import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ThreadDoneBanner, ThreadDoneButton, ThreadDoneHint, ThreadDoneToast } from './ThreadDone';
import { TOAST_MS, canMarkDone, dismissDoneToast } from '@/lib/threadDone';
import { CHATS_EDITED, CHATS_STALE } from '@/lib/chatNav';

const apiPost = vi.hoisted(() => vi.fn());
vi.mock('@/lib/api', () => ({
  api: { post: apiPost },
  errorMessage: (_e: unknown, fallback = 'error') => fallback,
}));

const CHAT = { id: 'c1', kind: 'agent' as const, team_id: null };

function renderHeader(chat: Parameters<typeof ThreadDoneButton>[0]['chat'], running = false) {
  return render(
    <>
      <ThreadDoneButton chat={chat} running={running} />
      <ThreadDoneToast />
    </>,
  );
}

describe('Mark as done in the chat header', () => {
  beforeEach(() => {
    apiPost.mockReset().mockResolvedValue({ data: {} });
    dismissDoneToast();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it('shows ✓ Done with an accessible name and marks the thread done with an Undo toast', async () => {
    const onEdited = vi.fn();
    const onStale = vi.fn();
    window.addEventListener(CHATS_EDITED, onEdited);
    window.addEventListener(CHATS_STALE, onStale);
    try {
      renderHeader(CHAT);
      const button = screen.getByRole('button', { name: 'Mark as done' });
      expect(button).toHaveTextContent('Done');
      // 44 px target on phones; the label only shows from md up.
      expect(button.className).toContain('h-11');
      expect(button.className).toContain('min-w-11');
      expect(screen.getByText('Done').className).toContain('hidden md:inline');

      await userEvent.click(button);
      expect(apiPost).toHaveBeenCalledWith('/sessions/c1/settle');
      expect(onEdited).toHaveBeenCalledTimes(1);
      expect(onStale).toHaveBeenCalledTimes(1);
      const toast = await screen.findByTestId('thread-done-toast');
      expect(toast).toHaveTextContent('Marked as done');
      expect(toast).not.toHaveTextContent('Its pin was removed.');

      await userEvent.click(screen.getByRole('button', { name: 'Undo' }));
      await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/sessions/c1/reopen'));
      expect(onEdited).toHaveBeenCalledTimes(2);
      expect(onStale).toHaveBeenCalledTimes(2);
      expect(apiPost).not.toHaveBeenCalledWith('/sessions/c1/pin', expect.anything());
      await waitFor(() => expect(screen.queryByTestId('thread-done-toast')).not.toBeInTheDocument());
    } finally {
      window.removeEventListener(CHATS_EDITED, onEdited);
      window.removeEventListener(CHATS_STALE, onStale);
    }
  });

  it('says a pinned chat lost its pin, and Undo pins it again', async () => {
    renderHeader({ ...CHAT, pinned: true });
    await userEvent.click(screen.getByRole('button', { name: 'Mark as done' }));
    expect(await screen.findByTestId('thread-done-toast')).toHaveTextContent('Its pin was removed.');
    await userEvent.click(screen.getByRole('button', { name: 'Undo' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/sessions/c1/pin', { pinned: true }));
    expect(apiPost.mock.calls.map((c) => c[0])).toEqual(['/sessions/c1/settle', '/sessions/c1/reopen', '/sessions/c1/pin']);
  });

  it('hides the toast after about six seconds', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    renderHeader(CHAT);
    await userEvent.click(screen.getByRole('button', { name: 'Mark as done' }));
    expect(await screen.findByTestId('thread-done-toast')).toBeInTheDocument();
    act(() => { vi.advanceTimersByTime(TOAST_MS + 50); });
    expect(screen.queryByTestId('thread-done-toast')).not.toBeInTheDocument();
  });

  it('is disabled while the chat is running', async () => {
    renderHeader(CHAT, true);
    const button = screen.getByRole('button', { name: 'Mark as done' });
    expect(button).toBeDisabled();
    expect(button).toHaveAttribute('title', 'Wait for the chat to finish');
    await userEvent.click(button);
    expect(apiPost).not.toHaveBeenCalled();
  });

  it('becomes Reopen once the thread is done', async () => {
    renderHeader({ ...CHAT, settled: true });
    const button = screen.getByRole('button', { name: 'Reopen this thread' });
    expect(button).toHaveTextContent('Reopen');
    await userEvent.click(button);
    expect(apiPost).toHaveBeenCalledWith('/sessions/c1/reopen');
    expect(screen.queryByTestId('thread-done-toast')).not.toBeInTheDocument();
  });

  it('shows an error instead of Undo when the server refuses', async () => {
    apiPost.mockRejectedValueOnce(new Error('409'));
    renderHeader(CHAT);
    await userEvent.click(screen.getByRole('button', { name: 'Mark as done' }));
    const toast = await screen.findByTestId('thread-done-toast');
    expect(toast).toHaveTextContent('Could not mark this chat as done.');
    expect(screen.queryByRole('button', { name: 'Undo' })).not.toBeInTheDocument();
  });
});

describe('Done banner and hint', () => {
  it('renders the Done banner with a 44px mobile Reopen button that reopens the thread', async () => {
    apiPost.mockReset().mockResolvedValue({ data: {} });
    render(<ThreadDoneBanner chat={{ ...CHAT, settled: true }} running={false} />);
    const banner = screen.getByTestId('thread-done-banner');
    expect(banner).toHaveTextContent('Thread marked as done.');
    expect(banner).toHaveTextContent('Sending a message reopens this thread.');
    const reopen = screen.getByRole('button', { name: 'Reopen' });
    expect(reopen).toHaveClass('min-h-11');
    await userEvent.click(reopen);
    expect(apiPost).toHaveBeenCalledWith('/sessions/c1/reopen');
  });

  it('disables the Done banner Reopen button while running', () => {
    render(<ThreadDoneBanner chat={{ ...CHAT, settled: true }} running />);
    expect(screen.getByRole('button', { name: 'Reopen' })).toBeDisabled();
  });

  it('tells the person that sending reopens the thread', () => {
    render(<ThreadDoneHint />);
    expect(screen.getByText('Sending a message reopens this thread.')).toBeInTheDocument();
  });
});

describe('canMarkDone', () => {
  it('allows saved one-to-one chats only', () => {
    expect(canMarkDone({ kind: 'agent' })).toBe(true);
    // Task and run chats aren't in the chat list, so the open chat is unknown.
    expect(canMarkDone(undefined)).toBe(false);
    expect(canMarkDone({ kind: 'team' })).toBe(false);
    expect(canMarkDone({ kind: 'agent' }, { incognito: true })).toBe(false);
    expect(canMarkDone({ kind: 'agent', archived: true })).toBe(false);
    expect(canMarkDone({ kind: 'agent', started_by: { arena_id: 'a1' } })).toBe(false);
    expect(canMarkDone({ kind: 'agent', started_by: { agent_id: 'x', agent_name: 'Writer' } })).toBe(true);
  });
});
