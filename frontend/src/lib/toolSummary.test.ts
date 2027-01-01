import { afterEach, describe, expect, it } from 'vitest';
import { loadLanguage, setLanguage } from '@/lib/i18n';
import {
  extractStepsFromTool,
  formatToolSubtitle,
  isChecklistToolName,
} from '@/lib/toolSummary';

afterEach(() => setLanguage(''));

describe('formatToolSubtitle', () => {
  it('handles empty, malformed, and truncated params safely', () => {
    expect(formatToolSubtitle('read_file')).toEqual({});
    expect(formatToolSubtitle('read_file', '')).toEqual({});
    expect(formatToolSubtitle('read_file', 'not-json{{{')).toEqual({});
    expect(
      formatToolSubtitle(
        'run_command',
        '{"CommandLine": "npm test -- --watch=false", "toolSummary": "Run unit tests"',
      ),
    ).toEqual({ subtitle: 'Run unit tests' });
    expect(
      formatToolSubtitle('read_file', '{"Path": "/repo/src/App.tsx", "StartLine": 10, "EndLine": 80'),
    ).toEqual({ subtitle: 'src/App.tsx L10-80' });
  });

  it('formats shell tools with summary preference, truncation, and result badges', () => {
    expect(
      formatToolSubtitle(
        'Run command',
        JSON.stringify({ CommandLine: 'pytest -q', toolSummary: 'Run backend suite' }),
        '42 passed in 1.2s',
        'done',
      ),
    ).toEqual({
      subtitle: 'Run backend suite',
      badge: '42 passed',
      badgeTone: 'ok',
    });

    const longCmd = `python3 -m pytest ${'very_long_module_name_'.repeat(5)}test.py`;
    const res = formatToolSubtitle(
      'bash',
      JSON.stringify({ command: longCmd }),
      '2 failed, 10 passed',
      'error',
    );
    expect(res.subtitle?.length).toBeLessThanOrEqual(72);
    expect(res.subtitle?.endsWith('…')).toBe(true);
    expect(res.badge).toBe('2 failed');
    expect(res.badgeTone).toBe('err');

    expect(
      formatToolSubtitle('exec_command', JSON.stringify({ cmd: 'echo ok' }), 'Command exited with code 0.'),
    ).toEqual({ subtitle: 'echo ok', badge: 'exit 0', badgeTone: 'ok' });

    expect(
      formatToolSubtitle('shell', JSON.stringify({ cmd: 'false' }), 'Command exited with code 1.'),
    ).toEqual({ subtitle: 'false', badge: 'exit 1', badgeTone: 'err' });
  });

  it('formats file tools with parent/basename, line ranges, and diff badges', () => {
    expect(
      formatToolSubtitle(
        'Read file',
        JSON.stringify({ Path: '/home/user/project/frontend/src/App.tsx', StartLine: 10, EndLine: 80 }),
      ),
    ).toEqual({ subtitle: 'src/App.tsx L10-80' });

    expect(
      formatToolSubtitle(
        'edit_file',
        JSON.stringify({
          Path: 'frontend/src/lib/utils.ts',
          Target: 'const a = 1;\nconst b = 2;',
          Replacement: 'const a = 1;\nconst b = 3;\nconst c = 4;',
        }),
      ),
    ).toEqual({
      subtitle: 'lib/utils.ts',
      badge: '+2 -1',
      badgeTone: 'neutral',
    });

    expect(
      formatToolSubtitle(
        'move_file',
        JSON.stringify({ source: 'src/old/a.ts', destination: 'src/new/b.ts' }),
      ),
    ).toEqual({ subtitle: 'old/a.ts → new/b.ts' });

    expect(
      formatToolSubtitle('read_files', JSON.stringify({ path: 'frontend/src/App.tsx', start_line: 5 })),
    ).toEqual({ subtitle: 'src/App.tsx L5' });

    expect(
      formatToolSubtitle('edit_files', JSON.stringify({ path: 'frontend/src/App.tsx', old_text: 'a', new_text: 'b\nc' })),
    ).toEqual({ subtitle: 'src/App.tsx', badge: '+2 -1', badgeTone: 'neutral' });
  });

  it('formats search and list tools with pattern, path, and count badges', () => {
    expect(
      formatToolSubtitle(
        'grep',
        JSON.stringify({ pattern: 'useRunClock', path: 'frontend/src/components' }),
        'Found 5 matches across 2 files',
      ),
    ).toEqual({
      subtitle: '"useRunClock" in src/components',
      badge: '5 matches',
      badgeTone: 'neutral',
    });

    expect(
      formatToolSubtitle('List folder', JSON.stringify({ path: 'frontend/src/lib' }), '12 items'),
    ).toEqual({
      subtitle: 'src/lib',
      badge: '12 items',
      badgeTone: 'neutral',
    });
  });

  it('formats web tools with hostname/path or query', () => {
    expect(
      formatToolSubtitle('webfetch', JSON.stringify({ url: 'https://docs.example.com/guide/intro/' })),
    ).toEqual({ subtitle: 'docs.example.com/guide/intro' });

    expect(
      formatToolSubtitle('Web search', JSON.stringify({ query: 'vitest react testing library' })),
    ).toEqual({ subtitle: '"vitest react testing library"' });
  });

  it('formats desktop/window tools with window title and action detail', () => {
    expect(
      formatToolSubtitle(
        'click_in_window',
        JSON.stringify({ window_id: 3, x: 412, y: 280 }),
        "Window 3 'Chrome', size 1280x720",
      ),
    ).toEqual({ subtitle: 'Chrome · (412, 280)' });

    expect(
      formatToolSubtitle('type_in_window', JSON.stringify({ window_id: 3, text: 'Sign in' })),
    ).toEqual({ subtitle: 'Window 3 · "Sign in"' });

    expect(
      formatToolSubtitle('wait_in_window', JSON.stringify({ window_id: 3, seconds: 1.5 })),
    ).toEqual({ subtitle: 'Window 3 · 1.5s' });

    expect(
      formatToolSubtitle(
        'click_element',
        JSON.stringify({ window_id: 3, control_id: 12 }),
        "Window 3 'Chrome', clicked",
      ),
    ).toEqual({ subtitle: 'Chrome · control #12' });
  });

  it('formats delegation and checklist tools', () => {
    expect(
      formatToolSubtitle(
        'start sub-agent',
        JSON.stringify({ role: 'Codebase Researcher', title: 'Inspect RunHeader tokens' }),
      ),
    ).toEqual({ subtitle: 'Codebase Researcher · Inspect RunHeader tokens' });

    expect(
      formatToolSubtitle(
        'update_steps',
        JSON.stringify({
          steps: [
            { title: 'Read files', status: 'done' },
            { title: 'Write libs', status: 'done' },
            { title: 'Add tests', status: 'done' },
            { title: 'Verify build', status: 'in_progress' },
            { title: 'Report', status: 'pending' },
          ],
        }),
      ),
    ).toEqual({ subtitle: '3/5 done · Verify build' });
  });

  it('uses safe generic fallback and never leaks raw JSON or base64', () => {
    expect(
      formatToolSubtitle(
        'custom_tool',
        JSON.stringify({
          id: 'abc-123',
          screenshot: 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUg==',
          blob: '{"nested":true}',
          label: 'Syncing workspace\n  metadata',
        }),
      ),
    ).toEqual({ subtitle: 'Syncing workspace metadata' });

    expect(
      formatToolSubtitle(
        'custom_tool',
        JSON.stringify({
          image: 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==',
        }),
      ),
    ).toEqual({});
  });
});

