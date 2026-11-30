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
  description?: string;
  /** Seconds to wait for it to connect, and for one tool call. */
  timeout?: number;
  toolTimeout?: number;
  restart?: boolean;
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

// Programs that run another package or script: the name comes from that
// package, not from "npx".
const LAUNCHERS = new Set(['npx', 'bunx', 'uvx', 'pipx', 'pnpm', 'yarn', 'bun', 'uv', 'deno', 'node', 'python', 'python3', 'py']);
const SUBCOMMANDS = new Set(['dlx', 'run', 'x', 'exec', 'tool']);
// Flags that stand alone.
const SWITCHES = new Set(['-y', '--yes', '-q', '--quiet', '-s', '--silent', '-u', '-i', '-t', '-it', '--rm', '-A', '-B', '-E', '-I']);
// Launcher flags known to take the next word as their value.
const VALUE_FLAGS = new Set(['-p', '--package', '--from', '--with', '--python', '--directory', '--project', '--cwd', '--prefix', '-C', '--registry', '-r', '--require', '--import', '--loader']);

const baseName = (path: string) => path.replace(/\\/g, '/').split('/').pop() ?? path;

/** What a launcher is asked to run, or null when that can't be told for sure.
 *
 *  Every word after the package or script belongs to the server and may be a
 *  token, so a wrong guess could put a secret in a name everyone sees. After
 *  "--" (end of the launcher's own flags) the next word is what runs. A flag
 *  we don't know may or may not take the next word as its value: then the
 *  next word could be the script or a value, and we don't guess. */
function launched(args: string[]): string | null {
  for (let i = 0; i < args.length; i += 1) {
    const word = args[i];
    const before = args[i - 1] ?? '';
    if (before === '-m') return word; // python -m package
    if (word === '--') {
      const next = args[i + 1];
      return next && !next.startsWith('-') ? next : null;
    }
    if (word.startsWith('-') || word.includes('=') || SUBCOMMANDS.has(word)) continue;
    if (before.startsWith('-') && !before.includes('=') && !SWITCHES.has(before)) {
      if (VALUE_FLAGS.has(before)) continue;
      return null;
    }
    return word;
  }
  return null;
}

/** A name for a pasted command. Only the program, or the package a known
 *  launcher runs, is used: other arguments may hold a token, and a shared
 *  server's name is shown to everyone. */
export function nameFromCommand(command: string, args: string[]): string {
  const program = baseName(command).replace(/\.(exe|cmd|bat)$/i, '');
  const pick = LAUNCHERS.has(program.toLowerCase()) ? launched(args) ?? program : program;
  const stripped = baseName(pick)
    .replace(/@[\w.^~-]+$/, '') // a version: pkg@1.2.3
    .replace(/\.(py|js|mjs|ts|exe)$/i, '')
    .replace(/^(mcp-server-|server-|mcp-)/i, '')
    .replace(/(-mcp-server|-mcp|-server)$/i, '');
  return cleanName(stripped.toLowerCase()) || cleanName(program.toLowerCase());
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

const positive = (value: unknown): number | undefined =>
  typeof value === 'number' && Number.isFinite(value) && value > 0 ? value : undefined;

/** The settings Cognitrix's own config carries next to the address or command. */
function extras(entry: Record<string, unknown>): Partial<PastedServer> {
  const out: Partial<PastedServer> = {};
  if (typeof entry.description === 'string' && entry.description.trim()) out.description = entry.description.trim();
  const timeout = positive(entry.timeout);
  if (timeout) out.timeout = timeout;
  const toolTimeout = positive(entry.tool_timeout ?? entry.toolTimeout);
  if (toolTimeout) out.toolTimeout = toolTimeout;
  if (typeof entry.restart === 'boolean') out.restart = entry.restart;
  return out;
}

function fromEntry(name: string, entry: Record<string, unknown>, count: number): PastedServer | null {
  const url = typeof entry.url === 'string' ? entry.url : typeof entry.serverUrl === 'string' ? entry.serverUrl : '';
  if (url) {
    const type = String(entry.type ?? entry.transport ?? '').toLowerCase();
    return {
      kind: 'web', source: 'config', name: cleanName(name) || nameFromUrl(url), url,
      transport: type === 'sse' ? 'sse' : type.includes('http') ? 'http' : undefined,
      headers: record(entry.headers), ...extras(entry), count,
    };
  }
  if (typeof entry.command === 'string' && entry.command.trim()) {
    const args = Array.isArray(entry.args) ? entry.args.map(String) : [];
    return {
      kind: 'local', source: 'config', name: cleanName(name) || nameFromCommand(entry.command, args),
      command: entry.command.trim(), args, env: record(entry.env),
      cwd: typeof entry.cwd === 'string' ? entry.cwd : typeof entry.working_directory === 'string' ? entry.working_directory : undefined, ...extras(entry), count,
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
  const isEntry = (v: unknown) => Boolean(v) && typeof v === 'object' && !Array.isArray(v);
  // Cognitrix's own mcp.json keeps a list: {"servers": [{"name": …}, …]}.
  const list = [top.servers, top.mcpServers, top.mcp_servers].find((v) => Array.isArray(v)) as unknown[] | undefined;
  const holder = [top.mcpServers, top.servers, top.mcp_servers, top].find(isEntry) as Record<string, unknown> | undefined;
  if (!list && !holder) return null;
  const servers: [string, unknown][] = list
    ? list.filter(isEntry).map((v) => [String((v as Record<string, unknown>).name ?? ''), v])
    : Object.entries(holder!).filter(([, v]) => isEntry(v));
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
    let path: string;
    try {
      path = new URL(text).pathname; // throws on a bad port and the like
    } catch {
      return null;
    }
    return { kind: 'web', source: 'address', name: nameFromUrl(text), url: text, transport: /\/sse\/?$/i.test(path) ? 'sse' : undefined };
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
