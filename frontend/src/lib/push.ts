import { api } from '@/lib/api';
import { isDesktop } from '@/lib/desktop';

// Push notifications for this browser or installed web app: they arrive even
// when no Cognitrix tab is open. Once the person allowed notifications here,
// push stays on (keepPushOn) until they turn it off on this device.

export interface PushDevice {
  id: string;
  label: string;
  endpoint: string;
  /** Kinds of event this browser doesn't want pushed. */
  muted?: string[];
}

/** Set when the person turned push off on this device, so it isn't switched back on by itself. */
const OFF_KEY = 'cognitrix.push.off';
/** Set when the person answered the "get notified" offer (either way). */
const ASKED_KEY = 'cognitrix.push.asked';

function readFlag(key: string): boolean {
  try {
    return Boolean(localStorage.getItem(key));
  } catch {
    return false;
  }
}

function setFlag(key: string, on: boolean) {
  try {
    if (on) localStorage.setItem(key, String(Date.now()));
    else localStorage.removeItem(key);
  } catch {
    /* storage blocked: the choice lasts for this page only */
  }
}

export const pushTurnedOff = () => readFlag(OFF_KEY);
export const pushOfferAnswered = () => readFlag(ASKED_KEY);
export const answerPushOffer = () => setFlag(ASKED_KEY, true);

export interface PushState {
  /** The server offers push (it doesn't in the desktop app). */
  available: boolean;
  public_key: string;
  subscriptions: PushDevice[];
}

export const pushSupported = () =>
  typeof window !== 'undefined'
  && 'serviceWorker' in navigator
  && 'PushManager' in window
  && typeof Notification !== 'undefined';

export async function getPushState(): Promise<PushState> {
  return (await api.get<PushState>('/push')).data;
}

function keyBytes(base64url: string): Uint8Array {
  const padded = base64url.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - (base64url.length % 4)) % 4);
  return Uint8Array.from(atob(padded), (c) => c.charCodeAt(0));
}

/** "Chrome on Android" from the user agent; good enough to tell devices apart. */
export function deviceLabel(ua = navigator.userAgent): string {
  const browser = /Edg\//.test(ua) ? 'Edge' : /Firefox\//.test(ua) ? 'Firefox' : /Chrome\//.test(ua) ? 'Chrome' : /Safari\//.test(ua) ? 'Safari' : 'Browser';
  const system = /Android/.test(ua) ? 'Android' : /iPhone|iPad/.test(ua) ? 'iOS' : /Windows/.test(ua) ? 'Windows' : /Mac OS X/.test(ua) ? 'Mac' : /Linux/.test(ua) ? 'Linux' : '';
  return system ? `${browser} on ${system}` : browser;
}

/** This browser's own subscription address, when push is on here. */
export async function currentEndpoint(): Promise<string | null> {
  if (!pushSupported()) return null;
  const registration = await navigator.serviceWorker.getRegistration('/');
  const subscription = await registration?.pushManager.getSubscription();
  return subscription?.endpoint ?? null;
}

export async function enablePush(publicKey: string, muted: string[] = []): Promise<PushDevice> {
  if (!pushSupported()) throw new Error("This browser can't receive push notifications. On an iPhone or iPad, add Cognitrix to the Home Screen first.");
  const permission = await Notification.requestPermission();
  if (permission !== 'granted') throw new Error('Notifications are blocked for this site. Allow them in the browser settings, then try again.');
  const registration = await navigator.serviceWorker.register('/sw.js', { scope: '/' });
  await navigator.serviceWorker.ready;
  const existing = await registration.pushManager.getSubscription();
  // A subscription made for another server key can't be reused.
  if (existing) await existing.unsubscribe();
  const subscription = await registration.pushManager.subscribe({
    userVisibleOnly: true,
    applicationServerKey: keyBytes(publicKey) as BufferSource,
  });
  const json = subscription.toJSON();
  const { data } = await api.post<PushDevice>('/push/subscriptions', {
    endpoint: json.endpoint, keys: json.keys, label: deviceLabel(), muted,
  });
  setFlag(OFF_KEY, false);
  return data;
}

export async function disablePush(): Promise<void> {
  setFlag(OFF_KEY, true);
  const registration = await navigator.serviceWorker.getRegistration('/');
  const subscription = await registration?.pushManager.getSubscription();
  if (!subscription) return;
  await api.post('/push/unsubscribe', { endpoint: subscription.endpoint }).catch(() => {});
  await subscription.unsubscribe();
}

export async function removePushDevice(id: string): Promise<void> {
  await api.delete(`/push/subscriptions/${id}`);
}

export async function sendTestPush(): Promise<void> {
  await api.post('/push/test');
}

/** Tell the server which events this browser switched off (Settings ›
 *  Notifications), so they aren't pushed to it either. */
export async function syncMutedEvents(muted: string[]): Promise<void> {
  const endpoint = await currentEndpoint().catch(() => null);
  if (!endpoint) return;
  await api.put('/push/muted', { endpoint, muted }).catch(() => {});
}

/** Whether to offer push here: a browser that can take it, on a server that
 *  sends it, where the person hasn't allowed or blocked notifications yet. */
export function canOfferPush(): boolean {
  return !isDesktop()
    && pushSupported()
    && Notification.permission === 'default'
    && !pushTurnedOff()
    && !pushOfferAnswered();
}

let keeping: Promise<void> | null = null;

/** Notifications are allowed here and push wasn't turned off: make sure this
 *  browser is subscribed and the server has it. A subscription the browser
 *  dropped, or one the server forgot (it was refused once, the server's key
 *  changed), is made again without asking, since the person already allowed
 *  notifications. Runs once per page load. */
export function keepPushOn(muted: string[]): Promise<void> {
  if (keeping) return keeping;
  keeping = (async () => {
    if (isDesktop() || !pushSupported() || Notification.permission !== 'granted' || pushTurnedOff()) return;
    const state = await getPushState();
    if (!state.available || !state.public_key) return;
    const here = await currentEndpoint();
    const known = here ? state.subscriptions.find((s) => s.endpoint === here) : undefined;
    if (known) {
      const want = [...muted].sort().join(',');
      if ((known.muted ?? []).slice().sort().join(',') !== want) await syncMutedEvents(muted);
      return;
    }
    await enablePush(state.public_key, muted);
  })().catch(() => {
    /* not now: the next page load tries again */
  });
  return keeping;
}
