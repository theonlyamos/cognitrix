import axios from 'axios';
import { api } from '@/lib/api';

export type StoreKey =
  | 'theme'
  | 'inbox'
  | 'sessions'
  | 'agents'
  | 'tasks'
  | 'swarms'
  | 'meetings'
  | 'hosted_apps'
  | 'app_settings'
  | 'connected_apps'
  | 'channels'
  | 'credentials'
  | 'memories'
  | 'skills'
  | 'projects'
  | 'chat_model'
  | 'sandbox';

export type ChangeNoticeCategory = 'theme' | 'setting' | 'memory' | 'thread' | 'ui';
export type ChangeNoticeState = 'applied' | 'undone' | 'expired' | 'stale';

export type InlineWidgetTier = 0 | 1 | 2 | 3;

export interface InlineWidgetField {
  name: string;
  label: string;
  type: 'password' | 'text' | 'textarea' | 'number' | 'toggle' | 'secret_map' | 'hosts' | string;
  required?: boolean;
  placeholder?: string;
}

export type ActiveViewShellMode = 'stage' | 'classic';
export type ActiveViewColorMode = 'light' | 'dark' | 'system';
export type ActiveViewViewport = 'desktop' | 'tablet' | 'mobile';

export interface ActiveViewStageSnapshot {
  kind: string;
  id?: string;
  section?: string;
  tab?: string;
  subtab?: string;
  mode?: string;
  focus?: string;
  filter?: string;
}

export interface ActiveViewSnapshot {
  route?: string;
  shell_mode?: ActiveViewShellMode;
  stage?: ActiveViewStageSnapshot;
  color_mode?: ActiveViewColorMode;
  language?: string;
  viewport?: ActiveViewViewport;
  voice_read_aloud?: boolean;
  sidebar_open?: boolean;
  project_id?: string;
  session_id?: string;
}

export interface StageLink {
  label: string;
  route?: string;
  stage?: Record<string, unknown>;
}

export interface ChangeNoticePayload {
  undo_id?: string | null;
  category: ChangeNoticeCategory;
  label: string;
  detail?: string | null;
  expires_at?: string | null;
  state?: ChangeNoticeState;
  stage_link?: StageLink | null;
}

export interface InlineWidgetPayload {
  widget_id?: string;
  kind: string;
  title?: string;
  subtitle?: string;
  tier?: InlineWidgetTier;
  can_edit?: boolean;
  undo_id?: string | null;
  stage_link?: StageLink | null;
  data?: Record<string, unknown>;
  target?: string;
  props?: Record<string, unknown>;
}

export interface UiActionPayloadMap {
  open_stage: { target: Record<string, unknown>; expanded?: boolean; focus?: boolean };
  close_stage: { kind?: string | null; id?: string | null };
  navigate: { path: string; replace?: boolean };
  set_ui: {
    key: 'language' | 'shellMode' | 'sidebarOpen' | 'themeMode' | 'colorMode' | 'theme' | 'voiceReadAloud';
    value: string | boolean;
    previous?: string | boolean | null;
  };
  refresh_store: { stores: StoreKey[]; entity_id?: string | null };
  change_notice: ChangeNoticePayload;
  manage_thread: {
    op:
      | 'rename'
      | 'pin'
      | 'unpin'
      | 'snooze'
      | 'unsnooze'
      | 'done'
      | 'settle'
      | 'reopen'
      | 'archive'
      | 'unarchive'
      | 'move_project';
    target_session_id?: string | null;
    title?: string | null;
    project_id?: string | null;
    snoozed_until?: string | null;
  };
  highlight_widget: { widget_id: string; duration_ms?: number; scroll_into_view?: boolean };
}

export interface UiActionEvent<K extends keyof UiActionPayloadMap = keyof UiActionPayloadMap> {
  type: 'ui_action';
  action_id: string;
  seq: number;
  action: K;
  payload: UiActionPayloadMap[K];
  undo_id?: string | null;
  session_id: string;
  ephemeral: boolean;
  emitted_at: string;
}

