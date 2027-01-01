import type { ToolStatus } from '@/context/SessionContext';
import { tr, trn } from '@/lib/i18n';

export interface ToolSubtitle {
  subtitle?: string;
  badge?: string;
  badgeTone?: 'neutral' | 'ok' | 'err';
}

export interface RunStep {
  title: string;
  status: 'pending' | 'in_progress' | 'done' | 'skipped' | 'failed';
}

export interface RunPreviewState {
  image?: string;
  window?: string;
  windowId?: string | number;
  tool?: string;
  width?: number;
  height?: number;
  point?: {
    x: number;
    y: number;
    from_x?: number;
    from_y?: number;
    normalized?: boolean;
  };
  updatedAt?: number;
}

const MAX_LEN = 72;

export function normalizeToolName(name: string): string {
  const normalized = name.trim().toLowerCase().replace(/[\s-]+/g, '_');
  const idx = normalized.lastIndexOf('__');
  return idx >= 0 ? normalized.slice(idx + 2) : normalized;
}

const CHECKLIST_TOOL_NAMES = new Set([
  'update_steps',
  'todowrite',
  'todo_write',
  'todo_list',
  'update_plan',
  'update_to_do_list',
  'update_todo_list',
  'write_todos',
]);

export function isChecklistToolName(name: string): boolean {
  return CHECKLIST_TOOL_NAMES.has(normalizeToolName(name));
}

function collapseWhitespace(value: string): string {
  return value.replace(/\s+/g, ' ').trim();
}

function truncateText(value: string, max = MAX_LEN): string {
  const clean = collapseWhitespace(value);
  if (clean.length <= max) return clean;
  return `${clean.slice(0, max - 1).trimEnd()}…`;
}

function looksLikeBase64OrJson(value: string): boolean {
  const trimmed = value.trim();
  if (!trimmed) return true;
  if (/^data:image\//i.test(trimmed)) return true;
  if ((trimmed.startsWith('{') && (trimmed.includes('":') || trimmed.endsWith('}'))) ||
      (trimmed.startsWith('[') && (trimmed.includes('{"') || trimmed.endsWith(']')))) {
    return true;
  }
  if (trimmed.length > 48 && /^[A-Za-z0-9+/=_-]+$/.test(trimmed) && !trimmed.includes(' ') && !trimmed.includes('/') && !trimmed.includes('.')) {
    return true;
  }
  return false;
}

function unescapeJsonString(raw: string): string {
  try {
    return JSON.parse(`"${raw}"`) as string;
  } catch {
    return raw.replace(/\\n/g, ' ').replace(/\\"/g, '"').replace(/\\\\/g, '\\');
  }
}

/**
 * Safely parse JSON params, falling back to partial top-level field extraction
 * when streaming produces truncated JSON.
 */
function safeParseParams(params?: string): Record<string, unknown> {
  if (!params) return {};
  const trimmed = params.trim();
  if (!trimmed) return {};
  try {
    const parsed: unknown = JSON.parse(trimmed);
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
      return parsed as Record<string, unknown>;
    }
    return {};
  } catch {
    // Best-effort extraction for truncated streaming JSON objects.
    if (!trimmed.startsWith('{')) return {};
    const out: Record<string, unknown> = {};
    const strRe = /"([A-Za-z0-9_]+)"\s*:\s*"((?:[^"\\]|\\.)*)"/g;
    for (const match of trimmed.matchAll(strRe)) {
      out[match[1]] = unescapeJsonString(match[2]);
    }
    const numRe = /"([A-Za-z0-9_]+)"\s*:\s*(-?\d+(?:\.\d+)?)(?=\s*[,}\s]|$)/g;
    for (const match of trimmed.matchAll(numRe)) {
      if (!(match[1] in out)) {
        const n = Number(match[2]);
        if (Number.isFinite(n)) out[match[1]] = n;
      }
    }
    const boolRe = /"([A-Za-z0-9_]+)"\s*:\s*(true|false)(?=\s*[,}\s]|$)/g;
    for (const match of trimmed.matchAll(boolRe)) {
      if (!(match[1] in out)) out[match[1]] = match[2] === 'true';
    }
    return out;
  }
}

