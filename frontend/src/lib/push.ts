import { api, API_BASE } from '@/lib/api';
import { isDesktop } from '@/lib/desktop';
import { getToken } from '@/lib/session';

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
export const OFF_KEY = 'cognitrix.push.off';
/** Set when the person answered the "get notified" offer (either way). */
export const ASKED_KEY = 'cognitrix.push.asked';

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
/** Push was switched off for this browser (here or from another device). */
export const markPushTurnedOff = () => setFlag(OFF_KEY, true);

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

/** This browser's subscription address, as last seen: presence reports on
 *  blur and page hide go out at once, without waiting on the worker. */
let knownEndpoint: string | null = null;

/** This browser's own subscription address, when push is on here. */
export async function currentEndpoint(): Promise<string | null> {
  if (!pushSupported()) return null;
  const registration = await navigator.serviceWorker.getRegistration('/');
  const subscription = await registration?.pushManager.getSubscription();
  knownEndpoint = subscription?.endpoint ?? null;
  return knownEndpoint;
}

function sameKey(subscription: PushSubscription, publicKey: string): boolean {
  const have = subscription.options?.applicationServerKey;
  if (!have) return false;
  const a = new Uint8Array(have);
  let b: Uint8Array;
  try {
    b = keyBytes(publicKey);
  } catch {
    return false;
  }
  return a.length === b.length && a.every((byte, i) => byte === b[i]);
}

async function subscribe(registration: ServiceWorkerRegistration, publicKey: string): Promise<PushSubscription> {
  const existing = await registration.pushManager.getSubscription();
  // Kept when it was made for this server's key (another tab may have just
  // made it); one made for another key can't be reused.
  if (existing && sameKey(existing, publicKey)) return existing;
  if (existing) await existing.unsubscribe();
  const options = { userVisibleOnly: true, applicationServerKey: keyBytes(publicKey) as BufferSource };
  try {
    return await registration.pushManager.subscribe(options);
  } catch (err) {
    if (!(err instanceof DOMException && err.name === 'InvalidStateError')) throw err;
    // A subscription for another key appeared meanwhile: drop it and retry.
    const other = await registration.pushManager.getSubscription();
    if (other) await other.unsubscribe();
    return registration.pushManager.subscribe(options);
  }
}

export async function enablePush(publicKey: string, muted: string[] = []): Promise<PushDevice> {
  if (!pushSupported()) throw new Error("This browser can't receive push notifications. On an iPhone or iPad, add Cognitrix to the Home Screen first.");
  const permission = await Notification.requestPermission();
  if (permission !== 'granted') throw new Error('Notifications are blocked for this site. Allow them in the browser settings, then try again.');
  const registration = await navigator.serviceWorker.register('/sw.js', { scope: '/' });
  await navigator.serviceWorker.ready;
  const subscription = await subscribe(registration, publicKey);
  const json = subscription.toJSON();
  const { data } = await api.post<PushDevice>('/push/subscriptions', {
    endpoint: json.endpoint, keys: json.keys, label: deviceLabel(), muted,
  });
  knownEndpoint = subscription.endpoint;
  setFlag(OFF_KEY, false);
  return data;
}

