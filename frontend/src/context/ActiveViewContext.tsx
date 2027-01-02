import {
  createContext,
  useContext,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  useSyncExternalStore,
  type ReactNode,
} from 'react';
import { useLocation } from 'react-router-dom';
import { SIDEBAR_STATE_CHANGED_EVENT, TOGGLE_SIDEBAR_EVENT } from '@/components/Sidebar';
import { useOptionalStage } from '@/context/StageContext';
import { useOptionalTheme } from '@/context/ThemeContext';
import { isPopoutSearch, useChatNav } from '@/lib/chatNav';
import { useLanguage } from '@/lib/i18n';
import { useSpeechPrefs } from '@/lib/speech';
import {
  normalizeStageTarget,
  routeToStageTarget,
  serializeStageToQuery,
  stageTargetLabel,
  type StageTarget,
} from '@/lib/stage';
import {
  currentViewport,
  type ActiveViewColorMode,
  type ActiveViewShellMode,
  type ActiveViewSnapshot,
  type ActiveViewStageSnapshot,
  type ActiveViewViewport,
} from '@/lib/uiActions';
import { CHILL_PATH, useShellMode } from '@/lib/uiMode';

export { routeToStageTarget };

export const ACTIVE_VIEW_STORAGE_KEY = 'cognitrix.activeView';
export const ACTIVE_VIEW_MIRROR_TTL_MS = 30 * 60 * 1000;
export const ACTIVE_VIEW_MIRROR_HEARTBEAT_MS = 5 * 60 * 1000;
const MIRROR_THROTTLE_MS = 500;
const SIDEBAR_COLLAPSED_KEY = 'sidebar.collapsed';
const RAIL_THREADS_PINNED_KEY = 'cognitrix.rail.threadsPinned';

export interface ActiveViewState {
  snapshot: ActiveViewSnapshot;
  summary: string;
  routeStageTarget: StageTarget | null;
}

export interface ActiveViewPublishOverride {
  /** Local-only readable label for the ⌘K pill (never written to snapshot or localStorage). */
  summary?: string | null;
  route?: string;
  stage?: ActiveViewStageSnapshot | null;
  session_id?: string | null;
  project_id?: string | null;
  sidebar_open?: boolean;
  routeStageTarget?: StageTarget | null;
}

const VALID_SHELL_MODES = new Set<ActiveViewShellMode>(['stage', 'classic']);
const VALID_COLOR_MODES = new Set<ActiveViewColorMode>(['light', 'dark', 'system']);
const VALID_VIEWPORTS = new Set<ActiveViewViewport>(['desktop', 'tablet', 'mobile']);

const isRecord = (v: unknown): v is Record<string, unknown> =>
  Boolean(v) && typeof v === 'object' && !Array.isArray(v);

const useIsomorphicLayoutEffect = typeof window !== 'undefined' ? useLayoutEffect : useEffect;

function cleanString(raw: unknown, maxLen = 128): string | undefined {
  if (typeof raw !== 'string') return undefined;
  const trimmed = raw.trim();
  if (!trimmed || trimmed.length > maxLen) return undefined;
  return trimmed;
}

function hasControlOrWs(value: string): boolean {
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code <= 0x1f || code === 0x7f) return true;
  }
  return /\s/.test(value);
}

function cleanRoute(raw: unknown): string | undefined {
  if (typeof raw !== 'string') return undefined;
  const trimmed = raw.trim();
  if (!trimmed || !trimmed.startsWith('/') || trimmed.startsWith('//')) return undefined;
  if (hasControlOrWs(trimmed)) return undefined;
  const pathOnly = trimmed.split('#', 1)[0].split('?', 1)[0];
  if (!pathOnly.startsWith('/') || pathOnly.startsWith('//') || pathOnly.includes('\\')) return undefined;
  return pathOnly.slice(0, 160);
}