describe('isChecklistToolName & extractStepsFromTool', () => {
  it('recognizes all checklist tool names', () => {
    expect(isChecklistToolName('update_steps')).toBe(true);
    expect(isChecklistToolName('todowrite')).toBe(true);
    expect(isChecklistToolName('todo_list')).toBe(true);
    expect(isChecklistToolName('todo-list')).toBe(true);
    expect(isChecklistToolName('update_plan')).toBe(true);
    expect(isChecklistToolName('update to-do list')).toBe(true);
    expect(isChecklistToolName('cognitrix__update_steps')).toBe(true);
    expect(isChecklistToolName('read_file')).toBe(false);
  });

  it('supports task/activeForm title keys, JSON-stringified arrays, and extended status aliases', () => {
    expect(
      extractStepsFromTool(
        'todo-list',
        JSON.stringify({
          steps: JSON.stringify([
            { task: 'Lint code', status: 'success' },
            { task: 'Run build', status: 'succeeded' },
            { activeForm: 'Checking types', status: 'started' },
            { task: 'Optional check', status: 'skip' },
            { task: 'Smoke test', status: 'fail' },
            { task: 'Deploy', status: 'errored' },
          ]),
        }),
      ),
    ).toEqual([
      { title: 'Lint code', status: 'done' },
      { title: 'Run build', status: 'done' },
      { title: 'Checking types', status: 'in_progress' },
      { title: 'Optional check', status: 'skipped' },
      { title: 'Smoke test', status: 'failed' },
      { title: 'Deploy', status: 'failed' },
    ]);

    expect(
      extractStepsFromTool('todo_list', JSON.stringify([{ task: 'Top-level array', status: 'done' }])),
    ).toEqual([{ title: 'Top-level array', status: 'done' }]);
  });

  it('localizes shell and checklist badges/subtitles in non-English locales', async () => {
    await loadLanguage('fr');
    setLanguage('fr');
    expect(
      formatToolSubtitle('run_command', JSON.stringify({ command: 'pytest' }), '3 passed'),
    ).toEqual({ subtitle: 'pytest', badge: '3 réussis', badgeTone: 'ok' });
    expect(
      formatToolSubtitle('update_steps', JSON.stringify({ steps: [{ title: 'Test', status: 'done' }] })),
    ).toEqual({ subtitle: '1/1 terminées' });
  });

  it('normalizes steps, todos, items, and plan arrays', () => {
    expect(
      extractStepsFromTool(
        'todowrite',
        JSON.stringify({
          todos: [
            { content: 'Setup', status: 'completed' },
            { content: 'Implement', status: 'active' },
            { content: 'Blocked', status: 'blocked' },
            { content: 'Optional', status: 'cancelled' },
            { content: 'Later', status: 'todo' },
          ],
        }),
      ),
    ).toEqual([
      { title: 'Setup', status: 'done' },
      { title: 'Implement', status: 'in_progress' },
      { title: 'Blocked', status: 'failed' },
      { title: 'Optional', status: 'skipped' },
      { title: 'Later', status: 'pending' },
    ]);

    expect(
      extractStepsFromTool(
        'update_plan',
        JSON.stringify({
          plan: [{ label: 'Step A', done: true }, 'Step B'],
        }),
      ),
    ).toEqual([
      { title: 'Step A', status: 'done' },
      { title: 'Step B', status: 'pending' },
    ]);

    expect(extractStepsFromTool('read_file', JSON.stringify({ steps: [{ title: 'x' }] }))).toBeNull();
    expect(extractStepsFromTool('update_steps', 'bad json')).toBeNull();
  });
});
