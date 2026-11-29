// Works out what someone pasted into the "Add an MCP server" box: a web
// address, a command line, or a JSON config in the shape other apps use
// ({"mcpServers": {"name": {"command": …}}}).

export interface PastedServer {
  kind: 'web' | 'local';
  /** Where it came from, for the "we filled in the rest" note. */
  source: 'address' | 'command' | 'config';
  name: string;
  url?: string;
  transport?: 'http' | 'sse';
  headers?: Record<string, string>;
  command?: string;
  args?: string[];
  env?: Record<string, string>;
  cwd?: string;
  /** How many servers the pasted config held (only the first is used). */
  count?: number;
}

const NOISE = new Set(['mcp', 'api', 'www', 'app', 'server', 'sse']);

export function cleanName(text: string): string {
  return text.replace(/[^A-Za-z0-9_-]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 40);
}

export function nameFromUrl(url: string): string {
  try {
    const host = new URL(url).hostname.split('.');
    const parts = host.length > 1 ? host.slice(0, -1) : host; // drop the .com
    const pick = [...parts].reverse().find((p) => !NOISE.has(p.toLowerCase())) ?? parts[0] ?? '';
    return cleanName(pick.toLowerCase());
  } catch {
    return '';
  }
}

export function nameFromCommand(command: string, args: string[]): string {
  const words = args.filter((a) => !a.startsWith('-'));
  const pick = [...words].reverse().find((a) => /mcp|server/i.test(a)) ?? words[0] ?? command;
  const base = pick.replace(/\\/g, '/').split('/').pop() ?? pick;
  const stripped = base
    .replace(/@[\w.^~-]+$/, '') // a version: pkg@1.2.3
    .replace(/\.(py|js|mjs|ts|exe)$/i, '')
    .replace(/^(mcp-server-|server-|mcp-)/i, '')
    .replace(/(-mcp-server|-mcp|-server)$/i, '');
  return cleanName(stripped.toLowerCase()) || cleanName(command.toLowerCase());
}

/** Split a command line the way a shell would, keeping quoted parts whole. */
export function splitCommand(line: string): string[] {
  const out: string[] = [];
  let word = '';
  let quote: string | null = null;
  let started = false;
  for (let i = 0; i < line.length; i += 1) {
    const ch = line[i];
    if (quote) {
      if (ch === quote) quote = null;
      else if (ch === '\\' && quote === '"' && (line[i + 1] === '"' || line[i + 1] === '\\')) { word += line[i + 1]; i += 1; }
      else word += ch;
    } else if (ch === '"' || ch === "'") {
      quote = ch;
      started = true;
    } else if (/\s/.test(ch)) {
      if (started || word) out.push(word);
      word = '';
      started = false;
    } else {
      word += ch;
    }
  }
  if (started || word) out.push(word);
  return out;
}

function record(value: unknown): Record<string, string> | undefined {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return undefined;
  const entries = Object.entries(value as Record<string, unknown>).map(([k, v]) => [k, String(v ?? '')] as const);
  return entries.length ? Object.fromEntries(entries) : undefined;
}

function fromEntry(name: string, entry: Record<string, unknown>, count: number): PastedServer | null {
  const url = typeof entry.url === 'string' ? entry.url : typeof entry.serverUrl === 'string' ? entry.serverUrl : '';
  if (url) {
    const type = String(entry.type ?? entry.transport ?? '').toLowerCase();
    return {
      kind: 'web', source: 'config', name: cleanName(name) || nameFromUrl(url), url,
      transport: type === 'sse' ? 'sse' : type.includes('http') ? 'http' : undefined,
      headers: record(entry.headers), count,
    };
  }
  if (typeof entry.command === 'string' && entry.command.trim()) {
    const args = Array.isArray(entry.args) ? entry.args.map(String) : [];
    return {
      kind: 'local', source: 'config', name: cleanName(name) || nameFromCommand(entry.command, args),
      command: entry.command.trim(), args, env: record(entry.env),
      cwd: typeof entry.cwd === 'string' ? entry.cwd : undefined, count,
    };
  }
  return null;
}

function fromJson(text: string): PastedServer | null {
  let data: unknown;
  try {
    data = JSON.parse(text);
  } catch {
    try {
      // A fragment copied out of a bigger file: "name": { … }
      data = JSON.parse(`{${text.replace(/,\s*$/, '')}}`);
    } catch {
      return null;
    }
  }
  if (!data || typeof data !== 'object' || Array.isArray(data)) return null;
  const top = data as Record<string, unknown>;
  const direct = fromEntry('', top, 1);
  if (direct) return direct;
  const holder = [top.mcpServers, top.servers, top.mcp_servers, top]
    .find((v) => v && typeof v === 'object' && !Array.isArray(v)) as Record<string, unknown> | undefined;
  if (!holder) return null;
  const servers = Object.entries(holder).filter(([, v]) => v && typeof v === 'object' && !Array.isArray(v));
  for (const [name, entry] of servers) {
    const found = fromEntry(name, entry as Record<string, unknown>, servers.length);
    if (found) return found;
  }
  return null;
}

/** What the pasted text describes, or null when it's not a server we can read. */
export function parsePastedServer(raw: string): PastedServer | null {
  const text = raw.trim();
  if (!text) return null;
  if (/^[{"[]/.test(text)) {
    const parsed = fromJson(text);
    if (parsed || text.startsWith('{')) return parsed;
  }
  if (/^https?:\/\/\S+$/i.test(text)) {
    return { kind: 'web', source: 'address', name: nameFromUrl(text), url: text, transport: /\/sse\/?$/i.test(new URL(text).pathname) ? 'sse' : undefined };
  }
  if (text.includes('\n')) return null;
  const words = splitCommand(text);
  const env: Record<string, string> = {};
  while (words.length && /^[A-Za-z_][A-Za-z0-9_]*=/.test(words[0])) {
    const [key, ...rest] = words.shift()!.split('=');
    env[key] = rest.join('=');
  }
  if (!words.length) return null;
  const [command, ...args] = words;
  return {
    kind: 'local', source: 'command', name: nameFromCommand(command, args), command, args,
    env: Object.keys(env).length ? env : undefined,
  };
}