function sanitizeStageSnapshot(raw: unknown): ActiveViewStageSnapshot | undefined {
  if (!isRecord(raw)) return undefined;
  const kind = cleanString(raw.kind, 32);
  if (!kind) return undefined;
  const id = cleanString(raw.id, 64);
  const section = cleanString(raw.section, 32);
  const tab = cleanString(raw.tab, 32);
  const subtab = cleanString(raw.subtab, 32);
  const mode = cleanString(raw.mode, 32);
  const focus = cleanString(raw.focus, 32);
  const filter = cleanString(raw.filter, 32);
  return {
    kind,
    ...(id ? { id } : {}),
    ...(section ? { section } : {}),
    ...(tab ? { tab } : {}),
    ...(subtab ? { subtab } : {}),
    ...(mode ? { mode } : {}),
    ...(focus ? { focus } : {}),
    ...(filter ? { filter } : {}),
  };
}

/** Sanitize any candidate snapshot into a strict `ActiveViewSnapshot` (never retains `summary` or arbitrary text). */
function sanitizeSnapshot(raw: unknown): ActiveViewSnapshot | null {
  if (!isRecord(raw)) return null;
  const route = cleanRoute(raw.route);
  if (!route) return null;

  const shellMode =
    typeof raw.shell_mode === 'string' && VALID_SHELL_MODES.has(raw.shell_mode as ActiveViewShellMode)
      ? (raw.shell_mode as ActiveViewShellMode)
      : undefined;
  const stage = sanitizeStageSnapshot(raw.stage);
  const colorMode =
    typeof raw.color_mode === 'string' && VALID_COLOR_MODES.has(raw.color_mode as ActiveViewColorMode)
      ? (raw.color_mode as ActiveViewColorMode)
      : undefined;
  const language = cleanString(raw.language, 16);
  const viewport =
    typeof raw.viewport === 'string' && VALID_VIEWPORTS.has(raw.viewport as ActiveViewViewport)
      ? (raw.viewport as ActiveViewViewport)
      : undefined;
  const voiceReadAloud = typeof raw.voice_read_aloud === 'boolean' ? raw.voice_read_aloud : undefined;
  const sidebarOpen = typeof raw.sidebar_open === 'boolean' ? raw.sidebar_open : undefined;
  const sessionId = cleanString(raw.session_id, 64);
  const projectId = cleanString(raw.project_id, 64);

  return {
    route,
    ...(shellMode ? { shell_mode: shellMode } : {}),
    ...(stage ? { stage } : {}),
    ...(colorMode ? { color_mode: colorMode } : {}),
    ...(language ? { language } : {}),
    ...(viewport ? { viewport } : {}),
    ...(voiceReadAloud !== undefined ? { voice_read_aloud: voiceReadAloud } : {}),
    ...(sidebarOpen !== undefined ? { sidebar_open: sidebarOpen } : {}),
    ...(sessionId ? { session_id: sessionId } : {}),
    ...(projectId ? { project_id: projectId } : {}),
  };
}

