import { isSafeInternalRoute } from '@/lib/uiActions';

/** Canonical 16-kind Dynamic Stage discriminator shared across frontend, ui_action bus, and URL sync. */
export const STAGE_KINDS = [
  'artifact',
  'hosted_app',
  'computer',
  'settings',
  'task',
  'swarm',
  'project',
  'inbox',
  'usage',
  'connections',
  'agent',
  'meeting',
  'board',
  'arena',
  'files',
  'interactive',
] as const;

export type StageKind = (typeof STAGE_KINDS)[number];

/** Canonical 17 Settings sections matching `frontend/src/pages/Settings.tsx`. */
export const SETTINGS_SECTIONS = [
  'account',
  'appearance',
  'notifications',
  'models',
  'usage',
  'assistant',
  'memory',
  'voice',
  'apps',
  'computers',
  'devices',
  'people',
  'tailscale',
  'advanced',
  'health',
  'desktop',
  'engine',
] as const;

export type SettingsSectionId = (typeof SETTINGS_SECTIONS)[number];

export type ProjectStageTab =
  | 'overview'
  | 'chats'
  | 'library'
  | 'changes'
  | 'pulls'
  | 'tasks'
  | 'memory'
  | 'settings';

export type TaskStageFilter = 'all' | 'scheduled' | 'running';
export type InboxStageTab = 'waiting' | 'recent';
export type UsageStageFocus = 'spend' | 'limits' | 'helpers';
export type ConnectionsStageSubtab = 'apps' | 'mcp' | 'channels' | 'signins' | 'email';
export type FilesStageMode = 'file' | 'changes' | 'inspector';
export type LibraryStageTab =
  | 'all'
  | 'apps'
  | 'pages'
  | 'boards'
  | 'media'
  | 'documents'
  | 'knowledge'
  | 'shared';

export type StageTarget =
  | { kind: 'artifact'; id: string; threadId?: string; version?: number; label?: string }
  | {
      kind: 'hosted_app';
      id?: string;
      source?: 'hosted' | 'mcp_view';
      at?: string;
      tab?: LibraryStageTab;
      label?: string;
    }
  | { kind: 'computer'; desktop?: string; deviceId?: string; takeOverAt?: number; label?: string }
  | { kind: 'settings'; section: SettingsSectionId; anchor?: string; highlightKeys?: string[]; label?: string }
  | { kind: 'task'; id?: string; runId?: string; filter?: TaskStageFilter; label?: string }
  | { kind: 'swarm'; id?: string; workerName?: string; label?: string }
  | { kind: 'project'; id?: string; tab?: ProjectStageTab; label?: string }
  | { kind: 'inbox'; tab?: InboxStageTab; itemId?: string; label?: string }
  | { kind: 'usage'; focus?: UsageStageFocus; label?: string }
  | { kind: 'connections'; subtab?: ConnectionsStageSubtab; connectorId?: string; label?: string }
  | { kind: 'agent'; id?: string; tab?: string; label?: string }
  | { kind: 'meeting'; id?: string; callId?: string; label?: string }
  | { kind: 'board'; boardKey?: string; postId?: string; label?: string }
  | { kind: 'arena'; id?: string; label?: string }
  | {
      kind: 'files';
      mode: FilesStageMode;
      fileId?: string;
      source?: string;
      path?: string;
      seq?: number;
      label?: string;
    }
  | {
      kind: 'interactive';
      cardId?: string;
      uiBlockId?: string;
      /** Originating turn/message scope of `uiBlockId` (block ids restart per turn). */
      uiBlockScope?: string;
      sessionId?: string;
      title?: string;
      label?: string;
    };

export interface NormalizedSettingsSection {
  section: SettingsSectionId;
  anchor?: string;
}

export interface SerializedStageQuery {
  stage: string;
  stage_sub?: string;
}

export interface ParsedStageSearch {
  target: StageTarget | null;
  hasParam: boolean;
  malformed: boolean;
}

const STAGE_KIND_SET = new Set<string>(STAGE_KINDS);
const SETTINGS_SECTION_SET = new Set<string>(SETTINGS_SECTIONS);
const PROJECT_TABS = new Set<ProjectStageTab>([
  'overview',
  'chats',
  'library',
  'changes',
  'pulls',
  'tasks',
  'memory',
  'settings',
]);
const TASK_FILTERS = new Set<TaskStageFilter>(['all', 'scheduled', 'running']);
const INBOX_TABS = new Set<InboxStageTab>(['waiting', 'recent']);
const USAGE_FOCUSES = new Set<UsageStageFocus>(['spend', 'limits', 'helpers']);
const CONNECTIONS_SUBTABS = new Set<ConnectionsStageSubtab>(['apps', 'mcp', 'channels', 'signins', 'email']);
const FILES_MODES = new Set<FilesStageMode>(['file', 'changes', 'inspector']);
const HOSTED_APP_SOURCES = new Set<'hosted' | 'mcp_view'>(['hosted', 'mcp_view']);
const LIBRARY_STAGE_TABS = new Set<LibraryStageTab>([
  'all',
  'apps',
  'pages',
  'boards',
  'media',
  'documents',
  'knowledge',
  'shared',
]);

const SAFE_ID_RE = /^[A-Za-z0-9_.:-]{1,128}$/;
const SAFE_ANCHOR_RE = /^[A-Za-z0-9_-]{1,64}$/;
const SAFE_TAB_RE = /^[a-z0-9_-]{1,32}$/;

function stripControlChars(input: string, replacement: string): string {
  let out = '';
  for (let i = 0; i < input.length; i += 1) {
    const code = input.charCodeAt(i);
    if (code < 0x20 || code === 0x7f) {
      out += replacement;
    } else {
      out += input[i];
    }
  }
  return out;
}

