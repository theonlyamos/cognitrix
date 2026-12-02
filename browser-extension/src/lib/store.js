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
  askSites: true,    // "Ask before a new site": agents only work on sites allowed here or in the chat
  sites: [],         // with askSites: the sites agents are always allowed on in this browser
  scriptSites: [],   // sites where agents may also run page scripts (off everywhere until added)
  agentId: '',
  projectId: '',
};

export async function load() {
  return { ...DEFAULTS, ...(await chrome.storage.local.get(Object.keys(DEFAULTS))) };
}

export async function save(patch) {
  await chrome.storage.local.set(patch);
}

/** Forget the sign-in and the link, keep the server address and choices.
 *  Given the link a caller was working with ({ server, deviceToken }), forget
 *  only if that is still the one saved: an answer about an old link must not
 *  undo a new one. Returns whether it forgot. */
export async function forgetLink(only) {
  if (only && !(await sameLink(only))) return false;
  // The always-allowed sites go with the link: a new link starts with none.
  await chrome.storage.local.set({ token: '', deviceToken: '', deviceId: '', account: '', sites: [], scriptSites: [] });
  return true;
}

/** True while the saved link is still the one in `config`. */
export async function sameLink(config) {
  const now = await chrome.storage.local.get(['server', 'deviceToken']);
  return (now.server || '') === (config.server || '') && (now.deviceToken || '') === (config.deviceToken || '');
}

export function linked(config) {
  return Boolean(config.server && config.deviceToken);
}

/** The powers this browser reports to the server. */
export function powers(config) {
  // Agents can always work in tabs the person opened the side panel on (Pause stops it).
  return [...(config.page ? ['page'] : []), 'act'];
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

/** Take the waiting request, if `mine(intent)` says it is for this panel. */
export async function takeIntent(mine = () => true) {
  const { intent } = await chrome.storage.session.get('intent');
  if (!intent || !mine(intent)) return null;
  await chrome.storage.session.remove('intent');
  return Date.now() - Number(intent.at || 0) < 60_000 ? intent : null;
}