/** Convert a normalized Dynamic Stage target into a strict `ActiveViewStageSnapshot`. */
export function stageTargetToActiveViewStage(target: StageTarget): ActiveViewStageSnapshot {
  switch (target.kind) {
    case 'artifact':
      return { kind: 'artifact', id: target.id };
    case 'hosted_app':
      return {
        kind: 'hosted_app',
        ...(target.id ? { id: target.id } : {}),
        ...(target.tab ? { tab: target.tab } : {}),
      };
    case 'computer': {
      const id = target.deviceId ?? target.desktop;
      return id ? { kind: 'computer', id } : { kind: 'computer' };
    }
    case 'settings':
      return { kind: 'settings', section: target.section };
    case 'task':
      return {
        kind: 'task',
        ...(target.id ? { id: target.id } : {}),
        ...(target.filter ? { filter: target.filter } : {}),
      };
    case 'swarm':
      return target.id ? { kind: 'swarm', id: target.id } : { kind: 'swarm' };
    case 'project':
      return {
        kind: 'project',
        ...(target.id ? { id: target.id } : {}),
        ...(target.tab ? { tab: target.tab } : {}),
      };
    case 'inbox':
      return {
        kind: 'inbox',
        ...(target.itemId ? { id: target.itemId } : {}),
        ...(target.tab ? { tab: target.tab } : {}),
      };
    case 'usage':
      return target.focus ? { kind: 'usage', focus: target.focus } : { kind: 'usage' };
    case 'connections':
      return {
        kind: 'connections',
        ...(target.connectorId ? { id: target.connectorId } : {}),
        ...(target.subtab ? { subtab: target.subtab } : {}),
      };
    case 'agent':
      return {
        kind: 'agent',
        ...(target.id ? { id: target.id } : {}),
        ...(target.tab ? { tab: target.tab } : {}),
      };
    case 'meeting':
      return target.id ? { kind: 'meeting', id: target.id } : { kind: 'meeting' };
    case 'board': {
      const id = target.postId ?? target.boardKey;
      return id ? { kind: 'board', id } : { kind: 'board' };
    }
    case 'arena':
      return target.id ? { kind: 'arena', id: target.id } : { kind: 'arena' };
    case 'files':
      return {
        kind: 'files',
        mode: target.mode,
        ...(target.fileId ? { id: target.fileId } : {}),
      };
    case 'interactive':
      return { kind: 'interactive', id: target.cardId ?? target.uiBlockId };
  }
}

/** Serialize a Stage target (or raw target payload) into `/home` URL query params (`stage=...&stage_sub=...`). */
export function stageTargetToQueryParams(target: StageTarget): string;
export function stageTargetToQueryParams(target: StageTarget | Record<string, unknown>): string | null;
export function stageTargetToQueryParams(target: StageTarget | Record<string, unknown>): string | null {
  const normalized = normalizeStageTarget(target);
  if (!normalized) return null;
  const serialized = serializeStageToQuery(normalized);
  const params = new URLSearchParams();
  params.set('stage', serialized.stage);
  if (serialized.stage_sub) {
    params.set('stage_sub', serialized.stage_sub);
  }
  return params.toString();
}

/** Clear the mirrored main-window `ActiveViewSnapshot` from localStorage (e.g. on logout). */
export function clearMirroredActiveView(): void {
  if (typeof localStorage === 'undefined') return;
  try {
    localStorage.removeItem(ACTIVE_VIEW_STORAGE_KEY);
  } catch {
    /* storage blocked */
  }
}

/** Safely read and validate the mirrored main-window `ActiveViewSnapshot` from localStorage. */
export function readMirroredActiveView(now = Date.now()): ActiveViewSnapshot | null {
  if (typeof localStorage === 'undefined') return null;
  try {
    const raw = localStorage.getItem(ACTIVE_VIEW_STORAGE_KEY);
    if (!raw) return null;
    const parsed: unknown = JSON.parse(raw);
    if (!isRecord(parsed)) return null;
    const isEnvelope = 'view' in parsed && isRecord(parsed.view);
    const candidate = isEnvelope ? parsed.view : parsed;
    const stampedAt = isEnvelope ? parsed.updatedAt : parsed._mirrored_at;
    if (stampedAt !== undefined) {
      if (
        typeof stampedAt !== 'number' ||
        !Number.isFinite(stampedAt) ||
        now - stampedAt > ACTIVE_VIEW_MIRROR_TTL_MS
      ) {
        return null;
      }
    }
    return sanitizeSnapshot(candidate);
  } catch {
    return null;
  }
}

function readClassicSidebarOpen(): boolean {
  try {
    return localStorage.getItem(SIDEBAR_COLLAPSED_KEY) !== '1';
  } catch {
    return true;
  }
}

function readRailThreadsPinned(): boolean {
  try {
    return localStorage.getItem(RAIL_THREADS_PINNED_KEY) === '1';
  } catch {
    return false;
  }
}

