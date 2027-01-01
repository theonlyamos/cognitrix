import type { ToolUse } from '@/context/SessionContext';
import { tr, trn } from '@/lib/i18n';
import {
  extractWindowLabel,
  formatToolSubtitle,
  isChecklistToolName,
  normalizeToolName,
  shortFilePath,
} from '@/lib/toolSummary';

export type ToolCategory =
  | 'explore'
  | 'edit'
  | 'command'
  | 'ui'
  | 'web'
  | 'delegate'
  | 'checklist'
  | 'other';

export type ToolRenderItem =
  | { kind: 'single'; tool: ToolUse; index: number }
  | {
      kind: 'group';
      id: string;
      category: ToolCategory;
      label: string;
      detail?: string;
      tools: { tool: ToolUse; index: number }[];
      hasError: boolean;
    };

const EXPLORE_READ_TOOLS = new Set([
  'read_file',
  'read_files',
  'read',
  'view_file',
  'open_file',
  'read_resource',
  'read_artifact',
  'get_project',
  'get_task',
]);

const EXPLORE_SEARCH_TOOLS = new Set([
  'grep',
  'grep_search',
  'glob',
  'list_dir',
  'list_folder',
  'search_files',
  'find_files',
  'find_by_name',
  'search',
  'list_resources',
  'search_knowledge',
  'list_projects',
  'list_tasks',
  'list_artifacts',
]);

const EDIT_TOOLS = new Set([
  'edit_file',
  'edit_files',
  'edit',
  'write_file',
  'write',
  'delete_file',
  'delete_path',
  'move_file',
  'rename_file',
  'copy_file',
  'replace_file_content',
  'multi_replace_file_content',
  'write_to_file',
  'create_file',
  'update_file',
]);

const COMMAND_TOOLS = new Set([
  'run_command',
  'bash',
  'shell',
  'exec_command',
  'execute_command',
  'run_shell',
  'command',
  'execute',
  'run_tests',
  'run_code',
  'run_on_device',
  'run_on_tailnet_device',
]);

const UI_TOOLS = new Set([
  'look_at_window',
  'click_in_window',
  'click_element',
  'type_in_window',
  'set_text',
  'wait_in_window',
  'scroll_window',
  'open_app',
  'do_in_window',
  'drag_in_window',
  'move_mouse_in_window',
  'mouse_button_in_window',
  'mouse_click',
  'mouse_double_click',
  'mouse_right_click',
  'mouse_middle_click',
  'mouse_move',
  'mouse_drag',
  'mouse_scroll',
  'press_key_in_window',
  'key_hold_in_window',
  'key_press',
  'hot_key',
  'text_input',
  'take_screenshot',
  'list_windows',
  'list_monitors',
]);

const WEB_TOOLS = new Set([
  'webfetch',
  'web_fetch',
  'fetch_page',
  'fetch_url',
  'search_web',
  'web_search',
  'tavily_search',
  'internet_search',
  'web_scraper',
  'http_request',
  'open_website',
  'run_page_script',
]);

const DELEGATE_TOOLS = new Set([
  'delegate',
  'spawn_workers',
  'call_agent',
  'sub_agent',
  'start_sub_agent',
  'task',
  'invoke_subagent',
  'assign_task',
  'swarm_team',
  'swarm',
  'coding_agent',
]);

const GROUPABLE_CATEGORIES = new Set<ToolCategory>([
  'explore',
  'edit',
  'command',
  'ui',
  'web',
]);

export function classifyTool(name: string): ToolCategory {
  if (isChecklistToolName(name)) return 'checklist';
  const tool = normalizeToolName(name);
  if (EXPLORE_READ_TOOLS.has(tool) || EXPLORE_SEARCH_TOOLS.has(tool)) return 'explore';
  if (EDIT_TOOLS.has(tool)) return 'edit';
  if (COMMAND_TOOLS.has(tool)) return 'command';
  if (UI_TOOLS.has(tool)) return 'ui';
  if (WEB_TOOLS.has(tool)) return 'web';
  if (DELEGATE_TOOLS.has(tool)) return 'delegate';
  return 'other';
}

function tryParseJson(raw?: string): Record<string, unknown> {
  if (!raw) return {};
  try {
    const parsed: unknown = JSON.parse(raw);
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : {};
  } catch {
    return {};
  }
}

