import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useReducer,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import {
  normalizeStageTarget,
  parseStageFromSearch,
  serializeStageToQuery,
  stageTargetKey,
  stageTargetLabel,
  stageTargetToCanonicalRoute,
  type StageKind,
  type StageTarget,
} from '@/lib/stage';

export type StageDesktopMode = 'closed' | 'open' | 'expanded';
export type StageMobileState = 'closed' | 'peek' | 'full';

export const MAX_STAGE_TABS = 8;
export const MAX_STAGE_HISTORY = 30;
export const STAGE_WIDTH_STORAGE_KEY = 'cognitrix.stage.width';
export const MIN_STAGE_WIDTH = 380;

const RAIL_WIDTH = 52;
const MOBILE_BREAKPOINT = 768;
const DESKTOP_BREAKPOINT = 1024;
const NON_KEYBOARD_INPUT_TYPES = new Set([
  'button',
  'checkbox',
  'color',
  'file',
  'hidden',
  'image',
  'radio',
  'range',
  'reset',
  'submit',
]);

export interface StageTab {
  key: string;
  target: StageTarget;
  label: string;
  pinned: boolean;
  openedAt: number;
  lastAccessedAt: number;
  syncedByAssistantAt?: number;
}

export interface StageChatAgentRef {
  id: string;
  name?: string;
  [key: string]: unknown;
}

export interface StageChatSlots {
  sessionId?: string | null;
  loadingHistory?: boolean;
  agentId?: string | null;
  agents?: StageChatAgentRef[];
  onQuoteFromFile?: (quote: string, file?: { id?: string; path?: string; name?: string }) => void;
  onSendMessage?: (text: string) => void;
  renderInspector?: (target: Extract<StageTarget, { kind: 'files' }>) => ReactNode;
  renderComputer?: (target: Extract<StageTarget, { kind: 'computer' }>) => ReactNode;
  renderChanges?: (target: Extract<StageTarget, { kind: 'files' }>) => ReactNode;
  renderFile?: (target: Extract<StageTarget, { kind: 'files' }>) => ReactNode;
  renderAppView?: (target: Extract<StageTarget, { kind: 'hosted_app' }>) => ReactNode;
  renderArtifact?: (target: Extract<StageTarget, { kind: 'artifact' }>) => ReactNode;
}

export interface StageOpenOptions {
  expanded?: boolean;
  focus?: boolean;
  source?: 'user' | 'assistant';
  mobileState?: 'peek' | 'full';
}

export interface StageCloseFilter {
  kind?: StageKind | null;
  id?: string | null;
}

export interface StageContextValue {
  tabs: StageTab[];
  activeKey: string | null;
  activeTab: StageTab | null;
  activeTarget: StageTarget | null;
  desktopMode: StageDesktopMode;
  mobileState: StageMobileState;
  isOpen: boolean;
  isMobileViewport: boolean;
  isTabletViewport: boolean;
  stageWidth: number | null;
  syncedByAssistantAt: number | null;
  canGoBack: boolean;
  canGoForward: boolean;
  chatSlots: StageChatSlots | null;
  openStage: (rawTarget: StageTarget | Record<string, unknown>, opts?: StageOpenOptions) => StageTarget | null;
  closeStage: (filter?: StageCloseFilter) => void;
  closeTab: (key: string) => void;
  togglePin: (key: string) => void;
  selectTab: (key: string) => void;
  goBack: () => void;
  goForward: () => void;
  toggleExpand: () => void;
  toggleStage: () => void;
  setMobileState: (state: StageMobileState) => void;
  setStageWidth: (px: number) => void;
  popOutActiveTab: () => boolean;
  registerChatSlots: (slots: StageChatSlots | null) => () => void;
}

export interface StageProviderProps {
  children: ReactNode;
  /** Disable shallow `?stage=` URL synchronization (e.g. `?popout=1` windows). */
  disabled?: boolean;
}

interface StageState {
  tabs: StageTab[];
  activeKey: string | null;
  desktopMode: StageDesktopMode;
  mobileState: StageMobileState;
  backStack: StageTarget[];
  forwardStack: StageTarget[];
  syncedByAssistantAt: number | null;
  lastClosedTarget: StageTarget | null;
  accessSeq: number;
  tabAccessOrder: Record<string, number>;
}

type StageAction =
  | { type: 'open'; target: StageTarget; opts?: StageOpenOptions; now: number }
  | { type: 'close'; filter?: StageCloseFilter }
  | { type: 'close_tab'; key: string }
  | { type: 'toggle_pin'; key: string }
  | { type: 'select_tab'; key: string; now: number }
  | { type: 'go_back'; now: number }
  | { type: 'go_forward'; now: number }
  | { type: 'toggle_expand'; now: number }
  | { type: 'toggle_stage'; isMobile: boolean; now: number }
  | { type: 'set_mobile_state'; state: StageMobileState; now: number }
  | { type: 'promote_mobile_peek' }
  | { type: 'pop_out'; key: string };