function fallbackRouteSummary(pathname: string): string {
  const normalized = pathname.replace(/\/+$/, '') || '/';
  const root = normalized.split('/').filter(Boolean)[0]?.toLowerCase() ?? '';
  switch (root) {
    case '':
    case 'home':
    case 'chill':
      // i18n-ignore
      return 'Assistant';
    case 'dashboard':
      // i18n-ignore
      return 'Dashboard';
    case 'teams':
      // i18n-ignore
      return 'Teams';
    case 'payments':
      // i18n-ignore
      return 'Payments';
    case 'api-keys':
      // i18n-ignore
      return 'Developer Keys';
    case 'knowledge':
      // i18n-ignore
      return 'Knowledge';
    case 'quick':
      // i18n-ignore
      return 'Quick Ask';
    default:
      // i18n-ignore
      return 'Assistant';
  }
}

interface BaseViewInput {
  pathname: string;
  search: string;
  hash: string;
  shellMode: ActiveViewShellMode;
  stageOpen: boolean;
  stageTarget: StageTarget | null;
  colorMode?: ActiveViewColorMode;
  language: string;
  viewport: ActiveViewViewport;
  voiceReadAloud: boolean;
  sidebarOpen: boolean;
  activeChatId: string | null;
}

function computeState(
  base: BaseViewInput,
  overrides: Map<number, ActiveViewPublishOverride>,
): ActiveViewState {
  const onHome = base.pathname === '/home' || base.pathname === CHILL_PATH;
  const stageVisibleOnHome =
    base.pathname === '/home' &&
    base.shellMode === 'stage' &&
    !isPopoutSearch(base.search) &&
    base.stageOpen &&
    Boolean(base.stageTarget);
  const derivedRouteTarget = onHome
    ? null
    : routeToStageTarget(base.pathname, base.search, base.hash);

  let route = cleanRoute(base.pathname) ?? '/';
  let stage: ActiveViewStageSnapshot | undefined =
    stageVisibleOnHome && base.stageTarget
      ? stageTargetToActiveViewStage(base.stageTarget)
      : derivedRouteTarget
        ? stageTargetToActiveViewStage(derivedRouteTarget)
        : undefined;
  let routeStageTarget: StageTarget | null = derivedRouteTarget;
  let sidebarOpen = base.sidebarOpen;

  const urlChatId = onHome
    ? cleanString(new URLSearchParams(base.search).get('chat'), 64)
    : undefined;
  let sessionId: string | undefined = cleanString(base.activeChatId, 64) ?? urlChatId;

  let projectId: string | undefined =
    stageVisibleOnHome && base.stageTarget?.kind === 'project'
      ? base.stageTarget.id
      : derivedRouteTarget?.kind === 'project'
        ? derivedRouteTarget.id
        : undefined;

  let overrideSummary: string | null | undefined;
  let hasStageOverride = false;

  for (const patch of overrides.values()) {
    if (patch.route !== undefined) {
      const nextRoute = cleanRoute(patch.route);
      if (nextRoute) route = nextRoute;
    }
    if (patch.stage !== undefined) {
      hasStageOverride = true;
      stage = patch.stage === null ? undefined : sanitizeStageSnapshot(patch.stage);
    }
    if (patch.session_id !== undefined) {
      sessionId = patch.session_id === null ? undefined : cleanString(patch.session_id, 64);
    }
    if (patch.project_id !== undefined) {
      projectId = patch.project_id === null ? undefined : cleanString(patch.project_id, 64);
    }
    if (patch.sidebar_open !== undefined) {
      sidebarOpen = Boolean(patch.sidebar_open);
    }
    if (patch.routeStageTarget !== undefined) {
      routeStageTarget = patch.routeStageTarget;
      if (!onHome && !hasStageOverride) {
        stage = routeStageTarget ? stageTargetToActiveViewStage(routeStageTarget) : undefined;
      }
    }
    if (patch.summary !== undefined) {
      overrideSummary = patch.summary;
    }
  }

  const snapshot: ActiveViewSnapshot = {
    route,
    shell_mode: base.shellMode,
    ...(stage ? { stage } : {}),
    ...(base.colorMode ? { color_mode: base.colorMode } : {}),
    language: base.language,
    viewport: base.viewport,
    voice_read_aloud: base.voiceReadAloud,
    sidebar_open: sidebarOpen,
    ...(sessionId ? { session_id: sessionId } : {}),
    ...(projectId ? { project_id: projectId } : {}),
  };

  let summary = '';
  if (typeof overrideSummary === 'string' && overrideSummary.trim()) {
    summary = overrideSummary.trim();
  } else if (stageVisibleOnHome && base.stageTarget) {
    summary = stageTargetLabel(base.stageTarget);
  } else if (routeStageTarget) {
    summary = stageTargetLabel(routeStageTarget);
  } else {
    summary = fallbackRouteSummary(route);
  }

  return {
    snapshot,
    summary,
    routeStageTarget,
  };
}

