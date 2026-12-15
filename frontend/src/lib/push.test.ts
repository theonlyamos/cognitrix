import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '@/lib/api';

vi.mock('@/lib/api', () => ({ api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() }, API_BASE: '/api/v1' }));
vi.mock('@/lib/desktop', () => ({ isDesktop: () => false }));

const ENDPOINT = 'https://fcm.googleapis.com/fcm/send/here';

// 'BAAA' as bytes: the server key the tests use.
const KEY_BYTES = [4, 0, 0];

function browser(permission: NotificationPermission, subscribed: boolean, key: number[] | null = KEY_BYTES) {
  const subscription = {
    endpoint: ENDPOINT,
    options: { applicationServerKey: key ? Uint8Array.from(key).buffer : null },
    unsubscribe: vi.fn().mockResolvedValue(true),
    toJSON: () => ({ endpoint: ENDPOINT, keys: { p256dh: 'p', auth: 'a' } }),
  };
  const registration = {
    pushManager: {
      getSubscription: vi.fn().mockResolvedValue(subscribed ? subscription : null),
      subscribe: vi.fn().mockResolvedValue(subscription),
    },
  };
  vi.stubGlobal('Notification', { permission, requestPermission: vi.fn().mockResolvedValue(permission) });
  vi.stubGlobal('PushManager', function PushManager() {});
  Object.defineProperty(navigator, 'serviceWorker', {
    configurable: true,
    value: { getRegistration: vi.fn().mockResolvedValue(registration), register: vi.fn().mockResolvedValue(registration), ready: Promise.resolve(registration) },
  });
  return registration;
}

async function load() {
  vi.resetModules();
  return import('./push');
}

beforeEach(() => {
  localStorage.clear();
  vi.mocked(api.get).mockReset();
  vi.mocked(api.post).mockReset();
  vi.mocked(api.put).mockReset();
  vi.mocked(api.post).mockResolvedValue({ data: { id: '1', label: 'Chrome', endpoint: ENDPOINT } });
  vi.mocked(api.put).mockResolvedValue({ data: {} });
});
afterEach(() => vi.unstubAllGlobals());

function signedIn(token = 'jwt') {
  localStorage.setItem('token', token);
}

describe('keepPushOn', () => {
  it('subscribes again, without asking, once notifications are allowed', async () => {
    const registration = browser('granted', false);
    vi.mocked(api.get).mockResolvedValue({ data: { available: true, public_key: 'BAAA', subscriptions: [] } });
    const push = await load();
    await push.keepPushOn(['chat_reply']);
    expect(registration.pushManager.subscribe).toHaveBeenCalled();
    expect(api.post).toHaveBeenCalledWith('/push/subscriptions', expect.objectContaining({ endpoint: ENDPOINT, muted: ['chat_reply'] }));
  });

  it('only updates the muted events of a browser the server knows', async () => {
    const registration = browser('granted', true);
    vi.mocked(api.get).mockResolvedValue({ data: { available: true, public_key: 'BAAA', subscriptions: [{ id: '1', label: 'x', endpoint: ENDPOINT, muted: [] }] } });
    const push = await load();
    await push.keepPushOn(['task_finished']);
    expect(registration.pushManager.subscribe).not.toHaveBeenCalled();
    expect(api.put).toHaveBeenCalledWith('/push/muted', { endpoint: ENDPOINT, muted: ['task_finished'] });
  });

  it('leaves a browser alone where push was turned off or never allowed', async () => {
    const registration = browser('granted', false);
    vi.mocked(api.get).mockResolvedValue({ data: { available: true, public_key: 'BAAA', subscriptions: [] } });
    localStorage.setItem('cognitrix.push.off', '1');
    let push = await load();
    await push.keepPushOn([]);
    browser('default', false);
    push = await load();
    await push.keepPushOn([]);
    expect(registration.pushManager.subscribe).not.toHaveBeenCalled();
    expect(push.canOfferPush()).toBe(false);  // turned off here: not offered either
    localStorage.clear();
    expect(push.canOfferPush()).toBe(true);
    push.answerPushOffer();
    expect(push.canOfferPush()).toBe(false);
  });
});