const StageContext = createContext<StageContextValue | null>(null);

function getViewportFlags(): { isMobile: boolean; isTablet: boolean; width: number } {
  if (typeof window === 'undefined' || typeof window.innerWidth !== 'number') {
    return { isMobile: false, isTablet: false, width: DESKTOP_BREAKPOINT };
  }
  const w = window.innerWidth;
  return {
    isMobile: w < MOBILE_BREAKPOINT,
    isTablet: w >= MOBILE_BREAKPOINT && w < DESKTOP_BREAKPOINT,
    width: w,
  };
}

function clampStageWidth(px: number, viewportWidth?: number): number {
  if (!Number.isFinite(px)) return MIN_STAGE_WIDTH;
  const rounded = Math.round(px);
  const w =
    typeof viewportWidth === 'number' && Number.isFinite(viewportWidth)
      ? viewportWidth
      : typeof window !== 'undefined' && typeof window.innerWidth === 'number'
        ? window.innerWidth
        : undefined;
  if (typeof w === 'number' && w >= DESKTOP_BREAKPOINT) {
    const max = Math.max(MIN_STAGE_WIDTH, w - RAIL_WIDTH - MIN_STAGE_WIDTH);
    return Math.max(MIN_STAGE_WIDTH, Math.min(max, rounded));
  }
  return Math.max(MIN_STAGE_WIDTH, rounded);
}

function readStoredStageWidth(): number | null {
  try {
    const raw = localStorage.getItem(STAGE_WIDTH_STORAGE_KEY);
    if (!raw) return null;
    const parsed = Number(raw);
    if (!Number.isFinite(parsed) || parsed <= 0) return null;
    return Math.max(MIN_STAGE_WIDTH, Math.round(parsed));
  } catch {
    return null;
  }
}

function writeStoredStageWidth(px: number): void {
  try {
    localStorage.setItem(STAGE_WIDTH_STORAGE_KEY, String(px));
  } catch {
    /* not remembered */
  }
}

function targetEntityId(target: StageTarget): string | undefined {
  switch (target.kind) {
    case 'artifact':
    case 'hosted_app':
    case 'task':
    case 'swarm':
    case 'project':
    case 'agent':
    case 'meeting':
    case 'arena':
      return target.id;
    case 'computer':
      return target.deviceId ?? target.desktop;
    case 'settings':
      return target.section;
    case 'inbox':
      return target.itemId;
    case 'connections':
      return target.connectorId;
    case 'board':
      return target.postId ?? target.boardKey;
    case 'files':
      return target.fileId ?? target.path;
    case 'usage':
      return target.focus;
    case 'interactive':
      return target.cardId ?? target.uiBlockId;
  }
}

function sameSerializedTarget(a: StageTarget, b: StageTarget): boolean {
  const sa = serializeStageToQuery(a);
  const sb = serializeStageToQuery(b);
  return sa.stage === sb.stage && (sa.stage_sub ?? '') === (sb.stage_sub ?? '');
}

function pushHistory(stack: StageTarget[], target: StageTarget): StageTarget[] {
  const next = [...stack, target];
  return next.length > MAX_STAGE_HISTORY ? next.slice(next.length - MAX_STAGE_HISTORY) : next;
}

function pickMostRecentTab(tabs: StageTab[], order: Record<string, number>): StageTab | null {
  if (tabs.length === 0) return null;
  return tabs.reduce((best, cur) => {
    const bestOrder = order[best.key] ?? 0;
    const curOrder = order[cur.key] ?? 0;
    if (curOrder !== bestOrder) return curOrder > bestOrder ? cur : best;
    return cur.lastAccessedAt >= best.lastAccessedAt ? cur : best;
  });
}

function findEvictionIndex(
  tabs: StageTab[],
  activeKey: string | null,
  order: Record<string, number>,
): number {
  let candidateIdx = -1;
  for (let i = 0; i < tabs.length; i += 1) {
    const tab = tabs[i];
    if (tab.pinned || tab.key === activeKey) continue;
    if (candidateIdx === -1) {
      candidateIdx = i;
      continue;
    }
    const cand = tabs[candidateIdx];
    const tabOrd = order[tab.key] ?? 0;
    const candOrd = order[cand.key] ?? 0;
    if (
      tabOrd < candOrd ||
      (tabOrd === candOrd && tab.lastAccessedAt < cand.lastAccessedAt) ||
      (tabOrd === candOrd && tab.lastAccessedAt === cand.lastAccessedAt && tab.openedAt < cand.openedAt)
    ) {
      candidateIdx = i;
    }
  }
  if (candidateIdx !== -1) return candidateIdx;

  // All non-active tabs are pinned; evict the active tab only if it is unpinned.
  const activeIdx = tabs.findIndex((t) => t.key === activeKey && !t.pinned);
  return activeIdx;
}