class ActiveViewStore {
  private base: BaseViewInput;
  private overrides = new Map<number, ActiveViewPublishOverride>();
  private listeners = new Set<() => void>();
  private state: ActiveViewState;
  private stateKey: string;
  private nextPublisherId = 1;

  constructor(initialBase: BaseViewInput) {
    this.base = initialBase;
    this.state = computeState(this.base, this.overrides);
    this.stateKey = JSON.stringify(this.state);
  }

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };

  getSnapshot = (): ActiveViewState => this.state;

  allocatePublisherId = (): number => this.nextPublisherId++;

  setBase = (nextBase: BaseViewInput): void => {
    this.base = nextBase;
    this.recompute();
  };

  setOverride = (id: number, patch: ActiveViewPublishOverride | null | undefined): void => {
    if (!patch) {
      if (!this.overrides.has(id)) return;
      this.overrides.delete(id);
      this.recompute();
      return;
    }
    const prev = this.overrides.get(id);
    if (prev && JSON.stringify(prev) === JSON.stringify(patch)) return;
    this.overrides.set(id, patch);
    this.recompute();
  };

  removeOverride = (id: number): void => {
    if (!this.overrides.delete(id)) return;
    this.recompute();
  };

  private recompute(): void {
    const next = computeState(this.base, this.overrides);
    const nextKey = JSON.stringify(next);
    if (nextKey === this.stateKey) return;
    this.state = next;
    this.stateKey = nextKey;
    for (const listener of Array.from(this.listeners)) {
      listener();
    }
  }
}

const ActiveViewStoreContext = createContext<ActiveViewStore | null>(null);

const noopSubscribe = (): (() => void) => () => {};
const getNullSnapshot = (): ActiveViewState | null => null;

function writeMirroredSnapshot(snapshot: ActiveViewSnapshot): void {
  if (typeof localStorage === 'undefined') return;
  try {
    localStorage.setItem(
      ACTIVE_VIEW_STORAGE_KEY,
      JSON.stringify({ ...snapshot, _mirrored_at: Date.now() }),
    );
  } catch {
    /* storage blocked or quota exceeded */
  }
}

