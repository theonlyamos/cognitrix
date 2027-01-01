import { act, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '@/lib/api';
import { setViewingChat } from '@/lib/chatPresence';
import { NotificationsProvider, replyPreview, useNotifications } from './NotificationsContext';

vi.mock('@/lib/api', () => ({
  api: { get: vi.fn().mockResolvedValue({ data: [] }), post: vi.fn() },
  API_BASE: '/api/v1',
}));

const account = vi.hoisted(() => ({ user: { id: 'u1', email: 'a@example.com' } as { id: string; email: string } | null }));
vi.mock('@/context/AppContext', () => ({
  useUser: () => ({ user: account.user }),
}));

// The polls are run by hand: polls[5000] is the inbox, polls[10000] the tasks.
const polls = vi.hoisted(() => ({} as Record<number, () => unknown>));
const pollEnabled = vi.hoisted(() => ({} as Record<number, boolean>));
vi.mock('@/hooks/usePolling', () => ({
  usePolling: (fn: () => unknown, ms: number, enabled: boolean) => {
    pollEnabled[ms] = enabled;
    if (enabled) polls[ms] = fn;
    else delete polls[ms];
  },
}));

const shell = vi.hoisted(() => ({ desktop: true, shown: true }));
const systemNotify = vi.hoisted(() => vi.fn());
const showMain = vi.hoisted(() => vi.fn());
const onDesktopEvent = vi.hoisted(() => vi.fn().mockResolvedValue(() => {}));
vi.mock('@/lib/desktop', () => ({
  isDesktop: () => shell.desktop,
  systemNotify,
  onDesktopEvent,
  desktop: { engineStatus: vi.fn().mockResolvedValue(null), showMain },
}));

const pushLib = vi.hoisted(() => ({
  offer: false,
  keepPushOn: vi.fn().mockResolvedValue(undefined),
  syncMutedEvents: vi.fn().mockResolvedValue(true),
  reportPresence: vi.fn().mockResolvedValue(undefined),
  answerPushOffer: vi.fn(),
  enablePush: vi.fn().mockResolvedValue({}),
  getPushState: vi.fn().mockResolvedValue({ available: true, public_key: 'k', subscriptions: [] }),
}));
vi.mock('@/lib/push', () => ({
  ASKED_KEY: 'cognitrix.push.asked',
  OFF_KEY: 'cognitrix.push.off',
  reportPresence: pushLib.reportPresence,
  canOfferPush: () => pushLib.offer,
  keepPushOn: pushLib.keepPushOn,
  syncMutedEvents: pushLib.syncMutedEvents,
  answerPushOffer: pushLib.answerPushOffer,
  enablePush: pushLib.enablePush,
  getPushState: pushLib.getPushState,
}));

let ctx: ReturnType<typeof useNotifications>;
beforeEach(() => {
  vi.clearAllMocks();
  for (const key of Object.keys(polls)) delete polls[Number(key)];
  for (const key of Object.keys(pollEnabled)) delete pollEnabled[Number(key)];
  account.user = { id: 'u1', email: 'a@example.com' };
  pushLib.syncMutedEvents.mockResolvedValue(true);
  pushLib.keepPushOn.mockResolvedValue(undefined);
  pushLib.getPushState.mockResolvedValue({ available: true, public_key: 'k', subscriptions: [] });
  vi.mocked(api.get).mockResolvedValue({ data: [] });
  vi.mocked(api.post).mockResolvedValue({ data: {} });
});

function Probe() {
  ctx = useNotifications();
  return (
    <div>
      <span data-testid="toasts">{ctx.toasts.length}</span>
      <span data-testid="history">{ctx.notifications.length}</span>
    </div>
  );
}

function pushApproval() {
  act(() => {
    ctx.push({ event: 'approval', title: 'Approval needed: Bash', body: 'Paused', href: '/inbox' });
  });
}

describe('system notifications', () => {
  beforeEach(() => {
    localStorage.clear();
    systemNotify.mockReset();
    systemNotify.mockImplementation(() => Promise.resolve(shell.shown));
  });

  it('uses a Windows notification instead of the in-app toast in the desktop app', async () => {
    shell.desktop = true;
    shell.shown = true;
    render(<NotificationsProvider><Probe /></NotificationsProvider>);
    pushApproval();
    await waitFor(() => expect(systemNotify).toHaveBeenCalled());
    expect(systemNotify).toHaveBeenCalledWith({ title: 'Approval needed: Bash', body: 'Paused', href: '/inbox', urgent: true });
    await act(async () => {});
    expect(screen.getByTestId('toasts').textContent).toBe('0');
    expect(screen.getByTestId('history').textContent).toBe('1');
  });

  it('falls back to the in-app toast when Windows notifications are off', async () => {
    shell.desktop = true;
    shell.shown = false;
    render(<NotificationsProvider><Probe /></NotificationsProvider>);
    pushApproval();
    await waitFor(() => expect(screen.getByTestId('toasts').textContent).toBe('1'));
  });

  it('opens the pairing card from Windows and never approves from the toast', async () => {
    const pairing = { kind: 'approval', source: 'chat', id: 'pair1', tool_name: 'Manage Paired Computers', needs_device: true };
    let items: unknown[] = [];
    vi.mocked(api.get).mockImplementation(async (path: string) => ({ data: path === '/inbox' ? { items } : [] }));
    shell.desktop = true;
    render(<NotificationsProvider><Probe /></NotificationsProvider>);
    await waitFor(() => expect(ctx.inboxLoaded).toBe(true));
    items = [pairing];
    await act(() => ctx.refreshInbox());

    expect(systemNotify).toHaveBeenCalledWith(expect.objectContaining({
      urgent: true, href: '/inbox?item=pair1', approval: undefined,
    }));
    const [, onAction] = onDesktopEvent.mock.calls.find(([name]) => name === 'notification-action')!;
    act(() => onAction({ approval: 'pair1', approved: true }));
    expect(showMain).toHaveBeenCalledWith('/inbox?item=pair1');
    expect(api.post).not.toHaveBeenCalled();
    await act(async () => onAction({ approval: 'pair1', approved: false }));
    expect(api.post).toHaveBeenCalledWith('/agents/approval', { request_id: 'pair1', approved: false });
  });

  it('keeps the in-app toast on the web', async () => {
    shell.desktop = false;
    shell.shown = true;
    render(<NotificationsProvider><Probe /></NotificationsProvider>);
    pushApproval();
    await waitFor(() => expect(screen.getByTestId('toasts').textContent).toBe('1'));
  });

  it('leaves "engine stopped" to the desktop shell', async () => {
    shell.desktop = true;
    shell.shown = true;
    render(<NotificationsProvider><Probe /></NotificationsProvider>);
    act(() => {
      ctx.push({ event: 'engine', title: 'The local engine stopped', body: 'x', href: '/settings' });
    });
    await waitFor(() => expect(screen.getByTestId('toasts').textContent).toBe('1'));
    expect(systemNotify).not.toHaveBeenCalled();
  });

  it('suppresses background polling, desktop action listeners, and systemNotify in pop-out mode while keeping useNotifications working', async () => {
    shell.desktop = true;
    shell.shown = true;
    render(<NotificationsProvider suppressBackground><Probe /></NotificationsProvider>);
    await act(async () => {});

    // No initial inbox/task fetch, no active polling intervals, no duplicate Windows notification-action handler.
    expect(api.get).not.toHaveBeenCalledWith('/inbox');
    expect(api.get).not.toHaveBeenCalledWith('/tasks');
    expect(pollEnabled[5000]).toBe(false);
    expect(pollEnabled[10000]).toBe(false);
    expect(polls[5000]).toBeUndefined();
    expect(polls[10000]).toBeUndefined();
    expect(onDesktopEvent.mock.calls.some(([name]) => name === 'notification-action')).toBe(false);

    // useNotifications() still works for in-app alerts, without raising OS notifications.
    pushApproval();
    await waitFor(() => expect(screen.getByTestId('toasts').textContent).toBe('1'));
    expect(screen.getByTestId('history').textContent).toBe('1');
    expect(systemNotify).not.toHaveBeenCalled();
  });
});

describe('opening inbox items', () => {
  it('marks an alert read and drops it from the inbox, but leaves approvals', async () => {
    const alert = { kind: 'notification', id: 'n1', title: 'Backup finished' };
    const approval = { kind: 'approval', source: 'chat', id: 'ap1', tool_name: 'Shell' };
    let items: unknown[] = [approval, alert];
    vi.mocked(api.get).mockImplementation(async (path: string) => ({ data: path === '/inbox' ? { items } : [] }));
    vi.mocked(api.post).mockImplementation(async () => {
      items = [approval];
      return { data: { read: true } };
    });
    render(<NotificationsProvider><Probe /></NotificationsProvider>);
    await waitFor(() => expect(ctx.inbox).toHaveLength(2));
    act(() => ctx.openInboxItem(ctx.inbox[0]));
    expect(api.post).not.toHaveBeenCalled();
    expect(ctx.inbox).toHaveLength(2);
    act(() => ctx.openInboxItem(ctx.inbox[1]));
    expect(ctx.inbox.map((i) => i.id)).toEqual(['ap1']);
    expect(api.post).toHaveBeenCalledWith('/notifications/n1/read');
    await waitFor(() => expect(vi.mocked(api.get).mock.calls.filter(([p]) => p === '/inbox').length).toBeGreaterThan(1));
    expect(ctx.inbox.map((i) => i.id)).toEqual(['ap1']);
  });
});

describe('a slow poll after an alert is opened', () => {
  it('does not bring the alert back', async () => {
    const alert = { kind: 'notification', id: 'n2', title: 'Report ready' };
    let unread = true;
    let hold = false;
    let release: (() => void) | undefined;
    vi.mocked(api.get).mockImplementation(async (path: string) => {
      if (path !== '/inbox') return { data: [] };
      const items = unread ? [alert] : [];
      if (hold) {
        // A poll that read the inbox before the alert was opened, and answers late.
        hold = false;
        await new Promise<void>((resolve) => { release = resolve; });
      }
      return { data: { items } };
    });
    vi.mocked(api.post).mockReset();
    vi.mocked(api.post).mockImplementation(async () => {
      unread = false;
      return { data: { read: true } };
    });
    render(<NotificationsProvider><Probe /></NotificationsProvider>);
    await waitFor(() => expect(ctx.inbox).toHaveLength(1));
    hold = true;
    let slow: Promise<void> | undefined;
    act(() => { slow = ctx.refreshInbox(); });
    expect(release).toBeDefined();
    act(() => ctx.openInboxItem(ctx.inbox[0]));
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    await act(async () => {
      release?.();
      await slow;
    });
    expect(ctx.inbox).toHaveLength(0);
  });
});

describe('push on the web', () => {
  beforeEach(() => {
    localStorage.clear();
    shell.desktop = false;
    shell.shown = false;
    pushLib.offer = false;
    systemNotify.mockImplementation(() => Promise.resolve(false));
  });

  it('keeps push on and tells the server which events this browser muted', async () => {
    render(<NotificationsProvider><Probe /></NotificationsProvider>);
    await waitFor(() => expect(pushLib.keepPushOn).toHaveBeenCalledWith([], 'u1'));
    act(() => ctx.setPref('chat_reply', 'desktop', false));
    await waitFor(() => expect(pushLib.syncMutedEvents).toHaveBeenCalledWith(['chat_reply']));
    // In-app only events aren't pushed, so they aren't sent.
    act(() => ctx.setPref('refused', 'desktop', true));
    await act(async () => {});
    expect(pushLib.syncMutedEvents).toHaveBeenCalledTimes(1);
  });

  it('offers notifications the first time there is something to tell, once', async () => {
    render(<NotificationsProvider><Probe /></NotificationsProvider>);
    await waitFor(() => expect(ctx.pushAvailable).toBe(true));
    act(() => ctx.push({ event: 'chat_reply', title: 'Ada replied', body: 'Done', href: '/home?chat=s1', tag: 'reply-s1' }));
    expect(ctx.pushOffer).toBe(false);  // the browser was already asked
    pushLib.offer = true;
    act(() => ctx.push({ event: 'chat_reply', title: 'Ada replied', body: 'Done', href: '/home?chat=s1', tag: 'reply-s1' }));
    expect(ctx.pushOffer).toBe(true);
    act(() => ctx.declinePushOffer());
    expect(ctx.pushOffer).toBe(false);
    expect(pushLib.answerPushOffer).toHaveBeenCalled();
  });

  it("doesn't subscribe, sync or offer in the desktop app", async () => {
    shell.desktop = true;
    pushLib.offer = true;
    render(<NotificationsProvider><Probe /></NotificationsProvider>);
    act(() => ctx.push({ event: 'chat_reply', title: 'Ada replied', body: 'Done' }));
    act(() => ctx.setPref('chat_reply', 'desktop', false));
    await act(async () => {});
    expect(ctx.pushOffer).toBe(false);
    expect(ctx.pushAvailable).toBe(false);
    expect(pushLib.keepPushOn).not.toHaveBeenCalled();
    expect(pushLib.syncMutedEvents).not.toHaveBeenCalled();
    expect(pushLib.reportPresence).not.toHaveBeenCalled();
  });

  it("doesn't offer notifications when the server doesn't send push", async () => {
    pushLib.offer = true;
    pushLib.getPushState.mockResolvedValue({ available: false, public_key: '', subscriptions: [] });
    render(<NotificationsProvider><Probe /></NotificationsProvider>);
    await waitFor(() => expect(ctx.pushAvailable).toBe(false));
    act(() => ctx.push({ event: 'chat_reply', title: 'Ada replied', body: 'Done' }));
    expect(ctx.pushOffer).toBe(false);
  });

  it('keeps push on per account and starts over for the next sign-in', async () => {
    const view = render(<NotificationsProvider><Probe /></NotificationsProvider>);
    await waitFor(() => expect(pushLib.keepPushOn).toHaveBeenCalledWith([], 'u1'));
    account.user = { id: 'u2', email: 'b@example.com' };
    view.rerender(<NotificationsProvider><Probe /></NotificationsProvider>);
    await waitFor(() => expect(pushLib.keepPushOn).toHaveBeenCalledWith([], 'u2'));
    expect(pushLib.keepPushOn).toHaveBeenCalledTimes(2);
  });

  it('sends a muted list again when the server did not take it', async () => {
    render(<NotificationsProvider><Probe /></NotificationsProvider>);
    await waitFor(() => expect(pushLib.keepPushOn).toHaveBeenCalled());
    pushLib.syncMutedEvents.mockResolvedValueOnce(false);
    act(() => ctx.setPref('chat_reply', 'desktop', false));
    await waitFor(() => expect(pushLib.syncMutedEvents).toHaveBeenCalledWith(['chat_reply']));
    await act(async () => {});
    // Not taken: the next change sends the whole list again.
    act(() => ctx.setPref('task_failed', 'desktop', false));
    await waitFor(() => expect(pushLib.syncMutedEvents).toHaveBeenLastCalledWith(['chat_reply', 'task_failed']));
    // Taken: going back to it sends nothing more.
    act(() => ctx.setPref('task_failed', 'desktop', false));
    await act(async () => {});
    expect(pushLib.syncMutedEvents).toHaveBeenCalledTimes(2);
  });

  it('syncs prefs changed while push was being switched on', async () => {
    let finish: () => void = () => {};
    pushLib.keepPushOn.mockImplementation(() => new Promise<void>((resolve) => { finish = resolve; }));
    pushLib.syncMutedEvents.mockResolvedValue(true);
    render(<NotificationsProvider><Probe /></NotificationsProvider>);
    await waitFor(() => expect(pushLib.keepPushOn).toHaveBeenCalledWith([], 'u1'));
    act(() => ctx.setPref('task_finished', 'desktop', false));
    await act(async () => {});
    pushLib.syncMutedEvents.mockClear();
    await act(async () => finish());
    await waitFor(() => expect(pushLib.syncMutedEvents).toHaveBeenCalledWith(['task_finished']));
  });

  it('follows prefs and the offer answered in another tab', async () => {
    pushLib.offer = true;
    render(<NotificationsProvider><Probe /></NotificationsProvider>);
    await waitFor(() => expect(ctx.pushAvailable).toBe(true));
    act(() => ctx.push({ event: 'chat_reply', title: 'Ada replied', body: 'Done' }));
    expect(ctx.pushOffer).toBe(true);
    const version = ctx.pushVersion;
    act(() => {
      window.dispatchEvent(new StorageEvent('storage', { key: 'cognitrix.push.asked', newValue: '1' }));
    });
    expect(ctx.pushOffer).toBe(false);
    expect(ctx.pushVersion).toBe(version + 1);
    const prefs = { ...ctx.prefs, chat_reply: { inApp: true, desktop: false } };
    act(() => {
      window.dispatchEvent(new StorageEvent('storage', { key: 'cognitrix.notificationPrefs:u1', newValue: JSON.stringify(prefs) }));
    });
    expect(ctx.prefs.chat_reply).toEqual({ inApp: true, desktop: false });
  });

  it('tells the server when this window is in front and which chat is open', async () => {
    window.history.pushState({}, '', '/home?chat=s9');
    try {
      render(<NotificationsProvider><Probe /></NotificationsProvider>);
      await waitFor(() => expect(pushLib.reportPresence).toHaveBeenCalledWith(expect.any(Boolean), 's9'));
      act(() => { window.dispatchEvent(new Event('blur')); });
      expect(pushLib.reportPresence).toHaveBeenLastCalledWith(false, 's9', true);
      act(() => { window.dispatchEvent(new Event('focus')); });
      expect(pushLib.reportPresence).toHaveBeenLastCalledWith(true, 's9');
    } finally {
      window.history.pushState({}, '', '/');
    }
  });

  it('updates presence when viewing chat changes outside URL query params', async () => {
    setViewingChat(null);
    try {
      render(<NotificationsProvider><Probe /></NotificationsProvider>);
      await waitFor(() => expect(pushLib.reportPresence).toHaveBeenCalled());
      pushLib.reportPresence.mockClear();
      act(() => { setViewingChat('team-chat-42'); });
      await waitFor(() => expect(pushLib.reportPresence).toHaveBeenCalledWith(expect.any(Boolean), 'team-chat-42'));
    } finally {
      setViewingChat(null);
    }
  });
});

describe('replyPreview', () => {
  it('strips closed and unclosed <think> blocks and clips at 160 chars', () => {
    expect(replyPreview('<think>secret reasoning</think>\n  Final answer.  ')).toBe('Final answer.');
    expect(replyPreview('Start <THINK>unclosed thought')).toBe('Start');
    expect(replyPreview('<think>only thought</think>')).toBe('');
    expect(replyPreview('a'.repeat(200)).length).toBe(160);
    expect(replyPreview('Explain `<think>` tags safely.')).toBe('Explain `<think>` tags safely.');
    expect(replyPreview('<think>\n```py\nunclosed\n</think>\nVisible summary.')).toBe('Visible summary.');
  });
});

describe('what a notification opens', () => {
  beforeEach(() => {
    localStorage.clear();
    shell.desktop = false;
    systemNotify.mockReset();
    systemNotify.mockResolvedValue(true);
  });

  async function arrive(items: unknown[]) {
    let list: unknown[] = [];
    vi.mocked(api.get).mockImplementation(async (path: string) => ({ data: path === '/inbox' ? { items: list } : [] }));
    render(<NotificationsProvider><Probe /></NotificationsProvider>);
    await waitFor(() => expect(ctx.inboxLoaded).toBe(true));
    list = items;
    await act(() => ctx.refreshInbox());
  }

  it('keeps each item\'s own page and tag', async () => {
    await arrive([
      { kind: 'approval', id: 'a1', tool_name: 'Shell', task_id: 't1', params: {} },
      { kind: 'approval', id: 'a2', tool_name: 'Shell', href: '/home?chat=s1', task_id: null, params: {} },
      { kind: 'notification', id: 'n1', title: 'Reconnect Gmail', message: 'x', link: '/settings/apps' },
      { kind: 'question', id: 'question-q1', session_id: 's2', agent_name: 'Ada', question: { request_id: 'q1', prompt: 'Which?' } },
      { kind: 'question', id: 'q2', session_id: 's3', href: '/home?team=t&chat=s3', question: { request_id: 'q2', prompt: 'Why?' } },
      { kind: 'skill_draft', id: 'k1', name: 'Deploy', description: 'd' },
    ]);
    const calls = systemNotify.mock.calls.map(([n]) => n);
    expect(calls).toEqual(expect.arrayContaining([
      expect.objectContaining({ href: '/tasks/t1', tag: 'approval-a1' }),
      expect.objectContaining({ href: '/home?chat=s1', tag: 'approval-a2' }),
      expect.objectContaining({ href: '/settings/apps', tag: 'note-n1' }),
      expect.objectContaining({ href: '/home?chat=s2', tag: 'question-q1', title: 'Ada asked a question' }),
      expect.objectContaining({ href: '/home?team=t&chat=s3', tag: 'question-q2' }),
      expect.objectContaining({ href: '/inbox', tag: 'skill-k1' }),
    ]));
  });

  it('gives every task result its own tag, and sounds again', async () => {
    let tasks = [{ id: 't1', title: 'Backup', status: 'running' }];
    vi.mocked(api.get).mockImplementation(async (path: string) => ({ data: path === '/tasks' ? tasks : { items: [] } }));
    render(<NotificationsProvider><Probe /></NotificationsProvider>);
    await waitFor(() => expect(polls[10000]).toBeDefined());
    await act(async () => { await polls[10000](); });
    tasks = [{ id: 't1', title: 'Backup', status: 'failed' }];
    await act(async () => { await polls[10000](); });
    expect(systemNotify).toHaveBeenCalledWith(expect.objectContaining({ tag: 'task-t1-failed', renotify: true, href: '/tasks/t1' }));
  });

  it('persists chat notifications as read when viewing a chat and on window focus', async () => {
    setViewingChat(null);
    const focusSpy = vi.spyOn(document, 'hasFocus').mockReturnValue(true);
    try {
      render(<NotificationsProvider suppressBackground><Probe /></NotificationsProvider>);
      act(() => {
        ctx.push({ event: 'agent_alert', title: 'Chat 1', body: 'Ping', href: '/home?chat=s1' });
        ctx.push({ event: 'agent_alert', title: 'Team chat 2', body: 'Ping', href: '/home?team=t1&chat=s2#m1' });
        ctx.push({ event: 'task_failed', title: 'Task 1', body: 'Failed', href: '/tasks/t1' });
      });
      expect(ctx.unread).toBe(3);

      // Opening chat s1 marks only s1 read and persists it after leaving s1.
      act(() => { setViewingChat('s1'); });
      await waitFor(() => expect(ctx.unread).toBe(2));
      expect(ctx.notifications.find((n) => n.href === '/home?chat=s1')?.read).toBe(true);
      expect(ctx.notifications.find((n) => n.href === '/home?team=t1&chat=s2#m1')?.read).toBe(false);
      expect(ctx.notifications.find((n) => n.href === '/tasks/t1')?.read).toBe(false);

      act(() => { setViewingChat('s3'); });
      expect(ctx.notifications.find((n) => n.href === '/home?chat=s1')?.read).toBe(true);

      // A notification arriving for the active chat while unfocused stays unread until focus returns.
      focusSpy.mockReturnValue(false);
      act(() => {
        ctx.push({ event: 'agent_alert', title: 'Chat 3 away', body: 'Done', href: '/home?chat=s3' });
      });
      expect(ctx.notifications.find((n) => n.href === '/home?chat=s3')?.read).toBe(false);

      focusSpy.mockReturnValue(true);
      act(() => { window.dispatchEvent(new Event('focus')); });
      await waitFor(() => expect(ctx.notifications.find((n) => n.href === '/home?chat=s3')?.read).toBe(true));

      // markChatRead also handles team chat hrefs with hash fragments without touching non-chat alerts.
      act(() => { ctx.markChatRead('s2'); });
      expect(ctx.notifications.find((n) => n.href === '/home?team=t1&chat=s2#m1')?.read).toBe(true);
      expect(ctx.notifications.find((n) => n.href === '/tasks/t1')?.read).toBe(false);
    } finally {
      setViewingChat(null);
      focusSpy.mockRestore();
    }
  });
});