const SETTINGS_ALIASES: Record<string, NormalizedSettingsSection> = {
  proactivity: { section: 'assistant' },
  'quiet-hours': { section: 'assistant' },
  quiet_hours: { section: 'assistant' },
  brief: { section: 'assistant' },
  skills: { section: 'memory', anchor: 'skills' },
  audit: { section: 'people', anchor: 'activity' },
  swarms: { section: 'usage', anchor: 'helpers' },
  'chat-apps': { section: 'apps', anchor: 'chat-apps' },
  chat_apps: { section: 'apps', anchor: 'chat-apps' },
  email: { section: 'apps', anchor: 'agent-email' },
  'sign-ins': { section: 'account', anchor: 'devices' },
  sign_ins: { section: 'account', anchor: 'devices' },
  access: { section: 'computers' },
};

const LEGACY_SETTINGS_HASHES: Record<string, NormalizedSettingsSection> = {
  'voice-input': { section: 'voice' },
  'mcp-servers': { section: 'apps', anchor: 'mcp-servers' },
  'connected-apps': { section: 'apps' },
  'saved-sign-ins': { section: 'apps', anchor: 'saved-sign-ins' },
  'chat-apps': { section: 'apps', anchor: 'chat-apps' },
};

const SETTINGS_SECTION_LABELS: Record<SettingsSectionId, string> = {
  account: 'Account',
  appearance: 'Appearance',
  notifications: 'Notifications',
  models: 'Models & Keys',
  usage: 'Usage',
  assistant: 'Assistant',
  memory: 'Memory & Skills',
  voice: 'Voice',
  apps: 'Connected Apps',
  computers: 'Computers',
  devices: 'Devices',
  people: 'People & Activity',
  tailscale: 'Tailscale',
  advanced: 'Advanced',
  health: 'Health',
  desktop: 'Desktop App',
  engine: 'Engine',
};

const isRecord = (v: unknown): v is Record<string, unknown> =>
  Boolean(v) && typeof v === 'object' && !Array.isArray(v);

function sanitizeId(raw: unknown): string | undefined {
  if (typeof raw !== 'string') return undefined;
  const trimmed = raw.trim();
  if (!trimmed || !SAFE_ID_RE.test(trimmed) || trimmed.includes('..')) return undefined;
  return trimmed;
}