function pickString(obj: Record<string, unknown>, keys: string[]): string | undefined {
  for (const key of keys) {
    const val = obj[key];
    if (typeof val === 'string' && val.trim()) {
      return val.trim();
    }
  }
  return undefined;
}

function pickNumber(obj: Record<string, unknown>, keys: string[]): number | undefined {
  for (const key of keys) {
    const val = obj[key];
    if (typeof val === 'number' && Number.isFinite(val)) return val;
    if (typeof val === 'string' && val.trim() && Number.isFinite(Number(val))) {
      return Number(val);
    }
  }
  return undefined;
}

export function shortFilePath(rawPath: string): string {
  const normalized = rawPath.replace(/\\/g, '/').replace(/\/+$/, '');
  if (!normalized) return '';
  const parts = normalized.split('/').filter(Boolean);
  if (parts.length >= 2) {
    return `${parts[parts.length - 2]}/${parts[parts.length - 1]}`;
  }
  return parts[0] ?? normalized;
}

export function normalizeStepStatus(raw: unknown): RunStep['status'] {
  if (typeof raw === 'object' && raw !== null) {
    const rec = raw as Record<string, unknown>;
    if (rec.completed === true || rec.done === true) return 'done';
    return normalizeStepStatus(rec.status ?? rec.state);
  }
  const value = String(raw ?? '').trim().toLowerCase().replace(/[\s-]+/g, '_');
  if (
    value === 'done'
    || value === 'completed'
    || value === 'complete'
    || value === 'finished'
    || value === 'success'
    || value === 'succeeded'
  ) return 'done';
  if (
    value === 'in_progress'
    || value === 'active'
    || value === 'running'
    || value === 'working'
    || value === 'current'
    || value === 'started'
  ) return 'in_progress';
  if (
    value === 'failed'
    || value === 'fail'
    || value === 'error'
    || value === 'errored'
    || value === 'blocked'
  ) return 'failed';
  if (
    value === 'skipped'
    || value === 'skip'
    || value === 'cancelled'
    || value === 'canceled'
  ) return 'skipped';
  return 'pending';
}

export function extractStepsFromTool(name: string, params?: string): RunStep[] | null {
  if (!isChecklistToolName(name)) return null;
  const parsed = safeParseParams(params);
  let rawList: unknown = parsed.steps ?? parsed.todos ?? parsed.items ?? parsed.plan;
  if (rawList === undefined && typeof params === 'string' && params.trim().startsWith('[')) {
    try {
      rawList = JSON.parse(params.trim());
    } catch {
      return null;
    }
  }
  if (typeof rawList === 'string') {
    try {
      rawList = JSON.parse(rawList);
    } catch {
      return null;
    }
  }
  if (!Array.isArray(rawList) || rawList.length === 0) return null;

  const steps: RunStep[] = [];
  for (const item of rawList) {
    if (typeof item === 'string') {
      const title = collapseWhitespace(item);
      if (title) steps.push({ title, status: 'pending' });
      continue;
    }
    if (item && typeof item === 'object') {
      const rec = item as Record<string, unknown>;
      const rawTitle = pickString(rec, ['title', 'content', 'label', 'name', 'step', 'text', 'description', 'task', 'activeForm']);
      if (!rawTitle) continue;
      steps.push({
        title: collapseWhitespace(rawTitle),
        status: normalizeStepStatus(rec),
      });
    }
  }
  return steps.length > 0 ? steps : null;
}

const SHELL_TOOLS = new Set([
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
]);

