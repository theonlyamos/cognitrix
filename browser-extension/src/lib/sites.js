// Sites an agent may work on. A site is named the way the server names it
// (cognitrix/browser/act.py clean_host): the host, lower case, without a
// leading "www.", with its port when that is not the usual one.

/** The site of an address, or '' when it is not a web page. */
export function siteOf(url) {
  let parsed;
  try {
    parsed = new URL(String(url || ''));
  } catch {
    return '';
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return '';
  let host = parsed.hostname.toLowerCase();
  if (!host) return '';
  if (host.startsWith('www.') && host.split('.').length > 2) host = host.slice(4);
  return parsed.port ? `${host}:${parsed.port}` : host;
}

/** A site as typed by a person ("GitHub.com", "https://www.github.com/x"), or ''. */
export function cleanSite(text) {
  if (typeof text !== 'string') return '';
  const value = text.trim().toLowerCase();
  if (!value || /\s/.test(value)) return '';
  return siteOf(value.includes('://') ? value : `https://${value}`);
}

const STORES = /^(chromewebstore\.google\.com|chrome\.google\.com|microsoftedge\.microsoft\.com)$/;

/** Why agents can never work on this address, whatever is allowed; '' when they could. */
export function neverAllowed(url, server) {
  const site = siteOf(url);
  if (!site) return 'Agents can only work on web pages, not on the browser\'s own pages or files.';
  if (STORES.test(site.split(':')[0])) return 'Agents can never work in the extension store.';
  // Cognitrix itself: an agent there could approve its own requests.
  if (server && siteOf(server) === site) return 'Agents can never work in Cognitrix itself.';
  return '';
}

/** True when `site` is allowed: always (the browser's own list) or in this chat (sent with the call). */
export function isAllowed(site, always = [], chat = []) {
  return Boolean(site) && (always.includes(site) || chat.includes(site));
}

/** May an agent use `site`? Only the ones allowed always or in the chat, unless the person
 *  turned "Ask before a new site" off: then any web page. */
export function siteOk(site, config, chat = []) {
  return Boolean(site) && (config?.askSites === false || isAllowed(site, config?.sites || [], chat));
}

/** A tidy list of sites: cleaned, no repeats, at most 200. */
export function cleanSites(list) {
  const out = [];
  for (const item of Array.isArray(list) ? list : []) {
    const site = cleanSite(item);
    if (site && !out.includes(site)) out.push(site);
    if (out.length >= 200) break;
  }
  return out;
}
