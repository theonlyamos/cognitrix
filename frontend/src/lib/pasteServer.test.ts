import { describe, expect, it } from 'vitest';
import { nameFromUrl, parsePastedServer, splitCommand } from '@/lib/pasteServer';

describe('parsePastedServer', () => {
  it('reads a web address and names it after the host', () => {
    expect(parsePastedServer(' https://mcp.tracker.dev/mcp ')).toEqual({
      kind: 'web', source: 'address', name: 'tracker', url: 'https://mcp.tracker.dev/mcp', transport: undefined,
    });
    expect(parsePastedServer('https://old.example.com/sse')?.transport).toBe('sse');
    expect(nameFromUrl('https://api.githubcopilot.com/mcp')).toBe('githubcopilot');
  });

  it('reads a command line with arguments, quotes and leading variables', () => {
    expect(parsePastedServer('npx -y @modelcontextprotocol/server-postgres --read-only')).toEqual({
      kind: 'local', source: 'command', name: 'postgres', command: 'npx',
      args: ['-y', '@modelcontextprotocol/server-postgres', '--read-only'], env: undefined,
    });
    const withEnv = parsePastedServer('API_KEY=abc uvx mcp-server-git --repository "C:/My Repos/app"');
    expect(withEnv).toMatchObject({ command: 'uvx', name: 'git', env: { API_KEY: 'abc' }, args: ['mcp-server-git', '--repository', 'C:/My Repos/app'] });
    expect(splitCommand(`a "b c" 'd e' ""`)).toEqual(['a', 'b c', 'd e', '']);
  });

  it('reads the JSON config other apps use', () => {
    const config = JSON.stringify({
      mcpServers: {
        memory: { command: 'npx', args: ['-y', '@modelcontextprotocol/server-memory'], env: { MEMORY_FILE: '/tmp/m.json' }, cwd: '/work' },
        other: { url: 'https://x.example.com/mcp' },
      },
    });
    expect(parsePastedServer(config)).toEqual({
      kind: 'local', source: 'config', name: 'memory', command: 'npx', args: ['-y', '@modelcontextprotocol/server-memory'],
      env: { MEMORY_FILE: '/tmp/m.json' }, cwd: '/work', count: 2,
    });
    expect(parsePastedServer('{"type":"sse","url":"https://x.example.com/events","headers":{"Authorization":"Bearer t"}}')).toEqual({
      kind: 'web', source: 'config', name: 'example', url: 'https://x.example.com/events', transport: 'sse',
      headers: { Authorization: 'Bearer t' }, count: 1,
    });
    // A fragment copied out of a bigger file.
    expect(parsePastedServer('"notes": { "command": "python", "args": ["notes.py"] },')).toMatchObject({ name: 'notes', command: 'python' });
  });

  it('never names a server after an argument that could be a token', () => {
    expect(parsePastedServer('/opt/tools/tracker-mcp --api-key sk-live-123456')?.name).toBe('tracker');
    expect(parsePastedServer('my-server --token mcp-secret-value')?.name).toBe('my');
    // A flag we don't know may or may not take a value: no guessing which word is the package.
    expect(parsePastedServer('npx --registry-token mcp-secret -y @acme/server-billing')?.name).toBe('npx');
    expect(parsePastedServer('node --inspect server.js sk-live-123456')?.name).toBe('node');
    expect(parsePastedServer('uvx --from acme-tools mcp-server-billing --key abc')?.name).toBe('billing');
    // "--" ends the launcher's flags: what follows is the script, and what follows that is its own.
    expect(parsePastedServer('node -- server.js sk-live-123456')?.name).toBe('server');
    expect(parsePastedServer('npx -y -- @acme/server-billing sk-live-123456')?.name).toBe('billing');
    expect(parsePastedServer('python -- --token sk-live-123456')?.name).toBe('python');
    expect(parsePastedServer('python -m notes_mcp --key abc')?.name).toBe('notes_mcp');
    expect(parsePastedServer('python scripts/notes.py')?.name).toBe('notes');
    expect(parsePastedServer('docker run -i --rm -e TOKEN=abc acme/mcp')?.name).toBe('docker');
  });

  it('reads the list Cognitrix writes and survives a broken address', () => {
    const own = JSON.stringify({ servers: [{ name: 'files', transport: 'stdio', command: 'npx', args: ['-y', 'server-files'], working_directory: '/work' }, { name: 'web', url: 'https://x.example.com/mcp' }] });
    expect(parsePastedServer(own)).toMatchObject({ kind: 'local', name: 'files', command: 'npx', cwd: '/work', count: 2 });
    expect(parsePastedServer('https://mcp.example.com:99999/mcp')).toBeNull();
  });

  it('keeps the time limits and "start again" from a Cognitrix config', () => {
    const own = JSON.stringify({ servers: [{ name: 'files', transport: 'stdio', command: 'npx', args: ['server-files'], description: 'Team files', timeout: 75, tool_timeout: 15, restart: false }] });
    expect(parsePastedServer(own)).toMatchObject({ name: 'files', description: 'Team files', timeout: 75, toolTimeout: 15, restart: false });
    expect(parsePastedServer('{"url":"https://x.example.com/mcp","timeout":60,"tool_timeout":null}')).toMatchObject({ timeout: 60 });
    expect(parsePastedServer('{"url":"https://x.example.com/mcp","timeout":"soon"}')).not.toHaveProperty('timeout');
  });

  it('gives up on text it cannot read', () => {
    expect(parsePastedServer('')).toBeNull();
    expect(parsePastedServer('{ not json')).toBeNull();
    expect(parsePastedServer('{"hello": 1}')).toBeNull();
    expect(parsePastedServer('two\nlines')).toBeNull();
  });
});
