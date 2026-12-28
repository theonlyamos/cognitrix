import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import Inbox from './Inbox';
import type { InboxItem } from '@/context/NotificationsContext';
import * as approvals from '@/lib/approvals';
import { api } from '@/lib/api';

const ctx = vi.hoisted(() => ({
  inbox: [] as unknown[],
  openInboxItem: vi.fn(),
  refreshInbox: vi.fn(async () => {}),
}));

vi.mock('@/context/NotificationsContext', () => ({
  useNotifications: () => ({ inbox: ctx.inbox, inboxLoaded: true, refreshInbox: ctx.refreshInbox, openInboxItem: ctx.openInboxItem, unread: 0 }),
}));
vi.mock('@/pages/Notifications', () => ({ RecentNotifications: () => null }));

const alert = { kind: 'notification', id: 'n1', title: 'Backup finished', message: 'All 3 folders copied.', task_id: null, session_id: null, link: null, created_at: '2026-11-27T10:00:00Z' };
const offer = { kind: 'offer', id: 'o1', title: 'Tidy your downloads', agent_id: 'a1', agent_name: 'Ada', created_at: '2026-11-27T09:00:00Z' };
const approval = { kind: 'approval', source: 'chat', id: 'ap1', tool_name: 'Shell', agent_name: 'Ada', params: { command: 'ls' }, created_at: '2026-11-27T11:00:00Z' };

function renderInbox(path = '/inbox') {
  return render(<MemoryRouter initialEntries={[path]}><Inbox /></MemoryRouter>);
}