function activateTargetOnTabs(
  tabs: StageTab[],
  activeKey: string | null,
  target: StageTarget,
  now: number,
  source: 'user' | 'assistant',
  order: Record<string, number>,
  nextSeq: number,
): { tabs: StageTab[]; activeKey: string; tabAccessOrder: Record<string, number>; refused: boolean } {
  const key = stageTargetKey(target);
  const label = stageTargetLabel(target);
  const existingIdx = tabs.findIndex((t) => t.key === key);

  if (existingIdx !== -1) {
    const existing = tabs[existingIdx];
    const nextTabs = tabs.slice();
    if (existing.pinned) {
      // Pinned tabs are never overwritten by incoming openStage calls.
      nextTabs[existingIdx] = {
        ...existing,
        lastAccessedAt: now,
      };
    } else {
      nextTabs[existingIdx] = {
        ...existing,
        target,
        label,
        lastAccessedAt: now,
        ...(source === 'assistant' ? { syncedByAssistantAt: now } : {}),
      };
    }
    return {
      tabs: nextTabs,
      activeKey: key,
      tabAccessOrder: { ...order, [key]: nextSeq },
      refused: false,
    };
  }

  let baseTabs = tabs;
  const nextOrder = { ...order };
  if (tabs.length >= MAX_STAGE_TABS) {
    const evictIdx = findEvictionIndex(tabs, activeKey, order);
    if (evictIdx === -1) {
      return {
        tabs,
        activeKey: activeKey ?? tabs[0]?.key ?? '',
        tabAccessOrder: order,
        refused: true,
      };
    }
    delete nextOrder[tabs[evictIdx].key];
    baseTabs = tabs.filter((_, idx) => idx !== evictIdx);
  }

  const nextTab: StageTab = {
    key,
    target,
    label,
    pinned: false,
    openedAt: now,
    lastAccessedAt: now,
    ...(source === 'assistant' ? { syncedByAssistantAt: now } : {}),
  };
  nextOrder[key] = nextSeq;
  return {
    tabs: [...baseTabs, nextTab],
    activeKey: key,
    tabAccessOrder: nextOrder,
    refused: false,
  };
}

