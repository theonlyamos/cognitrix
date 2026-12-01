// What the extension remembers (chrome.storage.local): the server, the
// sign-in, the linked browser's token, and the person's choices.

export const DEFAULTS = {
  server: '',        // "https://host[:port]"
  token: '',         // the sign-in token (short-lived; renewed with deviceToken)
  deviceToken: '',   // the linked browser's token
  deviceId: '',
  account: '',
  name: '',          // "Chrome on Windows"
  page: true,        // "Ask about pages"
  picture: true,     // send a small picture of the tab with a page
  paused: false,
  agentId: '',
  projectId: '',
};

export async function load() {
  return { ...DEFAULTS, ...(await chrome.storage.local.get(Object.keys(DEFAULTS))) };
}

export async function save(patch) {
  await chrome.storage.local.set(patch);
}

/** Forget the sign-in and the link, keep the server address and choices. */
export async function forgetLink() {
  await chrome.storage.local.set({ token: '', deviceToken: '', deviceId: '', account: '' });
}

export function linked(config) {
  return Boolean(config.server && config.deviceToken);
}

/** The powers this browser reports to the server. */
export function powers(config) {
  return config.page ? ['page'] : [];
}

/** Call fn(changes) whenever something saved changes (from any extension page). */
export function onChange(fn) {
  const listener = (changes, area) => {
    if (area === 'local') fn(changes);
  };
  chrome.storage.onChanged.addListener(listener);
  return () => chrome.storage.onChanged.removeListener(listener);
}

// A request handed from the right-click menu or the shortcut to the side
// panel ("ask about the selection on tab 12"). It lives for the browser session.
export async function setIntent(intent) {
  await chrome.storage.session.set({ intent: { ...intent, at: Date.now() } });
}

export async function takeIntent() {
  const { intent } = await chrome.storage.session.get('intent');
  if (!intent) return null;
  await chrome.storage.session.remove('intent');
  return Date.now() - Number(intent.at || 0) < 60_000 ? intent : null;
}
