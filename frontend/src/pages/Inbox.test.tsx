import { act, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import Inbox from './Inbox';
import type { InboxItem } from '@/context/NotificationsContext';
import * as approvals from '@/lib/approvals';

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
});
