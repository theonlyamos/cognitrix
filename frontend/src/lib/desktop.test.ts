import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { desktop, isValidThreadId, RELEASES_URL, safeAppPath, systemNotify } from './desktop';

const tauriInvoke = vi.hoisted(() => vi.fn());
vi.mock('@tauri-apps/api/core', () => ({
  invoke: tauriInvoke,
}));

type Shown = { actions?: unknown[]; data?: { token?: string } };

function browser(shown: Shown[] = [], active = true) {
  const registration = {
    active: active ? {} : null,
    showNotification: vi.fn().mockResolvedValue(undefined),
    getNotifications: vi.fn().mockResolvedValue(shown),
  };
  Object.defineProperty(navigator, 'serviceWorker', {
    configurable: true,
    value: { getRegistration: vi.fn().mockResolvedValue(registration) },
  });
  return registration;
}

beforeEach(() => {
  tauriInvoke.mockReset().mockResolvedValue(undefined);
  vi.stubGlobal('Notification', Object.assign(vi.fn(), { permission: 'granted' }));
});
afterEach(() => {
  vi.unstubAllGlobals();
  delete (navigator as unknown as { serviceWorker?: unknown }).serviceWorker;
  delete (window as unknown as { __TAURI_INTERNALS__?: unknown }).__TAURI_INTERNALS__;
});

describe('RELEASES_URL', () => {
  it('points to the Cognitrix GitHub releases page', () => {
    expect(RELEASES_URL).toBe('https://github.com/theonlyamos/cognitrix/releases');
  });
});

describe('safeAppPath', () => {
  it.each([
    ['/tasks/t1?x=1#y', '/tasks/t1?x=1#y'],
    [`${window.location.origin}/board`, '/board'],
    ['https://evil.example/', null],
    ['//evil.example', null],
    ['/\\evil.example', null],
    ['/a\nb', null],
    ['/a\u007fb', null],
    ['', null],
    [undefined, null],
    [42, null],
  ])('%s → %s', (url, expected) => {
    expect(safeAppPath(url)).toBe(expected);
  });
});

describe('systemNotify on the web', () => {
  it('shows it through the worker with the same tag as the push', async () => {
    const registration = browser();
    await expect(systemNotify({ title: 'Ada replied', body: 'Hi', href: '/home?chat=s1', tag: 'reply-s1', renotify: true })).resolves.toBe(true);
    expect(registration.showNotification).toHaveBeenCalledWith('Ada replied', expect.objectContaining({
      tag: 'reply-s1', renotify: true, badge: '/icons/badge-monochrome.png', data: { url: '/home?chat=s1', token: '' },
    }));
  });

  it("doesn't replace a push that has Approve and Deny buttons", async () => {
    const registration = browser([{ actions: [{ action: 'approve' }], data: { token: 't' } }]);
    await expect(systemNotify({ title: 'Approval', body: 'x', tag: 'approval-a1', renotify: true })).resolves.toBe(true);
    expect(registration.getNotifications).toHaveBeenCalledWith({ tag: 'approval-a1' });
    expect(registration.showNotification).not.toHaveBeenCalled();
  });

  it("doesn't show an item twice, but shows a new reply again", async () => {
    const registration = browser([{ data: { token: '' } }]);
    await systemNotify({ title: 'Question', body: 'x', tag: 'question-q1' });
    expect(registration.showNotification).not.toHaveBeenCalled();
    await systemNotify({ title: 'Ada replied', body: 'again', tag: 'reply-s1', renotify: true });
    expect(registration.showNotification).toHaveBeenCalledTimes(1);
  });

  it('keeps tags to 60 characters, as the server does', async () => {
    const registration = browser();
    const tag = `reply-${'x'.repeat(80)}`;
    await systemNotify({ title: 't', body: 'b', tag });
    expect(registration.getNotifications).toHaveBeenCalledWith({ tag: tag.slice(0, 60) });
    expect(registration.showNotification.mock.calls[0][1].tag).toBe(tag.slice(0, 60));
  });

  it('opens only pages of this site', async () => {
    const registration = browser();
    await systemNotify({ title: 't', body: 'b', href: '/\\evil.example' });
    expect(registration.showNotification.mock.calls[0][1].data.url).toBe('/inbox');
  });

  it('falls back to a page notification with the icon, kept up when urgent', async () => {
    browser([], false);
    const dispatch = vi.spyOn(window, 'dispatchEvent');
    vi.spyOn(window, 'focus').mockImplementation(() => {});
    await expect(systemNotify({ title: 't', body: 'b', href: '//evil.example', urgent: true, tag: 'note-1' })).resolves.toBe(true);
    const NotificationMock = Notification as unknown as ReturnType<typeof vi.fn>;
    expect(NotificationMock).toHaveBeenCalledWith('t', expect.objectContaining({ icon: '/icons/icon-192.png', requireInteraction: true, tag: 'note-1' }));
    const made = NotificationMock.mock.instances[0] as { onclick?: () => void };
    made.onclick?.();
    const opened = dispatch.mock.calls.map(([e]) => e).find((e) => e.type === 'cognitrix:open') as CustomEvent<string>;
    expect(opened.detail).toBe('/inbox');
  });

  it('shows nothing without permission', async () => {
    vi.stubGlobal('Notification', Object.assign(vi.fn(), { permission: 'default' }));
    const registration = browser();
    await expect(systemNotify({ title: 't', body: 'b' })).resolves.toBe(false);
    expect(registration.showNotification).not.toHaveBeenCalled();
  });
});

