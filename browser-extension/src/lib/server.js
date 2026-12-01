// Server addresses and the names a linked browser shows under.

/** A typed server address as an origin ("https://host[:port]"), or '' when it isn't one.
 *  No scheme means https, except for this computer and private networks, where it means http. */
export function normalizeServer(value) {
  let text = String(value || '').trim();
  if (!text) return '';
  if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(text)) {
    const host = text.split('/')[0].split(':')[0].toLowerCase();
    text = (isLocalHost(host) ? 'http://' : 'https://') + text;
  }
  let url;
  try {
    url = new URL(text);
  } catch {
    return '';
  }
  if (url.protocol !== 'https:' && url.protocol !== 'http:') return '';
  if (!url.hostname || url.username || url.password) return '';
  return url.origin;
}

export function isLocalHost(host) {
  const h = String(host || '').toLowerCase();
  return h === 'localhost' || h.endsWith('.localhost') || h === '[::1]' || /^127\./.test(h)
    || /^10\./.test(h) || /^192\.168\./.test(h) || /^172\.(1[6-9]|2\d|3[01])\./.test(h)
    || /^100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\./.test(h) || h.endsWith('.ts.net') || h.endsWith('.local');
}

/** The permission pattern for a server origin. */
export function originPattern(origin) {
  return `${origin}/*`;
}

/** "Chrome on Windows", from the browser's own description of itself. */
export function browserName(nav) {
  const ua = String(nav?.userAgent || '');
  const brands = (nav?.userAgentData?.brands || []).map((b) => b.brand);
  let browser = 'Chrome';
  if (brands.includes('Microsoft Edge') || /Edg\//.test(ua)) browser = 'Edge';
  else if (brands.includes('Brave') || nav?.brave) browser = 'Brave';
  else if (brands.includes('Opera') || /OPR\//.test(ua)) browser = 'Opera';
  else if (/Vivaldi/.test(ua)) browser = 'Vivaldi';
  const system = systemName(nav);
  return system ? `${browser} on ${system}` : browser;
}

export function systemName(nav) {
  const platform = String(nav?.userAgentData?.platform || '');
  const ua = String(nav?.userAgent || '');
  if (/Windows/i.test(platform) || /Windows/.test(ua)) return 'Windows';
  if (/mac/i.test(platform) || /Mac OS X/.test(ua)) return 'macOS';
  if (/Chrom(e|ium) ?OS/i.test(platform) || /CrOS/.test(ua)) return 'ChromeOS';
  if (/Linux/i.test(platform) || /Linux/.test(ua)) return 'Linux';
  return '';
}

/** The host of a page address, for showing ("example.com"), or ''. */
export function hostOf(url) {
  try {
    const u = new URL(String(url || ''));
    return u.protocol === 'http:' || u.protocol === 'https:' ? u.host : '';
  } catch {
    return '';
  }
}

/** Pages the extension can't read: the browser's own, stores, files, other extensions. */
export function readable(url) {
  const host = hostOf(url);
  if (!host) return false;
  return !/^(chromewebstore\.google\.com|chrome\.google\.com|microsoftedge\.microsoft\.com)$/i.test(host);
}
