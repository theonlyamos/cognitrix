import { useCallback, useContext, useEffect, useLayoutEffect, useRef, useState, type FormEvent, type KeyboardEvent } from 'react';
import { UNSAFE_NavigationContext } from 'react-router-dom';
import { API_BASE, browserTimezone, detailText } from '@/lib/api';
import { useOptionalTheme } from '@/context/ThemeContext';
import { readMirroredActiveView, stageTargetToQueryParams } from '@/context/ActiveViewContext';
import { useResource } from '@/hooks/useResource';
import { useUiActionBus } from '@/hooks/useUiActionBus';
import { LIGHT } from '@/lib/sharedGet';
import { noteServerChange } from '@/lib/serverChanges';
import MarkdownMessage from '@/components/MarkdownMessage';
import { isAppControlApproval } from '@/components/widgets/Tier2ApprovalCard';
import { desktop, isDesktop, onDesktopEvent, type ForegroundWindow, type QuickAskOpenPayload } from '@/lib/desktop';
import { Waveform, useVoiceInput } from '@/components/VoiceInput';
import { VoiceActivityDetector } from '@/lib/vad';
import { cn } from '@/lib/utils';
import { getLanguage, LANGUAGES, setLanguage, tr, type LanguageCode } from '@/lib/i18n';
import { isHarness, providerLabel } from '@/lib/providers';
import { setSpeechPrefs } from '@/lib/speech';
import { getShellMode, setShellMode } from '@/lib/uiMode';
import {
  currentViewport,
  isSafeInternalRoute,
  stageTargetToRoute,
  type ActiveViewSnapshot,
} from '@/lib/uiActions';

interface AgentLite {
  id: string;
  name: string;
  is_main_assistant?: boolean;
}

type QuickAskRequestMode = 'fast' | 'deep' | 'computer' | 'show';

interface TurnHandoff {
  runId?: string;
  summary: string;
  agentName?: string;
}

interface TurnComputerStarted {
  windowId: number;
  app: string;
  goal: string;
  kind: 'do' | 'show';
}

interface TurnLiveTool {
  toolName: string;
  label: string;
  toolCallId?: string;
}

interface TurnPendingApproval {
  requestId: string;
  toolName?: string;
  summary: string;
  reason?: string;
  params?: Record<string, unknown>;
  paramsPreview?: string;
  scriptPreview?: string;
  riskLevel?: string;
  requiresMainWindow?: boolean;
  submitting?: boolean;
  error?: string | null;
}

interface TurnPendingQuestion {
  requestId?: string;
  prompt: string;
}

interface Turn {
  id: number;
  question: string;
  answer: string;
  error: string | null;
  busy: boolean;
  mode?: QuickAskRequestMode;
  model?: string;
  provider?: string;
  providerLabel?: string;
  liveStatus?: string | null;
  liveTool?: TurnLiveTool | null;
  pendingApprovals?: TurnPendingApproval[];
  pendingQuestion?: TurnPendingQuestion | null;
  upgrading?: boolean;
  upgradingReason?: string | null;
  handoff?: TurnHandoff | null;
  computerStarted?: TurnComputerStarted | null;
  escalated?: boolean;
}

export type QuickAskMode = 'voice' | 'keyboard';

const MODE_KEY = 'quickAskMode';
/** Silence after speech that sends the question. */
const PAUSE_MS = 1000;
/** Listening this long without hearing anyone stops the mic. */
const IDLE_MS = 45_000;
/** Throttle per-agent pre-warm calls on desktop show/focus/agent switch. */
const PREWARM_THROTTLE_MS = 15_000;
const DIGITS_RE = /^\d+$/;
// i18n-ignore
const DEFAULT_UPGRADING_REASON = 'Switching to full model';

function readQuickAskMode(): QuickAskMode {
  try {
    return localStorage.getItem(MODE_KEY) === 'keyboard' ? 'keyboard' : 'voice';
  } catch {
    return 'voice';
  }
}

function saveQuickAskMode(mode: QuickAskMode) {
  try {
    localStorage.setItem(MODE_KEY, mode);
  } catch {
    /* ignore */
  }
}

/** The quick ask window is see-through on Windows and Linux (macOS keeps an opaque window). */
function seeThrough(): boolean {
  return isDesktop() && !/Mac/i.test(navigator.userAgent);
}

/** Fast triage defaults ON for the main Assistant and OFF for explicit specialist agents. */
function defaultFastForAgent(agent: AgentLite | undefined, allAgents: AgentLite[] | undefined): boolean {
  if (!agent) return true;
  if (typeof agent.is_main_assistant === 'boolean') return agent.is_main_assistant;
  if (agent.name.trim().toLowerCase() === 'assistant') return true;
  return (allAgents?.length ?? 0) === 1;
}

function normalizeTarget(raw: unknown): ForegroundWindow | null {
  if (!raw || typeof raw !== 'object') return null;
  const rec = raw as Record<string, unknown>;
  const rawId = rec.window_id ?? rec.id;
  let windowId: number;
  if (typeof rawId === 'number') {
    windowId = rawId;
  } else if (typeof rawId === 'string' && DIGITS_RE.test(rawId)) {
    windowId = Number(rawId);
  } else {
    return null;
  }
  if (!Number.isSafeInteger(windowId) || windowId <= 0) return null;
  return {
    window_id: windowId,
    app: typeof rec.app === 'string' ? rec.app : '',
    title: typeof rec.title === 'string' ? rec.title : '',
  };
}

function isRequestMode(value: unknown): value is QuickAskRequestMode {
  return value === 'fast' || value === 'deep' || value === 'computer' || value === 'show';
}

function isRetryableFastTurn(turn: Turn | undefined): turn is Turn {
  if (!turn) return false;
  return (
    !turn.busy &&
    !turn.error &&
    !turn.handoff &&
    !turn.computerStarted &&
    !(turn.pendingApprovals?.length) &&
    !turn.pendingQuestion &&
    !turn.escalated &&
    turn.mode === 'fast' &&
    Boolean(turn.answer)
  );
}

function trimmedString(value: unknown): string {
  return typeof value === 'string' ? value.trim() : '';
}

function formatFastModelBadge(turn: Turn): string {
  const model = turn.model?.trim() ?? '';
  const resolvedProviderLabel =
    turn.providerLabel?.trim() ||
    (turn.provider && isHarness(turn.provider) ? providerLabel(turn.provider) : '');
  if (resolvedProviderLabel && model) {
    return model.toLowerCase().includes(resolvedProviderLabel.toLowerCase())
      ? model
      : `${resolvedProviderLabel} · ${model}`;
  }
  return model || resolvedProviderLabel || tr('ui.quickAsk.fastModel');
}

function extractQuestionPrompt(payload: Record<string, unknown>): string {
  const direct = trimmedString(payload.prompt) || trimmedString(payload.question);
  if (direct) return direct;
  if (Array.isArray(payload.questions)) {
    for (const item of payload.questions) {
      if (item && typeof item === 'object') {
        const rec = item as Record<string, unknown>;
        const q = trimmedString(rec.question) || trimmedString(rec.label);
        if (q) return q;
      }
    }
  }
  return tr('ui.quickAsk.needsYourInput');
}

function moveOptionFocus(container: HTMLElement | null, delta: 1 | -1) {
  if (!container) return;
  const options = Array.from(container.querySelectorAll<HTMLButtonElement>('[role="option"]'));
  if (options.length === 0) return;
  const activeIndex = options.findIndex((el) => el === document.activeElement);
  let nextIndex: number;
  if (activeIndex === -1) {
    const selectedIndex = options.findIndex((el) => el.getAttribute('aria-selected') === 'true');
    nextIndex = selectedIndex !== -1 ? selectedIndex : delta === 1 ? 0 : options.length - 1;
  } else {
    nextIndex = (activeIndex + delta + options.length) % options.length;
  }
  options[nextIndex]?.focus();
}

/** Read an SSE response body, calling onEvent for each (event, data) pair. */
async function readSse(response: Response, onEvent: (event: string, data: string) => void) {
  const reader = response.body?.getReader();
  if (!reader) return;
  const decoder = new TextDecoder();
  let buffer = '';
  const emitBlock = (block: string) => {
    let event = 'message';
    const data: string[] = [];
    for (const line of block.split('\n')) {
      if (line.startsWith('event:')) event = line.slice(6).trim();
      else if (line.startsWith('data:')) data.push(line.slice(5).trimStart());
    }
    if (data.length) onEvent(event, data.join('\n'));
  };
  const drain = (flush: boolean) => {
    buffer = buffer.replace(/\r\n/g, '\n');
    buffer = flush ? buffer.replace(/\r/g, '\n') : buffer.replace(/\r(?!$)/g, '\n');
    let split = buffer.indexOf('\n\n');
    while (split !== -1) {
      const block = buffer.slice(0, split);
      buffer = buffer.slice(split + 2);
      emitBlock(block);
      split = buffer.indexOf('\n\n');
    }
    if (flush && buffer) {
      const rest = buffer;
      buffer = '';
      emitBlock(rest);
    }
  };
  for (;;) {
    const { value, done } = await reader.read();
    if (done) {
      buffer += decoder.decode();
      drain(true);
      break;
    }
    buffer += decoder.decode(value, { stream: true });
    drain(false);
  }
}

const KeyboardIcon = () => (
  <svg aria-hidden="true" width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round"><rect x="2.5" y="6" width="19" height="12" rx="2.5" /><path d="M6.5 10h.01M10 10h.01M13.5 10h.01M17 10h.01M7.5 14h9" /></svg>
);
const MicIcon = () => (
  <svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><rect x="9" y="3" width="6" height="11" rx="3" /><path d="M5 11a7 7 0 0 0 14 0M12 18v3" /></svg>
);
const BoltIcon = () => (
  <svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.1" strokeLinecap="round" strokeLinejoin="round"><path d="M13 2 3 14h8l-1 8 10-12h-8l1-8z" /></svg>
);
const MonitorIcon = () => (
  <svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><rect x="2.5" y="4" width="19" height="13" rx="2" /><path d="M8 20h8M12 17v3" /></svg>
);

