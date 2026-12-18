import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import Inbox from './Inbox';
import { api } from '@/lib/api';

const ctx = vi.hoisted(() => ({
  inbox: [] as unknown[],
  openInboxItem: vi.fn(),
  refreshInbox: vi.fn(async () => {}),
}));

const mcp = vi.hoisted(() => ({
  updateMcpServer: vi.fn(),
}));

vi.mock('@/context/NotificationsContext', () => ({
  useNotifications: () => ({
    inbox: ctx.inbox,
    inboxLoaded: true,
    refreshInbox: ctx.refreshInbox,
    openInboxItem: ctx.openInboxItem,
    unread: 0,
  }),
}));
vi.mock('@/pages/Notifications', () => ({ RecentNotifications: () => null }));
vi.mock('@/lib/mcp', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/mcp')>()),
  ...mcp,
}));

const reauthAlert = {
  kind: 'notification',
  id: 'n-reauth',
  title: 'Reconnect Google Calendar',
  message: 'The sign-in for Google Calendar expired.',
  task_id: null,
  session_id: null,
  link: '/settings/apps?server=srv-cal',
  created_at: '2026-12-14T10:00:00Z',
};

function renderInbox(path = '/inbox') {
  return render(<MemoryRouter initialEntries={[path]}><Inbox /></MemoryRouter>);
}

describe('Inbox OAuth reauth Disable action', () => {
  beforeEach(() => {
    ctx.inbox = [reauthAlert];
    ctx.openInboxItem.mockReset();
    ctx.refreshInbox.mockClear();
    mcp.updateMcpServer.mockReset();
    vi.restoreAllMocks();
  });

  it('disables the MCP server and marks the reauth notification read', async () => {
    mcp.updateMcpServer.mockResolvedValue({ id: 'srv-cal', enabled: false });
    const postSpy = vi.spyOn(api, 'post').mockResolvedValue({ data: {} } as never);

    renderInbox();

    const disableBtn = screen.getByRole('button', { name: 'Disable' });
    fireEvent.click(disableBtn);

    await waitFor(() => expect(mcp.updateMcpServer).toHaveBeenCalledWith('srv-cal', { enabled: false }));
    await waitFor(() => expect(postSpy).toHaveBeenCalledWith('/notifications/n-reauth/read'));
    await waitFor(() => expect(ctx.refreshInbox).toHaveBeenCalled());
  });

  it('shows an error and does not mark read when disabling fails', async () => {
    mcp.updateMcpServer.mockRejectedValue({
      isAxiosError: true,
      response: { status: 500, data: { detail: 'Server unreachable' } },
    });
    const postSpy = vi.spyOn(api, 'post').mockResolvedValue({ data: {} } as never);

    renderInbox();
    fireEvent.click(screen.getByRole('button', { name: 'Disable' }));

    expect(await screen.findByRole('alert')).toHaveTextContent('Server unreachable');
    expect(postSpy).not.toHaveBeenCalled();
  });

  it('hides the Disable button when the alert is not a reconnect alert with a server param', () => {
    ctx.inbox = [
      { ...reauthAlert, id: 'n-no-param', link: '/settings/apps' },
    ];
    const view = renderInbox();
    expect(screen.queryByRole('button', { name: 'Disable' })).not.toBeInTheDocument();

    ctx.inbox = [
      { ...reauthAlert, id: 'n-other', title: 'Backup finished', link: '/settings/apps?server=srv-cal' },
    ];
    view.rerender(<MemoryRouter initialEntries={['/inbox']}><Inbox /></MemoryRouter>);
    expect(screen.queryByRole('button', { name: 'Disable' })).not.toBeInTheDocument();

    ctx.inbox = [
      { ...reauthAlert, id: 'n-proto-rel', link: '//evil.example/settings/apps?server=srv-cal' },
    ];
    view.rerender(<MemoryRouter initialEntries={['/inbox']}><Inbox /></MemoryRouter>);
    expect(screen.queryByRole('button', { name: 'Disable' })).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Reconnect Google Calendar' })).not.toBeInTheDocument();

    ctx.inbox = [
      { ...reauthAlert, id: 'n-backslash', link: '/\\evil.example/settings/apps?server=srv-cal' },
    ];
    view.rerender(<MemoryRouter initialEntries={['/inbox']}><Inbox /></MemoryRouter>);
    expect(screen.queryByRole('button', { name: 'Disable' })).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Reconnect Google Calendar' })).not.toBeInTheDocument();

    ctx.inbox = [
      { ...reauthAlert, id: 'n-wrong-path', link: '/other/page?server=srv-cal' },
    ];
    view.rerender(<MemoryRouter initialEntries={['/inbox']}><Inbox /></MemoryRouter>);
    expect(screen.queryByRole('button', { name: 'Disable' })).not.toBeInTheDocument();
  });

  it('encodes item ids and reports dismiss error separately if mark-read fails after disable succeeds', async () => {
    ctx.inbox = [{ ...reauthAlert, id: 'n/reauth 1' }];
    mcp.updateMcpServer.mockResolvedValue({ id: 'srv-cal', enabled: false });
    const postSpy = vi.spyOn(api, 'post').mockRejectedValue(new Error('network blip'));

    renderInbox();
    fireEvent.click(screen.getByRole('button', { name: 'Disable' }));

    await waitFor(() => expect(mcp.updateMcpServer).toHaveBeenCalledWith('srv-cal', { enabled: false }));
    await waitFor(() => expect(postSpy).toHaveBeenCalledWith('/notifications/n%2Freauth%201/read'));
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not dismiss this alert.');
    expect(ctx.refreshInbox).not.toHaveBeenCalled();
  });

  it('rejects links with ASCII control characters (URL parsing would strip them)', () => {
    for (const link of ['/\t/evil.example/settings/apps?server=srv-cal', '/\n/evil.example', '/settings/apps?server=srv-cal\x00', '/\x7f/evil.example']) {
      ctx.inbox = [{ ...reauthAlert, id: `n-ctrl-${link.length}`, link }];
      const view = renderInbox();
      expect(screen.queryByRole('button', { name: 'Disable' })).not.toBeInTheDocument();
      expect(screen.queryByRole('link', { name: 'Reconnect Google Calendar' })).not.toBeInTheDocument();
      view.unmount();
    }
  });

  it('ignores a double click on Disable while the first one is in flight', async () => {
    let finish: (v: unknown) => void = () => undefined;
    mcp.updateMcpServer.mockReturnValue(new Promise((r) => { finish = r; }));
    const postSpy = vi.spyOn(api, 'post').mockResolvedValue({ data: {} } as never);

    renderInbox();
    const disableBtn = screen.getByRole('button', { name: 'Disable' });
    fireEvent.click(disableBtn);
    fireEvent.click(disableBtn);
    // Dismiss is locked out too while Disable runs.
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }));
    finish({ id: 'srv-cal', enabled: false });

    await waitFor(() => expect(postSpy).toHaveBeenCalledTimes(1));
    expect(mcp.updateMcpServer).toHaveBeenCalledTimes(1);
  });

  it('ignores a double click on Dismiss', async () => {
    let finish: (v: unknown) => void = () => undefined;
    const postSpy = vi.spyOn(api, 'post').mockReturnValue(new Promise((r) => { finish = r; }) as never);

    renderInbox();
    const dismissBtn = screen.getByRole('button', { name: 'Dismiss' });
    fireEvent.click(dismissBtn);
    fireEvent.click(dismissBtn);
    finish({ data: {} });

    await waitFor(() => expect(ctx.refreshInbox).toHaveBeenCalled());
    expect(postSpy).toHaveBeenCalledTimes(1);
  });
});
