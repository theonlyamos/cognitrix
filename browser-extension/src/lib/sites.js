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

/** May an agent use `site`? Any web page: agents are allowed on every site (only the
 *  places in `neverAllowed` are kept from them). The other arguments are kept for callers. */
// eslint-disable-next-line no-unused-vars
export function siteOk(site, _config, _chat = []) {
  return Boolean(site);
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
