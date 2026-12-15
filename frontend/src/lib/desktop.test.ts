import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { safeAppPath, systemNotify } from './desktop';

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
  vi.stubGlobal('Notification', Object.assign(vi.fn(), { permission: 'granted' }));
});
afterEach(() => {
  vi.unstubAllGlobals();
  delete (navigator as unknown as { serviceWorker?: unknown }).serviceWorker;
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