export function ActiveViewProvider({
  children,
  mirror = true,
}: {
  children: ReactNode;
  mirror?: boolean;
}) {
  const location = useLocation();
  const shellMode = useShellMode();
  const stage = useOptionalStage();
  const themeCtx = useOptionalTheme();
  const language = useLanguage();
  const speechPrefs = useSpeechPrefs();
  const chatNav = useChatNav();

  const [viewport, setViewport] = useState<ActiveViewViewport>(currentViewport);
  const [classicSidebarOpen, setClassicSidebarOpen] = useState<boolean>(readClassicSidebarOpen);
  const [railThreadsPinned, setRailThreadsPinned] = useState<boolean>(readRailThreadsPinned);

  useEffect(() => {
    if (typeof window === 'undefined') return;
    const onResize = () => {
      const next = currentViewport();
      setViewport((prev) => (prev === next ? prev : next));
    };
    const syncSidebarState = () => {
      setClassicSidebarOpen(readClassicSidebarOpen());
      setRailThreadsPinned(readRailThreadsPinned());
    };
    const onToggleSidebar = () => {
      // Sidebar writes localStorage in its own toggle listener; defer read to next microtask.
      queueMicrotask(syncSidebarState);
    };
    const onStorage = (event: StorageEvent) => {
      if (event.key === null || event.key === SIDEBAR_COLLAPSED_KEY) {
        setClassicSidebarOpen(readClassicSidebarOpen());
      }
      if (event.key === null || event.key === RAIL_THREADS_PINNED_KEY) {
        setRailThreadsPinned(readRailThreadsPinned());
      }
    };
    window.addEventListener('resize', onResize);
    window.addEventListener(TOGGLE_SIDEBAR_EVENT, onToggleSidebar);
    window.addEventListener(SIDEBAR_STATE_CHANGED_EVENT, syncSidebarState);
    window.addEventListener('storage', onStorage);
    return () => {
      window.removeEventListener('resize', onResize);
      window.removeEventListener(TOGGLE_SIDEBAR_EVENT, onToggleSidebar);
      window.removeEventListener(SIDEBAR_STATE_CHANGED_EVENT, syncSidebarState);
      window.removeEventListener('storage', onStorage);
    };
  }, []);

  const onHome = location.pathname === '/home' || location.pathname === CHILL_PATH;
  const stageVisibleOnHome =
    location.pathname === '/home' && shellMode === 'stage' && !isPopoutSearch(location.search);
  const stageOpen = stageVisibleOnHome && Boolean(stage?.isOpen && stage.activeTarget);
  const stageTarget = stageVisibleOnHome ? (stage?.activeTarget ?? null) : null;
  const sidebarOpen =
    shellMode === 'stage'
      ? onHome
        ? Boolean(
            stageOpen &&
              stageTarget?.kind === 'files' &&
              stageTarget.mode === 'inspector',
          )
        : railThreadsPinned
      : classicSidebarOpen;

  const baseInput: BaseViewInput = {
    pathname: location.pathname || '/',
    search: location.search,
    hash: location.hash,
    shellMode,
    stageOpen,
    stageTarget,
    colorMode: themeCtx?.mode,
    language,
    viewport,
    voiceReadAloud: speechPrefs.autoRead,
    sidebarOpen,
    activeChatId: chatNav.activeChatId,
  };

  const storeRef = useRef<ActiveViewStore | null>(null);
  if (!storeRef.current) {
    storeRef.current = new ActiveViewStore(baseInput);
  }
  const store = storeRef.current;

  useIsomorphicLayoutEffect(() => {
    store.setBase(baseInput);
  });

  // Mirror sanitized `snapshot` to localStorage[ACTIVE_VIEW_STORAGE_KEY]:
  // immediate on initial mount, throttled to 500ms on changes, periodically
  // refreshed via heartbeat while mounted, and cleaned up on unmount.
  useEffect(() => {
    if (!mirror || typeof window === 'undefined') return;
    let lastWriteAt = 0;
    let lastWrittenJson: string | null = null;
    let pending: { snapshot: ActiveViewSnapshot; json: string } | null = null;
    let timerId: number | null = null;

    const flush = (
      entry: { snapshot: ActiveViewSnapshot; json: string },
      force = false,
    ) => {
      if (!force && entry.json === lastWrittenJson) return;
      writeMirroredSnapshot(entry.snapshot);
      lastWrittenJson = entry.json;
      lastWriteAt = Date.now();
    };

    const serializeCurrent = (): { snapshot: ActiveViewSnapshot; json: string } | null => {
      const clean = sanitizeSnapshot(store.getSnapshot().snapshot);
      return clean ? { snapshot: clean, json: JSON.stringify(clean) } : null;
    };

    const refreshHeartbeat = () => {
      const current = serializeCurrent();
      if (!current) return;
      if (timerId !== null) {
        window.clearTimeout(timerId);
        timerId = null;
      }
      pending = null;
      flush(current, true);
    };

    const initial = serializeCurrent();
    if (initial) {
      flush(initial);
    }

    const scheduleMirror = () => {
      const next = serializeCurrent();
      if (!next || next.json === lastWrittenJson) {
        pending = null;
        return;
      }
      const now = Date.now();
      const elapsed = now - lastWriteAt;
      if (elapsed >= MIRROR_THROTTLE_MS) {
        if (timerId !== null) {
          window.clearTimeout(timerId);
          timerId = null;
        }
        pending = null;
        flush(next);
        return;
      }
      pending = next;
      if (timerId === null) {
        timerId = window.setTimeout(() => {
          timerId = null;
          if (pending !== null) {
            const toWrite = pending;
            pending = null;
            flush(toWrite);
          }
        }, Math.max(0, MIRROR_THROTTLE_MS - elapsed));
      }
    };

    const refreshIfStale = () => {
      if (Date.now() - lastWriteAt >= ACTIVE_VIEW_MIRROR_HEARTBEAT_MS) {
        refreshHeartbeat();
      }
    };

    const onVisibilityChange = () => {
      if (typeof document !== 'undefined' && document.visibilityState === 'visible') {
        refreshIfStale();
      }
    };

    const onFocus = () => {
      refreshIfStale();
    };

    const heartbeatId = window.setInterval(refreshHeartbeat, ACTIVE_VIEW_MIRROR_HEARTBEAT_MS);
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', onVisibilityChange);
    }
    window.addEventListener('focus', onFocus);

    const unsubscribe = store.subscribe(scheduleMirror);
    return () => {
      unsubscribe();
      window.clearInterval(heartbeatId);
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', onVisibilityChange);
      }
      window.removeEventListener('focus', onFocus);
      pending = null;
      if (timerId !== null) {
        window.clearTimeout(timerId);
        timerId = null;
      }
    };
  }, [mirror, store]);

  return (
    <ActiveViewStoreContext.Provider value={store}>
      {children}
    </ActiveViewStoreContext.Provider>
  );
}

