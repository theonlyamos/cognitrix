import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '@/lib/api';

vi.mock('@/lib/api', () => ({ api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() } }));
vi.mock('@/lib/desktop', () => ({ isDesktop: () => false }));

const ENDPOINT = 'https://fcm.googleapis.com/fcm/send/here';

function browser(permission: NotificationPermission, subscribed: boolean) {
  const subscription = {
    endpoint: ENDPOINT,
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
  vi.mocked(api.post).mockResolvedValue({ data: { id: '1', label: 'Chrome', endpoint: ENDPOINT } });
  vi.mocked(api.put).mockResolvedValue({ data: {} });
});
afterEach(() => vi.unstubAllGlobals());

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