function buildGroupLabel(
  category: ToolCategory,
  members: { tool: ToolUse; index: number }[],
): { label: string; detail?: string } {
  const count = members.length;

  if (category === 'explore') {
    let reads = 0;
    let searches = 0;
    for (const { tool } of members) {
      const norm = normalizeToolName(tool.name);
      if (EXPLORE_READ_TOOLS.has(norm)) reads += 1;
      else searches += 1;
    }
    const parts: string[] = [];
    if (reads > 0) parts.push(trn(reads, 'ui.toolGroups.file_one', 'ui.toolGroups.file_other'));
    if (searches > 0) parts.push(trn(searches, 'ui.toolGroups.search_one', 'ui.toolGroups.search_other'));
    const label = tr('ui.toolGroups.explored', { parts: parts.join(', ') });
    const subtitles = collectDetails(members);
    return { label, ...(subtitles ? { detail: subtitles } : {}) };
  }

  if (category === 'edit') {
    const uniqueFiles = new Set<string>();
    for (const { tool } of members) {
      const p = tryParseJson(tool.params);
      const rawPath = p.Path ?? p.path ?? p.file_path ?? p.filePath ?? p.TargetFile ?? p.target_file ?? p.filename;
      if (typeof rawPath === 'string' && rawPath.trim()) {
        uniqueFiles.add(shortFilePath(rawPath));
      }
    }
    const fileCount = uniqueFiles.size > 0 ? uniqueFiles.size : count;
    const label = tr('ui.toolGroups.edited', {
      files: trn(fileCount, 'ui.toolGroups.file_one', 'ui.toolGroups.file_other'),
    });
    const detail = uniqueFiles.size > 0
      ? [...uniqueFiles].slice(0, 4).join(', ') + (uniqueFiles.size > 4 ? ` ${tr('ui.toolGroups.more', { count: uniqueFiles.size - 4 })}` : '')
      : collectDetails(members);
    return { label, ...(detail ? { detail } : {}) };
  }

  if (category === 'command') {
    const label = tr('ui.toolGroups.ran', {
      commands: trn(count, 'ui.toolGroups.command_one', 'ui.toolGroups.command_other'),
    });
    const detail = collectDetails(members);
    return { label, ...(detail ? { detail } : {}) };
  }

  if (category === 'ui') {
    let windowTitle: string | undefined;
    for (const { tool } of members) {
      const found = extractWindowLabel(tryParseJson(tool.params), tool.result);
      if (found && !/^(?:Window|Ventana|Fenêtre)\s+\d+$/i.test(found)) {
        windowTitle = found;
        break;
      }
      if (found && !windowTitle) windowTitle = found;
    }
    const actionsText = trn(count, 'ui.toolGroups.action_one', 'ui.toolGroups.action_other');
    const label = windowTitle
      ? tr('ui.toolGroups.interactedWithWindow', { window: windowTitle, actions: actionsText })
      : tr('ui.toolGroups.interactedWithDesktop', { actions: actionsText });
    const detail = collectDetails(members);
    return { label, ...(detail ? { detail } : {}) };
  }

  if (category === 'web') {
    const label = tr('ui.toolGroups.checkedWeb', {
      pages: trn(count, 'ui.toolGroups.webPage_one', 'ui.toolGroups.webPage_other'),
    });
    const detail = collectDetails(members);
    return { label, ...(detail ? { detail } : {}) };
  }

  return { label: trn(count, 'ui.toolGroups.action_one', 'ui.toolGroups.action_other') };
}

function collectDetails(members: { tool: ToolUse; index: number }[]): string | undefined {
  const seen = new Set<string>();
  const items: string[] = [];
  for (const { tool } of members) {
    const sub = formatToolSubtitle(tool.name, tool.params, tool.result, tool.status).subtitle;
    if (sub && !seen.has(sub)) {
      seen.add(sub);
      items.push(sub);
    }
  }
  if (items.length === 0) return undefined;
  const joined = items.slice(0, 3).join(' · ');
  return items.length > 3 ? `${joined} (+${items.length - 3})` : joined;
}

export function groupToolUses(
  tools: ToolUse[],
  opts?: {
    minGroupSize?: number;
    hideChecklist?: boolean | ((tool: ToolUse, index: number) => boolean);
    isInteractive?: (tool: ToolUse, index: number) => boolean;
  },
): ToolRenderItem[] {
  const minGroupSize = Math.max(1, opts?.minGroupSize ?? 3);
  const hideChecklist = opts?.hideChecklist ?? false;
  const isInteractive = opts?.isInteractive;

  const result: ToolRenderItem[] = [];
  let buffer: { tool: ToolUse; index: number; category: ToolCategory }[] = [];

  const flushBuffer = () => {
    if (buffer.length === 0) return;
    if (buffer.length >= minGroupSize) {
      const category = buffer[0].category;
      const members = buffer.map(({ tool, index }) => ({ tool, index }));
      const { label, detail } = buildGroupLabel(category, members);
      const firstIdx = members[0].index;
      result.push({
        kind: 'group',
        id: `${category}-${firstIdx}`,
        category,
        label,
        ...(detail ? { detail } : {}),
        tools: members,
        hasError: members.some(({ tool }) => tool.status === 'error'),
      });
    } else {
      for (const { tool, index } of buffer) {
        result.push({ kind: 'single', tool, index });
      }
    }
    buffer = [];
  };

  for (let index = 0; index < tools.length; index += 1) {
    const tool = tools[index];
    const category = classifyTool(tool.name);

    const shouldHideChecklist = typeof hideChecklist === 'function'
      ? hideChecklist(tool, index)
      : (hideChecklist && category === 'checklist' && tool.status === 'done');
    if (shouldHideChecklist) {
      continue;
    }

    const canGroup =
      tool.status !== 'running' &&
      !isInteractive?.(tool, index) &&
      GROUPABLE_CATEGORIES.has(category);

    if (!canGroup) {
      flushBuffer();
      result.push({ kind: 'single', tool, index });
      continue;
    }

    if (buffer.length > 0 && buffer[0].category !== category) {
      flushBuffer();
    }
    buffer.push({ tool, index, category });
  }

  flushBuffer();
  return result;
}