/** Three bouncing dots: transcribing, then waiting for the first words of the answer. */
function ThinkingDots() {
  return (
    <div className="flex flex-1 items-center justify-center gap-1.5" role="status" aria-label={tr('ui.quickAsk.thinking')}>
      {[0, 150, 300].map((delay) => (
        <i key={delay} className="quick-ask-dot block h-[7px] w-[7px] rounded-full bg-accent-ink" style={{ animationDelay: `${delay}ms` }} />
      ))}
    </div>
  );
}

/**
 * The Alt+Space window, voice first: a pill docked above the taskbar listens
 * straight away and sends what you say when you pause; answers stack as cards
 * above it. The keyboard button (or Tab, or just typing) switches to a text
 * box, and the last mode is remembered. Ctrl Enter continues in the main window.
 */
export default function QuickAsk() {
  const themeCtx = useOptionalTheme();
  const navCtx = useContext(UNSAFE_NavigationContext);
  const { data: agents } = useResource<AgentLite[]>('/agents', LIGHT);
  const [agentId, setAgentId] = useState(() => localStorage.getItem('selectedAgentId') || '');
  const resolvedAgentId = agentId || agents?.[0]?.id || '';
  const selectedAgent = agents?.find((a) => a.id === resolvedAgentId);

  const [mode, setModeState] = useState<QuickAskMode>(readQuickAskMode);
  const [explicitVoice, setExplicitVoice] = useState(false);
  const [question, setQuestion] = useState('');
  const [turns, setTurns] = useState<Turn[]>([]);
  const [opened, setOpened] = useState<Set<number>>(new Set());
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [menuOpen, setMenuOpen] = useState(false);
  const [targetWindow, setTargetWindow] = useState<ForegroundWindow | null>(null);
  const [windowPickerOpen, setWindowPickerOpen] = useState(false);
  const [availableWindows, setAvailableWindows] = useState<ForegroundWindow[]>([]);
  const [loadingWindows, setLoadingWindows] = useState(false);
  const [fastEnabled, setFastEnabled] = useState<boolean>(() =>
    defaultFastForAgent(selectedAgent, agents ?? undefined),
  );
  const [computerMode, setComputerMode] = useState(false);

  // The desktop window loads hidden; the mic only opens while it is showing.
  const [shown, setShown] = useState(() => !isDesktop() || document.hasFocus());
  const shownRef = useRef(shown);
  shownRef.current = shown;
  const setShownSync = useCallback((next: boolean) => {
    shownRef.current = next;
    setShown(next);
  }, []);
  // Voice mode, not listening: nobody spoke for a while, or a voice error.
  const [paused, setPaused] = useState(false);
  const [stopping, setStopping] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);
  const abortRef = useRef<AbortController | null>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const cardsRef = useRef<HTMLDivElement>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const bottomRef = useRef<HTMLDivElement>(null);
  const chipRef = useRef<HTMLDivElement>(null);
  const agentWrapRef = useRef<HTMLDivElement>(null);
  const agentTriggerRef = useRef<HTMLButtonElement>(null);
  const windowTriggerRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLUListElement>(null);
  const pickerRef = useRef<HTMLDivElement>(null);
  const turnId = useRef(0);
  // Bumped on every Alt+Space: each opening is a new conversation (a new chat).
  const conversation = useRef(0);
  const windowsReqRef = useRef(0);
  const vad = useRef<VoiceActivityDetector | null>(null);
  const heard = useRef(false);
  const idleMs = useRef(0);
  const askRef = useRef<(message: string) => void>(() => undefined);
  const retryDeepRef = useRef<(turn: Turn) => void>(() => undefined);
  const agentsRef = useRef<AgentLite[] | undefined>(agents ?? undefined);
  agentsRef.current = agents ?? undefined;
  const agentIdRef = useRef(resolvedAgentId);
  agentIdRef.current = resolvedAgentId;
  const fastAgentKeyRef = useRef<string>(
    selectedAgent ? `${selectedAgent.id}:${selectedAgent.is_main_assistant ?? ''}:${agents?.length ?? 0}` : '',
  );
  const lastWarmedRef = useRef<Map<string, number>>(new Map());
  const seenApprovalsRef = useRef<Set<string>>(new Set());
  const inFlightApprovalsRef = useRef<Set<string>>(new Set());
  const stoppingRef = useRef(false);
  const busy = turns.some((t) => t.busy);

  const prewarmAgent = useCallback((targetAgentId: string) => {
    if (!isDesktop() || !targetAgentId) return;
    const now = Date.now();
    const last = lastWarmedRef.current.get(targetAgentId);
    if (last !== undefined && now - last < PREWARM_THROTTLE_MS) return;
    lastWarmedRef.current.set(targetAgentId, now);
    try {
      void Promise.resolve(
        fetch(`${API_BASE}/agents/${targetAgentId}/quick-ask/warm`, {
          method: 'POST',
          headers: {
            Authorization: `Bearer ${localStorage.getItem('token') ?? ''}`,
            ...(browserTimezone() ? { 'X-Timezone': browserTimezone() } : {}),
          },
        }),
      ).catch(() => {});
    } catch {
      /* ignore */
    }
  }, []);

  const voice = useVoiceInput({
    keys: false,
    onText: (text) => askRef.current(text),
    onBlock: (block, rate) => {
      if (stoppingRef.current) return;
      if (!vad.current) vad.current = new VoiceActivityDetector({ sampleRate: rate, pauseMs: PAUSE_MS });
      const event = vad.current.push(block);
      if (event?.type === 'speech-start') heard.current = true;
      if (event?.type === 'speech-end') {
        stoppingRef.current = true;
        setStopping(true);
        void voiceRef.current.stop().finally(() => {
          stoppingRef.current = false;
          setStopping(false);
        });
        return;
      }
      if (!heard.current && !vad.current.active) {
        idleMs.current += (block.length / rate) * 1000;
        if (idleMs.current >= IDLE_MS) {
          voiceRef.current.cancel();
          setPaused(true);
        }
      }
    },
  });
  const voiceRef = useRef(voice);
  voiceRef.current = voice;

  // When speech-to-text is not ready, default to text/keyboard mode instead of
  // blocking the user behind a "Set up voice" gate. Clicking the mic button
  // still lets the user inspect voice setup intentionally.
  const effectiveMode: QuickAskMode = voice.needsSetup && !explicitVoice ? 'keyboard' : mode;
  const listening = effectiveMode === 'voice' && voice.status === 'recording' && !stopping;

  useEffect(() => {
    if (!agentId && agents?.length) setAgentId(agents[0].id);
  }, [agents, agentId]);

  // Auto-update Fast triage default when the selected agent changes or finishes loading.
  useEffect(() => {
    if (!selectedAgent) return;
    const key = `${selectedAgent.id}:${selectedAgent.is_main_assistant ?? ''}:${agents?.length ?? 0}`;
    if (fastAgentKeyRef.current === key) return;
    fastAgentKeyRef.current = key;
    setFastEnabled(defaultFastForAgent(selectedAgent, agents ?? undefined));
  }, [selectedAgent, agents]);

  // Pre-warm the selected agent's Quick Ask harness when visible on desktop or switching agents while visible.
  useEffect(() => {
    if (!shown || !resolvedAgentId) return;
    prewarmAgent(resolvedAgentId);
  }, [shown, resolvedAgentId, prewarmAgent]);

  // See-through page so the pill and cards float on the desktop.
  useEffect(() => {
    if (!seeThrough()) return;
    document.documentElement.classList.add('quick-ask-window');
    return () => document.documentElement.classList.remove('quick-ask-window');
  }, []);

  // Listen whenever voice mode is showing and idle: on open, and again after each answer.
  useEffect(() => {
    if (effectiveMode !== 'voice' || !shown || paused || busy || stopping) return;
    if (voice.status !== 'idle' || voice.error || voice.needsSetup) return;
    vad.current = null;
    heard.current = false;
    idleMs.current = 0;
    // Keyed on state, not the voice object (new every render), so one idle
    // spell starts the mic once; status turns 'starting' right away.
    void voiceRef.current.start();
  }, [effectiveMode, shown, paused, busy, stopping, voice.status, voice.error, voice.needsSetup]);

  // A voice error (mic blocked, nothing heard, transcription failed) stops listening until a tap.
  useEffect(() => {
    if (voice.error) setPaused(true);
  }, [voice.error]);

  const setMode = useCallback((next: QuickAskMode) => {
    setModeState(next);
    setExplicitVoice(next === 'voice');
    saveQuickAskMode(next);
    setMenuOpen(false);
    setWindowPickerOpen(false);
    if (next === 'keyboard') {
      voiceRef.current.cancel();
      requestAnimationFrame(() => inputRef.current?.focus());
    } else {
      voiceRef.current.dismiss();
      setPaused(false);
    }
  }, []);

  const resume = () => {
    voice.dismiss();
    setPaused(false);
  };

  const hide = useCallback(() => {
    voiceRef.current.cancel();
    setMenuOpen(false);
    setWindowPickerOpen(false);
    if (isDesktop()) {
      setShownSync(false);
      void desktop.hideQuickAsk();
    }
  }, [setShownSync]);

  const navigateFromQuickAsk = useCallback(
    (path: string, replace = false) => {
      if (!isSafeInternalRoute(path)) return;
      if (isDesktop()) {
        hide();
        void desktop.showMain(path);
        return;
      }
      if (navCtx?.navigator) {
        if (replace) navCtx.navigator.replace(path);
        else navCtx.navigator.push(path);
      } else {
        void desktop.showMain(path);
      }
    },
    [hide, navCtx],
  );

  const openInChat = useCallback(
    (path = '/home') => {
      const targetAgent = agentId || agents?.[0]?.id || '';
      if (!targetAgent) return;
      try {
        localStorage.setItem('selectedAgentId', targetAgent);
        if (sessionId) localStorage.setItem(`chatSession:${targetAgent}`, sessionId);
      } catch {
        /* ignore */
      }
      if (!isDesktop()) hide();
      navigateFromQuickAsk(path);
    },
    [agentId, agents, sessionId, hide, navigateFromQuickAsk],
  );

  const openVoiceSettings = () => {
    hide();
    void desktop.showMain('/settings/voice');
  };

  const { handleEvent: handleUiAction, resetSequence: resetUiActionSeq } = useUiActionBus({
    sessionId,
    onRefreshStore: (payload) => {
      if (payload.stores.includes('theme')) {
        void themeCtx?.refresh();
      }
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('cognitrix:refresh-store', { detail: payload }));
      }
    },
    onNavigate: (payload) => {
      if (!shownRef.current) return;
      navigateFromQuickAsk(payload.path, Boolean(payload.replace));
    },
    onOpenStage: (payload, event) => {
      if (!shownRef.current) return;
      if (getShellMode() === 'stage') {
        const qs = stageTargetToQueryParams(payload.target);
        if (qs) {
          const params = new URLSearchParams(qs);
          const activeChatId = sessionId || event.session_id;
          if (activeChatId) params.set('chat', activeChatId);
          navigateFromQuickAsk(`/home?${params.toString()}`, false);
          return;
        }
      }
      const route = stageTargetToRoute(payload.target);
      if (route) navigateFromQuickAsk(route, false);
    },
    onSetUi: (payload) => {
      if (payload.key === 'shellMode') {
        const val = String(payload.value || '').toLowerCase();
        setShellMode(val === 'stage' || val === 'chill' ? 'stage' : 'classic');
        return;
      }
      if (payload.key === 'themeMode' || payload.key === 'colorMode') {
        const modeVal = String(payload.value || '').toLowerCase();
        if (modeVal === 'light' || modeVal === 'dark' || modeVal === 'system') {
          themeCtx?.setMode(modeVal);
        }
        void themeCtx?.refresh();
        return;
      }
      if (payload.key === 'theme') {
        void themeCtx?.refresh();
        return;
      }
      if (payload.key === 'language') {
        const raw = String(payload.value || '').trim().toLowerCase();
        if (!raw) {
          setLanguage('');
        } else {
          const match = LANGUAGES.find((l) => l.code === raw)?.code as LanguageCode | undefined;
          if (match) setLanguage(match);
        }
        return;
      }
      if (payload.key === 'voiceReadAloud') {
        setSpeechPrefs({ autoRead: Boolean(payload.value) });
      }
    },
  });
  const resetUiActionSeqRef = useRef(resetUiActionSeq);
  resetUiActionSeqRef.current = resetUiActionSeq;

  const toggleWindowPicker = async () => {
    if (windowPickerOpen) {
      setWindowPickerOpen(false);
      return;
    }
    setMenuOpen(false);
    setWindowPickerOpen(true);
    setLoadingWindows(true);
    const reqId = ++windowsReqRef.current;
    try {
      const response = await fetch(`${API_BASE}/computer/quick-targets`, {
        method: 'GET',
        headers: {
          Accept: 'application/json',
          Authorization: `Bearer ${localStorage.getItem('token') ?? ''}`,
          ...(browserTimezone() ? { 'X-Timezone': browserTimezone() } : {}),
        },
      });
      if (windowsReqRef.current !== reqId) return;
      if (!response.ok) {
        setAvailableWindows([]);
        return;
      }
      const data: unknown = await response.json().catch(() => null);
      if (windowsReqRef.current !== reqId) return;
      const rawList = Array.isArray(data)
        ? data
        : data && typeof data === 'object'
          ? Array.isArray((data as { windows?: unknown }).windows)
            ? (data as { windows: unknown[] }).windows
            : Array.isArray((data as { targets?: unknown }).targets)
              ? (data as { targets: unknown[] }).targets
              : []
          : [];
      setAvailableWindows(
        rawList.map(normalizeTarget).filter((w): w is ForegroundWindow => w !== null),
      );
    } catch {
      if (windowsReqRef.current === reqId) setAvailableWindows([]);
    } finally {
      if (windowsReqRef.current === reqId) setLoadingWindows(false);
    }
  };

  // Keep the desktop shell's computer_mode flag aligned with in-window toggles.
  const prevComputerModeRef = useRef(computerMode);
  useEffect(() => {
    if (prevComputerModeRef.current === computerMode) return;
    prevComputerModeRef.current = computerMode;
    if (!isDesktop()) return;
    void desktop.setQuickAskMode(computerMode).catch(() => {});
  }, [computerMode]);

  useEffect(() => {
    let cancelled = false;
    let receivedOpenEvent = false;
    const stops: Array<() => void> = [];
    const register = <T,>(event: string, handler: (payload: T) => void) => {
      void onDesktopEvent<T>(event, handler).then((fn) => {
        if (cancelled) fn();
        else stops.push(fn);
      }).catch(() => {});
    };

    const applyOpenPayload = (payload: QuickAskOpenPayload | null | undefined) => {
      const openPayload = payload && typeof payload === 'object' ? payload : null;
      const nextComputerMode = openPayload?.mode === 'computer';
      const nextTarget = normalizeTarget(openPayload?.target);
      const hasTargetField = Boolean(openPayload && 'target' in openPayload);

      voiceRef.current.cancel();
      stoppingRef.current = false;
      setStopping(false);
      vad.current = null;
      heard.current = false;
      idleMs.current = 0;
      setMenuOpen(false);
      setWindowPickerOpen(false);

      if (shownRef.current && nextComputerMode) {
        // Already visible and switching into Computer Mode: preserve draft, turns, and sessionId.
        const activeId = agentIdRef.current || agentsRef.current?.[0]?.id || '';
        setComputerMode(true);
        if (hasTargetField) setTargetWindow(nextTarget);
        setPaused(false);
        voiceRef.current.dismiss();
        void voiceRef.current.refreshSettings?.();
        prewarmAgent(activeId);
        if (readQuickAskMode() === 'keyboard') {
          inputRef.current?.focus();
        }
        return;
      }

      // A fresh Alt+Space (or Alt+Shift+Space while hidden) starts a new chat. A reply still
      // streaming keeps going into its own chat, it just no longer shows here.
      conversation.current += 1;
      resetUiActionSeqRef.current();
      seenApprovalsRef.current.clear();
      inFlightApprovalsRef.current.clear();
      abortRef.current = null;
      const list = agentsRef.current;
      const activeId = agentIdRef.current || list?.[0]?.id || '';
      const activeAgent = list?.find((a) => a.id === activeId);
      setSessionId(null);
      setTurns([]);
      setOpened(new Set());
      setQuestion('');
      setComputerMode(nextComputerMode);
      setTargetWindow(nextTarget);
      setFastEnabled(defaultFastForAgent(activeAgent, list));
      setExplicitVoice(false);
      setShownSync(true);
      setPaused(false);
      voiceRef.current.dismiss();
      void voiceRef.current.refreshSettings?.();
      prewarmAgent(activeId);
      if (readQuickAskMode() === 'keyboard') {
        inputRef.current?.focus();
        inputRef.current?.select();
      }
    };

    register<QuickAskOpenPayload | null | undefined>('quick-ask-open', (payload) => {
      receivedOpenEvent = true;
      applyOpenPayload(payload);
    });
    register('quick-ask-hide', () => {
      setShownSync(false);
      setMenuOpen(false);
      setWindowPickerOpen(false);
      voiceRef.current.cancel();
      stoppingRef.current = false;
      setStopping(false);
      vad.current = null;
      heard.current = false;
      idleMs.current = 0;
    });

    if (isDesktop()) {
      void desktop.takeQuickAskOpen().catch(() => null).then((pending) => {
        if (!cancelled && !receivedOpenEvent && pending) {
          applyOpenPayload(pending);
        }
      });
    }

    // The open event can be missed while the page is (re)loading; focus means it's up.
    const onFocus = () => {
      setShownSync(true);
      void voiceRef.current.refreshSettings?.();
      prewarmAgent(agentIdRef.current || agentsRef.current?.[0]?.id || '');
    };
    // The desktop hides quick ask when it loses focus; never keep listening then.
    const onBlur = () => {
      if (!isDesktop()) return;
      setShownSync(false);
      voiceRef.current.cancel();
    };
    window.addEventListener('focus', onFocus);
    window.addEventListener('blur', onBlur);
    return () => {
      cancelled = true;
      stops.forEach((fn) => fn());
      window.removeEventListener('focus', onFocus);
      window.removeEventListener('blur', onBlur);
    };
  }, [setShownSync, prewarmAgent]);

  // Dismiss open popovers on outside click.
  useEffect(() => {
    if (!menuOpen && !windowPickerOpen) return;
    const onDown = (e: MouseEvent) => {
      const target = e.target as Node | null;
      if (menuOpen && agentWrapRef.current && !agentWrapRef.current.contains(target)) {
        setMenuOpen(false);
      }
      if (windowPickerOpen && chipRef.current && !chipRef.current.contains(target)) {
        setWindowPickerOpen(false);
      }
    };
    document.addEventListener('mousedown', onDown);
    return () => document.removeEventListener('mousedown', onDown);
  }, [menuOpen, windowPickerOpen]);

  // Move focus into the Agent popover when opened so Arrow keys work immediately.
  useEffect(() => {
    if (!menuOpen) return;
    const container = menuRef.current;
    if (!container) return;
    const target =
      container.querySelector<HTMLButtonElement>('[role="option"][aria-selected="true"]') ??
      container.querySelector<HTMLButtonElement>('[role="option"]');
    target?.focus();
  }, [menuOpen]);

  // Move focus into the Window Picker listbox once options finish loading.
  useEffect(() => {
    if (!windowPickerOpen || loadingWindows) return;
    const container = pickerRef.current;
    if (!container) return;
    const target =
      container.querySelector<HTMLButtonElement>('[role="option"][aria-selected="true"]') ??
      container.querySelector<HTMLButtonElement>('[role="option"]');
    target?.focus();
  }, [windowPickerOpen, loadingWindows, availableWindows.length]);

  useEffect(() => {
    if (effectiveMode === 'keyboard') inputRef.current?.focus();
  }, [effectiveMode]);

  const latest = turns[turns.length - 1];

  // Keys that work anywhere in the window (bound once via ref to avoid rebinding per keystroke/chunk).
  const keyHandlerRef = useRef<(e: globalThis.KeyboardEvent) => void>(() => undefined);
  keyHandlerRef.current = (e: globalThis.KeyboardEvent) => {
    if (e.key === 'Escape') {
      e.preventDefault();
      if (menuOpen) {
        setMenuOpen(false);
        agentTriggerRef.current?.focus();
      } else if (windowPickerOpen) {
        setWindowPickerOpen(false);
        windowTriggerRef.current?.focus();
      } else {
        hide();
      }
      return;
    }
    if ((menuOpen || windowPickerOpen) && (e.key === 'ArrowDown' || e.key === 'ArrowUp' || e.key === 'Home' || e.key === 'End')) {
      const container = menuOpen ? menuRef.current : pickerRef.current;
      if (container) {
        const options = Array.from(container.querySelectorAll<HTMLButtonElement>('[role="option"]'));
        if (options.length > 0) {
          e.preventDefault();
          if (e.key === 'Home') options[0]?.focus();
          else if (e.key === 'End') options[options.length - 1]?.focus();
          else moveOptionFocus(container, e.key === 'ArrowDown' ? 1 : -1);
        }
      }
      return;
    }
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
      e.preventDefault();
      openInChat();
      return;
    }
    if (e.altKey && !e.ctrlKey && !e.metaKey && !e.shiftKey && (e.key.toLowerCase() === 's' || e.code === 'KeyS')) {
      e.preventDefault();
      setComputerMode((on) => !on);
      return;
    }
    if (e.key === 'Enter' && e.shiftKey && !e.ctrlKey && !e.metaKey && !e.altKey) {
      if (!busy && !menuOpen && !windowPickerOpen && isRetryableFastTurn(latest) && !question.trim()) {
        e.preventDefault();
        retryDeepRef.current(latest);
        return;
      }
    }
    if (effectiveMode !== 'voice') return;
    if (e.target instanceof Element && e.target.closest('select, input, textarea')) return;
    if (e.key === 'Enter' && voiceRef.current.status === 'recording' && heard.current) {
      // Send now instead of waiting for the pause.
      e.preventDefault();
      stoppingRef.current = true;
      setStopping(true);
      void voiceRef.current.stop().finally(() => {
        stoppingRef.current = false;
        setStopping(false);
      });
    } else if (e.key === 'Tab' && !e.ctrlKey && !e.metaKey && !e.altKey) {
      if (!menuOpen && !windowPickerOpen && (document.activeElement === null || document.activeElement === document.body)) {
        e.preventDefault();
        setMode('keyboard');
      }
    } else if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey && e.key !== ' ') {
      // Just start typing: the letter lands in the box.
      e.preventDefault();
      setQuestion((q) => q + e.key);
      setMode('keyboard');
    }
  };

  useEffect(() => {
    const onKey = (e: globalThis.KeyboardEvent) => keyHandlerRef.current(e);
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, []);

  const updateTurn = useCallback(
    (id: number, patch: (t: Turn) => Partial<Turn>) =>
      setTurns((all) => all.map((t) => (t.id === id ? { ...t, ...patch(t) } : t))),
    [],
  );

  const markApprovalSeen = useCallback((requestId: string) => {
    if (!requestId || seenApprovalsRef.current.has(requestId)) return;
    seenApprovalsRef.current.add(requestId);
    try {
      void Promise.resolve(
        fetch(`${API_BASE}/agents/approval/seen`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            Authorization: `Bearer ${localStorage.getItem('token') ?? ''}`,
            ...(browserTimezone() ? { 'X-Timezone': browserTimezone() } : {}),
          },
          body: JSON.stringify({ request_id: requestId }),
        }),
      ).catch(() => {});
    } catch {
      /* ignore */
    }
  }, []);

  const respondToApproval = useCallback(
    async (targetTurnId: number, requestId: string, approved: boolean) => {
      if (!requestId || inFlightApprovalsRef.current.has(requestId)) return;
      inFlightApprovalsRef.current.add(requestId);
      updateTurn(targetTurnId, (t) => {
        const list = t.pendingApprovals ?? [];
        if (!list.some((a) => a.requestId === requestId)) return {};
        return {
          pendingApprovals: list.map((a) =>
            a.requestId === requestId ? { ...a, submitting: true, error: null } : a,
          ),
        };
      });
      try {
        const response = await fetch(`${API_BASE}/agents/approval`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            Authorization: `Bearer ${localStorage.getItem('token') ?? ''}`,
            ...(browserTimezone() ? { 'X-Timezone': browserTimezone() } : {}),
          },
          body: JSON.stringify({ request_id: requestId, approved }),
        });
        if (response.ok || response.status === 404) {
          updateTurn(targetTurnId, (t) => {
            const list = t.pendingApprovals ?? [];
            if (!list.some((a) => a.requestId === requestId)) return {};
            return {
              pendingApprovals: list.filter((a) => a.requestId !== requestId),
            };
          });
          return;
        }
        const body = await response.json().catch(() => ({}));
        const errMsg =
          detailText((body as { detail?: unknown } | null)?.detail) ||
          tr('ui.quickAsk.approvalFailed');
        updateTurn(targetTurnId, (t) => {
          const list = t.pendingApprovals ?? [];
          if (!list.some((a) => a.requestId === requestId)) return {};
          return {
            pendingApprovals: list.map((a) =>
              a.requestId === requestId ? { ...a, submitting: false, error: errMsg } : a,
            ),
          };
        });
      } catch (err) {
        const errMsg = (err as Error)?.message || tr('ui.quickAsk.approvalFailed');
        updateTurn(targetTurnId, (t) => {
          const list = t.pendingApprovals ?? [];
          if (!list.some((a) => a.requestId === requestId)) return {};
          return {
            pendingApprovals: list.map((a) =>
              a.requestId === requestId ? { ...a, submitting: false, error: errMsg } : a,
            ),
          };
        });
      } finally {
        inFlightApprovalsRef.current.delete(requestId);
      }
    },
    [updateTurn],
  );

  const ask = async (text: string, opts?: { retryFull?: boolean; replaceTurnId?: number }) => {
    const message = text.trim();
    const activeAgentId = agentId || agents?.[0]?.id || '';
    if (!message || !activeAgentId || busy) return;
    if (!agentId) setAgentId(activeAgentId);

    const retryFull = Boolean(opts?.retryFull);
    const lower = message.toLowerCase();
    const requestMode: QuickAskRequestMode = retryFull
      ? 'deep'
      : lower.startsWith('/show ')
        ? 'show'
        : computerMode || lower.startsWith('/do ')
          ? 'computer'
          : fastEnabled
            ? 'fast'
            : 'deep';

    const thisConversation = conversation.current;
    const current = () => conversation.current === thisConversation;
    resetUiActionSeq();
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    setWindowPickerOpen(false);

    const id = opts?.replaceTurnId ?? ++turnId.current;
    if (opts?.replaceTurnId !== undefined) {
      updateTurn(id, () => ({
        answer: '',
        error: null,
        busy: true,
        mode: requestMode,
        model: undefined,
        provider: undefined,
        providerLabel: undefined,
        liveStatus: null,
        liveTool: null,
        pendingApprovals: [],
        pendingQuestion: null,
        upgrading: false,
        upgradingReason: null,
        handoff: null,
        computerStarted: null,
        escalated: false,
      }));
    } else {
      setTurns((all) => [
        ...all,
        {
          id,
          question: message,
          answer: '',
          error: null,
          busy: true,
          mode: requestMode,
          liveStatus: null,
          liveTool: null,
          pendingApprovals: [],
          pendingQuestion: null,
          upgrading: false,
          upgradingReason: null,
          handoff: null,
          computerStarted: null,
          escalated: false,
        },
      ]);
      setQuestion('');
    }

    try {
      // A raw fetch skips api.ts, so say a change is on its way here: the chat
      // list read before it is not handed out again (lib/sharedGet.ts).
      const send = (session: string | null) => {
        noteServerChange();
        const mirrored = readMirroredActiveView();
        const activeView: ActiveViewSnapshot = {
          ...(mirrored ?? { route: '/quick' }),
          shell_mode: getShellMode(),
          ...(themeCtx?.mode ? { color_mode: themeCtx.mode } : {}),
          language: getLanguage(),
          viewport: mirrored?.viewport ?? currentViewport(),
        };
        if (session) {
          activeView.session_id = session;
        } else {
          delete activeView.session_id;
        }
        return fetch(`${API_BASE}/agents/${activeAgentId}/quick-ask`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            Accept: 'text/event-stream',
            Authorization: `Bearer ${localStorage.getItem('token') ?? ''}`,
            ...(browserTimezone() ? { 'X-Timezone': browserTimezone() } : {}),
          },
          body: JSON.stringify({
            message,
            session_id: session,
            mode: requestMode,
            input_source: effectiveMode,
            target_window: targetWindow,
            retry_full: retryFull,
            active_view: activeView,
          }),
          signal: controller.signal,
        });
      };
      let response = await send(sessionId);
      if (!current()) return;
      // The quick ask chat was deleted (or belongs to another agent now):
      // start a new one instead of failing every question until a restart.
      if (response.status === 404 && sessionId) {
        setSessionId(null);
        response = await send(null);
        if (!current()) return;
      }
      if (!response.ok) {
        const body = await response.json().catch(() => ({}));
        throw new Error(detailText((body as { detail?: unknown } | null)?.detail) || tr('ui.quickAsk.requestFailedStatus', { status: response.status }));
      }
      await readSse(response, (event, data) => {
        if (!current()) return;
        let payload: Record<string, unknown> = {};
        try {
          const parsed: unknown = JSON.parse(data);
          if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return;
          payload = parsed as Record<string, unknown>;
        } catch {
          return;
        }
        if (event === 'meta') {
          const metaMode = isRequestMode(payload.mode) ? payload.mode : undefined;
          const metaModel = trimmedString(payload.model) || undefined;
          const metaProvider = trimmedString(payload.provider) || undefined;
          const metaProviderLabel = trimmedString(payload.provider_label) || undefined;
          updateTurn(id, (t) => {
            const providerChanged = Boolean(metaProvider && metaProvider !== t.provider);
            return {
              mode: metaMode ?? t.mode,
              model: metaModel ?? t.model,
              provider: metaProvider ?? t.provider,
              providerLabel: providerChanged
                ? metaProviderLabel
                : (metaProviderLabel ?? t.providerLabel),
            };
          });
        } else if (event === 'status') {
          const statusText = trimmedString(payload.content);
          updateTurn(id, () => ({ liveStatus: statusText || null }));
        } else if (event === 'tool_status' || event === 'tool') {
          const toolName = trimmedString(payload.tool_name);
          const toolLabel = trimmedString(payload.label) || toolName;
          const toolStatus = trimmedString(payload.status).toLowerCase();
          const toolCallId = trimmedString(payload.tool_call_id) || undefined;
          if (toolStatus === 'started' && toolLabel) {
            updateTurn(id, () => ({
              liveTool: { toolName: toolName || toolLabel, label: toolLabel, toolCallId },
            }));
          } else if (
            toolStatus === 'done' ||
            toolStatus === 'completed' ||
            toolStatus === 'error' ||
            toolStatus === 'failed'
          ) {
            updateTurn(id, (t) => {
              if (!t.liveTool) return {};
              if (toolCallId && t.liveTool.toolCallId && t.liveTool.toolCallId !== toolCallId) {
                return {};
              }
              return { liveTool: null };
            });
          }
        } else if (event === 'approval_request') {
          const requestId = trimmedString(payload.request_id);
          if (requestId) {
            const toolName = trimmedString(payload.tool_name) || undefined;
            const rawParams =
              payload.params && typeof payload.params === 'object' && !Array.isArray(payload.params)
                ? (payload.params as Record<string, unknown>)
                : undefined;
            const params = rawParams && Object.keys(rawParams).length > 0 ? rawParams : undefined;
            const categories = Array.isArray(payload.categories)
              ? payload.categories.filter((c): c is string => typeof c === 'string')
              : [];
            const scriptPreview =
              params &&
              typeof params.code === 'string' &&
              (categories.includes('browser_script') || 'window_id' in params)
                ? params.code.trim() || undefined
                : undefined;
            let paramsPreview: string | undefined;
            if (params) {
              try {
                paramsPreview = JSON.stringify(params, null, 2);
              } catch {
                paramsPreview = String(params);
              }
            }
            const riskLevel = trimmedString(payload.risk_level) || undefined;
            const requiresMainWindow = Boolean(
              payload.answer_on_device ||
              payload.access ||
              payload.takeover ||
              isAppControlApproval(payload),
            );
            const summary =
              trimmedString(payload.title) ||
              trimmedString(payload.summary) ||
              trimmedString(payload.command) ||
              trimmedString(params?.command) ||
              toolName ||
              tr('ui.quickAsk.approvalActionFallback');
            const rawReason = trimmedString(payload.reason) || trimmedString(payload.details);
            const reason = rawReason && rawReason !== summary ? rawReason : undefined;
            const nextApproval: TurnPendingApproval = {
              requestId,
              toolName,
              summary,
              reason,
              params,
              paramsPreview,
              scriptPreview,
              riskLevel,
              requiresMainWindow,
              submitting: false,
              error: null,
            };
            updateTurn(id, (t) => {
              const list = t.pendingApprovals ?? [];
              const existingIdx = list.findIndex((a) => a.requestId === requestId);
              if (existingIdx >= 0) {
                const next = list.slice();
                next[existingIdx] = {
                  ...nextApproval,
                  submitting: list[existingIdx].submitting,
                  error: list[existingIdx].error,
                };
                return { pendingApprovals: next };
              }
              return { pendingApprovals: [...list, nextApproval] };
            });
            markApprovalSeen(requestId);
          }
        } else if (event === 'approval_resolved') {
          const requestId = trimmedString(payload.request_id);
          updateTurn(id, (t) => {
            const list = t.pendingApprovals ?? [];
            if (list.length === 0) return {};
            if (!requestId) return { pendingApprovals: [] };
            const next = list.filter((a) => a.requestId !== requestId);
            return next.length === list.length ? {} : { pendingApprovals: next };
          });
        } else if (event === 'question_request' || event === 'question') {
          const requestId = trimmedString(payload.request_id) || undefined;
          const prompt = extractQuestionPrompt(payload);
          updateTurn(id, () => ({
            pendingQuestion: { requestId, prompt },
          }));
        } else if (event === 'question_resolved') {
          const requestId = trimmedString(payload.request_id);
          updateTurn(id, (t) => {
            if (!t.pendingQuestion) return {};
            if (!requestId || !t.pendingQuestion.requestId || t.pendingQuestion.requestId === requestId) {
              return { pendingQuestion: null };
            }
            return {};
          });
        } else if (event === 'chunk' && typeof payload.content === 'string' && payload.content) {
          const content = payload.content;
          updateTurn(id, (t) => ({
            answer: t.answer + content,
            liveStatus: null,
            pendingQuestion: null,
          }));
        } else if (event === 'upgrading') {
          const rawReason = typeof payload.reason === 'string' ? payload.reason.trim() : '';
          const nextModel = typeof payload.model === 'string' && payload.model.trim() ? payload.model.trim() : undefined;
          const nextProvider = trimmedString(payload.provider) || undefined;
          const nextProviderLabel = trimmedString(payload.provider_label) || undefined;
          updateTurn(id, (t) => ({
            answer: '',
            mode: 'deep',
            escalated: true,
            upgrading: true,
            upgradingReason: rawReason || null,
            model: nextModel ?? t.model,
            provider: nextProvider,
            providerLabel: nextProviderLabel,
            liveStatus: null,
            liveTool: null,
            pendingApprovals: [],
            pendingQuestion: null,
          }));
        } else if (event === 'handoff') {
          const runId = typeof payload.run_id === 'string' && payload.run_id ? payload.run_id : undefined;
          const handoffAgent = typeof payload.agent_name === 'string' && payload.agent_name ? payload.agent_name : undefined;
          const summary = typeof payload.summary === 'string' && payload.summary.trim()
            ? payload.summary.trim()
            : handoffAgent
              ? tr('ui.quickAsk.handedToAgentInBackground', { agentName: handoffAgent })
              : tr('ui.quickAsk.handedOffInBackground');
          updateTurn(id, () => ({
            answer: '',
            escalated: true,
            handoff: { runId, summary, agentName: handoffAgent },
            liveStatus: null,
            liveTool: null,
            pendingApprovals: [],
            pendingQuestion: null,
          }));
        } else if (event === 'computer_started') {
          const rawWinId = payload.window_id;
          const focusWindowId = typeof rawWinId === 'number' && Number.isSafeInteger(rawWinId) && rawWinId > 0
            ? rawWinId
            : (targetWindow?.window_id ?? null);
          const windowId = focusWindowId ?? 0;
          const app = typeof payload.app === 'string' && payload.app.trim() ? payload.app.trim() : (targetWindow?.app ?? '');
          const goal = typeof payload.goal === 'string' && payload.goal.trim() ? payload.goal.trim() : message;
          const kind: 'do' | 'show' = payload.kind === 'show' ? 'show' : 'do';
          updateTurn(id, () => ({
            answer: '',
            mode: kind === 'show' ? 'show' : 'computer',
            computerStarted: { windowId, app, goal, kind },
            liveStatus: null,
            liveTool: null,
            pendingApprovals: [],
            pendingQuestion: null,
          }));
          if (isDesktop() && current()) {
            voiceRef.current.cancel();
            setMenuOpen(false);
            setWindowPickerOpen(false);
            setShownSync(false);
            void desktop.hideQuickAskAndFocus(focusWindowId).catch(() => desktop.hideQuickAsk()).catch(() => {});
          }
        } else if (event === 'ui_action') {
          handleUiAction({ ...payload, type: 'ui_action' });
        } else if (event === 'done') {
          const escalated = typeof payload.escalated === 'boolean' ? payload.escalated : undefined;
          updateTurn(id, () => ({
            busy: false,
            liveStatus: null,
            liveTool: null,
            pendingApprovals: [],
            pendingQuestion: null,
            ...(escalated !== undefined ? { escalated } : {}),
          }));
        } else if (event === 'error') {
          updateTurn(id, () => ({
            error: detailText(payload.detail) || tr('ui.quickAsk.somethingWentWrong'),
            liveStatus: null,
            liveTool: null,
            pendingApprovals: [],
            pendingQuestion: null,
          }));
        }
        if (typeof payload.session_id === 'string' && payload.session_id && current()) {
          setSessionId(payload.session_id);
        }
      });
    } catch (err) {
      if ((err as Error).name !== 'AbortError' && current()) {
        updateTurn(id, () => ({ error: (err as Error).message || tr('ui.quickAsk.couldNotReachTheEngine') }));
      }
    } finally {
      noteServerChange(); // and once the turn is over, for reads made while it ran
      if (abortRef.current === controller) abortRef.current = null;
      if (current()) {
        updateTurn(id, () => ({
          busy: false,
          liveStatus: null,
          liveTool: null,
          pendingApprovals: [],
          pendingQuestion: null,
        }));
      }
    }
  };
  askRef.current = (message) => void ask(message);
  retryDeepRef.current = (turn) => void ask(turn.question, { retryFull: true, replaceTurnId: turn.id });

  const onSubmit = (e: FormEvent) => {
    e.preventDefault();
    void ask(question);
  };

  const onInputKey = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
      e.preventDefault();
      openInChat();
    }
  };

  const showTargetChip = Boolean(targetWindow) || computerMode;

  // The window is as tall as the pill, target chip, popovers, and cards, and stays docked at the bottom.
  useLayoutEffect(() => {
    const content = contentRef.current;
    const cards = cardsRef.current;
    if (!content || !cards || !isDesktop()) return;
    let last = 0;
    const report = () => {
      const style = getComputedStyle(content);
      const pad = parseFloat(style.paddingTop) + parseFloat(style.paddingBottom);
      const gap = parseFloat(style.rowGap) || 0;
      const bottom = bottomRef.current ?? (content.lastElementChild as HTMLElement | null);
      // The agent menu and window picker open above the pill/chip; make room for them when the cards are shorter.
      const menu = menuRef.current?.offsetHeight ?? 0;
      const picker = pickerRef.current?.offsetHeight ?? 0;
      const above = Math.max(
        cards.scrollHeight + gap,
        menu ? menu + 12 : 0,
        picker ? picker + 12 : 0,
      );
      const height = Math.ceil(above + (bottom?.offsetHeight ?? 0) + pad);
      if (Math.abs(height - last) < 1) return;
      last = height;
      void desktop.fitQuickAsk(height);
    };
    if (typeof ResizeObserver === 'undefined') {
      report();
      return;
    }
    const observer = new ResizeObserver(report);
    observer.observe(cards);
    if (bottomRef.current) observer.observe(bottomRef.current);
    else if (content.lastElementChild) observer.observe(content.lastElementChild);
    if (chipRef.current) observer.observe(chipRef.current);
    if (menuRef.current) observer.observe(menuRef.current);
    if (pickerRef.current) observer.observe(pickerRef.current);
    report();
    return () => observer.disconnect();
  }, [menuOpen, windowPickerOpen, showTargetChip, availableWindows.length]);

  // Keep the newest answer in view as it streams in.
  useEffect(() => {
    const el = scrollRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [turns]);

  const agentName = selectedAgent?.name ?? '';
  const waiting = Boolean(
    latest?.busy &&
    !latest.answer &&
    !latest.error &&
    !latest.upgrading &&
    !latest.upgradingReason &&
    !latest.handoff &&
    !latest.computerStarted &&
    !latest.liveStatus &&
    !latest.liveTool &&
    !(latest.pendingApprovals?.length) &&
    !latest.pendingQuestion,
  );
  const thinking = waiting || voice.status === 'transcribing' || stopping;
  const noAgents = agents && agents.length === 0;

  const hints = (
    <div className="flex flex-wrap gap-x-5 gap-y-1 border-t border-line bg-bg/60 px-5 py-2 font-mono text-[11px] text-fg-dim">
      <span>{effectiveMode === 'voice' ? tr('ui.quickAsk.speakToFollowUp') : tr('ui.quickAsk.enterAsk')}</span>
      <button type="button" onClick={() => openInChat()} className="hover:text-fg">{tr('ui.quickAsk.ctrlEnterOpenInFull')}</button>
      <span>{tr('ui.quickAsk.escDismiss')}</span>
    </div>
  );

  const avatar = (
    <div ref={agentWrapRef} className="relative flex-none">
      <button
        ref={agentTriggerRef}
        type="button"
        onClick={() => {
          setWindowPickerOpen(false);
          setMenuOpen((open) => !open);
        }}
        aria-haspopup="listbox"
        aria-expanded={menuOpen}
        aria-label={tr('ui.quickAsk.changeAgent', { agentName })}
        title={agentName}
        className="grid h-9 w-9 place-items-center rounded-full bg-accent text-[14px] font-bold text-accent-foreground transition hover:brightness-105"
      >
        {(agentName || '?').slice(0, 1).toUpperCase()}
      </button>
      {menuOpen && (
        <ul
          ref={menuRef}
          role="listbox"
          aria-label={tr('ui.quickAsk.agent')}
          className="absolute bottom-12 left-0 z-10 max-h-64 w-56 overflow-y-auto rounded-xl border border-line bg-panel p-1 shadow-xl"
        >
          {(agents ?? []).map((a) => (
            <li key={a.id} role="none">
              <button
                type="button"
                role="option"
                aria-selected={a.id === resolvedAgentId}
                onClick={() => {
                  setMenuOpen(false);
                  if (a.id === resolvedAgentId) return;
                  conversation.current += 1;
                  seenApprovalsRef.current.clear();
                  inFlightApprovalsRef.current.clear();
                  abortRef.current?.abort();
                  abortRef.current = null;
                  setAgentId(a.id);
                  setSessionId(null);
                  setTurns([]);
                  setOpened(new Set());
                  setFastEnabled(defaultFastForAgent(a, agents ?? undefined));
                  fastAgentKeyRef.current = `${a.id}:${a.is_main_assistant ?? ''}:${agents?.length ?? 0}`;
                }}
                className={cn(
                  'flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-[13px] hover:bg-panel-2',
                  a.id === resolvedAgentId && 'bg-panel-2 font-medium',
                )}
              >
                <span aria-hidden="true" className="grid h-5 w-5 flex-none place-items-center rounded-full bg-accent text-[10px] font-bold text-accent-foreground">{a.name.slice(0, 1).toUpperCase()}</span>
                <span className="truncate">{a.name}</span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );

  const modeControls = (
    <div className="flex flex-none items-center gap-1">
      <button
        type="button"
        onClick={() => setFastEnabled((on) => !on)}
        aria-pressed={fastEnabled}
        aria-label={fastEnabled ? tr('ui.quickAsk.fastModeOn') : tr('ui.quickAsk.fastModeOff')}
        title={fastEnabled ? tr('ui.quickAsk.fastModeOnHint') : tr('ui.quickAsk.fastModeOffHint')}
        className={cn(
          'grid h-8 w-8 flex-none place-items-center rounded-full transition',
          fastEnabled
            ? 'bg-accent/20 text-accent-ink ring-1 ring-accent/50 hover:bg-accent/30'
            : 'bg-panel-2 text-fg-dim hover:text-fg',
        )}
      >
        <BoltIcon />
      </button>
      <button
        type="button"
        onClick={() => setComputerMode((on) => !on)}
        aria-pressed={computerMode}
        aria-label={computerMode ? tr('ui.quickAsk.computerModeOn') : tr('ui.quickAsk.computerModeOff')}
        title={tr('ui.quickAsk.computerModeHint')}
        className={cn(
          'grid h-8 w-8 flex-none place-items-center rounded-full transition',
          computerMode
            ? 'bg-accent text-accent-foreground hover:brightness-105'
            : 'bg-panel-2 text-fg-dim hover:text-fg',
        )}
      >
        <MonitorIcon />
      </button>
    </div>
  );

  const inputPlaceholder = computerMode
    ? targetWindow?.app
      ? tr('ui.quickAsk.doInApp', { app: targetWindow.app })
      : tr('ui.quickAsk.doOnScreen')
    : turns.length
      ? tr('ui.quickAsk.askAFollowUp')
      : agentName
        ? tr('ui.quickAsk.askAgentAnything', { agentName })
        : tr('ui.quickAsk.askAnything');

  const voicePrompt = computerMode && targetWindow?.app
    ? tr('ui.quickAsk.sayWhatToDoInApp', { app: targetWindow.app })
    : tr('ui.quickAsk.tapToTalk');

  // What sits right above the pill besides the answer cards.
  let note: { text: string; tone: 'dim' | 'danger'; action?: () => void } | null = null;
  if (noAgents) note = { text: tr('ui.quickAsk.createAnAgentInThe'), tone: 'dim' };
  else if (effectiveMode === 'voice' && voice.error) note = { text: voice.error, tone: 'danger' };

  return (
    <div className="flex h-dvh flex-col justify-end overflow-hidden text-fg">
      <div ref={contentRef} className="flex max-h-full min-h-0 flex-col items-center gap-2.5 px-5 pb-3 pt-4">
        <div ref={scrollRef} className="min-h-0 w-full overflow-y-auto">
          <div ref={cardsRef} className="flex w-full flex-col items-center gap-2.5" aria-live="polite">
            {turns.map((turn, index) => {
              const newest = index === turns.length - 1;
              if (newest && waiting) {
                return (
                  <p key={turn.id} className="max-w-full truncate rounded-full border border-line bg-panel px-3.5 py-1.5 text-[13px] text-fg-dim shadow-md">
                    “{turn.question}”
                  </p>
                );
              }
              if (!newest && !opened.has(turn.id)) {
                return (
                  <button
                    key={turn.id}
                    type="button"
                    onClick={() => setOpened((s) => new Set(s).add(turn.id))}
                    className="flex w-full items-center gap-3 rounded-2xl border border-line bg-panel px-5 py-2.5 text-left text-[13px] opacity-75 shadow-md transition hover:opacity-100"
                  >
                    <b className="min-w-0 flex-1 truncate font-semibold">{turn.question}</b>
                    <span className="flex-none font-mono text-[11px] text-fg-dim">{tr('ui.quickAsk.tapToOpen')}</span>
                  </button>
                );
              }
              const upgradingLabel = turn.busy && !turn.answer
                ? (turn.model ? tr('ui.quickAsk.switchingToModel', { model: turn.model }) : tr('ui.quickAsk.switchingToFullModel'))
                : (turn.model ? tr('ui.quickAsk.upgradedToModel', { model: turn.model }) : tr('ui.quickAsk.upgradedToFullModel'));
              const normalizedReason = turn.upgradingReason?.trim() ?? '';
              const showReasonDetail = Boolean(
                normalizedReason &&
                normalizedReason !== DEFAULT_UPGRADING_REASON &&
                normalizedReason !== tr('ui.quickAsk.switchingToFullModel'),
              );
              const showFastFooter = isRetryableFastTurn(turn);

              return (
                <article key={turn.id} className="w-full overflow-hidden rounded-2xl border border-line bg-panel shadow-lg">
                  <div className="px-5 py-3.5 text-[14px] leading-relaxed">
                    <p className="mb-2 font-semibold">{turn.question}</p>
                    {(turn.upgrading || turn.upgradingReason) && (
                      <div
                        role="status"
                        className="mb-2.5 flex items-center gap-2 rounded-lg border border-accent/40 bg-accent/10 px-3 py-1.5 text-[12px] text-accent-ink"
                      >
                        <span
                          aria-hidden="true"
                          className={cn(
                            'h-1.5 w-1.5 flex-none rounded-full bg-accent-ink',
                            turn.busy && !turn.answer && 'animate-pulse',
                          )}
                        />
                        <span className="min-w-0 truncate font-medium">{upgradingLabel}</span>
                        {showReasonDetail && (
                          <span className="min-w-0 truncate text-fg-dim">· {normalizedReason}</span>
                        )}
                      </div>
                    )}
                    {turn.handoff && (
                      <div className="mt-1 rounded-xl border border-line bg-bg/70 p-3">
                        <p className="text-[13px] font-medium text-fg">{turn.handoff.summary}</p>
                        <div className="mt-2.5 flex flex-wrap items-center gap-2">
                          <button
                            type="button"
                            onClick={() => openInChat()}
                            className="inline-flex h-8 items-center rounded-lg bg-accent px-3 text-[12px] font-medium text-accent-foreground transition hover:brightness-105"
                          >
                            {tr('ui.quickAsk.openLiveChatShortcut')}
                          </button>
                          <button
                            type="button"
                            onClick={hide}
                            className="inline-flex h-8 items-center rounded-lg border border-line bg-panel px-3 text-[12px] text-fg-dim transition hover:bg-panel-2 hover:text-fg"
                          >
                            {tr('ui.quickAsk.dismissShortcut')}
                          </button>
                        </div>
                      </div>
                    )}
                    {turn.computerStarted && (
                      <div
                        role="status"
                        className="mt-1 flex items-start gap-2.5 rounded-xl border border-accent/40 bg-accent/10 px-3 py-2.5 text-[13px]"
                      >
                        <span className="mt-0.5 flex-none text-accent-ink"><MonitorIcon /></span>
                        <div className="min-w-0 flex-1">
                          <p className="font-medium text-fg">
                            {turn.computerStarted.kind === 'show'
                              ? (turn.computerStarted.app
                                ? tr('ui.quickAsk.showingInApp', { app: turn.computerStarted.app })
                                : tr('ui.quickAsk.showingOnScreen'))
                              : (turn.computerStarted.app
                                ? tr('ui.quickAsk.workingInApp', { app: turn.computerStarted.app })
                                : tr('ui.quickAsk.workingOnScreen'))}
                          </p>
                          {turn.computerStarted.goal && (
                            <p className="truncate text-[12px] text-fg-dim">{turn.computerStarted.goal}</p>
                          )}
                        </div>
                      </div>
                    )}
                    {turn.answer && <MarkdownMessage content={turn.answer} />}
                    {turn.busy && turn.liveStatus && (
                      <div
                        role="status"
                        className="mt-1.5 flex items-center gap-2 text-[12px] text-fg-dim"
                      >
                        <span
                          aria-hidden="true"
                          className="h-1.5 w-1.5 flex-none animate-pulse rounded-full bg-accent-ink"
                        />
                        <span className="min-w-0 truncate">{turn.liveStatus}</span>
                      </div>
                    )}
                    {turn.busy && turn.liveTool && turn.liveTool.label !== turn.liveStatus && (
                      <div
                        role="status"
                        className="mt-1.5 flex items-center gap-2 font-mono text-[11.5px] text-fg-dim"
                      >
                        <span
                          aria-hidden="true"
                          className="h-1.5 w-1.5 flex-none animate-pulse rounded-full bg-accent-ink"
                        />
                        <span className="min-w-0 truncate">{turn.liveTool.label}</span>
                      </div>
                    )}
                    {(turn.pendingApprovals ?? []).map((approval) => (
                      <div
                        key={approval.requestId}
                        role="region"
                        aria-label={tr('ui.quickAsk.approvalNeeded')}
                        className="mt-2 rounded-xl border border-accent/40 bg-bg/70 p-3"
                      >
                        <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[11px]">
                          <span className="font-medium uppercase tracking-wide text-accent-ink">
                            {tr('ui.quickAsk.approvalNeeded')}
                          </span>
                          {approval.toolName && approval.toolName !== approval.summary && (
                            <code className="rounded bg-panel-2 px-1.5 py-0.5 font-mono text-[11px] text-fg-dim">
                              {approval.toolName}
                            </code>
                          )}
                          {approval.riskLevel && (
                            <span
                              className={cn(
                                'rounded px-1.5 py-0.5 font-mono text-[10.5px] uppercase',
                                ['high', 'critical'].includes(approval.riskLevel.toLowerCase())
                                  ? 'bg-danger/15 text-danger-ink'
                                  : 'bg-panel-2 text-fg-dim',
                              )}
                            >
                              {approval.riskLevel}
                            </span>
                          )}
                        </div>
                        <p className="mt-0.5 break-words text-[13px] font-medium text-fg">
                          {approval.summary}
                        </p>
                        {approval.reason && (
                          <p className="mt-0.5 break-words text-[12px] text-fg-dim">
                            {approval.reason}
                          </p>
                        )}
                        {approval.scriptPreview && (
                          <pre className="mt-2 max-h-40 overflow-auto whitespace-pre-wrap break-words rounded border border-line bg-panel-2 p-2 font-mono text-[11px] text-fg">
                            {approval.scriptPreview}
                          </pre>
                        )}
                        {approval.paramsPreview && (
                          <pre className="mt-2 max-h-40 overflow-auto whitespace-pre-wrap break-words rounded border border-line bg-panel-2 p-2 font-mono text-[11px] text-fg-dim">
                            {approval.paramsPreview}
                          </pre>
                        )}
                        {approval.error && (
                          <p role="alert" className="mt-1.5 text-[12px] text-danger-ink">
                            {approval.error}
                          </p>
                        )}
                        <div className="mt-2.5 flex flex-wrap items-center gap-2">
                          {!approval.requiresMainWindow && (
                            <button
                              type="button"
                              disabled={Boolean(approval.submitting)}
                              onClick={() => void respondToApproval(turn.id, approval.requestId, true)}
                              className="inline-flex h-8 items-center rounded-lg bg-accent px-3 text-[12px] font-medium text-accent-foreground transition hover:brightness-105 disabled:opacity-50"
                            >
                              {tr('ui.quickAsk.approve')}
                            </button>
                          )}
                          <button
                            type="button"
                            disabled={Boolean(approval.submitting)}
                            onClick={() => void respondToApproval(turn.id, approval.requestId, false)}
                            className="inline-flex h-8 items-center rounded-lg border border-line bg-panel px-3 text-[12px] text-fg transition hover:bg-panel-2 disabled:opacity-50"
                          >
                            {tr('ui.quickAsk.deny')}
                          </button>
                          <button
                            type="button"
                            onClick={() => openInChat()}
                            className="inline-flex h-8 items-center rounded-lg border border-line bg-panel px-3 text-[12px] text-fg-dim transition hover:bg-panel-2 hover:text-fg"
                          >
                            {tr('ui.quickAsk.openInMainWindow')}
                          </button>
                        </div>
                      </div>
                    ))}
                    {turn.pendingQuestion && (
                      <div
                        role="status"
                        className="mt-2 rounded-xl border border-accent/40 bg-bg/70 p-3"
                      >
                        <p className="break-words text-[13px] font-medium text-fg">
                          {turn.pendingQuestion.prompt}
                        </p>
                        <div className="mt-2.5 flex flex-wrap items-center gap-2">
                          <button
                            type="button"
                            onClick={() => openInChat()}
                            className="inline-flex h-8 items-center rounded-lg bg-accent px-3 text-[12px] font-medium text-accent-foreground transition hover:brightness-105"
                          >
                            {tr('ui.quickAsk.openInMainWindow')}
                          </button>
                        </div>
                      </div>
                    )}
                    {turn.busy && !turn.answer && !turn.error && !turn.upgrading && !turn.upgradingReason && !turn.handoff && !turn.computerStarted && !turn.liveStatus && !turn.liveTool && !(turn.pendingApprovals?.length) && !turn.pendingQuestion && (
                      <p className="text-fg-dim">{tr('ui.quickAsk.thinking')}</p>
                    )}
                    {turn.error && <p role="alert" className="text-danger-ink">{turn.error}</p>}
                    {showFastFooter && (
                      <div className="mt-2.5 flex items-center justify-between gap-2 border-t border-line/60 pt-2 text-[11.5px]">
                        <span className="inline-flex min-w-0 items-center gap-1 font-mono text-fg-dim">
                          <span aria-hidden="true" className="flex-none">⚡</span>
                          <span className="min-w-0 truncate">{formatFastModelBadge(turn)}</span>
                        </span>
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => retryDeepRef.current(turn)}
                          title={newest ? tr('ui.quickAsk.deepRetryShortcut') : tr('ui.quickAsk.deepRetry')}
                          className="inline-flex flex-none items-center gap-1.5 rounded-md border border-line bg-bg/70 px-2 py-0.5 font-mono text-[11px] text-fg-dim transition hover:border-accent/50 hover:text-fg disabled:opacity-50"
                        >
                          <span>{tr('ui.quickAsk.deepRetry')}</span>
                          {newest && <kbd className="text-[10px] opacity-75">{tr('ui.quickAsk.shiftEnterKey')}</kbd>}
                        </button>
                      </div>
                    )}
                  </div>
                  {newest && !turn.handoff && hints}
                </article>
              );
            })}
            {note && (
              <p
                role="alert"
                className={cn(
                  'max-w-full rounded-full border border-line bg-panel px-3.5 py-1.5 text-[12.5px] shadow-md',
                  note.tone === 'danger' ? 'text-danger-ink' : 'text-fg-dim',
                )}
              >
                {note.text}
                {note.action && (
                  <button type="button" onClick={note.action} className="ml-2 text-accent-ink hover:underline">{tr('ui.voiceInput.setItUpInSettings')}</button>
                )}
              </p>
            )}
          </div>
        </div>

        <div ref={bottomRef} className="flex w-full flex-none flex-col items-center gap-2">
          {showTargetChip && (
            <div ref={chipRef} className="relative flex max-w-full justify-center">
              <div
                className={cn(
                  'flex max-w-full items-center gap-1.5 rounded-full border bg-panel px-2.5 py-1 text-[12px] shadow-md transition',
                  computerMode ? 'border-accent text-fg' : 'border-line text-fg-dim',
                )}
              >
                <span className={cn('flex-none', computerMode ? 'text-accent-ink' : 'text-fg-dim')}>
                  <MonitorIcon />
                </span>
                <button
                  ref={windowTriggerRef}
                  type="button"
                  onClick={() => void toggleWindowPicker()}
                  aria-haspopup="listbox"
                  aria-expanded={windowPickerOpen}
                  aria-label={targetWindow ? tr('ui.quickAsk.switchTargetWindow') : tr('ui.quickAsk.pickWindow')}
                  className="flex min-w-0 items-center gap-1.5 text-left transition hover:text-fg"
                >
                  {targetWindow ? (
                    <>
                      {targetWindow.app && <span className="max-w-[180px] truncate font-medium text-fg">{targetWindow.app}</span>}
                      {targetWindow.app && targetWindow.title && targetWindow.title !== targetWindow.app && (
                        <span aria-hidden="true" className="flex-none text-fg-dim">·</span>
                      )}
                      {targetWindow.title && targetWindow.title !== targetWindow.app && (
                        <span className="max-w-[240px] truncate text-fg-dim">{targetWindow.title}</span>
                      )}
                      {!targetWindow.app && !targetWindow.title && (
                        <span className="font-medium text-fg">#{targetWindow.window_id}</span>
                      )}
                    </>
                  ) : (
                    <span className="font-medium text-fg">{tr('ui.quickAsk.pickWindow')}</span>
                  )}
                  <span aria-hidden="true" className="flex-none text-[10px] text-fg-dim">▾</span>
                </button>
                {targetWindow && (
                  <button
                    type="button"
                    onClick={() => {
                      setTargetWindow(null);
                      setWindowPickerOpen(false);
                    }}
                    aria-label={tr('ui.quickAsk.clearTargetWindow')}
                    title={tr('ui.quickAsk.clearTargetWindow')}
                    className="grid h-4 w-4 flex-none place-items-center rounded-full text-[12px] leading-none text-fg-dim transition hover:bg-panel-2 hover:text-fg"
                  >
                    <span aria-hidden="true">×</span>
                  </button>
                )}
              </div>
              {windowPickerOpen && (
                <div
                  ref={pickerRef}
                  aria-busy={loadingWindows}
                  className="absolute bottom-full left-1/2 z-20 mb-1.5 max-h-56 w-72 max-w-[calc(100vw-2.5rem)] -translate-x-1/2 overflow-y-auto rounded-xl border border-line bg-panel p-1 shadow-xl"
                >
                  {loadingWindows ? (
                    <p role="status" className="px-2.5 py-2 text-[12px] text-fg-dim">{tr('ui.quickAsk.loadingWindows')}</p>
                  ) : availableWindows.length === 0 ? (
                    <p role="status" className="px-2.5 py-2 text-[12px] text-fg-dim">{tr('ui.quickAsk.noOpenWindows')}</p>
                  ) : (
                    <div role="listbox" aria-label={tr('ui.quickAsk.targetWindows')}>
                      {availableWindows.map((win) => {
                        const selected = win.window_id === targetWindow?.window_id;
                        return (
                          <button
                            key={win.window_id}
                            type="button"
                            role="option"
                            aria-selected={selected}
                            onClick={() => {
                              setTargetWindow(win);
                              setWindowPickerOpen(false);
                            }}
                            className={cn(
                              'flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-[12.5px] hover:bg-panel-2',
                              selected && 'bg-panel-2 font-medium',
                            )}
                          >
                            <span className="flex-none text-fg-dim"><MonitorIcon /></span>
                            <span className="min-w-0 flex-1 truncate">
                              {win.app && <span className="font-medium text-fg">{win.app}</span>}
                              {win.app && win.title && win.title !== win.app && (
                                <span className="text-fg-dim"> · {win.title}</span>
                              )}
                              {!win.app && win.title && <span className="text-fg">{win.title}</span>}
                              {!win.app && !win.title && <span className="font-medium text-fg">#{win.window_id}</span>}
                            </span>
                          </button>
                        );
                      })}
                    </div>
                  )}
                </div>
              )}
            </div>
          )}

          <div className="flex w-full justify-center">
            {effectiveMode === 'voice' ? (
              <div
                data-tauri-drag-region
                className={cn(
                  'flex h-14 w-[440px] max-w-full items-center gap-2 rounded-full border bg-panel pl-2.5 pr-2 shadow-xl transition',
                  computerMode ? 'border-accent' : 'border-line',
                )}
              >
                {avatar}
                {thinking ? (
                  <ThinkingDots />
                ) : voice.needsSetup ? (
                  <button
                    type="button"
                    onClick={openVoiceSettings}
                    title={tr('ui.quickAsk.voiceNeedsSetup')}
                    className="h-10 min-w-0 flex-1 truncate rounded-full px-3 text-[13px] text-fg-dim hover:bg-panel-2 hover:text-fg"
                  >
                    {tr('ui.quickAsk.setUpVoice')}
                  </button>
                ) : listening ? (
                  <div className="min-w-0 flex-1" role="status" aria-label={tr('ui.quickAsk.listening')}>
                    <Waveform analyser={voice.analyser} className="h-8 text-accent-ink" />
                  </div>
                ) : (
                  <button
                    type="button"
                    onClick={resume}
                    disabled={voice.status === 'starting'}
                    className="h-10 min-w-0 flex-1 truncate rounded-full px-3 text-[13px] text-fg-dim hover:bg-panel-2 hover:text-fg"
                  >
                    {voice.status === 'starting' ? tr('ui.quickAsk.listening') : voicePrompt}
                  </button>
                )}
                {modeControls}
                <button
                  type="button"
                  onClick={() => setMode('keyboard')}
                  aria-label={tr('ui.quickAsk.typeInstead')}
                  title={tr('ui.quickAsk.typeInstead')}
                  className="grid h-[38px] w-[38px] flex-none place-items-center rounded-full bg-panel-2 text-fg transition hover:brightness-110"
                >
                  <KeyboardIcon />
                </button>
              </div>
            ) : (
              <form
                onSubmit={onSubmit}
                data-tauri-drag-region
                className={cn(
                  'flex h-14 w-full items-center gap-2 rounded-2xl border bg-panel pl-2.5 pr-2 shadow-xl transition',
                  computerMode ? 'border-accent' : 'border-line',
                )}
              >
                {avatar}
                <label htmlFor="quick-ask-input" className="sr-only">{tr('ui.quickAsk.askCognitrix')}</label>
                <input
                  id="quick-ask-input"
                  ref={inputRef}
                  value={question}
                  onChange={(e) => setQuestion(e.target.value)}
                  onKeyDown={onInputKey}
                  placeholder={inputPlaceholder}
                  autoComplete="off"
                  className="min-w-0 flex-1 border-0 bg-transparent text-[17px] outline-none placeholder:text-fg-dim"
                />
                {modeControls}
                <button
                  type="button"
                  onClick={() => setMode('voice')}
                  aria-label={tr('ui.quickAsk.talkInstead')}
                  title={voice.needsSetup ? tr('ui.quickAsk.voiceInputEnableLocalWhisper') : tr('ui.quickAsk.talkInstead')}
                  className="grid h-[38px] w-[38px] flex-none place-items-center rounded-full bg-accent text-accent-foreground transition hover:brightness-105"
                >
                  <MicIcon />
                </button>
              </form>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
