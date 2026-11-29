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

  it('gives up on text it cannot read', () => {
    expect(parsePastedServer('')).toBeNull();
    expect(parsePastedServer('{ not json')).toBeNull();
    expect(parsePastedServer('{"hello": 1}')).toBeNull();
    expect(parsePastedServer('two\nlines')).toBeNull();
  });
});
