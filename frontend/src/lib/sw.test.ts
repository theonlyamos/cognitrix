// @vitest-environment node
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { beforeEach, describe, expect, it, vi } from 'vitest';

// public/sw.js run in a stand-in for the service worker's global scope.
const SOURCE = readFileSync(path.resolve(__dirname, '../../public/sw.js'), 'utf8');
const ORIGIN = 'https://app.example';

interface Shown { title: string; body: string; actions?: { action: string; title: string }[]; data?: { url?: string; token?: string } }

function worker({ windows = [] as unknown[], shown = [] as Shown[] } = {}) {
  const listeners: Record<string, (event: unknown) => void> = {};
  const showNotification = vi.fn().mockResolvedValue(undefined);
  const openWindow = vi.fn().mockResolvedValue(null);
  const cacheOpen = vi.fn().mockResolvedValue({ match: vi.fn().mockResolvedValue(undefined), put: vi.fn() });
  const self = {
    location: { origin: ORIGIN },
    addEventListener: (name: string, fn: (event: unknown) => void) => { listeners[name] = fn; },
    skipWaiting: vi.fn(),
    registration: {
      showNotification,
      getNotifications: vi.fn().mockResolvedValue(shown),
    },
    clients: { matchAll: vi.fn().mockResolvedValue(windows), openWindow, claim: vi.fn() },
  };
  new Function('self', 'caches', SOURCE)(self, { open: cacheOpen });
  const run = async (name: string, event: Record<string, unknown>) => {
    let work: Promise<unknown> = Promise.resolve();
    listeners[name]({ ...event, waitUntil: (p: Promise<unknown>) => { work = p; } });
    await work;
  };
  const push = (data: unknown) => run('push', { data: { json: () => data, text: () => '' } });
  const click = (data: unknown, action = '') => run('notificationclick', { action, notification: { data, close: vi.fn() } });
  return { push, click, showNotification, openWindow, cacheOpen };
}

const approval = {
  title: 'Approval needed', body: 'Shell', tag: 'approval-a1', url: '/inbox',
  action_token: 'tok', actions: [{ action: 'approve', title: 'Approve' }, { action: 'deny', title: 'Deny' }],
};

describe('push messages', () => {
  it('leaves them to the focused app', async () => {
    const sw = worker({ windows: [{ id: 'w1', focused: true, url: `${ORIGIN}/home` }] });
    await sw.push(approval);
    expect(sw.showNotification).not.toHaveBeenCalled();
  });

  it('always shows one when no window is in front, quietly for an item already shown', async () => {
    const sw = worker({ shown: [{ title: 'Approval needed', body: 'Shell' }] });
    await sw.push(approval);
    expect(sw.showNotification).toHaveBeenCalledWith('Approval needed', expect.objectContaining({
      tag: 'approval-a1', renotify: false, badge: '/icons/badge-monochrome.png',
      actions: [{ action: 'approve', title: 'Approve' }, { action: 'deny', title: 'Deny' }],
      data: { url: '/inbox', token: 'tok' },
    }));
  });

  it('keeps the Approve and Deny buttons already shown', async () => {
    const sw = worker({ shown: [{ title: 'Approval needed', body: 'Shell', actions: approval.actions, data: { url: '/inbox?item=a1', token: 'tok' } }] });
    await sw.push({ title: 'Approval needed', body: 'Shell, again', tag: 'approval-a1' });
    expect(sw.showNotification).toHaveBeenCalledWith('Approval needed', expect.objectContaining({
      renotify: false, actions: approval.actions, data: { url: '/inbox?item=a1', token: 'tok' },
    }));
  });

  it('sounds again for a new reply in the same chat', async () => {
    const sw = worker({ shown: [{ title: 'Ada replied', body: 'First' }] });
    await sw.push({ title: 'Ada replied', body: 'Second', tag: 'reply-s1', url: '/home?chat=s1', renotify: true });
    expect(sw.showNotification).toHaveBeenCalledWith('Ada replied', expect.objectContaining({ tag: 'reply-s1', renotify: true }));
  });

  it("doesn't read the offline list when no window is open", async () => {
    const sw = worker();
    await sw.push({ title: 'x', body: 'y' });
    expect(sw.cacheOpen).not.toHaveBeenCalled();
    expect(sw.showNotification.mock.calls[0][1]).not.toHaveProperty('renotify');
  });

  it.each([
    ['https://evil.example/x', '/inbox'],
    ['//evil.example/x', '/inbox'],
    ['/\\evil.example', '/inbox'],
    ['/in\tbox', '/inbox'],
    [42, '/inbox'],
    ['/tasks/t1?run=2#log', '/tasks/t1?run=2#log'],
    [`${ORIGIN}/board`, '/board'],
  ])('opens only pages of this site (%s)', async (url, expected) => {
    const sw = worker();
    await sw.push({ title: 'x', body: 'y', url });
    expect(sw.showNotification.mock.calls[0][1].data.url).toBe(expected);
  });
});

describe('pressing a notification', () => {
  let order: string[];
  beforeEach(() => { order = []; });

  function win(id: string, url: string, { answers = false, navigates = true, focused = false } = {}) {
    return {
      id, url, focused,
      focus: vi.fn().mockResolvedValue(undefined),
      postMessage: vi.fn((_msg: unknown, ports: MessagePort[]) => {
        order.push(id);
        if (!answers) throw new Error('no listener');
        ports[0].postMessage({ type: 'cognitrix:opened' });
      }),
      navigate: vi.fn(() => (navigates ? Promise.resolve(null) : Promise.reject(new TypeError('not controlled')))),
    };
  }

  it('asks an app window before a side page, even one in front', async () => {
    const side = win('quick', `${ORIGIN}/quick`, { focused: true, answers: true });
    const app = win('app', `${ORIGIN}/home`, { answers: true });
    const sw = worker({ windows: [side, app] });
    await sw.click({ url: '/tasks/t1' });
    expect(order).toEqual(['app']);
    expect(app.navigate).not.toHaveBeenCalled();
    expect(sw.openWindow).not.toHaveBeenCalled();
  });

  it('tries the next window when one cannot be navigated, then opens a new one', async () => {
    const a = win('a', `${ORIGIN}/home`, { navigates: false });
    const b = win('b', `${ORIGIN}/passkey`, { navigates: false });
    const sw = worker({ windows: [a, b] });
    await sw.click({ url: '/tasks/t1' });
    expect(a.navigate).toHaveBeenCalledWith('/tasks/t1');
    expect(b.navigate).toHaveBeenCalledWith('/tasks/t1');
    expect(sw.openWindow).toHaveBeenCalledWith('/tasks/t1');
  });

  it('opens a new window when none is open, without reading the offline list', async () => {
    const sw = worker();
    await sw.click({ url: '//evil.example' });
    expect(sw.openWindow).toHaveBeenCalledWith('/inbox');
    expect(sw.cacheOpen).not.toHaveBeenCalled();
  });
});