export interface UndoExecuteResponse {
  status: 'undone' | 'already_undone';
  undone: boolean;
  already_undone?: boolean;
  undo_id: string;
  label?: string;
  refresh_stores?: string[];
  ui_actions?: unknown[];
}

export interface StaleUndoDetail {
  message?: string;
  code?: 'stale_undo' | string;
  detail?: string;
  current?: unknown;
  saved_before?: unknown;
  stage_link?: StageLink | null;
}

export type UndoErrorResult =
  | { kind: 'stale'; detail: StaleUndoDetail }
  | { kind: 'expired' }
  | { kind: 'forbidden' }
  | { kind: 'error' };

export type UiSyncMessage =
  | { type: 'refresh_store'; stores: string[]; entity_id?: string | null }
  | { type: 'undo_settled'; undo_id: string; state: 'undone' | 'expired' };

export const UI_SYNC_CHANNEL = 'cognitrix:ui-sync';

const VALID_CATEGORIES = new Set<ChangeNoticeCategory>(['theme', 'setting', 'memory', 'thread', 'ui']);
const VALID_STATES = new Set<ChangeNoticeState>(['applied', 'undone', 'expired', 'stale']);
const SAFE_INTERNAL_ROUTE = /^\/(?!\/)[A-Za-z0-9/_?=&.%+-]{0,512}(?:#[A-Za-z0-9_-]{1,64})?$/;

const ALLOWED_INTERNAL_ROUTE_ROOTS = new Set([
  'home',
  'dashboard',
  'chill',
  'chat',
  'agents',
  'tasks',
  'teams',
  'api-keys',
  'inbox',
  'automations',
  'apps',
  'artifacts',
  'knowledge',
  'projects',
  'meetings',
  'swarms',
  'board',
  'payments',
  'arena',
  'notifications',
  'settings',
]);

function fullyDecodeSegment(segment: string): string | null {
  let cur = segment;
  for (let i = 0; i < 5; i += 1) {
    let next: string;
    try {
      next = decodeURIComponent(cur);
    } catch {
      return null;
    }
    if (next === cur) return cur;
    cur = next;
  }
  try {
    return decodeURIComponent(cur) === cur ? cur : null;
  } catch {
    return null;
  }
}

/** Return true only for safe, allowlisted app-internal routes without traversal segments. */
export function isSafeInternalRoute(route: unknown): route is string {
  if (typeof route !== 'string') return false;
  const raw = route.trim();
  if (!raw || !raw.startsWith('/') || raw.startsWith('//') || raw.includes('\\')) return false;
  if (!SAFE_INTERNAL_ROUTE.test(raw)) return false;
  const pathOnly = raw.split('?', 1)[0].split('#', 1)[0];
  if (pathOnly.includes('//')) return false;
  const segments = pathOnly.split('/').filter(Boolean);
  if (segments.length === 0) return false;
  for (const segment of segments) {
    const decoded = fullyDecodeSegment(segment);
    if (
      decoded === null
      || decoded === '.'
      || decoded === '..'
      || decoded.includes('/')
      || decoded.includes('\\')
      || /[\x00-\x1f\x7f]/.test(decoded)
    ) {
      return false;
    }
  }
  return ALLOWED_INTERNAL_ROUTE_ROOTS.has(segments[0].toLowerCase());
}

/** Map a Dynamic Stage target object to a safe allowlisted internal route, or null. */
export function stageTargetToRoute(target: Record<string, unknown>): string | null {
  const kind = typeof target.kind === 'string' ? target.kind.trim().toLowerCase() : '';
  const id = typeof target.id === 'string' ? target.id.trim() : '';
  const section = typeof target.section === 'string' ? target.section.trim().toLowerCase() : '';
  const anchor = typeof target.anchor === 'string' ? target.anchor.trim() : '';
  let route: string | null = null;
  switch (kind) {
    case 'settings':
      route = section ? `/settings/${section}${anchor ? `#${anchor}` : ''}` : '/settings';
      break;
    case 'artifact':
      route = id ? `/artifacts/${id}` : '/apps?tab=pages';
      break;
    case 'hosted_app':
      route = id ? `/apps/${id}` : '/apps';
      break;
    case 'task':
      route = id ? `/tasks/${id}` : '/tasks';
      break;
    case 'swarm':
      route = '/swarms';
      break;
    case 'project':
      route = id ? `/projects/${id}` : '/projects';
      break;
    case 'inbox':
      route = '/inbox';
      break;
    case 'usage':
      route = '/settings/usage';
      break;
    case 'connections': {
      const subtab = typeof target.subtab === 'string' ? target.subtab.trim().toLowerCase() : '';
      route = subtab === 'channels' ? '/settings/apps#chat-apps' : '/settings/apps';
      break;
    }
    case 'agent':
      route = id ? `/agents/${id}` : '/agents';
      break;
    case 'meeting':
      route = '/meetings';
      break;
    case 'board':
      route = '/board';
      break;
    case 'arena':
      route = id ? `/arena/${id}` : '/arena';
      break;
    default:
      route = null;
  }
  return route && isSafeInternalRoute(route) ? route : null;
}

/** Return the current viewport bucket for active_view snapshots. */
export function currentViewport(): ActiveViewViewport {
  if (typeof window === 'undefined' || typeof window.innerWidth !== 'number') {
    return 'desktop';
  }
  if (window.innerWidth < 768) return 'mobile';
  if (window.innerWidth < 1024) return 'tablet';
  return 'desktop';
}

const isRecord = (v: unknown): v is Record<string, unknown> =>
  Boolean(v) && typeof v === 'object' && !Array.isArray(v);

const nonEmptyString = (v: unknown): string | undefined =>
  typeof v === 'string' && v.trim().length > 0 ? v.trim() : undefined;

export function parseStageLink(raw: unknown): StageLink | null {
  if (!isRecord(raw)) return null;
  const label = nonEmptyString(raw.label);
  if (!label) return null;
  const route = typeof raw.route === 'string' && isSafeInternalRoute(raw.route) ? raw.route : undefined;
  const stage = isRecord(raw.stage) ? raw.stage : undefined;
  if (!route && !stage) return null;
  return {
    label,
    ...(route ? { route } : {}),
    ...(stage ? { stage } : {}),
  };
}

export function parseChangeNotice(raw: unknown): ChangeNoticePayload | null {
  if (!isRecord(raw)) return null;
  const label = nonEmptyString(raw.label);
  if (!label) return null;

  const rawCategory = typeof raw.category === 'string' ? raw.category : '';
  const category: ChangeNoticeCategory = VALID_CATEGORIES.has(rawCategory as ChangeNoticeCategory)
    ? (rawCategory as ChangeNoticeCategory)
    : 'setting';

  const undoId = raw.undo_id === null ? null : nonEmptyString(raw.undo_id);
  const detail = raw.detail === null ? null : nonEmptyString(raw.detail);
  const expiresAt =
    raw.expires_at === null
      ? null
      : typeof raw.expires_at === 'string' && !Number.isNaN(Date.parse(raw.expires_at))
        ? raw.expires_at
        : undefined;
  const state =
    typeof raw.state === 'string' && VALID_STATES.has(raw.state as ChangeNoticeState)
      ? (raw.state as ChangeNoticeState)
      : undefined;
  const stageLink = raw.stage_link === null ? null : parseStageLink(raw.stage_link) ?? undefined;

  return {
    category,
    label,
    ...(undoId !== undefined ? { undo_id: undoId } : {}),
    ...(detail !== undefined ? { detail } : {}),
    ...(expiresAt !== undefined ? { expires_at: expiresAt } : {}),
    ...(state !== undefined ? { state } : {}),
    ...(stageLink !== undefined ? { stage_link: stageLink } : {}),
  };
}

/** Merge `outcome.notices` and `outcome.undo`, deduplicating by `undo_id`. */
export function parseNoticesFromOutcome(outcome: unknown): ChangeNoticePayload[] {
  if (!isRecord(outcome)) return [];
  const rawItems: unknown[] = [];
  if (Array.isArray(outcome.notices)) {
    rawItems.push(...outcome.notices);
  }
  if (Array.isArray(outcome.undo)) {
    rawItems.push(...outcome.undo);
  } else if (outcome.undo !== undefined && outcome.undo !== null) {
    rawItems.push(outcome.undo);
  }

  const out: ChangeNoticePayload[] = [];
  const seenUndoIds = new Set<string>();
  for (const item of rawItems) {
    const parsed = parseChangeNotice(item);
    if (!parsed) continue;
    if (parsed.undo_id) {
      if (seenUndoIds.has(parsed.undo_id)) continue;
      seenUndoIds.add(parsed.undo_id);
    }
    out.push(parsed);
  }
  return out;
}

export function parseInlineWidget(raw: unknown): InlineWidgetPayload | null {
  if (!isRecord(raw)) return null;
  const kind = nonEmptyString(raw.kind);
  if (!kind) return null;
  const widgetId = nonEmptyString(raw.widget_id) ?? nonEmptyString(raw.id);
  const title = nonEmptyString(raw.title);
  const subtitle = nonEmptyString(raw.subtitle);
  const tier: InlineWidgetTier | undefined =
    raw.tier === 0 || raw.tier === 1 || raw.tier === 2 || raw.tier === 3
      ? raw.tier
      : undefined;
  const canEdit = typeof raw.can_edit === 'boolean' ? raw.can_edit : undefined;
  const undoId = raw.undo_id === null ? null : nonEmptyString(raw.undo_id);
  const stageLink = raw.stage_link === null ? null : parseStageLink(raw.stage_link) ?? undefined;
  const data = isRecord(raw.data) ? raw.data : undefined;
  const target = nonEmptyString(raw.target);
  const props = isRecord(raw.props) ? raw.props : undefined;
  return {
    kind,
    ...(widgetId ? { widget_id: widgetId } : {}),
    ...(title ? { title } : {}),
    ...(subtitle ? { subtitle } : {}),
    ...(tier !== undefined ? { tier } : {}),
    ...(canEdit !== undefined ? { can_edit: canEdit } : {}),
    ...(undoId !== undefined ? { undo_id: undoId } : {}),
    ...(stageLink !== undefined ? { stage_link: stageLink } : {}),
    ...(data ? { data } : {}),
    ...(target ? { target } : {}),
    ...(props ? { props } : {}),
  };
}

/** Merge `outcome.widgets` and `outcome.widget`, deduplicating by `widget_id`. */
export function parseWidgetsFromOutcome(outcome: unknown): InlineWidgetPayload[] {
  if (!isRecord(outcome)) return [];
  const rawItems: unknown[] = [];
  if (Array.isArray(outcome.widgets)) {
    rawItems.push(...outcome.widgets);
  }
  if (Array.isArray(outcome.widget)) {
    rawItems.push(...outcome.widget);
  } else if (outcome.widget !== undefined && outcome.widget !== null) {
    rawItems.push(outcome.widget);
  }

  const out: InlineWidgetPayload[] = [];
  const seenIds = new Set<string>();
  for (const item of rawItems) {
    const parsed = parseInlineWidget(item);
    if (!parsed) continue;
    if (parsed.widget_id) {
      if (seenIds.has(parsed.widget_id)) continue;
      seenIds.add(parsed.widget_id);
    }
    out.push(parsed);
  }
  return out;
}

/** Execute a server-side Tier 1 undo by id. */
export async function executeAppControlUndo(
  undoId: string,
  opts?: { force?: boolean },
): Promise<UndoExecuteResponse> {
  const body = opts?.force !== undefined ? { force: opts.force } : {};
  const { data } = await api.post<UndoExecuteResponse>(
    `/app-control/undo/${encodeURIComponent(undoId)}`,
    body,
  );
  const alreadyUndone = data.already_undone === true || data.status === 'already_undone';
  return {
    ...data,
    status: alreadyUndone ? 'already_undone' : 'undone',
    undone: Boolean(data.undone ?? true),
    already_undone: alreadyUndone,
    undo_id: data.undo_id || undoId,
    refresh_stores: Array.isArray(data.refresh_stores) ? data.refresh_stores : undefined,
    ui_actions: Array.isArray(data.ui_actions) ? data.ui_actions : undefined,
  };
}

/** Batch-hydrate undo record states (`applied` | `undone` | `expired`) for reloaded threads. */
export async function fetchUndoStatuses(
  undoIds: string[],
): Promise<Record<string, ChangeNoticeState>> {
  const unique = Array.from(new Set(undoIds.map((id) => id.trim()).filter(Boolean))).slice(0, 100);
  if (!unique.length) return {};
  const { data } = await api.post<{ states?: Record<string, string> }>('/app-control/undo/status', {
    undo_ids: unique,
  });
  const states: Record<string, ChangeNoticeState> = {};
  if (isRecord(data?.states)) {
    for (const [id, rawState] of Object.entries(data.states)) {
      if (typeof rawState === 'string' && VALID_STATES.has(rawState as ChangeNoticeState)) {
        states[id] = rawState as ChangeNoticeState;
      }
    }
  }
  return states;
}

/** Classify an undo endpoint failure into its UI state. */
export function parseUndoError(err: unknown): UndoErrorResult {
  const response = axios.isAxiosError(err)
    ? err.response
    : isRecord(err) && isRecord(err.response)
      ? (err.response as { status?: number; data?: unknown })
      : undefined;

  const status = response?.status;
  const data = isRecord(response?.data) ? response.data : undefined;

  if (status === 410) return { kind: 'expired' };
  if (status === 403) return { kind: 'forbidden' };
  if (status === 409) {
    const rawDetail = isRecord(data?.detail) ? data.detail : data;
    const message =
      nonEmptyString(rawDetail?.message)
      || (typeof data?.detail === 'string' ? nonEmptyString(data.detail) : undefined)
      || nonEmptyString(rawDetail?.detail);
    const code = nonEmptyString(rawDetail?.code) || nonEmptyString(data?.code);
    const stageLink = parseStageLink(rawDetail?.stage_link ?? data?.stage_link);
    return {
      kind: 'stale',
      detail: {
        ...(code ? { code } : {}),
        ...(message ? { message } : {}),
        ...(rawDetail && 'current' in rawDetail ? { current: rawDetail.current } : {}),
        ...(rawDetail && 'saved_before' in rawDetail ? { saved_before: rawDetail.saved_before } : {}),
        ...(stageLink ? { stage_link: stageLink } : {}),
      },
    };
  }
  return { kind: 'error' };
}

type UiSyncListener = (message: UiSyncMessage) => void;

const uiSyncListeners = new Set<UiSyncListener>();
let sharedUiSyncChannel: BroadcastChannel | null = null;
let sharedUiSyncCtor: typeof BroadcastChannel | null = null;

function parseUiSyncMessage(msg: unknown): UiSyncMessage | null {
  if (!isRecord(msg) || typeof msg.type !== 'string') return null;
  if (msg.type === 'undo_settled' && typeof msg.undo_id === 'string') {
    const state = msg.state === 'expired' ? 'expired' : 'undone';
    return { type: 'undo_settled', undo_id: msg.undo_id, state };
  }
  if (msg.type === 'refresh_store' && Array.isArray(msg.stores)) {
    const stores = msg.stores.filter((s): s is string => typeof s === 'string');
    return {
      type: 'refresh_store',
      stores,
      entity_id: typeof msg.entity_id === 'string' ? msg.entity_id : null,
    };
  }
  return null;
}

function handleSharedUiSyncMessage(event: MessageEvent<unknown>): void {
  const parsed = parseUiSyncMessage(event.data);
  if (!parsed) return;
  for (const listener of Array.from(uiSyncListeners)) {
    try {
      listener(parsed);
    } catch {
      // Isolate individual listener errors so other subscribers stay synchronized.
    }
  }
}

function closeSharedUiSyncChannel(): void {
  if (!sharedUiSyncChannel) return;
  try {
    sharedUiSyncChannel.removeEventListener('message', handleSharedUiSyncMessage);
    sharedUiSyncChannel.close();
  } catch {
    // Ignore close errors in restricted environments or mocks.
  }
  sharedUiSyncChannel = null;
  sharedUiSyncCtor = null;
}

function ensureSharedUiSyncChannel(): BroadcastChannel | null {
  if (typeof BroadcastChannel === 'undefined') return null;
  if (sharedUiSyncChannel && sharedUiSyncCtor === BroadcastChannel) {
    return sharedUiSyncChannel;
  }
  closeSharedUiSyncChannel();
  try {
    const channel = new BroadcastChannel(UI_SYNC_CHANNEL);
    channel.addEventListener('message', handleSharedUiSyncMessage);
    sharedUiSyncChannel = channel;
    sharedUiSyncCtor = BroadcastChannel;
    return channel;
  } catch {
    return null;
  }
}

/** Broadcast a cross-tab UI sync message on `BroadcastChannel('cognitrix:ui-sync')`. */
export function broadcastUiSync(message: UiSyncMessage): void {
  if (typeof BroadcastChannel === 'undefined') return;
  try {
    if (sharedUiSyncChannel && sharedUiSyncCtor === BroadcastChannel) {
      sharedUiSyncChannel.postMessage(message);
      return;
    }
    const channel = new BroadcastChannel(UI_SYNC_CHANNEL);
    channel.postMessage(message);
    channel.close();
  } catch {
    // Best-effort: restricted webviews or closed environments may reject BroadcastChannel.
  }
}

/** Subscribe to cross-tab UI sync messages over a shared lazy BroadcastChannel. */
export function subscribeUiSync(handler: UiSyncListener): () => void {
  if (typeof BroadcastChannel === 'undefined') return () => {};
  const channel = ensureSharedUiSyncChannel();
  if (!channel) return () => {};
  uiSyncListeners.add(handler);
  let active = true;
  return () => {
    if (!active) return;
    active = false;
    uiSyncListeners.delete(handler);
    if (uiSyncListeners.size === 0) {
      closeSharedUiSyncChannel();
    }
  };
}

type LocalUiActionListener = (actions: unknown[]) => void;

const localUiActionListeners = new Set<LocalUiActionListener>();

/**
 * Dispatch tab-local UI actions (such as those returned by an Undo HTTP response)
 * to active `useUiActionBus` subscribers in the current tab only — never over
 * BroadcastChannel so other browser tabs are never hijacked.
 */
export function dispatchLocalUiActions(actions: unknown[]): number {
  if (!Array.isArray(actions) || actions.length === 0) return 0;
  let notified = 0;
  for (const listener of Array.from(localUiActionListeners)) {
    try {
      listener(actions);
      notified += 1;
    } catch {
      // Isolate individual listener errors.
    }
  }
  return notified;
}

/** Subscribe to tab-local UI actions (Undo responses, etc.). */
export function subscribeLocalUiActions(handler: LocalUiActionListener): () => void {
  localUiActionListeners.add(handler);
  return () => {
    localUiActionListeners.delete(handler);
  };
}
