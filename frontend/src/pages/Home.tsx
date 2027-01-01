import { Fragment, Suspense, lazy, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent as ReactKeyboardEvent } from 'react';
import { ChatHorizon } from '@/components/ThemeArtwork';
import { ChatMessageRow } from '@/components/ChatMessageRow';
import { RunHeader, useRunFolds } from '@/components/RunHeader';
import type { RunPreviewState, RunStep } from '@/lib/toolSummary';
import { headerRows, runOfStepRow, turnRuns } from '@/lib/turnRuns';
import { answerWords } from '@/components/ThinkingBlock';
import { chillStatus, turnThought } from '@/lib/turnThought';
import { QuoteChips, SelectionReply } from '@/components/SelectionReply';
import { withQuotes } from '@/lib/quoteReply';
import { WaitingMessages, type WaitingMessage } from '@/components/WaitingMessages';
import { nextStep } from '@/lib/proactive';
import { applyWaitingOrder, hasOpenOverlay, isAtOrNearBottom, isInteractiveElement, isPlainKey, stripThinking } from '@/lib/chatShortcuts';
import { useSession, type ChatMessage, type ToolArtifact, type ToolUse } from '@/context/SessionContext';
import { useSSE, type SSEEvent } from '@/hooks/useSSE';
import { useEventStream } from '@/hooks/useEventStream';
import { useUiActionBus } from '@/hooks/useUiActionBus';
import { fetchChatRuns, replayBoundary, useChatRuns, type ChatRunSummary } from '@/hooks/useChatRuns';
import { parseSavedReply } from '@/lib/savedReply';
import { useResource } from '@/hooks/useResource';
import { LIGHT } from '@/lib/sharedGet';
import { api, errorMessage } from '@/lib/api';
import { desktop, isDesktop } from '@/lib/desktop';
import { replyPreview, useOptionalNotifications } from '@/context/NotificationsContext';
import { AGENTS_CHANGED_EVENT, hasFastMode } from '@/lib/providers';
import {
  ACTION_PACING_LEVELS,
  SERVICE_TIERS,
  actionPacingLabel,
  actionPacingShort,
  extractHistoryServiceTiers,
  extractReturnedTier,
  formatReturnedTier,
  normalizeActionPacing,
  normalizeServiceTier,
  serviceTierLabel,
  serviceTierShort,
  supportsServiceTier,
  type ActionPacing,
  type ServiceTier,
} from '@/lib/speed';
import { composerBtn, composerPopover } from '@/components/composerStyles';
import { cn } from '@/lib/utils';
import { parseChatEntries, toChatMessages } from '@/lib/transcript';
import { Button } from '@/lib/components/ui/button';
import { ComputerPanel } from '@/components/ComputerPanel';
import { ArtifactViewer } from '@/components/artifacts/ArtifactViewer';
import { AppViewPanel } from '@/components/appviews/AppViewPanel';
import { announceAppViewUpdate, appViewFrom, listAppViews, onOpenAppView, type AppViewSummary } from '@/lib/appViews';
import { onCardAction, parseCard, requestCardAction } from '@/lib/cards';
import { hydrateSessionCardStates } from '@/lib/cardStateStore';
import { registerInteractiveCard } from '@/lib/interactiveCardRegistry';
import { copyBackMessage, useChatChanges, type ChangeSource } from '@/lib/fileChanges';
import { ChangesCards } from '@/components/changes/ChangesCard';
import { ChangesPanel } from '@/components/changes/ChangesPanel';
import { FileViewer } from '@/components/files/FileViewer';
import { listFiles, onOpenFile, parseFileRefs, type ProducedFileDetails } from '@/lib/producedFiles';
import { parseLookedPage } from '@/lib/pageContent';
import {
  currentViewport,
  isSafeInternalRoute,
  parseNoticesFromOutcome,
  parseWidgetsFromOutcome,
  stageTargetToRoute,
  type ActiveViewSnapshot,
  type ActiveViewStageSnapshot,
  type StageLink,
} from '@/lib/uiActions';
import { useOptionalTheme } from '@/context/ThemeContext';
import { PanelButton, PanelCard } from '@/components/cards/PanelCard';
import { ChatApprovalCard } from '@/components/ChatApprovalCard';
import { AccessRequestCard } from '@/components/AccessRequestCard';
import { Tier2ApprovalCard, isAppControlApproval } from '@/components/widgets';
import { announceArtifactUpdate, onArtifactUpdate, onOpenArtifact, parseStamp, publishedFrom, type ArtifactList } from '@/lib/artifactPages';
import { desktopName, getChatSandbox, sandboxStatus, setChatSandbox, type ChatSandbox, type SandboxDesktop } from '@/lib/sandbox';
import { RecordingCards } from '@/components/RecordingCard';
import { useRecordings } from '@/hooks/useRecordings';
import { parseRecordingEvent, placeRecordings } from '@/lib/recordings';
import { ChatSidebar, loadSidebarOpen, saveSidebarOpen, type SidebarActivity, type SidebarDesktop, type SidebarWaiting } from '@/components/ChatSidebar';
import { loadDrawerOpen, newDraftKey, saveDrawerOpen } from '@/lib/terminals';
import { QuestionCard, type QuestionAnswer, type QuestionRequest } from '@/components/QuestionCard';
import { MicButton, VoiceBar, VoiceNotice, useVoiceInput } from '@/components/VoiceInput';
import { LiveVoiceButton, LiveVoicePanel } from '@/components/LiveVoice';
import { useLiveVoice, type LiveVoiceOptions } from '@/hooks/useLiveVoice';
import { useRealtimeVoice, type RealtimeActiveTool } from '@/hooks/useRealtimeVoice';
import { getLiveVoicePrefs } from '@/lib/liveVoice';
import { SideQuestionButton, SideQuestionsPanel } from '@/components/SideQuestions';
import { insertTranscript } from '@/lib/voice';
import FolderChips from '@/components/FolderChips';
import ComposerMenu from '@/components/ComposerMenu';
import AutoApproveConfirm from '@/components/AutoApproveConfirm';
import ContinueOnDeviceDialog from '@/components/ContinueOnDeviceDialog';
import { useAutoApprove } from '@/lib/autoApprove';
import { SwarmCard } from '@/components/SwarmCard';
import { stageSwarmsSignature, useChatSwarms } from '@/lib/swarms';
import ChatModelPicker, { type ChatModel } from '@/components/ChatModelPicker';
import { LimitsGauge, OutOfUsageCard } from '@/components/HarnessLimits';
import { getChatFolders, setChatFolders, type WorkFolder } from '@/lib/folders';
import { useDeviceFolders } from '@/lib/useDeviceFolders';
import { getSendKey, isSendKey } from '@/lib/preferences';
import { SendKeyHint } from '@/components/SendKeyHint';
import { AgentBadge } from '@/components/StartChat';
import { AgentPickerChip, NewChatGreeting, newChatSuggestions } from '@/components/NewChatGreeting';
import { useOptionalUser } from '@/context/AppContext';
import { agentModel, type PickTarget, type PickerAgent, type PickerTeam } from '@/lib/agentPicker';
import { takeChatAutoSend, takeChatDraft, takeChatPendingActiveView, type PendingActiveViewResult } from '@/lib/chatDraft';
import { createDraftStore, useDraftHasText } from '@/lib/composerDraft';
import { DraftTextarea } from '@/components/DraftTextarea';
import { useLatestCallback } from '@/hooks/useLatestCallback';
import { useStickToBottom } from '@/hooks/useStickToBottom';
import { useTailWindow } from '@/hooks/useTailWindow';
import { usePaginatedChat } from '@/hooks/usePaginatedChat';
import { Link, useLocation, useNavigate, useSearchParams } from 'react-router-dom';
import { CHATS_EDITED, chatHref, chatsStale, isPopoutSearch, newChatHref, setChatNav, withPopout, type ChatsEditedDetail } from '@/lib/chatNav';
import { compareChatTimeDesc, type ChatRanOn } from '@/lib/chatGroups';
import { getSpeechPrefs, setSpeechPrefs, speakText, stopSpeaking } from '@/lib/speech';
import { setViewingChat } from '@/lib/chatPresence';
import { scriptCode, useApprovalResponse, type ApprovalRequest } from '@/hooks/useApprovalResponse';
import { useApprovalSeen } from '@/hooks/useApprovalSeen';
import { useIsPhone } from '@/hooks/useIsPhone';
import { ACCEPT_ATTR, attachmentLimitsForHost, checkFiles, type Attachment } from '@/lib/chatAttachments';
import { uploadAttachmentsForChat } from '@/lib/chunkedUpload';
import { tr, dateLocale, getLanguage, setLanguage, LANGUAGES, type LanguageCode } from '@/lib/i18n';
import ComputerChip from '@/components/ComputerChip';
import { devicesApi, pendingRunsOnSave, type RunsOn, type SyncDevice } from '@/lib/syncDevices';
import { PcScreenPanel } from '@/components/PcScreen';
import { getChatComputer, listBrowsers, listDevices, pendingChatComputerSave, setChatComputer, type PairedDevice } from '@/lib/devices';
import { getChatTeam, getProject, listProjects, newProjectChatHref, projectSwatch, setChatTeam, type Project } from '@/lib/projects';
import { ChillScreen, ModeSwitch, type ChillRailItem } from '@/components/chill/ChillScreen';
import { repliesOf, splitTurns, type ChillTurn } from '@/lib/chillTurns';
import { FileCards } from '@/components/files/FileCards';
import { ChillPageCard } from '@/components/chill/ChillPageCard';
import { madeInTurn, usedComputer } from '@/lib/chillMade';
import { ComputerPreview } from '@/components/ComputerPreview';
import { InfoCard } from '@/components/cards/InfoCard';
import { FilesShelf } from '@/components/files/FilesShelf';
import { ProjectBreadcrumb } from '@/components/ProjectBreadcrumb';
import { ThreadDoneBanner, ThreadDoneButton, ThreadDoneHint } from '@/components/ThreadDone';
import { canMarkDone } from '@/lib/threadDone';
import { CHILL_PATH, isModeSwitchKey, setShellMode, setUiMode, useShellMode } from '@/lib/uiMode';
import { stageTargetToActiveViewStage, usePublishViewContext } from '@/context/ActiveViewContext';
import { useOptionalStage } from '@/context/StageContext';
import { normalizeStageTarget, stageTargetKey, type StageKind } from '@/lib/stage';
import { TOGGLE_LIVE_VOICE_EVENT } from '@/components/AmbientRail';
import { indexChangedFiles, matchChangedFile } from '@/lib/changedFileMatch';


interface ConvoSummary {
  id: string;
  title: string;
  datetime?: string;
  updated_at?: string;
  message_count: number;
  /** Set when an agent started this chat. */
  started_by?: { agent_id: string; agent_name: string; session_id?: string | null } | null;
  pinned?: boolean;
  archived?: boolean;
  /** Screen recordings are made of this chat's runs. */
  record?: boolean;
  snoozed_until?: string | null;
  settled?: boolean;
  settled_at?: string | null;
}

/** An earlier message being reworded; sending replaces it and what followed. */
interface Rework {
  turn: number;
  index: number;
  expected: string;
  /** The turn was sent with files or images: keep it and them, redo the answer. */
  keep?: boolean;
}

// xterm is big: load the drawer only when a terminal opens.
const TerminalDrawer = lazy(() => import('@/components/terminal/TerminalDrawer').then((m) => ({ default: m.TerminalDrawer })));

/** The note the server keeps after a turn with uploaded files. */
const UPLOAD_NOTE = '[User uploaded files, readable with your file tools:]';
const isUploadNote = (m: ChatMessage) => m.role === 'user' && m.content.startsWith(UPLOAD_NOTE);
const isUserTurn = (m: ChatMessage) => m.role === 'user' && !m.steered && !!m.content.trim() && !isUploadNote(m);
/** A turn sent with files or images can't be resent: the resend would lose them. */
const carriesUploads = (all: ChatMessage[], index: number) => {
  const message = all[index];
  const next = all[index + 1];
  return !!message?.artifacts?.length || /(^|\n)📎 /.test(message?.content || '')
    || (!!next && next.role === 'user' && (isUploadNote(next) || !next.content.trim()));
};

/** One row of the combined chat list: a chat with an agent or a team. */
interface ChatSummary extends ConvoSummary {
  kind: 'agent' | 'team';
  agent_id: string | null;
  team_id: string | null;
  running?: boolean;
  waiting?: boolean;
  project_id?: string | null;
  ran_on?: ChatRanOn | null;
}

const sessionKey = (agentId: string) => `chatSession:${agentId}`;
/** A screen wide enough for panels beside the chat (Tailwind's md). */
const isWideScreen = () => typeof window === 'undefined' || !window.matchMedia || window.matchMedia('(min-width: 768px)').matches;
const STOP_RECONCILE_DELAY_MS = 4_000;
// Quiet seconds in the middle of a reply before "Still working…" shows.
const QUIET_AFTER_MS = 4_000;
// How long after the server took a turn a run poll that doesn't list it
// counts as the turn having ended (the server lists a run within a second or two).
const UNSEEN_RUN_GRACE_MS = 15_000;

// ── Attachments ──
/** Id prefix for messages held on the page until a new chat has its id. */
const HELD_PREFIX = 'held-';

type EditSource =
  | { type: 'artifact'; artifact: ToolArtifact }
  | { type: 'attachment'; attachmentId: string };

interface Skill {
  name: string;
  description: string;
  category?: string;
  argument_hint?: string;
  tags?: string[];
}

const humanizeToolName = (name: string) => name.replace(/_/g, ' ');

/** Keep a chat's model in this browser too (shown at once when the chat opens). */
function rememberChatModel(sid: string, next: ChatModel | null) {
  try {
    if (next) localStorage.setItem(`chatModel:${sid}`, JSON.stringify(next));
    else localStorage.removeItem(`chatModel:${sid}`);
  } catch { /* not persisted */ }
}

interface ComposerDialOption {
  value: string;
  label: string;
  detail?: string;
}

function ComposerDial({
  icon,
  value,
  chipLabel,
  ariaLabel,
  listboxLabel,
  title,
  active,
  options,
  onChange,
  testId,
}: {
  icon: JSX.Element;
  value: string;
  chipLabel: string;
  ariaLabel: string;
  listboxLabel: string;
  title: string;
  active: boolean;
  options: readonly ComposerDialOption[];
  onChange: (value: string) => void;
  testId?: string;
}) {
  const [open, setOpen] = useState(false);
  const listboxId = useId();
  const rootRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const optionRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const pendingFocusRef = useRef<number | null>(null);
  const selectedIndex = Math.max(0, options.findIndex((o) => o.value === value));

  const focusOption = (index: number) => {
    const clamped = Math.max(0, Math.min(options.length - 1, index));
    optionRefs.current[clamped]?.focus();
  };

  const openMenu = (index = selectedIndex) => {
    pendingFocusRef.current = index;
    setOpen(true);
  };

  const closeMenu = (restoreFocus: boolean) => {
    setOpen(false);
    if (restoreFocus) triggerRef.current?.focus();
  };

  useEffect(() => {
    if (!open) return;
    const target = pendingFocusRef.current ?? selectedIndex;
    pendingFocusRef.current = null;
    optionRefs.current[Math.max(0, Math.min(options.length - 1, target))]?.focus();
    const onDown = (e: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        setOpen(false);
        triggerRef.current?.focus();
      }
    };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [open, options.length, selectedIndex]);

  const onTriggerKeyDown = (e: ReactKeyboardEvent<HTMLButtonElement>) => {
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      openMenu(open ? (selectedIndex + 1) % options.length : selectedIndex);
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      openMenu(open ? (selectedIndex - 1 + options.length) % options.length : options.length - 1);
    } else if (e.key === 'Home' && open) {
      e.preventDefault();
      focusOption(0);
    } else if (e.key === 'End' && open) {
      e.preventDefault();
      focusOption(options.length - 1);
    }
  };

  const onOptionKeyDown = (e: ReactKeyboardEvent<HTMLButtonElement>, index: number) => {
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      focusOption((index + 1) % options.length);
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      focusOption((index - 1 + options.length) % options.length);
    } else if (e.key === 'Home') {
      e.preventDefault();
      focusOption(0);
    } else if (e.key === 'End') {
      e.preventDefault();
      focusOption(options.length - 1);
    } else if (e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation();
      closeMenu(true);
    } else if (e.key === 'Tab') {
      closeMenu(false);
    }
  };

  return (
    <div ref={rootRef} className="relative flex-none">
      <button
        ref={triggerRef}
        type="button"
        data-testid={testId}
        onClick={() => (open ? closeMenu(false) : openMenu(selectedIndex))}
        onKeyDown={onTriggerKeyDown}
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={open ? listboxId : undefined}
        aria-label={ariaLabel}
        title={title}
        className={cn(
          composerBtn,
          active && 'bg-accent/10 text-accent-ink hover:bg-accent/20 hover:text-accent-ink',
          open && !active && 'bg-panel-2 text-fg',
        )}
      >
        {icon}
        <span className="text-[12px] font-medium">{chipLabel}</span>
      </button>
      {open && (
        <>
          <div aria-hidden className="fixed inset-0 z-40 bg-black/40 md:hidden" onClick={() => closeMenu(false)} />
          <div
            id={listboxId}
            role="listbox"
            aria-label={listboxLabel}
            className={cn(composerPopover, 'md:min-w-[12.5rem] md:w-56 md:max-w-[calc(100vw-2rem)] md:p-1')}
          >
            <div aria-hidden className="mx-auto mb-2 h-1 w-9 rounded-full bg-line md:hidden" />
            {options.map((opt, idx) => {
              const on = opt.value === value;
              return (
                <button
                  key={opt.value || 'default'}
                  ref={(el) => { optionRefs.current[idx] = el; }}
                  type="button"
                  role="option"
                  aria-selected={on}
                  onKeyDown={(e) => onOptionKeyDown(e, idx)}
                  onClick={() => { onChange(opt.value); closeMenu(true); }}
                  className={cn(
                    'flex w-full items-start gap-2 rounded-md px-2.5 py-2 text-left text-[12px] hover:bg-panel-2 focus-visible:bg-panel-2 focus-visible:outline-none md:py-1.5',
                    on ? 'text-accent-ink' : 'text-fg-dim hover:text-fg',
                  )}
                >
                  <span aria-hidden className="mt-0.5 w-2.5 flex-none font-mono">{on ? '✓' : ''}</span>
                  <span className="min-w-0 flex-1">
                    <span className="block font-medium text-fg">{opt.label}</span>
                    {opt.detail && <span className="block text-[11px] text-fg-dim">{opt.detail}</span>}
                  </span>
                </button>
              );
            })}
          </div>
        </>
      )}
    </div>
  );
}

const SPEED_DIAL_OPTIONS: readonly ComposerDialOption[] = [
  { value: '', get label() { return tr('ui.home.default'); }, get detail() { return tr('ui.home.followAgentOrAppSpeed'); } },
  ...SERVICE_TIERS.map((tier) => ({ value: tier.value, label: tier.label, detail: tier.detail })),
];

const PACING_DIAL_OPTIONS: readonly ComposerDialOption[] = [
  { value: '', get label() { return tr('ui.home.default'); }, get detail() { return tr('ui.home.followAppComputerActionPacing'); } },
  ...ACTION_PACING_LEVELS.map((level) => ({ value: level.value, label: level.label, detail: level.detail })),
];

const EMPTY_APPROVAL_IDS: ReadonlySet<string> = new Set();

function parseRunSteps(raw: unknown): RunStep[] | null {
  if (!Array.isArray(raw)) return null;
  const steps: RunStep[] = [];
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue;
    const rec = item as Record<string, unknown>;
    const title = typeof rec.title === 'string' ? rec.title.trim() : '';
    if (!title) continue;
    const rawStatus = typeof rec.status === 'string' ? rec.status.trim().toLowerCase() : '';
    const status: RunStep['status'] =
      rawStatus === 'done' || rawStatus === 'completed'
        ? 'done'
        : rawStatus === 'in_progress' || rawStatus === 'running'
          ? 'in_progress'
          : rawStatus === 'failed' || rawStatus === 'error'
            ? 'failed'
            : rawStatus === 'skipped' || rawStatus === 'cancelled' || rawStatus === 'canceled'
              ? 'skipped'
              : 'pending';
    steps.push({ title, status });
  }
  return steps;
}

function mergeRunPreview(
  prev: RunPreviewState | null,
  event: Record<string, unknown>,
): RunPreviewState {
  const windowLabel = typeof event.window_label === 'string' && event.window_label.trim()
    ? event.window_label.trim()
    : typeof event.window === 'string' && event.window.trim()
      ? event.window.trim()
      : undefined;
  const toolName = typeof event.tool_name === 'string' && event.tool_name.trim()
    ? event.tool_name.trim()
    : typeof event.tool === 'string' && event.tool.trim()
      ? event.tool.trim()
      : undefined;
  const image = typeof event.image === 'string' && event.image ? event.image : undefined;
  const width = typeof event.width === 'number' && Number.isFinite(event.width) ? event.width : undefined;
  const height = typeof event.height === 'number' && Number.isFinite(event.height) ? event.height : undefined;
  const point = event.point && typeof event.point === 'object' && !Array.isArray(event.point)
    ? (event.point as RunPreviewState['point'])
    : undefined;
  if (image) {
    return {
      image,
      width,
      height,
      window: windowLabel,
      tool: toolName,
      point,
      updatedAt: Date.now(),
    };
  }
  return {
    ...prev,
    ...(windowLabel !== undefined ? { window: windowLabel } : {}),
    ...(toolName !== undefined ? { tool: toolName } : {}),
    ...(point !== undefined ? { point } : {}),
    updatedAt: Date.now(),
  };
}