describe('keepPushOn across accounts and tabs', () => {
  it('runs once per account, and again for another account', async () => {
    browser('granted', true);
    vi.mocked(api.get).mockResolvedValue({ data: { available: true, public_key: 'BAAA', subscriptions: [{ id: '1', label: 'x', endpoint: ENDPOINT, muted: [] }] } });
    const push = await load();
    await push.keepPushOn([], 'u1');
    await push.keepPushOn([], 'u1');
    expect(api.get).toHaveBeenCalledTimes(1);
    await push.keepPushOn([], 'u2');
    expect(api.get).toHaveBeenCalledTimes(2);
  });

  it('tries again once notifications are allowed, and after an error', async () => {
    browser('default', false);
    vi.mocked(api.get).mockRejectedValueOnce(new Error('down'));
    const push = await load();
    await push.keepPushOn([], 'u1');
    expect(api.get).not.toHaveBeenCalled();
    const registration = browser('granted', false);
    await push.keepPushOn([], 'u1');  // the server was down
    expect(api.get).toHaveBeenCalledTimes(1);
    vi.mocked(api.get).mockResolvedValue({ data: { available: true, public_key: 'BAAA', subscriptions: [] } });
    await push.keepPushOn([], 'u1');
    expect(registration.pushManager.subscribe).toHaveBeenCalled();
  });

  it('respects push turned off from another device', async () => {
    const registration = browser('granted', true);
    vi.mocked(api.get).mockResolvedValue({ data: { available: true, public_key: 'BAAA', subscriptions: [] } });
    const push = await load();
    await push.keepPushOn([], 'u1');
    const subscription = await registration.pushManager.getSubscription();
    expect(subscription.unsubscribe).toHaveBeenCalled();
    expect(registration.pushManager.subscribe).not.toHaveBeenCalled();
    expect(api.post).not.toHaveBeenCalled();
    expect(push.pushTurnedOff()).toBe(true);
  });

  it('makes a new subscription when the server key changed', async () => {
    const registration = browser('granted', true, [9, 9, 9]);
    vi.mocked(api.get).mockResolvedValue({ data: { available: true, public_key: 'BAAA', subscriptions: [] } });
    const push = await load();
    await push.keepPushOn([], 'u1');
    expect(registration.pushManager.subscribe).toHaveBeenCalled();
    expect(push.pushTurnedOff()).toBe(false);
  });

  it('takes turns with other tabs where the browser has Web Locks', async () => {
    browser('granted', true);
    const request = vi.fn((_name: string, work: () => Promise<unknown>) => work());
    Object.defineProperty(navigator, 'locks', { configurable: true, value: { request } });
    vi.mocked(api.get).mockResolvedValue({ data: { available: true, public_key: 'BAAA', subscriptions: [{ id: '1', label: 'x', endpoint: ENDPOINT, muted: [] }] } });
    try {
      const push = await load();
      await push.keepPushOn([], 'u1');
      expect(request).toHaveBeenCalledWith('cognitrix-push-keep', expect.any(Function));
    } finally {
      delete (navigator as unknown as { locks?: unknown }).locks;
    }
  });
});

describe('enablePush', () => {
  it('keeps a subscription made for this server key', async () => {
    const registration = browser('granted', true);
    const push = await load();
    await push.enablePush('BAAA', []);
    const subscription = await registration.pushManager.getSubscription();
    expect(subscription.unsubscribe).not.toHaveBeenCalled();
    expect(registration.pushManager.subscribe).not.toHaveBeenCalled();
    expect(api.post).toHaveBeenCalledWith('/push/subscriptions', expect.objectContaining({ endpoint: ENDPOINT }));
  });

  it('replaces one made for another key', async () => {
    const registration = browser('granted', true, [1, 2, 3]);
    const push = await load();
    await push.enablePush('BAAA', []);
    const subscription = await registration.pushManager.getSubscription();
    expect(subscription.unsubscribe).toHaveBeenCalled();
    expect(registration.pushManager.subscribe).toHaveBeenCalled();
  });
});