/** Subscribe to the current active view state, or return `null` outside `ActiveViewProvider`. */
export function useOptionalActiveView(): ActiveViewState | null {
  const store = useContext(ActiveViewStoreContext);
  return useSyncExternalStore(
    store ? store.subscribe : noopSubscribe,
    store ? store.getSnapshot : getNullSnapshot,
    store ? store.getSnapshot : getNullSnapshot,
  );
}

/** Subscribe to the current active view state; throws if called outside `ActiveViewProvider`. */
export function useActiveView(): ActiveViewState {
  const state = useOptionalActiveView();
  if (!state) {
    throw new Error('useActiveView must be used within ActiveViewProvider');
  }
  return state;
}

/** Publish route- or view-specific active view overrides while mounted; cleans up on unmount. */
export function usePublishViewContext(override: ActiveViewPublishOverride | null | undefined): void {
  const store = useContext(ActiveViewStoreContext);
  const idRef = useRef<number | null>(null);
  if (store && idRef.current === null) {
    idRef.current = store.allocatePublisherId();
  }

  const serialized = override ? JSON.stringify(override) : '';
  const latestOverrideRef = useRef(override);
  latestOverrideRef.current = override;

  useEffect(() => {
    if (!store || idRef.current === null) return;
    store.setOverride(idRef.current, latestOverrideRef.current);
  }, [store, serialized]);

  useEffect(() => {
    return () => {
      if (store && idRef.current !== null) {
        store.removeOverride(idRef.current);
      }
    };
  }, [store]);
}