export default function Home({ chill = false }: { chill?: boolean } = {}) {
  const chillRef = useRef(chill);
  chillRef.current = chill;
  // The address names the chat on screen: /home?chat=<id>. A link, a bookmark
  // or the back button opens that chat; opening a chat here updates the address.
  const [searchParams, setSearchParams] = useSearchParams();
  const popout = isPopoutSearch(searchParams);
  const shellMode = useShellMode();
  const stage = useOptionalStage();
  const stageActive = shellMode === 'stage' && !popout && !chill && stage !== null;
  const stageOpenStage = stage?.openStage ?? null;
  const stageCloseStage = stage?.closeStage ?? null;
  const stageCloseTab = stage?.closeTab ?? null;
  const stageToggleStage = stage?.toggleStage ?? null;
  const stageRegisterChatSlots = stage?.registerChatSlots ?? null;
  const hasStageContext = stage !== null;
  const stageInspectorOpen = Boolean(
    stageActive
    && stage.isOpen
    && stage.activeTarget?.kind === 'files'
    && stage.activeTarget.mode === 'inspector',
  );
  const stageSnapshotRef = useRef({
    stageActive,
    isOpen: stage?.isOpen ?? false,
    activeTarget: stage?.activeTarget ?? null,
  });
  stageSnapshotRef.current = {
    stageActive,
    isOpen: stage?.isOpen ?? false,
    activeTarget: stage?.activeTarget ?? null,
  };
  const { messages, addMessage, attachArtifactsToLatestUser: attachArtifactsToLatestUserFromSession, addArtifactsToLastUser, appendToLastMessage, appendThinkingDelta, setIsStreaming, addToolCall, resolveToolCall, applyCardDelta, attachFilesMade, stopRunningTools, failRunningTools, markTurnDuration, markThinkingTime, markReplySaved, clearMessages, setMessages } = useSession();
  const attachArtifactsToLatestUser = attachArtifactsToLatestUserFromSession ?? addArtifactsToLastUser;
  const messagesRef = useRef(messages);
  messagesRef.current = messages;
  /** The reply's text since its last tool call, as it streams: read when the
   *  turn ends, before a re-render brings `messages` up to date. */
  const replyTextRef = useRef('');
  const user = useOptionalUser();
  const themeCtx = useOptionalTheme();
  const refreshTheme = themeCtx?.refresh;
  // The message box's text lives in a small store, not in this page's state,
  // so typing re-draws the box only (see lib/composerDraft.ts).
  const [draft] = useState(() => createDraftStore(takeChatDraft()));
  const [initialPendingActiveView] = useState(takeChatPendingActiveView);
  const pendingActiveViewRef = useRef<PendingActiveViewResult>(initialPendingActiveView);
  const setInput = draft.set;
  const hasInput = useDraftHasText(draft);
  const [waiting, setWaiting] = useState(false); // sent, before first token
  const [streaming, setStreaming] = useState(false); // actively streaming a reply
  const [stopping, setStopping] = useState(false);
  const stoppingRef = useRef(false);
  stoppingRef.current = stopping;
  const [stopError, setStopError] = useState<string | null>(null);
  const [planning, setPlanning] = useState<string | null>(null); // transient status (e.g. multi-step)
  const [liveSteps, setLiveSteps] = useState<RunStep[] | null>(null);
  const [liveGist, setLiveGist] = useState<string>('');
  const [livePreview, setLivePreview] = useState<RunPreviewState | null>(null);
  const [previewDismissed, setPreviewDismissed] = useState(false);
  const resetLiveActivity = useCallback(() => {
    setLiveSteps(null);
    setLiveGist('');
    setLivePreview(null);
    setPreviewDismissed(false);
  }, []);
  // The page already shows "a reply is being written". Every piece of a
  // reply would otherwise set the three states above again, a hundred times
  // a second, and React can run this whole page once more for a state set to
  // what it already is.
  const writingRef = useRef(false);
  writingRef.current = !waiting && streaming && planning === null;
  // Counts turns that ended with a reply, for the notice raised after it is drawn.
  const [repliedTick, setRepliedTick] = useState(0);
  const [rework, setRework] = useState<Rework | null>(null);
  // Sent while the agent works; read after its current step (steering).
  const [waitingMsgs, setWaitingMsgs] = useState<WaitingMessage[]>([]);
  const waitingMsgsRef = useRef(waitingMsgs);
  waitingMsgsRef.current = waitingMsgs;
  const reorderReqRef = useRef(0);
  const [steerError, setSteerError] = useState<string | null>(null);
  // Messages the agent never got to (the turn ended first): sent next.
  const resendRef = useRef<string | null>(null);
  // Bumped to make the resend effect look at resendRef again.
  const [resendTick, setResendTick] = useState(0);
  const [reworkError, setReworkError] = useState<string | null>(null);
  const transcriptRef = useRef<HTMLDivElement | null>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const isPhone = useIsPhone();

  // Voice input: the transcript goes in at the cursor, ready to edit.
  const voice = useVoiceInput({
    onText: (text) => {
      const el = inputRef.current;
      setInput((current) => {
        const start = el ? Math.min(el.selectionStart ?? current.length, current.length) : current.length;
        const end = el ? Math.min(el.selectionEnd ?? start, current.length) : start;
        const next = insertTranscript(current, text, start, end);
        requestAnimationFrame(() => {
          const box = inputRef.current;
          if (!box) return;
          box.focus();
          box.setSelectionRange(next.cursor, next.cursor);
        });
        return next.value;
      });
    },
  });

  // Composer attachments (images → vision, other files → agent workspace).
  const [attachments, setAttachments] = useState<Attachment[]>([]);
  // Bits of an agent's reply picked with Reply: sent as quotes on top of the next message.
  const [quotes, setQuotes] = useState<string[]>([]);
  const quotesRef = useRef(quotes);
  quotesRef.current = quotes;
  const addQuote = useCallback((text: string) => {
    setQuotes((prev) => (prev.includes(text) ? prev : [...prev, text]));
    requestAnimationFrame(() => inputRef.current?.focus());
  }, []);
  const quoteFromFile = useCallback((text: string) => {
    setFileExpanded(false);
    addQuote(text);
  }, [addQuote]);
  const removeQuote = useCallback((index: number) => {
    setQuotes((prev) => prev.filter((_, i) => i !== index));
  }, []);
  const [editSource, setEditSource] = useState<EditSource | null>(null);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [dragOver, setDragOver] = useState(false);
  const attachmentsRef = useRef(attachments);
  const ownedPreviewUrlsRef = useRef(new Set<string>());
  attachmentsRef.current = attachments;

  const revokePreviewUrl = useCallback((url?: string) => {
    if (!url || !ownedPreviewUrlsRef.current.delete(url)) return;
    URL.revokeObjectURL(url);
  }, []);

  useEffect(() => () => {
    for (const url of ownedPreviewUrlsRef.current) URL.revokeObjectURL(url);
    ownedPreviewUrlsRef.current.clear();
  }, []);

  // Slash-skills menu: typing `/name` shows matching skills to insert. The message
  // is sent as normal text — the agent loads the skill via its load_skill tool.
  const [skills, setSkills] = useState<Skill[] | null>(null);
  const [skillIndex, setSkillIndex] = useState(0);
  const [menuHidden, setMenuHidden] = useState(false);
  // The `/token` under the cursor (anywhere in the message), or null.
  const [slash, setSlash] = useState<{ query: string; start: number } | null>(null);
  const slashRef = useRef(slash);
  slashRef.current = slash;

  // A slash command is the word under the cursor that starts with `/` — it may
  // sit at the start, middle, or end of the message.
  const updateSlash = useCallback((value: string, cursor: number) => {
    const m = value.slice(0, cursor).match(/(?:^|\s)\/(\S*)$/);
    setSlash(m ? { query: m[1].toLowerCase(), start: cursor - m[1].length - 1 } : null);
  }, []);

  useEffect(() => {
    if (slash && skills === null) {
      // Guard: a proxy/error page could return non-array data — never let that
      // crash the composer (filteredSkills would throw on .filter).
      api.get('/skills')
        .then((r) => setSkills(Array.isArray(r.data) ? r.data : []))
        .catch(() => setSkills([]));
    }
  }, [slash, skills]);

  const skillQuery = slash?.query ?? null;

  const filteredSkills = useMemo(() => {
    if (skillQuery === null || !skills) return [] as Skill[];
    const startsWith = (n: string) => (n.toLowerCase().startsWith(skillQuery) ? 0 : 1);
    // No cap — a bare "/" lists every skill; the menu scrolls (max-h-64).
    return skills
      .filter((s) => s.name.toLowerCase().includes(skillQuery))
      .sort((a, b) => startsWith(a.name) - startsWith(b.name) || a.name.localeCompare(b.name));
  }, [skills, skillQuery]);

  const skillMenuOpen = !menuHidden && skillQuery !== null && filteredSkills.length > 0;
  useEffect(() => { setSkillIndex(0); }, [skillQuery]);
  // Keep the highlighted option visible as you arrow through a long list.
  useEffect(() => {
    if (skillMenuOpen) document.getElementById(`skill-opt-${skillIndex}`)?.scrollIntoView({ block: 'nearest' });
  }, [skillIndex, skillMenuOpen]);

  const selectSkill = useCallback((s: Skill) => {
    const sl = slashRef.current;
    const prev = inputRef.current?.value ?? '';
    const start = sl ? sl.start : 0;
    let end = start + 1;
    while (end < prev.length && !/\s/.test(prev[end])) end++;
    const insert = `/${s.name} `;
    const caret = start + insert.length;
    setInput(prev.slice(0, start) + insert + prev.slice(end));
    setMenuHidden(false);
    setSlash(null);
    requestAnimationFrame(() => {
      const el = inputRef.current;
      if (el) { el.focus(); el.selectionStart = el.selectionEnd = caret; }
    });
  }, [setInput]);

  // Web tool-approval prompts + the account's auto-approve everything switch.
  const [approvals, setApprovals] = useState<ApprovalRequest[]>([]);
  const activeApprovalIds = useMemo<ReadonlySet<string>>(
    () => (approvals.length === 0 ? EMPTY_APPROVAL_IDS : new Set(approvals.map((a) => a.request_id))),
    [approvals],
  );
  const respondApproval = useApprovalResponse(setApprovals);
  useApprovalSeen(approvals);
  const [question, setQuestion] = useState<QuestionRequest | null>(null);
  const questionRef = useRef<QuestionRequest | null>(question);
  questionRef.current = question;
  // Auto-approve everything: saved on the account, so the server answers
  // every card itself (browser, desktop app, chat apps, tasks).
  const autoApprove = useAutoApprove();
  const bypass = autoApprove.on;
  const [confirmAutoApprove, setConfirmAutoApprove] = useState(false);
  // Swarm: the agent splits the next messages' jobs across parallel workers.
  // The person's choice, per project ('' = chats outside a project); without
  // one, project chats have it on and other chats off (see swarmOn below).
  const [swarmChoice, setSwarmChoice] = useState<Record<string, boolean>>({});
  const swarmRef = useRef(false);
  const swarmPickedRef = useRef(false);
  // Reasoning level for this chat; '' keeps the agent's own setting.
  const [reasoning, setReasoning] = useState(() => {
    try { return localStorage.getItem('chatReasoningEffort') ?? ''; } catch { return ''; }
  });
  const reasoningRef = useRef(reasoning);
  reasoningRef.current = reasoning;
  const changeReasoning = (value: string) => {
    setReasoning(value);
    try { localStorage.setItem('chatReasoningEffort', value); } catch { /* not persisted */ }
  };
  // Per-turn model speed tier ('' follows the agent/app default).
  const [serviceTier, setServiceTier] = useState<ServiceTier>(() => {
    try { return normalizeServiceTier(localStorage.getItem('chatServiceTier')); } catch { return ''; }
  });
  const serviceTierRef = useRef<ServiceTier>(serviceTier);
  serviceTierRef.current = serviceTier;
  const speedProviderRef = useRef(false);
  const changeServiceTier = (value: string) => {
    const next = normalizeServiceTier(value);
    setServiceTier(next);
    try { localStorage.setItem('chatServiceTier', next); } catch { /* not persisted */ }
  };
  // Per-turn computer action pacing ('' follows the app default).
  const [actionPacing, setActionPacing] = useState<ActionPacing>(() => {
    try { return normalizeActionPacing(localStorage.getItem('chatActionPacing')); } catch { return ''; }
  });
  const actionPacingRef = useRef<ActionPacing>(actionPacing);
  actionPacingRef.current = actionPacing;
  const changeActionPacing = (value: string) => {
    const next = normalizeActionPacing(value);
    setActionPacing(next);
    try { localStorage.setItem('chatActionPacing', next); } catch { /* not persisted */ }
  };
  // Provider-returned service_tier badges keyed by assistant message id.
  const [servedTiers, setServedTiers] = useState<Record<string, string>>({});
  const pendingTurnTierRef = useRef<string | null>(null);
  const [tierTick, setTierTick] = useState(0);

  const postQuestionAction = useCallback(async (
    current: QuestionRequest,
    action: 'answer' | 'cancel' | 'stop_timer',
    answer?: QuestionAnswer,
  ) => {
    const isAutoSubmit = action === 'answer'
      && Boolean(answer && 'auto_submitted' in answer && answer.auto_submitted === true);
    try {
      await api.post('/agents/question', {
        request_id: current.request_id,
        action,
        ...answer,
      });
      if (action === 'stop_timer') {
        if (questionRef.current?.request_id === current.request_id) {
          questionRef.current = { ...questionRef.current, auto_submit_seconds: null, auto_submit_at: null };
        }
        setQuestion((pending) => pending?.request_id === current.request_id
          ? { ...pending, auto_submit_seconds: null, auto_submit_at: null }
          : pending);
      } else {
        const wasActive = questionRef.current?.request_id === current.request_id;
        if (wasActive) {
          questionRef.current = null;
          setQuestion((pending) => pending?.request_id === current.request_id ? null : pending);
          if (action !== 'cancel') setWaiting(true);
        }
      }
    } catch (error) {
      const status = (error as { response?: { status?: number } })?.response?.status;
      if (action === 'stop_timer' && (status === 404 || status === 409)) {
        if (questionRef.current?.request_id === current.request_id) {
          questionRef.current = { ...questionRef.current, auto_submit_seconds: null, auto_submit_at: null };
        }
        setQuestion((pending) => pending?.request_id === current.request_id
          ? { ...pending, auto_submit_seconds: null, auto_submit_at: null }
          : pending);
        return;
      }
      if (isAutoSubmit && status === 409) {
        return;
      }
      if (isAutoSubmit && status === 404) {
        const wasActive = questionRef.current?.request_id === current.request_id;
        if (wasActive) {
          questionRef.current = null;
          setQuestion((pending) => pending?.request_id === current.request_id ? null : pending);
          setWaiting(true);
        }
        return;
      }
      throw error;
    }
  }, []);

  const setAutoApproveOn = autoApprove.set;
  const toggleBypass = useCallback(() => {
    // Turning it on is asked first; turning it off is immediate.
    if (bypass) void setAutoApproveOn(false).catch(() => { /* stays on; the icon still shows it */ });
    else setConfirmAutoApprove(true);
  }, [bypass, setAutoApproveOn]);

  // Agent selection — chat + SSE must share one agent_id (they rendezvous on a
  // per-(user, agent) manager on the backend).
  const { data: agentsData, loading: agentsLoading, refetch: refetchAgents } = useResource<(PickerAgent & { folders?: WorkFolder[] | null; run_in_sandbox?: boolean; code_on_my_computer?: boolean })[]>('/agents', LIGHT);
  const agents = useMemo(() => (agentsData || []).filter((a) => a.id), [agentsData]);
  // The agents' sandboxed computer (one desktop per agent), when the server has it on.
  const [sandboxOn, setSandboxOn] = useState(false);
  const [computerOpen, setComputerOpen] = useState(false);
  // Take over on an agent's request: the computer panel opens with you in control of this desktop.
  const [takeOverRequest, setTakeOverRequest] = useState<{ desktop: string; at: number } | null>(null);
  // The artifact open beside the chat (same place as the computer panel), and
  // whether it is expanded to fill the window.
  const [artifactOpen, setArtifactOpen] = useState<string | null>(null);
  const [artifactExpanded, setArtifactExpanded] = useState(false);
  // A connected app's own screen open beside the chat (same place again).
  const [appViewOpen, setAppViewOpen] = useState<string | null>(null);
  const [appViewExpanded, setAppViewExpanded] = useState(false);
  // The chat's file changes open beside the chat (same place again), at a
  // source and file when opened from one.
  const [changesOpen, setChangesOpen] = useState<{ source?: string; path?: string; seq?: number } | null>(null);
  // Bumped on every open so re-clicking the same changed-file link re-applies its selection.
  const changesOpenSeq = useRef(0);
  const [changesExpanded, setChangesExpanded] = useState(false);
  // A file an agent made, open beside the chat (same place again).
  const [fileOpen, setFileOpen] = useState<string | null>(null);
  const [fileExpanded, setFileExpanded] = useState(false);
  const closeFile = useCallback(() => {
    setFileOpen(null);
    setFileExpanded(false);
  }, []);
  const closeChanges = useCallback(() => {
    setChangesOpen(null);
    setChangesExpanded(false);
  }, []);
  const closeAppView = useCallback(() => {
    setAppViewOpen(null);
    setAppViewExpanded(false);
  }, []);
  const showArtifact = useCallback((id: string) => {
    setNewPageIds((prev) => {
      if (!prev.has(id)) return prev;
      const next = new Set(prev);
      next.delete(id);
      return next;
    });
    if (stageActive && stageOpenStage) {
      stageOpenStage({ kind: 'artifact', id }, { source: 'user' });
      return;
    }
    setComputerOpen(false);
    setFileOpen(null);
    setAppViewOpen(null);
    setChangesOpen(null);
    setArtifactOpen(id);
  }, [stageActive, stageOpenStage]);
  const closeArtifact = useCallback(() => {
    setArtifactOpen(null);
    setArtifactExpanded(false);
  }, []);
  useEffect(() => onOpenArtifact(showArtifact), [showArtifact]);
  const showFile = useCallback((id: string) => {
    if (stageActive && stageOpenStage) {
      stageOpenStage({ kind: 'files', mode: 'file', fileId: id }, { source: 'user' });
      return;
    }
    setComputerOpen(false);
    setArtifactOpen(null);
    setArtifactExpanded(false);
    setAppViewOpen(null);
    setChangesOpen(null);
    setFileOpen(id);
  }, [stageActive, stageOpenStage]);
  useEffect(() => onOpenFile(showFile), [showFile]);
  useEffect(() => {
    if (!fileExpanded) return;
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') setFileExpanded(false); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [fileExpanded]);
  const showAppView = useCallback((id: string) => {
    if (stageActive && stageOpenStage) {
      stageOpenStage({ kind: 'hosted_app', id, source: 'mcp_view' }, { source: 'user' });
      return;
    }
    setComputerOpen(false);
    setFileOpen(null);
    setChangesOpen(null);
    setArtifactOpen(null);
    setArtifactExpanded(false);
    setAppViewOpen(id);
  }, [stageActive, stageOpenStage]);
  useEffect(() => onOpenAppView(showAppView), [showAppView]);
  useEffect(() => {
    if (!appViewExpanded) return;
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') setAppViewExpanded(false); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [appViewExpanded]);
  useEffect(() => {
    if (!artifactExpanded) return;
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') setArtifactExpanded(false); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [artifactExpanded]);
  const [desktops, setDesktops] = useState<SandboxDesktop[]>([]);
  useEffect(() => {
    let alive = true;
    sandboxStatus()
      .then((s) => { if (alive) { setSandboxOn(s.enabled); setDesktops(s.desktops || []); } })
      .catch(() => alive && setSandboxOn(false));
    return () => { alive = false; };
  }, []);
  // The chat's side panel (computer preview, artifacts, files...).
  const [sidebarOpen, setSidebarOpen] = useState(() => loadSidebarOpen() === true && isWideScreen());
  const setSidebar = useCallback((open: boolean) => {
    setSidebarOpen(open);
    saveSidebarOpen(open);
  }, []);
  // Chill mode always talks to the main assistant; until it is known, the
  // one it used last.
  const [agentId, setAgentId] = useState<string>(() => (chill ? localStorage.getItem('chillAgentId') || '' : localStorage.getItem('selectedAgentId') || ''));
  const [chillMain, setChillMain] = useState<string | null | undefined>(undefined);
  useEffect(() => {
    if (!chill) return;
    let alive = true;
    api.get<{ main_assistant: { id: string } | null }>('/assistant/main')
      .then((r) => { if (alive) setChillMain(r.data?.main_assistant?.id ?? null); })
      .catch(() => { if (alive) setChillMain(null); });
    return () => { alive = false; };
  }, [chill]);

  // The first-run setup made the user's assistant: list it and switch to it.
  useEffect(() => {
    const onAgentsChanged = (event: Event) => {
      const id = (event as CustomEvent<string>).detail;
      // Switch only once the list has it, or the guard below would fall
      // back to the first agent.
      void refetchAgents({ silent: true }).then(() => {
        if (id) setAgentId(id);
      });
    };
    window.addEventListener(AGENTS_CHANGED_EVENT, onAgentsChanged);
    return () => window.removeEventListener(AGENTS_CHANGED_EVENT, onAgentsChanged);
  }, [refetchAgents]);

  // Conversations — server-side sessions per agent (task runs excluded).
  const convosPath = agentId ? `/sessions/agents/${agentId}?exclude_tasks=true` : null;
  const convosPathRef = useRef<string | null>(convosPath);
  convosPathRef.current = convosPath;
  const { data: convos, refetch: refetchConvos, loadedPath: convosLoadedPath } = useResource<ConvoSummary[]>(convosPath);
  // True once `convos` is this agent's list (not the previous agent's).
  const convosReady = convos !== null && convosLoadedPath === convosPath;

  // Every chat, with any agent or team, for the sidebar. Refreshed whenever
  // the current agent's list changes.
  const navigate = useNavigate();
  const location = useLocation();
  const { data: teamsData } = useResource<PickerTeam[]>('/teams');
  const teams = useMemo(() => (teamsData || []).filter((t) => t.id), [teamsData]);
  const { data: allChatsData, refetch: refetchAllChats, setData: setAllChatsData } = useResource<ChatSummary[]>('/sessions/chats');
  // This agent's list moved on (a turn ended, a chat was made): re-read the
  // combined list here and in the app sidebar.
  // Not when the list first arrives (opening the page, switching agents) or
  // right after CHATS_EDITED already refetched allChats.
  const convosSeenRef = useRef<string | null>(null);
  const skipNextConvosSyncRef = useRef(false);
  useEffect(() => {
    if (!convos) return;
    const first = convosSeenRef.current !== convosLoadedPath;
    convosSeenRef.current = convosLoadedPath;
    if (first) {
      skipNextConvosSyncRef.current = false;
      return;
    }
    if (skipNextConvosSyncRef.current) {
      skipNextConvosSyncRef.current = false;
      return;
    }
    void refetchAllChats({ silent: true });
    chatsStale();
  }, [convos, convosLoadedPath, refetchAllChats]);
  const agentById = useMemo(() => new Map(agents.map((a) => [a.id, a])), [agents]);
  const teamById = useMemo(() => new Map(teams.map((t) => [t.id, t])), [teams]);
  const allChats = useMemo(() => {
    const rows = (allChatsData || []).filter((c) =>
      c.kind === 'team' ? !!c.team_id && teamById.has(c.team_id) : !!c.agent_id && agentById.has(c.agent_id),
    );
    // The current agent's list is fresher (it refetches after each turn).
    const fresh = new Map((convos || []).map((c) => [c.id, c]));
    const merged = rows.map((c) => (fresh.has(c.id) ? { ...c, ...fresh.get(c.id)! } : c));
    for (const c of convos || []) {
      if (!merged.some((m) => m.id === c.id)) merged.push({ ...c, kind: 'agent', agent_id: agentId, team_id: null });
    }
    return merged.sort((a, b) =>
      Number(!!b.pinned) - Number(!!a.pinned)
      || compareChatTimeDesc(a.updated_at, b.updated_at));
  }, [allChatsData, convos, agentById, teamById, agentId]);

  // Who the user chatted with last (agent or team), newest first.
  const recentTargets = useMemo(() => {
    const seen = new Set<string>();
    const out: PickTarget[] = [];
    for (const c of allChats) {
      const target: PickTarget | null = c.kind === 'team'
        ? (c.team_id ? { kind: 'team', id: c.team_id } : null)
        : (c.agent_id ? { kind: 'agent', id: c.agent_id } : null);
      if (!target || seen.has(`${target.kind}:${target.id}`)) continue;
      seen.add(`${target.kind}:${target.id}`);
      out.push(target);
    }
    return out;
  }, [allChats]);
  // Kept false: new chats open on the greeting with an agent picker in the
  // composer rather than a separate who-to-talk-to screen.
  const [picking, setPicking] = useState(false);
  const convosSorted = useMemo(
    () => [...(convos || [])].sort((a, b) => compareChatTimeDesc(a.updated_at, b.updated_at)),
    [convos],
  );
  const convosRef = useRef(convosSorted);
  convosRef.current = convosSorted;

  // Conversations still working on the server, including ones the user left.
  const { runs: chatRuns, runningIds, refresh: refreshRuns } = useChatRuns(agentId || null);
  // The conversation whose running turn this page is following from the
  // server's run log (after coming back to it), not from its own stream.
  const [followSid, setFollowSid] = useState<string | null>(null);
  const followSidRef = useRef<string | null>(null);
  followSidRef.current = followSid;
  const runBaseRef = useRef<ChatMessage[]>([]);
  const activeRunRef = useRef<ChatRunSummary | null>(null);

  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const activeRef = useRef<string | null>(null);
  activeRef.current = activeSessionId;
  // Bumped by every chat load and every switch away: an older load that
  // answers late must not put its chat back on screen.
  const loadSeqRef = useRef(0);
  // The chat the person asked to open (a click, a link) that is not on screen
  // yet. While it is set, the restore effect and the address sync leave it be.
  const [linkedAtStart] = useState(() => new URLSearchParams(window.location.search).get('chat'));
  const openingChatRef = useRef<string | null>(linkedAtStart);
  // The same, for drawing: while a chat loads, show an empty transcript with
  // the box at the bottom instead of flashing the new-chat greeting.
  const [openingChat, setOpeningChatState] = useState<string | null>(linkedAtStart);
  const [loadingHistory, setLoadingHistory] = useState(false);
  const setOpeningChat = useCallback((id: string | null) => {
    openingChatRef.current = id;
    setOpeningChatState(id);
  }, []);
  // Never wait for ever: a chat that hasn't come after a while (the list or
  // the server never answered) stops holding the page.
  useEffect(() => {
    if (!openingChat) return;
    const timer = window.setTimeout(() => {
      if (openingChatRef.current === openingChat) setOpeningChat(null);
    }, 15000);
    return () => window.clearTimeout(timer);
  }, [openingChat, setOpeningChat]);

  // Approvals and questions from the chat on screen don't also notify.
  useEffect(() => {
    setViewingChat(activeSessionId);
    return () => setViewingChat(null);
  }, [activeSessionId]);

  // ── Incognito ──
  // Picked before a new chat's first message. The chat isn't listed, doesn't
  // use or change memory, and is deleted as soon as the person leaves it.
  const [incognito, setIncognito] = useState(false);
  const incognitoRef = useRef(false);
  incognitoRef.current = incognito;
  const incognitoSidRef = useRef<string | null>(null);
  useEffect(() => {
    const previous = incognitoSidRef.current;
    if (previous && activeSessionId !== previous) {
      incognitoSidRef.current = null;
      setIncognito(false);
      api.delete(`/sessions/${encodeURIComponent(previous)}`).catch(() => { /* swept after a day */ });
      return;
    }
    if (activeSessionId && incognitoRef.current && !previous) {
      incognitoSidRef.current = activeSessionId;
      // Never reopen it after a reload.
      if (agentId) localStorage.setItem(sessionKey(agentId), '');
    }
  }, [activeSessionId, agentId]);
  useEffect(() => () => {
    const left = incognitoSidRef.current;
    if (left) api.delete(`/sessions/${encodeURIComponent(left)}`).catch(() => {});
  }, []);
  // ── Model for this chat ──
  // The chat's model lives on the server (the person's pick here, or the
  // agent's own Switch Model). This page shows it and sends a model only
  // when the person changed the picker since the last message: an ordinary
  // send leaves the chat on whatever it is on now, so a stale tab, a send
  // before the lookup answered, or a switch this page hasn't seen never
  // undoes the agent's choice. Remembered per chat in this browser too.
  const [chatModel, setChatModel] = useState<ChatModel | null>(null);
  const chatModelRef = useRef<ChatModel | null>(null);
  chatModelRef.current = chatModel;
  // The person changed the picker and that hasn't gone with a message yet.
  const modelEditedRef = useRef(false);
  // Bumped by every change (the person's or the agent's): a lookup that
  // started before one is out of date and must not replace it.
  const modelVersionRef = useRef(0);
  const modelSidRef = useRef<string | null>(null);
  useEffect(() => {
    const previous = modelSidRef.current;
    modelSidRef.current = activeSessionId;
    if (!activeSessionId) {
      if (previous) {
        setChatModel(null);
        modelEditedRef.current = false;
      }
      return;
    }
    let saved: ChatModel | null = null;
    try {
      const raw = localStorage.getItem(`chatModel:${activeSessionId}`);
      saved = raw ? JSON.parse(raw) : null;
    } catch { /* not remembered */ }
    if (!previous && !saved && chatModelRef.current) {
      // A new chat's first message: it carried what was picked for it.
      rememberChatModel(activeSessionId, chatModelRef.current);
      modelEditedRef.current = false;
      return;
    }
    const remembered = saved && saved.provider && saved.model ? saved : null;
    setChatModel(remembered);
    modelEditedRef.current = false;
    // The chat's own record wins: the agent may have switched its model
    // (Switch Model), here or in another window, since this browser last saw it.
    const sid = activeSessionId;
    const version = ++modelVersionRef.current;
    api.get<{ chat_model: ChatModel | Record<string, never> | null }>(`/sessions/${encodeURIComponent(sid)}/model`)
      .then(({ data }) => {
        if (modelSidRef.current !== sid || modelVersionRef.current !== version || !data) return;
        if (data.chat_model == null) {
          // A chat from before the server kept it: this browser's pick goes
          // with the next message, once, so the server has it too.
          if (remembered) modelEditedRef.current = true;
          return;
        }
        const next = 'provider' in data.chat_model && data.chat_model.provider && data.chat_model.model
          ? { provider: data.chat_model.provider, model: data.chat_model.model } : null;
        setChatModel(next);
        rememberChatModel(sid, next);
      })
      .catch(() => { /* the chat's model stays as the server has it */ });
  }, [activeSessionId]);
  useEffect(() => {
    if (!activeRef.current) {
      setChatModel(null);
      modelEditedRef.current = false;
    }
  }, [agentId]);
  // The person picked a model (or the agent's own) in the chat box.
  const changeChatModel = (next: ChatModel | null) => {
    modelVersionRef.current += 1;
    modelEditedRef.current = true;
    chatModelRef.current = next;
    setChatModel(next);
    const sid = activeRef.current;
    if (sid) rememberChatModel(sid, next);
  };
  // The agent switched this chat's model: the picker follows, and nothing is
  // sent back (it is already the chat's model).
  const followChatModel = useCallback((sid: string | undefined, next: ChatModel | null) => {
    const chat = sid || activeRef.current;
    if (!chat) return;
    rememberChatModel(chat, next);
    if (chat !== activeRef.current) return;
    modelVersionRef.current += 1;
    modelEditedRef.current = false;
    chatModelRef.current = next;
    setChatModel(next);
  }, []);
  // Fast mode for this chat, for agents on a CLI that has one. null follows
  // the agent's own setting; a choice here is remembered per chat.
  const [fastChoice, setFastChoice] = useState<boolean | null>(null);
  const fastChoiceRef = useRef<boolean | null>(null);
  fastChoiceRef.current = fastChoice;
  const fastSidRef = useRef<string | null>(null);
  useEffect(() => {
    const previous = fastSidRef.current;
    fastSidRef.current = activeSessionId;
    if (!activeSessionId) {
      if (previous) setFastChoice(null);
      return;
    }
    let saved: boolean | null = null;
    try {
      const raw = localStorage.getItem(`chatFast:${activeSessionId}`);
      saved = raw === '1' ? true : raw === '0' ? false : null;
    } catch { /* not remembered */ }
    if (!previous && saved === null && fastChoiceRef.current !== null) {
      // A new chat's first message: keep what was picked for it.
      try { localStorage.setItem(`chatFast:${activeSessionId}`, fastChoiceRef.current ? '1' : '0'); } catch { /* not persisted */ }
      return;
    }
    setFastChoice(saved);
  }, [activeSessionId]);
  useEffect(() => {
    if (!activeRef.current) setFastChoice(null);
  }, [agentId]);
  const changeFast = (next: boolean) => {
    setFastChoice(next);
    const sid = activeRef.current;
    if (!sid) return;
    try { localStorage.setItem(`chatFast:${sid}`, next ? '1' : '0'); } catch { /* not persisted */ }
  };
  const waitingRef = useRef(false);
  waitingRef.current = waiting;

  const busy = waiting || streaming || question !== null;
  // Files the agent changed in this chat: the card under the last reply, the
  // side panel's Changes section and the diff viewer share one copy.
  const chatChanges = useChatChanges(activeSessionId, busy);
  const openChanges = useCallback((source?: string, path?: string) => {
    const seq = ++changesOpenSeq.current;
    if (stageActive && stageOpenStage) {
      stageOpenStage({ kind: 'files', mode: 'changes', source, path, seq }, { source: 'user' });
      return;
    }
    setComputerOpen(false);
    setFileOpen(null);
    setArtifactOpen(null);
    setArtifactExpanded(false);
    setAppViewOpen(null);
    setChangesOpen({ source, path, seq });
  }, [stageActive, stageOpenStage]);
  // Normalized once per distinct changed-file list (keyed by content so a poll
  // returning the same files keeps the callbacks, and the markdown, stable).
  const changedFilesKey = useMemo(() => {
    const sources = chatChanges.changes?.sources;
    if (!sources?.length) return '';
    return sources
      .map((src) => `${src.key}:${src.files.map((f) => `${f.full_path}\0${f.path}`).join('\x1f')}`)
      .join('\x1e');
  }, [chatChanges.changes]);
  const changedSourcesRef = useRef(chatChanges.changes?.sources);
  changedSourcesRef.current = chatChanges.changes?.sources;
  // eslint-disable-next-line react-hooks/exhaustive-deps -- keyed by content on purpose
  const changedFileIndex = useMemo(() => indexChangedFiles(changedSourcesRef.current), [changedFilesKey]);
  const findChangedFile = useCallback(
    (rawPath: string): { source: string; path: string } | null => matchChangedFile(changedFileIndex, rawPath),
    [changedFileIndex],
  );
  const canOpenChangedFile = useCallback((path: string) => Boolean(findChangedFile(path)), [findChangedFile]);
  const openChangedFile = useCallback((path: string) => {
    const hit = findChangedFile(path);
    if (hit) openChanges(hit.source, hit.path);
  }, [findChangedFile, openChanges]);
  const copyBack = useCallback((src: ChangeSource) => {
    if (src.project) void requestCardAction(copyBackMessage(src.project));
  }, []);
  useEffect(() => { closeChanges(); }, [activeSessionId, closeChanges]);
  useEffect(() => { closeFile(); }, [activeSessionId, closeFile]);
  useEffect(() => {
    if (!changesExpanded) return;
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') setChangesExpanded(false); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [changesExpanded]);
  const chatSwarms = useChatSwarms(incognito ? null : activeSessionId, busy);

  // Screen recordings: the ones still going (started, not yet stopped), told
  // by the stream for one chat at a time, and this chat's saved recordings.
  const [liveRecordings, setLiveRecordings] = useState<{ chat: string | null; ids: string[]; seen: number }>({ chat: null, ids: [], seen: 0 });
  // "Record this chat": the chat list's value, or what was just picked here
  // until the list carries it.
  const activeChat = allChats.find((c) => c.id === activeSessionId);
  const [recordChoice, setRecordChoice] = useState<{ chat: string; on: boolean } | null>(null);
  const listedRecord = !!activeChat?.record;
  useEffect(() => {
    // The list caught up with the pick (or moved on, e.g. the agent's Record Screen).
    setRecordChoice((choice) => (choice && choice.chat === activeSessionId && choice.on === listedRecord ? null : choice));
  }, [activeSessionId, listedRecord]);
  const recordOn = recordChoice && recordChoice.chat === activeSessionId ? recordChoice.on : listedRecord;
  // Read again when a turn starts or ends, and every few seconds while a
  // recorded chat is working, so a start the stream missed still shows.
  const { recordings: chatRecordings } = useRecordings(
    { chatId: incognito ? null : activeSessionId },
    { refreshKey: `${liveRecordings.seen}:${busy}`, live: busy && recordOn },
  );
  // A stop the stream missed still ends it: the server lists it as finished.
  const recordingNow = liveRecordings.chat === activeSessionId && liveRecordings.ids.some(
    (id) => !chatRecordings.some((r) => r.id === id && r.status !== 'recording'),
  );
  const busyRef = useRef(busy);

  // What this chat made (pages, documents), for its side panel.
  const [chatItems, setChatItems] = useState<ArtifactList | null>(null);
  const [newPageIds, setNewPageIds] = useState<Set<string>>(() => new Set());
  const loadChatItems = useCallback(async (sessionId: string | null) => {
    if (!sessionId) {
      setChatItems(null);
      return;
    }
    try {
      const { data } = await api.get<ArtifactList>('/artifact-pages', { params: { session_id: sessionId } });
      if (activeRef.current !== sessionId || !data) return;
      setChatItems({
        pages: Array.isArray(data.pages) ? data.pages : [],
        images: Array.isArray(data.images) ? data.images : [],
        files: Array.isArray(data.files) ? data.files : [],
        public_links: !!data.public_links,
      });
    } catch {
      // The panel keeps what it had; the chat itself is unaffected.
    }
  }, []);
  useEffect(() => {
    setChatItems(null);
    setNewPageIds(new Set());
    void loadChatItems(activeSessionId);
    if (activeSessionId) {
      void hydrateSessionCardStates(activeSessionId);
    }
  }, [activeSessionId, loadChatItems]);
  useEffect(() => {
    if (!busy) void loadChatItems(activeRef.current);
  }, [busy, loadChatItems]);
  // Files the agent made in this chat, for its side panel.
  const [chatFiles, setChatFiles] = useState<ProducedFileDetails[]>([]);
  useEffect(() => {
    const sid = activeSessionId;
    setChatFiles([]);
    if (!sid || busy) return;
    let alive = true;
    listFiles({ session_id: sid }).then((rows) => { if (alive && activeRef.current === sid) setChatFiles(rows.slice(0, 40)); }).catch(() => {});
    return () => { alive = false; };
  }, [activeSessionId, busy]);
  // Connected-app screens this chat opened, for its side panel.
  const [chatAppViews, setChatAppViews] = useState<AppViewSummary[]>([]);
  const [chatAppViewsStale, setChatAppViewsStale] = useState(0);
  useEffect(() => {
    // A screen belongs to its chat.
    setAppViewOpen(null);
    setAppViewExpanded(false);
    setChatAppViews([]);
  }, [activeSessionId]);
  useEffect(() => {
    const sid = activeSessionId;
    if (!sid) return;
    let alive = true;
    listAppViews(sid).then((rows) => { if (alive && activeRef.current === sid) setChatAppViews(Array.isArray(rows) ? rows : []); }).catch(() => {});
    return () => { alive = false; };
  }, [activeSessionId, busy, chatAppViewsStale]);
  useEffect(() => onArtifactUpdate((id) => {
    setNewPageIds((prev) => new Set(prev).add(id));
    void loadChatItems(activeRef.current);
  }), [loadChatItems]);

  // While the panel is open or the agent is working, keep an eye on whether
  // its desktop is running, so the live preview appears and goes by itself.
  // Workers keep going after the lead's turn ends, so watch while a swarm runs.
  const swarmWorking = chatSwarms.swarms.some((s) => s.status === 'running');
  useEffect(() => {
    if (!sandboxOn || !(sidebarOpen || stageInspectorOpen || busy || swarmWorking)) return;
    let alive = true;
    const check = () => {
      if (document.hidden) return;
      sandboxStatus().then((s) => alive && setDesktops(s.desktops || [])).catch(() => {});
    };
    check();
    const timer = window.setInterval(check, 5000);
    return () => { alive = false; window.clearInterval(timer); };
  }, [sandboxOn, sidebarOpen, stageInspectorOpen, busy, swarmWorking]);

  // Ctrl+. (Cmd+. on a Mac) opens and closes the panel.
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.defaultPrevented || chill || event.key !== '.' || !(event.ctrlKey || event.metaKey) || event.altKey || event.shiftKey) return;
      event.preventDefault();
      if (stageActive && stageToggleStage) {
        stageToggleStage();
        return;
      }
      // Same as the header button: with an artifact or the computer showing,
      // the shortcut closes the whole right column.
      if (sidebarOpen || artifactOpen || appViewOpen || computerOpen || changesOpen || fileOpen) {
        closeArtifact();
        closeAppView();
        closeChanges();
        closeFile();
        setComputerOpen(false);
        setSidebar(false);
      } else {
        setSidebar(true);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [chill, stageActive, stageToggleStage, sidebarOpen, artifactOpen, appViewOpen, computerOpen, changesOpen, fileOpen, closeArtifact, closeAppView, closeChanges, closeFile, setSidebar]);
  // Spoken replies: when a turn ends and "read replies aloud" is on, read the
  // answer. Sending a new message stops whatever was being read.
  // Live voice mode reads replies itself and keeps speaking across turns.
  const [liveVoice, setLiveVoice] = useState(false);
  /** Why the live model couldn't be used this time (voice mode then
   *  transcribes and reads aloud instead). Cleared when voice mode ends. */
  const [liveFallback, setLiveFallback] = useState<string | null>(null);
  const [liveEngine, setLiveEngine] = useState(() => getLiveVoicePrefs().engine);
  useEffect(() => {
    if (liveVoice) setLiveEngine(getLiveVoicePrefs().engine);
    else setLiveFallback(null);
  }, [liveVoice]);
  const liveVoiceRef = useRef(liveVoice);
  liveVoiceRef.current = liveVoice;
  const wasBusyRef = useRef(false);
  useEffect(() => {
    const wasBusy = wasBusyRef.current;
    wasBusyRef.current = busy;
    if (liveVoiceRef.current) return;
    if (busy && !wasBusy) stopSpeaking();
    if (!busy && wasBusy && question === null && getSpeechPrefs().autoRead) {
      const last = messagesRef.current[messagesRef.current.length - 1];
      if (last?.role === 'assistant' && last.content.trim()) void speakText(last.id, last.content);
    }
  }, [busy, question]);
  useEffect(() => () => stopSpeaking(), []);
  busyRef.current = busy;
  const turnGenerationRef = useRef(0);
  // When the server took this page's latest turn (its POST answered, or an
  // event of it arrived). Uploads can take a while before then, and the
  // server lists a run only after: the lost-end check counts from here.
  const turnAckRef = useRef<{ gen: number; at: number } | null>(null);
  const markTurnAck = useCallback(() => {
    if (turnAckRef.current?.gen !== turnGenerationRef.current) {
      turnAckRef.current = { gen: turnGenerationRef.current, at: Date.now() };
    }
  }, []);
  const stopFallbackRef = useRef<number | null>(null);
  const clearStopFallback = useCallback(() => {
    if (stopFallbackRef.current !== null) {
      window.clearTimeout(stopFallbackRef.current);
      stopFallbackRef.current = null;
    }
  }, []);

  useEffect(() => clearStopFallback, [clearStopFallback]);

  // ── Working folders ──
  // A chat's folders live on its session; a new chat shows the agent's own
  // default folders (none unless set on the agent) and sends any changes with
  // its first message.
  const [savedFolders, setSavedFolders] = useState<WorkFolder[] | null>(null);
  const [draftFolders, setDraftFolders] = useState<WorkFolder[] | null>(null);
  const draftFoldersRef = useRef<WorkFolder[] | null>(null);
  draftFoldersRef.current = draftFolders;
  const agentFolders = useMemo<WorkFolder[]>(
    () => agents.find((a) => a.id === agentId)?.folders ?? [],
    [agents, agentId],
  );
  useEffect(() => {
    // Switching chats or agents drops the new-chat draft. A new chat adopting
    // its id mid-turn keeps it until the saved list loads.
    if (!busyRef.current) setDraftFolders(null);
  }, [activeSessionId, agentId]);
  useEffect(() => {
    setSavedFolders(null);
    if (!activeSessionId || busy) return;
    let cancelled = false;
    getChatFolders(activeSessionId)
      .then((f) => { if (!cancelled) setSavedFolders(f); })
      .catch(() => {});
    return () => { cancelled = true; };
    // Re-read after each turn: an approved folder request changes the list.
  }, [activeSessionId, busy]);
  const shownFolders = savedFolders ?? draftFolders ?? agentFolders;
  const changeFolders = useCallback(async (next: WorkFolder[]) => {
    const sid = activeRef.current;
    if (sid) setSavedFolders(await setChatFolders(sid, next));
    else setDraftFolders(next);
  }, []);

  // ── Run in sandbox ──
  // A chat's shell, files and tests can work in the agents' sandboxed
  // computer. A new chat follows the agent's default until the person flips
  // it, and sends the choice with its first message.
  const [chatSandbox, setChatSandboxState] = useState<ChatSandbox | null>(null);
  const [draftSandbox, setDraftSandbox] = useState<boolean | null>(null);
  const draftSandboxRef = useRef<boolean | null>(null);
  draftSandboxRef.current = draftSandbox;
  useEffect(() => {
    if (!busyRef.current) setDraftSandbox(null);
  }, [activeSessionId, agentId]);
  // One sequence for every read and save of it, so an older answer never
  // lands over a newer one (a read started before a turn ended, or a toggle).
  const sandboxSeq = useRef(0);
  const readSandbox = useCallback((sid: string) => {
    const seq = ++sandboxSeq.current;
    getChatSandbox(sid)
      .then((v) => { if (sandboxSeq.current === seq && activeRef.current === sid) setChatSandboxState(v); })
      .catch(() => {});
  }, []);
  // Read when a chat opens (a running turn included) and again when a turn ends:
  // a new chat's first message saves the pick made before it, and an agent can
  // switch it in a turn. Only the latest read lands.
  const sandboxReadFor = useRef<string | null>(null);
  useEffect(() => {
    setChatSandboxState(null);
    ++sandboxSeq.current;
    sandboxReadFor.current = null;
  }, [activeSessionId]);
  useEffect(() => {
    if (!activeSessionId) return;
    if (busy && sandboxReadFor.current === activeSessionId) return;
    sandboxReadFor.current = activeSessionId;
    readSandbox(activeSessionId);
  }, [busy, activeSessionId, readSandbox]);
  // Code runs in the sandbox unless the agent is set to use this computer.
  const pickedAgent = agents.find((a) => a.id === agentId);
  const agentSandboxDefault = !!pickedAgent && (!!pickedAgent.run_in_sandbox || (!pickedAgent.code_on_my_computer && sandboxOn));
  const runInSandbox = chatSandbox ? chatSandbox.effective : (draftSandbox ?? agentSandboxDefault);
  const toggleSandbox = useCallback(async () => {
    const sid = activeRef.current;
    const next = !runInSandbox;
    if (sid) {
      const seq = ++sandboxSeq.current;
      try {
        const saved = await setChatSandbox(sid, next);
        if (sandboxSeq.current === seq && activeRef.current === sid) setChatSandboxState(saved);
      } catch {
        if (activeRef.current === sid) readSandbox(sid); /* show what is saved */
      }
    } else {
      setDraftSandbox(next);
    }
  }, [runInSandbox, readSandbox]);

  // ── The person's own paired PCs ──
  // A chat can work on one of them instead of its usual computer. A new chat
  // sends the pick with its first message.
  const [pcs, setPcs] = useState<PairedDevice[]>([]);
  // Linked browsers that let agents act in tabs: a chat can work there too.
  // Every linked browser, so a chat that works in one is known as that (not an unknown PC)
  // even when it can't act right now; only the ones that can are offered for a new pick.
  const [browsers, setBrowsers] = useState<PairedDevice[]>([]);
  const actBrowsers = useMemo(() => browsers.filter((b) => b.powers.includes('act')), [browsers]);
  const refreshPcs = useCallback(() => {
    listDevices().then(setPcs).catch(() => {});
    listBrowsers().then(setBrowsers).catch(() => {});
  }, []);
  useEffect(() => { refreshPcs(); }, [refreshPcs]);
  const [chatComputer, setChatComputerState] = useState<string | null>(null);
  // Ignore an outstanding read if the user switches chats or makes another choice.
  const computerSeq = useRef(0);
  const refreshComputer = useCallback((sid: string) => {
    const seq = ++computerSeq.current;
    getChatComputer(sid).then(({ computer }) => {
      if (activeRef.current === sid && computerSeq.current === seq) setChatComputerState(computer);
    }).catch(() => {});
  }, []);
  const [draftComputer, setDraftComputer] = useState<string | null>(null);
  const draftComputerRef = useRef<string | null>(null);
  draftComputerRef.current = draftComputer;
  // The person picked the draft's computer (the usual one included): it goes with the
  // first message, over a project's computer.
  const draftComputerPickedRef = useRef(false);
  useEffect(() => {
    if (!busyRef.current) { setDraftComputer(null); draftComputerPickedRef.current = false; }
  }, [activeSessionId]);
  useEffect(() => {
    setChatComputerState(null);
    if (activeSessionId) refreshComputer(activeSessionId);
  }, [activeSessionId, refreshComputer]);
  // An agent can move the chat to another computer from its next turn (Manage Paired
  // Computers 'use'): read it again when a turn ends, so the chip shows where the next one runs.
  useEffect(() => {
    if (!busy && activeSessionId) refreshComputer(activeSessionId);
  }, [busy, activeSessionId, refreshComputer]);
  const chatComputerId = activeSessionId ? chatComputer : draftComputer;

  // ── Runs on: which of the person's devices runs this chat's turns ──
  // An existing chat keeps its choice on the server. Only a new draft sends
  // the choice with its message.
  const [groupDevices, setGroupDevices] = useState<SyncDevice[]>([]);
  // Whether the device group has been read once (an open chat's folders wait for it).
  const [groupKnown, setGroupKnown] = useState(false);
  // False once Home unmounts, so late answers never set state on a torn-down page.
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);
  const refreshGroup = useCallback(() => {
    devicesApi.status()
      .then((s) => {
        if (mountedRef.current) setGroupDevices(s.grouped && s.mine ? s.devices.filter((d) => !d.removed_at) : []);
      })
      .catch(() => {})
      .finally(() => { if (mountedRef.current) setGroupKnown(true); });
  }, []);
  useEffect(() => { refreshGroup(); }, [refreshGroup]);
  const inDeviceGroup = groupDevices.length > 0;
  const hasOtherGroupDevices = groupDevices.some((d) => !d.this && !d.removed_at);
  const [handoffOpen, setHandoffOpen] = useState(false);
  useEffect(() => {
    setHandoffOpen(false);
  }, [activeSessionId, incognito]);
  const [draftRunsOn, setDraftRunsOn] = useState<string | null>(null);
  const [savedRunsOn, setSavedRunsOn] = useState<{ sid: string; view: RunsOn } | null>(null);
  const [savingRunsOn, setSavingRunsOn] = useState<string | null>(null);
  const failedRunsOnSave = useRef<string | null>(null);
  const runsOnSeq = useRef(0);
  const chatRunsOn = savedRunsOn?.sid === activeSessionId ? savedRunsOn?.view : null;
  const runsOn = activeSessionId ? chatRunsOn?.runs_on : draftRunsOn;
  const savingChatDevice = !!activeSessionId && savingRunsOn === activeSessionId;
  const runsRemotely = !incognito && inDeviceGroup && !!runsOn && !groupDevices.some((d) => d.this && d.id === runsOn);
  useEffect(() => {
    if (activeSessionId || incognito) setDraftRunsOn(null);
  }, [activeSessionId, incognito]);
  useEffect(() => {
    const seq = ++runsOnSeq.current;
    if (!activeSessionId || !inDeviceGroup || incognito || busy) return;
    devicesApi.runsOn(activeSessionId).then((r) => {
      if (runsOnSeq.current !== seq || activeRef.current !== activeSessionId) return;
      setSavedRunsOn({ sid: activeSessionId, view: r });
    }).catch(() => {});
  }, [activeSessionId, inDeviceGroup, busy, incognito]);
  // One pick in the computer chip: the chat's computer and the device that runs it,
  // saved in one request, so the two never disagree. Every pick is sent (a pick of
  // the saved value also clears a failed save), saves go in order, and Send waits
  // for them.
  const changeChoice = async (computer: string | null, device: string | null) => {
    const sid = activeRef.current;
    if (!sid) {
      setDraftComputer(computer);
      draftComputerPickedRef.current = true;
      setDraftRunsOn(device);
      return;
    }
    const seq = ++runsOnSeq.current;
    ++computerSeq.current;
    setSavingRunsOn(sid);
    failedRunsOnSave.current = null;
    setSteerError(null);
    try {
      const view = await devicesApi.setRunsOn(sid, device, computer);
      if (activeRef.current === sid && runsOnSeq.current === seq) {
        setSavedRunsOn({ sid, view });
        setChatComputerState(view.computer ?? null);
      }
    } catch (error) {
      if (activeRef.current === sid) {
        failedRunsOnSave.current = sid;
        setSteerError(errorMessage(error, tr('ui.runsOn.saveFailed')));
        refreshComputer(sid);
      }
    } finally {
      setSavingRunsOn((current) => current === sid ? null : current);
    }
  };
  // A chat in a browser keeps the agent's usual computer and folders: only
  // the tabs are the person's own.
  const inBrowser = !!chatComputerId && browsers.some((b) => b.id === chatComputerId);
  const chatPc = inBrowser ? null : chatComputerId;
  const chatPcDevice = chatPc ? pcs.find((d) => d.id === chatPc) ?? null : null;
  // Keep the picked PC's online state fresh while a chat works on it.
  useEffect(() => {
    if (!chatComputerId) return;
    const timer = setInterval(refreshPcs, 20000);
    return () => clearInterval(timer);
  }, [chatComputerId, refreshPcs]);
  // ── Project ──
  // /home?project=<id> starts a new chat in that project: it takes the
  // project's folders and computer, and the chat box shows the project.
  const [projectsList, setProjectsList] = useState<Project[]>([]);
  const refreshProjects = useCallback(() => {
    listProjects().then(setProjectsList).catch(() => {});
  }, []);
  useEffect(() => { refreshProjects(); }, [refreshProjects]);
  const [draftProject, setDraftProject] = useState<string | null>(null);
  const draftProjectRef = useRef<string | null>(null);
  draftProjectRef.current = draftProject;
  const stageProjectId = stageActive && stage?.isOpen && stage.activeTarget?.kind === 'project'
    ? (stage.activeTarget.id ?? null)
    : null;
  const hasChangesOpen = Boolean(changesOpen);
  const viewContextOverride = useMemo(() => {
    const classicStage: ActiveViewStageSnapshot | undefined = !stageActive
      ? artifactOpen
        ? { kind: 'artifact', id: artifactOpen }
        : appViewOpen
          ? { kind: 'hosted_app', id: appViewOpen }
          : computerOpen
            ? { kind: 'computer' }
            : fileOpen
              ? { kind: 'files', id: fileOpen, mode: 'file' }
              : hasChangesOpen
                ? { kind: 'files', mode: 'changes' }
                : undefined
      : undefined;
    return {
      session_id: activeSessionId || null,
      project_id: activeChat?.project_id || draftProject || stageProjectId || null,
      sidebar_open: stageActive ? stageInspectorOpen : sidebarOpen,
      ...(!stageActive ? { stage: classicStage ?? null } : {}),
    };
  }, [
    activeSessionId,
    activeChat?.project_id,
    draftProject,
    stageProjectId,
    stageActive,
    stageInspectorOpen,
    sidebarOpen,
    artifactOpen,
    appViewOpen,
    computerOpen,
    fileOpen,
    hasChangesOpen,
  ]);
  usePublishViewContext(viewContextOverride);
  // Which device an open chat runs on is read from the server: until then its
  // folders aren't shown as this install's or another device's.
  const runsOnKnown = incognito || !activeSessionId
    || (groupKnown && (!inDeviceGroup || savedRunsOn?.sid === activeSessionId));
  const folderDevice = runsRemotely ? groupDevices.find((d) => d.id === runsOn && !d.removed_at) ?? null : null;
  const deviceFolders = useDeviceFolders({
    sessionId: activeSessionId, device: folderDevice, busy, agentId, projectId: draftProject,
  });
  const { beforeSend: beforeSendFolders, reset: resetDeviceFolders } = deviceFolders;
  // A chat on a removed device: neither this install's folders nor any device's.
  const foldersUnavailable = !runsOnKnown || (runsRemotely && !folderDevice);
  // The picker starts over when the chat or its device changes (an open browser closes).
  const folderPickerKey = `${activeSessionId ?? 'new'}:${runsRemotely ? runsOn : 'here'}`;
  // ── Terminal drawer of a new chat ──
  // Its terminals are filed under a key of the draft's own until the chat is
  // saved; then they move to the chat, and the drawer stays as it was.
  const [terminalDraftKey, setTerminalDraftKey] = useState(newDraftKey);
  const terminalDraftKeyRef = useRef(terminalDraftKey);
  terminalDraftKeyRef.current = terminalDraftKey;
  // chat id -> the draft key it was saved from (this page's lifetime)
  const terminalAdopted = useRef<Record<string, string>>({});
  const terminalOpenRef = useRef(false);
  const [adoptedProject, setAdoptedProject] = useState<{ sid: string; pid: string } | null>(null);
  // The project of a chat the chat list leaves out (a swarm worker's), from
  // its Swarm card or the chat itself.
  const [sessionProject, setSessionProject] = useState<{ sid: string; pid: string } | null>(null);
  useEffect(() => {
    if (!activeSessionId || !draftProjectRef.current) return;
    // A new chat adopting its id keeps the project; opening another chat drops the draft.
    if (busyRef.current) setAdoptedProject({ sid: activeSessionId, pid: draftProjectRef.current });
    setDraftProject(null);
  }, [activeSessionId]);
  useEffect(() => {
    if (activeSessionId || !draftProject) return;
    const p = projectsList.find((x) => x.id === draftProject);
    if (!p) return;
    if (p.folders?.length) setDraftFolders(p.folders);
    if (p.computer === 'sandbox') { setDraftSandbox(true); setDraftComputer(null); draftComputerPickedRef.current = false; }
    else if (p.computer) { setDraftComputer(p.computer); draftComputerPickedRef.current = false; }
  }, [draftProject, projectsList, agentId, activeSessionId]);
  const chatProjectId = activeSessionId
    ? (allChatsData?.find((c) => c.id === activeSessionId)?.project_id
      ?? (adoptedProject?.sid === activeSessionId ? adoptedProject.pid : null)
      ?? (sessionProject?.sid === activeSessionId ? sessionProject.pid : null))
    : draftProject;
  const chatProject = chatProjectId ? projectsList.find((p) => p.id === chatProjectId) ?? null : null;
  const fetchedMissingProjectRef = useRef<string | null>(null);
  useEffect(() => {
    if (!chatProjectId) return;
    if (projectsList.some((p) => p.id === chatProjectId)) {
      fetchedMissingProjectRef.current = null;
      return;
    }
    if (fetchedMissingProjectRef.current === chatProjectId) return;
    fetchedMissingProjectRef.current = chatProjectId;
    refreshProjects();
  }, [chatProjectId, projectsList, refreshProjects]);
  // The chat's computer: in a project set to one shared sandbox every agent
  // works on the project's desktop (see projects/context.py sandbox_identity),
  // otherwise on its own.
  const projectDesktop = chatProject?.computer === 'sandbox' ? desktopName(`project-${chatProject.id}`) : null;
  const chatDesktopName = projectDesktop ?? (agentId ? desktopName(agentId) : null);
  const agentDesktop = useMemo(
    () => (chatDesktopName ? desktops.find((d) => d.running && d.name === chatDesktopName) ?? null : null),
    [desktops, chatDesktopName],
  );
  // Other agents working for this chat (a project team's or a swarm's
  // workers), on the desktop the server says each one's turns use, only
  // while it works: a planned or queued part has no screen yet.
  const workerDesktops = useMemo(() => {
    const out: SidebarDesktop[] = [];
    const seen = new Set(chatDesktopName ? [chatDesktopName] : []);
    for (const swarm of chatSwarms.swarms) {
      if (swarm.status !== 'running') continue;
      for (const w of swarm.workers) {
        const name = w.desktop;
        if (!name || seen.has(name) || !['running', 'reviewing'].includes(w.status)) continue;
        const desk = desktops.find((d) => d.running && d.name === name);
        if (!desk) continue;
        seen.add(name);
        out.push({ name, label: w.agent_name || w.agent_id, heldBy: desk.held_by });
      }
    }
    return out;
  }, [chatDesktopName, chatSwarms.swarms, desktops]);
  // Names the computer panel shows for project desktops.
  const projectDesktopLabels = useMemo(
    () => Object.fromEntries(projectsList.map((p) => [desktopName(`project-${p.id}`), p.name])),
    [projectsList],
  );
  // Teach a task on the project's desktop drafts with this chat's agent.
  const projectDesktopAgents = useMemo<Record<string, string>>(
    () => (projectDesktop && agentId ? { [projectDesktop]: agentId } : {}),
    [projectDesktop, agentId],
  );
  // Which desktop the computer panel shows first (Open on a worker's preview).
  const [computerFocus, setComputerFocus] = useState<string | null>(null);
  useEffect(() => { setComputerFocus(null); }, [activeSessionId]);

  // The first time a chat publishes a page or its agent starts the computer,
  // the panel opens by itself (wide screens only). After that it stays how
  // the person left it.
  const hasChatPages = (chatItems?.pages.length ?? 0) > 0;
  const anyDesktop = !!agentDesktop || workerDesktops.length > 0;
  useEffect(() => {
    if (chill || stageActive || loadSidebarOpen() !== null || !isWideScreen()) return;
    if (hasChatPages || anyDesktop) setSidebar(true);
  }, [chill, stageActive, hasChatPages, anyDesktop, setSidebar]);
  // ── Project team ──
  // The chat's agent leads the project's agents: it plans a feature, the
  // person starts the plan from its card, and the parts run at the same time.
  const swarmKey = chatProjectId ?? '';
  const swarmOn = swarmChoice[swarmKey] ?? !!chatProject;
  swarmRef.current = swarmOn;
  swarmPickedRef.current = swarmChoice[swarmKey] === true;
  const toggleSwarm = useCallback(() => {
    const next = !swarmRef.current;
    setSwarmChoice((all) => ({ ...all, [swarmKey]: next }));
  }, [swarmKey]);
  const teamAvailable = !!chatProject && (chatProject.agents?.length ?? 0) >= 2 && !incognito;
  const teamAvailableRef = useRef(teamAvailable);
  teamAvailableRef.current = teamAvailable;
  // On by default in a project with a team; null = the person has not chosen.
  const [teamChoice, setTeamOn] = useState<boolean | null>(null);
  const teamOn = teamAvailable && (teamChoice ?? true);
  const teamRef = useRef(teamOn);
  teamRef.current = teamOn;
  // What the person picked in this chat (null: never touched, or not known
  // yet). Only that goes with a message: the default and a value still being
  // read stay the server's to decide, so a saved "off" is never overwritten.
  const teamPickedRef = useRef<boolean | null>(null);
  // Every read and write of the switch gets a number; only the newest one may
  // set it, so a slow first read never undoes a toggle made after it.
  const teamSeq = useRef(0);
  useEffect(() => {
    const seq = ++teamSeq.current;
    if (!activeSessionId) { setTeamOn(null); teamPickedRef.current = null; return; }
    // A new chat adopting its id keeps the switch it was sent with.
    if (busyRef.current) return;
    setTeamOn(null);
    teamPickedRef.current = null;
    const sid = activeSessionId;
    getChatTeam(sid).then((v) => {
      if (v.project_id) setSessionProject({ sid, pid: v.project_id });
      if (teamSeq.current === seq) setTeamOn(v.on);
    }).catch(() => {});
  }, [activeSessionId]);
  const toggleTeam = useCallback(async () => {
    const next = !teamRef.current;
    const sid = activeRef.current;
    const seq = ++teamSeq.current;
    setTeamOn(next);
    teamPickedRef.current = next;
    if (!sid) return;
    try {
      const saved = (await setChatTeam(sid, next)).on;
      if (teamSeq.current === seq) { setTeamOn(saved); teamPickedRef.current = saved; }
    } catch {
      if (teamSeq.current === seq) { setTeamOn(!next); teamPickedRef.current = null; }
    }
  }, []);

  const changeComputer = useCallback(async (id: string | null) => {
    const sid = activeRef.current;
    if (sid) {
      ++computerSeq.current;
      try {
        const saved = (await setChatComputer(sid, id)).computer;
        if (activeRef.current === sid) setChatComputerState(saved);
      } catch {
        if (activeRef.current === sid) refreshComputer(sid);
      }
    } else {
      setDraftComputer(id);
      draftComputerPickedRef.current = true;
    }
  }, [refreshComputer]);

  // Default to the first agent once the list loads (or if the saved one is gone).
  useEffect(() => {
    if (agents.length === 0 || chill) return;
    if (!agentId || !agents.some((a) => a.id === agentId)) {
      const first = agents[0].id;
      setAgentId(first);
      localStorage.setItem('selectedAgentId', first);
    }
  }, [agents, agentId, chill]);

  // Follow new output (streamed text, cards, the thinking line) only while
  // the person is at the bottom; scrolling up lets go until they come back
  // down or press "Jump to latest". Another chat starts at its end.
  const stick = useStickToBottom({ resetKey: activeSessionId });
  const stickRef = stick.ref;
  const setTranscript = useCallback((node: HTMLDivElement | null) => {
    transcriptRef.current = node;
    stickRef(node);
  }, [stickRef]);
  const stickNow = stick.stickNow;
  // How much of a long chat is on the page (it opens from its end, and older
  // messages are added above as the reader scrolls up to them). Someone
  // reading further up keeps their place while they are added (browsers
  // without scroll anchoring would jump).
  // The place is kept by the first message shown before the step: where it
  // sat in the scroller, so it can be put back there once older messages are
  // above it. (Measuring from the bottom instead would move the reader down
  // by whatever a streaming reply added meanwhile.)
  const tailTopRef = useRef<HTMLElement | null>(null);
  const anchorRef = useRef<{ node: Element; top: number } | null>(null);
  const captureAnchor = useCallback(() => {
    const el = transcriptRef.current;
    const node = tailTopRef.current?.nextElementSibling ?? null;
    anchorRef.current = el && node
      ? { node, top: node.getBoundingClientRect().top - el.getBoundingClientRect().top }
      : null;
  }, []);
  const tail = useTailWindow(messages.length, activeSessionId, {
    beforeStep: captureAnchor,
    root: () => transcriptRef.current,
  });
  const shownFrom = tail.start;
  const collapseTail = tail.collapse;
  const tailTopWatch = tail.topRef;
  const registerHistoryCards = useCallback((sessionId: string | null | undefined, history: ChatMessage[]) => {
    for (const msg of history) {
      if (!msg.tools?.length) continue;
      for (const tool of msg.tools) {
        if (tool.card) {
          registerInteractiveCard(sessionId, tool.card);
        }
      }
    }
  }, []);

  const paginatedChat = usePaginatedChat({
    autoLoadEnabled: shownFrom === 0 && !stick.atBottom,
    root: () => transcriptRef.current,
    beforePrepend: captureAnchor,
    onPrepend: ({ messages: nextHistory, prevHistoryCount, mergedRaw, startIndex, total }) => {
      registerHistoryCards(activeRef.current, nextHistory);
      if (followSidRef.current && activeRunRef.current) {
        const run = activeRunRef.current;
        const globalBoundary = replayBoundary(mergedRaw, run, { startIndex, total });
        const localBoundary = Math.max(0, Math.min(mergedRaw.length, globalBoundary - startIndex));
        const nextBase = typeof run.history_len === 'number'
          ? toChatMessages(parseChatEntries(mergedRaw.slice(0, localBoundary), { startIndex }))
          : nextHistory;
        const prevBaseCount = runBaseRef.current.length;
        runBaseRef.current = nextBase;
        setMessages([...nextBase, ...messagesRef.current.slice(prevBaseCount)]);
        return;
      }
      setMessages([...nextHistory, ...messagesRef.current.slice(prevHistoryCount)]);
      const prependedTiers = extractHistoryServiceTiers(mergedRaw, nextHistory);
      if (Object.keys(prependedTiers).length > 0) {
        setServedTiers((prev) => ({ ...prependedTiers, ...prev }));
      }
    },
  });
  const resetPaginatedChat = paginatedChat.reset;
  const loadInitialChat = paginatedChat.loadInitial;
  const commitInitialChat = paginatedChat.commitInitial;
  const loadEarlierChat = paginatedChat.loadEarlier;
  const syncTruncatedChat = paginatedChat.syncTruncated;
  const priorTurnsRef = paginatedChat.priorTurnsRef;
  const paginatedTopWatch = paginatedChat.topRef;
  const setTailTop = useCallback((node: HTMLDivElement | null) => {
    tailTopRef.current = node;
    tailTopWatch(node);
    paginatedTopWatch(node);
  }, [tailTopWatch, paginatedTopWatch]);
  const showEarlierMessages = useCallback(() => {
    if (shownFrom > 0) {
      tail.showEarlier();
    } else if (paginatedChat.hasMore) {
      void loadEarlierChat();
    }
  }, [shownFrom, tail, paginatedChat.hasMore, loadEarlierChat]);
  const stickFollowing = stick.followingRef;
  useLayoutEffect(() => {
    const el = transcriptRef.current;
    const anchor = anchorRef.current;
    anchorRef.current = null;
    if (!el || !anchor || !anchor.node.isConnected || stickFollowing.current) return;
    const moved = anchor.node.getBoundingClientRect().top - el.getBoundingClientRect().top - anchor.top;
    if (Math.abs(moved) > 1) el.scrollTop += moved;
  }, [shownFrom, paginatedChat.prependTick, stickFollowing]);
  useLayoutEffect(() => { stickNow(); }, [messages, waiting, planning, stickNow, shownFrom]);
  // Sending something always brings the chat back to the bottom. `send` and
  // `steer` ask for it when they put the message on the page; it happens once
  // that is drawn. (Reloading the same chat gives its messages new ids, which
  // must not count as something sent.)
  const sentRef = useRef(false);
  const stickFollow = stick.follow;
  useLayoutEffect(() => {
    if (!sentRef.current) return;
    sentRef.current = false;
    stickFollow();
    // Back at the end: what was added further up while reading comes off the page again.
    collapseTail();
  }, [messages, stickFollow, collapseTail]);

  // The composer grows to fit multi-line input itself (DraftTextarea).

  const addFiles = useCallback((fileList: FileList | File[]) => {
    const incoming = Array.from(fileList);
    if (incoming.length === 0) return;
    setUploadError(null);
    const { added, error } = checkFiles(incoming, attachmentsRef.current, attachmentLimitsForHost());
    if (error) setUploadError(error);
    for (const attachment of added) if (attachment.previewUrl) ownedPreviewUrlsRef.current.add(attachment.previewUrl);
    if (added.length) setAttachments((prev) => [...prev, ...added]);
  }, []);

  const removeAttachment = useCallback((id: string) => {
    setAttachments((prev) => {
      const removed = prev.find((attachment) => attachment.id === id);
      revokePreviewUrl(removed?.previewUrl);
      return prev.filter((attachment) => attachment.id !== id);
    });
    setEditSource((current) => (
      current?.type === 'attachment' && current.attachmentId === id ? null : current
    ));
  }, [revokePreviewUrl]);

  const selectArtifactEditSource = useCallback((artifact: ToolArtifact) => {
    setEditSource({ type: 'artifact', artifact });
  }, []);

  const clearComposerMedia = useCallback(() => {
    setAttachments((current) => {
      for (const attachment of current) {
        revokePreviewUrl(attachment.previewUrl);
      }
      return [];
    });
    setEditSource(null);
  }, [revokePreviewUrl]);

  const resetThreadState = useCallback((keepPendingFor?: string) => {
    clearStopFallback();
    setDraftRunsOn(null);
    failedRunsOnSave.current = null;
    setQuotes([]);
    turnGenerationRef.current += 1;
    activeRunRef.current = null;
    resetPaginatedChat(keepPendingFor);
    clearMessages();
    writingRef.current = false;
    setWaiting(false);
    setStreaming(false);
    setStopping(false);
    setStopError(null);
    setPlanning(null);
    resetLiveActivity();
    setApprovals([]);
    questionRef.current = null;
    setQuestion(null);
    setIsStreaming(false);
    setFollowSid(null);
    setRework(null);
    setReworkError(null);
    setWaitingMsgs([]);
    setSteerError(null);
    pendingTurnTierRef.current = null;
    setServedTiers({});
    resendRef.current = null;
    clearComposerMedia();
    resetDeviceFolders();
  }, [clearComposerMedia, clearMessages, clearStopFallback, setIsStreaming, resetDeviceFolders, resetPaginatedChat, resetLiveActivity]);

  const adoptSession = useCallback(
    (id: string | null) => {
      setActiveSessionId(id);
      if (agentId) {
        // '' is a deliberate-blank sentinel: a new empty thread survives reload
        // instead of falling back to the most recent conversation.
        localStorage.setItem(sessionKey(agentId), id ?? '');
      }
    },
    [agentId],
  );

  // Chill mode: switch to the main assistant once it is known (or the first
  // agent when there is none), without changing the full app's pick.
  useEffect(() => {
    if (!chill || agents.length === 0 || chillMain === undefined) return;
    const has = (id: string | null | undefined) => !!id && agents.some((a) => a.id === id);
    const want = has(chillMain) ? chillMain! : has(agentId) ? agentId : agents[0].id;
    try { localStorage.setItem('chillAgentId', want); } catch { /* not remembered */ }
    if (want === agentId) return;
    setAgentId(want);
    setActiveSessionId(null);
    resetThreadState();
  }, [chill, agents, chillMain, agentId, resetThreadState]);

  const loadConversation = useCallback(
    async (id: string, expectedGeneration?: number, attach = true) => {
      // On the way to another chat: a refresh of the one being left (a turn
      // ending, a run poll) must not take its place.
      if (openingChatRef.current && openingChatRef.current !== id) return false;
      const seq = ++loadSeqRef.current;
      setLoadingHistory(true);
      try {
        const [loaded, runs] = await Promise.all([
          loadInitialChat(id),
          attach && agentId ? fetchChatRuns(agentId).catch(() => []) : Promise.resolve([]),
        ]);
        // Another chat was asked for meanwhile (clicking quickly from one
        // chat to the next): that one wins, whichever answer comes back last.
        if (seq !== loadSeqRef.current || loaded.stale) return false;
        if (
          expectedGeneration !== undefined
          && turnGenerationRef.current !== expectedGeneration
        ) return false;
        // Quotes belong to the chat they were picked in: keep them only
        // when this is the same chat reloading (a turn just ended).
        const sameChat = activeRef.current === id;
        if (!sameChat) {
          setQuotes([]);
          pendingTurnTierRef.current = null;
        }
        clearComposerMedia();
        adoptSession(id);
        if (openingChatRef.current === id) setOpeningChat(null);
        const run = runs.find((item) => item.session_id === id);
        const committed = commitInitialChat(loaded);
        const { messages: history, rawMessages, startIndex, total } = committed;
        registerHistoryCards(id, history);
        setMessages(history);
        const historyTiers = extractHistoryServiceTiers(rawMessages, history);
        setServedTiers((prev) => (sameChat ? { ...prev, ...historyTiers } : historyTiers));
        writingRef.current = false;
        setWaitingMsgs(run?.inbox ?? []);
        resendRef.current = null;
        setStopping(false);
        setStopError(null);
        setPlanning(null);
        resetLiveActivity();
        setApprovals([]);
        questionRef.current = null;
        setQuestion(null);
        if (run) {
          // Still working on the server: show what it has done so far and
          // follow it live until it finishes. The turn may already be saved
          // (it ends just after saving), so start from the history before it.
          activeRunRef.current = run;
          const globalBoundary = replayBoundary(rawMessages, run, {
            startIndex,
            total,
          });
          const localBoundary = Math.max(0, Math.min(rawMessages.length, globalBoundary - startIndex));
          runBaseRef.current = typeof run.history_len === 'number'
            ? toChatMessages(parseChatEntries(rawMessages.slice(0, localBoundary), { startIndex }))
            : history;
          setFollowSid(id);
          setWaiting(true);
          setStreaming(false);
          setIsStreaming(true);
        } else {
          activeRunRef.current = null;
          setFollowSid(null);
          setWaiting(false);
          setStreaming(false);
          setIsStreaming(false);
          if (attach) {
            // Messages the last turn never read (the page was gone when it
            // ended) go out now as the next turn.
            const pending = await api.get(`/sessions/${encodeURIComponent(id)}/pending`)
              .then((r) => (r.data as { messages?: WaitingMessage[] })?.messages ?? [])
              .catch(() => [] as WaitingMessage[]);
            if (pending.length && activeRef.current === id) {
              resendRef.current = pending.map((m) => m.content).join('\n\n');
              setResendTick((n) => n + 1);
            }
          }
        }
        return true;
      } catch {
        // Deleted/stale id — clear it and let the caller fall back.
        if (seq !== loadSeqRef.current) return false;
        if (openingChatRef.current === id) setOpeningChat(null);
        if (
          expectedGeneration !== undefined
          && turnGenerationRef.current !== expectedGeneration
        ) return false;
        if (agentId) localStorage.removeItem(sessionKey(agentId));
        return false;
      } finally {
        if (seq === loadSeqRef.current) setLoadingHistory(false);
      }
    },
    [adoptSession, agentId, clearComposerMedia, commitInitialChat, loadInitialChat, registerHistoryCards, resetLiveActivity, setIsStreaming, setMessages, setOpeningChat],
  );

  const finishTurn = useCallback((
    reason: 'complete' | 'stopped' | 'error' = 'complete',
    errorResult?: string,
  ) => {
    clearStopFallback();
    turnGenerationRef.current += 1;
    writingRef.current = false;
    setStreaming(false);
    setWaiting(false);
    setStopping(false);
    setStopError(null);
    setIsStreaming(false);
    setPlanning(null);
    resetLiveActivity();
    setApprovals([]);
    questionRef.current = null;
    setQuestion(null);
    setFollowSid(null);
    if (reason === 'stopped') stopRunningTools();
    else if (reason === 'error') failRunningTools(errorResult);
    if (reason !== 'error') markTurnDuration();
    void refetchConvos({ silent: true });
    void refreshRuns();
  }, [clearStopFallback, failRunningTools, markTurnDuration, refetchConvos, refreshRuns, resetLiveActivity, setIsStreaming, stopRunningTools]);

  // A conversation finished in the background: refresh the list so its
  // new reply time shows.
  const prevRunningRef = useRef<Set<string>>(new Set());
  const runningKey = [...runningIds].sort().join(',');
  useEffect(() => {
    const previous = prevRunningRef.current;
    const current = new Set(runningKey ? runningKey.split(',') : []);
    prevRunningRef.current = current;
    if ([...previous].some((id) => !current.has(id))) void refetchConvos({ silent: true });
  }, [runningKey, refetchConvos]);

  // Opening a chat that is already on its way (a link and this page's own
  // restore both ask for it): one read, not two.
  // A load is shared only while it is still the latest one asked for: once
  // another load starts (or New chat / another agent leaves it) its answer
  // will be thrown away, so it must not stand in for a fresh one.
  const openingLoadRef = useRef<{ id: string; seq: number; done: Promise<boolean | undefined> } | null>(null);
  const openConversation = useCallback((id: string) => {
    const current = openingLoadRef.current;
    if (current && current.id === id && current.seq === loadSeqRef.current) return current.done;
    const done: Promise<boolean | undefined> = loadConversation(id).finally(() => {
      if (openingLoadRef.current?.done === done) openingLoadRef.current = null;
    });
    // loadConversation takes its number before its first wait.
    openingLoadRef.current = { id, seq: loadSeqRef.current, done };
    return done;
  }, [loadConversation]);

  // Restore the last-active conversation when the agent resolves or changes.
  // Waits for the conversation list so the stored id can be validated against
  // it — a stale key could point at a deleted session or a task-run session
  // (which must never open as a chat thread).
  const restoredForAgent = useRef<string | null>(null);
  // The agent whose restore is waiting on a chat that was asked for.
  const restoreHeldRef = useRef<string | null>(null);
  // Chill mode opened with ?new=1 (from the Home page or another page that
  // isn't a chat): start blank, even after chill settles on its assistant.
  const startSearch = location.search;
  const freshStartRef = useRef(chill && new URLSearchParams(startSearch).get('new') === '1');
  useEffect(() => { if (activeSessionId) freshStartRef.current = false; }, [activeSessionId]);
  useEffect(() => {
    if (!agentId || !convosReady) return;
    if (restoredForAgent.current === agentId) return;
    const stored = localStorage.getItem(sessionKey(agentId));
    const opening = openingChatRef.current;
    if (opening) {
      // A chat was asked for by a click or a link: open that one, never
      // this agent's last chat in its place.
      if (opening === stored || convosSorted.some((c) => c.id === opening)) {
        restoredForAgent.current = agentId;
        void openConversation(opening);
      } else {
        // Another agent's chat (it opens after the switch to that agent) or
        // one this list doesn't have. Come back here once it is opened or
        // given up on: a link to a chat that is gone must still end on this
        // agent's last chat, not on an empty page.
        restoreHeldRef.current = agentId;
      }
      return;
    }
    restoredForAgent.current = agentId;
    const held = restoreHeldRef.current === agentId;
    restoreHeldRef.current = null;
    // The chat that was asked for is on screen: nothing to restore.
    if (held && activeRef.current) return;
    if (stored === '' || freshStartRef.current) {
      // Sentinel: the user deliberately left a blank new thread. A fresh
      // chill start writes it too, so a reload keeps the empty chat.
      if (stored !== '') localStorage.setItem(sessionKey(agentId), '');
      setActiveSessionId(null);
      resetThreadState();
      return;
    }
    if (stored && convosSorted.some((c) => c.id === stored)) {
      void openConversation(stored);
      return;
    }
    if (stored) localStorage.removeItem(sessionKey(agentId));
    const recent = convosSorted[0];
    if (recent) void openConversation(recent.id);
    else {
      setActiveSessionId(null);
      resetThreadState();
    }
    // openingChat: run again when the chat asked for opens or is dropped.
  }, [agentId, convosReady, convosSorted, openConversation, resetThreadState, openingChat]);

  // A turn ended with messages it never read: queue them to be sent next.
  const takeUnsent = useCallback((event: object) => {
    const unsent = (event as { unsent?: WaitingMessage[] }).unsent;
    // Messages still held for a brand-new chat stay; they go out below.
    setWaitingMsgs((prev) => prev.filter((m) => m.id.startsWith(HELD_PREFIX)));
    if (Array.isArray(unsent) && unsent.length) {
      resendRef.current = unsent.map((m) => m.content).join('\n\n');
    }
  }, []);

  const openStageTarget = useCallback(
    (target: Record<string, unknown>, opts?: { expanded?: boolean; fallbackRoute?: string; source?: 'user' | 'assistant' }) => {
      if (stageActive && stageOpenStage) {
        const normalized = normalizeStageTarget(target);
        if (normalized) {
          stageOpenStage(normalized, { source: opts?.source ?? 'assistant', expanded: opts?.expanded });
          return;
        }
      }
      const kind = typeof target.kind === 'string' ? target.kind.trim().toLowerCase() : '';
      const id = typeof target.id === 'string' ? target.id.trim() : '';
      if (kind === 'artifact' && id) {
        showArtifact(id);
        if (opts?.expanded) setArtifactExpanded(true);
        return;
      }
      if (kind === 'hosted_app' && id) {
        showAppView(id);
        if (opts?.expanded) setAppViewExpanded(true);
        return;
      }
      if (kind === 'computer') {
        closeFile();
        closeArtifact();
        closeAppView();
        closeChanges();
        setComputerOpen(true);
        return;
      }
      if (kind === 'files') {
        if (id) {
          showFile(id);
          if (opts?.expanded) setFileExpanded(true);
          return;
        }
        if (target.mode === 'changes') {
          openChanges();
          return;
        }
      }
      const route =
        (opts?.fallbackRoute && isSafeInternalRoute(opts.fallbackRoute) ? opts.fallbackRoute : null)
        ?? stageTargetToRoute(target);
      if (route) {
        navigate(route);
      }
    },
    [stageActive, stageOpenStage, showArtifact, showAppView, showFile, openChanges, closeFile, closeArtifact, closeAppView, closeChanges, navigate],
  );

  const handleOpenStageLink = useCallback(
    (stageTarget: Record<string, unknown>, link: StageLink) => {
      openStageTarget(stageTarget, { fallbackRoute: link.route, source: 'user' });
    },
    [openStageTarget],
  );

  const highlightTimersRef = useRef<Map<HTMLElement, number>>(new Map());
  useEffect(() => {
    const timers = highlightTimersRef.current;
    return () => {
      for (const [el, timerId] of timers.entries()) {
        window.clearTimeout(timerId);
        delete el.dataset.widgetHighlight;
        el.classList.remove('ring-2', 'ring-accent', 'ring-offset-2');
      }
      timers.clear();
    };
  }, []);

  const { handleEvent: handleUiAction, dispatchActions: dispatchUiActions, resetSequence: resetUiActionSeq } = useUiActionBus({
    sessionId: activeSessionId,
    onOpenStage: (payload) => {
      openStageTarget(payload.target, { source: 'assistant', expanded: payload.expanded });
    },
    onCloseStage: (payload) => {
      const kind = typeof payload.kind === 'string' ? payload.kind.trim().toLowerCase() : '';
      const id = typeof payload.id === 'string' ? payload.id.trim() : '';
      if (stageActive && stageCloseStage) {
        stageCloseStage({
          kind: (kind || undefined) as StageKind | undefined,
          id: id || undefined,
        });
        return;
      }
      if (kind === 'artifact') {
        if (!id || artifactOpen === id) closeArtifact();
        return;
      }
      if (kind === 'hosted_app') {
        if (!id || appViewOpen === id) closeAppView();
        return;
      }
      if (kind === 'computer') {
        setComputerOpen(false);
        return;
      }
      if (kind === 'files') {
        closeFile();
        closeChanges();
        return;
      }
      closeFile();
      closeArtifact();
      closeAppView();
      closeChanges();
      setComputerOpen(false);
    },
    onNavigate: (payload) => {
      navigate(payload.path, { replace: Boolean(payload.replace) });
    },
    onSetUi: (payload) => {
      if (payload.key === 'shellMode') {
        const val = String(payload.value || '').toLowerCase();
        const nextShellMode = val === 'stage' || val === 'chill' ? 'stage' : 'classic';
        setShellMode(nextShellMode);
        if (nextShellMode === 'classic' && chillRef.current) {
          const isPopout = isPopoutSearch(new URLSearchParams(location.search));
          setUiMode('full');
          stopSpeaking();
          navigate(
            activeRef.current && !incognitoRef.current
              ? chatHref({ id: activeRef.current, kind: 'agent' }, { popout: isPopout })
              : withPopout('/home', isPopout),
          );
        }
        return;
      }
      if (payload.key === 'themeMode' || payload.key === 'colorMode') {
        const modeVal = String(payload.value || '').toLowerCase();
        if (modeVal === 'light' || modeVal === 'dark' || modeVal === 'system') {
          themeCtx?.setMode(modeVal);
        }
        void refreshTheme?.();
        return;
      }
      if (payload.key === 'theme') {
        void refreshTheme?.();
        return;
      }
      if (payload.key === 'sidebarOpen') {
        const nextOpen = Boolean(payload.value);
        if (stageActive && stageOpenStage && stageCloseTab) {
          if (nextOpen) {
            stageOpenStage({ kind: 'files', mode: 'inspector' }, { source: 'assistant' });
          } else {
            stageCloseTab(stageTargetKey({ kind: 'files', mode: 'inspector' }));
          }
          return;
        }
        setSidebar(nextOpen);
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
    onRefreshStore: (payload) => {
      if (payload.stores.includes('theme')) {
        void refreshTheme?.();
      }
      if (payload.stores.includes('sessions')) {
        void refetchConvos({ silent: true });
        void refetchAllChats({ silent: true });
      }
      if (payload.stores.includes('agents')) {
        void refetchAgents({ silent: true });
      }
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('cognitrix:refresh-store', { detail: payload }));
      }
    },
    onManageThread: () => {
      void refetchConvos({ silent: true });
      void refetchAllChats({ silent: true });
    },
    onHighlightWidget: (payload) => {
      if (typeof document === 'undefined') return;
      const escaped =
        typeof CSS !== 'undefined' && typeof CSS.escape === 'function'
          ? CSS.escape(payload.widget_id)
          : payload.widget_id.replace(/["\\]/g, '\\$&');
      const el = document.querySelector<HTMLElement>(`[data-widget-id="${escaped}"]`);
      if (!el) return;
      if (payload.scroll_into_view !== false && typeof el.scrollIntoView === 'function') {
        const prefersReduced =
          typeof window !== 'undefined'
          && typeof window.matchMedia === 'function'
          && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        el.scrollIntoView({ behavior: prefersReduced ? 'auto' : 'smooth', block: 'center' });
      }
      const prevTimer = highlightTimersRef.current.get(el);
      if (prevTimer !== undefined) {
        window.clearTimeout(prevTimer);
      }
      el.dataset.widgetHighlight = 'true';
      el.classList.add('ring-2', 'ring-accent', 'ring-offset-2');
      const duration = typeof payload.duration_ms === 'number' && payload.duration_ms > 0
        ? Math.min(payload.duration_ms, 10_000)
        : 2000;
      const timerId = window.setTimeout(() => {
        highlightTimersRef.current.delete(el);
        delete el.dataset.widgetHighlight;
        el.classList.remove('ring-2', 'ring-accent', 'ring-offset-2');
      }, duration);
      highlightTimersRef.current.set(el, timerId);
    },
  });

  // When the open chat last heard anything from its turn (text, a tool, a
  // status). A long quiet stretch shows "Still working…" (see below).
  const lastActivityRef = useRef(Date.now());
  const handleSSEEvent = useCallback(
    (event: { type: string; content?: string; action?: string; request_id?: string; session_id?: string; tool_name?: string; status?: string; tool_call_id?: string; params?: string; result?: string; artifacts?: ToolArtifact[]; card?: unknown; seq?: number; [key: string]: unknown }) => {
      const sid = event.session_id;
      lastActivityRef.current = Date.now();
      markTurnAck();
      // Drop only events that CARRY a mismatched id — untagged events (status,
      // transport errors) always belong to the active turn since switching is
      // disabled while streaming.
      if (sid && activeRef.current && sid !== activeRef.current) return;
      // A fresh thread's first reply carries the server-created session id.
      // Adopt it ONLY while we're awaiting our own reply: the SSE manager is
      // shared per (user, agent), so another tab/client's tagged events can
      // arrive here and must not hijack this thread.
      if (sid && !activeRef.current) {
        if (!waitingRef.current) return;
        // The draft's terminal drawer carries on as this chat's.
        terminalAdopted.current[sid] = terminalDraftKeyRef.current;
        if (terminalOpenRef.current) saveDrawerOpen(sid, true);
        setTerminalDraftKey(newDraftKey());
        setActiveSessionId(sid);
        if (agentId) localStorage.setItem(sessionKey(agentId), sid);
        // List the new conversation now, not only once its reply is saved.
        void refetchConvos({ silent: true });
      }
      // Another event may change what the page shows before it is drawn again.
      if (event.type !== 'generate' && event.type !== 'thinking') writingRef.current = false;
      const returnedTier = extractReturnedTier(event as Record<string, unknown>);
      if (returnedTier) {
        pendingTurnTierRef.current = returnedTier;
        setTierTick((n) => n + 1);
      }
      switch (event.type) {
        case 'generate':
          if (event.content) {
            replyTextRef.current += event.content;
            appendToLastMessage(event.content);
            if (!writingRef.current) {
              writingRef.current = true;
              setWaiting(false);
              setStreaming(true);
              setPlanning(null);
            }
          }
          break;
        case 'thinking':
          if (event.content) {
            appendThinkingDelta?.(event.content);
            if (!writingRef.current) {
              writingRef.current = true;
              setWaiting(false);
              setStreaming(true);
              setPlanning(null);
            }
          }
          break;
        case 'run_steps': {
          const parsed = parseRunSteps(event.steps);
          if (parsed) setLiveSteps(parsed);
          break;
        }
        case 'run_gist': {
          if (typeof event.gist === 'string') setLiveGist(event.gist);
          break;
        }
        case 'run_preview': {
          setLivePreview((prev) => mergeRunPreview(prev, event));
          break;
        }
        case 'thinking_time': {
          const ms = (event as { ms?: unknown }).ms;
          if (typeof ms === 'number') markThinkingTime(ms);
          break;
        }
        case 'reply_saved': {
          const saved = parseSavedReply(event as { words?: unknown; thinking?: unknown; ms?: unknown });
          if (saved) {
            if (saved.words.trim()) replyTextRef.current = saved.words;
            markReplySaved(saved);
          }
          if (pendingTurnTierRef.current) setTierTick((n) => n + 1);
          break;
        }
        case 'files_made': {
          // The files this turn made: under the reply (picked results as cards, the rest on a shelf).
          const made = parseFileRefs((event as { files?: unknown }).files);
          if (made) attachFilesMade(made);
          break;
        }
        case 'turn_complete':
          takeUnsent(event);
          finishTurn();
          if (pendingTurnTierRef.current) setTierTick((n) => n + 1);
          // Raised once the reply's last words are drawn (see notifyReplyRef).
          repliedSidRef.current = typeof event.session_id === 'string' ? event.session_id : activeRef.current;
          setRepliedTick((n) => n + 1);
          break;
        case 'turn_stopped':
          replyTextRef.current = '';
          pendingTurnTierRef.current = null;
          // Stop keeps what was waiting and sends it next ("send now").
          takeUnsent(event);
          finishTurn('stopped');
          break;
        case 'message_queued': {
          // Sent from elsewhere (another tab, a chat app) while this runs.
          const queued = event as unknown as WaitingMessage;
          if (queued.id && queued.content) {
            setWaitingMsgs((prev) => (prev.some((m) => m.id === queued.id) ? prev : [...prev, queued]));
          }
          break;
        }
        case 'message_withdrawn': {
          const gone = (event as { id?: string }).id;
          if (gone) setWaitingMsgs((prev) => prev.filter((m) => m.id !== gone));
          break;
        }
        case 'inbox_reordered': {
          const reordered = (event as { messages?: WaitingMessage[] }).messages;
          if (Array.isArray(reordered)) {
            const valid = reordered.filter(
              (m): m is WaitingMessage => Boolean(m && typeof m.id === 'string' && typeof m.content === 'string'),
            );
            setWaitingMsgs((prev) => {
              const held = prev.filter((m) => m.id.startsWith(HELD_PREFIX));
              return [...valid, ...held];
            });
          }
          break;
        }
        case 'message_delivered': {
          // The agent has read these: they join the chat where it read them.
          const read = (event as { messages?: WaitingMessage[] }).messages || [];
          const ids = new Set(read.map((m) => m.id));
          setWaitingMsgs((prev) => prev.filter((m) => !ids.has(m.id)));
          for (const m of read) addMessage('user', m.content, { id: `steer-${m.id}`, steered: true });
          setWaiting(true);
          setStreaming(false);
          break;
        }
        case 'multistep_result':
          replyTextRef.current = '';
          if (event.content) appendToLastMessage(event.content);
          finishTurn();
          break;
        case 'chat_model': {
          // The agent switched this chat's model (Switch Model): the chat box follows.
          const moved = event as unknown as { session_id?: string; chat_model?: ChatModel | null };
          followChatModel(moved.session_id, moved.chat_model && moved.chat_model.provider && moved.chat_model.model
            ? { provider: moved.chat_model.provider, model: moved.chat_model.model } : null);
          break;
        }
        case 'status':
          // transient indicator (e.g. "Planning multi-step task…") — NOT a message
          if (event.content) setPlanning(event.content);
          break;
        case 'error':
          replyTextRef.current = '';
          takeUnsent(event);
          if (event.content) addMessage('assistant', tr('ui.home.errorContent', { content: event.content }), { failed: true });
          if (event.content?.includes('no longer exists') && agentId) {
            localStorage.removeItem(sessionKey(agentId));
            setActiveSessionId(null);
          }
          finishTurn('error', event.content);
          break;
        case 'tool':
          replyTextRef.current = '';
          // The agent invoked a tool — show it running with its params, then flip
          // to done/error and attach the result.
          if (event.tool_name) {
            if (event.status === 'started')
              addToolCall(event.tool_name, { id: event.tool_call_id, params: event.params });
            else {
              const outcome = (event as { outcome?: Record<string, unknown> }).outcome;
              const notices = parseNoticesFromOutcome(outcome);
              const widgets = parseWidgetsFromOutcome(outcome);
              resolveToolCall(event.tool_name, event.status === 'error' ? 'error' : 'done', {
                id: event.tool_call_id, sessionId: sid || activeRef.current || undefined, result: event.result, artifacts: event.artifacts,
                card: parseCard(outcome?.card) ?? undefined,
                files: parseFileRefs(outcome?.files),
                page: parseLookedPage(outcome?.page),
                ...(notices.length ? { notices } : {}),
                ...(widgets.length ? { widgets } : {}),
              });
              // A page was published: show it beside the chat (wide screens),
              // and tell an open viewer there is a new version.
              const published = event.status === 'error' ? null : publishedFrom(event.tool_name, event.result);
              if (published) {
                announceArtifactUpdate(published.id);
                // Chill mode keeps it as a preview in the chat until it's clicked.
                if (!chillRef.current && window.matchMedia?.('(min-width: 768px)').matches) showArtifact(published.id);
              }
              // A connected app opened (or changed) its own screen: show it
              // beside the chat, or update the one already showing.
              const appView = event.status === 'error' ? null : appViewFrom(event.result);
              if (appView) {
                announceAppViewUpdate(appView.id);
                setChatAppViewsStale((n) => n + 1);
                if (window.matchMedia?.('(min-width: 768px)').matches) showAppView(appView.id);
              }
            }
          }
          break;
        case 'attachments_ingested': {
          const artifacts = (event.artifacts || [])
            .filter((artifact) => artifact
              && typeof artifact.id === 'string'
              && typeof artifact.mime_type === 'string'
              && /^[A-Za-z0-9_-]{1,128}$/.test(artifact.id)
              && artifact.mime_type.startsWith('image/'))
            .map((artifact) => ({ ...artifact, origin: 'uploaded' as const }));
          attachArtifactsToLatestUser(artifacts);
          break;
        }
        case 'approval_request': {
          const req = event as unknown as ApprovalRequest;
          if (req.request_id) {
            setApprovals((prev) =>
              prev.some((a) => a.request_id === req.request_id) ? prev : [...prev, req],
            );
          }
          break;
        }
        case 'approval_resolved': {
          // Answered here, from a notification, the Inbox or a chat app.
          const rid = event.request_id;
          if (rid) setApprovals((prev) => prev.filter((a) => a.request_id !== rid));
          break;
        }
        case 'question_request': {
          const req = event as unknown as QuestionRequest;
          if (
            req.request_id
            && req.prompt
            && Array.isArray(req.options)
            && typeof req.allow_free_text === 'boolean'
          ) {
            questionRef.current = req;
            setQuestion(req);
            setWaiting(false);
            setStreaming(false);
          }
          break;
        }
        case 'question_resolved': {
          const rid = event.request_id;
          if (rid && questionRef.current?.request_id === rid) {
            questionRef.current = null;
            setQuestion((pending) => pending?.request_id === rid ? null : pending);
            setWaiting(true);
          }
          break;
        }
        case 'recording': {
          const rec = parseRecordingEvent(event as { type: string; id?: unknown; state?: unknown });
          if (!rec) break;
          const chat = sid || activeRef.current;
          setLiveRecordings((prev) => {
            const ids = prev.chat === chat ? prev.ids.filter((id) => id !== rec.id) : [];
            return { chat, ids: rec.state === 'started' ? [...ids, rec.id] : ids, seen: prev.seen + 1 };
          });
          break;
        }
        case 'card_delta': {
          applyCardDelta?.({ ...event, session_id: sid || activeRef.current || undefined });
          break;
        }
        case 'ui_action': {
          handleUiAction(event);
          break;
        }
        default:
          break;
      }
    },
    [appendToLastMessage, appendThinkingDelta, attachArtifactsToLatestUser, addMessage, addToolCall, resolveToolCall, applyCardDelta, attachFilesMade, markThinkingTime, markReplySaved, agentId, finishTurn, refetchConvos, showArtifact, showAppView, takeUnsent, followChatModel, markTurnAck, handleUiAction],
  );

  // Open the stream once we know which agent to use (or that there are none),
  // so a fresh visitor doesn't connect to the default agent then reconnect.
  const sseReady = !!agentId || (!agentsLoading && agents.length === 0);
  // A reply that finishes while you're in another window raises a system
  // notification (the notification code skips it when you're looking).
  const notifications = useOptionalNotifications();
  const notifyReplyRef = useRef<(sessionId: string | null) => void>(() => undefined);
  const repliedSidRef = useRef<string | null>(null);
  // Ending a turn puts its last streamed words on the page in the same
  // update, so the notice is raised after that is drawn, from the reply as
  // it finally reads.
  useEffect(() => {
    if (!repliedTick) return;
    notifyReplyRef.current(repliedSidRef.current);
    replyTextRef.current = '';
  }, [repliedTick]);
  notifyReplyRef.current = (sessionId) => {
    if (!notifications || typeof document === 'undefined' || incognitoRef.current) return;
    if (!document.hidden && document.hasFocus()) return;
    const name = agentById.get(agentId)?.name ?? tr('ui.home.theAgent');
    // From refs: this runs from the stream handler, before a re-render
    // would bring `messages` up to date with the reply's last words.
    const all = messagesRef.current;
    const last = all[all.length - 1];
    const shown = last?.role === 'assistant' && typeof last.content === 'string' ? last.content : '';
    const body = replyPreview(replyTextRef.current.trim() ? replyTextRef.current : shown);
    notifications.push({
      event: 'chat_reply',
      title: tr('ui.home.nameReplied', { name }),
      body: body || tr('ui.home.openChatToReadReply'),
      href: sessionId ? `/home?chat=${encodeURIComponent(sessionId)}` : '/home',
      // The same tag as the server's push for this reply: the browser shows
      // one. Each reply is news, so it sounds again.
      ...(sessionId ? { tag: `reply-${sessionId}`, renotify: true } : {}),
    });
  };

  const handleStreamEvent = useCallback((event: SSEEvent) => {
    const sid = typeof event.session_id === 'string' ? event.session_id : undefined;
    if (event.type === 'run_resync') {
      // Part of this turn's output was missed while the page was away:
      // replay it from the server's run log.
      if (sid && sid === activeRef.current) void loadConversation(sid);
      return;
    }
    // That conversation is shown from its run log; skip the duplicate.
    if (sid && sid === followSidRef.current) return;
    handleSSEEvent(event);
  }, [handleSSEEvent, loadConversation]);

  const handleRunEvent = useCallback((event: SSEEvent) => {
    const sid = typeof event.session_id === 'string' ? event.session_id : undefined;
    if (!sid || sid !== followSidRef.current) return;
    if (event.type === 'run_attached') {
      // (Re)start from the saved history plus the message being answered,
      // so a reconnect replays cleanly instead of doubling text.
      const base = [...runBaseRef.current];
      const prompt = typeof event.prompt === 'string' ? event.prompt.trim() : '';
      const last = base[base.length - 1];
      if (prompt && !(last?.role === 'user' && last.content.trim() === prompt)) {
        base.push({
          id: `run-${String(event.run_id ?? sid)}`,
          role: 'user',
          content: prompt,
          timestamp: typeof event.started_at === 'string' ? event.started_at : undefined,
        });
      }
      setMessages(base);
      resetLiveActivity();
      // Shown as waiting again: the next words must switch it to writing.
      writingRef.current = false;
      setWaiting(true);
      setStreaming(false);
      setIsStreaming(true);
      return;
    }
    handleSSEEvent(event);
  }, [handleSSEEvent, resetLiveActivity, setIsStreaming, setMessages]);

  useEventStream<SSEEvent>({
    path: followSid ? `/agents/runs/${encodeURIComponent(followSid)}/events` : null,
    enabled: !!followSid,
    maxRetries: 3,
    onEvent: ({ data }) => handleRunEvent(data),
    onError: useCallback(() => {
      // The run is gone (finished long ago or the server restarted): show
      // the saved conversation instead.
      const sid = followSidRef.current;
      setFollowSid(null);
      if (sid && sid === activeRef.current) void loadConversation(sid, undefined, false);
    }, [loadConversation]),
  });

  // A turn this page didn't send can start in the open chat (an agent-started
  // chat replying back to it): attach to it once the run poll sees it.
  // Each run is attached at most once: a run this page sent or already
  // followed can linger in the poll for a moment after it ends.
  const seenRunsRef = useRef(new Set<string>());
  useEffect(() => {
    const sid = activeSessionId;
    if (!sid) return;
    const fresh = chatRuns.filter((run) => run.session_id === sid && !seenRunsRef.current.has(run.run_id));
    if (fresh.length === 0) return;
    // Already following this chat's run: that is the one listed.
    if (followSid === sid) {
      for (const run of fresh) seenRunsRef.current.add(run.run_id);
      return;
    }
    // Busy with this page's own turn: try again once it ends.
    if (followSid || busy || approvals.length > 0) return;
    for (const run of fresh) seenRunsRef.current.add(run.run_id);
    void loadConversation(sid);
  }, [chatRuns, activeSessionId, followSid, busy, approvals.length, loadConversation]);

  // This page's own turn ended on the server but its last event never got
  // here (the stream dropped, the server restarted mid-turn, or an event
  // came in after the end and set the chat busy again): the page would
  // show the agent working forever. Once two separate run polls miss the
  // turn, show the saved chat. A turn the poll never saw running (it was
  // short, or the page was hidden) counts once the server has had the turn
  // a while (turnAckRef), so a message still uploading is left alone.
  const ownRunSeenRef = useRef<string | null>(null);
  const ownRunGoneRef = useRef(0);
  const countedPollRef = useRef<unknown>(null);
  useEffect(() => {
    const sid = activeSessionId;
    if (!sid || !busy || followSid) {
      ownRunSeenRef.current = null;
      ownRunGoneRef.current = 0;
      return;
    }
    if (chatRuns.some((run) => run.session_id === sid)) {
      ownRunSeenRef.current = sid;
      ownRunGoneRef.current = 0;
      return;
    }
    if (countedPollRef.current === chatRuns) return; // the same poll, seen again
    const ack = turnAckRef.current;
    const ackedFor = ack && ack.gen === turnGenerationRef.current ? Date.now() - ack.at : -1;
    if (ownRunSeenRef.current !== sid && ackedFor < UNSEEN_RUN_GRACE_MS) return;
    countedPollRef.current = chatRuns;
    ownRunGoneRef.current += 1;
    if (ownRunGoneRef.current < 2) return;
    ownRunSeenRef.current = null;
    ownRunGoneRef.current = 0;
    finishTurn();
    // Tagged with the new generation, so a turn started before the history
    // arrives isn't overwritten by this load.
    void loadConversation(sid, turnGenerationRef.current);
  }, [chatRuns, activeSessionId, busy, followSid, finishTurn, loadConversation]);

  // Mid-reply silence: the model is thinking without showing it, or writing
  // a long tool call (a whole file for Write). Without a sign of life the
  // chat looks stuck, so after a few quiet seconds show the moving bars.
  const [quiet, setQuiet] = useState(false);
  const lastRow = messages[messages.length - 1];
  const toolRunning = lastRow?.role === 'tool' && !!lastRow.tools?.some((t) => t.status === 'running');
  const canGoQuiet = streaming && !waiting && question === null && approvals.length === 0 && !toolRunning;
  useEffect(() => {
    if (!canGoQuiet) {
      setQuiet(false);
      return;
    }
    const check = () => setQuiet(Date.now() - lastActivityRef.current > QUIET_AFTER_MS);
    check();
    const timer = window.setInterval(check, 1000);
    return () => window.clearInterval(timer);
  }, [canGoQuiet]);

  const { isConnected, isConnecting, error, reconnect: reconnectStream, streamId, rotateStream } = useSSE({
    onMessage: handleStreamEvent,
    onError: useCallback((e: Error) => console.error('SSE error:', e), []),
    agentId: agentId || undefined,
    enabled: sseReady,
  });
  // In the desktop app a lost connection usually means the engine stopped:
  // start it again (the stream reconnects by itself once it's back).
  const engine = notifications?.engine ?? null;
  const reconnect = useCallback(() => {
    if (engine && (engine.status === 'stopped' || engine.status === 'failed')) void desktop.restartEngine();
    reconnectStream();
  }, [engine, reconnectStream]);
  const reconnecting = isConnecting || engine?.status === 'starting';

  type ExecutionMode = 'chat' | 'task';

  // Steering: a message typed while the agent works goes into its current
  // turn and is read after the step it is on.
  const steer = useCallback(async (msg: string, opts: { keepComposer?: boolean } = {}): Promise<boolean> => {
    const sessionId = activeRef.current;
    if (!opts.keepComposer) setInput('');
    setSteerError(null);
    if (!sessionId) {
      // A brand-new chat has no id until its first reply arrives. Hold the
      // message here and send it as soon as the id is known.
      const held = { id: `${HELD_PREFIX}${Date.now()}-${Math.random().toString(36).slice(2, 8)}`, content: msg };
      setWaitingMsgs((prev) => [...prev, held]);
      return true;
    }
    try {
      const res = await api.post('/agents/chat', {
        message: msg,
        execution_mode: 'chat',
        session_id: sessionId,
        ...(agentId ? { agent_id: agentId } : {}),
        ...(streamId ? { stream_id: streamId } : {}),
      });
      const data = res.data as { status?: string; message?: WaitingMessage } | undefined;
      if (data?.status === 'queued' && data.message) {
        const queued = data.message;
        setWaitingMsgs((prev) => (prev.some((m) => m.id === queued.id) ? prev : [...prev, queued]));
      } else {
        // The turn had already ended: this started a new one.
        addMessage('user', msg);
        sentRef.current = true;
        writingRef.current = false;
        setWaiting(true);
        setStreaming(false);
        setIsStreaming(true);
      }
      return true;
    } catch (error) {
      if (!opts.keepComposer) setInput((current) => current || msg);
      setSteerError(errorMessage(error, tr('ui.home.couldNotSendThatWhile')));
      return false;
    }
  }, [addMessage, agentId, setIsStreaming, streamId, setInput]);

  const send = useCallback(
    async (text: string, executionMode: ExecutionMode = 'chat', replace: Rework | null = rework, opts: { keepComposer?: boolean } = {}): Promise<boolean> => {
      const typed = text.trim();
      // Quoted reply text goes on top, but only with words of the person's own.
      const quoted = opts.keepComposer || !typed ? [] : quotesRef.current;
      const msg = withQuotes(typed, quoted);
      // Clear the quotes only once the message really goes out.
      const dropQuotes = () => { if (quoted.length) setQuotes([]); };
      const pending = opts.keepComposer ? [] : attachmentsRef.current;
      const pendingEditSource = opts.keepComposer ? null : editSource;
      if (
        busy && question === null && msg && pending.length === 0 && pendingEditSource === null
        && !replace && executionMode === 'chat' && !opts.keepComposer
      ) {
        dropQuotes();
        return steer(msg);
      }
      // A question card is open: words typed in the chat box answer it.
      if (
        question && !question.secret && msg && pending.length === 0 && pendingEditSource === null
        && !replace && executionMode === 'chat' && !opts.keepComposer
      ) {
        setInput('');
        dropQuotes();
        try {
          await postQuestionAction(question, 'answer', { text: msg });
          return true;
        } catch {
          setInput(msg);
          return false;
        }
      }
      if (!isConnected || uploadError || (!msg && pending.length === 0) || busy) return false;
      if (executionMode === 'task' && (pending.length > 0 || pendingEditSource !== null)) return false;
      if (activeSessionId) {
        if (failedRunsOnSave.current === activeSessionId) return false;
        const saving = pendingRunsOnSave(activeSessionId);
        if (saving) {
          const generation = turnGenerationRef.current;
          try {
            await saving;
          } catch {
            return false; // The picker reports the failure and the draft stays in the box.
          }
          if (generation !== turnGenerationRef.current || activeRef.current !== activeSessionId) return false;
        }
      }
      // Folder checks and saves on the device the chat runs on finish first;
      // a new chat's picks there go with its first message.
      const foldersGeneration = turnGenerationRef.current;
      const folderReady = await beforeSendFolders();
      if (!folderReady || foldersGeneration !== turnGenerationRef.current || activeRef.current !== activeSessionId) return false;
      const pickedDeviceFolders = folderReady.deviceFolders;
      if (replace) {
        // Take the old message and everything after it out of the saved chat
        // before the new wording goes in.
        if (!activeSessionId) return false;
        try {
          await api.post(`/sessions/${encodeURIComponent(activeSessionId)}/rewind`, {
            turn: replace.turn,
            expected: replace.expected,
            ...(replace.keep ? { keep: true, text: msg } : {}),
          });
        } catch (error) {
          const status = (error as { response?: { status?: number } })?.response?.status;
          setReworkError(status === 409
            ? errorMessage(error, tr('ui.home.thisChatIsStillWorking'))
            : tr('ui.home.thatMessageCouldNotBe'));
          return false;
        }
        if (replace.keep) {
          // The message and its uploads stay; only its wording may change.
          const all = messagesRef.current;
          let end = replace.index + 1;
          while (end < all.length && all[end].role === 'user' && (isUploadNote(all[end]) || !all[end].content.trim())) end += 1;
          const label = /(\n|^)📎 .*$/s.exec(all[replace.index].content)?.[0] ?? '';
          const kept = all.slice(0, end).map((m, i) => (
            // Re-sent now: the new answer's time is measured from here.
            i === replace.index ? { ...m, timestamp: new Date().toISOString(), content: `${msg}${label && !label.startsWith('\n') && msg ? '\n' : ''}${label}` } : m
          ));
          syncTruncatedChat(kept);
          setMessages(kept);
        } else {
          const kept = messagesRef.current.slice(0, replace.index);
          syncTruncatedChat(kept);
          setMessages(kept);
        }
        // A retry of a failed turn leaves an edit the person has open alone.
        if (!opts.keepComposer) {
          setRework(null);
          setReworkError(null);
        }
      }
      clearStopFallback();
      pendingTurnTierRef.current = null;
      turnGenerationRef.current += 1;
      resetUiActionSeq();
      // Keep a record of what was attached in the visible user message.
      const shown = pending.length
        ? `${msg}${msg ? '\n' : ''}📎 ${pending.map((a) => a.name).join(', ')}`
        : msg;
      if (!replace?.keep) addMessage('user', shown);
      sentRef.current = true;
      dropQuotes();
      if (!opts.keepComposer) {
        setInput('');
        setAttachments([]);
        setEditSource(null);
        setUploadError(null);
      }
      writingRef.current = false;
      setWaiting(true);
      setStreaming(false);
      setStopping(false);
      setStopError(null);
      setPlanning(null);
      resetLiveActivity();
      setIsStreaming(true);
      let consumedPendingView: PendingActiveViewResult | null = null;
      let clearedPendingView: PendingActiveViewResult | null = null;
      try {
        const editSourceImageIndex = pendingEditSource?.type === 'attachment'
          ? pending.filter((attachment) => attachment.kind === 'image')
            .findIndex((attachment) => attachment.id === pendingEditSource.attachmentId)
          : -1;
        const pendingView = pendingActiveViewRef.current;
        const emptyPendingView: PendingActiveViewResult = { hasOverride: false, value: null };
        if (pendingView.hasOverride) {
          consumedPendingView = pendingView;
          clearedPendingView = emptyPendingView;
        }
        pendingActiveViewRef.current = emptyPendingView;
        const fallbackProjectId = activeChat?.project_id || draftProjectRef.current || undefined;
        let activeView: ActiveViewSnapshot | undefined;
        if (pendingView.hasOverride) {
          if (pendingView.value) {
            activeView = {
              ...pendingView.value,
              ...(!pendingView.value.session_id && activeSessionId ? { session_id: activeSessionId } : {}),
              ...(!pendingView.value.project_id && fallbackProjectId ? { project_id: fallbackProjectId } : {}),
            };
          }
        } else {
          const stageSnapshot = stageSnapshotRef.current;
          const activeStage: ActiveViewStageSnapshot | undefined = stageSnapshot.stageActive
            ? (stageSnapshot.isOpen && stageSnapshot.activeTarget
              ? stageTargetToActiveViewStage(stageSnapshot.activeTarget)
              : undefined)
            : artifactOpen
              ? { kind: 'artifact', id: artifactOpen }
              : appViewOpen
                ? { kind: 'hosted_app', id: appViewOpen }
                : computerOpen
                  ? { kind: 'computer' }
                  : fileOpen
                    ? { kind: 'files', id: fileOpen, mode: 'file' }
                    : changesOpen
                      ? { kind: 'files', mode: 'changes' }
                      : undefined;
          const activeSidebarOpen = stageSnapshot.stageActive
            ? Boolean(
              stageSnapshot.isOpen
              && stageSnapshot.activeTarget?.kind === 'files'
              && stageSnapshot.activeTarget.mode === 'inspector',
            )
            : sidebarOpen;
          activeView = {
            route: location.pathname || (chillRef.current ? CHILL_PATH : '/home'),
            shell_mode: stageSnapshot.stageActive ? 'stage' : chillRef.current ? 'stage' : 'classic',
            ...(activeStage ? { stage: activeStage } : {}),
            ...(themeCtx?.mode ? { color_mode: themeCtx.mode } : {}),
            language: getLanguage(),
            viewport: currentViewport(),
            voice_read_aloud: getSpeechPrefs().autoRead,
            sidebar_open: activeSidebarOpen,
            ...(activeSessionId ? { session_id: activeSessionId } : {}),
            ...(fallbackProjectId ? { project_id: fallbackProjectId } : {}),
          };
        }
        const payload = {
          message: msg,
          execution_mode: executionMode,
          ...(activeView ? { active_view: activeView } : {}),
          ...(agentId ? { agent_id: agentId } : {}),
          ...(streamId ? { stream_id: streamId } : {}),
          // No id on a fresh thread: the server creates the session and the
          // client adopts its id from the first tagged SSE event.
          ...(activeSessionId ? { session_id: activeSessionId } : {}),
          ...(pendingEditSource?.type === 'artifact'
            ? { edit_source_artifact_id: pendingEditSource.artifact.id }
            : {}),
          ...(editSourceImageIndex >= 0
            ? { edit_source_image_index: editSourceImageIndex }
            : {}),
          // Turned on by the person: it may start more workers than "Start
          // without asking" allows. On by a project's default: it only plans so.
          ...(swarmRef.current && executionMode === 'chat' && !incognitoRef.current
            ? { swarm: swarmPickedRef.current ? true : 'default' } : {}),
          ...(reasoningRef.current ? { reasoning_effort: reasoningRef.current } : {}),
          ...(speedProviderRef.current && serviceTierRef.current ? { service_tier: serviceTierRef.current } : {}),
          ...(actionPacingRef.current ? { action_pacing: actionPacingRef.current } : {}),
          // Only a pick the person made since the last message goes with it
          // (null: back to the agent's own model). Otherwise the chat stays on
          // its model, which the agent may have switched itself.
          ...(!activeSessionId
            ? (chatModelRef.current ? { model: chatModelRef.current } : {})
            : modelEditedRef.current ? { model: chatModelRef.current } : {}),
          ...(fastChoiceRef.current !== null ? { fast_mode: fastChoiceRef.current } : {}),
          ...(!activeRef.current && draftFoldersRef.current ? { folders: draftFoldersRef.current } : {}),
          ...(!activeRef.current && pickedDeviceFolders ? { device_folders: pickedDeviceFolders } : {}),
          ...(!activeRef.current && incognitoRef.current ? { incognito: true } : {}),
          ...(!activeRef.current && draftSandboxRef.current !== null ? { run_in_sandbox: draftSandboxRef.current } : {}),
          ...(!activeRef.current && (draftComputerRef.current || draftComputerPickedRef.current)
            ? { computer: draftComputerRef.current } : {}),
          ...(!activeRef.current && draftProjectRef.current ? { project_id: draftProjectRef.current } : {}),
          ...(!activeSessionId && !incognitoRef.current && draftRunsOn ? { runs_on: draftRunsOn } : {}),
          // Only a switch the person set goes with the message (a new chat's
          // first one included), so a turn never runs on a setting still being
          // saved, and an untouched default stays a default on the server.
          ...((activeRef.current || draftProjectRef.current) && teamAvailableRef.current
            && teamPickedRef.current !== null ? { project_team: teamPickedRef.current } : {}),
        };
        // The next turn reads the saved computer on the server.
        // A failed save keeps the old computer: send anyway (the chip already shows it).
        if (activeSessionId) await pendingChatComputerSave(activeSessionId)?.catch(() => {});
        if (pending.length) {
          const uploaded = await uploadAttachmentsForChat(pending.map((attachment) => attachment.file));
          if (uploaded.mode === 'chunked') {
            await api.post('/agents/chat', { ...payload, upload_ids: uploaded.uploadIds });
          } else {
            const form = new FormData();
            form.append('payload', new Blob([JSON.stringify(payload)], { type: 'application/json' }));
            for (const attachment of pending) form.append('files', attachment.file, attachment.name);
            await api.post('/agents/chat', form);
          }
          for (const attachment of pending) {
            revokePreviewUrl(attachment.previewUrl);
          }
        } else {
          await api.post('/agents/chat', payload);
        }
        markTurnAck();
        // The pick went with it: the server keeps it from here.
        if ('model' in payload) modelEditedRef.current = false;
        window.setTimeout(() => void refreshRuns(), 600);
        return true;
      } catch {
        if (consumedPendingView && pendingActiveViewRef.current === clearedPendingView) {
          pendingActiveViewRef.current = consumedPendingView;
        }
        if (!opts.keepComposer) {
          setInput(text);
          setAttachments(pending);
          setEditSource(pendingEditSource);
          if (quoted.length) setQuotes(quoted);
        }
        addMessage('assistant', tr('ui.home.unableToReachTheAgent'));
        finishTurn();
        return false;
      }
    },
    [busy, question, postQuestionAction, steer, addMessage, clearStopFallback, editSource, finishTurn, isConnected, resetLiveActivity, setIsStreaming, setMessages, syncTruncatedChat, rework, agentId, activeSessionId, streamId, refreshRuns, revokePreviewUrl, uploadError, draftRunsOn, setInput, markTurnAck, beforeSendFolders, resetUiActionSeq, artifactOpen, appViewOpen, computerOpen, fileOpen, changesOpen, sidebarOpen, location.pathname, themeCtx?.mode, activeChat?.project_id],
  );

  // A button on an agent's card was pressed: tell the agent, as a message.
  // While it is working the press is read between its steps; whatever the
  // person was typing stays in the box.
  useEffect(() => onCardAction((text) => {
    if (!isConnected) return false;
    if (busy) return steer(text, { keepComposer: true });
    return send(text, 'chat', null, { keepComposer: true });
  }), [busy, isConnected, send, steer]);

  // A draft handed over with "send it" (Create app / ⌘K Ask Assistant): send once the chat is up.
  const [autoSendOnce] = useState(takeChatAutoSend);
  const autoSendRef = useRef(autoSendOnce);
  const [draftReadyTick, setDraftReadyTick] = useState(0);
  const clearPendingDraftHandoff = useCallback(() => {
    autoSendRef.current = false;
    pendingActiveViewRef.current = { hasOverride: false, value: null };
  }, []);
  useEffect(() => {
    const onDraftReady = () => {
      const nextDraft = takeChatDraft();
      const autoSend = takeChatAutoSend();
      const pendingView = takeChatPendingActiveView();
      pendingActiveViewRef.current = pendingView;
      if (nextDraft) {
        setInput(nextDraft);
        if (!autoSend) inputRef.current?.focus();
      }
      autoSendRef.current = autoSend;
      if (autoSend) {
        setDraftReadyTick((t) => t + 1);
      }
    };
    window.addEventListener('cognitrix:chat-draft-ready', onDraftReady);
    return () => window.removeEventListener('cognitrix:chat-draft-ready', onDraftReady);
  }, [setInput]);
  useEffect(() => {
    if (!autoSendRef.current || !isConnected || busy || !hasInput) return;
    autoSendRef.current = false;
    void send(draft.get());
  }, [isConnected, busy, hasInput, draft, send, draftReadyTick]);

  // Messages the last turn never read go out as the next one, by themselves
  // (whatever is in the box stays there).
  useEffect(() => {
    if (busy || !isConnected || !resendRef.current) return;
    const text = resendRef.current;
    resendRef.current = null;
    void send(text, 'chat', null, { keepComposer: true });
  }, [busy, isConnected, send, resendTick]);

  // Messages held while a new chat waited for its id go out once it has one.
  // If the turn ended without ever getting an id, they go back in the box.
  useEffect(() => {
    const held = waitingMsgs.filter((m) => m.id.startsWith(HELD_PREFIX));
    if (!held.length) return;
    if (activeSessionId) {
      setWaitingMsgs((prev) => prev.filter((m) => !m.id.startsWith(HELD_PREFIX)));
      void (async () => {
        for (const m of held) await steer(m.content);
      })();
    } else if (!busy) {
      setWaitingMsgs((prev) => prev.filter((m) => !m.id.startsWith(HELD_PREFIX)));
      const text = held.map((m) => m.content).join('\n\n');
      setInput((current) => (current.trim() ? `${text}\n${current}` : text));
    }
  }, [activeSessionId, busy, steer, waitingMsgs, setInput]);

  const withdrawWaiting = useCallback(async (message: WaitingMessage, edit: boolean) => {
    const sessionId = activeRef.current;
    setSteerError(null);
    if (message.id.startsWith(HELD_PREFIX) || !sessionId) {
      setWaitingMsgs((prev) => prev.filter((m) => m.id !== message.id));
      if (edit) setInput((current) => (current.trim() ? `${message.content}\n${current}` : message.content));
      return;
    }
    try {
      await api.delete(`/agents/runs/${encodeURIComponent(sessionId)}/inbox/${encodeURIComponent(message.id)}`);
      setWaitingMsgs((prev) => prev.filter((m) => m.id !== message.id));
      if (edit) setInput((current) => (current.trim() ? `${message.content}\n${current}` : message.content));
    } catch (error) {
      setSteerError(errorMessage(error, tr('ui.home.theAgentHasAlreadyRead')));
    }
  }, [setInput]);

  const reorderWaiting = useCallback(async (order: string[]) => {
    const sessionId = activeRef.current;
    setSteerError(null);
    const prevIds = waitingMsgsRef.current.map((m) => m.id);
    setWaitingMsgs((current) => applyWaitingOrder(current, order));
    const serverOrder = order.filter((id) => !id.startsWith(HELD_PREFIX));
    if (!sessionId || serverOrder.length < 2) return;
    const reqId = ++reorderReqRef.current;
    try {
      const { data } = await api.patch<{ messages?: WaitingMessage[] }>(
        `/agents/runs/${encodeURIComponent(sessionId)}/inbox/order`,
        { order: serverOrder },
      );
      if (activeRef.current !== sessionId || reorderReqRef.current !== reqId) return;
      if (Array.isArray(data?.messages)) {
        const valid = data.messages.filter(
          (m): m is WaitingMessage => Boolean(m && typeof m.id === 'string' && typeof m.content === 'string'),
        );
        setWaitingMsgs((current) => {
          const held = current.filter((m) => m.id.startsWith(HELD_PREFIX));
          return [...valid, ...held];
        });
      }
    } catch (error) {
      if (activeRef.current !== sessionId || reorderReqRef.current !== reqId) return;
      setWaitingMsgs((current) => applyWaitingOrder(current, prevIds));
      setSteerError(errorMessage(error, tr('ui.home.couldNotReorderWaiting')));
    }
  }, []);

  const stop = useCallback(async () => {
    if (!busy || stopping || stoppingRef.current) return;
    stoppingRef.current = true;
    const generation = turnGenerationRef.current;
    setStopping(true);
    setStopError(null);
    clearStopFallback();
    stopFallbackRef.current = window.setTimeout(() => {
      stopFallbackRef.current = null;
      if (turnGenerationRef.current !== generation) return;
      const sessionId = activeRef.current;
      finishTurn('stopped');
      const terminalGeneration = turnGenerationRef.current;
      if (sessionId) void loadConversation(sessionId, terminalGeneration);
    }, STOP_RECONCILE_DELAY_MS);
    try {
      await api.post('/agents/stop', {
        ...(agentId ? { agent_id: agentId } : {}),
        ...(streamId ? { stream_id: streamId } : {}),
        // Stops the conversation's turn even when it runs on a stream this
        // page no longer holds (the user left and came back).
        ...(activeRef.current ? { session_id: activeRef.current } : {}),
      });
      if (turnGenerationRef.current !== generation || !busyRef.current) return;
    } catch (error) {
      if (turnGenerationRef.current !== generation) return;
      if ((error as { response?: { status?: number } })?.response?.status === 409) {
        const sessionId = activeRef.current;
        finishTurn('stopped');
        const terminalGeneration = turnGenerationRef.current;
        if (sessionId) void loadConversation(sessionId, terminalGeneration);
        return;
      }
      clearStopFallback();
      stoppingRef.current = false;
      setStopping(false);
      setStopError(tr('ui.home.unableToStopTheResponse'));
    }
  }, [agentId, busy, clearStopFallback, finishTurn, loadConversation, stopping, streamId]);

  // Reword one of your own messages: it goes back into the box, and sending
  // replaces it and every reply after it.
  const startRework = useCallback((message: ChatMessage) => {
    const all = messagesRef.current;
    const index = all.findIndex((m) => m.id === message.id);
    if (index < 0) return;
    setRework({
      turn: priorTurnsRef.current + all.slice(0, index).filter(isUserTurn).length,
      index,
      expected: message.content,
      keep: carriesUploads(all, index),
    });
    setReworkError(null);
    setInput(message.content.replace(/\n?📎 .*$/s, ''));
    requestAnimationFrame(() => inputRef.current?.focus());
  }, [priorTurnsRef, setInput]);

  // Ask the last question again for a different answer.
  const regenerate = useLatestCallback(() => {
    const all = messagesRef.current;
    let index = all.length - 1;
    while (index >= 0 && !isUserTurn(all[index])) index -= 1;
    if (index < 0) return;
    const question = all[index];
    void send(question.content.replace(/\n?📎 .*$/s, ''), 'chat', {
      turn: priorTurnsRef.current + all.slice(0, index).filter(isUserTurn).length,
      index,
      expected: question.content,
      keep: carriesUploads(all, index),
    });
  });

  // Leaving a conversation mid-turn keeps that turn running on the server.
  // This page moves to a fresh browser stream so it can start another turn
  // elsewhere right away.
  const leaveRunningTurn = () => {
    if (!busy) return;
    // Even while following from the run log, this page's own stream may
    // still hold that turn (after a resync), so always move to a fresh one.
    rotateStream();
    void refreshRuns();
    void refetchConvos({ silent: true });
  };

  const switchConversation = (id: string) => {
    setPicking(false);
    if (id === activeSessionId) { setOpeningChat(null); return; }
    clearPendingDraftHandoff();
    if (!incognitoSidRef.current) setIncognito(false);
    leaveRunningTurn();
    resetThreadState(id);
    setOpeningChat(id);
    void openConversation(id);
  };

  const newConversation = () => {
    clearPendingDraftHandoff();
    setOpeningChat(null);
    loadSeqRef.current += 1;
    openingLoadRef.current = null;
    if (!incognitoSidRef.current) setIncognito(false);
    leaveRunningTurn();
    adoptSession(null);
    resetThreadState();
    setInput('');
    inputRef.current?.focus();
  };

  const switchAgent = (id: string) => {
    if (id === agentId) return;
    clearPendingDraftHandoff();
    setOpeningChat(null);
    // A chat of the agent being left that is still loading stays off screen.
    loadSeqRef.current += 1;
    openingLoadRef.current = null;
    if (!incognitoSidRef.current) setIncognito(false);
    leaveRunningTurn();
    setAgentId(id);
    localStorage.setItem('selectedAgentId', id);
    setActiveSessionId(null);
    resetThreadState();
    // restore effect picks up this agent's own last conversation
  };

  // Save how this chat got its job done as a playbook (one of the person's skills).
  const [playbookNote, setPlaybookNote] = useState<{ busy?: boolean; name?: string; bad?: string } | null>(null);
  const savePlaybook = useLatestCallback(async () => {
    if (!activeSessionId || playbookNote?.busy) return;
    setPlaybookNote({ busy: true });
    try {
      const { data } = await api.post<{ name: string }>(`/sessions/${encodeURIComponent(activeSessionId)}/playbook`, {});
      setSkills(null);
      setPlaybookNote({ name: data.name });
    } catch (error) {
      setPlaybookNote({ bad: errorMessage(error, tr('ui.home.couldNotSaveAPlaybook')) });
    }
  });
  useEffect(() => { setPlaybookNote(null); }, [activeSessionId]);

  // A new chat that starts as a copy of this one up to the end of a reply.
  const branchFrom = useLatestCallback(async (message: ChatMessage) => {
    const all = messagesRef.current;
    const index = all.findIndex((m) => m.id === message.id);
    if (index < 0 || !activeSessionId) return;
    let question = index;
    while (question >= 0 && !isUserTurn(all[question])) question -= 1;
    if (question < 0) return;
    try {
      const { data } = await api.post<{ id: string }>(`/sessions/${encodeURIComponent(activeSessionId)}/branch`, {
        turn: priorTurnsRef.current + all.slice(0, question).filter(isUserTurn).length,
        expected: all[question].content,
      });
      setReworkError(null);
      switchConversation(data.id);
    } catch (error) {
      setReworkError(errorMessage(error, tr('ui.home.couldNotBranchThisChat')));
    }
  });

  // Open any chat from the combined list. A chat with another agent switches
  // to that agent first; the restore effect then opens the stored chat.
  const openChat = (chat: ChatSummary) => {
    if (chat.kind === 'team') {
      clearPendingDraftHandoff();
      leaveRunningTurn();
      navigate(chatHref(chat, { popout }));
      return;
    }
    if (!chat.agent_id || chat.agent_id === agentId) {
      switchConversation(chat.id);
      return;
    }
    setPicking(false);
    localStorage.setItem(sessionKey(chat.agent_id), chat.id);
    switchAgent(chat.agent_id);
    setOpeningChat(chat.id);
  };

  // Fallback parent info when a swarm worker chat opens directly from a SwarmCard
  // before the agent's conversation list has refetched its started_by metadata.
  const [workerParent, setWorkerParent] = useState<{ sid: string; agent_id: string; agent_name: string; session_id: string } | null>(null);
  // A swarm worker's chat is not in the chat list; it opens from the Swarm card.
  const openWorkerChat = (chatId: string) => {
    const swarm = chatSwarms.swarms.find((s) => s.workers.some((w) => w.chat_id === chatId));
    const worker = swarm?.workers.find((w) => w.chat_id === chatId);
    // Workers work in the lead chat's project (its shared computer too).
    const pid = swarm?.project_id || chatProjectId;
    if (pid) setSessionProject({ sid: chatId, pid });
    if (swarm?.session_id) {
      setWorkerParent({ sid: chatId, agent_id: '', agent_name: swarm.agent_name || '', session_id: swarm.session_id });
    }
    if (!isWideScreen()) setSidebar(false);
    openChat({ id: chatId, kind: 'agent', agent_id: worker?.agent_id || agentId } as ChatSummary);
  };

  const linkedChat = searchParams.get('chat');
  // The chat the address asks for now: a late fallback answer for an older link is dropped.
  const linkedChatRef = useRef(linkedChat);
  linkedChatRef.current = linkedChat;
  // The chat id this page last wrote to (or read from) the address.
  const addressChatRef = useRef<string | null>(null);
  // A chat id in the address that has not been opened yet (first load, back button).
  const pendingLinkRef = useRef<string | null>(linkedChat);
  // A linked chat that turned out to be gone. Its id can stay in the address
  // for a moment after it is dropped; it must not be taken for a new link then.
  const droppedLinkRef = useRef<string | null>(null);
  if (linkedChat !== droppedLinkRef.current) droppedLinkRef.current = null;
  if (linkedChat !== addressChatRef.current && linkedChat && linkedChat !== droppedLinkRef.current) {
    pendingLinkRef.current = linkedChat;
    // Asked for by a link or a sidebar click: the chat this page is on its
    // way to (see the restore effect and the address sync below).
    if (linkedChat !== activeRef.current) openingChatRef.current = linkedChat;
  }
  // A linked chat this page's list didn't have yet: re-read the list once
  // before calling it gone (a chat made a moment ago on the project page,
  // by an agent, or in another window).
  const linkRetriedRef = useRef<string | null>(null);
  const linkRetryingRef = useRef<string | null>(null);
  // Session fetched directly via GET /sessions/{id} when omitted from /sessions/chats
  // (such as swarm worker chats).
  const [linkedFallbackChat, setLinkedFallbackChat] = useState<ChatSummary | null>(null);
  // Bumped when that re-read ends, so a re-read that failed (and so changed
  // nothing) still settles the link instead of leaving it waiting.
  const [linkRetryDone, setLinkRetryDone] = useState(0);
  useEffect(() => {
    if (!linkedChat || linkedChat === addressChatRef.current || linkedChat === droppedLinkRef.current) return;
    // The ref was set while drawing; set the state too, so the page shows the
    // chat as loading and the wait is bounded (see the timer by openingChat).
    if (openingChatRef.current === linkedChat) setOpeningChat(linkedChat);
    if (!allChatsData) return;
    const chat = allChatsData.find((c) => c.id === linkedChat)
      ?? allChats.find((c) => c.id === linkedChat)
      ?? (linkedFallbackChat?.id === linkedChat ? linkedFallbackChat : undefined);
    if (!chat) {
      if (linkRetryingRef.current === linkedChat) return;
      if (linkRetriedRef.current !== linkedChat) {
        const requestedId = linkedChat;
        linkRetryingRef.current = requestedId;
        // Its own request, not refetchAllChats: that one's answer is dropped
        // when another refresh of the list overtakes it.
        // Still wanted: Home is mounted and the address still asks for this chat
        // (rapid navigation must not let an older answer replace the new chat).
        const current = () => mountedRef.current && linkedChatRef.current === requestedId;
        api.get<ChatSummary[]>('/sessions/chats')
          .then(async (res) => {
            if (!mountedRef.current) return;
            const rows = Array.isArray(res.data) ? res.data : [];
            if (Array.isArray(res.data)) setAllChatsData?.(res.data);
            if (rows.some((c) => c.id === requestedId) || !current()) return;
            // Swarm worker chats are omitted from /sessions/chats; fall back to
            // reading the session directly so ?chat=<worker_chat_id> opens it.
            try {
              const single = await api.get<{
                id?: string;
                title?: string;
                auto_title?: string | null;
                name?: string | null;
                agent_id?: string | null;
                team_id?: string | null;
                project_id?: string | null;
                started_by?: ConvoSummary['started_by'];
              }>(`/sessions/${encodeURIComponent(requestedId)}`);
              const row = single.data;
              if (!current()) return;
              if (row && typeof row === 'object' && !Array.isArray(row) && (row.id || row.agent_id || row.team_id || row.started_by)) {
                const resolvedId = row.id || requestedId;
                const summary: ChatSummary = {
                  id: resolvedId,
                  // Same order as the chat list: the person's title, then the automatic one.
                  title: (row.title || '').trim() || (row.auto_title || '').trim() || (row.name || '').trim(),
                  message_count: 0,
                  kind: row.team_id ? 'team' : 'agent',
                  agent_id: row.agent_id ?? null,
                  team_id: row.team_id ?? null,
                  project_id: row.project_id ?? null,
                  started_by: row.started_by ?? null,
                };
                setLinkedFallbackChat(summary);
                if (row.project_id) setSessionProject({ sid: resolvedId, pid: row.project_id });
                if (row.started_by?.session_id) {
                  setWorkerParent({
                    sid: resolvedId,
                    agent_id: row.started_by.agent_id || '',
                    agent_name: row.started_by.agent_name || '',
                    session_id: row.started_by.session_id,
                  });
                }
              }
            } catch {
              /* settled below: the link is dropped */
            }
          })
          .catch(() => { /* settled below: the link is dropped */ })
          .finally(() => {
            if (linkRetryingRef.current === requestedId) linkRetryingRef.current = null;
            if (!mountedRef.current) return;
            linkRetriedRef.current = requestedId;
            setLinkRetryDone((n) => n + 1);
          });
        return;
      }
    }
    addressChatRef.current = linkedChat;
    pendingLinkRef.current = null;
    if (chat) {
      if (chat.id !== activeRef.current) openChat(chat);
      else if (openingChatRef.current === chat.id) setOpeningChat(null);
    } else {
      // A link to a chat that is gone: drop it.
      droppedLinkRef.current = linkedChat;
      if (openingChatRef.current === linkedChat) setOpeningChat(null);
      addressChatRef.current = null;
      setSearchParams((prev) => {
        const next = new URLSearchParams(prev);
        next.delete('chat');
        return next;
      }, { replace: true });
    }
    // openChat changes every render; this runs once per link.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [linkedChat, allChatsData, allChats, linkedFallbackChat, linkRetryDone]);
  const shownChatId = incognito ? null : activeSessionId;
  useEffect(() => {
    // Wait a moment: switching agents passes through "no chat" on the way.
    const timer = window.setTimeout(() => {
      if (pendingLinkRef.current) return;
      // Passing through "no chat" (or the old chat) on the way to the one
      // asked for: leave the address on that one.
      if (openingChatRef.current && openingChatRef.current !== shownChatId) return;
      const inAddress = new URLSearchParams(window.location.search).get('chat');
      if (shownChatId === inAddress) { addressChatRef.current = inAddress; return; }
      addressChatRef.current = shownChatId;
      setSearchParams((prev) => {
        const next = new URLSearchParams(prev);
        if (shownChatId) next.set('chat', shownChatId);
        else next.delete('chat');
        return next;
        // Chat to chat is a step back can undo; a new chat getting its id is not.
      }, { replace: !inAddress });
    }, 200);
    return () => window.clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [shownChatId]);

  // Start a fresh chat with an agent, or open a team's group chat.
  const startChatWith = (target: PickTarget) => {
    setPicking(false);
    if (target.kind === 'team') {
      clearPendingDraftHandoff();
      leaveRunningTurn();
      navigate(newChatHref(target, { popout }));
      return;
    }
    if (target.id === agentId) {
      newConversation();
      return;
    }
    // Empty-string sentinel: open a blank thread, not this agent's last chat.
    localStorage.setItem(sessionKey(target.id), '');
    switchAgent(target.id);
    window.setTimeout(() => inputRef.current?.focus(), 0);
  };

  // /home?new=1 (the sidebar's New chat) or ?new=agent:<id>: a fresh chat.
  const linkedNew = searchParams.get('new');
  useEffect(() => {
    if (!linkedNew) return;
    const [kind, id] = linkedNew.split(':');
    // Keep an agent link until the agent list has loaded, so it isn't lost.
    if (kind === 'agent' && id && agentsLoading && !agents.some((a) => a.id === id)) return;
    setSearchParams((prev) => {
      const next = new URLSearchParams(prev);
      next.delete('new');
      return next;
    }, { replace: true });
    if (kind === 'agent' && id && agents.some((a) => a.id === id)) startChatWith({ kind: 'agent', id });
    else newConversation();
    // startChatWith and newConversation change every render; this runs once per link.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [linkedNew, agents.length, agentsLoading]);

  // Shared from the phone's share sheet or the "Send to Cognitrix" bookmark:
  // the text goes in the message box and the files are attached, ready to send.
  const sharedFlag = searchParams.get('shared');
  const sharedText = searchParams.get('shared_text');
  useEffect(() => {
    if ((!sharedFlag && sharedText === null) || linkedNew) return;
    setSearchParams((prev) => {
      const next = new URLSearchParams(prev);
      next.delete('shared');
      next.delete('shared_text');
      return next;
    }, { replace: true });
    if (sharedText) setInput((current) => (current ? `${current}\n${sharedText}` : sharedText));
    if (sharedFlag && typeof caches !== 'undefined') {
      void (async () => {
        try {
          const cache = await caches.open('cognitrix-share');
          const meta = await cache.match('/__share/meta');
          if (!meta) return;
          const info = await meta.json() as { text?: string; files?: { name: string; type: string }[] };
          if (info.text) setInput((current) => (current ? `${current}\n${info.text}` : info.text || ''));
          const files: File[] = [];
          for (let i = 0; i < (info.files || []).length; i += 1) {
            const kept = await cache.match(`/__share/file/${i}`);
            if (kept) files.push(new File([await kept.blob()], info.files![i].name || `shared-${i + 1}`, { type: info.files![i].type }));
          }
          if (files.length) addFiles(files);
          for (const key of await cache.keys()) await cache.delete(key);
        } catch {
          // Nothing to pick up.
        }
      })();
    }
    window.setTimeout(() => inputRef.current?.focus(), 0);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sharedFlag, sharedText, linkedNew]);

  // /home?project=<id> (a project's New chat): after ?new= is handled.
  const linkedProject = searchParams.get('project');
  useEffect(() => {
    if (!linkedProject || linkedNew) return;
    setSearchParams((prev) => {
      const next = new URLSearchParams(prev);
      next.delete('project');
      return next;
    }, { replace: true });
    getProject(linkedProject).then((p) => {
      setProjectsList((prev) => [...prev.filter((x) => x.id !== p.id), p]);
      setDraftProject(p.id);
    }).catch(() => {});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [linkedProject, linkedNew]);

  // Tell the app sidebar which chat is open and which are running.
  const runningList = useMemo(() => (runningKey ? runningKey.split(',') : []), [runningKey]);
  useEffect(() => {
    setChatNav({ activeChatId: incognito ? null : activeSessionId, runningIds: runningList });
  }, [activeSessionId, runningList, incognito]);
  useEffect(() => () => setChatNav({ activeChatId: null, runningIds: [] }), []);

  // The sidebar renamed, pinned, archived or deleted a chat: re-read the lists,
  // and leave the chat on screen if it was the one deleted.
  const leaveDeletedRef = useRef<(id: string) => void>(() => {});
  leaveDeletedRef.current = (id: string) => {
    if (id === activeRef.current) newConversation();
  };
  useEffect(() => {
    const onEdited = (event: Event) => {
      if (convosPathRef.current) {
        skipNextConvosSyncRef.current = true;
        void Promise.resolve(refetchConvos({ silent: true, throwOnError: true })).catch(() => {
          skipNextConvosSyncRef.current = false;
        });
      } else {
        void refetchConvos({ silent: true });
      }
      void refetchAllChats({ silent: true });
      refreshProjects();
      const deleted = (event as CustomEvent<ChatsEditedDetail>).detail?.deletedId;
      if (deleted) leaveDeletedRef.current(deleted);
    };
    window.addEventListener(CHATS_EDITED, onEdited);
    return () => window.removeEventListener(CHATS_EDITED, onEdited);
  }, [refetchConvos, refetchAllChats, refreshProjects]);

  const empty = messages.length === 0 && !openingChat;
  // Saved one-to-one chats only, and never while a reply is on its way.
  const canRework = !!activeSessionId && !busy && isConnected && !incognito;
  let lastQuestionIndex = messages.length - 1;
  while (lastQuestionIndex >= 0 && !isUserTurn(messages[lastQuestionIndex])) lastQuestionIndex -= 1;
  const canRegenerate = lastQuestionIndex >= 0;
  // Ref so the handler stays the same object and finished replies don't re-render.
  const sendRef = useRef(send);
  sendRef.current = send;
  const acceptNextStep = useCallback((step: string) => {
    void sendRef.current(tr('ui.home.yesGoAheadStep', { step }), 'chat', null, { keepComposer: true });
  }, []);
  // A page published twice in one turn shows one card: the newest version's.
  // So does a page in the person's browser the agent looked at more than once.
  const supersededCards = useMemo(() => {
    const hidden = new Map<string, string>();
    let latest = new Map<string, { messageId: string; toolId: string }>();
    for (const message of messages) {
      if (message.role === 'user') { latest = new Map(); continue; }
      (message.tools ?? []).forEach((tool, index) => {
        const published = tool.status === 'done' ? publishedFrom(tool.name, tool.result ?? undefined) : null;
        const key = published ? `artifact:${published.id}`
          : tool.status === 'done' && tool.page ? `page:${tool.page.url.split('#')[0]}` : '';
        if (!key) return;
        const before = latest.get(key);
        if (before) hidden.set(before.messageId, [hidden.get(before.messageId), before.toolId].filter(Boolean).join(','));
        latest.set(key, { messageId: message.id, toolId: tool.id || String(index) });
      });
    }
    return hidden;
  }, [messages]);
  // Turns the agent worked through with tools: a run header above each,
  // folding its tool steps and thinking once it is done.
  const runs = useMemo(() => turnRuns(messages, isUserTurn, busy), [messages, busy]);
  const runHeaders = useMemo(() => headerRows(runs, shownFrom), [runs, shownFrom]);
  const runOfStep = useMemo(() => runOfStepRow(runs), [runs]);
  const runFolds = useRunFolds();
  let lastReplyIndex = -1;
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    if (messages[i].role === 'assistant' && messages[i].content.trim()) {
      lastReplyIndex = i;
      break;
    }
    if (isUserTurn(messages[i])) break;
  }

  // ── The chat's side panel ──
  const sidebarShown = sidebarOpen || !!artifactOpen || !!appViewOpen || computerOpen || !!changesOpen || !!fileOpen;
  const closeRightSide = () => {
    closeFile();
    closeArtifact();
    closeAppView();
    closeChanges();
    setComputerOpen(false);
    setSidebar(false);
  };
  const sidebarWaiting: SidebarWaiting[] = [
    ...approvals.map((a): SidebarWaiting => ({ id: a.request_id, kind: 'approval', title: tr('ui.home.runToolName', { tool_name: a.tool_name }), detail: a.details || undefined })),
    ...(question ? [{ id: question.request_id, kind: 'question' as const, title: question.prompt, detail: question.details || undefined }] : []),
  ];
  // Images in this chat (sent or made), newest first.
  const chatImages = useMemo(() => {
    const seen = new Set<string>();
    const out: ToolArtifact[] = [];
    for (let i = messages.length - 1; i >= 0 && out.length < 12; i -= 1) {
      const message = messages[i];
      for (const artifact of [...(message.artifacts || []), ...(message.tools || []).flatMap((t) => t.artifacts || [])]) {
        if (!artifact.mime_type.startsWith('image/') || seen.has(artifact.id)) continue;
        seen.add(artifact.id);
        out.push(artifact);
      }
    }
    return out;
  }, [messages]);
  // What the agent did since the last thing the person said.
  const chatActivity = useMemo(() => {
    let from = messages.length;
    while (from > 0 && messages[from - 1].role !== 'user') from -= 1;
    const steps: SidebarActivity[] = [];
    for (const message of messages.slice(from)) {
      (message.tools || []).forEach((tool, i) => steps.push({ key: `${message.id}:${tool.id || i}`, name: tool.name.replace(/_/g, ' '), status: tool.status }));
    }
    return steps.slice(-12);
  }, [messages]);
  const pageCount = chatItems?.pages.length ?? 0;
  const sidebarSummary = [
    agentDesktop ? 'Computer' : '',
    pageCount ? `${pageCount} ${pageCount === 1 ? 'artifact' : 'artifacts'}` : '',
  ].filter(Boolean).join(' · ');
  const recordingsByMessage = useMemo(() => placeRecordings(messages, chatRecordings), [messages, chatRecordings]);
  const changeRecord = useCallback(async (on: boolean) => {
    const chat = activeRef.current;
    if (!chat) return;
    setRecordChoice({ chat, on });
    try {
      await api.patch(`/sessions/${encodeURIComponent(chat)}`, { record: on });
    } catch (error) {
      setRecordChoice((choice) => (choice?.chat === chat ? null : choice));
      throw new Error(errorMessage(error, tr('ui.recordings.couldNotChangeRecording')));
    }
    // The saved choice stays shown until the list carries it; then the list
    // (which also sees the agent's Record Screen) is what is shown.
    void refetchConvos({ silent: true });
    await refetchAllChats({ silent: true });
  }, [refetchAllChats, refetchConvos]);
  const activeStartedBy = activeChat?.started_by
    ?? (activeSessionId && workerParent?.sid === activeSessionId ? workerParent : null);
  const currentAgent = agentById.get(agentId);
  // Fast mode is offered when this chat runs on a CLI that has one.
  const fastProvider = hasFastMode(chatModel?.provider || currentAgent?.llm?.provider);
  const fastOn = fastProvider && (fastChoice ?? currentAgent?.llm?.fast_mode === true);
  const waitingChatIds = useMemo(() => {
    const ids = new Set<string>();
    for (const item of notifications?.inbox ?? []) {
      if ((item.kind === 'approval' || item.kind === 'question') && item.session_id) {
        ids.add(item.session_id);
      }
    }
    return ids;
  }, [notifications?.inbox]);
  const chatHeaderTitle = activeSessionId ? (activeChat?.title || tr('ui.home.chat')) : tr('ui.home.newChat');

  // Mark as done (draft A): saved one-to-one chats only (lib/threadDone.ts).
  const doneRunning = busy || (!!activeSessionId && runningIds.has(activeSessionId));
  const doneChat = activeSessionId && activeChat && !picking && canMarkDone(activeChat, { incognito })
    // A message sent to a done chat reopens it on the server as the turn starts.
    ? { ...activeChat, settled: !!activeChat.settled && !doneRunning }
    : null;
  const chatStarted = parseStamp(activeChat?.datetime || activeChat?.updated_at)?.toLocaleString(dateLocale(), { dateStyle: 'medium', timeStyle: 'short' });
  const chatMessageCount = useMemo(
    () => messages.filter((m) => (m.role === 'user' || m.role === 'assistant') && m.content.trim()).length,
    [messages],
  );

  // AmbientRail's Live Voice orb (and Alt+V) dispatches a window event on /home,
  // or navigates to /home?voice=1 from other routes.
  const linkedVoice = searchParams.get('voice');
  useEffect(() => {
    if (linkedVoice !== '1') return;
    if (popout) {
      setSearchParams((prev) => {
        const next = new URLSearchParams(prev);
        next.delete('voice');
        return next;
      }, { replace: true });
      return;
    }
    if (!isConnected) return;
    setSearchParams((prev) => {
      const next = new URLSearchParams(prev);
      next.delete('voice');
      return next;
    }, { replace: true });
    setLiveVoice(true);
  }, [linkedVoice, popout, isConnected, setSearchParams]);

  useEffect(() => {
    const onToggleLiveVoice = () => {
      if (popout || !isConnected) return;
      setLiveVoice((v) => !v);
    };
    window.addEventListener(TOGGLE_LIVE_VOICE_EVENT, onToggleLiveVoice);
    return () => window.removeEventListener(TOGGLE_LIVE_VOICE_EVENT, onToggleLiveVoice);
  }, [popout, isConnected]);

  // Register Home's live chat panel renderers with StageContext when Stage mode
  // is active. Keep a ref for volatile callbacks/wrappers and key the effect
  // purely on primitive content signatures (excluding composer draft text) so
  // typing or fresh hook array references never churn StageContext.
  const currentStageSlots = {
    activeSessionId,
    agentId,
    agents,
    picking,
    addQuote,
    quoteFromFile,
    send,
    chatChanges,
    copyBack,
    chatPcDevice,
    chatDesktopName,
    computerFocus,
    projectDesktopLabels,
    projectDesktopAgents,
    takeOverRequest,
    agentDesktop,
    sandboxOn,
    projectDesktop,
    chatProject,
    workerDesktops,
    sidebarWaiting,
    respondApproval,
    stick,
    chatItems,
    newPageIds,
    showArtifact,
    chatAppViews,
    showAppView,
    chatImages,
    chatFiles,
    chatActivity,
    chatSwarms,
    openWorkerChat,
    busy,
    foldersUnavailable,
    deviceFolders,
    shownFolders,
    changeFolders,
    folderPickerKey,
    incognito,
    recordOn,
    changeRecord,
    openChanges,
    agentById,
    reasoning,
    chatMessageCount,
    chatStarted,
  };
  const stageSlotsRef = useRef(currentStageSlots);
  stageSlotsRef.current = currentStageSlots;

  const agentsSlotKey = useMemo(
    () => agents.map((a) => `${a.id}\x1f${a.name}\x1f${a.avatar ?? ''}\x1f${agentModel(a)}`).join('\x1e'),
    [agents],
  );
  const swarmsSlotKey = useMemo(
    () => stageSwarmsSignature(chatSwarms.swarms),
    [chatSwarms.swarms],
  );
  const changesSlotKey = useMemo(
    () => JSON.stringify(chatChanges.changes ?? null),
    [chatChanges.changes],
  );
  const chatItemsSlotKey = useMemo(
    () => JSON.stringify(chatItems ?? null),
    [chatItems],
  );
  const chatAppViewsSlotKey = useMemo(
    () => JSON.stringify(chatAppViews),
    [chatAppViews],
  );
  const chatFilesSlotKey = useMemo(
    () => JSON.stringify(chatFiles),
    [chatFiles],
  );
  const projectDesktopLabelsKey = useMemo(
    () => JSON.stringify(projectDesktopLabels),
    [projectDesktopLabels],
  );
  const stageRenderKey = [
    picking ? '1' : '0',
    changedFilesKey,
    changesSlotKey,
    chatChanges.working ? '1' : '0',
    chatChanges.error,
    chatPcDevice?.id ?? '',
    chatPcDevice?.name ?? '',
    chatPcDevice?.online ? '1' : '0',
    chatPcDevice?.paused ? '1' : '0',
    chatDesktopName ?? '',
    computerFocus ?? '',
    projectDesktopLabelsKey,
    String(takeOverRequest?.at ?? 0),
    agentDesktop?.name ?? '',
    agentDesktop?.held_by ?? '',
    sandboxOn ? '1' : '0',
    projectDesktop ?? '',
    chatProject?.id ?? '',
    chatProject?.name ?? '',
    workerDesktops.map((d) => `${d.name}:${d.label}:${d.heldBy ?? ''}`).join(','),
    sidebarWaiting.map((w) => `${w.id}\x1f${w.kind}\x1f${w.title}\x1f${w.detail ?? ''}`).join('\x1e'),
    chatItemsSlotKey,
    Array.from(newPageIds).sort().join(','),
    chatAppViewsSlotKey,
    chatImages.map((img) => img.id).join(','),
    chatFilesSlotKey,
    chatActivity.map((a) => `${a.key}\x1f${a.name}\x1f${a.status}`).join('\x1e'),
    swarmsSlotKey,
    busy ? '1' : '0',
    foldersUnavailable ? '1' : '0',
    deviceFolders.status,
    deviceFolders.error,
    deviceFolders.source ? '1' : '0',
    (deviceFolders.folders ?? shownFolders).map((f) => `${f.path}:${f.access ?? ''}`).join('\x1f'),
    folderPickerKey,
    incognito ? '1' : '0',
    recordOn ? '1' : '0',
    reasoning,
    String(chatMessageCount),
    chatStarted ?? '',
  ].join('\x1d');

  const stageLoadingHistory = Boolean(openingChat) || loadingHistory || (!convosReady && !activeSessionId);

  useEffect(() => {
    if (!stageRegisterChatSlots) return;
    if (!stageActive) {
      stageRegisterChatSlots(null);
      return;
    }
    const unregister = stageRegisterChatSlots({
      sessionId: activeSessionId,
      loadingHistory: stageLoadingHistory,
      agentId,
      agents: stageSlotsRef.current.agents.map((a) => ({ id: String(a.id), name: a.name })),
      onQuoteFromFile: (quote) => stageSlotsRef.current.addQuote(quote),
      onSendMessage: (text) => { void stageSlotsRef.current.send(text); },
      renderArtifact: (target) => (
        <ArtifactViewer
          pageId={target.id}
          variant="panel"
          initialThread={target.threadId ?? null}
          onClose={() => stageCloseStage?.()}
          onGone={() => stageCloseTab?.(stageTargetKey(target))}
        />
      ),
      renderAppView: (target) => (
        target.id ? (
          <AppViewPanel
            viewId={target.id}
            onClose={() => stageCloseStage?.()}
            onGone={() => stageCloseTab?.(stageTargetKey(target))}
            onSendMessage={(text) => { void stageSlotsRef.current.send(text); }}
          />
        ) : null
      ),
      renderFile: (target) => (
        target.fileId ? (
          <FileViewer
            fileId={target.fileId}
            onClose={() => stageCloseStage?.()}
            onQuote={stageSlotsRef.current.quoteFromFile}
          />
        ) : null
      ),
      renderChanges: (target) => (
        <ChangesPanel
          key={target.seq}
          state={stageSlotsRef.current.chatChanges}
          initialSource={target.source}
          initialPath={target.path}
          onClose={() => stageCloseStage?.()}
          onCopyBack={stageSlotsRef.current.copyBack}
        />
      ),
      renderComputer: (target) => {
        const s = stageSlotsRef.current;
        return s.chatPcDevice ? (
          <PcScreenPanel device={s.chatPcDevice} onClose={() => stageCloseStage?.()} />
        ) : (
          <ComputerPanel
            agents={s.agents.map((a) => ({ id: String(a.id), name: a.name }))}
            focusAgentId={s.agentId}
            focusDesktop={s.chatDesktopName}
            requestedDesktop={target.desktop ?? s.computerFocus}
            desktopLabels={s.projectDesktopLabels}
            desktopAgents={s.projectDesktopAgents}
            takeOverRequest={s.takeOverRequest}
            onTakeOverStarted={() => setTakeOverRequest(null)}
            onClose={() => stageCloseStage?.()}
          />
        );
      },
      renderInspector: () => {
        const s = stageSlotsRef.current;
        if (!s.agentId || s.picking) return null;
        return (
          <ChatSidebar
            onClose={() => stageCloseStage?.()}
            desktop={s.agentDesktop?.name ?? null}
            sandboxOn={s.sandboxOn}
            desktopHeldBy={s.agentDesktop?.held_by}
            desktopLabel={s.projectDesktop ? s.chatProject?.name : null}
            otherDesktops={s.workerDesktops}
            pc={s.chatPcDevice}
            onOpenComputer={(desktop) => {
              setComputerFocus(desktop ?? null);
              stageOpenStage?.({ kind: 'computer', desktop: desktop ?? undefined }, { source: 'user' });
            }}
            waiting={s.sidebarWaiting}
            onApprove={(id) => void s.respondApproval(id, true)}
            onDeny={(id) => void s.respondApproval(id, false)}
            onShowWaiting={() => {
              if (!isWideScreen()) stageCloseStage?.();
              window.setTimeout(() => s.stick.follow(true), 0);
            }}
            pages={s.chatItems?.pages ?? []}
            newPageIds={s.newPageIds}
            onOpenArtifact={s.showArtifact}
            appViews={s.chatAppViews}
            onOpenAppView={s.showAppView}
            images={s.chatImages}
            files={s.chatItems?.files ?? []}
            madeFiles={s.chatFiles}
            activity={s.chatActivity}
            swarms={s.chatSwarms.swarms}
            onStopSwarm={s.chatSwarms.stop}
            onStopWorker={s.chatSwarms.stopWorker}
            onMergeWorker={s.chatSwarms.merge}
            onStartPlan={s.chatSwarms.startPlan}
            onDropPlan={s.chatSwarms.dropPlan}
            onOpenChat={s.openWorkerChat}
            busy={s.busy}
            folders={s.foldersUnavailable ? [] : s.deviceFolders.folders ?? s.shownFolders}
            onChangeFolders={s.deviceFolders.source ? s.deviceFolders.change : s.changeFolders}
            folderSource={s.deviceFolders.source}
            folderLoad={s.deviceFolders.source ? s.deviceFolders : undefined}
            folderPickerKey={s.folderPickerKey}
            foldersDisabled={s.busy || s.foldersUnavailable}
            sessionId={s.activeSessionId}
            record={s.activeSessionId && !s.incognito ? { on: s.recordOn, onChange: s.changeRecord } : undefined}
            changes={s.chatChanges.changes?.sources ?? []}
            onOpenChanges={s.openChanges}
            about={{
              agentId: s.agentId,
              agentName: s.agentById.get(s.agentId)?.name || 'Agent',
              avatar: s.agentById.get(s.agentId)?.avatar,
              model: agentModel(s.agentById.get(s.agentId)),
              reasoning: s.reasoning || 'agent default',
              messages: s.chatMessageCount,
              started: s.chatStarted,
              incognito: s.incognito,
            }}
          />
        );
      },
    });
    return () => {
      unregister();
    };
  }, [
    stageActive,
    stageRegisterChatSlots,
    stageOpenStage,
    stageCloseStage,
    stageCloseTab,
    activeSessionId,
    stageLoadingHistory,
    agentId,
    agentsSlotKey,
    stageRenderKey,
  ]);


  // The message box: in the middle of a new chat's greeting, else at the bottom.
  const lastReply = useMemo(() => {
    const last = messages[messages.length - 1];
    return last?.role === 'assistant' ? { id: last.id, content: last.content } : null;
  }, [messages]);

  // Side questions: asked beside the chat without interrupting it (Ctrl+/).
  const [sideOpen, setSideOpen] = useState(false);
  useEffect(() => {
    if (!activeSessionId) setSideOpen(false);
  }, [activeSessionId]);
  useEffect(() => {
    if (!activeSessionId) return;
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key === '/') {
        e.preventDefault();
        setSideOpen((v) => !v);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [activeSessionId]);
  // The terminal drawer under the chat (Ctrl+J), remembered per chat.
  const [terminalOpen, setTerminalOpen] = useState(false);
  terminalOpenRef.current = terminalOpen;
  const [terminalMax, setTerminalMax] = useState(false);
  const terminalChat = activeSessionId || 'new';
  // The drawer's identity: a chat saved from a draft keeps the draft's drawer.
  const adoptedFrom = activeSessionId ? terminalAdopted.current[activeSessionId] : undefined;
  const terminalDrawerKey = adoptedFrom ? `draft:${adoptedFrom}` : activeSessionId || `draft:${terminalDraftKey}`;
  useEffect(() => {
    setTerminalOpen(loadDrawerOpen(terminalChat));
    if (!(activeSessionId && terminalAdopted.current[activeSessionId])) setTerminalMax(false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [terminalChat]);
  const terminalDraft = useMemo(() => ({
    key: terminalDraftKey, folders: draftFolders, computer: draftComputer, run_in_sandbox: draftSandbox,
    project_id: draftProject,
  }), [terminalDraftKey, draftFolders, draftComputer, draftSandbox, draftProject]);
  const toggleTerminal = useCallback((open?: boolean) => {
    setTerminalOpen((was) => {
      const next = open ?? !was;
      saveDrawerOpen(terminalChat, next);
      if (!next) {
        setTerminalMax(false);
        window.setTimeout(() => inputRef.current?.focus(), 0);
      }
      return next;
    });
  }, [terminalChat]);
  useEffect(() => {
    if (picking) return;
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey && (e.key.toLowerCase() === 'j' || e.code === 'Backquote')) {
        // Inside a terminal the terminal itself hands Ctrl+J over (XtermView).
        if ((e.target as HTMLElement | null)?.closest?.('[data-terminal-drawer]')) return;
        e.preventDefault();
        toggleTerminal();
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [picking, toggleTerminal]);
  const askAboutOutput = useCallback((text: string) => {
    addQuote(text);
    if (!isWideScreen()) toggleTerminal(false);
    window.setTimeout(() => inputRef.current?.focus(), 0);
  }, [addQuote, toggleTerminal]);

  const actionableNextStep = useMemo(() => {
    if (chill || picking || busy || streaming || lastReplyIndex < 0 || lastReplyIndex !== messages.length - 1) {
      return null;
    }
    const last = messages[lastReplyIndex];
    if (!last || last.role !== 'assistant') return null;
    const replyText = last.plain ? last.content : stripThinking(last.content);
    return nextStep(replyText)?.step ?? null;
  }, [chill, picking, busy, streaming, lastReplyIndex, messages]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      const overlayOpen = (
        fileExpanded
        || appViewExpanded
        || artifactExpanded
        || changesExpanded
        || skillMenuOpen
        || sideOpen
        || voice.active
        || liveVoice
        || (terminalOpen && terminalMax)
        || hasOpenOverlay()
      );
      if (isPlainKey(event, 'Escape')) {
        if (!busy || stopping || stoppingRef.current || overlayOpen) return;
        if (isInteractiveElement(event.target)) return;
        event.preventDefault();
        void stop();
        return;
      }
      if (isPlainKey(event, ' ')) {
        if (!actionableNextStep || busy || streaming || overlayOpen) return;
        if (isInteractiveElement(event.target) || isInteractiveElement(document.activeElement)) return;
        if (!isAtOrNearBottom(transcriptRef.current, stick.atBottom)) return;
        event.preventDefault();
        acceptNextStep(actionableNextStep);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [
    acceptNextStep, actionableNextStep, appViewExpanded, artifactExpanded, busy, changesExpanded,
    fileExpanded, liveVoice, sideOpen, skillMenuOpen, stick.atBottom, stop, stopping, streaming,
    terminalMax, terminalOpen, voice.active,
  ]);

  const liveOptions: LiveVoiceOptions = {
    enabled: liveVoice,
    busy,
    approvals: approvals.filter((approval) => !approval.answer_on_device),
    question: question?.answer_on_device ? null : question,
    agentName: currentAgent?.name || '',
    lastReply,
    onSend: (text) => (busy ? steer(text, { keepComposer: true }) : send(text, 'chat', null, { keepComposer: true })),
    onStop: () => void stop(),
    onApproval: (id, approved) => void respondApproval(id, approved),
    onAnswer: (q, answer) => {
      const current = question;
      if (current && current.request_id === q.request_id) void postQuestionAction(current, 'answer', answer).catch(() => undefined);
    },
    onExit: () => setLiveVoice(false),
  };
  const activeRealtimeTool = useMemo<RealtimeActiveTool | null>(() => {
    if (!busy) return null;
    for (let i = messages.length - 1; i >= 0; i -= 1) {
      const msg = messages[i];
      if (msg.role === 'user' && !msg.steered) break;
      if (msg.role !== 'tool' || !msg.tools?.length) continue;
      for (let j = msg.tools.length - 1; j >= 0; j -= 1) {
        const tool = msg.tools[j];
        if (tool.status !== 'running') continue;
        let details: Record<string, unknown> | undefined;
        if (tool.params) {
          try {
            const parsed = JSON.parse(tool.params);
            if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
              details = parsed as Record<string, unknown>;
            }
          } catch { /* non-JSON params */ }
        }
        let label = '';
        if (details) {
          for (const key of ['label', 'app', 'window', 'title', 'target', 'element', 'goal', 'task', 'action', 'field', 'key', 'keys', 'direction', 'name']) {
            const val = details[key];
            if (typeof val === 'string' && val.trim()) {
              label = val.trim().slice(0, 80);
              break;
            }
          }
        }
        return { name: tool.name, label, ...(details ? { details } : {}) };
      }
    }
    return null;
  }, [busy, messages]);

  const realtimeOn = liveVoice && liveEngine === 'realtime' && liveFallback === null;
  const realtimeLive = useRealtimeVoice({
    ...liveOptions, enabled: realtimeOn, sessionId: activeSessionId, agentId: currentAgent?.id ?? null,
    activeTool: activeRealtimeTool,
    onFallback: (reason) => setLiveFallback(reason),
  });
  const classicLive = useLiveVoice({ ...liveOptions, enabled: liveVoice && !realtimeOn });
  const live = realtimeOn
    ? realtimeLive
    : { ...classicLive, engine: null, fallback: liveVoice && liveEngine === 'realtime' ? liveFallback : null };

  // The chat's coding agent CLI ran out of usage: answer the failed turn on
  // another model (the picked model stays for this chat). Only a turn that
  // got no answer is retried, and it's retried as itself: the failed reply
  // is rewound and the same message (with its uploads) goes again, whatever
  // is in the chat box or being edited right now.
  const turnProvider = chatModel?.provider || currentAgent?.llm?.provider || '';
  const speedProvider = supportsServiceTier(turnProvider);
  speedProviderRef.current = speedProvider;
  const effectiveAgentTier = speedProvider ? normalizeServiceTier(currentAgent?.llm?.service_tier) : '';
  useEffect(() => {
    const tier = pendingTurnTierRef.current;
    if (!tier) return;
    let targetId: string | null = null;
    for (let i = messages.length - 1; i >= 0; i -= 1) {
      const m = messages[i];
      if (m.role === 'user' && !m.steered) break;
      if (m.role === 'assistant') {
        targetId = m.id;
        break;
      }
    }
    if (!targetId) return;
    setServedTiers((prev) => (prev[targetId!] === tier ? prev : { ...prev, [targetId!]: tier }));
    if (!waiting && !streaming) pendingTurnTierRef.current = null;
  }, [messages, tierTick, waiting, streaming]);
  const failedTurn = (() => {
    const all = messages;
    let last = all.length - 1;
    while (last >= 0 && (all[last].role === 'tool' || all[last].steered)) last -= 1;
    const tail = all[last];
    if (!tail || !(isUserTurn(tail) || (tail.role === 'assistant' && tail.failed))) return null;
    let index = last;
    while (index >= 0 && !isUserTurn(all[index])) index -= 1;
    if (index < 0) return null;
    return {
      index,
      turn: paginatedChat.priorTurns + all.slice(0, index).filter(isUserTurn).length,
      expected: all[index].content,
      keep: carriesUploads(all, index),
      text: all[index].content.replace(/\n?📎 .*$/s, ''),
    };
  })();
  const useInstead = (next: ChatModel) => {
    changeChatModel(next);
    chatModelRef.current = next;
    if (!failedTurn || busy) return;
    const { text, ...turn } = failedTurn;
    void send(text, 'chat', turn, { keepComposer: true });
  };
  // On a phone the chat box rests as one line (+, text, mic, Send) and grows
  // to the full box once it is tapped. It stays open while anything is in it
  // or anything around it needs it; auto-approve and incognito stay visible.
  const [composerOpen, setComposerOpen] = useState(false);
  const composerBoxRef = useRef<HTMLDivElement>(null);
  const composerResting = isPhone && !composerOpen && !hasInput && attachments.length === 0
    && quotes.length === 0 && !editSource && !rework && !reworkError && !question && !playbookNote
    && !voice.active && !liveVoice && !confirmAutoApprove && !uploadError;
  useEffect(() => {
    if (!isPhone || !composerOpen) return;
    const onDown = (e: PointerEvent) => {
      const t = e.target as Element | null;
      if (!t || composerBoxRef.current?.contains(t)) return;
      // Pickers and dialogs that float over the page belong to the open box.
      if (t.closest?.('[role="dialog"],[role="menu"],[role="listbox"],[aria-modal="true"]')) return;
      setComposerOpen(false);
    };
    document.addEventListener('pointerdown', onDown);
    return () => document.removeEventListener('pointerdown', onDown);
  }, [isPhone, composerOpen]);
  const composer = (
    <div className="relative mx-auto max-w-3xl">
      <OutOfUsageCard
        provider={turnProvider}
        model={chatModel?.model || currentAgent?.llm?.model}
        agentLlm={currentAgent?.llm}
        sessionId={activeSessionId}
        failedTurn={failedTurn ? { turn: failedTurn.turn, text: failedTurn.text } : null}
        busy={busy}
        onUse={useInstead}
      />
      {sideOpen && activeSessionId && (
        <div className="animate-rise absolute bottom-full left-0 right-0 z-20 mb-2 md:left-auto md:w-[26rem]">
          <SideQuestionsPanel
            sessionId={activeSessionId}
            busy={busy}
            agentName={currentAgent?.name || ''}
            onClose={() => { setSideOpen(false); inputRef.current?.focus(); }}
            onUseInChat={(text) => { setInput(text); setSideOpen(false); inputRef.current?.focus(); }}
          />
        </div>
      )}
      {skillMenuOpen && (
        <div
          id="skill-menu"
          role="listbox"
          className="animate-rise absolute bottom-full left-0 right-0 z-20 mb-2 overflow-hidden rounded-md border border-line bg-panel shadow-lg"
        >
          <div className="border-b border-line px-3 py-1.5 font-mono text-[10px] tracking-[0.18em] text-fg-dim">{tr('ui.home.skills')}</div>
          <div className="max-h-64 overflow-y-auto">
            {filteredSkills.map((s, i) => (
              <button
                key={s.name}
                id={`skill-opt-${i}`}
                role="option"
                aria-selected={i === skillIndex}
                onMouseEnter={() => setSkillIndex(i)}
                onClick={() => selectSkill(s)}
                className={cn(
                  'flex w-full items-baseline gap-2 border-l-2 px-3 py-2 text-left transition-colors',
                  i === skillIndex ? 'border-l-accent bg-panel-2' : 'border-l-transparent hover:bg-panel-2',
                )}
              >
                <span className="font-mono text-[11px] text-fg-dim">›_</span>
                <span className="flex-none font-mono text-[12px] text-accent-ink">/{s.name}</span>
                {s.argument_hint && <span className="flex-none font-mono text-[10.5px] text-fg-dim">{s.argument_hint}</span>}
                <span className="ml-auto truncate pl-3 text-[11px] text-fg-dim">{s.description}</span>
              </button>
            ))}
          </div>
        </div>
      )}
      <div
        onDragOver={(e) => { e.preventDefault(); setDragOver(true); }}
        onDragLeave={() => setDragOver(false)}
        onDrop={(e) => { e.preventDefault(); setDragOver(false); void addFiles(e.dataTransfer.files); }}
        ref={composerBoxRef}
        data-testid="composer-box"
        data-resting={composerResting ? 'true' : undefined}
        // Only typing opens it on focus: a button that takes focus on press
        // would otherwise move before its own click lands. Buttons open it on click.
        onFocus={(e) => { if (isPhone && (e.target as HTMLElement).tagName === 'TEXTAREA') setComposerOpen(true); }}
        onClickCapture={() => { if (isPhone) setComposerOpen(true); }}
        className={cn(
          'relative rounded-2xl border bg-panel shadow-[0_6px_24px_rgba(0,0,0,0.06)] transition-colors dark:shadow-[0_6px_24px_rgba(0,0,0,0.35)]',
          composerResting && 'flex items-center gap-0.5 p-1.5',
          // subtle 1px accent border on focus/drag — no glow ring
          dragOver ? 'border-accent' : 'border-line focus-within:border-fg-dim',
        )}
      >
        {editSource?.type === 'artifact' && (
          <div className="flex items-center gap-2 border-b border-line bg-panel-2 px-3 py-2 font-mono text-[10.5px]">
            <div
              data-testid="edit-source-thumbnail"
              aria-hidden="true"
              className="grid h-8 w-8 flex-none place-items-center overflow-hidden rounded-sm border border-line bg-panel text-accent-ink"
            >
              <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" strokeWidth="1.8"><rect x="3" y="4" width="18" height="16" rx="2" /><circle cx="8" cy="9" r="1.5" /><path d="m4 18 5-5 3 3 3-3 5 5" /></svg>
            </div>
            <div className="min-w-0 flex-1">
              <span className="block tracking-[0.12em] text-accent-ink">{tr('ui.home.editingImage')}</span>
              <span className="block truncate text-fg" title={editSource.artifact.filename || editSource.artifact.id}>
                {editSource.artifact.filename || tr('ui.home.imageSlice', { slice: editSource.artifact.id.slice(0, 8) })}
              </span>
            </div>
            <button
              type="button"
              aria-label={tr('ui.home.removeFilenameEditSource', { filename: editSource.artifact.filename || `image-${editSource.artifact.id.slice(0, 8)}` })}
              className="flex min-h-11 min-w-11 h-11 w-11 flex-none items-center justify-center text-fg-dim transition-colors hover:text-danger-ink md:h-8 md:w-8"
              onClick={() => setEditSource(null)}
            >
              <span aria-hidden="true">×</span>
            </button>
          </div>
        )}
        {/* Where the agent works: the computer, then the folder, at the top of the box. */}
        <div data-testid="composer-location" className={cn('flex min-w-0 flex-wrap items-center gap-0.5 px-2 pt-2', (voice.active || composerResting) && '!hidden')}>
          {(pcs.length > 0 || actBrowsers.length > 0 || chatComputerId || (inDeviceGroup && !incognito)) && (
            <ComputerChip
              devices={pcs}
              browsers={inBrowser && !actBrowsers.some((b) => b.id === chatComputerId)
                ? [...actBrowsers, ...browsers.filter((b) => b.id === chatComputerId)] : actBrowsers}
              value={chatComputerId}
              onChange={(id) => void changeComputer(id)}
              usualIsSandbox={runInSandbox}
              onPair={() => navigate('/settings/devices')}
              onOpen={() => { refreshPcs(); refreshGroup(); }}
              disabled={busy}
              runsOn={inDeviceGroup && !incognito ? {
                devices: groupDevices,
                value: runsOn,
                onPick: (computer, id) => void changeChoice(computer, id),
                runningOn: chatRunsOn?.running_on,
                disabled: savingChatDevice,
              } : undefined}
            />
          )}
          {/* A paired PC uses its own shared folders; a chat that runs on another device, that device's. */}
          {!chatPc && !foldersUnavailable && (
            <FolderChips
              key={folderPickerKey}
              load={deviceFolders.source ? deviceFolders : undefined}
              variant="button"
              className="min-w-0"
              folders={deviceFolders.folders ?? shownFolders}
              onChange={deviceFolders.source ? deviceFolders.change : changeFolders}
              source={deviceFolders.source}
              emptyLabel={tr('ui.home.scratchFolder')}
              disabled={busy}
            />
          )}
        </div>
        <QuoteChips quotes={quotes} onRemove={removeQuote} />
        {attachments.length > 0 && (
          <div className="flex flex-wrap gap-1.5 border-b border-line px-3 pb-1 pt-2.5">
            {attachments.map((a) => (
              <span
                key={a.id}
                className="group inline-flex max-w-full items-center gap-1.5 rounded border border-line bg-panel-2 py-1 pl-1 pr-1.5 font-mono text-[10.5px]"
              >
                {a.kind === 'image' ? (
                  <button
                    type="button"
                    aria-label={tr('ui.home.useNameAsEditSource', { name: a.name })}
                    aria-pressed={editSource?.type === 'attachment' && editSource.attachmentId === a.id}
                    title={tr('ui.home.useAsEditSource')}
                    className={cn(
                      'relative h-8 w-8 flex-none overflow-hidden rounded-sm border transition-colors',
                      editSource?.type === 'attachment' && editSource.attachmentId === a.id
                        ? 'border-accent ring-1 ring-accent'
                        : 'border-transparent hover:border-fg-dim',
                    )}
                    onClick={() => setEditSource({ type: 'attachment', attachmentId: a.id })}
                  >
                    {a.previewUrl
                      ? <img src={a.previewUrl} alt="" className="h-full w-full object-cover" />
                      : <span aria-hidden className="text-accent-ink">â—‡</span>}
                  </button>
                ) : (
                  <svg className="h-4 w-4 flex-none text-fg-dim" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" /><path d="M14 2v6h6" /></svg>
                )}
                <span className="truncate text-fg" title={a.name}>{a.name}</span>
                <button
                  onClick={() => removeAttachment(a.id)}
                  aria-label={tr('ui.home.removeName', { name: a.name })}
                  className="grid h-11 w-11 flex-none place-items-center text-fg-dim transition-colors hover:text-danger-ink md:h-auto md:w-auto"
                >
                  ✕
                </button>
              </span>
            ))}
            {editSource?.type === 'attachment' && (
              <button
                type="button"
                aria-label={tr('ui.home.clearEditSource')}
                className="min-h-11 px-1 font-mono text-[10.5px] text-fg-dim transition-colors hover:text-danger-ink md:min-h-0"
                onClick={() => setEditSource(null)}
              >
                {tr('ui.home.clearEdit')}
              </button>
            )}
          </div>
        )}
        {voice.active && <VoiceBar voice={voice} />}
        {liveVoice && (
          <div className="border-b border-line">
            <LiveVoicePanel live={live} approvals={approvals} question={question} onExit={() => setLiveVoice(false)} />
          </div>
        )}
        {playbookNote && (
          <div className="flex items-center justify-between gap-3 border-b border-line px-3 py-1.5 text-[12px] text-fg-dim" role="status">
            <span className={playbookNote.bad ? 'text-danger-ink' : undefined}>
              {playbookNote.bad || (playbookNote.busy ? tr('ui.home.writingThePlaybook') : tr('ui.home.savedTypeNameInAny', { name: playbookNote.name }))}
            </span>
            <span className="flex flex-none items-center gap-3">
              {playbookNote.name && (
                <a className="text-accent-ink hover:underline"
                  href={`/tasks/new?repeat=1&title=${encodeURIComponent(playbookNote.name.replace(/-/g, ' '))}&description=${encodeURIComponent(`Run the /${playbookNote.name} playbook.`)}`}>
                  {tr('ui.home.runOnASchedule')}
                </a>
              )}
              {playbookNote.name && <a className="text-accent-ink hover:underline" href="/settings/skills">{tr('ui.home.edit')}</a>}
              {!playbookNote.busy && (
                <button type="button" className="font-mono text-[10.5px] hover:text-fg" onClick={() => setPlaybookNote(null)}>{tr('ui.home.close')}</button>
              )}
            </span>
          </div>
        )}
        {(rework || reworkError) && (
          <div className="flex items-center justify-between gap-3 border-b border-line px-3 py-1.5 text-[12px] text-fg-dim" role="status">
            <span className={reworkError ? 'text-danger-ink' : undefined}>
              {reworkError || tr('ui.home.editingAnEarlierMessageSending')}
            </span>
            <button
              type="button"
              className="min-h-11 flex-none font-mono text-[10.5px] hover:text-fg md:min-h-0"
              onClick={() => { setRework(null); setReworkError(null); setInput(''); }}
            >
              {tr('ui.home.cancel')}
            </button>
          </div>
        )}
        <DraftTextarea
          ref={inputRef}
          draft={draft}
          rows={1}
          onChange={(e) => { setMenuHidden(false); updateSlash(e.target.value, e.target.selectionStart ?? e.target.value.length); }}
          onSelect={(e) => updateSlash(e.currentTarget.value, e.currentTarget.selectionStart ?? 0)}
          onPaste={(e) => {
            // Paste images (screenshots, copied pictures) straight into attachments;
            // let text paste through untouched.
            const imgs = Array.from(e.clipboardData.files || []).filter((f) => f.type.startsWith('image/'));
            if (imgs.length) { e.preventDefault(); void addFiles(imgs); }
          }}
          onKeyDown={(e) => {
            if (skillMenuOpen) {
              if (e.key === 'ArrowDown') { e.preventDefault(); setSkillIndex((i) => Math.min(i + 1, filteredSkills.length - 1)); return; }
              if (e.key === 'ArrowUp') { e.preventDefault(); setSkillIndex((i) => Math.max(i - 1, 0)); return; }
              if (e.key === 'Enter' || e.key === 'Tab') { e.preventDefault(); selectSkill(filteredSkills[skillIndex]); return; }
              if (e.key === 'Escape') { e.preventDefault(); setMenuHidden(true); return; }
            }
            if (
              isPlainKey(e, 'Escape')
              && busy
              && !stopping
              && !stoppingRef.current
              && !fileExpanded
              && !appViewExpanded
              && !artifactExpanded
              && !changesExpanded
              && !sideOpen
              && !voice.active
              && !liveVoice
              && !hasOpenOverlay()
            ) {
              // Stop the current step; anything waiting goes next.
              e.preventDefault();
              void stop();
              return;
            }
            if (isSendKey(e, getSendKey())) {
              e.preventDefault();
              send(draft.get());
            }
          }}
          role="combobox"
          aria-label={tr('ui.home.messageTheAgent')}
          aria-expanded={skillMenuOpen}
          aria-controls="skill-menu"
          aria-activedescendant={skillMenuOpen ? `skill-opt-${skillIndex}` : undefined}
          placeholder={question && !question.secret
            ? tr('ui.home.answerAboveOrTypeHere')
            : busy && question === null
            ? tr('ui.home.addToWhatItS')
            : empty ? tr('ui.home.askAnything') : tr('ui.home.replyToName', { name: currentAgent?.name || 'the agent' })}
          className={cn('block min-h-11 max-h-48 w-full resize-none bg-transparent outline-none focus-visible:outline-none px-4 pb-1 pt-3.5 text-[15px] text-fg placeholder:text-fg-dim', voice.active && '!hidden',
            composerResting && 'order-2 !h-11 min-w-0 flex-1 overflow-hidden whitespace-nowrap !px-1.5 !pb-0 !pt-[11px]')}
        />
        <div data-testid="composer-controls" className={cn(composerResting ? 'contents' : 'flex min-w-0 items-center gap-0.5 px-2 pb-2 pt-1', voice.active && '!hidden')}>
          <div className={cn('min-w-0', composerResting && 'order-1 flex-none')}>
          {confirmAutoApprove && (
            <AutoApproveConfirm onConfirm={() => setAutoApproveOn(true)} onClose={() => setConfirmAutoApprove(false)} />
          )}
          <ComposerMenu
            onAttach={() => fileInputRef.current?.click()}
            onRunTask={() => void send(draft.get(), 'task')}
            runTaskDisabled={busy || !!uploadError || !isConnected || !hasInput || attachments.length > 0 || editSource !== null || runsRemotely || savingChatDevice}
            runTaskTitle={runsRemotely ? tr('ui.runsOn.tasksLocal') : attachments.length > 0 || editSource !== null
              ? tr('ui.home.taskModeDoesNotSupport')
              : tr('ui.home.createAPersistedTaskAnd')}
            bypass={bypass}
            onToggleBypass={toggleBypass}
            incognito={incognito}
            onToggleIncognito={() => setIncognito((v) => !v)}
            incognitoDisabled={!!activeSessionId}
            incognitoTitle={activeSessionId
              ? (incognito ? tr('ui.home.thisChatIsIncognito') : tr('ui.home.incognitoCanOnlyBeTurned'))
              : tr('ui.home.incognitoTheChatIsnT')}
            reasoning={reasoning}
            onReasoning={changeReasoning}
            swarm={incognito ? undefined : { on: swarmOn, onToggle: toggleSwarm }}
            fast={fastProvider ? { on: fastOn, onToggle: () => changeFast(!fastOn) } : undefined}
            sandbox={!chatPc && (sandboxOn || runInSandbox) ? {
              on: runInSandbox,
              available: sandboxOn,
              onToggle: () => void toggleSandbox(),
              hideTag: pcs.length > 0,
            } : undefined}
            phone={isPhone}
            resting={composerResting}
            onLiveVoice={() => setLiveVoice(true)}
            onSideQuestion={activeSessionId ? () => setSideOpen(true) : undefined}
            liveVoiceDisabled={!isConnected}
            model={(
<ChatModelPicker agentLlm={currentAgent?.llm} agentId={currentAgent?.id} value={chatModel} onChange={changeChatModel} />
            )}
          >
            {empty && (
              <div className="min-w-0 flex-none">
                <AgentPickerChip agents={agents} teams={teams} currentAgentId={agentId} onPick={startChatWith} />
              </div>
            )}
            {chatProject && (
              <span className="inline-flex h-9 min-w-0 max-w-[180px] flex-none items-center gap-1.5 rounded-lg border border-line px-2 text-[12px] text-fg-dim md:h-7"
                title={tr('ui.projects.inProject', { name: chatProject.name })}>
                <span className="h-2 w-2 flex-none rounded-full" style={{ background: projectSwatch(chatProject) }} />
                <button type="button" onClick={() => navigate(`/projects/${chatProject.id}`)} className="min-w-0 truncate hover:text-fg">{chatProject.name}</button>
                {!activeSessionId && (
                  <button type="button" aria-label={tr('ui.projects.notInProject')} onClick={() => setDraftProject(null)} className="flex-none hover:text-fg">✕</button>
                )}
              </span>
            )}
            {teamAvailable && (
              <button
                type="button"
                aria-pressed={teamOn}
                onClick={() => void toggleTeam()}
                title={teamOn
                  ? tr('ui.projects.teamOnHint', { count: chatProject?.agents?.length ?? 0 })
                  : tr('ui.projects.teamOffHint')}
                aria-label={tr('ui.projects.team')}
                className={cn(
                  'inline-grid h-9 w-9 flex-none place-items-center rounded-lg border md:h-7 md:w-7',
                  teamOn ? 'border-accent bg-accent/10 text-accent-ink' : 'border-line text-fg-dim hover:text-fg',
                )}
              >
                <svg aria-hidden viewBox="0 0 16 16" className="h-3.5 w-3.5 flex-none" fill="none" stroke="currentColor" strokeWidth="1.5">
                  <circle cx="5.5" cy="5.5" r="2.2" /><circle cx="11" cy="6.5" r="1.8" />
                  <path d="M1.8 13c.4-2.2 1.9-3.6 3.7-3.6s3.3 1.4 3.7 3.6M9.2 10.1c.5-.4 1.1-.6 1.8-.6 1.5 0 2.7 1.1 3 3" />
                </svg>
              </button>
            )}
            {speedProvider && (
              <ComposerDial
                testId="speed-dial"
                value={serviceTier}
                chipLabel={serviceTier ? serviceTierShort(serviceTier) : (effectiveAgentTier && effectiveAgentTier !== 'standard' ? serviceTierShort(effectiveAgentTier) : tr('ui.home.speed'))}
                ariaLabel={tr('ui.home.modelSpeedValue', { value: serviceTier ? serviceTierLabel(serviceTier) : 'Default' })}
                listboxLabel={tr('ui.home.modelSpeed')}
                title={tr('ui.home.modelSpeedValue', { value: serviceTier ? serviceTierLabel(serviceTier) : (effectiveAgentTier ? `${serviceTierLabel(effectiveAgentTier)} (agent default)` : 'Default') })}
                active={Boolean(serviceTier)}
                options={SPEED_DIAL_OPTIONS}
                onChange={changeServiceTier}
                icon={(
                  <svg aria-hidden width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" className="flex-none">
                    <path d="M13 2 3 14h7l-1 8 10-12h-7l1-8z" />
                  </svg>
                )}
              />
            )}
            <ComposerDial
              testId="pacing-dial"
              value={actionPacing}
              chipLabel={actionPacing ? actionPacingShort(actionPacing) : tr('ui.home.pacing')}
              ariaLabel={tr('ui.home.actionPacingValue', { value: actionPacing ? actionPacingLabel(actionPacing) : 'Default' })}
              listboxLabel={tr('ui.home.actionPacing')}
              title={tr('ui.home.computerActionPacingValue', { value: actionPacing ? actionPacingLabel(actionPacing) : 'Default (Balanced)' })}
              active={Boolean(actionPacing)}
              options={PACING_DIAL_OPTIONS}
              onChange={changeActionPacing}
              icon={(
                <svg aria-hidden width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" className="flex-none">
                  <path d="M12 14l4-4" />
                  <path d="M3.34 19a10 10 0 1 1 17.32 0" />
                </svg>
              )}
            />
          </ComposerMenu>
          </div>
          <span className={cn('flex-1', composerResting && 'hidden')} />
          {/* Plan limits sit on the right, next to the send controls. */}
          <div className={cn('flex-none', composerResting && 'hidden')}><LimitsGauge provider={turnProvider} /></div>
          {!voice.active && !liveVoice && !(busy && hasInput) && (
            <>
              {activeSessionId && (
                <SideQuestionButton onClick={() => setSideOpen((v) => !v)} active={sideOpen} className="rounded-lg max-sm:hidden" />
              )}
              {!isPhone && <LiveVoiceButton onClick={() => setLiveVoice(true)} disabled={!isConnected} className="rounded-lg" />}
              <MicButton voice={voice} className={cn('rounded-lg', composerResting && 'order-3')} />
            </>
          )}
          {busy && !!hasInput && !voice.active && (
            // While it works, typed text is sent into the running task;
            // Stop moves over to where the mic was.
            <button
              onClick={() => void stop()}
              disabled={stopping}
              aria-label={stopping ? tr('ui.home.stoppingResponse') : tr('ui.home.stopResponse')}
              className="grid h-11 w-11 place-items-center rounded-full border border-line text-fg transition hover:border-danger hover:text-danger-ink disabled:opacity-60 md:h-9 md:w-9"
            >
              <svg aria-hidden="true" width="12" height="12" viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="6" width="12" height="12" rx="1" /></svg>
            </button>
          )}
          <button
            onClick={() => { if (busy && !hasInput) void stop(); else void send(draft.get()); }}
            disabled={busy && !hasInput ? stopping : (!!uploadError || !isConnected || (!hasInput && attachments.length === 0))}
            aria-label={busy && !hasInput ? (stopping ? tr('ui.home.stoppingResponse') : tr('ui.home.stopResponse')) : tr('ui.home.send')}
            className={cn(
              'grid h-11 w-11 flex-none place-items-center rounded-full transition disabled:cursor-not-allowed disabled:opacity-50 hover:brightness-105 md:h-8 md:w-8',
              busy && !hasInput ? 'bg-danger text-bg' : 'bg-accent text-accent-foreground',
              voice.active && '!hidden',
              composerResting && 'order-3',
            )}
          >
            {busy && !hasInput && stopping ? (
              <svg className="h-4 w-4 animate-spin" viewBox="0 0 24 24" aria-hidden><circle cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="3" fill="none" className="opacity-25" /><path d="M4 12a8 8 0 0 1 8-8" stroke="currentColor" strokeWidth="3" fill="none" strokeLinecap="round" /></svg>
            ) : busy && !hasInput ? (
              <svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="6" width="12" height="12" rx="1" /></svg>
            ) : (
              <svg aria-hidden width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round"><path d="M12 19V5M5 12l7-7 7 7" /></svg>
            )}
          </button>
        </div>
        <input
          ref={fileInputRef}
          type="file"
          multiple
          accept={ACCEPT_ATTR}
          className="hidden"
          onChange={(e) => { void addFiles(e.target.files || []); e.target.value = ''; }}
        />
      </div>
      {uploadError && (
        <div role="alert" className="mt-1.5 font-mono text-[10.5px] text-danger-ink">{uploadError}</div>
      )}
      {stopError && (
        <div role="alert" className="mt-1.5 font-mono text-[10.5px] text-danger-ink">{stopError}</div>
      )}
      {steerError && (
        <div role="alert" className="mt-1.5 font-mono text-[10.5px] text-danger-ink">{steerError}</div>
      )}
      <VoiceNotice voice={voice} />
      {/* Key hints: only before the first message, and never over the theme's drawing. */}
      {empty && (
        <div className="mt-1.5 hidden items-center gap-x-4 px-2 text-[11px] text-fg-dim md:flex">
          <SendKeyHint />
        </div>
      )}
    </div>
  );

  // ── Chill mode ──
  // What the chat made shows as previews; clicking one fills the window.
  const closeStage = useCallback(() => {
    closeArtifact();
    closeAppView();
    closeChanges();
    closeFile();
    setComputerOpen(false);
  }, [closeArtifact, closeAppView, closeChanges, closeFile]);
  const showComputer = useCallback(() => {
    closeArtifact();
    closeAppView();
    closeChanges();
    closeFile();
    setComputerFocus(null);
    setComputerOpen(true);
  }, [closeArtifact, closeAppView, closeChanges, closeFile]);
  // Turn by turn: null is the newest turn, which also follows new turns.
  const [chillTurnPick, setChillTurnPick] = useState<number | null>(null);
  const chillWasBusyRef = useRef(false);
  useEffect(() => {
    const was = chillWasBusyRef.current;
    chillWasBusyRef.current = busy;
    // A new turn: the answer comes back on screen while it is written.
    if (chill && busy && !was) { closeStage(); setChillTurnPick(null); }
  }, [chill, busy, closeStage]);

  useEffect(() => { setChillTurnPick(null); }, [activeSessionId]);
  const chillTurnRanges = useMemo(() => (chill ? splitTurns(messages, isUserTurn) : []), [chill, messages]);
  const chillLastTurn = chillTurnRanges.length - 1;
  const chillTurnIndex = chillTurnPick !== null && chillTurnPick < chillLastTurn ? chillTurnPick : Math.max(0, chillLastTurn);
  const chillOnLatest = chillTurnIndex >= chillLastTurn;
  /** The assistant's part of the turn on screen. */
  const chillReplies = useMemo(() => repliesOf(messages, chillTurnRanges[chillTurnIndex]), [messages, chillTurnRanges, chillTurnIndex]);
  const chillTurns = useMemo((): ChillTurn[] => chillTurnRanges.map((range) => {
    const asked = range.user === null ? null : messages[range.user];
    const made = madeInTurn(repliesOf(messages, range));
    const first = made.pages[0] ? { made: 'page' as const, madeName: made.pages[0].title }
      : made.files[0] ? { made: 'file' as const, madeName: made.files[0].name } : { made: null, madeName: null };
    return {
      key: asked?.id ?? `start:${range.start}`,
      question: asked ? asked.content.replace(/\n?📎 .*$/s, '') : '',
      at: asked?.timestamp ?? messages[range.start]?.timestamp ?? null,
      ...first,
    };
  }), [chillTurnRanges, messages]);
  const pickChillTurn = useCallback((index: number) => {
    closeStage();
    setChillTurnPick(index >= chillLastTurn ? null : index);
  }, [closeStage, chillLastTurn]);

  const chillRail = useMemo((): ChillRailItem[] => {
    if (!chill) return [];
    const items: ChillRailItem[] = [{ key: 'answer', kind: 'answer', label: tr('ui.chill.answer') }];
    for (const page of chatItems?.pages ?? []) items.push({ key: `page:${page.id}`, kind: 'page', label: page.title });
    for (const file of chatFiles) items.push({ key: `file:${file.id}`, kind: 'file', label: file.name, fileKind: file.kind });
    for (const view of chatAppViews) items.push({ key: `app:${view.id}`, kind: 'app', label: view.title || view.app });
    if (agentDesktop || chatPcDevice) items.push({ key: 'computer', kind: 'computer', label: chatPcDevice ? chatPcDevice.name : tr('ui.chill.assistantSComputer') });
    // Something on screen that the lists haven't caught up with yet.
    const open = artifactOpen ? `page:${artifactOpen}` : fileOpen ? `file:${fileOpen}` : appViewOpen ? `app:${appViewOpen}` : null;
    if (open && !items.some((i) => i.key === open)) {
      items.push(open.startsWith('page') ? { key: open, kind: 'page', label: tr('ui.chill.page') }
        : open.startsWith('file') ? { key: open, kind: 'file', label: tr('ui.chill.file') }
          : { key: open, kind: 'app', label: tr('ui.chill.app') });
    }
    if (computerOpen && !items.some((i) => i.key === 'computer')) items.push({ key: 'computer', kind: 'computer', label: tr('ui.chill.assistantSComputer') });
    return items;
  }, [chill, chatItems, chatFiles, chatAppViews, agentDesktop, chatPcDevice, artifactOpen, fileOpen, appViewOpen, computerOpen]);
  // Pages and files show as previews in their own turn; apps and the computer
  // have none, so they get a strip over the stage.
  const chillStripItems = useMemo(() => {
    const others = chillRail.filter((item) => item.kind === 'app' || item.kind === 'computer');
    return others.length ? [chillRail[0], ...others] : [];
  }, [chillRail]);
  const chillActive = artifactOpen ? `page:${artifactOpen}` : fileOpen ? `file:${fileOpen}` : appViewOpen ? `app:${appViewOpen}`
    : changesOpen ? 'changes' : computerOpen ? 'computer' : 'answer';
  const openChillItem = (key: string) => {
    if (key === 'answer') closeStage();
    else if (key === 'computer') showComputer();
    else if (key.startsWith('page:')) showArtifact(key.slice(5));
    else if (key.startsWith('file:')) showFile(key.slice(5));
    else if (key.startsWith('app:')) showAppView(key.slice(4));
  };

  // The helper agent the assistant is working with right now.
  const chillHelper = useMemo(() => {
    if (!chill || !busy) return null;
    for (let i = messages.length - 1; i >= 0 && !isUserTurn(messages[i]); i -= 1) {
      const tools = messages[i].tools ?? [];
      for (let j = tools.length - 1; j >= 0; j -= 1) {
        const tool = tools[j];
        if (tool.status !== 'running') continue;
        const name = tool.name.toLowerCase().replace(/[\s-]+/g, '_');
        if (!['call_agent', 'start_chat', 'create_agent', 'message_chat', 'check_chat', 'create_new_team'].includes(name)) continue;
        let params: Record<string, unknown> = {};
        try { params = JSON.parse(tool.params || '{}'); } catch { /* shown without a name */ }
        const who = String(params.name || params.agent || params.agent_name || '').trim();
        const doing = name === 'create_agent' ? tr('ui.chill.settingUpANewHelper')
          : name === 'call_agent' ? tr('ui.chill.workingOnAPart')
            : name === 'start_chat' ? tr('ui.chill.startedOnItsPart')
              : name === 'create_new_team' ? tr('ui.chill.puttingATeamTogether')
                : tr('ui.chill.checkingIn');
        return { name: who || tr('ui.chill.helper'), doing };
      }
    }
    return null;
  }, [chill, busy, messages]);

  // What the assistant is doing right now, shown while it works.
  const chillDoing = useMemo(() => {
    if (!chill || !busy) return null;
    for (let i = messages.length - 1; i >= 0 && !isUserTurn(messages[i]); i -= 1) {
      const running = (messages[i].tools ?? []).filter((t) => t.status === 'running');
      if (running.length) return humanizeToolName(running[running.length - 1].name);
    }
    return null;
  }, [chill, busy, messages]);

  const chillQuestion = chillTurns[chillTurnIndex]?.question || null;
  const chillAnswer = useMemo(() => {
    for (let i = chillReplies.length - 1; i >= 0; i -= 1) {
      const m = chillReplies[i];
      // The words only: the model's reasoning shows in its own folded line.
      const words = m.role === 'assistant' ? answerWords(m.content, m.plain) : '';
      if (words.trim()) return words;
    }
    return null;
  }, [chillReplies]);
  // This turn's thinking: all of it, timed together. Live while the newest
  // row is still inside a <think> block the server hasn't timed yet.
  // This turn's thinking: a live count and preview while it thinks, then "Thought for".
  const chillThought = useMemo(
    () => turnThought(chillReplies, streaming && chillOnLatest ? messages[messages.length - 1] ?? null : null),
    [chillReplies, messages, streaming, chillOnLatest],
  );
  // Cards the assistant showed this turn (Show Card): tables, charts, buttons.
  const chillCards = useMemo(() => {
    const out: { key: string; card: NonNullable<ToolUse['card']> }[] = [];
    for (const message of chillReplies) {
      (message.tools ?? []).forEach((tool, j) => {
        if (tool.status === 'done' && tool.card) out.push({ key: `${message.id}:${tool.id || j}`, card: tool.card });
      });
    }
    return out;
  }, [chillReplies]);
  const chillLastFiles = useMemo(() => {
    for (let i = chillReplies.length - 1; i >= 0; i -= 1) {
      const files = chillReplies[i].filesMade;
      if (files?.length) return files;
    }
    return [];
  }, [chillReplies]);
  // Previews under the answer: what this turn shared or published.
  const chillMade = useMemo(() => ({ ...madeInTurn(chillReplies), usedComputer: usedComputer(chillReplies) }), [chillReplies]);

  const switchToFull = useCallback(() => {
    setUiMode('full');
    stopSpeaking();
    navigate(activeSessionId && !incognito ? chatHref({ id: activeSessionId, kind: 'agent' }, { popout }) : withPopout('/home', popout));
  }, [activeSessionId, incognito, navigate, popout]);
  const switchToChill = useCallback(() => {
    if (popout) return;
    setUiMode('chill');
    navigate(CHILL_PATH);
  }, [navigate, popout]);
  useEffect(() => {
    if (hasStageContext) return;
    const onKey = (event: KeyboardEvent) => {
      if (!isModeSwitchKey(event)) return;
      if (popout && !chill) return;
      event.preventDefault();
      if (chill) switchToFull();
      else switchToChill();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [hasStageContext, chill, popout, switchToFull, switchToChill]);
  useEffect(() => { if (chill) setUiMode('chill'); }, [chill]);

  const chillComposer = (
    <div className="relative">
      <QuoteChips quotes={quotes} onRemove={removeQuote} variant="chill" />
      {attachments.length > 0 && (
        <div className="mb-2 flex flex-wrap gap-1.5 px-1">
          {attachments.map((a) => (
            <span key={a.id} className="chill-glass inline-flex max-w-full items-center gap-1.5 rounded-full py-1 pl-1 pr-2 text-[12px]">
              {a.kind === 'image' && a.previewUrl
                ? <img src={a.previewUrl} alt="" className="h-6 w-6 rounded-full object-cover" />
                : <span aria-hidden className="grid h-6 w-6 place-items-center rounded-full bg-panel-2 text-fg-dim">
                  <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" /><path d="M14 2v6h6" /></svg>
                </span>}
              <span className="max-w-[180px] truncate" title={a.name}>{a.name}</span>
              <button type="button" onClick={() => removeAttachment(a.id)} aria-label={tr('ui.home.removeName', { name: a.name })}
                className="grid h-9 w-9 place-items-center rounded-full text-fg-dim hover:text-danger-ink md:h-5 md:w-5">✕</button>
            </span>
          ))}
        </div>
      )}
      <div
        onDragOver={(e) => { e.preventDefault(); setDragOver(true); }}
        onDragLeave={() => setDragOver(false)}
        onDrop={(e) => { e.preventDefault(); setDragOver(false); void addFiles(e.dataTransfer.files); }}
        className={cn('chill-composer overflow-hidden rounded-[26px] border transition-colors', dragOver ? 'border-accent' : 'focus-within:border-fg-dim')}
      >
        {voice.active && <div className="px-2 pt-1"><VoiceBar voice={voice} /></div>}
        {liveVoice && (
          <div className="border-b border-line px-1">
            <LiveVoicePanel live={live} approvals={approvals} question={question} onExit={() => setLiveVoice(false)} />
          </div>
        )}
        <div className={cn('flex items-end gap-1 p-2', voice.active && '!hidden', empty && 'sm:p-3')}>
          <button type="button" onClick={() => fileInputRef.current?.click()} aria-label={tr('ui.chill.addFiles')} title={tr('ui.chill.addFiles')}
            className="grid h-11 w-11 flex-none place-items-center rounded-full text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg">
            <svg aria-hidden width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round"><path d="M12 5v14M5 12h14" /></svg>
          </button>
          <DraftTextarea
            ref={inputRef}
            draft={draft}
            rows={1}
            onPaste={(e) => {
              const imgs = Array.from(e.clipboardData.files || []).filter((f) => f.type.startsWith('image/'));
              if (imgs.length) { e.preventDefault(); void addFiles(imgs); }
            }}
            onKeyDown={(e) => {
              if (
                isPlainKey(e, 'Escape')
                && busy
                && !stopping
                && !stoppingRef.current
                && !fileExpanded
                && !appViewExpanded
                && !artifactExpanded
                && !changesExpanded
                && !voice.active
                && !liveVoice
                && !hasOpenOverlay()
              ) { e.preventDefault(); void stop(); return; }
              if (isSendKey(e, getSendKey())) { e.preventDefault(); void send(draft.get()); }
            }}
            aria-label={tr('ui.chill.messageYourAssistant')}
            placeholder={busy && question === null ? tr('ui.chill.addSomethingWhileItWorks') : isPhone ? tr('ui.chill.askOrJustTalk') : tr('ui.chill.askAnythingOrJustTalk')}
            className={cn('block max-h-48 min-h-11 min-w-0 flex-1 resize-none bg-transparent px-1.5 py-2.5 text-[16px] text-fg outline-none placeholder:text-fg-dim focus-visible:outline-none', empty && 'sm:text-[18px]')}
          />
          {busy && !hasInput ? (
            <button type="button" onClick={() => void stop()} disabled={stopping}
              aria-label={stopping ? tr('ui.home.stoppingResponse') : tr('ui.home.stopResponse')}
              className="grid h-11 w-11 flex-none place-items-center rounded-full bg-fg text-bg transition disabled:opacity-60">
              <svg aria-hidden width="13" height="13" viewBox="0 0 24 24" fill="currentColor"><rect x="5" y="5" width="14" height="14" rx="3" /></svg>
            </button>
          ) : hasInput || attachments.length > 0 ? (
            <button type="button" onClick={() => void send(draft.get())} disabled={!!uploadError || !isConnected}
              aria-label={tr('ui.home.send')}
              className="grid h-11 w-11 flex-none place-items-center rounded-full bg-accent text-accent-foreground transition hover:brightness-105 disabled:cursor-not-allowed disabled:opacity-50">
              <svg aria-hidden width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round"><path d="M12 19V5M5 12l7-7 7 7" /></svg>
            </button>
          ) : null}
          {!hasInput && !liveVoice && (
            <>
              <MicButton voice={voice} className="h-11 w-11 flex-none rounded-full md:h-11 md:w-11" />
              <button type="button" onClick={() => setLiveVoice(true)} disabled={!isConnected}
                aria-label={tr('ui.liveVoice.liveVoiceMode')} title={tr('ui.liveVoice.liveVoiceTalkHandsFree')}
                className={cn('grid flex-none place-items-center rounded-full bg-accent text-accent-foreground transition hover:brightness-105 disabled:opacity-50', empty ? 'h-12 w-12' : 'h-11 w-11', busy && 'hidden')}>
                <svg aria-hidden width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round"><path d="M4 10v4M8 7v10M12 4v16M16 7v10M20 10v4" /></svg>
              </button>
            </>
          )}
        </div>
        <input ref={fileInputRef} type="file" multiple accept={ACCEPT_ATTR} className="hidden"
          onChange={(e) => { void addFiles(e.target.files || []); e.target.value = ''; }} />
      </div>
      {uploadError && <div role="alert" className="mt-1.5 px-2 text-[12px] text-danger-ink">{uploadError}</div>}
      {stopError && <div role="alert" className="mt-1.5 px-2 text-[12px] text-danger-ink">{stopError}</div>}
      {steerError && <div role="alert" className="mt-1.5 px-2 text-[12px] text-danger-ink">{steerError}</div>}
      <VoiceNotice voice={voice} />
    </div>
  );

  const chillStage = !chill ? null
    : artifactOpen ? <ArtifactViewer pageId={artifactOpen} variant="panel" onClose={closeStage} onGone={closeArtifact} />
      : fileOpen ? <FileViewer fileId={fileOpen} onClose={closeStage} onQuote={quoteFromFile} />
        : changesOpen ? (
          <ChangesPanel key={changesOpen.seq} state={chatChanges} initialSource={changesOpen.source} initialPath={changesOpen.path} onClose={closeStage} onCopyBack={copyBack} />
        ) : appViewOpen ? (
          <AppViewPanel viewId={appViewOpen} onClose={closeStage} onGone={closeAppView} onSendMessage={(text) => { void send(text); }} />
        ) : computerOpen ? (chatPcDevice
          ? <PcScreenPanel device={chatPcDevice} onClose={closeStage} />
          : <ComputerPanel agents={agents.map((a) => ({ id: String(a.id), name: a.name }))} focusAgentId={agentId}
            focusDesktop={chatDesktopName} requestedDesktop={computerFocus}
            desktopLabels={projectDesktopLabels} desktopAgents={projectDesktopAgents}
            takeOverRequest={takeOverRequest} onTakeOverStarted={() => setTakeOverRequest(null)} onClose={closeStage} />
        ) : null;

  // Cards that wait on the person, shared by both layouts.
  const errorCard = error && (
            <div role="alert" className="mx-auto my-4 flex w-[calc(100%-3rem)] max-w-[720px] items-center justify-between gap-3 border-l-2 border-danger bg-danger/5 px-3 py-2 font-mono text-[12px] text-danger-ink">
              <span>{tr('ui.home.connectionErrorTheStreamStopped')}</span>
              <button onClick={reconnect} className="min-h-11 flex-none rounded border border-line px-2 py-0.5 transition-colors hover:border-fg-dim hover:text-fg md:min-h-0">
                {tr('ui.home.retry')}
              </button>
            </div>
          );
  const questionCard = question && (
            <QuestionCard
              question={question}
              onAnswer={(answer) => postQuestionAction(question, 'answer', answer)}
              onCancel={() => postQuestionAction(question, 'cancel')}
              onStopTimer={() => postQuestionAction(question, 'stop_timer')}
            />
          );
  const changesCards = activeSessionId && agentId && (
            <ChangesCards
              sessionId={activeSessionId}
              sources={busy ? [] : chatChanges.changes?.sources ?? []}
              working={chatChanges.working}
              onOpen={openChanges}
              onCopyBack={copyBack}
              onUndoAll={(src) => void chatChanges.act({ action: 'reject', source: src.key })}
            />
          );
  const approvalCards = approvals.map((a) => a.answer_on_device ? (
            <ChatApprovalCard key={a.request_id} approval={a}>
              <PanelCard tag={tr('ui.home.approval')} title={humanizeToolName(a.tool_name)}
                subtitle={tr('ui.home.answerOnRunner', { device: a.answer_on_device })}
                footer={<PanelButton kind="danger" onClick={() => respondApproval(a.request_id, false)}>{tr('ui.home.deny')}</PanelButton>} />
            </ChatApprovalCard>
          ) : a.access ? (
            <ChatApprovalCard key={a.request_id} approval={a}>
              <AccessRequestCard
                access={a.access}
                agentName={a.access.agent || currentAgent?.name}
                onAnswer={(grant) => void respondApproval(a.request_id, !!grant, false, false, undefined, false, grant ?? undefined)}
              />
            </ChatApprovalCard>
          ) : a.takeover ? (
            <ChatApprovalCard key={a.request_id} approval={a}>
              <PanelCard
                tag={<>{tr('ui.takeover.tag')}</>}
                title={tr('ui.takeover.title', { name: currentAgent?.name || tr('ui.takeover.anAgent') })}
                subtitle={a.takeover.reason || undefined}
                footer={(
                  <>
                    <PanelButton
                      kind="primary"
                      onClick={() => {
                        const desktop = a.takeover?.desktop || 'main';
                        void respondApproval(a.request_id, true);
                        if (stageActive && stageOpenStage) {
                          const at = Date.now();
                          setTakeOverRequest({ desktop, at });
                          stageOpenStage({ kind: 'computer', desktop, takeOverAt: at }, { source: 'user' });
                          return;
                        }
                        closeArtifact(); closeAppView(); closeChanges(); closeFile();
                        setTakeOverRequest({ desktop, at: Date.now() });
                        setComputerOpen(true);
                      }}
                    >
                      {tr('ui.takeover.takeOver')}
                    </PanelButton>
                    <span className="grow" />
                    <PanelButton onClick={() => respondApproval(a.request_id, false)}>{tr('ui.takeover.skip')}</PanelButton>
                  </>
                )}
              >
                <p className="text-[12.5px] leading-relaxed text-fg-dim">{tr('ui.takeover.hint')}</p>
              </PanelCard>
            </ChatApprovalCard>
          ) : isAppControlApproval(a) ? (
            <div key={a.request_id} className="mx-auto my-4 w-[calc(100%-3rem)] max-w-[720px]">
              <Tier2ApprovalCard
                approval={a}
                autoSettle={false}
                onApprove={() => respondApproval(a.request_id, true)}
                onDeny={() => respondApproval(a.request_id, false)}
              />
            </div>
          ) : (
            <ChatApprovalCard key={a.request_id} approval={a}>
              <PanelCard
                tone="danger"
                tag={<>{tr('ui.home.approval')}</>}
                title={<>{tr('ui.home.run')}{' '}<span className="text-accent-ink">{humanizeToolName(a.tool_name)}</span>?</>}
                subtitle={a.details || undefined}
                fields={[
                  { label: tr('ui.home.tool'), value: humanizeToolName(a.tool_name) },
                  { label: tr('ui.home.risk'), value: <span className={a.risk_level === 'high' || a.risk_level === 'critical' ? 'text-danger-ink' : undefined}>{a.risk_level}</span> },
                  ...(a.app ? [{ label: tr('ui.home.app'), value: a.app.label }] : []),
                  ...(scriptCode(a) ? [{ label: tr('ui.home.script'), value: <pre className="max-h-56 overflow-auto whitespace-pre-wrap break-words rounded-md bg-panel-2 p-2 font-mono text-[11.5px] leading-snug">{scriptCode(a)}</pre> }] : []),
                ]}
                footer={(
                  <>
                    <PanelButton kind="primary" onClick={() => respondApproval(a.request_id, true)}>{tr('ui.home.approve')}</PanelButton>
                    {!a.always_ask && <PanelButton onClick={() => respondApproval(a.request_id, true, true)}>{tr('ui.home.approveForSession')}</PanelButton>}
                    {a.full_shell && (
                      <PanelButton onClick={() => respondApproval(a.request_id, true, true, true)} title={tr('ui.home.runEveryShellCommandIn')}>{tr('ui.home.allowAllCommandsInThis')}</PanelButton>
                    )}
                    {a.app && (
                      <>
                        <PanelButton onClick={() => respondApproval(a.request_id, true, false, false, 'chat')} title={tr('ui.home.letAgentsClickAndType', { label: a.app.label })}>{tr('ui.home.allowLabelInThisChat', { label: a.app.label })}</PanelButton>
                        <PanelButton onClick={() => respondApproval(a.request_id, true, false, false, 'always')} title={tr('ui.home.neverAskAgainBeforeAgents', { label: a.app.label })}>{tr('ui.home.alwaysAllowLabel', { label: a.app.label })}</PanelButton>
                      </>
                    )}
                    {a.always && (
                      <PanelButton onClick={() => respondApproval(a.request_id, true, true, false, undefined, true)}
                        title={a.always.kind === 'command' ? tr('ui.approvals.alwaysCommandHint', { label: a.always.label }) : tr('ui.approvals.alwaysToolHint')}>
                        {a.always.kind === 'command' ? tr('ui.approvals.alwaysAllowCommand', { label: a.always.label }) : tr('ui.approvals.alwaysAllow')}
                      </PanelButton>
                    )}
                    <span className="grow" />
                    <PanelButton kind="danger" onClick={() => respondApproval(a.request_id, false)}>{tr('ui.home.deny')}</PanelButton>
                  </>
                )}
              >
                {a.params && Object.keys(a.params).length > 0 ? (
                  <pre className="max-h-40 overflow-auto rounded border border-line bg-panel-2 p-2 font-mono text-[11px] text-fg-dim">{JSON.stringify(a.params, null, 2)}</pre>
                ) : undefined}
              </PanelCard>
            </ChatApprovalCard>
          ));

  const chillPlans = chatSwarms.swarms.filter((s) => s.status === 'planned');
  if (chill) {
    return (
      <>
      <ChillScreen
        empty={empty && !waiting}
        name={user?.name}
        assistantName={currentAgent?.name || tr('ui.chill.assistant')}
        composer={chillComposer}
        stage={chillStage}
        question={chillQuestion}
        answer={chillAnswer}
        streaming={streaming && chillOnLatest}
        thinking={busy && chillOnLatest && question === null ? chillStatus({
          planning: planning || null, doing: chillDoing, waiting, answer: chillAnswer, thought: chillThought,
          thinking: tr('ui.home.thinking'), stillWorking: tr('ui.home.stillWorking'),
        }) : null}
        thought={chillThought}
        helper={chillOnLatest ? chillHelper : null}
        listening={liveVoice ? { phase: live.phase, heard: live.heard } : null}
        cards={(errorCard || questionCard || approvals.length > 0 || chillPlans.length > 0) ? (
          <div className="chill-cards">
            {errorCard}{questionCard}{approvalCards}
            {/* A plan waits for Start: chill mode shows it like any other ask. */}
            {chillPlans.map((swarm) => (
              <SwarmCard
                key={swarm.id}
                swarm={swarm}
                onStop={chatSwarms.stop}
                onStopWorker={chatSwarms.stopWorker}
                onStartPlan={chatSwarms.startPlan}
                onDropPlan={chatSwarms.dropPlan}
              />
            ))}
          </div>
        ) : null}
        extras={(
          <>
            {chillCards.length > 0 && (
              <div className="mb-4 space-y-4">
                {chillCards.map(({ key, card }) => <InfoCard key={key} card={card} />)}
              </div>
            )}
            {chillMade.usedComputer && agentDesktop && !chatPcDevice && (
              <ComputerPreview desktop={agentDesktop.name} label={currentAgent?.name || tr('ui.chill.assistant')}
                onOpen={showComputer} className="mb-3 max-w-md" />
            )}
            {!(streaming && chillOnLatest) && (chillMade.pages.length > 0 || chillMade.files.length > 0 || chillLastFiles.length > 0) && (
              <div className="space-y-2">
                {chillMade.pages.map((page) => <ChillPageCard key={page.id} {...page} />)}
                <FileCards files={chillMade.files} />
                <FilesShelf files={chillLastFiles.filter((f) => !f.shown)} />
              </div>
            )}
            {changesCards}
          </>
        )}
        rail={chillStripItems}
        railActive={chillActive}
        turns={chillTurns}
        turnIndex={chillTurnIndex}
        onTurn={pickChillTurn}
        replying={busy && !chillOnLatest}
        onRail={openChillItem}
        suggestions={newChatSuggestions()}
        onSuggestion={(text) => { setInput(text); inputRef.current?.focus(); }}
        onNewChat={() => { closeStage(); newConversation(); }}
        chats={convosSorted.filter((c) => !c.archived).slice(0, 30).map((c) => ({ id: c.id, title: c.title }))}
        activeChatId={activeSessionId}
        onOpenChat={(id) => { closeStage(); switchConversation(id); }}
        onFullMode={switchToFull}
      />
      <SelectionReply onReply={addQuote} />
      </>
    );
  }

  return (
    <div className="flex h-full min-h-0 min-w-0 flex-1 overflow-hidden bg-bg text-fg">
      {/* Chat column */}
      <div data-chat-column className="relative flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
        {/* The theme's whole drawing, faint, behind messages and the message box */}
        <ChatHorizon className={cn((empty || picking) && 'hidden')} />
        {/* Slim header: who the chat is with and its name, the model, reconnect
            while the stream is down, and the chat's side panel. */}
        <header className="app-page-header flex min-h-14 flex-none flex-row flex-nowrap items-center gap-1.5 border-b border-line py-1.5 pl-14 pr-2 sm:gap-2 sm:py-2 sm:pl-16 sm:pr-3 md:pl-5">
          {chatProject ? (
            <ProjectBreadcrumb
              project={chatProject}
              projects={projectsList}
              chats={allChats}
              activeChatId={activeSessionId}
              chatTitle={chatHeaderTitle}
              runningIds={runningIds}
              waitingIds={waitingChatIds}
              agentName={(c) => (c.kind === 'team' ? teamById.get(c.team_id || '')?.name : agentById.get(c.agent_id || '')?.name) || '?'}
              agentAvatar={(c) => (c.kind === 'team' ? undefined : agentById.get(c.agent_id || '')?.avatar)}
              onSelectChat={(c) => {
                const full = allChats.find((x) => x.id === c.id) ?? (c as ChatSummary);
                openChat(full);
              }}
              onNewInProject={(p) => navigate(withPopout(newProjectChatHref(p), popout))}
              onOpenOverview={(p) => navigate(`/projects/${p.id}`)}
            />
          ) : (
            <div className="flex min-w-0 flex-1 flex-nowrap items-center gap-2.5 overflow-hidden">
              {currentAgent && (
                <span className="flex flex-none items-center gap-2" aria-label={tr('ui.home.chattingWithName', { name: currentAgent.name })}>
                  <AgentBadge name={currentAgent.name} avatar={currentAgent.avatar} />
                  <span className="hidden text-[14px] font-semibold sm:inline">{currentAgent.name}</span>
                </span>
              )}
              {currentAgent && <span aria-hidden className="hidden flex-none text-fg-dim sm:inline">/</span>}
              <h1 className={cn('min-w-0 truncate text-[14px]', activeSessionId ? 'text-fg-dim max-sm:font-semibold max-sm:text-fg' : 'text-fg-dim')}>
                {chatHeaderTitle}
              </h1>
            </div>
          )}
          <div className="flex flex-none items-center gap-1">
            {recordingNow && (
              <span role="status" title={tr('ui.recordings.thisChatIsBeingRecorded')}
                className="inline-flex h-7 flex-none items-center gap-1.5 rounded-full border border-danger/40 bg-danger/10 px-2 text-[12px] font-medium text-danger-ink">
                <span aria-hidden className="h-2 w-2 flex-none rounded-full bg-danger motion-safe:animate-pulse" />
                <span className="max-sm:sr-only">{tr('ui.recordings.recordingNow')}</span>
              </span>
            )}
            {isConnected ? (
              <span className="sr-only">{tr('ui.home.connectionStatusConnected')}</span>
            ) : (
              <Button
                variant="ghost"
                size="icon"
                aria-label={reconnecting ? tr('ui.home.reconnectingClickToTryNow') : tr('ui.home.reconnect')}
                title={reconnecting ? tr('ui.home.reconnectingClickToTryNow_6f7c') : tr('ui.home.reconnect')}
                onClick={reconnect}
                className="md:h-8 md:w-auto md:px-2"
              >
                <svg aria-hidden="true" className={cn(reconnecting && 'animate-spin')} width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M20 11a8 8 0 1 0 2 5.5" /><path d="M20 5v6h-6" /></svg>
                <span className="sr-only md:not-sr-only">{reconnecting ? tr('ui.home.reconnecting') : tr('ui.home.reconnect_4804')}</span>
              </Button>
            )}
            {!popout && !stageActive && (
              <>
                {/* Chill / Full, the same switch chill mode shows; a single icon on phones. */}
                <ModeSwitch chill={false} onChill={switchToChill} onFull={() => {}} className="chill hidden sm:flex" />
                <button
                  type="button"
                  onClick={switchToChill}
                  aria-label={tr('ui.chill.switchToChillMode')}
                  title={tr('ui.chill.chillModeCtrlShift')}
                  className="inline-flex h-11 sm:hidden min-w-11 flex-none items-center justify-center rounded-lg px-2.5 text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg md:h-9 md:min-w-9"
                >
                  <svg aria-hidden width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><circle cx="12" cy="12" r="9" /><path d="M8.5 14.5c1 1 2.2 1.5 3.5 1.5s2.5-.5 3.5-1.5" /><path d="M9 9.5h.01M15 9.5h.01" /></svg>
                </button>
              </>
            )}
            {stageActive && stage.isMobileViewport && stage.tabs.length > 0 && stage.mobileState === 'closed' && (
              <button
                type="button"
                onClick={() => stage.setMobileState('peek')}
                className="inline-flex min-h-11 flex-none items-center gap-1 rounded-full border border-line bg-panel-2 px-3 text-[12px] font-medium text-fg transition-colors hover:border-fg-dim"
              >
                {/* i18n-ignore */}
                <span>Stage · {stage.tabs.length} ↗</span>
              </button>
            )}
            {activeSessionId && !incognito && !picking && hasOtherGroupDevices && (
              <button
                type="button"
                disabled={busy}
                onClick={() => { refreshGroup(); setHandoffOpen(true); }}
                aria-label={tr('ui.handoff.continueOnAnotherMachine')}
                title={tr('ui.handoff.continueOnAnotherMachine')}
                className="inline-flex h-11 min-w-11 flex-none items-center justify-center gap-1.5 rounded-lg px-2.5 text-[12.5px] text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg disabled:cursor-not-allowed disabled:opacity-50 md:h-9 md:min-w-9"
              >
                <svg aria-hidden width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><rect x="2" y="4" width="12" height="9" rx="1.5" /><path d="M5 17h6" /><path d="M16 11h6m0 0-2.5-2.5M22 11l-2.5 2.5" /><rect x="14" y="15" width="8" height="5" rx="1" /></svg>
                <span className="hidden whitespace-nowrap lg:inline">{tr('ui.handoff.continueOn')}</span>
              </button>
            )}
            {!picking && isDesktop() && activeSessionId && !popout && (
              <button
                type="button"
                onClick={() => void desktop.openThreadWindow(activeSessionId, { title: activeChat?.title }).catch(() => {})}
                aria-label={tr('ui.home.openInNewWindow')}
                title={tr('ui.home.openInNewWindow')}
                className="inline-flex h-11 min-w-11 flex-none items-center justify-center rounded-lg px-2.5 text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg md:h-9 md:min-w-9"
              >
                <svg aria-hidden width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M15 3h6v6" /><path d="M10 14 21 3" /><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6" /></svg>
              </button>
            )}
            {doneChat && <ThreadDoneButton chat={doneChat} running={doneRunning} />}
            {!picking && (
              <button
                type="button"
                onClick={() => toggleTerminal()}
                aria-pressed={terminalOpen}
                aria-label={tr('ui.home.terminal')}
                title={tr('ui.home.terminalCtrlJ')}
                className={cn(
                  'inline-flex h-11 min-w-11 flex-none items-center justify-center rounded-lg px-2.5 text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg md:h-9 md:min-w-9',
                  terminalOpen && 'bg-panel-2 text-fg',
                )}
              >
                <svg aria-hidden width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M5 7l5 5-5 5" /><path d="M12 18h7" /></svg>
              </button>
            )}
            {agentId && !picking && (() => {
              const inspectorOpen = stageActive ? stageInspectorOpen : sidebarShown;
              return (
              <button
                type="button"
                onClick={() => {
                  if (stageActive) {
                    if (inspectorOpen) stage.closeTab(stageTargetKey({ kind: 'files', mode: 'inspector' }));
                    else stage.openStage({ kind: 'files', mode: 'inspector' }, { source: 'user' });
                    return;
                  }
                  if (sidebarShown) { closeArtifact(); closeChanges(); closeFile(); setComputerOpen(false); setSidebar(false); }
                  else setSidebar(true);
                }}
                aria-pressed={inspectorOpen}
                aria-label={tr('ui.home.chatSidebar')}
                title={tr('ui.home.valueTheChatSidebarCtrl', { value: inspectorOpen ? 'Close' : 'Open' })}
                className={cn(
                  'relative inline-flex h-11 min-w-11 flex-none items-center justify-center gap-2 rounded-lg px-2.5 text-[12.5px] text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg md:h-9 md:min-w-9',
                  inspectorOpen && 'bg-panel-2 text-fg',
                )}
              >
                {agentDesktop && <span aria-hidden className="h-[7px] w-[7px] flex-none animate-pulse rounded-full bg-accent" />}
                {sidebarWaiting.length > 0 && <span aria-hidden className="h-[7px] w-[7px] flex-none rounded-full bg-warn" />}
                {sidebarSummary && !inspectorOpen && <span className="hidden whitespace-nowrap xl:inline">{sidebarSummary}</span>}
                <svg aria-hidden width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><rect x="3" y="4" width="18" height="16" rx="2" /><path d="M15 4v16" /></svg>
              </button>
              );
            })()}
          </div>
        </header>

        {doneChat?.settled && !picking && <ThreadDoneBanner chat={doneChat} running={doneRunning} />}

        {activeSessionId && activeStartedBy?.session_id && !picking && (
          <div
            role="region"
            aria-label={tr('ui.home.parentChat')}
            className="flex flex-none items-center justify-between gap-2 border-b border-line bg-panel/60 px-4 py-1.5 text-[12.5px] text-fg-dim md:px-5"
          >
            <span className="min-w-0 truncate">
              {tr('ui.home.startedBy')}{' '}
              <span className="font-medium text-fg">{activeStartedBy.agent_name || tr('ui.home.anAgent')}</span>
            </span>
            <Link
              to={chatHref({ id: activeStartedBy.session_id, kind: 'agent' }, { popout })}
              onClick={(event) => {
                if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) return;
                const parentId = activeStartedBy.session_id;
                if (!parentId) return;
                const parentChat = allChatsData?.find((c) => c.id === parentId)
                  ?? allChats.find((c) => c.id === parentId);
                if (parentChat) {
                  event.preventDefault();
                  addressChatRef.current = parentId;
                  pendingLinkRef.current = null;
                  openChat(parentChat);
                  setSearchParams((prev) => {
                    const next = new URLSearchParams(prev);
                    next.set('chat', parentId);
                    return next;
                  });
                } else if (linkedChat === parentId) {
                  event.preventDefault();
                  addressChatRef.current = null;
                  linkRetriedRef.current = null;
                  setLinkRetryDone((n) => n + 1);
                }
              }}
              className="inline-flex min-h-11 flex-none items-center gap-1 rounded-md px-2 py-1 text-[12px] font-medium text-accent-ink transition-colors hover:bg-panel-2 hover:brightness-110 md:min-h-0"
            >
              <span aria-hidden="true">←</span>
              <span>{tr('ui.home.backToParentChat')}</span>
            </Link>
          </div>
        )}

        {/* Stream */}
        <div
          ref={setTranscript}
          role="log"
          aria-live="polite"
          aria-relevant="additions text"
          className={cn('relative min-h-0 flex-1 overscroll-contain overflow-y-auto', terminalOpen && terminalMax && 'md:hidden')}
        >
          {incognito && !picking && (
            <div role="note" className="mx-4 mt-3 flex items-start gap-2 rounded-lg border border-dashed border-warn/60 bg-warn/10 px-3 py-2 text-[12.5px] leading-relaxed sm:mx-6">
              <svg aria-hidden="true" className="mt-0.5 flex-none text-warn-ink" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z" /><path d="M3 3l18 18" /></svg>
              <span>
                <span className="font-medium">{tr('ui.home.incognito')}</span>{' '}{tr('ui.home.thisChatIsnTSaved')}
              </span>
            </div>
          )}
          {empty ? (
            <NewChatGreeting
              name={user?.name}
              agents={agents}
              teams={teams}
              currentAgentId={agentId}
              recent={recentTargets}
              onPick={startChatWith}
              onSuggestion={(text) => { setInput(text); inputRef.current?.focus(); }}
            >
              {composer}
            </NewChatGreeting>
          ) : (
            <div className="py-4">
              {/* A long chat opens from its end; older messages are added above as the reader scrolls up to them. */}
              {(shownFrom > 0 || paginatedChat.hasMore) && (
                <div ref={setTailTop} className="mx-auto flex w-full max-w-3xl justify-center px-4 pb-3 sm:px-6">
                  <button
                    type="button"
                    onClick={showEarlierMessages}
                    disabled={shownFrom === 0 && paginatedChat.loadingOlder}
                    className="min-h-11 rounded-full border border-line bg-panel px-3.5 text-[12.5px] text-fg-dim transition-colors hover:text-fg disabled:opacity-60 sm:min-h-0 sm:py-1.5"
                  >
                    {shownFrom === 0 && paginatedChat.loadingOlder ? tr('ui.home.loadingEarlierMessages') : tr('ui.home.showEarlierMessages')}
                  </button>
                </div>
              )}
              {(shownFrom > 0 ? messages.slice(shownFrom) : messages).map((message, offset) => { const index = shownFrom + offset; const run = runHeaders.get(index); return (
                <Fragment key={message.id}>
                {run && (
                  <RunHeader
                    run={run}
                    folded={runFolds.folded(run)}
                    onToggle={runFolds.toggle}
                    gist={run.live ? liveGist : undefined}
                    steps={run.live ? (liveSteps ?? run.latestSteps) : run.latestSteps}
                    preview={run.live && !previewDismissed ? livePreview : null}
                    onDismissPreview={() => setPreviewDismissed(true)}
                  />
                )}
                <ChatMessageRow
                  message={message}
                  isLast={index === messages.length - 1}
                  streaming={streaming && index === messages.length - 1 && message.role === 'assistant'}
                  sessionId={activeSessionId ?? undefined}
                  onEditSource={selectArtifactEditSource}
                  selectedEditSourceId={editSource?.type === 'artifact' ? editSource.artifact.id : undefined}
                  onEdit={canRework && isUserTurn(message) ? startRework : undefined}
                  onRegenerate={canRework && index === lastReplyIndex && canRegenerate ? regenerate : undefined}
                  onBranch={canRework && !message.steered && !(busy && index === messages.length - 1) ? branchFrom : undefined}
                  onPlaybook={canRework && index === lastReplyIndex && !busy && index === messages.length - 1 ? savePlaybook : undefined}
                  onNextStep={index === messages.length - 1 && index === lastReplyIndex && !busy ? acceptNextStep : undefined}
                  supersededCards={supersededCards.get(message.id)}
                  canOpenFile={canOpenChangedFile}
                  onOpenFile={openChangedFile}
                  onOpenStage={handleOpenStageLink}
                  onUiActions={dispatchUiActions}
                  activeApprovalIds={activeApprovalIds}
                  foldSteps={runFolds.folded(runOfStep.get(message.id))}
                />
                {message.role === 'assistant'
                  && !(streaming && index === messages.length - 1)
                  && (() => {
                    const badge = formatReturnedTier(servedTiers[message.id]);
                    if (!badge) return null;
                    return (
                      <div className="mx-auto -mt-1 flex w-full max-w-3xl items-center px-4 pb-1 sm:px-6">
                        <span
                          data-testid="service-tier-badge"
                          aria-label={tr('ui.home.servedTierBadge', { badge })}
                          title={tr('ui.home.servedOnItemTier', { item: servedTiers[message.id] })}
                          className="inline-flex items-center gap-1 rounded-full border border-line bg-panel-2/70 px-2 py-0.5 font-mono text-[10.5px] text-fg-dim"
                        >
                          <svg aria-hidden width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round">
                            <path d="M13 2 3 14h7l-1 8 10-12h-7l1-8z" />
                          </svg>
                          {badge}
                        </span>
                      </div>
                    );
                  })()}
                {recordingsByMessage.has(message.id) && (
                  <div className="mx-auto w-full max-w-3xl px-4 py-2 sm:px-6">
                    <RecordingCards recordings={recordingsByMessage.get(message.id)!} />
                  </div>
                )}
                </Fragment>
              ); })}

              {(waiting || (quiet && canGoQuiet)) && (
                <div role="status" className="mx-auto w-full max-w-3xl px-4 py-3 sm:px-6">
                  <div className="flex items-center gap-2.5 text-[13px] text-fg-dim">
                    <span className="think-bars"><i /><i /><i /><i /></span>
                    {waiting ? (planning || tr('ui.home.thinking')) : (planning || tr('ui.home.stillWorking'))}
                  </div>
                </div>
              )}

              {chatSwarms.swarms.filter((s, i) => s.status === 'running' || s.status === 'planned' || i === 0).reverse().map((swarm) => (
                <div key={swarm.id} className="mx-auto w-full max-w-3xl px-4 py-2 sm:px-6">
                  <SwarmCard
                    swarm={swarm}
                    onStop={chatSwarms.stop}
                    onStopWorker={chatSwarms.stopWorker}
                    onMerge={chatSwarms.merge}
                    onOpenChat={openWorkerChat}
                    onOpenBoard={(id) => navigate(`/board?board=swarm:${encodeURIComponent(id)}`)}
                    onStartPlan={chatSwarms.startPlan}
                    onDropPlan={chatSwarms.dropPlan}
                  />
                </div>
              ))}

              <WaitingMessages
                messages={waitingMsgs}
                onSendNow={() => void stop()}
                sendingNow={stopping}
                onEdit={(m) => void withdrawWaiting(m, true)}
                onRemove={(m) => void withdrawWaiting(m, false)}
                onReorder={(order) => void reorderWaiting(order)}
              />
            </div>
          )}

          {errorCard}
          {questionCard}
          {changesCards}
          {approvalCards}
        </div>

        {!empty && (
          <div className="relative flex-none px-3 pb-4 pt-2 sm:px-6">
            {!stick.atBottom && (
              <div className="pointer-events-none absolute inset-x-0 bottom-full z-10 flex justify-center pb-2">
                <button
                  type="button"
                  onClick={() => stick.follow(true)}
                  className={cn(
                    'animate-rise pointer-events-auto flex min-h-11 items-center gap-1.5 whitespace-nowrap rounded-full border px-3 py-1.5 text-[12.5px] font-medium shadow-lg transition-colors md:min-h-0',
                    question || approvals.length > 0
                      ? 'border-accent bg-accent text-accent-foreground hover:opacity-90'
                      : 'border-line bg-panel text-fg-dim hover:text-fg',
                  )}
                >
                  {(question || approvals.length > 0) && <span aria-hidden className="h-[7px] w-[7px] rounded-full bg-current motion-safe:animate-pulse" />}
                  {question || approvals.length > 0 ? tr('ui.home.jumpToNeedsYou') : tr('ui.home.jumpToLatest')}
                  <svg aria-hidden width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M12 5v14" /><path d="m19 12-7 7-7-7" /></svg>
                </button>
              </div>
            )}
            {composer}
            {doneChat?.settled && <ThreadDoneHint />}
          </div>
        )}
        {terminalOpen && !picking && (
          <Suspense fallback={null}>
            <TerminalDrawer
              key={terminalDrawerKey}
              sessionId={activeSessionId}
              draft={activeSessionId ? null : terminalDraft}
              agentId={agentId || null}
              agentName={currentAgent?.name || tr('ui.dashboard.agent')}
              onClose={() => toggleTerminal(false)}
              onAsk={askAboutOutput}
              maximized={terminalMax}
              onMaximize={setTerminalMax}
            />
          </Suspense>
        )}
      </div>

      {!stageActive && (
      <>
      {artifactOpen && (
        <aside className={cn('fixed inset-0 z-40 flex flex-col border-line bg-panel pb-safe pt-safe px-safe',
          !artifactExpanded && 'md:static md:z-auto md:w-[min(46vw,720px)] md:flex-none md:border-l md:p-0')}>
          <ArtifactViewer
            pageId={artifactOpen}
            variant="panel"
            onClose={closeRightSide}
            onBack={sidebarOpen ? closeArtifact : undefined}
            onGone={closeArtifact}
            expanded={artifactExpanded}
            onToggleExpand={() => setArtifactExpanded((v) => !v)}
          />
        </aside>
      )}
      {fileOpen && !artifactOpen && !changesOpen && !appViewOpen && (
        <aside className={cn('fixed inset-0 z-40 flex flex-col border-line bg-panel pb-safe pt-safe px-safe',
          !fileExpanded && 'md:static md:z-auto md:w-[min(46vw,720px)] md:flex-none md:border-l md:p-0')}>
          <FileViewer
            fileId={fileOpen}
            onClose={closeRightSide}
            onBack={sidebarOpen ? closeFile : undefined}
            expanded={fileExpanded}
            onToggleExpand={() => setFileExpanded((v) => !v)}
            onQuote={quoteFromFile}
          />
        </aside>
      )}
      {changesOpen && !artifactOpen && (
        <aside className={cn('fixed inset-0 z-40 flex flex-col border-line bg-panel pb-safe pt-safe px-safe',
          !changesExpanded && 'md:static md:z-auto md:w-[min(46vw,720px)] md:flex-none md:border-l md:p-0')}>
          <ChangesPanel
            key={changesOpen.seq}
            state={chatChanges}
            initialSource={changesOpen.source}
            initialPath={changesOpen.path}
            onClose={closeRightSide}
            onBack={sidebarOpen ? closeChanges : undefined}
            expanded={changesExpanded}
            onToggleExpand={() => setChangesExpanded((v) => !v)}
            onCopyBack={copyBack}
          />
        </aside>
      )}
      {appViewOpen && !artifactOpen && !changesOpen && (
        <aside className={cn('fixed inset-0 z-40 flex flex-col border-line bg-panel pb-safe pt-safe px-safe',
          !appViewExpanded && 'md:static md:z-auto md:w-[min(46vw,720px)] md:flex-none md:border-l md:p-0')}>
          <AppViewPanel
            viewId={appViewOpen}
            onClose={closeRightSide}
            onBack={sidebarOpen ? closeAppView : undefined}
            onGone={closeAppView}
            expanded={appViewExpanded}
            onToggleExpand={() => setAppViewExpanded((v) => !v)}
            onSendMessage={(text) => { void send(text); }}
          />
        </aside>
      )}
      {computerOpen && !artifactOpen && !appViewOpen && !changesOpen && !fileOpen && chatPcDevice && (
        <aside className="fixed inset-0 z-40 flex flex-col border-line bg-panel pb-safe pt-safe px-safe md:static md:p-0 md:z-auto md:w-[min(46vw,720px)] md:flex-none md:border-l">
          <PcScreenPanel device={chatPcDevice} onClose={closeRightSide} onBack={sidebarOpen ? () => setComputerOpen(false) : undefined} />
        </aside>
      )}
      {computerOpen && !artifactOpen && !appViewOpen && !changesOpen && !fileOpen && !chatPcDevice && (
        <aside className="fixed inset-0 z-40 flex flex-col border-line bg-panel pb-safe pt-safe px-safe md:static md:p-0 md:z-auto md:w-[min(46vw,720px)] md:flex-none md:border-l">
          <ComputerPanel
            agents={agents.map((a) => ({ id: String(a.id), name: a.name }))}
            focusAgentId={agentId}
            focusDesktop={chatDesktopName}
            requestedDesktop={computerFocus}
            desktopLabels={projectDesktopLabels}
            desktopAgents={projectDesktopAgents}
            takeOverRequest={takeOverRequest}
            onTakeOverStarted={() => setTakeOverRequest(null)}
            onClose={closeRightSide}
            onBack={sidebarOpen ? () => setComputerOpen(false) : undefined}
          />
        </aside>
      )}
      {sidebarOpen && !artifactOpen && !appViewOpen && !computerOpen && !changesOpen && !fileOpen && agentId && !picking && (
        <aside className="fixed inset-0 z-40 flex flex-col border-line bg-panel pb-safe pt-safe px-safe md:static md:p-0 md:z-auto md:w-[320px] md:flex-none md:border-l">
          <ChatSidebar
            onClose={() => setSidebar(false)}
            desktop={agentDesktop?.name ?? null}
            sandboxOn={sandboxOn}
            desktopHeldBy={agentDesktop?.held_by}
            desktopLabel={projectDesktop ? chatProject?.name : null}
            otherDesktops={workerDesktops}
            pc={chatPcDevice}
            onOpenComputer={(desktop) => {
              closeArtifact(); closeAppView(); closeChanges(); closeFile();
              setComputerFocus(desktop ?? null);
              setComputerOpen(true);
            }}
            waiting={sidebarWaiting}
            onApprove={(id) => void respondApproval(id, true)}
            onDeny={(id) => void respondApproval(id, false)}
            onShowWaiting={() => {
              if (!isWideScreen()) setSidebar(false);
              window.setTimeout(() => stick.follow(true), 0);
            }}
            pages={chatItems?.pages ?? []}
            newPageIds={newPageIds}
            onOpenArtifact={showArtifact}
            appViews={chatAppViews}
            onOpenAppView={showAppView}
            images={chatImages}
            files={chatItems?.files ?? []}
            madeFiles={chatFiles}
            activity={chatActivity}
            swarms={chatSwarms.swarms}
            onStopSwarm={chatSwarms.stop}
            onStopWorker={chatSwarms.stopWorker}
            onMergeWorker={chatSwarms.merge}
            onStartPlan={chatSwarms.startPlan}
            onDropPlan={chatSwarms.dropPlan}
            onOpenChat={openWorkerChat}
            busy={busy}
            folders={foldersUnavailable ? [] : deviceFolders.folders ?? shownFolders}
            onChangeFolders={deviceFolders.source ? deviceFolders.change : changeFolders}
            folderSource={deviceFolders.source}
            folderLoad={deviceFolders.source ? deviceFolders : undefined}
            folderPickerKey={folderPickerKey}
            foldersDisabled={busy || foldersUnavailable}
            sessionId={activeSessionId}
            record={activeSessionId && !incognito ? { on: recordOn, onChange: changeRecord } : undefined}
            changes={chatChanges.changes?.sources ?? []}
            onOpenChanges={openChanges}
            about={{
              agentId,
              agentName: agentById.get(agentId)?.name || 'Agent',
              avatar: agentById.get(agentId)?.avatar,
              model: agentModel(agentById.get(agentId)),
              reasoning: reasoning || 'agent default',
              messages: messages.filter((m) => (m.role === 'user' || m.role === 'assistant') && m.content.trim()).length,
              started: chatStarted,
              incognito,
            }}
          />
        </aside>
      )}
      </>
      )}
      {handoffOpen && activeSessionId && !incognito && (
        <ContinueOnDeviceDialog
          sessionId={activeSessionId}
          devices={groupDevices}
          onClose={() => setHandoffOpen(false)}
          onTransferred={(res) => {
            if (res.thread_switched) {
              const sid = activeSessionId;
              devicesApi.runsOn(sid).then((view) => {
                if (activeRef.current === sid) setSavedRunsOn({ sid, view });
              }).catch(() => {});
            }
          }}
        />
      )}
      <SelectionReply onReply={addQuote} />
    </div>
  );
}