function sanitizeAnchor(raw: unknown): string | undefined {
  if (typeof raw !== 'string') return undefined;
  const trimmed = raw.trim().replace(/^#+/, '');
  if (!trimmed || !SAFE_ANCHOR_RE.test(trimmed)) return undefined;
  return trimmed;
}

function sanitizeLabel(raw: unknown): string | undefined {
  if (typeof raw !== 'string') return undefined;
  const cleaned = stripControlChars(raw, ' ').trim();
  if (!cleaned) return undefined;
  return cleaned.slice(0, 120);
}

function sanitizeText(raw: unknown, maxLen = 128): string | undefined {
  if (typeof raw !== 'string') return undefined;
  const cleaned = stripControlChars(raw, '').trim();
  if (!cleaned) return undefined;
  return cleaned.slice(0, maxLen);
}

function sanitizeFilePath(raw: unknown): string | undefined {
  if (typeof raw !== 'string') return undefined;
  const cleaned = stripControlChars(raw, '').trim();
  if (!cleaned || cleaned.length > 512) return undefined;
  if (cleaned.includes('\\')) return undefined;
  const segments = cleaned.split('/');
  if (segments.some((s) => s === '..')) return undefined;
  return cleaned;
}

const URI_SCHEME_RE = /^[a-z][a-z0-9+.-]*:/i;

function sanitizeAppPath(raw: unknown): string | undefined {
  if (typeof raw !== 'string') return undefined;
  const cleaned = stripControlChars(raw, '').trim();
  if (!cleaned || cleaned.length > 512) return undefined;
  if (cleaned.startsWith('//') || cleaned.startsWith('\\') || URI_SCHEME_RE.test(cleaned)) {
    return undefined;
  }
  return cleaned;
}

function sanitizePositiveInt(raw: unknown): number | undefined {
  if (typeof raw !== 'number' || !Number.isFinite(raw)) return undefined;
  const n = Math.trunc(raw);
  return n > 0 ? n : undefined;
}

function sanitizeFiniteNumber(raw: unknown): number | undefined {
  if (typeof raw !== 'number' || !Number.isFinite(raw)) return undefined;
  return raw;
}

function sanitizeHighlightKeys(raw: unknown): string[] | undefined {
  if (!Array.isArray(raw)) return undefined;
  const out: string[] = [];
  const seen = new Set<string>();
  for (const item of raw) {
    const id = sanitizeId(item);
    if (!id || seen.has(id)) continue;
    seen.add(id);
    out.push(id);
    if (out.length >= 20) break;
  }
  return out.length > 0 ? out : undefined;
}

function sanitizeAgentTab(raw: unknown): string | undefined {
  if (typeof raw !== 'string') return undefined;
  const trimmed = raw.trim().toLowerCase();
  if (!trimmed || !SAFE_TAB_RE.test(trimmed)) return undefined;
  return trimmed;
}

function normalizeLibraryTab(raw: unknown): LibraryStageTab | undefined {
  if (typeof raw !== 'string') return undefined;
  const key = raw.trim().toLowerCase();
  const mapped = key === 'images' ? 'media' : key;
  return LIBRARY_STAGE_TABS.has(mapped as LibraryStageTab) ? (mapped as LibraryStageTab) : undefined;
}

function normalizeInboxTab(raw: unknown): InboxStageTab | undefined {
  if (typeof raw !== 'string') return undefined;
  const key = raw.trim().toLowerCase();
  if (key === 'needs') return 'waiting';
  return INBOX_TABS.has(key as InboxStageTab) ? (key as InboxStageTab) : undefined;
}

function normalizeConnectionsSubtab(raw: unknown): ConnectionsStageSubtab | undefined {
  if (typeof raw !== 'string') return undefined;
  const key = raw.trim().toLowerCase();
  if (key === 'sign-ins' || key === 'saved-sign-ins') return 'signins';
  if (key === 'chat' || key === 'chat-apps') return 'channels';
  if (key === 'agent-email') return 'email';
  if (key === 'mcp-servers') return 'mcp';
  return CONNECTIONS_SUBTABS.has(key as ConnectionsStageSubtab)
    ? (key as ConnectionsStageSubtab)
    : undefined;
}

function decodeSegment(segment: string): string | undefined {
  try {
    return decodeURIComponent(segment);
  } catch {
    return undefined;
  }
}

/**
 * Normalize a Settings section identifier or legacy alias to a canonical
 * `SettingsSectionId` (and optional anchor). Unknown values fall back to `'account'`.
 * An explicit valid `rawAnchor` always wins over any alias default anchor.
 */
export function normalizeSettingsSection(
  rawSection: unknown,
  rawAnchor?: unknown,
): NormalizedSettingsSection {
  const explicitAnchor = sanitizeAnchor(rawAnchor);
  if (typeof rawSection !== 'string') {
    return explicitAnchor ? { section: 'account', anchor: explicitAnchor } : { section: 'account' };
  }

  const trimmed = rawSection.trim();
  const hashIdx = trimmed.indexOf('#');
  const sectionPart = (hashIdx === -1 ? trimmed : trimmed.slice(0, hashIdx)).trim().toLowerCase();
  const inlineAnchor = hashIdx === -1 ? undefined : sanitizeAnchor(trimmed.slice(hashIdx + 1));

  if (!sectionPart) {
    const fallbackAnchor = explicitAnchor ?? inlineAnchor;
    return fallbackAnchor ? { section: 'account', anchor: fallbackAnchor } : { section: 'account' };
  }

  const alias = SETTINGS_ALIASES[sectionPart];
  if (alias) {
    const anchor = explicitAnchor ?? inlineAnchor ?? alias.anchor;
    return anchor ? { section: alias.section, anchor } : { section: alias.section };
  }

  if (SETTINGS_SECTION_SET.has(sectionPart)) {
    const anchor = explicitAnchor ?? inlineAnchor;
    return anchor
      ? { section: sectionPart as SettingsSectionId, anchor }
      : { section: sectionPart as SettingsSectionId };
  }

  const anchor = explicitAnchor ?? inlineAnchor;
  return anchor ? { section: 'account', anchor } : { section: 'account' };
}

/** Validate and normalize an unknown Stage target payload against the canonical 16-kind allowlist. */
export function normalizeStageTarget(raw: unknown): StageTarget | null {
  if (!isRecord(raw)) return null;
  const rawKind = typeof raw.kind === 'string' ? raw.kind.trim().toLowerCase() : '';
  if (!STAGE_KIND_SET.has(rawKind)) return null;

  const kind = rawKind as StageKind;
  const label = sanitizeLabel(raw.label);
  const withLabel = <T extends StageTarget>(target: T): T => (label ? { ...target, label } : target);

  switch (kind) {
    case 'artifact': {
      const id = sanitizeId(raw.id);
      if (!id) return null;
      const threadId = sanitizeId(raw.threadId ?? raw.thread_id);
      const version = sanitizePositiveInt(raw.version);
      return withLabel({
        kind: 'artifact',
        id,
        ...(threadId ? { threadId } : {}),
        ...(version !== undefined ? { version } : {}),
      });
    }

    case 'hosted_app': {
      const hasRawId = raw.id !== undefined && raw.id !== null && String(raw.id).trim() !== '';
      const id = sanitizeId(raw.id);
      if (hasRawId && !id) return null;
      const rawSource = typeof raw.source === 'string' ? raw.source.trim().toLowerCase() : '';
      const source = HOSTED_APP_SOURCES.has(rawSource as 'hosted' | 'mcp_view')
        ? (rawSource as 'hosted' | 'mcp_view')
        : undefined;
      if (source === 'mcp_view' && !id) return null;
      const at = id ? sanitizeAppPath(raw.at) : undefined;
      const tab = !id ? normalizeLibraryTab(raw.tab) : undefined;
      return withLabel({
        kind: 'hosted_app',
        ...(id ? { id } : {}),
        ...(source ? { source } : {}),
        ...(at ? { at } : {}),
        ...(tab && tab !== 'all' ? { tab } : {}),
      });
    }

    case 'computer': {
      const desktop = sanitizeId(raw.desktop);
      const deviceId = sanitizeId(raw.deviceId ?? raw.device_id);
      const takeOverAt = sanitizeFiniteNumber(raw.takeOverAt ?? raw.take_over_at);
      return withLabel({
        kind: 'computer',
        ...(desktop ? { desktop } : {}),
        ...(deviceId ? { deviceId } : {}),
        ...(takeOverAt !== undefined ? { takeOverAt } : {}),
      });
    }

    case 'settings': {
      const { section, anchor } = normalizeSettingsSection(raw.section, raw.anchor);
      const highlightKeys = sanitizeHighlightKeys(raw.highlightKeys ?? raw.highlight_keys);
      return withLabel({
        kind: 'settings',
        section,
        ...(anchor ? { anchor } : {}),
        ...(highlightKeys ? { highlightKeys } : {}),
      });
    }

    case 'task': {
      const id = sanitizeId(raw.id);
      const runId = sanitizeId(raw.runId ?? raw.run_id);
      const rawFilter = typeof raw.filter === 'string' ? raw.filter.trim().toLowerCase() : '';
      const filter = TASK_FILTERS.has(rawFilter as TaskStageFilter)
        ? (rawFilter as TaskStageFilter)
        : undefined;
      return withLabel({
        kind: 'task',
        ...(id ? { id } : {}),
        ...(runId ? { runId } : {}),
        ...(filter ? { filter } : {}),
      });
    }

    case 'swarm': {
      const id = sanitizeId(raw.id);
      const workerName = sanitizeText(raw.workerName ?? raw.worker_name, 64);
      return withLabel({
        kind: 'swarm',
        ...(id ? { id } : {}),
        ...(workerName ? { workerName } : {}),
      });
    }

    case 'project': {
      const id = sanitizeId(raw.id);
      const rawTab = typeof raw.tab === 'string' ? raw.tab.trim().toLowerCase() : '';
      const tab = PROJECT_TABS.has(rawTab as ProjectStageTab) ? (rawTab as ProjectStageTab) : undefined;
      return withLabel({
        kind: 'project',
        ...(id ? { id } : {}),
        ...(tab ? { tab } : {}),
      });
    }

    case 'inbox': {
      const tab = normalizeInboxTab(raw.tab);
      const itemId = sanitizeId(raw.itemId ?? raw.item_id ?? raw.id);
      return withLabel({
        kind: 'inbox',
        ...(tab ? { tab } : {}),
        ...(itemId ? { itemId } : {}),
      });
    }

    case 'usage': {
      const rawFocus = typeof raw.focus === 'string' ? raw.focus.trim().toLowerCase() : '';
      const focus = USAGE_FOCUSES.has(rawFocus as UsageStageFocus)
        ? (rawFocus as UsageStageFocus)
        : undefined;
      return withLabel({
        kind: 'usage',
        ...(focus ? { focus } : {}),
      });
    }

    case 'connections': {
      const subtab = normalizeConnectionsSubtab(raw.subtab);
      const connectorId = sanitizeId(raw.connectorId ?? raw.connector_id ?? raw.id);
      return withLabel({
        kind: 'connections',
        ...(subtab ? { subtab } : {}),
        ...(connectorId ? { connectorId } : {}),
      });
    }

    case 'agent': {
      const id = sanitizeId(raw.id);
      const tab = sanitizeAgentTab(raw.tab);
      return withLabel({
        kind: 'agent',
        ...(id ? { id } : {}),
        ...(tab ? { tab } : {}),
      });
    }

    case 'meeting': {
      const id = sanitizeId(raw.id);
      const callId = id ? undefined : sanitizeId(raw.callId ?? raw.call_id ?? raw.call);
      return withLabel({
        kind: 'meeting',
        ...(id ? { id } : {}),
        ...(callId ? { callId } : {}),
      });
    }

    case 'board': {
      const boardKey = sanitizeId(raw.boardKey ?? raw.board_key ?? raw.board);
      const postId = sanitizeId(raw.postId ?? raw.post_id ?? raw.post);
      return withLabel({
        kind: 'board',
        ...(boardKey ? { boardKey } : {}),
        ...(postId ? { postId } : {}),
      });
    }

    case 'arena': {
      const id = sanitizeId(raw.id);
      return withLabel({
        kind: 'arena',
        ...(id ? { id } : {}),
      });
    }

    case 'files': {
      const fileId = sanitizeId(raw.fileId ?? raw.file_id ?? raw.id);
      const rawMode = typeof raw.mode === 'string' ? raw.mode.trim().toLowerCase() : '';
      const mode: FilesStageMode = FILES_MODES.has(rawMode as FilesStageMode)
        ? (rawMode as FilesStageMode)
        : fileId
          ? 'file'
          : 'inspector';
      const source = sanitizeId(raw.source);
      const path = sanitizeFilePath(raw.path);
      const seq = sanitizeFiniteNumber(raw.seq);
      return withLabel({
        kind: 'files',
        mode,
        ...(fileId ? { fileId } : {}),
        ...(source ? { source } : {}),
        ...(path ? { path } : {}),
        ...(seq !== undefined ? { seq } : {}),
      });
    }

    case 'interactive': {
      const rawCardId = raw.cardId ?? raw.card_id ?? raw.id;
      const rawUiBlockId = raw.uiBlockId ?? raw.ui_block_id ?? raw.blockId ?? raw.block_id;
      const hasRawCard = rawCardId !== undefined && rawCardId !== null && String(rawCardId).trim() !== '';
      const hasRawUiBlock = rawUiBlockId !== undefined && rawUiBlockId !== null && String(rawUiBlockId).trim() !== '';
      const cardId = sanitizeId(rawCardId);
      const uiBlockId = sanitizeId(rawUiBlockId);
      if ((hasRawCard && !cardId) || (hasRawUiBlock && !uiBlockId)) return null;
      if (!cardId && !uiBlockId) return null;
      const sessionId = sanitizeId(raw.sessionId ?? raw.session_id);
      const title = sanitizeLabel(raw.title);
      const rawScope = raw.uiBlockScope ?? raw.ui_block_scope;
      const hasRawScope = rawScope !== undefined && rawScope !== null && String(rawScope).trim() !== '';
      const uiBlockScope = uiBlockId ? sanitizeId(rawScope) : undefined;
      if (uiBlockId && hasRawScope && !uiBlockScope) return null;
      return withLabel({
        kind: 'interactive',
        ...(cardId ? { cardId } : {}),
        ...(uiBlockId ? { uiBlockId } : {}),
        ...(uiBlockScope ? { uiBlockScope } : {}),
        ...(sessionId ? { sessionId } : {}),
        ...(title ? { title } : {}),
      });
    }
  }
}

/** Deterministic deduplication key for a Dynamic Stage tab. */
export function stageTargetKey(target: StageTarget): string {
  switch (target.kind) {
    case 'artifact':
      return `artifact:${target.id}`;
    case 'hosted_app':
      return target.id ? `hosted_app:${target.id}` : 'hosted_app:list';
    case 'computer':
      if (target.deviceId) return `computer:device:${target.deviceId}`;
      if (target.desktop) return `computer:desktop:${target.desktop}`;
      return 'computer:default';
    case 'settings':
      return `settings:${target.section}`;
    case 'task':
      return target.id ? `task:${target.id}` : 'task:list';
    case 'swarm':
      return target.id ? `swarm:${target.id}` : 'swarm:list';
    case 'project':
      return target.id ? `project:${target.id}` : 'project:list';
    case 'inbox':
      return 'inbox';
    case 'usage':
      return 'usage';
    case 'connections':
      return 'connections';
    case 'agent':
      return target.id ? `agent:${target.id}` : 'agent:list';
    case 'meeting':
      return target.id ? `meeting:${target.id}` : 'meeting:list';
    case 'board':
      return `board:${target.boardKey ?? 'agents'}`;
    case 'arena':
      return target.id ? `arena:${target.id}` : 'arena:list';
    case 'files':
      if (target.mode === 'file') {
        return `files:file:${target.fileId ?? target.path ?? 'active'}`;
      }
      if (target.mode === 'changes') {
        return `files:changes:${target.source ?? 'chat'}`;
      }
      return 'files:inspector';
    case 'interactive':
      return target.uiBlockId
        ? `interactive:ui:${target.uiBlockScope ? `${target.uiBlockScope}/` : ''}${target.uiBlockId}`
        : `interactive:${target.cardId}`;
  }
}

/** Human-readable tab label: explicit `target.label` or a clean default for the target kind. */
export function stageTargetLabel(target: StageTarget): string {
  if (target.label && target.label.trim()) return target.label.trim();

  switch (target.kind) {
    case 'artifact':
      return 'Artifact';
    case 'hosted_app':
      return target.id ? 'App' : 'Library';
    case 'computer':
      return 'Computer';
    case 'settings':
      return `Settings · ${SETTINGS_SECTION_LABELS[target.section]}`;
    case 'task':
      if (target.id) return 'Task';
      if (target.filter === 'scheduled') return 'Scheduled Tasks';
      if (target.filter === 'running') return 'Running Tasks';
      return 'Tasks';
    case 'swarm':
      return target.id ? 'Swarm' : 'Swarms';
    case 'project':
      return target.id ? 'Project' : 'Projects';
    case 'inbox':
      return target.tab === 'recent' ? 'Inbox · Recent' : 'Inbox';
    case 'usage':
      if (target.focus === 'limits') return 'Usage · Limits';
      if (target.focus === 'helpers') return 'Usage · Helpers';
      return 'Usage';
    case 'connections':
      if (target.subtab === 'mcp') return 'Connections · MCP';
      if (target.subtab === 'channels') return 'Connections · Channels';
      if (target.subtab === 'signins') return 'Connections · Sign-ins';
      if (target.subtab === 'email') return 'Connections · Email';
      return 'Connections';
    case 'agent':
      return target.id ? 'Agent' : 'Agents';
    case 'meeting':
      return target.id ? 'Meeting' : 'Meetings';
    case 'board':
      return 'Board';
    case 'arena':
      return target.id ? 'Arena Match' : 'Arena';
    case 'files':
      if (target.mode === 'changes') return 'Changes';
      if (target.mode === 'file') {
        const base = target.path?.split('/').filter(Boolean).pop();
        return base || 'File';
      }
      return 'Inspector';
    case 'interactive':
      return target.title?.trim() || 'Interactive View';
  }
}

/**
 * Map a Stage target to its canonical full-page deep-link route validated by
 * `isSafeInternalRoute`. Returns `null` for chat-scoped kinds (`computer`, `files`).
 */
export function stageTargetToCanonicalRoute(target: StageTarget): string | null {
  let route: string | null = null;

  switch (target.kind) {
    case 'computer':
    case 'files':
    case 'interactive':
      return null;

    case 'artifact': {
      const base = `/artifacts/${encodeURIComponent(target.id)}`;
      route = target.threadId ? `${base}?thread=${encodeURIComponent(target.threadId)}` : base;
      break;
    }

    case 'hosted_app':
      if (target.source === 'mcp_view') return null;
      route = target.id
        ? `/apps/${encodeURIComponent(target.id)}`
        : target.tab && target.tab !== 'all'
          ? `/apps?tab=${encodeURIComponent(target.tab)}`
          : '/apps';
      break;

    case 'settings':
      route = `/settings/${target.section}${target.anchor ? `#${target.anchor}` : ''}`;
      break;

    case 'task': {
      if (target.id) {
        const base = `/tasks/${encodeURIComponent(target.id)}`;
        route = target.runId ? `${base}?run=${encodeURIComponent(target.runId)}` : base;
      } else {
        route = target.filter && target.filter !== 'all' ? `/tasks?show=${target.filter}` : '/tasks';
      }
      break;
    }

    case 'swarm':
      route = target.id ? `/swarms?open=${encodeURIComponent(target.id)}` : '/swarms';
      break;

    case 'project':
      if (target.id) {
        route =
          target.tab && target.tab !== 'overview'
            ? `/projects/${encodeURIComponent(target.id)}/${target.tab}`
            : `/projects/${encodeURIComponent(target.id)}`;
      } else {
        route = '/projects';
      }
      break;

    case 'inbox': {
      const qs = new URLSearchParams();
      if (target.tab === 'recent') qs.set('tab', 'recent');
      if (target.itemId) qs.set('item', target.itemId);
      const query = qs.toString();
      route = query ? `/inbox?${query}` : '/inbox';
      break;
    }

    case 'usage':
      route =
        target.focus === 'helpers'
          ? '/settings/usage#helpers'
          : target.focus === 'limits'
            ? '/settings/usage#limits'
            : '/settings/usage';
      break;

    case 'connections': {
      switch (target.subtab) {
        case 'mcp':
          route = '/settings/apps#mcp-servers';
          break;
        case 'channels':
          route = '/settings/apps#chat-apps';
          break;
        case 'signins':
          route = '/settings/apps#saved-sign-ins';
          break;
        case 'email':
          route = '/settings/apps#agent-email';
          break;
        default:
          route = '/settings/apps';
          break;
      }
      break;
    }

    case 'agent':
      if (target.id) {
        route =
          target.tab && target.tab !== 'overview'
            ? `/agents/${encodeURIComponent(target.id)}/${encodeURIComponent(target.tab)}`
            : `/agents/${encodeURIComponent(target.id)}`;
      } else {
        route = '/agents';
      }
      break;

    case 'meeting':
      route = target.id
        ? `/meetings?open=${encodeURIComponent(target.id)}`
        : target.callId
          ? `/meetings?call=${encodeURIComponent(target.callId)}`
          : '/meetings';
      break;

    case 'board': {
      const qs = new URLSearchParams();
      if (target.boardKey && (target.boardKey !== 'agents' || target.postId)) {
        qs.set('board', target.boardKey);
      }
      if (target.postId) qs.set('post', target.postId);
      const query = qs.toString();
      route = query ? `/board?${query}` : '/board';
      break;
    }

    case 'arena':
      route = target.id ? `/arena/${encodeURIComponent(target.id)}` : '/arena';
      break;
  }

  return route && isSafeInternalRoute(route) ? route : null;
}

/**
 * Inverse route mapper for `DockToStageButton` and notification click routing.
 * Accepts either separate `(pathname, search, hash)` or a combined route string in `pathname`.
 */
export function routeToStageTarget(
  pathname: string,
  search?: string,
  hash?: string,
): StageTarget | null {
  if (typeof pathname !== 'string' || !pathname.trim().startsWith('/')) return null;

  let pathPart = pathname.trim();
  let searchPart = search ?? '';
  let hashPart = hash ?? '';

  const hashIdx = pathPart.indexOf('#');
  if (hashIdx !== -1) {
    if (!hashPart) hashPart = pathPart.slice(hashIdx);
    pathPart = pathPart.slice(0, hashIdx);
  }
  const queryIdx = pathPart.indexOf('?');
  if (queryIdx !== -1) {
    if (!searchPart) searchPart = pathPart.slice(queryIdx);
    pathPart = pathPart.slice(0, queryIdx);
  }

  const normalizedPath = pathPart.replace(/\/+$/, '') || '/';
  const rawSegments = normalizedPath.split('/').filter(Boolean);
  if (rawSegments.length === 0) return null;

  const segments: string[] = [];
  for (const seg of rawSegments) {
    const decoded = decodeSegment(seg);
    if (decoded === undefined || decoded === '.' || decoded === '..' || decoded.includes('/')) {
      return null;
    }
    segments.push(decoded);
  }

  const root = segments[0].toLowerCase();
  const params = new URLSearchParams(searchPart.startsWith('?') ? searchPart.slice(1) : searchPart);
  const cleanHash = sanitizeAnchor(hashPart);

  switch (root) {
    case 'artifacts': {
      const id = segments[1];
      if (!id) return null;
      return normalizeStageTarget({
        kind: 'artifact',
        id,
        threadId: params.get('thread') ?? undefined,
      });
    }

    case 'apps': {
      const id = segments[1];
      if (id === 'new' || id === 'open') return null;
      if (id) {
        return normalizeStageTarget({
          kind: 'hosted_app',
          id,
        });
      }
      const tab = params.get('tab') ?? undefined;
      return normalizeStageTarget({
        kind: 'hosted_app',
        ...(tab ? { tab } : {}),
      });
    }

    case 'settings': {
      const rawSection = segments[1];
      if (!rawSection) {
        if (cleanHash && LEGACY_SETTINGS_HASHES[cleanHash]) {
          const legacy = LEGACY_SETTINGS_HASHES[cleanHash];
          return normalizeStageTarget({
            kind: 'settings',
            section: legacy.section,
            ...(legacy.anchor ? { anchor: legacy.anchor } : {}),
          });
        }
        return normalizeStageTarget({
          kind: 'settings',
          section: 'account',
          ...(cleanHash ? { anchor: cleanHash } : {}),
        });
      }

      if (
        rawSection.toLowerCase() === 'access' &&
        (cleanHash === 'mcp-servers' || cleanHash === 'saved-sign-ins')
      ) {
        return normalizeStageTarget({
          kind: 'settings',
          section: 'apps',
          anchor: cleanHash,
        });
      }

      const normalized = normalizeSettingsSection(rawSection, cleanHash);
      return normalizeStageTarget({
        kind: 'settings',
        section: normalized.section,
        ...(normalized.anchor ? { anchor: normalized.anchor } : {}),
      });
    }

    case 'tasks': {
      const id = segments[1];
      if (id === 'new' || segments[2] === 'edit') return null;
      if (id) {
        return normalizeStageTarget({
          kind: 'task',
          id,
          runId: params.get('run') ?? undefined,
        });
      }
      return normalizeStageTarget({
        kind: 'task',
        filter: params.get('show') ?? params.get('filter') ?? undefined,
      });
    }

    case 'automations':
      return normalizeStageTarget({ kind: 'task', filter: 'scheduled' });

    case 'swarms':
      return normalizeStageTarget({
        kind: 'swarm',
        id: segments[1] ?? params.get('open') ?? undefined,
      });

    case 'projects': {
      const id = segments[1];
      if (!id) return normalizeStageTarget({ kind: 'project' });
      return normalizeStageTarget({
        kind: 'project',
        id,
        tab: segments[2] ?? undefined,
      });
    }

    case 'inbox':
      return normalizeStageTarget({
        kind: 'inbox',
        tab: params.get('tab') ?? undefined,
        itemId: params.get('item') ?? undefined,
      });

    case 'notifications':
      return normalizeStageTarget({ kind: 'inbox', tab: 'recent' });

    case 'agents': {
      const id = segments[1];
      if (id === 'new') return null;
      if (!id) return normalizeStageTarget({ kind: 'agent' });
      return normalizeStageTarget({
        kind: 'agent',
        id,
        tab: segments[2] ?? undefined,
      });
    }

    case 'meetings': {
      const id = segments[1] ?? params.get('open') ?? undefined;
      const callId = params.get('call') ?? undefined;
      if (!id && callId && !sanitizeId(callId)) return null;
      return normalizeStageTarget({
        kind: 'meeting',
        ...(id ? { id } : {}),
        ...(!id && callId ? { callId } : {}),
      });
    }

    case 'board':
      return normalizeStageTarget({
        kind: 'board',
        boardKey: params.get('board') ?? undefined,
        postId: params.get('post') ?? undefined,
      });

    case 'arena':
      return normalizeStageTarget({
        kind: 'arena',
        id: segments[1] ?? undefined,
      });

    default:
      return null;
  }
}

/**
 * Shallow `/home` URL query serializer:
 * `stage=<kind>[:<id>]`, optional `stage_sub=<section|tab|mode|subtab|focus|filter>`.
 */
export function serializeStageToQuery(target: StageTarget): SerializedStageQuery {
  switch (target.kind) {
    case 'artifact':
      return {
        stage: `artifact:${target.id}`,
        ...(target.threadId ? { stage_sub: target.threadId } : {}),
      };

    case 'hosted_app':
      if (target.id) {
        return {
          stage: `hosted_app:${target.id}`,
          ...(target.source ? { stage_sub: target.source } : {}),
        };
      }
      return {
        stage: 'hosted_app',
        ...(target.tab && target.tab !== 'all' ? { stage_sub: target.tab } : {}),
      };

    case 'computer':
      if (target.deviceId) {
        return { stage: `computer:${target.deviceId}`, stage_sub: 'device' };
      }
      if (target.desktop) {
        return { stage: `computer:${target.desktop}`, stage_sub: 'desktop' };
      }
      return { stage: 'computer' };

    case 'settings':
      return {
        stage: 'settings',
        stage_sub: target.anchor ? `${target.section}#${target.anchor}` : target.section,
      };

    case 'task':
      if (target.id) {
        return {
          stage: `task:${target.id}`,
          ...(target.runId ? { stage_sub: target.runId } : {}),
        };
      }
      return {
        stage: 'task',
        ...(target.filter ? { stage_sub: target.filter } : {}),
      };

    case 'swarm':
      return {
        stage: target.id ? `swarm:${target.id}` : 'swarm',
        ...(target.workerName ? { stage_sub: target.workerName } : {}),
      };

    case 'project':
      return {
        stage: target.id ? `project:${target.id}` : 'project',
        ...(target.tab ? { stage_sub: target.tab } : {}),
      };

    case 'inbox':
      return {
        stage: target.itemId ? `inbox:${target.itemId}` : 'inbox',
        ...(target.tab ? { stage_sub: target.tab } : {}),
      };

    case 'usage':
      return {
        stage: 'usage',
        ...(target.focus ? { stage_sub: target.focus } : {}),
      };

    case 'connections':
      return {
        stage: target.connectorId ? `connections:${target.connectorId}` : 'connections',
        ...(target.subtab ? { stage_sub: target.subtab } : {}),
      };

    case 'agent':
      return {
        stage: target.id ? `agent:${target.id}` : 'agent',
        ...(target.tab ? { stage_sub: target.tab } : {}),
      };

    case 'meeting':
      if (target.id) return { stage: `meeting:${target.id}` };
      if (target.callId) return { stage: 'meeting', stage_sub: target.callId };
      return { stage: 'meeting' };

    case 'board':
      return {
        stage: target.postId ? `board:${target.postId}` : 'board',
        ...(target.boardKey ? { stage_sub: target.boardKey } : {}),
      };

    case 'arena':
      return { stage: target.id ? `arena:${target.id}` : 'arena' };

    case 'files':
      return {
        stage: target.fileId ? `files:${target.fileId}` : 'files',
        stage_sub: target.mode,
      };

    case 'interactive':
      return target.uiBlockId
        ? {
            stage: target.uiBlockScope ? `interactive:ui:${target.uiBlockScope}` : 'interactive:ui',
            stage_sub: target.uiBlockId,
          }
        : { stage: 'interactive', stage_sub: target.cardId };
  }
}

/**
 * Parse shallow `?stage=<kind>[:<id>][&stage_sub=...]` query parameters from `/home`.
 * Reports `{ hasParam: false, malformed: false }` when absent, and `{ target: null, hasParam: true, malformed: true }`
 * for unknown kinds, missing required IDs, or unsafe/malformed values so callers can strip them.
 */
export function parseStageFromSearch(search: string): ParsedStageSearch {
  const params = new URLSearchParams(search.startsWith('?') ? search.slice(1) : search);
  const hasStage = params.has('stage');
  const hasSub = params.has('stage_sub');

  if (!hasStage) {
    if (hasSub) {
      return { target: null, hasParam: true, malformed: true };
    }
    return { target: null, hasParam: false, malformed: false };
  }

  const rawStage = (params.get('stage') ?? '').trim();
  const rawSub = (params.get('stage_sub') ?? '').trim() || undefined;
  if (!rawStage) {
    return { target: null, hasParam: true, malformed: true };
  }

  const colonIdx = rawStage.indexOf(':');
  const rawKind = (colonIdx === -1 ? rawStage : rawStage.slice(0, colonIdx)).trim().toLowerCase();
  const rawId = colonIdx === -1 ? undefined : rawStage.slice(colonIdx + 1).trim();

  if (!STAGE_KIND_SET.has(rawKind)) {
    return { target: null, hasParam: true, malformed: true };
  }
  if (colonIdx !== -1 && !rawId) {
    return { target: null, hasParam: true, malformed: true };
  }
  const isScopedInteractiveUi = rawKind === 'interactive' && rawId !== undefined && rawId.startsWith('ui:');
  if (rawId !== undefined && !isScopedInteractiveUi && !sanitizeId(rawId)) {
    return { target: null, hasParam: true, malformed: true };
  }

  const kind = rawKind as StageKind;
  let candidate: Record<string, unknown>;

  switch (kind) {
    case 'artifact':
      candidate = { kind, id: rawId, ...(rawSub ? { threadId: rawSub } : {}) };
      break;
    case 'hosted_app':
      if (rawId) {
        candidate = { kind, id: rawId, ...(rawSub ? { source: rawSub } : {}) };
      } else {
        const tab = rawSub ? normalizeLibraryTab(rawSub) : undefined;
        if (rawSub && !tab) {
          return { target: null, hasParam: true, malformed: true };
        }
        candidate = { kind, ...(tab ? { tab } : {}) };
      }
      break;
    case 'computer': {
      if (!rawId) {
        if (rawSub) {
          return { target: null, hasParam: true, malformed: true };
        }
        candidate = { kind };
      } else {
        const sub = rawSub?.toLowerCase();
        if (!sub || sub === 'device') {
          candidate = { kind, deviceId: rawId };
        } else if (sub === 'desktop') {
          candidate = { kind, desktop: rawId };
        } else {
          return { target: null, hasParam: true, malformed: true };
        }
      }
      break;
    }
    case 'settings':
      candidate = { kind, section: rawSub ?? rawId ?? 'account' };
      break;
    case 'task':
      if (rawId) {
        candidate = { kind, id: rawId, ...(rawSub ? { runId: rawSub } : {}) };
      } else {
        if (rawSub && !TASK_FILTERS.has(rawSub.toLowerCase() as TaskStageFilter)) {
          return { target: null, hasParam: true, malformed: true };
        }
        candidate = { kind, ...(rawSub ? { filter: rawSub } : {}) };
      }
      break;
    case 'swarm':
      candidate = {
        kind,
        ...(rawId ? { id: rawId } : {}),
        ...(rawSub ? { workerName: rawSub } : {}),
      };
      break;
    case 'project':
      if (rawSub && !PROJECT_TABS.has(rawSub.toLowerCase() as ProjectStageTab)) {
        return { target: null, hasParam: true, malformed: true };
      }
      candidate = { kind, ...(rawId ? { id: rawId } : {}), ...(rawSub ? { tab: rawSub } : {}) };
      break;
    case 'inbox':
      if (rawSub && !normalizeInboxTab(rawSub)) {
        return { target: null, hasParam: true, malformed: true };
      }
      candidate = {
        kind,
        ...(rawId ? { itemId: rawId } : {}),
        ...(rawSub ? { tab: rawSub } : {}),
      };
      break;
    case 'usage':
      if (rawSub && !USAGE_FOCUSES.has(rawSub.toLowerCase() as UsageStageFocus)) {
        return { target: null, hasParam: true, malformed: true };
      }
      candidate = { kind, ...(rawSub ? { focus: rawSub } : {}) };
      break;
    case 'connections':
      if (rawSub && !normalizeConnectionsSubtab(rawSub)) {
        return { target: null, hasParam: true, malformed: true };
      }
      candidate = {
        kind,
        ...(rawId ? { connectorId: rawId } : {}),
        ...(rawSub ? { subtab: rawSub } : {}),
      };
      break;
    case 'agent':
      if (rawSub && !sanitizeAgentTab(rawSub)) {
        return { target: null, hasParam: true, malformed: true };
      }
      candidate = { kind, ...(rawId ? { id: rawId } : {}), ...(rawSub ? { tab: rawSub } : {}) };
      break;
    case 'meeting':
      if (rawId) {
        candidate = { kind, id: rawId };
      } else if (rawSub) {
        if (!sanitizeId(rawSub)) {
          return { target: null, hasParam: true, malformed: true };
        }
        candidate = { kind, callId: rawSub };
      } else {
        candidate = { kind };
      }
      break;
    case 'board':
      candidate = {
        kind,
        ...(rawId ? { postId: rawId } : {}),
        ...(rawSub ? { boardKey: rawSub } : {}),
      };
      break;
    case 'arena':
      candidate = { kind, ...(rawId ? { id: rawId } : {}) };
      break;
    case 'files':
      if (rawSub && !FILES_MODES.has(rawSub.toLowerCase() as FilesStageMode)) {
        return { target: null, hasParam: true, malformed: true };
      }
      candidate = {
        kind,
        ...(rawId ? { fileId: rawId } : {}),
        ...(rawSub ? { mode: rawSub } : {}),
      };
      break;
    case 'interactive': {
      if (rawId === 'ui' || rawId?.startsWith('ui:')) {
        if (!rawSub || !sanitizeId(rawSub)) {
          return { target: null, hasParam: true, malformed: true };
        }
        if (rawId === 'ui') {
          candidate = { kind, uiBlockId: rawSub };
          break;
        }
        const uiBlockScope = rawId.slice(3);
        if (!uiBlockScope || !sanitizeId(uiBlockScope)) {
          return { target: null, hasParam: true, malformed: true };
        }
        candidate = { kind, uiBlockId: rawSub, uiBlockScope };
        break;
      }
      if (rawId && rawSub) {
        return { target: null, hasParam: true, malformed: true };
      }
      const cardId = rawSub ?? rawId;
      if (!cardId || !sanitizeId(cardId)) {
        return { target: null, hasParam: true, malformed: true };
      }
      candidate = { kind, cardId };
      break;
    }
  }

  const target = normalizeStageTarget(candidate);
  if (!target) {
    return { target: null, hasParam: true, malformed: true };
  }
  return { target, hasParam: true, malformed: false };
}