describe('desktop.openThreadWindow', () => {
  it('validates thread and team ids strictly', () => {
    expect(isValidThreadId('sess-123_abc')).toBe(true);
    expect(isValidThreadId('550e8400-e29b-41d4-a716-446655440000')).toBe(true);
    for (const bad of ['', '../etc', 'a&b=1', 'a?b=1', 'a/b', 'a b', 'x'.repeat(129)]) {
      expect(isValidThreadId(bad), bad).toBe(false);
    }
  });

  it('no-ops on web and invokes open_thread_window on desktop with validated ids', async () => {
    await expect(desktop.openThreadWindow('sess-1', { title: 'Hello' })).resolves.toBeNull();
    expect(tauriInvoke).not.toHaveBeenCalled();

    (window as unknown as { __TAURI_INTERNALS__?: Record<string, unknown> }).__TAURI_INTERNALS__ = {};
    await desktop.openThreadWindow('sess-1', { title: 'Release notes', teamId: 'team-9' });
    expect(tauriInvoke).toHaveBeenCalledWith('open_thread_window', {
      sessionId: 'sess-1',
      title: 'Release notes',
      teamId: 'team-9',
    });

    tauriInvoke.mockClear();
    await expect(desktop.openThreadWindow('../bad')).rejects.toThrow('Invalid thread id');
    await expect(desktop.openThreadWindow('sess-1', { teamId: 'bad&q=1' })).rejects.toThrow('Invalid team id');
    expect(tauriInvoke).not.toHaveBeenCalled();
  });
});

describe('desktop.updateStatus', () => {
  it('returns null on web, invokes update_status on desktop, and falls back to null on error', async () => {
    await expect(desktop.updateStatus()).resolves.toBeNull();
    expect(tauriInvoke).not.toHaveBeenCalled();

    (window as unknown as { __TAURI_INTERNALS__?: Record<string, unknown> }).__TAURI_INTERNALS__ = {};
    const status = {
      enabled: true,
      current: '0.7.36',
      phase: 'ready' as const,
      version: '0.7.37',
      notes: 'Bug fixes',
      downloaded: 100,
      total: 100,
      error: null,
    };
    tauriInvoke.mockResolvedValueOnce(status);
    await expect(desktop.updateStatus()).resolves.toEqual(status);
    expect(tauriInvoke).toHaveBeenCalledWith('update_status', undefined);

    tauriInvoke.mockRejectedValueOnce(new Error('unknown command'));
    await expect(desktop.updateStatus()).resolves.toBeNull();
  });
});

describe('desktop.dismissUpdateError', () => {
  it('returns null on web, invokes dismiss_update_error on desktop, and falls back to null on older shells', async () => {
    await expect(desktop.dismissUpdateError()).resolves.toBeNull();
    expect(tauriInvoke).not.toHaveBeenCalled();

    (window as unknown as { __TAURI_INTERNALS__?: Record<string, unknown> }).__TAURI_INTERNALS__ = {};
    const cleared = {
      enabled: true,
      current: '0.7.36',
      phase: 'idle' as const,
      version: null,
      notes: null,
      downloaded: 0,
      total: null,
      error: null,
    };
    tauriInvoke.mockResolvedValueOnce(cleared);
    await expect(desktop.dismissUpdateError()).resolves.toEqual(cleared);
    expect(tauriInvoke).toHaveBeenCalledWith('dismiss_update_error', undefined);

    tauriInvoke.mockRejectedValueOnce(new Error('unknown command: dismiss_update_error'));
    await expect(desktop.dismissUpdateError()).resolves.toBeNull();
  });
});