describe('syncMutedEvents', () => {
  it('sends one list at a time, the newest last', async () => {
    browser('granted', true);
    let release: () => void = () => {};
    vi.mocked(api.put).mockImplementationOnce(() => new Promise((resolve) => { release = () => resolve({ data: {} }); }));
    const push = await load();
    const first = push.syncMutedEvents(['a']);
    await vi.waitFor(() => expect(api.put).toHaveBeenCalledTimes(1));
    const second = push.syncMutedEvents(['b']);
    const third = push.syncMutedEvents(['c']);
    release();
    await expect(Promise.all([first, second, third])).resolves.toEqual([true, true, true]);
    expect(vi.mocked(api.put).mock.calls.map(([, body]) => (body as { muted: string[] }).muted)).toEqual([['a'], ['c']]);
  });

  it('says so when the server did not take it', async () => {
    browser('granted', true);
    vi.mocked(api.put).mockRejectedValueOnce(new Error('500'));
    const push = await load();
    await expect(push.syncMutedEvents(['a'])).resolves.toBe(false);
  });
});

describe('signing out', () => {
  it('stops pushes here without turning push off for good', async () => {
    const registration = browser('granted', true);
    const fetchMock = vi.fn().mockResolvedValue({ ok: true });
    vi.stubGlobal('fetch', fetchMock);
    vi.mocked(api.get).mockResolvedValue({ data: { available: true, public_key: 'BAAA', subscriptions: [{ id: '1', label: 'x', endpoint: ENDPOINT, muted: [] }] } });
    const push = await load();
    await push.keepPushOn([], 'u1');
    await push.unsubscribeOnLogout('jwt-1');
    expect(fetchMock).toHaveBeenCalledWith(expect.stringMatching(/\/push\/unsubscribe$/), expect.objectContaining({
      method: 'POST', keepalive: true, body: JSON.stringify({ endpoint: ENDPOINT }),
      headers: expect.objectContaining({ Authorization: 'Bearer jwt-1' }),
    }));
    const subscription = await registration.pushManager.getSubscription();
    expect(subscription.unsubscribe).toHaveBeenCalled();
    expect(push.pushTurnedOff()).toBe(false);
    // The next sign-in on this browser checks again.
    await push.keepPushOn([], 'u1');
    expect(api.get).toHaveBeenCalledTimes(2);
  });
});

describe('reportPresence', () => {
  it('tells the server whether this browser is in front, with the open chat', async () => {
    browser('granted', true);
    signedIn('jwt-2');
    const fetchMock = vi.fn().mockResolvedValue({ ok: true });
    vi.stubGlobal('fetch', fetchMock);
    const push = await load();
    await push.reportPresence(true, 's1');
    expect(fetchMock).toHaveBeenCalledWith(expect.stringMatching(/\/push\/presence$/), expect.objectContaining({
      method: 'PUT',
      keepalive: false,
      body: JSON.stringify({ endpoint: ENDPOINT, focused: true, session_id: 's1' }),
      headers: expect.objectContaining({ Authorization: 'Bearer jwt-2' }),
    }));
    await push.reportPresence(false, null, true);
    expect(fetchMock).toHaveBeenLastCalledWith(expect.any(String), expect.objectContaining({ keepalive: true }));
  });

  it('stays quiet without push here, or when the call fails', async () => {
    browser('granted', false);
    signedIn();
    const fetchMock = vi.fn().mockRejectedValue(new Error('offline'));
    vi.stubGlobal('fetch', fetchMock);
    const push = await load();
    await push.reportPresence(true, null);
    expect(fetchMock).not.toHaveBeenCalled();
    browser('granted', true);
    await expect(push.reportPresence(true, null)).resolves.toBeUndefined();
  });
});