describe('Inbox', () => {
  beforeEach(() => {
    ctx.inbox = [approval, alert];
    ctx.openInboxItem.mockReset();
    ctx.refreshInbox.mockClear();
  });

  afterEach(() => vi.restoreAllMocks());

  it('dismisses an alert when it is opened and keeps showing it', () => {
    const view = renderInbox();
    fireEvent.click(screen.getByRole('button', { name: /Backup finished/ }));
    expect(ctx.openInboxItem).toHaveBeenCalledWith(alert);
    // The context drops the read alert from the list; the page keeps it on screen.
    ctx.inbox = [approval];
    view.rerender(<MemoryRouter initialEntries={['/inbox']}><Inbox /></MemoryRouter>);
    expect(screen.getByText('All 3 folders copied.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Backup finished/ })).toHaveAttribute('aria-current', 'true');
  });

  it('leaves an approval waiting when it is opened', () => {
    renderInbox();
    fireEvent.click(screen.getByRole('button', { name: /Shell/ }));
    expect(ctx.openInboxItem).not.toHaveBeenCalled();
  });

  it('opens the alert named in the link', () => {
    renderInbox('/inbox?item=n1');
    expect(ctx.openInboxItem).toHaveBeenCalledWith(alert as InboxItem);
    expect(screen.getByText('All 3 folders copied.')).toBeInTheDocument();
  });

  it('never offers a different approval when a linked pairing request ends', () => {
    const pairing = { ...approval, id: 'pair1', tool_name: 'Manage Paired Computers' };
    ctx.inbox = [approval, pairing];
    const view = renderInbox('/inbox?item=pair1');
    expect(screen.getByRole('button', { name: /Run Manage Paired Computers/i })).toHaveAttribute('aria-current', 'true');
    ctx.inbox = [approval];
    view.rerender(<MemoryRouter initialEntries={['/inbox?item=pair1']}><Inbox /></MemoryRouter>);
    expect(screen.getByRole('status')).toHaveTextContent('no longer waiting');
    expect(screen.queryByRole('button', { name: 'Approve' })).not.toBeInTheDocument();
    view.unmount();
    renderInbox('/inbox?item=pair1');
    expect(screen.getByRole('status')).toHaveTextContent('no longer waiting');
    expect(screen.queryByRole('button', { name: 'Approve' })).not.toBeInTheDocument();
  });

  it('keeps the newly selected pairing card when an earlier answer finishes', async () => {
    let finish!: () => void;
    const pending = new Promise<void>((resolve) => { finish = resolve; });
    vi.spyOn(approvals, 'answerApproval').mockReturnValueOnce(pending);
    const pairing = { ...approval, id: 'pair1', tool_name: 'Manage Paired Computers' };
    ctx.inbox = [approval, pairing];
    renderInbox('/inbox?item=ap1');

    fireEvent.click(screen.getByRole('button', { name: 'Deny' }));
    const newCard = screen.getByRole('button', { name: /Run Manage Paired Computers/i });
    fireEvent.click(newCard);
    await act(async () => finish());

    expect(ctx.refreshInbox).toHaveBeenCalled();
    expect(newCard).toHaveAttribute('aria-current', 'true');
  });

  it('dismisses every alert and offer but leaves approvals waiting', async () => {
    ctx.inbox = [approval, alert, offer];
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true);
    const postSpy = vi.spyOn(api, 'post').mockResolvedValue({ data: {} } as never);
    renderInbox();
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss all' }));
    await waitFor(() => expect(ctx.refreshInbox).toHaveBeenCalled());
    expect(confirmSpy).toHaveBeenCalledWith("Dismiss these 2 items? A dismissed offer isn't made again.");
    expect(postSpy.mock.calls.map((c) => c[0]).sort()).toEqual(['/notifications/n1/read', '/offers/o1/dismiss']);
  });

  it('asks about a single offer in the singular, and sends nothing when cancelled', () => {
    ctx.inbox = [approval, offer];
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false);
    const postSpy = vi.spyOn(api, 'post');
    renderInbox();
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss all' }));
    expect(confirmSpy).toHaveBeenCalledWith("Dismiss this item? A dismissed offer isn't made again.");
    expect(postSpy).not.toHaveBeenCalled();
  });

  it('does not ask before dismissing only alerts, and hides the button with nothing to dismiss', async () => {
    const confirmSpy = vi.spyOn(window, 'confirm');
    const postSpy = vi.spyOn(api, 'post').mockResolvedValue({ data: {} } as never);
    const view = renderInbox();
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss all' }));
    await waitFor(() => expect(postSpy).toHaveBeenCalledWith('/notifications/n1/read'));
    expect(confirmSpy).not.toHaveBeenCalled();
    view.unmount();
    ctx.inbox = [approval];
    renderInbox();
    expect(screen.queryByRole('button', { name: 'Dismiss all' })).not.toBeInTheDocument();
  });

  it('hides the button on the Recent tab', () => {
    renderInbox('/inbox?tab=recent');
    expect(screen.queryByRole('button', { name: 'Dismiss all' })).not.toBeInTheDocument();
  });

  it('stays busy until the list is refreshed and leaves anything that arrives meanwhile', async () => {
    let finish!: (v: unknown) => void;
    const postSpy = vi.spyOn(api, 'post').mockReturnValue(new Promise((r) => { finish = r; }) as never);
    const view = renderInbox();
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss all' }));
    const busy = screen.getByRole('button', { name: 'Dismissing…' });
    expect(busy).toBeDisabled();
    fireEvent.click(busy);
    const late = { ...alert, id: 'n2', title: 'Report ready' };
    ctx.inbox = [approval, alert, late];
    view.rerender(<MemoryRouter initialEntries={['/inbox']}><Inbox /></MemoryRouter>);
    let refreshed!: () => void;
    ctx.refreshInbox.mockImplementationOnce(() => new Promise<void>((r) => { refreshed = r; }));
    await act(async () => { finish({ data: {} }); });
    expect(ctx.refreshInbox).toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Dismissing…' })).toBeDisabled();
    await act(async () => { refreshed(); });
    expect(screen.getByRole('button', { name: 'Dismiss all' })).toBeEnabled();
    expect(postSpy.mock.calls.map((c) => c[0])).toEqual(['/notifications/n1/read']);
  });

  it('reports items that could not be dismissed and clears the message once none are left', async () => {
    const second = { ...alert, id: 'n2', title: 'Report ready' };
    ctx.inbox = [approval, alert, second];
    vi.spyOn(api, 'post').mockImplementation(((url: string) => url.includes('n2')
      ? Promise.reject(new Error('network blip'))
      : Promise.resolve({ data: {} })) as never);
    const view = renderInbox();
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss all' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Some items could not be dismissed.');
    ctx.inbox = [approval];
    view.rerender(<MemoryRouter initialEntries={['/inbox']}><Inbox /></MemoryRouter>);
    expect(screen.queryByText('Some items could not be dismissed.')).not.toBeInTheDocument();
  });

  it('clears an alert that was already opened along with the rest', async () => {
    vi.spyOn(api, 'post').mockResolvedValue({ data: {} } as never);
    const second = { ...alert, id: 'n2', title: 'Report ready', message: 'Report body.' };
    ctx.inbox = [approval, alert, second];
    const view = renderInbox();
    fireEvent.click(screen.getByRole('button', { name: /Backup finished/ }));
    ctx.inbox = [approval, second];
    view.rerender(<MemoryRouter initialEntries={['/inbox']}><Inbox /></MemoryRouter>);
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss all' }));
    await waitFor(() => expect(ctx.refreshInbox).toHaveBeenCalled());
    expect(screen.queryByRole('button', { name: /Backup finished/ })).not.toBeInTheDocument();
    expect(screen.queryByText('All 3 folders copied.')).not.toBeInTheDocument();
    expect(screen.queryByText('This item is no longer waiting in your Inbox.')).not.toBeInTheDocument();
  });

  it('shows the auto-answer footer note on a question only when auto_submit_at is set', () => {
    const timedQuestion = {
      kind: 'question',
      id: 'q-timed',
      session_id: 's1',
      stream_id: 'st1',
      question: {
        request_id: 'q-timed',
        prompt: 'Timed question?',
        options: [{ id: 'a', label: 'Option A' }],
        recommended_option_id: 'a',
        auto_submit_seconds: 60,
        auto_submit_at: '2026-12-27T10:00:00Z',
      },
      created_at: '2026-12-27T09:59:00Z',
    };
    const waitingQuestion = {
      kind: 'question',
      id: 'q-wait',
      session_id: 's1',
      stream_id: 'st1',
      question: {
        request_id: 'q-wait',
        prompt: 'Waiting question?',
        options: [{ id: 'a', label: 'Option A' }],
        recommended_option_id: 'a',
        auto_submit_seconds: null,
        auto_submit_at: null,
      },
      created_at: '2026-12-27T09:59:00Z',
    };
    ctx.inbox = [timedQuestion, waitingQuestion];
    renderInbox('/inbox?item=q-timed');
    expect(screen.getByText('Chat questions answer themselves with the recommended option if nobody replies in time.')).toBeVisible();

    fireEvent.click(screen.getByRole('button', { name: /Waiting question\?/ }));
    expect(screen.queryByText('Chat questions answer themselves with the recommended option if nobody replies in time.')).not.toBeInTheDocument();
  });
});
