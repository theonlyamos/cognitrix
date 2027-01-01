import { describe, expect, it } from 'vitest';
import type { ToolUse } from '@/context/SessionContext';
import { classifyTool, groupToolUses } from '@/lib/toolGroups';

const tool = (name: string, overrides: Partial<ToolUse> = {}): ToolUse => ({
  name,
  status: 'done',
  ...overrides,
});

describe('classifyTool', () => {
  it('classifies tools across all categories', () => {
    expect(classifyTool('read_file')).toBe('explore');
    expect(classifyTool('grep')).toBe('explore');
    expect(classifyTool('List folder')).toBe('explore');
    expect(classifyTool('edit_file')).toBe('edit');
    expect(classifyTool('Write file')).toBe('edit');
    expect(classifyTool('run_command')).toBe('command');
    expect(classifyTool('bash')).toBe('command');
    expect(classifyTool('click_in_window')).toBe('ui');
    expect(classifyTool('look_at_window')).toBe('ui');
    expect(classifyTool('webfetch')).toBe('web');
    expect(classifyTool('search_web')).toBe('web');
    expect(classifyTool('start sub-agent')).toBe('delegate');
    expect(classifyTool('call_agent')).toBe('delegate');
    expect(classifyTool('update_steps')).toBe('checklist');
    expect(classifyTool('update to-do list')).toBe('checklist');
    expect(classifyTool('show_card')).toBe('other');
  });
});

describe('groupToolUses', () => {
  it('groups 3+ consecutive completed explore tools with mixed read/search label', () => {
    const tools: ToolUse[] = [
      tool('read_file', { params: '{"Path":"src/a.ts"}' }),
      tool('read_file', { params: '{"Path":"src/b.ts"}' }),
      tool('grep', { params: '{"pattern":"foo"}' }),
      tool('read_file', { params: '{"Path":"src/c.ts"}' }),
      tool('glob', { params: '{"pattern":"*.ts"}' }),
      tool('read_file', { params: '{"Path":"src/d.ts"}' }),
    ];

    const grouped = groupToolUses(tools);
    expect(grouped).toHaveLength(1);
    expect(grouped[0]).toMatchObject({
      kind: 'group',
      category: 'explore',
      label: 'Explored 4 files, 2 searches',
      hasError: false,
    });
    if (grouped[0].kind === 'group') {
      expect(grouped[0].tools.map((t) => t.index)).toEqual([0, 1, 2, 3, 4, 5]);
    }
  });

  it('produces category-specific labels for edit, command, ui, and web groups', () => {
    const edits = groupToolUses([
      tool('edit_file', { params: '{"Path":"src/a.ts"}' }),
      tool('write_file', { params: '{"Path":"src/b.ts"}' }),
      tool('edit_file', { params: '{"Path":"src/c.ts"}' }),
    ]);
    expect(edits[0]).toMatchObject({ kind: 'group', label: 'Edited 3 files' });

    const cmds = groupToolUses([
      tool('run_command', { params: '{"command":"ls"}' }),
      tool('bash', { params: '{"command":"pwd"}' }),
      tool('exec_command', { params: '{"command":"whoami"}' }),
      tool('shell', { params: '{"command":"date"}' }),
    ]);
    expect(cmds[0]).toMatchObject({ kind: 'group', label: 'Ran 4 commands' });

    const ui = groupToolUses([
      tool('look_at_window', { params: '{"window_id":3}', result: "Window 3 'Chrome', 1280x720" }),
      tool('click_in_window', { params: '{"window_id":3,"x":10,"y":20}' }),
      tool('type_in_window', { params: '{"window_id":3,"text":"hi"}' }),
      tool('wait_in_window', { params: '{"window_id":3,"seconds":1}' }),
      tool('click_element', { params: '{"window_id":3,"control_id":4}' }),
    ]);
    expect(ui[0]).toMatchObject({ kind: 'group', label: 'Interacted with Chrome · 5 actions' });

    const web = groupToolUses([
      tool('webfetch', { params: '{"url":"https://a.com"}' }),
      tool('webfetch', { params: '{"url":"https://b.com"}' }),
      tool('search_web', { params: '{"query":"react"}' }),
    ]);
    expect(web[0]).toMatchObject({ kind: 'group', label: 'Checked 3 web pages' });
  });

  it('never absorbs running, interactive, other, or delegate tools', () => {
    const tools: ToolUse[] = [
      tool('read_file'),
      tool('read_file'),
      tool('read_file', { status: 'running' }),
      tool('read_file'),
      tool('read_file'),
      tool('read_file'),
      tool('call_agent'),
      tool('call_agent'),
      tool('call_agent'),
      tool('show_card'),
      tool('show_card'),
      tool('show_card'),
      tool('edit_file'),
      tool('edit_file', { id: 'interactive-1' }),
      tool('edit_file'),
    ];

    const grouped = groupToolUses(tools, {
      isInteractive: (t) => t.id === 'interactive-1',
    });

    // Indices 0,1 (<3) -> 2 singles; index 2 (running) -> single;
    // indices 3,4,5 -> 1 group; 3 call_agent -> 3 singles; 3 show_card -> 3 singles;
    // edit_file (12), interactive edit_file (13), edit_file (14) -> 3 singles
    expect(grouped.map((g) => g.kind)).toEqual([
      'single',
      'single',
      'single',
      'group',
      'single',
      'single',
      'single',
      'single',
      'single',
      'single',
      'single',
      'single',
      'single',
    ]);
  });

  it('drops completed checklist tools when hideChecklist is true and sets hasError on failures', () => {
    const tools: ToolUse[] = [
      tool('run_command'),
      tool('update_steps', { status: 'done' }),
      tool('run_command', { status: 'error' }),
      tool('run_command'),
    ];

    const withoutHide = groupToolUses(tools);
    expect(withoutHide.map((g) => g.kind)).toEqual(['single', 'single', 'single', 'single']);

    const withHide = groupToolUses(tools, { hideChecklist: true });
    expect(withHide).toHaveLength(1);
    expect(withHide[0]).toMatchObject({
      kind: 'group',
      category: 'command',
      label: 'Ran 3 commands',
      hasError: true,
    });
    if (withHide[0].kind === 'group') {
      expect(withHide[0].tools.map((t) => t.index)).toEqual([0, 2, 3]);
    }
  });
});