function stageReducer(state: StageState, action: StageAction): StageState {
  switch (action.type) {
    case 'open': {
      const { target, opts, now } = action;
      const source = opts?.source ?? 'user';
      const prevActiveTab = state.tabs.find((t) => t.key === state.activeKey) ?? null;

      const nextSeq = state.accessSeq + 1;
      const { tabs: nextTabs, activeKey: nextActiveKey, tabAccessOrder, refused } = activateTargetOnTabs(
        state.tabs,
        state.activeKey,
        target,
        now,
        source,
        state.tabAccessOrder,
        nextSeq,
      );
      if (refused) {
        return state;
      }

      const nextActiveTab = nextTabs.find((t) => t.key === nextActiveKey) ?? null;
      let nextBack = state.backStack;
      let nextForward = state.forwardStack;
      if (
        prevActiveTab &&
        state.desktopMode !== 'closed' &&
        nextActiveTab &&
        (prevActiveTab.key !== nextActiveTab.key || !sameSerializedTarget(prevActiveTab.target, nextActiveTab.target))
      ) {
        nextBack = pushHistory(state.backStack, prevActiveTab.target);
        nextForward = [];
      }

      let nextDesktopMode: StageDesktopMode;
      if (opts?.expanded === true) {
        nextDesktopMode = 'expanded';
      } else if (source === 'assistant') {
        nextDesktopMode = 'open';
      } else if (opts?.expanded === false) {
        nextDesktopMode = 'open';
      } else {
        nextDesktopMode = state.desktopMode === 'expanded' ? 'expanded' : 'open';
      }

      const nextMobileState: StageMobileState =
        opts?.mobileState ?? (source === 'assistant' ? 'peek' : 'full');

      return {
        ...state,
        tabs: nextTabs,
        activeKey: nextActiveKey,
        desktopMode: nextDesktopMode,
        mobileState: nextMobileState,
        backStack: nextBack,
        forwardStack: nextForward,
        syncedByAssistantAt: source === 'assistant' ? now : null,
        accessSeq: nextSeq,
        tabAccessOrder,
      };
    }

    case 'close': {
      const filter = action.filter;
      const hasKindFilter = Boolean(filter?.kind);
      const hasIdFilter = Boolean(filter?.id);

      if (hasKindFilter || hasIdFilter) {
        const matches = (tab: StageTab): boolean => {
          if (hasKindFilter && tab.target.kind !== filter?.kind) return false;
          if (hasIdFilter && targetEntityId(tab.target) !== filter?.id) return false;
          return true;
        };

        const activeTab = state.tabs.find((t) => t.key === state.activeKey) ?? null;
        const activeMatched = Boolean(activeTab && matches(activeTab));

        // Pinned tabs always survive closeStage().
        const nextTabs = state.tabs.filter((t) => t.pinned || !matches(t));
        const activeRemoved = Boolean(activeTab && !nextTabs.some((t) => t.key === activeTab.key));

        if (!activeMatched && nextTabs.length === state.tabs.length) {
          return state;
        }

        if (activeRemoved) {
          const fallback = pickMostRecentTab(nextTabs, state.tabAccessOrder);
          if (!fallback) {
            return {
              ...state,
              tabs: [],
              activeKey: null,
              desktopMode: 'closed',
              mobileState: 'closed',
              syncedByAssistantAt: null,
              lastClosedTarget: activeTab?.target ?? state.lastClosedTarget,
            };
          }
          return {
            ...state,
            tabs: nextTabs,
            activeKey: fallback.key,
            syncedByAssistantAt: null,
            lastClosedTarget: activeTab?.target ?? state.lastClosedTarget,
          };
        }

        if (activeMatched) {
          // Active tab matched and is pinned: close the stage while retaining the pinned tab.
          return {
            ...state,
            tabs: nextTabs,
            desktopMode: 'closed',
            mobileState: 'closed',
            syncedByAssistantAt: null,
          };
        }

        return {
          ...state,
          tabs: nextTabs,
        };
      }

      // Unfiltered closeStage(): keep pinned tabs in memory and close the Stage pane/sheet.
      const prevActiveTab = state.tabs.find((t) => t.key === state.activeKey) ?? null;
      const pinnedTabs = state.tabs.filter((t) => t.pinned);
      const nextActiveKey =
        pinnedTabs.find((t) => t.key === state.activeKey)?.key ??
        pickMostRecentTab(pinnedTabs, state.tabAccessOrder)?.key ??
        null;

      return {
        ...state,
        tabs: pinnedTabs,
        activeKey: nextActiveKey,
        desktopMode: 'closed',
        mobileState: 'closed',
        syncedByAssistantAt: null,
        lastClosedTarget: prevActiveTab?.target ?? state.lastClosedTarget,
      };
    }

    case 'close_tab': {
      const removed = state.tabs.find((t) => t.key === action.key);
      if (!removed) return state;
      const nextTabs = state.tabs.filter((t) => t.key !== action.key);
      if (nextTabs.length === 0) {
        return {
          ...state,
          tabs: [],
          activeKey: null,
          desktopMode: 'closed',
          mobileState: 'closed',
          syncedByAssistantAt: null,
          lastClosedTarget: removed.target,
        };
      }
      const nextActiveKey =
        state.activeKey === action.key
          ? (pickMostRecentTab(nextTabs, state.tabAccessOrder)?.key ?? nextTabs[0].key)
          : state.activeKey;
      return {
        ...state,
        tabs: nextTabs,
        activeKey: nextActiveKey,
        lastClosedTarget: removed.target,
      };
    }

    case 'toggle_pin': {
      const idx = state.tabs.findIndex((t) => t.key === action.key);
      if (idx === -1) return state;
      const nextTabs = state.tabs.slice();
      nextTabs[idx] = { ...nextTabs[idx], pinned: !nextTabs[idx].pinned };
      return { ...state, tabs: nextTabs };
    }

    case 'select_tab': {
      const idx = state.tabs.findIndex((t) => t.key === action.key);
      if (idx === -1) return state;
      const prevActiveTab = state.tabs.find((t) => t.key === state.activeKey) ?? null;
      const nextTabs = state.tabs.slice();
      nextTabs[idx] = { ...nextTabs[idx], lastAccessedAt: action.now };

      let nextBack = state.backStack;
      let nextForward = state.forwardStack;
      if (prevActiveTab && state.desktopMode !== 'closed' && prevActiveTab.key !== action.key) {
        nextBack = pushHistory(state.backStack, prevActiveTab.target);
        nextForward = [];
      }

      const nextSeq = state.accessSeq + 1;
      return {
        ...state,
        tabs: nextTabs,
        activeKey: action.key,
        desktopMode: state.desktopMode === 'closed' ? 'open' : state.desktopMode,
        mobileState: state.mobileState === 'closed' ? 'full' : state.mobileState,
        backStack: nextBack,
        forwardStack: nextForward,
        syncedByAssistantAt: null,
        accessSeq: nextSeq,
        tabAccessOrder: { ...state.tabAccessOrder, [action.key]: nextSeq },
      };
    }

    case 'go_back': {
      if (state.backStack.length === 0) return state;
      const target = state.backStack[state.backStack.length - 1];
      const nextBack = state.backStack.slice(0, -1);
      const prevActiveTab = state.tabs.find((t) => t.key === state.activeKey) ?? null;
      const nextForward = prevActiveTab
        ? pushHistory(state.forwardStack, prevActiveTab.target)
        : state.forwardStack;

      const nextSeq = state.accessSeq + 1;
      const { tabs: nextTabs, activeKey: nextActiveKey, tabAccessOrder, refused } = activateTargetOnTabs(
        state.tabs,
        state.activeKey,
        target,
        action.now,
        'user',
        state.tabAccessOrder,
        nextSeq,
      );
      if (refused) return state;

      return {
        ...state,
        tabs: nextTabs,
        activeKey: nextActiveKey,
        desktopMode: state.desktopMode === 'closed' ? 'open' : state.desktopMode,
        mobileState: state.mobileState === 'closed' ? 'full' : state.mobileState,
        backStack: nextBack,
        forwardStack: nextForward,
        syncedByAssistantAt: null,
        accessSeq: nextSeq,
        tabAccessOrder,
      };
    }

    case 'go_forward': {
      if (state.forwardStack.length === 0) return state;
      const target = state.forwardStack[state.forwardStack.length - 1];
      const nextForward = state.forwardStack.slice(0, -1);
      const prevActiveTab = state.tabs.find((t) => t.key === state.activeKey) ?? null;
      const nextBack = prevActiveTab
        ? pushHistory(state.backStack, prevActiveTab.target)
        : state.backStack;

      const nextSeq = state.accessSeq + 1;
      const { tabs: nextTabs, activeKey: nextActiveKey, tabAccessOrder, refused } = activateTargetOnTabs(
        state.tabs,
        state.activeKey,
        target,
        action.now,
        'user',
        state.tabAccessOrder,
        nextSeq,
      );
      if (refused) return state;

      return {
        ...state,
        tabs: nextTabs,
        activeKey: nextActiveKey,
        desktopMode: state.desktopMode === 'closed' ? 'open' : state.desktopMode,
        mobileState: state.mobileState === 'closed' ? 'full' : state.mobileState,
        backStack: nextBack,
        forwardStack: nextForward,
        syncedByAssistantAt: null,
        accessSeq: nextSeq,
        tabAccessOrder,
      };
    }

    case 'toggle_expand': {
      if (state.desktopMode === 'expanded') {
        return { ...state, desktopMode: 'open' };
      }
      if (state.desktopMode === 'open') {
        return { ...state, desktopMode: 'expanded' };
      }
      // Stage is closed: restore active/pinned tab or lastClosedTarget into expanded mode.
      if (state.tabs.length > 0) {
        const targetTab =
          state.tabs.find((t) => t.key === state.activeKey) ??
          pickMostRecentTab(state.tabs, state.tabAccessOrder);
        return {
          ...state,
          activeKey: targetTab?.key ?? null,
          desktopMode: 'expanded',
          mobileState: 'full',
        };
      }
      if (state.lastClosedTarget) {
        return stageReducer(state, {
          type: 'open',
          target: state.lastClosedTarget,
          opts: { expanded: true, source: 'user' },
          now: action.now,
        });
      }
      return state;
    }

    case 'toggle_stage': {
      const currentlyOpen = action.isMobile
        ? state.mobileState !== 'closed'
        : state.desktopMode !== 'closed';
      if (currentlyOpen) {
        return stageReducer(state, { type: 'close' });
      }
      if (state.tabs.length > 0) {
        const restoreTab =
          state.tabs.find((t) => t.key === state.activeKey) ??
          pickMostRecentTab(state.tabs, state.tabAccessOrder);
        return {
          ...state,
          activeKey: restoreTab?.key ?? null,
          desktopMode: 'open',
          mobileState: 'full',
        };
      }
      const fallbackTarget: StageTarget = state.lastClosedTarget ?? {
        kind: 'files',
        mode: 'inspector',
      };
      return stageReducer(state, {
        type: 'open',
        target: fallbackTarget,
        opts: { source: 'user', mobileState: 'full' },
        now: action.now,
      });
    }

    case 'set_mobile_state': {
      if (action.state === 'closed') {
        return {
          ...state,
          mobileState: 'closed',
          desktopMode: 'closed',
        };
      }
      if (state.tabs.length > 0) {
        const restoreTab =
          state.tabs.find((t) => t.key === state.activeKey) ??
          pickMostRecentTab(state.tabs, state.tabAccessOrder);
        return {
          ...state,
          activeKey: restoreTab?.key ?? null,
          desktopMode: state.desktopMode === 'closed' ? 'open' : state.desktopMode,
          mobileState: action.state,
        };
      }
      const fallbackTarget: StageTarget = state.lastClosedTarget ?? {
        kind: 'files',
        mode: 'inspector',
      };
      return stageReducer(state, {
        type: 'open',
        target: fallbackTarget,
        opts: { source: 'user', mobileState: action.state },
        now: action.now,
      });
    }

    case 'promote_mobile_peek': {
      if (state.mobileState !== 'peek') return state;
      return { ...state, mobileState: 'full' };
    }

    case 'pop_out': {
      const nextTabs = state.tabs.filter((t) => t.pinned && t.key !== action.key);
      const nextActiveKey = pickMostRecentTab(nextTabs, state.tabAccessOrder)?.key ?? null;
      return {
        ...state,
        tabs: nextTabs,
        activeKey: nextActiveKey,
        desktopMode: 'closed',
        mobileState: 'closed',
        syncedByAssistantAt: null,
      };
    }
  }
}

