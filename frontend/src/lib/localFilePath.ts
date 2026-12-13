const DRIVE = /^[a-z]:(?:[\\/]|%5c)/i;

function decodeOnce(text: string): string {
  try { return decodeURIComponent(text); } catch { return text; }
}

/** Cuts a ?query or #fragment (like a #L12 line reference) off a link: not part of the file's name. */
function withoutSuffix(text: string): string {
  const cut = text.search(/[?#]/);
  return cut < 0 ? text : text.slice(0, cut);
}

/**
 * The file path a link to a file on the agent's computer points at (a file://
 * URL or a Windows drive path, as CLI agents write them), decoded once, or
 * null for any other link. react-markdown hands links over encoded (`C:\x`
 * arrives as `C:%5Cx`), so both forms are read. file://host/share is a
 * network path (\\host\share); only an empty host or exactly "localhost" is
 * this computer.
 */
export function localFilePath(href: string | undefined): string | null {
  if (!href) return null;
  if (DRIVE.test(href)) return decodeOnce(withoutSuffix(href));
  const match = /^file:(.*)$/is.exec(href);
  if (!match) return null;
  let rest = withoutSuffix(match[1]);
  let host = '';
  if (rest.startsWith('//')) {
    const slash = rest.indexOf('/', 2);
    host = (slash < 0 ? rest.slice(2) : rest.slice(2, slash)).toLowerCase();
    rest = slash < 0 ? '/' : rest.slice(slash);
  }
  const path = decodeOnce(rest);
  if (host && host !== 'localhost') {
    return `\\\\${decodeOnce(host)}${path.replace(/\//g, '\\')}`;
  }
  // file:///C:/x -> C:/x
  if (/^\/[a-z]:[\\/]/i.test(path)) return path.slice(1);
  return path || null;
}
