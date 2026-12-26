import { fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import Inbox from './Inbox';
import type { InboxItem } from '@/context/NotificationsContext';

const ctx = vi.hoisted(() => ({
  inbox: [] as InboxItem[],
  inboxLoaded: true,
  openInboxItem: vi.fn(),
  refreshInbox: vi.fn(async () => {}),
}));

vi.mock('@/context/NotificationsContext', () => ({
  useNotifications: () => ({
    inbox: ctx.inbox,
    inboxLoaded: ctx.inboxLoaded,
    refreshInbox: ctx.refreshInbox,
    openInboxItem: ctx.openInboxItem,
    unread: 0,
  }),
}));
vi.mock('@/pages/Notifications', () => ({ RecentNotifications: () => null }));

const approvalA1: InboxItem = {
  kind: 'approval',
  source: 'chat',
  id: 'a1',
  run_id: 'r1',
  task_id: null,
  step_index: null,
  tool_name: 'Shell',
  agent_name: 'Ada',
  params: { command: 'ls -la' },
  risk_level: 'high',
  details: 'List files',
  status: 'pending',
  created_at: '2026-11-27T11:00:00Z',
  task_title: '',
};

const alertN1: InboxItem = {
  kind: 'notification',
  id: 'n1',
  title: 'Backup finished',
  message: 'All 3 folders copied.',
  task_id: null,
  run_id: null,
  session_id: null,
  link: null,
  created_at: '2026-11-27T10:00:00Z',
  task_title: '',
};

describe('Inbox embedded mode', () => {
  beforeEach(() => {
    ctx.inbox = [approvalA1, alertN1];
    ctx.inboxLoaded = true;
    ctx.openInboxItem.mockReset();
    ctx.refreshInbox.mockClear();
  });

  afterEach(() => vi.restoreAllMocks());

  it('selects itemId, clears back to the waiting list when itemId becomes undefined, and re-selects itemId when passed again', () => {
    const view = render(
      <MemoryRouter>
        <Inbox embedded itemId="a1" />
      </MemoryRouter>,
    );

    const listAside = screen.getByLabelText('Waiting on you');
    expect(listAside).toHaveClass('hidden');
    expect(screen.getByRole('button', { name: 'Approve' })).toBeInTheDocument();
    expect(screen.getByText('ls -la')).toBeInTheDocument();

    // Clearing itemId returns immediately to the waiting list in embedded mode.
    view.rerender(
      <MemoryRouter>
        <Inbox embedded itemId={undefined} />
      </MemoryRouter>,
    );

    expect(screen.getByLabelText('Waiting on you')).not.toHaveClass('hidden');
    expect(screen.queryByRole('button', { name: 'Approve' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Run Shell/i })).not.toHaveAttribute('aria-current', 'true');
    expect(screen.getByRole('button', { name: /Backup finished/i })).toBeInTheDocument();

    // Passing the same itemId again re-selects the item cleanly.
    view.rerender(
      <MemoryRouter>
        <Inbox embedded itemId="a1" />
      </MemoryRouter>,
    );

    expect(screen.getByLabelText('Waiting on you')).toHaveClass('hidden');
    expect(screen.getByRole('button', { name: 'Approve' })).toBeInTheDocument();
    expect(screen.getByText('ls -la')).toBeInTheDocument();
  });

  it('clears embedded prop selection immediately even while inboxLoaded is false', () => {
    ctx.inboxLoaded = false;
    const view = render(
      <MemoryRouter>
        <Inbox embedded itemId="a1" />
      </MemoryRouter>,
    );

    expect(screen.getByLabelText('Waiting on you')).toHaveClass('hidden');

    view.rerender(
      <MemoryRouter>
        <Inbox embedded itemId={undefined} />
      </MemoryRouter>,
    );

    expect(screen.getByLabelText('Waiting on you')).not.toHaveClass('hidden');
  });

  it('keeps manual item clicks selected when opened embedded without itemId', () => {
    const view = render(
      <MemoryRouter>
        <Inbox embedded />
      </MemoryRouter>,
    );

    const listAside = screen.getByLabelText('Waiting on you');
    expect(listAside).not.toHaveClass('hidden');
    expect(screen.queryByRole('button', { name: 'Approve' })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /Backup finished/i }));
    expect(ctx.openInboxItem).toHaveBeenCalledWith(alertN1);
    expect(screen.getByLabelText('Waiting on you')).toHaveClass('hidden');
    expect(screen.getByText('All 3 folders copied.')).toBeInTheDocument();

    // Re-rendering without itemId (e.g. inbox list updates after marking read) keeps manual selection intact.
    ctx.inbox = [approvalA1];
    view.rerender(
      <MemoryRouter>
        <Inbox embedded />
      </MemoryRouter>,
    );

    expect(screen.getByLabelText('Waiting on you')).toHaveClass('hidden');
    expect(screen.getByText('All 3 folders copied.')).toBeInTheDocument();
  });

  it('switches from Recent tab back to Needs you when a new itemId prop arrives', () => {
    const view = render(
      <MemoryRouter>
        <Inbox embedded />
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole('tab', { name: /Recent/i }));
    expect(screen.queryByLabelText('Waiting on you')).not.toBeInTheDocument();

    view.rerender(
      <MemoryRouter>
        <Inbox embedded itemId="a1" />
      </MemoryRouter>,
    );

    expect(screen.getByRole('tab', { name: /Needs you/i })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByRole('button', { name: 'Approve' })).toBeInTheDocument();
    expect(screen.getByText('ls -la')).toBeInTheDocument();

    // Switching back to Recent manually works, and another new itemId switches back to Needs you again.
    fireEvent.click(screen.getByRole('tab', { name: /Recent/i }));
    expect(screen.queryByRole('button', { name: 'Approve' })).not.toBeInTheDocument();

    view.rerender(
      <MemoryRouter>
        <Inbox embedded itemId="n1" />
      </MemoryRouter>,
    );

    expect(screen.getByRole('tab', { name: /Needs you/i })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByText('All 3 folders copied.')).toBeInTheDocument();
  });
});