function createInitialState(pathname: string, search: string, disabled: boolean): StageState {
  const base: StageState = {
    tabs: [],
    activeKey: null,
    desktopMode: 'closed',
    mobileState: 'closed',
    backStack: [],
    forwardStack: [],
    syncedByAssistantAt: null,
    lastClosedTarget: null,
    accessSeq: 0,
    tabAccessOrder: {},
  };

  if (disabled || pathname !== '/home') return base;
  const parsed = parseStageFromSearch(search);
  if (!parsed.target) return base;

  const now = Date.now();
  const key = stageTargetKey(parsed.target);
  return {
    ...base,
    tabs: [
      {
        key,
        target: parsed.target,
        label: stageTargetLabel(parsed.target),
        pinned: false,
        openedAt: now,
        lastAccessedAt: now,
      },
    ],
    activeKey: key,
    desktopMode: 'open',
    mobileState: 'full',
    accessSeq: 1,
    tabAccessOrder: { [key]: 1 },
  };
}

function isStageSheetTextInput(el: Element | null): boolean {
  if (!el || !(el instanceof HTMLElement)) return false;
  if (!el.closest('[data-stage-sheet="true"]')) return false;
  const tag = el.tagName.toLowerCase();
  if (tag === 'textarea' || tag === 'select') return true;
  if (tag === 'input') {
    const type = ((el as HTMLInputElement).type || 'text').toLowerCase();
    return !NON_KEYBOARD_INPUT_TYPES.has(type);
  }
  return el.isContentEditable || el.getAttribute('contenteditable') === 'true';
}