const FILE_TOOLS = new Set([
  'read_file',
  'read_files',
  'edit_file',
  'edit_files',
  'write_file',
  'delete_file',
  'move_file',
  'rename_file',
  'copy_file',
  'delete_path',
  'open_file',
  'view_file',
  'create_file',
  'update_file',
  'write_to_file',
  'replace_file_content',
  'multi_replace_file_content',
  'read',
  'edit',
  'write',
]);

const SEARCH_TOOLS = new Set([
  'search_files',
  'find_files',
  'find_by_name',
  'list_folder',
  'list_dir',
  'grep',
  'grep_search',
  'glob',
  'search',
]);

const WEB_TOOLS = new Set([
  'fetch_page',
  'fetch_url',
  'webfetch',
  'web_fetch',
  'web_search',
  'search_web',
  'tavily_search',
  'internet_search',
  'web_scraper',
  'http_request',
  'open_website',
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

function extractShellBadge(result?: string): Pick<ToolSubtitle, 'badge' | 'badgeTone'> {
  if (!result) return {};
  const failedMatch = result.match(/\b(\d+)\s+failed\b/i);
  if (failedMatch && Number(failedMatch[1]) > 0) {
    return { badge: tr('ui.toolSummary.failedCount', { count: failedMatch[1] }), badgeTone: 'err' };
  }
  const passedMatch = result.match(/\b(\d+)\s+passed\b/i);
  if (passedMatch) {
    return { badge: tr('ui.toolSummary.passedCount', { count: passedMatch[1] }), badgeTone: 'ok' };
  }
  const exitMatch = result.match(/\b(?:exit(?:ed)?(?:\s+with)?\s+code\s*:?\s*|exit\s*:?\s*)(-?\d+)\b/i);
  if (exitMatch) {
    const code = exitMatch[1];
    return {
      badge: tr('ui.toolSummary.exitCode', { code }),
      badgeTone: code === '0' ? 'ok' : 'err',
    };
  }
  return {};
}

function lineDiffCounts(oldStr: string, newStr: string): { added: number; removed: number } {
  const oldLines = oldStr === '' ? [] : oldStr.split(/\r?\n/);
  const newLines = newStr === '' ? [] : newStr.split(/\r?\n/);
  let prefix = 0;
  while (prefix < oldLines.length && prefix < newLines.length && oldLines[prefix] === newLines[prefix]) {
    prefix += 1;
  }
  let suffix = 0;
  while (
    suffix < oldLines.length - prefix &&
    suffix < newLines.length - prefix &&
    oldLines[oldLines.length - 1 - suffix] === newLines[newLines.length - 1 - suffix]
  ) {
    suffix += 1;
  }
  return {
    removed: oldLines.length - prefix - suffix,
    added: newLines.length - prefix - suffix,
  };
}

function extractDiffBadge(params: Record<string, unknown>, result?: string): Pick<ToolSubtitle, 'badge' | 'badgeTone'> {
  if (result) {
    const explicit = result.match(/(?:^|[\s(])(\+\d+)\s+(-\d+)(?:$|[\s),])/);
    if (explicit) {
      return { badge: `${explicit[1]} ${explicit[2]}`, badgeTone: 'neutral' };
    }
    const gitIns = result.match(/(\d+)\s+insertions?\(\+\)/i);
    const gitDel = result.match(/(\d+)\s+deletions?\(-\)/i);
    if (gitIns || gitDel) {
      return {
        badge: `+${gitIns ? gitIns[1] : '0'} -${gitDel ? gitDel[1] : '0'}`,
        badgeTone: 'neutral',
      };
    }
  }

  let added = 0;
  let removed = 0;
  let foundDiff = false;

  const target = typeof params.Target === 'string'
    ? params.Target
    : typeof params.TargetContent === 'string'
      ? params.TargetContent
      : typeof params.old_string === 'string'
        ? params.old_string
        : typeof params.old_str === 'string'
          ? params.old_str
          : typeof params.old_text === 'string'
            ? params.old_text
            : undefined;
  const replacement = typeof params.Replacement === 'string'
    ? params.Replacement
    : typeof params.ReplacementContent === 'string'
      ? params.ReplacementContent
      : typeof params.new_string === 'string'
        ? params.new_string
        : typeof params.new_str === 'string'
          ? params.new_str
          : typeof params.new_text === 'string'
            ? params.new_text
            : undefined;

  if (target !== undefined && replacement !== undefined) {
    const delta = lineDiffCounts(target, replacement);
    added += delta.added;
    removed += delta.removed;
    foundDiff = true;
  }

  const edits = params.Edits ?? params.edits ?? params.ReplacementChunks;
  if (Array.isArray(edits)) {
    for (const chunk of edits) {
      if (!chunk || typeof chunk !== 'object') continue;
      const rec = chunk as Record<string, unknown>;
      const t = rec.Target ?? rec.TargetContent ?? rec.old_string ?? rec.old_text;
      const r = rec.Replacement ?? rec.ReplacementContent ?? rec.new_string ?? rec.new_text;
      if (typeof t === 'string' && typeof r === 'string') {
        const delta = lineDiffCounts(t, r);
        added += delta.added;
        removed += delta.removed;
        foundDiff = true;
      }
    }
  }

  if (foundDiff) {
    return { badge: `+${added} -${removed}`, badgeTone: 'neutral' };
  }

  const content = typeof params.Content === 'string'
    ? params.Content
    : typeof params.content === 'string'
      ? params.content
      : typeof params.CodeContent === 'string'
        ? params.CodeContent
        : undefined;
  if (content !== undefined) {
    const lines = content === '' ? 0 : content.split(/\r?\n/).length;
    if (lines > 0) {
      return { badge: `+${lines} -0`, badgeTone: 'neutral' };
    }
  }

  return {};
}

function formatLineRange(params: Record<string, unknown>): string | undefined {
  const start = pickNumber(params, ['StartLine', 'start_line', 'startLine', 'from_line', 'line_start', 'offset']);
  let end = pickNumber(params, ['EndLine', 'end_line', 'endLine', 'to_line', 'line_end']);
  const limit = pickNumber(params, ['limit']);
  if (start === undefined) return undefined;
  if (end === undefined && limit !== undefined && limit > 0) {
    end = start + limit - 1;
  }
  if (end !== undefined && end !== start) {
    return `L${start}-${end}`;
  }
  return `L${start}`;
}

export function extractWindowLabel(params: Record<string, unknown>, result?: string): string | undefined {
  if (result) {
    const resMatch = result.match(/Window\s+\d+\s+['"]([^'"]+)['"]/i)
      ?? result.match(/\bwindow\s+['"]([^'"]+)['"]/i);
    if (resMatch?.[1]) return resMatch[1].trim();
  }
  const explicit = pickString(params, ['window_title', 'windowTitle', 'title', 'window_name', 'app', 'app_name', 'application']);
  if (explicit) return explicit;
  const windowId = pickNumber(params, ['window_id', 'windowId']);
  if (windowId !== undefined) return tr('ui.toolSummary.windowNumber', { id: windowId });
  return undefined;
}

function formatWebSubtitle(params: Record<string, unknown>): string | undefined {
  const rawUrl = pickString(params, ['url', 'Url', 'uri', 'href']);
  const query = pickString(params, ['query', 'q', 'search_query', 'topic']);
  if (rawUrl) {
    try {
      const parsed = new URL(rawUrl);
      const path = parsed.pathname && parsed.pathname !== '/' ? parsed.pathname.replace(/\/+$/, '') : '';
      return truncateText(`${parsed.hostname}${path}`);
    } catch {
      return truncateText(rawUrl);
    }
  }
  if (query) {
    const domain = pickString(params, ['domain', 'site']);
    const q = `"${query}"`;
    return truncateText(domain ? `${q} · ${domain}` : q);
  }
  return undefined;
}

const SKIP_GENERIC_KEYS = new Set([
  'id',
  'session_id',
  'tool_call_id',
  'token',
  'secret',
  'password',
  'api_key',
  'apikey',
  'authorization',
  'image',
  'screenshot',
  'base64',
]);

function genericFallbackSubtitle(params: Record<string, unknown>): string | undefined {
  for (const [key, val] of Object.entries(params)) {
    if (SKIP_GENERIC_KEYS.has(key.toLowerCase())) continue;
    if (typeof val !== 'string') continue;
    const clean = collapseWhitespace(val);
    if (!clean || looksLikeBase64OrJson(clean)) continue;
    return truncateText(clean);
  }
  return undefined;
}

export function formatToolSubtitle(
  name: string,
  params?: string,
  result?: string,
  _status?: ToolStatus,
): ToolSubtitle {
  const tool = normalizeToolName(name);
  const p = safeParseParams(params);

  // 1. Checklist
  if (isChecklistToolName(tool)) {
    const steps = extractStepsFromTool(tool, params);
    if (!steps || steps.length === 0) return {};
    const done = steps.filter((s) => s.status === 'done').length;
    const active = steps.find((s) => s.status === 'in_progress');
    const text = active
      ? tr('ui.toolSummary.stepsDoneActive', { done, total: steps.length, title: active.title })
      : tr('ui.toolSummary.stepsDone', { done, total: steps.length });
    return { subtitle: truncateText(text) };
  }

  // 2. Shell
  if (SHELL_TOOLS.has(tool)) {
    const summary = pickString(p, ['toolSummary', 'tool_summary', 'description', 'summary', 'title']);
    const command = pickString(p, ['CommandLine', 'command', 'cmd', 'script', 'code']);
    const subtitle = summary ? truncateText(summary) : command ? truncateText(command) : undefined;
    const badgeInfo = extractShellBadge(result);
    return { ...(subtitle ? { subtitle } : {}), ...badgeInfo };
  }

  // 3. Files
  if (FILE_TOOLS.has(tool)) {
    const src = pickString(p, ['source', 'src', 'from', 'old_path']);
    const dst = pickString(p, ['destination', 'dest', 'to', 'new_path']);
    let fileText: string | undefined;
    if (src && dst) {
      fileText = `${shortFilePath(src)} → ${shortFilePath(dst)}`;
    } else {
      const rawPath = pickString(p, [
        'Path', 'path', 'file_path', 'filePath', 'TargetFile', 'target_file',
        'AbsolutePath', 'absolute_path', 'filename', 'file',
      ]);
      if (rawPath) {
        const short = shortFilePath(rawPath);
        const range = formatLineRange(p);
        fileText = range ? `${short} ${range}` : short;
      }
    }
    const subtitle = fileText ? truncateText(fileText) : undefined;
    const badgeInfo = extractDiffBadge(p, result);
    return { ...(subtitle ? { subtitle } : {}), ...badgeInfo };
  }

  // 4. Search / List
  if (SEARCH_TOOLS.has(tool)) {
    const pattern = pickString(p, ['pattern', 'Pattern', 'query', 'Query', 'regex', 'text', 'glob']);
    const rawPath = pickString(p, [
      'path', 'Path', 'dir', 'directory', 'DirectoryPath', 'SearchPath',
      'SearchDirectory', 'root', 'folder',
    ]);
    const shortDir = rawPath ? shortFilePath(rawPath) : undefined;
    let subtitle: string | undefined;
    if (pattern && shortDir) {
      subtitle = truncateText(tr('ui.toolSummary.patternInDir', { pattern, dir: shortDir }));
    } else if (pattern) {
      subtitle = truncateText(`"${pattern}"`);
    } else if (shortDir) {
      subtitle = truncateText(shortDir);
    }

    let badge: string | undefined;
    if (result) {
      const countMatch = result.match(/\b(\d+)\s+(match(?:es)?|files?|results?|items?|entries|entry)\b/i);
      if (countMatch) {
        const count = Number(countMatch[1]);
        const unit = countMatch[2].toLowerCase();
        if (unit.startsWith('match')) {
          badge = trn(count, 'ui.toolSummary.match_one', 'ui.toolSummary.match_other');
        } else if (unit.startsWith('file')) {
          badge = trn(count, 'ui.toolSummary.file_one', 'ui.toolSummary.file_other');
        } else if (unit.startsWith('result')) {
          badge = trn(count, 'ui.toolSummary.result_one', 'ui.toolSummary.result_other');
        } else if (unit.startsWith('item')) {
          badge = trn(count, 'ui.toolSummary.item_one', 'ui.toolSummary.item_other');
        } else {
          badge = trn(count, 'ui.toolSummary.entry_one', 'ui.toolSummary.entry_other');
        }
      }
    }
    return {
      ...(subtitle ? { subtitle } : {}),
      ...(badge ? { badge, badgeTone: 'neutral' as const } : {}),
    };
  }

  // 5. Web
  if (WEB_TOOLS.has(tool)) {
    const subtitle = formatWebSubtitle(p);
    return subtitle ? { subtitle } : {};
  }

  // 6. Desktop / Window
  if (UI_TOOLS.has(tool)) {
    const windowLabel = extractWindowLabel(p, result);
    const parts: string[] = [];
    if (windowLabel) parts.push(windowLabel);

    const x = pickNumber(p, ['x', 'X', 'to_x']);
    const y = pickNumber(p, ['y', 'Y', 'to_y']);
    const fromX = pickNumber(p, ['from_x', 'start_x']);
    const fromY = pickNumber(p, ['from_y', 'start_y']);
    const typedText = pickString(p, ['text', 'Text', 'value', 'input', 'keys', 'key', 'hotkey']);
    const controlId = pickNumber(p, ['control_id', 'controlId', 'element_id', 'elementId', 'control']);
    const waitSec = pickNumber(p, ['seconds', 'duration', 'wait_seconds', 'timeout']);
    const waitMs = pickNumber(p, ['ms', 'milliseconds', 'delay_ms']);

    if (fromX !== undefined && fromY !== undefined && x !== undefined && y !== undefined) {
      parts.push(`(${fromX}, ${fromY}) → (${x}, ${y})`);
    } else if (x !== undefined && y !== undefined) {
      parts.push(`(${x}, ${y})`);
    } else if (controlId !== undefined) {
      parts.push(tr('ui.toolSummary.controlNumber', { id: controlId }));
    } else if (typedText) {
      parts.push(`"${truncateText(typedText, 36)}"`);
    } else if (waitSec !== undefined) {
      parts.push(`${waitSec}s`);
    } else if (waitMs !== undefined) {
      parts.push(waitMs >= 1000 ? `${Number((waitMs / 1000).toFixed(1))}s` : `${waitMs}ms`);
    }

    const subtitle = parts.length > 0 ? truncateText(parts.join(' · ')) : undefined;
    return subtitle ? { subtitle } : {};
  }

  // 7. Delegation
  if (DELEGATE_TOOLS.has(tool)) {
    const who = pickString(p, ['Role', 'role', 'agent', 'agent_name', 'Recipient', 'recipient', 'TypeName', 'type', 'worker', 'name']);
    const what = pickString(p, ['title', 'Title', 'task', 'brief', 'description', 'Description', 'Prompt', 'prompt']);
    const parts = [who, what].filter((v): v is string => Boolean(v));
    const subtitle = parts.length > 0 ? truncateText(parts.join(' · ')) : undefined;
    return subtitle ? { subtitle } : {};
  }

  // 8. Generic fallback
  const fallback = genericFallbackSubtitle(p);
  return fallback ? { subtitle: fallback } : {};
}
