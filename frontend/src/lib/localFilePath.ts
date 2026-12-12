/** A link to a file on the agent's computer (file:// or a drive path), as CLI agents write them. */
export function localFilePath(href: string | undefined): string | null {
  if (!href) return null;
  if (/^[a-z]:[\\/]/i.test(href)) return href;
  if (!/^file:/i.test(href)) return null;
  let path = href.replace(/^file:\/\/(localhost)?/i, '');
  try { path = decodeURIComponent(path); } catch { /* keep it as written */ }
  // file:///C:/x -> C:/x
  return /^\/[a-z]:[\\/]/i.test(path) ? path.slice(1) : path;
}