export function StageProvider({ children, disabled = false }: StageProviderProps) {
  const location = useLocation();
  const navigate = useNavigate();

  const [state, dispatch] = useReducer(
    stageReducer,
    undefined,
    () => createInitialState(location.pathname, location.search, disabled),
  );
  const [viewport, setViewport] = useState(getViewportFlags);
  const [rawStageWidth, setStageWidthState] = useState<number | null>(readStoredStageWidth);
  const stageWidth = useMemo(
    () => (rawStageWidth === null ? null : clampStageWidth(rawStageWidth, viewport.width)),
    [rawStageWidth, viewport.width],
  );
  const [chatSlots, setChatSlots] = useState<StageChatSlots | null>(null);

  const stateRef = useRef(state);
  stateRef.current = state;
  const viewportRef = useRef(viewport);
  viewportRef.current = viewport;
  const slotTokenRef = useRef(0);

  // Track the last search string written by Stage -> URL sync so we never loop.
  const lastSyncedSearchRef = useRef<string | null>(
    !disabled && location.pathname === '/home' ? location.search : null,
  );
  const prevPathnameRef = useRef(location.pathname);
  const prevSearchRef = useRef(location.search);
  // Suppresses `/home` URL cleanup while a `popOutActiveTab()` navigation is in flight
  // (critical under React Router `v7_startTransition: true`).
  const pendingPopOutRef = useRef<string | null>(null);

  // Responsive viewport listener (also re-clamps Stage width when desktop viewport shrinks).
  useEffect(() => {
    if (typeof window === 'undefined') return;
    const onResize = () => {
      const next = getViewportFlags();
      setViewport((prev) =>
        prev.isMobile === next.isMobile &&
        prev.isTablet === next.isTablet &&
        prev.width === next.width
          ? prev
          : next,
      );
    };
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);

  // Promote mobile 'peek' -> 'full' when focusing a keyboard input inside [data-stage-sheet="true"].
  useEffect(() => {
    if (!viewport.isMobile || state.mobileState !== 'peek') return;
    if (typeof window === 'undefined' || typeof document === 'undefined') return;

    const promoteIfFocusedInSheet = () => {
      if (isStageSheetTextInput(document.activeElement)) {
        dispatch({ type: 'promote_mobile_peek' });
      }
    };
    const onFocusIn = (event: FocusEvent) => {
      if (isStageSheetTextInput(event.target instanceof Element ? event.target : document.activeElement)) {
        dispatch({ type: 'promote_mobile_peek' });
      }
    };

    const vv = window.visualViewport;
    vv?.addEventListener('resize', promoteIfFocusedInSheet);
    document.addEventListener('focusin', onFocusIn);
    return () => {
      vv?.removeEventListener('resize', promoteIfFocusedInSheet);
      document.removeEventListener('focusin', onFocusIn);
    };
  }, [viewport.isMobile, state.mobileState]);

  const activeTab = useMemo(
    () => state.tabs.find((t) => t.key === state.activeKey) ?? null,
    [state.tabs, state.activeKey],
  );
  const activeTarget = activeTab?.target ?? null;
  const isOpen = viewport.isMobile ? state.mobileState !== 'closed' : state.desktopMode !== 'closed';

  // Shallow `?stage=` URL synchronization on `/home` (always replace: true).
  useEffect(() => {
    if (disabled) return;
    const onHome = location.pathname === '/home';
    const pathChanged = prevPathnameRef.current !== location.pathname;
    const searchChanged = prevSearchRef.current !== location.search;
    prevPathnameRef.current = location.pathname;
    prevSearchRef.current = location.search;

    if (!onHome) {
      pendingPopOutRef.current = null;
      lastSyncedSearchRef.current = null;
      return;
    }

    if (pendingPopOutRef.current !== null) {
      return;
    }

    const parsed = parseStageFromSearch(location.search);

    // 1. Strip malformed `?stage=` / orphan `?stage_sub=` params immediately.
    if (parsed.malformed) {
      const params = new URLSearchParams(location.search);
      params.delete('stage');
      params.delete('stage_sub');
      const cleaned = params.toString();
      const nextSearch = cleaned ? `?${cleaned}` : '';
      lastSyncedSearchRef.current = nextSearch;
      if (nextSearch !== location.search) {
        navigate(
          { pathname: location.pathname, search: nextSearch, hash: location.hash },
          { replace: true },
        );
      }
      return;
    }

    // 2. External URL navigation into `/home?stage=...` -> hydrate Stage state.
    const isExternalUrlChange =
      (pathChanged || searchChanged) && location.search !== lastSyncedSearchRef.current;
    if (isExternalUrlChange && parsed.hasParam && parsed.target) {
      lastSyncedSearchRef.current = location.search;
      const curActive = stateRef.current.tabs.find((t) => t.key === stateRef.current.activeKey);
      const curOpen = viewportRef.current.isMobile
        ? stateRef.current.mobileState !== 'closed'
        : stateRef.current.desktopMode !== 'closed';
      if (!curOpen || !curActive || !sameSerializedTarget(curActive.target, parsed.target)) {
        dispatch({ type: 'open', target: parsed.target, opts: { source: 'user' }, now: Date.now() });
      }
      return;
    }

    // 3. Stage state -> shallow URL query sync on `/home`.
    const params = new URLSearchParams(location.search);
    if (isOpen && activeTarget) {
      const serialized = serializeStageToQuery(activeTarget);
      params.set('stage', serialized.stage);
      if (serialized.stage_sub) {
        params.set('stage_sub', serialized.stage_sub);
      } else {
        params.delete('stage_sub');
      }
    } else {
      params.delete('stage');
      params.delete('stage_sub');
    }

    const qs = params.toString();
    const nextSearch = qs ? `?${qs}` : '';
    if (nextSearch !== location.search) {
      lastSyncedSearchRef.current = nextSearch;
      navigate(
        { pathname: location.pathname, search: nextSearch, hash: location.hash },
        { replace: true },
      );
    } else {
      lastSyncedSearchRef.current = location.search;
    }
  }, [disabled, location.pathname, location.search, location.hash, isOpen, activeTarget, navigate]);

  const openStage = useCallback(
    (rawTarget: StageTarget | Record<string, unknown>, opts?: StageOpenOptions): StageTarget | null => {
      const target = normalizeStageTarget(rawTarget);
      if (!target) return null;
      const cur = stateRef.current;
      const key = stageTargetKey(target);
      const existing = cur.tabs.find((t) => t.key === key);
      if (
        !existing &&
        cur.tabs.length >= MAX_STAGE_TABS &&
        findEvictionIndex(cur.tabs, cur.activeKey, cur.tabAccessOrder) === -1
      ) {
        return null;
      }
      pendingPopOutRef.current = null;
      dispatch({ type: 'open', target, opts, now: Date.now() });
      return existing?.pinned ? existing.target : target;
    },
    [],
  );

  const closeStage = useCallback((filter?: StageCloseFilter) => {
    dispatch({ type: 'close', filter });
  }, []);

  const closeTab = useCallback((key: string) => {
    dispatch({ type: 'close_tab', key });
  }, []);

  const togglePin = useCallback((key: string) => {
    dispatch({ type: 'toggle_pin', key });
  }, []);

  const selectTab = useCallback((key: string) => {
    dispatch({ type: 'select_tab', key, now: Date.now() });
  }, []);

  const goBack = useCallback(() => {
    dispatch({ type: 'go_back', now: Date.now() });
  }, []);

  const goForward = useCallback(() => {
    dispatch({ type: 'go_forward', now: Date.now() });
  }, []);

  const toggleExpand = useCallback(() => {
    dispatch({ type: 'toggle_expand', now: Date.now() });
  }, []);

  const toggleStage = useCallback(() => {
    dispatch({ type: 'toggle_stage', isMobile: viewportRef.current.isMobile, now: Date.now() });
  }, []);

  const setMobileState = useCallback((next: StageMobileState) => {
    dispatch({ type: 'set_mobile_state', state: next, now: Date.now() });
  }, []);

  const setStageWidth = useCallback((px: number) => {
    const clamped = clampStageWidth(px);
    setStageWidthState(clamped);
    writeStoredStageWidth(clamped);
  }, []);

  const popOutActiveTab = useCallback((): boolean => {
    const cur = stateRef.current;
    const currentTab = cur.tabs.find((t) => t.key === cur.activeKey);
    if (!currentTab) return false;
    const route = stageTargetToCanonicalRoute(currentTab.target);
    if (!route) return false;
    pendingPopOutRef.current = route;
    dispatch({ type: 'pop_out', key: currentTab.key });
    navigate(route);
    return true;
  }, [navigate]);

  const registerChatSlots = useCallback((slots: StageChatSlots | null): (() => void) => {
    const token = ++slotTokenRef.current;
    setChatSlots(slots);
    return () => {
      if (slotTokenRef.current === token) {
        setChatSlots(null);
      }
    };
  }, []);

  const value = useMemo<StageContextValue>(
    () => ({
      tabs: state.tabs,
      activeKey: state.activeKey,
      activeTab,
      activeTarget,
      desktopMode: state.desktopMode,
      mobileState: state.mobileState,
      isOpen,
      isMobileViewport: viewport.isMobile,
      isTabletViewport: viewport.isTablet,
      stageWidth,
      syncedByAssistantAt: state.syncedByAssistantAt,
      canGoBack: state.backStack.length > 0,
      canGoForward: state.forwardStack.length > 0,
      chatSlots,
      openStage,
      closeStage,
      closeTab,
      togglePin,
      selectTab,
      goBack,
      goForward,
      toggleExpand,
      toggleStage,
      setMobileState,
      setStageWidth,
      popOutActiveTab,
      registerChatSlots,
    }),
    [
      state.tabs,
      state.activeKey,
      state.desktopMode,
      state.mobileState,
      state.syncedByAssistantAt,
      state.backStack.length,
      state.forwardStack.length,
      activeTab,
      activeTarget,
      isOpen,
      viewport.isMobile,
      viewport.isTablet,
      stageWidth,
      chatSlots,
      openStage,
      closeStage,
      closeTab,
      togglePin,
      selectTab,
      goBack,
      goForward,
      toggleExpand,
      toggleStage,
      setMobileState,
      setStageWidth,
      popOutActiveTab,
      registerChatSlots,
    ],
  );

  return <StageContext.Provider value={value}>{children}</StageContext.Provider>;
}

/** Return the Dynamic Stage context if inside a `StageProvider`, else `null`. */
export function useOptionalStage(): StageContextValue | null {
  return useContext(StageContext);
}

/** Return the Dynamic Stage context; throws if called outside `StageProvider`. */
export function useStage(): StageContextValue {
  const ctx = useContext(StageContext);
  if (!ctx) {
    throw new Error('useStage must be used within a StageProvider');
  }
  return ctx;
}