export async function disablePush(): Promise<void> {
  setFlag(OFF_KEY, true);
  const registration = await navigator.serviceWorker.getRegistration('/');
  const subscription = await registration?.pushManager.getSubscription();
  knownEndpoint = null;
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

let mutedLatest: string[] | null = null;
let mutedRun: Promise<boolean> | null = null;

async function putMuted(muted: string[]): Promise<boolean> {
  const endpoint = await currentEndpoint().catch(() => null);
  // Not subscribed here: nothing to update (a new subscription carries the list).
  if (!endpoint) return true;
  try {
    await api.put('/push/muted', { endpoint, muted });
    return true;
  } catch {
    return false;
  }
}

/** Tell the server which events this browser switched off (Settings ›
 *  Notifications), so they aren't pushed to it either. One request at a
 *  time: changes made meanwhile are sent together, newest last. Resolves
 *  true when the server has the newest list. */
export function syncMutedEvents(muted: string[]): Promise<boolean> {
  mutedLatest = [...muted];
  if (mutedRun) return mutedRun;
  mutedRun = (async () => {
    let ok = true;
    try {
      while (mutedLatest) {
        const list = mutedLatest;
        mutedLatest = null;
        ok = await putMuted(list);
      }
      return ok;
    } finally {
      mutedRun = null;
    }
  })();
  return mutedRun;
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

let keeping: { user: string; run: Promise<void> } | null = null;

async function keepOn(muted: string[]): Promise<boolean> {
  if (isDesktop() || !pushSupported() || Notification.permission !== 'granted' || pushTurnedOff()) return false;
  const state = await getPushState();
  if (!state.available || !state.public_key) return true;
  const registration = await navigator.serviceWorker.getRegistration('/');
  const existing = await registration?.pushManager.getSubscription() ?? null;
  knownEndpoint = existing?.endpoint ?? null;
  const known = existing ? state.subscriptions.find((s) => s.endpoint === existing.endpoint) : undefined;
  if (known) {
    const want = [...muted].sort().join(',');
    if ((known.muted ?? []).slice().sort().join(',') !== want) await syncMutedEvents(muted);
    return true;
  }
  if (existing && sameKey(existing, state.public_key)) {
    // Subscribed for this server, but the server no longer lists it: it was
    // turned off from another device ("Turn off" in Settings). Respect that.
    await existing.unsubscribe().catch(() => false);
    knownEndpoint = null;
    markPushTurnedOff();
    return true;
  }
  await enablePush(state.public_key, muted);
  return true;
}

/** Notifications are allowed here and push wasn't turned off: make sure this
 *  browser is subscribed and the server has it. A subscription the browser
 *  dropped, or one made for an older server key, is made again without
 *  asking, since the person already allowed notifications. Runs once per
 *  page load and account (again after an error, or once notifications are
 *  allowed); tabs take turns where the browser has Web Locks. */
export function keepPushOn(muted: string[], userId = ''): Promise<void> {
  if (keeping && keeping.user === userId) return keeping.run;
  const entry: { user: string; run: Promise<void> } = { user: userId, run: Promise.resolve() };
  const forget = () => {
    if (keeping === entry) keeping = null;
  };
  const locks = typeof navigator !== 'undefined' ? (navigator as Navigator & { locks?: LockManager }).locks : undefined;
  const work = () => keepOn(muted);
  entry.run = (locks?.request ? locks.request('cognitrix-push-keep', work) : work())
    .then((done) => {
      if (!done) forget();  // notifications not allowed yet: try again later
    })
    .catch(() => {
      forget();  // not now: the next try runs it again
    });
  keeping = entry;
  return entry.run;
}

/** Signing out on this browser: stop its pushes (they would show the last
 *  account's chats to the next person) without turning push off for good,
 *  so it comes back when someone signs in here again. */
export async function unsubscribeOnLogout(token: string): Promise<void> {
  keeping = null;
  mutedLatest = null;
  knownEndpoint = null;
  if (!pushSupported()) return;
  try {
    const registration = await navigator.serviceWorker.getRegistration('/');
    const subscription = await registration?.pushManager.getSubscription();
    if (!subscription) return;
    await fetch(`${API_BASE}/push/unsubscribe`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
      body: JSON.stringify({ endpoint: subscription.endpoint }),
      keepalive: true,
    }).catch(() => undefined);
    await subscription.unsubscribe().catch(() => false);
  } catch {
    /* best effort */
  }
}

/** Tell the server whether this browser is in front of the person, and on
 *  which chat, so it doesn't push what is already on screen. Quietly does
 *  nothing when push isn't on here or the call fails. */
export async function reportPresence(focused: boolean, sessionId: string | null, keepalive = false): Promise<void> {
  try {
    const endpoint = knownEndpoint ?? (keepalive ? null : await currentEndpoint());
    const token = getToken();
    if (!endpoint || !token) return;
    await fetch(`${API_BASE}/push/presence`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
      body: JSON.stringify({ endpoint, focused, session_id: sessionId }),
      keepalive,
    });
  } catch {
    /* ignored: presence is only a hint */
  }
}
