import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { api, errorMessage } from '@/lib/api';
import { useEventStream } from '@/hooks/useEventStream';
import { useGroupedText } from '@/hooks/useGroupedText';
import { ChatMessageRow } from '@/components/ChatMessageRow';
import { RunHeader, useRunFolds } from '@/components/RunHeader';
import type { RunPreviewState, RunStep } from '@/lib/toolSummary';
import { mergeRunPreview, parseRunSteps } from '@/lib/liveActivity';
import { hasRunHeader, headerRows, runOfStepRow, turnRuns } from '@/lib/turnRuns';
import { QuestionCard, type QuestionAnswer, type QuestionRequest } from '@/components/QuestionCard';
import { LoadingState, ErrorState } from '@/components/list-ui';
import { ChatHorizon } from '@/components/ThemeArtwork';
import { AgentBadge } from '@/components/StartChat';
import { PanelButton, PanelCard } from '@/components/cards/PanelCard';
import { MicButton, VoiceBar, VoiceNotice, useVoiceInput } from '@/components/VoiceInput';
import { insertTranscript } from '@/lib/voice';
import { composerBtn, composerIconBtn } from '@/components/composerStyles';
import { ACCEPT_ATTR, attachmentLimitsForHost, checkFiles, type Attachment } from '@/lib/chatAttachments';
import { uploadAttachmentsForChat } from '@/lib/chunkedUpload';
import type { ChatMessage, ToolArtifact } from '@/context/SessionContext';
import { parseChatEntries, toChatMessages, type BackendChatEntry } from '@/lib/transcript';
import { appendThinking, parseSavedReply, withSavedReply, withThinkingTime } from '@/lib/savedReply';
import { cn } from '@/lib/utils';
import { getSendKey, isSendKey } from '@/lib/preferences';
import { SendKeyHint } from '@/components/SendKeyHint';
import { scriptCode, useApprovalResponse, type ApprovalRequest } from '@/hooks/useApprovalResponse';
import { useApprovalSeen } from '@/hooks/useApprovalSeen';
import { setViewingChat } from '@/lib/chatPresence';
import { replyPreview, useOptionalNotifications } from '@/context/NotificationsContext';
import { useOptionalStage } from '@/context/StageContext';
import { CHATS_EDITED, chatsStale, isPopoutSearch, newChatHref, setChatNav, type ChatsEditedDetail } from '@/lib/chatNav';
import { desktop, isDesktop } from '@/lib/desktop';
import { tr } from '@/lib/i18n';
import { hydrateSessionCardStates } from '@/lib/cardStateStore';
import { onCardAction } from '@/lib/cards';
import {
  normalizeHydrationPayload,
  parsePersistedUiBlocks,
  sanitizeUiBlockId,
  type UiBlockState,
} from '@/lib/uiBlockParser';
import {
  getUiBlock,
  registerUiBlock,
  updateUiBlockRuntime,
} from '@/lib/uiBlockRegistry';
import { ChatApprovalCard } from '@/components/ChatApprovalCard';
import { AccessRequestCard } from '@/components/AccessRequestCard';
import { Tier2ApprovalCard, isAppControlApproval } from '@/components/widgets';

interface Member { id: string; name: string; handle: string; lead: boolean; provider?: string | null; model?: string | null }
interface ChatSummary { id: string; title: string; updated_at?: string | null; running: boolean }
interface RunSummary { run_id: string; history_len?: number; prompt?: string }
interface ChatsResponse { team: { id: string; name: string; leader_id?: string | null }; members: Member[]; chats: ChatSummary[] }
interface ChatDetail extends ChatSummary { messages: BackendChatEntry[]; run?: RunSummary | null }

interface RunEvent {
  type: string;
  session_id?: string;
  content?: string;
  name?: string;
  prompt?: string;
  run_id?: string;
  started_at?: string;
  tool_name?: string;
  tool_call_id?: string;
  status?: string;
  params?: string;
  result?: string;
  artifacts?: ToolArtifact[];
  [key: string]: unknown;
}

const humanizeToolName = (name: string) => name.replace(/_/g, ' ');

const EVERYONE: Member = { id: '*', name: 'Everyone', handle: 'all', lead: false };
const EMPTY_APPROVAL_IDS: ReadonlySet<string> = new Set();

let nextId = 0;
const newId = () => `gc-${Date.now()}-${nextId++}`;

const UPLOAD_NOTE = '[User uploaded files, readable with your file tools:]';

/** A message that starts a turn: the person's own words (not a file note). */
const isUserTurn = (m: ChatMessage) => m.role === 'user' && !m.steered && !!m.content.trim() && !m.content.startsWith(UPLOAD_NOTE);

function findTeamUiBlockMessageIndex(
  prev: ChatMessage[],
  blockId: string,
  activeSpeaker: string | undefined,
  incomingTurnId?: string,
): number {
  if (incomingTurnId) {
    for (let i = prev.length - 1; i >= 0; i -= 1) {
      const m = prev[i];
      if (m.role === 'user' && !m.steered) break;
      const existing = m.role === 'assistant' ? m.uiBlocks?.[blockId] : undefined;
      if (!existing) continue;
      if (existing.turnId === incomingTurnId || (!existing.turnId && !m.closed)) {
        return i;
      }
    }
  } else {
    for (let i = prev.length - 1; i >= 0; i -= 1) {
      const m = prev[i];
      if (m.role === 'user' && !m.steered) break;
      if (m.role === 'assistant' && m.closed) break;
      if (m.role === 'assistant' && m.uiBlocks && Object.prototype.hasOwnProperty.call(m.uiBlocks, blockId)) {
        return i;
      }
    }
  }
  const last = prev[prev.length - 1];
  if (last && last.role === 'assistant' && !last.closed) {
    return prev.length - 1;
  }
  if (!incomingTurnId) {
    for (let i = prev.length - 1; i >= 0; i -= 1) {
      const m = prev[i];
      if (m.role === 'user' && !m.steered) break;
      if (
        m.role === 'assistant'
        && m.uiBlocks
        && Object.prototype.hasOwnProperty.call(m.uiBlocks, blockId)
        && (!activeSpeaker || !m.speaker || m.speaker === activeSpeaker)
      ) {
        return i;
      }
    }
  }
  return -1;
}

function findTeamUiBlockTurnId(
  prev: ChatMessage[],
  blockId: string,
  activeSpeaker: string | undefined,
): string | undefined {
  for (let i = prev.length - 1; i >= 0; i -= 1) {
    const m = prev[i];
    if (m.role === 'user' && !m.steered) break;
    if (m.role !== 'assistant') continue;
    if (activeSpeaker && m.speaker && m.speaker !== activeSpeaker) continue;
    const turnId = m.uiBlocks?.[blockId]?.turnId;
    if (turnId) return turnId;
  }
  return undefined;
}

function upsertTeamMessageUiBlock(
  prev: ChatMessage[],
  blockId: string,
  activeSpeaker: string | undefined,
  incomingTurnId: string | undefined,
  buildBlock: (existing: UiBlockState | undefined) => UiBlockState | null,
): ChatMessage[] {
  const idx = findTeamUiBlockMessageIndex(prev, blockId, activeSpeaker, incomingTurnId);
  if (idx >= 0) {
    const target = prev[idx];
    const existing = target.uiBlocks?.[blockId];
    const nextBlock = buildBlock(existing);
    if (!nextBlock) return prev;
    const copy = [...prev];
    copy[idx] = {
      ...target,
      uiBlocks: {
        ...(target.uiBlocks ?? {}),
        [blockId]: nextBlock,
      },
    };
    return copy;
  }
  const nextBlock = buildBlock(undefined);
  if (!nextBlock) return prev;
  return [
    ...prev,
    {
      id: newId(),
      role: 'assistant',
      content: '',
      timestamp: new Date().toISOString(),
      ...(activeSpeaker ? { speaker: activeSpeaker } : {}),
      uiBlocks: { [blockId]: nextBlock },
    },
  ];
}

function toMessages(entries: BackendChatEntry[]): ChatMessage[] {
  // The note that tells agents where attached files are is shown to the
  // person as file names on the message it came with, as it was when sent.
  const shown: BackendChatEntry[] = [];
  for (const entry of entries) {
    const content = typeof entry.content === 'string' ? entry.content : '';
    if (String(entry.role).toLowerCase() !== 'user' || !content.startsWith(UPLOAD_NOTE)) { shown.push(entry); continue; }
    const given = (entry as { attachment_names?: unknown }).attachment_names;
    const names = Array.isArray(given) && given.length
      ? given.map(String)
      : content.slice(UPLOAD_NOTE.length).split('\n').map((line) => line.trim().split('/').pop() || '').filter(Boolean);
    const label = `📎 ${names.join(', ')}`;
    let at = shown.length - 1;
    while (at >= 0 && String(shown[at].role).toLowerCase() === 'user' && shown[at].type === 'image') at -= 1;
    const before = at >= 0 ? shown[at] : undefined;
    if (before && String(before.role).toLowerCase() === 'user' && (before.type ?? 'text') === 'text' && typeof before.content === 'string') {
      shown[at] = { ...before, content: `${before.content}${before.content ? '\n' : ''}${label}` };
    } else {
      shown.push({ ...entry, content: label });
    }
  }
  return toChatMessages(parseChatEntries(shown), { speakers: true });
}

/** The @word being typed right before the cursor, if any. */
function mentionQuery(text: string, cursor: number): { start: number; query: string } | null {
  const before = text.slice(0, cursor);
  const match = /(^|\s)@([\w-]*)$/.exec(before);
  if (!match) return null;
  return { start: before.length - match[2].length - 1, query: match[2].toLowerCase() };
}

/**
 * A chat with a whole team. It lives on the main chat screen
 * (/home?team=<id>&chat=<id>) and looks like a chat with one agent: the same
 * header, message list and message box, with @mentions picking who answers.
 */
export default function TeamChat({ teamId: teamProp }: { teamId?: string } = {}) {
  const routed = useParams().teamId;
  const teamId = teamProp ?? routed ?? '';
  const navigate = useNavigate();
  const [params, setSearch] = useSearchParams();
  const chatId = params.get('chat');
  const popout = isPopoutSearch(params);
  // Only the chat changes here; which team is open stays in the address.
  const setParams = useCallback((next: { chat?: string }, opts?: { replace?: boolean }) => {
    setSearch((prev) => {
      const copy = new URLSearchParams(prev);
      if (next.chat) copy.set('chat', next.chat);
      else copy.delete('chat');
      return copy;
    }, opts);
  }, [setSearch]);

  const [info, setInfo] = useState<ChatsResponse | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [loadingChat, setLoadingChat] = useState<boolean>(() => Boolean(chatId));
  /** The reply's text since its last tool call, as it streams (see notifyReply). */
  const replyTextRef = useRef('');
  const [input, setInput] = useState('');
  const [running, setRunning] = useState(false);
  const [speaker, setSpeaker] = useState<string | null>(null);
  const [status, setStatus] = useState<string | null>(null);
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
  const [sendError, setSendError] = useState<string | null>(null);
  const [approvals, setApprovals] = useState<ApprovalRequest[]>([]);
  const activeApprovalIds = useMemo<ReadonlySet<string>>(
    () => (approvals.length === 0 ? EMPTY_APPROVAL_IDS : new Set(approvals.map((a) => a.request_id))),
    [approvals],
  );
  const respondApproval = useApprovalResponse(setApprovals);
  useApprovalSeen(approvals);
  const [question, setQuestion] = useState<QuestionRequest | null>(null);
  useEffect(() => {
    setViewingChat(chatId);
    setChatNav({ activeChatId: chatId });
    return () => {
      setViewingChat(null);
      setChatNav({ activeChatId: null });
    };
  }, [chatId]);
  const [follow, setFollow] = useState<{ sid: string; runId: string } | null>(null);
  const [mention, setMention] = useState<{ start: number; query: string } | null>(null);
  const [mentionIndex, setMentionIndex] = useState(0);

  const baseRef = useRef<ChatMessage[]>([]);
  const speakerRef = useRef<string | null>(null);
  const chatIdRef = useRef(chatId);
  chatIdRef.current = chatId;
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  // Files waiting to go with the next message (pictures are shown to the agents, documents can be read by them).
  const [attachments, setAttachments] = useState<Attachment[]>([]);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [dragOver, setDragOver] = useState(false);
  const attachmentsRef = useRef(attachments);
  attachmentsRef.current = attachments;
  const addFiles = useCallback((list: FileList | File[]) => {
    const incoming = Array.from(list);
    if (!incoming.length) return;
    const { added, error } = checkFiles(incoming, attachmentsRef.current, attachmentLimitsForHost());
    setUploadError(error);
    if (added.length) setAttachments((prev) => [...prev, ...added]);
  }, []);
  const dropPreview = (a: Attachment) => { if (a.previewUrl && typeof URL.revokeObjectURL === 'function') URL.revokeObjectURL(a.previewUrl); };
  const removeAttachment = (id: string) => {
    setUploadError(null);
    setAttachments((prev) => prev.filter((a) => { if (a.id === id) dropPreview(a); return a.id !== id; }));
  };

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
  // The message box grows with what is typed.
  useEffect(() => {
    const el = inputRef.current;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = `${Math.min(el.scrollHeight, 160)}px`;
  }, [input]);

  const loadInfo = useCallback(async () => {
    try {
      const res = await api.get<ChatsResponse>(`/teams/${teamId}/chats`);
      setInfo(res.data);
      setLoadError(null);
    } catch (err) {
      setLoadError(errorMessage(err, tr('ui.teamChat.couldNotLoadThisTeam')));
    }
  }, [teamId]);

  useEffect(() => { void loadInfo(); }, [loadInfo]);
  // A turn ended or a chat was made or deleted here: the app sidebar re-reads.
  const refresh = useCallback(() => {
    void loadInfo();
    chatsStale();
  }, [loadInfo]);

  // Streamed words reach the page in small groups, a few times a second.
  const words = useGroupedText((text) => {
    setMessages((prev) => {
      const last = prev[prev.length - 1];
      if (last?.role === 'assistant' && !last.closed) {
        return [
          ...prev.slice(0, -1),
          {
            ...last,
            content: last.content + text,
            ...(text && last.thinkingStream === 'live' ? { thinkingStream: 'done' as const } : {}),
          },
        ];
      }
      return [...prev, { id: newId(), role: 'assistant', content: text, speaker: speakerRef.current || undefined }];
    });
  });

  const { add: addWords, flush: flushWords, clear: clearWords } = words;

  const loadChat = useCallback(async (id: string | null, opts: { keepStatus?: boolean } = {}) => {
    // Words still waiting belong to the chat being left or reloaded: the
    // reload brings back what was saved, and another chat must not get them.
    clearWords();
    resetLiveActivity();
    setApprovals([]);
    setQuestion(null);
    // A refresh after a turn keeps its last notice (e.g. "Paused after 6 replies").
    if (!opts.keepStatus) setStatus(null);
    setSendError(null);
    if (!id) {
      setLoadingChat(false);
      setMessages([]);
      setRunning(false);
      setFollow(null);
      return;
    }
    setLoadingChat(true);
    void hydrateSessionCardStates(id);
    try {
      const res = await api.get<ChatDetail>(`/teams/${teamId}/chats/${id}`);
      if (chatIdRef.current !== id) return;
      const saved = res.data.messages || [];
      if (res.data.run) {
        // The team is still answering: show the history before this run,
        // then replay the run on top of it.
        baseRef.current = toMessages(saved.slice(0, res.data.run.history_len ?? saved.length));
        setMessages(baseRef.current);
        setRunning(true);
        setFollow({ sid: id, runId: res.data.run.run_id });
      } else {
        setMessages(toMessages(saved));
        setRunning(false);
        setFollow(null);
      }
    } catch (err) {
      setSendError(errorMessage(err, tr('ui.teamChat.couldNotOpenThisChat')));
    } finally {
      if (chatIdRef.current === id) setLoadingChat(false);
    }
  }, [teamId, clearWords, resetLiveActivity]);

  useEffect(() => { void loadChat(chatId); }, [chatId, loadChat]);

  useEffect(() => {
    scrollRef.current?.scrollTo({ top: scrollRef.current.scrollHeight });
  }, [messages, approvals, question]);

  const finish = useCallback(() => {
    setRunning(false);
    setSpeaker(null);
    speakerRef.current = null;
    setFollow(null);
    resetLiveActivity();
    setApprovals([]);
    setQuestion(null);
    refresh();
    // The reload below shows the saved reply; nothing streamed may land after it.
    clearWords();
    if (chatIdRef.current) void loadChat(chatIdRef.current, { keepStatus: true });
  }, [loadChat, refresh, clearWords, resetLiveActivity]);

  // A reply that finishes while you're in another window raises a system
  // notification (and, the first time, the offer to turn them on), as in a
  // chat with one agent (Home).
  const notifications = useOptionalNotifications();
  const messagesRef = useRef(messages);
  messagesRef.current = messages;
  const notifyReplyRef = useRef<() => void>(() => undefined);
  notifyReplyRef.current = () => {
    if (!notifications || typeof document === 'undefined') return;
    if (!document.hidden && document.hasFocus()) return;
    const sid = follow?.sid ?? chatIdRef.current;
    const name = speakerRef.current || info?.team.name || tr('ui.home.theAgent');
    const all = messagesRef.current;
    const last = all[all.length - 1];
    const shown = last?.role === 'assistant' && typeof last.content === 'string' ? last.content : '';
    const text = replyTextRef.current.trim() ? replyTextRef.current : shown;
    const body = replyPreview(text);
    const team = `/home?team=${encodeURIComponent(teamId)}`;
    notifications.push({
      event: 'chat_reply',
      title: tr('ui.home.nameReplied', { name }),
      body: body || tr('ui.home.openChatToReadReply'),
      href: sid ? `${team}&chat=${encodeURIComponent(sid)}` : team,
      // The same tag as the server's push for this reply: the browser shows one.
      ...(sid ? { tag: `reply-${sid}`, renotify: true } : {}),
    });
  };

  const onEvent = useCallback((event: RunEvent) => {
    // Anything else comes after the words that arrived before it.
    if (event.type !== 'generate') flushWords();
    switch (event.type) {
      case 'run_attached': {
        const base = [...baseRef.current];
        const prompt = (event.prompt || '').trim();
        if (prompt) base.push({ id: `run-${event.run_id}`, role: 'user', content: prompt, timestamp: event.started_at });
        setMessages(base);
        resetLiveActivity();
        setRunning(true);
        break;
      }
      case 'group_speaker': {
        const name = event.name || 'Agent';
        speakerRef.current = name;
        setSpeaker(name);
        setStatus(null);
        resetLiveActivity();
        setMessages((prev) => [...prev, { id: newId(), role: 'assistant', content: '', speaker: name }]);
        break;
      }
      case 'thinking_time': {
        const ms = (event as { ms?: unknown }).ms;
        if (typeof ms === 'number') setMessages((prev) => withThinkingTime(prev, ms));
        break;
      }
      case 'reply_saved': {
        const saved = parseSavedReply(event as { words?: unknown; thinking?: unknown; ms?: unknown; plain?: unknown });
        const parsedUiBlocks = parsePersistedUiBlocks((event as { ui_blocks?: unknown }).ui_blocks);
        const sessionId =
          (typeof event.session_id === 'string' && event.session_id.trim())
          || chatIdRef.current
          || undefined;
        if (parsedUiBlocks) {
          for (const block of Object.values(parsedUiBlocks)) {
            const reg = getUiBlock(sessionId, block.blockId, block.turnId);
            registerUiBlock({
              blockId: block.blockId,
              sessionId,
              scope: block.turnId,
              title: block.title ?? reg?.title,
              source: block.source,
              rev: Math.max(block.rev, reg?.rev ?? 0) || 1,
              complete: true,
              fallbackMarkdown: block.fallbackMarkdown ?? reg?.fallbackMarkdown,
              fallbackReason: block.fallbackReason ?? '',
              hydrations:
                Object.keys(block.hydrations).length > 0
                  ? { ...(reg?.hydrations ?? {}), ...block.hydrations }
                  : reg?.hydrations ?? {},
            });
          }
        }
        if (saved) {
          const activeSpeaker = speakerRef.current || undefined;
          setMessages((prev) => {
            const next = withSavedReply(prev, saved, activeSpeaker);
            if (!parsedUiBlocks) return next;
            let idx = next.length - 1;
            const copy = [...next];
            if (idx < 0 || copy[idx].role !== 'assistant') {
              copy.push({
                id: newId(),
                role: 'assistant',
                content: saved.words,
                plain: saved.thinking ? true : (saved.plain ?? true),
                closed: true,
                timestamp: new Date().toISOString(),
                ...(activeSpeaker ? { speaker: activeSpeaker } : {}),
                ...(saved.thinking ? { thinking: saved.thinking } : {}),
                ...(saved.ms ? { thinkingMs: saved.ms } : {}),
              });
              idx = copy.length - 1;
            }
            const target = copy[idx];
            const merged: Record<string, UiBlockState> = { ...(target.uiBlocks ?? {}) };
            for (const [blockId, incoming] of Object.entries(parsedUiBlocks)) {
              const existing = merged[blockId];
              merged[blockId] = {
                blockId,
                ...(incoming.title !== undefined
                  ? { title: incoming.title }
                  : existing?.title !== undefined
                    ? { title: existing.title }
                    : {}),
                source: incoming.source,
                rev: Math.max(incoming.rev, existing?.rev ?? 0) || 1,
                complete: true,
                ...(incoming.fallbackMarkdown !== undefined
                  ? { fallbackMarkdown: incoming.fallbackMarkdown }
                  : existing?.fallbackMarkdown !== undefined
                    ? { fallbackMarkdown: existing.fallbackMarkdown }
                    : {}),
                ...(incoming.fallbackReason !== undefined ? { fallbackReason: incoming.fallbackReason } : {}),
                hydrations: {
                  ...(existing?.hydrations ?? {}),
                  ...incoming.hydrations,
                },
                ...((incoming.turnId ?? existing?.turnId) ? { turnId: incoming.turnId ?? existing?.turnId } : {}),
              };
            }
            copy[idx] = { ...target, uiBlocks: merged };
            return copy;
          });
        }
        break;
      }
      case 'ui_block_patch': {
        const blockId = sanitizeUiBlockId(event.block_id);
        if (!blockId) break;
        const activeSpeaker = speakerRef.current || undefined;
        const sessionId =
          (typeof event.session_id === 'string' && event.session_id.trim())
          || chatIdRef.current
          || undefined;
        const source = typeof event.source === 'string' ? event.source : '';
        const complete = Boolean(event.complete);
        const title = typeof event.title === 'string' && event.title.trim() ? event.title.trim() : undefined;
        const fallbackMarkdown = typeof event.markdown_fallback === 'string' ? event.markdown_fallback : undefined;
        const incomingRev =
          typeof event.rev === 'number' && Number.isFinite(event.rev) ? Math.trunc(event.rev) : undefined;
        const explicitTurnId = sanitizeUiBlockId(event.turn_id) ?? undefined;
        const turnId = explicitTurnId ?? findTeamUiBlockTurnId(messagesRef.current, blockId, activeSpeaker);

        setMessages((prev) =>
          upsertTeamMessageUiBlock(prev, blockId, activeSpeaker, explicitTurnId, (existing) => {
            if (existing && incomingRev !== undefined && existing.rev > 0 && incomingRev < existing.rev) {
              return null;
            }
            const blockTurnId = turnId ?? existing?.turnId;
            const nextRev =
              incomingRev !== undefined && incomingRev > 0
                ? incomingRev
                : (existing?.rev ?? 0) + 1;
            return {
              blockId,
              ...(title !== undefined
                ? { title }
                : existing?.title !== undefined
                  ? { title: existing.title }
                  : {}),
              source,
              rev: nextRev,
              complete,
              ...(fallbackMarkdown !== undefined
                ? { fallbackMarkdown }
                : existing?.fallbackMarkdown !== undefined
                  ? { fallbackMarkdown: existing.fallbackMarkdown }
                  : {}),
              hydrations: existing?.hydrations ?? {},
              ...(blockTurnId ? { turnId: blockTurnId } : {}),
            };
          }),
        );

        const reg = getUiBlock(sessionId, blockId, turnId);
        if (!(reg && incomingRev !== undefined && reg.rev > 0 && incomingRev < reg.rev)) {
          registerUiBlock({
            blockId,
            sessionId,
            scope: turnId,
            title: title ?? reg?.title,
            source,
            rev: incomingRev !== undefined && incomingRev > 0 ? incomingRev : (reg?.rev ?? 0) + 1,
            complete,
            fallbackMarkdown: fallbackMarkdown ?? reg?.fallbackMarkdown,
            fallbackReason: '',
            hydrations: reg?.hydrations ?? {},
          });
        }
        break;
      }
      case 'ui_hydrate': {
        const blockId = sanitizeUiBlockId(event.block_id);
        if (!blockId) break;
        const payload = normalizeHydrationPayload(event);
        if (!payload) break;
        const activeSpeaker = speakerRef.current || undefined;
        const sessionId =
          (typeof event.session_id === 'string' && event.session_id.trim())
          || chatIdRef.current
          || undefined;
        const explicitTurnId = sanitizeUiBlockId(event.turn_id) ?? undefined;
        const turnId = explicitTurnId ?? findTeamUiBlockTurnId(messagesRef.current, blockId, activeSpeaker);

        setMessages((prev) =>
          upsertTeamMessageUiBlock(prev, blockId, activeSpeaker, explicitTurnId, (existing) => ({
            blockId,
            ...(existing?.title !== undefined ? { title: existing.title } : {}),
            ...((turnId ?? existing?.turnId) ? { turnId: turnId ?? existing?.turnId } : {}),
            source: existing?.source ?? '',
            rev: existing?.rev ?? 0,
            complete: existing?.complete ?? false,
            ...(existing?.fallbackMarkdown !== undefined
              ? { fallbackMarkdown: existing.fallbackMarkdown }
              : {}),
            ...(existing?.fallbackReason !== undefined
              ? { fallbackReason: existing.fallbackReason }
              : {}),
            hydrations: {
              ...(existing?.hydrations ?? {}),
              [payload.nodeId]: payload,
            },
          })),
        );

        const reg = getUiBlock(sessionId, blockId, turnId);
        updateUiBlockRuntime(
          sessionId,
          blockId,
          {
            hydrations: {
              ...(reg?.hydrations ?? {}),
              [payload.nodeId]: payload,
            },
          },
          turnId,
        );
        break;
      }
      case 'ui_block_fallback': {
        const blockId = sanitizeUiBlockId(event.block_id);
        if (!blockId) break;
        const activeSpeaker = speakerRef.current || undefined;
        const sessionId =
          (typeof event.session_id === 'string' && event.session_id.trim())
          || chatIdRef.current
          || undefined;
        const fallbackReason =
          typeof event.reason === 'string' && event.reason.trim()
            ? event.reason.trim()
            : 'Interactive view unavailable.';
        const fallbackMarkdown = typeof event.markdown_fallback === 'string' ? event.markdown_fallback : undefined;
        const title = typeof event.title === 'string' && event.title.trim() ? event.title.trim() : undefined;
        const explicitTurnId = sanitizeUiBlockId(event.turn_id) ?? undefined;
        const turnId = explicitTurnId ?? findTeamUiBlockTurnId(messagesRef.current, blockId, activeSpeaker);

        setMessages((prev) =>
          upsertTeamMessageUiBlock(prev, blockId, activeSpeaker, explicitTurnId, (existing) => ({
            blockId,
            ...(title !== undefined
              ? { title }
              : existing?.title !== undefined
                ? { title: existing.title }
                : {}),
            ...((turnId ?? existing?.turnId) ? { turnId: turnId ?? existing?.turnId } : {}),
            source: '',
            rev: Math.max(existing?.rev ?? 0, 1),
            complete: true,
            ...(fallbackMarkdown !== undefined
              ? { fallbackMarkdown }
              : existing?.fallbackMarkdown !== undefined
                ? { fallbackMarkdown: existing.fallbackMarkdown }
                : {}),
            fallbackReason,
            hydrations: existing?.hydrations ?? {},
          })),
        );

        const reg = getUiBlock(sessionId, blockId, turnId);
        registerUiBlock({
          blockId,
          sessionId,
          scope: turnId,
          title: title ?? reg?.title,
          source: '',
          rev: Math.max(reg?.rev ?? 0, 1),
          complete: true,
          fallbackMarkdown: fallbackMarkdown ?? reg?.fallbackMarkdown,
          fallbackReason,
          hydrations: reg?.hydrations ?? {},
        });
        break;
      }
      case 'generate':
        if (event.content) {
          replyTextRef.current += event.content;
          addWords(event.content);
        }
        break;
      case 'thinking':
        if (event.content) {
          setMessages((prev) => appendThinking(prev, event.content!, speakerRef.current || undefined));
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
      case 'tool':
        replyTextRef.current = '';
        if (!event.tool_name) break;
        setMessages((prev) => {
          if (event.status === 'started') {
            const last = prev[prev.length - 1];
            const chip = { id: event.tool_call_id, name: event.tool_name!, status: 'running' as const, params: event.params };
            if (last?.role === 'tool') return [...prev.slice(0, -1), { ...last, tools: [...(last.tools || []), chip] }];
            return [...prev, { id: newId(), role: 'tool', content: '', tools: [chip], speaker: speakerRef.current || undefined }];
          }
          const done = event.status === 'error' ? 'error' as const : 'done' as const;
          for (let i = prev.length - 1; i >= 0; i -= 1) {
            const row = prev[i];
            if (row.role !== 'tool' || !row.tools) continue;
            const index = row.tools.findIndex((t) => (event.tool_call_id ? t.id === event.tool_call_id : t.name === event.tool_name) && t.status === 'running');
            if (index < 0) continue;
            const tools = row.tools.map((t, j) => (j === index ? { ...t, status: done, result: event.result, artifacts: event.artifacts } : t));
            return [...prev.slice(0, i), { ...row, tools }, ...prev.slice(i + 1)];
          }
          return prev;
        });
        break;
      case 'attachments_ingested': {
        const pictures = (event.artifacts || [])
          .filter((artifact) => artifact && typeof artifact.id === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(artifact.id)
            && typeof artifact.mime_type === 'string' && artifact.mime_type.startsWith('image/'))
          .map((artifact) => ({ ...artifact, origin: 'uploaded' as const }));
        if (!pictures.length) break;
        setMessages((prev) => {
          for (let i = prev.length - 1; i >= 0; i -= 1) {
            if (prev[i].role !== 'user') continue;
            const have = new Set((prev[i].artifacts || []).map((x) => x.id));
            const fresh = pictures.filter((x) => !have.has(x.id));
            if (!fresh.length) return prev;
            return [...prev.slice(0, i), { ...prev[i], artifacts: [...(prev[i].artifacts || []), ...fresh] }, ...prev.slice(i + 1)];
          }
          return prev;
        });
        break;
      }
      case 'status':
        if (event.content) setStatus(event.content);
        break;
      case 'approval_request': {
        const req = event as unknown as ApprovalRequest;
        if (req.request_id) setApprovals((prev) => (prev.some((a) => a.request_id === req.request_id) ? prev : [...prev, req]));
        break;
      }
      case 'approval_resolved': {
        const rid = (event as { request_id?: string }).request_id;
        if (rid) setApprovals((prev) => prev.filter((a) => a.request_id !== rid));
        break;
      }
      case 'question_request': {
        const req = event as unknown as QuestionRequest;
        if (req.request_id && req.prompt && Array.isArray(req.options)) setQuestion(req);
        break;
      }
      case 'question_resolved': {
        const rid = (event as { request_id?: string }).request_id;
        if (rid) setQuestion((pending) => (pending?.request_id === rid ? null : pending));
        break;
      }
      case 'error':
        if (event.content) setMessages((prev) => [...prev, { id: newId(), role: 'assistant', content: `Error: ${event.content}`, speaker: speakerRef.current || undefined }]);
        finish();
        break;
      case 'turn_complete':
        // Before finish(), which forgets who was speaking.
        notifyReplyRef.current();
        replyTextRef.current = '';
        finish();
        break;
      case 'turn_stopped':
        replyTextRef.current = '';
        finish();
        break;
      default:
        break;
    }
  }, [finish, addWords, flushWords, resetLiveActivity]);

  useEventStream<RunEvent>({
    path: follow ? `/agents/runs/${encodeURIComponent(follow.sid)}/events?run=${encodeURIComponent(follow.runId)}` : null,
    enabled: !!follow,
    maxRetries: 3,
    onEvent: ({ data }) => onEvent(data),
    onError: useCallback(() => finish(), [finish]),
  });

  const send = useCallback(async () => {
    const text = input.trim();
    const files = attachments;
    if ((!text && files.length === 0) || running) return;
    // A new turn starts clean: nothing left over from the last one is added to it.
    clearWords();
    setSendError(null);
    setUploadError(null);
    setStatus(null);
    resetLiveActivity();
    setRunning(true);
    baseRef.current = messages;
    // Keep a record of what was attached in the message on screen.
    const shown = files.length ? `${text}${text ? '\n' : ''}📎 ${files.map((a) => a.name).join(', ')}` : text;
    setMessages([...messages, { id: newId(), role: 'user', content: shown, timestamp: new Date().toISOString() }]);
    setInput('');
    setAttachments([]);
    setMention(null);
    try {
      const payload = { message: text, ...(chatId ? { session_id: chatId } : {}) };
      let res;
      if (files.length) {
        const uploaded = await uploadAttachmentsForChat(files.map((a) => a.file));
        if (uploaded.mode === 'chunked') {
          res = await api.post<{ session_id: string; run_id: string }>(`/teams/${teamId}/chats`, {
            ...payload,
            upload_ids: uploaded.uploadIds,
          });
        } else {
          const form = new FormData();
          form.append('payload', new Blob([JSON.stringify(payload)], { type: 'application/json' }));
          for (const a of files) form.append('files', a.file, a.name);
          res = await api.post<{ session_id: string; run_id: string }>(`/teams/${teamId}/chats`, form);
        }
        files.forEach(dropPreview);
      } else {
        res = await api.post<{ session_id: string; run_id: string }>(`/teams/${teamId}/chats`, payload);
      }
      const sid = res.data.session_id;
      if (sid !== chatId) {
        chatIdRef.current = sid;
        setParams({ chat: sid }, { replace: !chatId });
      }
      setFollow({ sid, runId: res.data.run_id });
      refresh();
    } catch (err) {
      setRunning(false);
      setMessages(baseRef.current);
      setInput(text);
      setAttachments(files);
      setSendError(errorMessage(err, tr('ui.teamChat.couldNotSendTheMessage')));
    }
  }, [attachments, chatId, input, refresh, messages, running, setParams, teamId, clearWords, resetLiveActivity]);

  const stop = useCallback(async () => {
    if (!chatId) return;
    try {
      await api.post(`/teams/${teamId}/chats/${chatId}/stop`);
    } catch (err) {
      setSendError(errorMessage(err, tr('ui.teamChat.couldNotStopTheTeam')));
    }
  }, [chatId, teamId]);

  const sendUiAction = useCallback(async (actionText: string): Promise<boolean> => {
    const text = actionText.trim();
    if (!text || running) return false;
    clearWords();
    setSendError(null);
    setUploadError(null);
    setStatus(null);
    resetLiveActivity();
    setRunning(true);
    const prevMessages = messagesRef.current;
    baseRef.current = prevMessages;
    setMessages([...prevMessages, { id: newId(), role: 'user', content: text, timestamp: new Date().toISOString() }]);
    try {
      const activeChatId = chatIdRef.current;
      const payload = { message: text, ...(activeChatId ? { session_id: activeChatId } : {}) };
      const res = await api.post<{ session_id: string; run_id: string }>(`/teams/${teamId}/chats`, payload);
      const sid = res.data.session_id;
      if (sid !== activeChatId) {
        chatIdRef.current = sid;
        setParams({ chat: sid }, { replace: !activeChatId });
      }
      setFollow({ sid, runId: res.data.run_id });
      refresh();
      return true;
    } catch (err) {
      setRunning(false);
      setMessages(baseRef.current);
      setSendError(errorMessage(err, tr('ui.teamChat.couldNotSendTheMessage')));
      return false;
    }
  }, [clearWords, refresh, resetLiveActivity, running, setParams, teamId]);

  // Route Stage-expanded widget and card actions back into this team chat.
  useEffect(() => onCardAction((text) => sendUiAction(text)), [sendUiAction]);

  // Register the active team chat session with Stage so refreshed/copied Stage
  // URLs without an explicit sessionId resolve widgets and cards from this chat.
  const stage = useOptionalStage();
  const stageRegisterChatSlots = stage?.registerChatSlots ?? null;
  const sendUiActionRef = useRef(sendUiAction);
  sendUiActionRef.current = sendUiAction;
  useEffect(() => {
    if (!stageRegisterChatSlots) return;
    if (popout) {
      stageRegisterChatSlots(null);
      return;
    }
    return stageRegisterChatSlots({
      sessionId: chatId,
      loadingHistory: loadingChat,
      onSendMessage: (text) => { void sendUiActionRef.current(text); },
    });
  }, [chatId, loadingChat, popout, stageRegisterChatSlots]);

  // The app sidebar renamed, pinned, archived or deleted a chat: re-read, and
  // leave this chat if it was the one deleted.
  useEffect(() => {
    const onEdited = (event: Event) => {
      const deleted = (event as CustomEvent<ChatsEditedDetail>).detail?.deletedId;
      if (deleted && deleted === chatIdRef.current) setParams({});
      void loadInfo();
    };
    window.addEventListener(CHATS_EDITED, onEdited);
    return () => window.removeEventListener(CHATS_EDITED, onEdited);
  }, [loadInfo, setParams]);

  const questionAction = useCallback(async (
    current: QuestionRequest,
    action: 'answer' | 'cancel' | 'stop_timer',
    answer?: QuestionAnswer,
  ) => {
    const isAutoSubmit = action === 'answer'
      && Boolean(answer && 'auto_submitted' in answer && answer.auto_submitted === true);
    try {
      await api.post('/agents/question', { request_id: current.request_id, action, ...answer });
      if (action === 'stop_timer') {
        setQuestion((q) => (q?.request_id === current.request_id ? { ...q, auto_submit_seconds: null, auto_submit_at: null } : q));
      } else {
        setQuestion((q) => (q?.request_id === current.request_id ? null : q));
      }
    } catch (error) {
      const status = (error as { response?: { status?: number } })?.response?.status;
      if (action === 'stop_timer' && (status === 404 || status === 409)) {
        setQuestion((q) => (q?.request_id === current.request_id ? { ...q, auto_submit_seconds: null, auto_submit_at: null } : q));
        return;
      }
      if (isAutoSubmit && status === 409) {
        return;
      }
      if (isAutoSubmit && status === 404) {
        setQuestion((q) => (q?.request_id === current.request_id ? null : q));
        return;
      }
      throw error;
    }
  }, []);

  const members = useMemo(() => info?.members ?? [], [info]);
  // Turns the agents worked through with tools: a run header above each,
  // folding its tool steps and thinking once it is done (as in Home).
  const runs = useMemo(() => turnRuns(messages, isUserTurn, running), [messages, running]);
  const runHeaders = useMemo(() => headerRows(runs), [runs]);
  const runOfStep = useMemo(() => runOfStepRow(runs), [runs]);
  const runFolds = useRunFolds();
  const options = useMemo(() => {
    if (!mention) return [];
    const all = members.length > 1 ? [...members, EVERYONE] : members;
    return all.filter((m) => m.handle.toLowerCase().startsWith(mention.query) || m.name.toLowerCase().startsWith(mention.query));
  }, [members, mention]);
  const menuOpen = options.length > 0;

  const updateMention = (value: string, cursor: number) => {
    setMention(mentionQuery(value, cursor));
    setMentionIndex(0);
  };

  const pickMention = (member: Member) => {
    if (!mention) return;
    const cursor = inputRef.current?.selectionStart ?? input.length;
    const next = `${input.slice(0, mention.start)}@${member.handle} ${input.slice(cursor)}`;
    setInput(next);
    setMention(null);
    const caret = mention.start + member.handle.length + 2;
    requestAnimationFrame(() => {
      inputRef.current?.focus();
      inputRef.current?.setSelectionRange(caret, caret);
    });
  };

  if (loadError && !info) {
    return <div className="flex h-full min-w-0 flex-1 flex-col bg-bg"><ErrorState message={loadError} onRetry={loadInfo} /></div>;
  }
  if (!info) return <div className="flex h-full min-w-0 flex-1 flex-col bg-bg"><LoadingState label={tr('ui.teamChat.loadingTeamChat')} /></div>;

  const lead = members.find((m) => m.lead);
  const empty = messages.length === 0 && !chatId;
  const activeChat = info.chats.find((c) => c.id === chatId);
  const placeholder = !members.length
    ? tr('ui.teamChat.addAgentsFirst')
    : empty ? tr('ui.teamChat.messageTheTeamPlaceholder') : tr('ui.teamChat.replyToTheTeam');
  const addMention = (m: Member) => {
    setInput((v) => `${v}${v && !v.endsWith(' ') ? ' ' : ''}@${m.handle} `);
    inputRef.current?.focus();
  };

  const composer = (
    <div className="relative mx-auto w-full max-w-3xl">
      {menuOpen && (
        <div id="mention-menu" role="listbox" aria-label={tr('ui.teamChat.mentionATeammate')} className="animate-rise absolute bottom-full left-0 right-0 z-20 mb-2 overflow-hidden rounded-xl border border-line bg-panel shadow-lg">
          <div className="border-b border-line px-3 py-1.5 text-[11.5px] text-fg-dim">{tr('ui.teamChat.mention')}</div>
          {options.map((m, i) => (
            <button
              key={m.id}
              id={`mention-opt-${i}`}
              role="option"
              aria-selected={i === mentionIndex}
              onMouseEnter={() => setMentionIndex(i)}
              onMouseDown={(e) => { e.preventDefault(); pickMention(m); }}
              className={cn('flex min-h-11 w-full items-center gap-2 border-l-2 px-3 py-2 text-left transition-colors md:min-h-0', i === mentionIndex ? 'border-l-accent bg-panel-2' : 'border-l-transparent hover:bg-panel-2')}
            >
              <span className="text-[13px] font-medium text-fg">{m.id === '*' ? tr('ui.teamChat.everyone') : m.name}</span>
              <span className="font-mono text-[11.5px] text-accent-ink">@{m.handle}</span>
              <span className="ml-auto truncate pl-3 text-[11.5px] text-fg-dim">{m.id === '*' ? tr('ui.teamChat.everyAgentAnswers') : m.lead ? tr('ui.teamChat.teamLead') : ''}</span>
            </button>
          ))}
        </div>
      )}
      <div
        onDragOver={(e) => { e.preventDefault(); setDragOver(true); }}
        onDragLeave={() => setDragOver(false)}
        onDrop={(e) => { e.preventDefault(); setDragOver(false); addFiles(e.dataTransfer.files); }}
        className={cn(
          'relative rounded-2xl border bg-panel shadow-[0_6px_24px_rgba(0,0,0,0.06)] transition-colors dark:shadow-[0_6px_24px_rgba(0,0,0,0.35)]',
          dragOver ? 'border-accent' : 'border-line focus-within:border-fg-dim',
        )}
      >
        {attachments.length > 0 && (
          <div className="flex flex-wrap gap-1.5 border-b border-line px-3 pb-1 pt-2.5">
            {attachments.map((a) => (
              <span key={a.id} className="inline-flex max-w-full items-center gap-1.5 rounded border border-line bg-panel-2 py-1 pl-1 pr-1.5 font-mono text-[10.5px]">
                {a.kind === 'image' && a.previewUrl ? (
                  <img src={a.previewUrl} alt="" className="h-8 w-8 flex-none rounded-sm object-cover" />
                ) : (
                  <svg className="h-4 w-4 flex-none text-fg-dim" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" /><path d="M14 2v6h6" /></svg>
                )}
                <span className="truncate text-fg" title={a.name}>{a.name}</span>
                <button
                  type="button"
                  onClick={() => removeAttachment(a.id)}
                  aria-label={tr('ui.home.removeName', { name: a.name })}
                  className="grid h-11 w-11 flex-none place-items-center text-fg-dim transition-colors hover:text-danger-ink md:h-auto md:w-auto"
                >
                  ✕
                </button>
              </span>
            ))}
          </div>
        )}
        {voice.active && <VoiceBar voice={voice} />}
        <textarea
          ref={inputRef}
          rows={1}
          value={input}
          disabled={members.length === 0}
          onChange={(e) => { setInput(e.target.value); updateMention(e.target.value, e.target.selectionStart ?? e.target.value.length); }}
          onSelect={(e) => updateMention(e.currentTarget.value, e.currentTarget.selectionStart ?? 0)}
          onBlur={() => setMention(null)}
          onPaste={(e) => {
            // Pasted pictures become attachments; pasted text goes in as text.
            const pictures = Array.from(e.clipboardData.files || []).filter((f) => f.type.startsWith('image/'));
            if (pictures.length) { e.preventDefault(); addFiles(pictures); }
          }}
          onKeyDown={(e) => {
            if (menuOpen) {
              if (e.key === 'ArrowDown') { e.preventDefault(); setMentionIndex((i) => Math.min(i + 1, options.length - 1)); return; }
              if (e.key === 'ArrowUp') { e.preventDefault(); setMentionIndex((i) => Math.max(i - 1, 0)); return; }
              if (e.key === 'Enter' || e.key === 'Tab') { e.preventDefault(); pickMention(options[mentionIndex]); return; }
              if (e.key === 'Escape') { e.preventDefault(); setMention(null); return; }
            }
            if (e.key === 'Escape' && running) { e.preventDefault(); void stop(); return; }
            if (isSendKey(e, getSendKey())) { e.preventDefault(); void send(); }
          }}
          role="combobox"
          aria-label={tr('ui.teamChat.messageTheTeam')}
          aria-expanded={menuOpen}
          aria-controls="mention-menu"
          aria-activedescendant={menuOpen ? `mention-opt-${mentionIndex}` : undefined}
          placeholder={placeholder}
          className={cn('block min-h-11 max-h-48 w-full resize-none bg-transparent px-4 pb-1 pt-3.5 text-[15px] text-fg outline-none placeholder:text-fg-dim focus-visible:outline-none', voice.active && '!hidden')}
        />
        <div className={cn('flex min-w-0 items-center gap-0.5 px-2 pb-2 pt-1', voice.active && '!hidden')}>
          <button
            type="button"
            disabled={members.length === 0}
            onClick={() => fileInputRef.current?.click()}
            aria-label={tr('ui.composerMenu.attachFiles')}
            title={tr('ui.teamChat.attachPicturesOrDocuments')}
            className={composerIconBtn}
          >
            <svg aria-hidden width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round"><path d="M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48" /></svg>
          </button>
          <span className="flex min-w-0 flex-none items-center gap-1.5 pl-1 pr-1 text-[13px] font-medium text-fg-dim">
            <AgentBadge name={info.team.name} team />
            <span className="hidden max-w-[10rem] truncate sm:inline">{info.team.name}</span>
          </span>
          <button
            type="button"
            disabled={members.length === 0}
            onClick={() => {
              const el = inputRef.current;
              const value = `${input}${input && !input.endsWith(' ') ? ' ' : ''}@`;
              setInput(value);
              setMention({ start: value.length - 1, query: '' });
              setMentionIndex(0);
              requestAnimationFrame(() => { el?.focus(); el?.setSelectionRange(value.length, value.length); });
            }}
            title={tr('ui.teamChat.namePicksWhoAnswersAll')}
            className={composerBtn}
          >
            <span aria-hidden className="font-mono text-[15px] leading-none">@</span>
            <span>{tr('ui.teamChat.mentionSomeone')}</span>
          </button>
          <span className="flex-1" />
          {!voice.active && !running && <MicButton voice={voice} className="rounded-lg" />}
          <button
            onClick={() => { if (running) void stop(); else void send(); }}
            disabled={!running && !input.trim() && attachments.length === 0}
            aria-label={running ? tr('ui.teamChat.stopTheTeam') : tr('ui.teamChat.send')}
            className={cn(
              'grid h-11 w-11 flex-none place-items-center rounded-full transition disabled:cursor-not-allowed disabled:opacity-50 hover:brightness-105 md:h-8 md:w-8',
              running ? 'bg-danger text-bg' : 'bg-accent text-accent-foreground',
            )}
          >
            {running ? (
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
          aria-label={tr('ui.composerMenu.attachFiles')}
          onChange={(e) => { addFiles(e.target.files || []); e.target.value = ''; }}
        />
      </div>
      {uploadError && <div role="alert" className="mt-1.5 font-mono text-[10.5px] text-danger-ink">{uploadError}</div>}
      {sendError && <div role="alert" className="mt-1.5 font-mono text-[10.5px] text-danger-ink">{sendError}</div>}
      <VoiceNotice voice={voice} />
      {empty && (
        <div className="mt-1.5 hidden items-center gap-x-4 px-2 text-[11px] text-fg-dim md:flex">
          <SendKeyHint />
        </div>
      )}
    </div>
  );

  return (
    <div className="flex h-full min-h-0 min-w-0 flex-1 overflow-hidden bg-bg text-fg">
      <div className="relative flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
        <ChatHorizon className={cn(empty && 'hidden')} />
        {/* The same slim header as a chat with one agent: who, then the chat's name. */}
        <header className="app-page-header flex min-h-14 flex-none flex-row flex-nowrap items-center gap-2 border-b border-line py-2 pl-16 pr-3 md:pl-5">
          <div className="flex min-w-0 flex-1 flex-nowrap items-center gap-2.5 overflow-hidden">
            <Link to={`/teams/${teamId}`} className="flex flex-none items-center gap-2 rounded-lg hover:text-accent-ink" aria-label={tr('ui.teamChat.chattingWithTeam', { name: info.team.name })}>
              <AgentBadge name={info.team.name} team />
              <span className={cn('text-[14px] font-semibold', chatId && 'hidden sm:inline')}>{info.team.name}</span>
            </Link>
            <span aria-hidden className="hidden flex-none text-fg-dim sm:inline">/</span>
            <h1 className={cn('min-w-0 truncate text-[14px] text-fg-dim', chatId ? 'max-sm:font-semibold max-sm:text-fg' : 'max-sm:hidden')}>
              {chatId ? (activeChat?.title || tr('ui.teamChat.groupChat')) : tr('ui.teamChat.newChat')}
            </h1>
          </div>
          <div className="flex flex-none items-center gap-1" aria-label={tr('ui.teamChat.teamMembers')}>
            {members.slice(0, 5).map((m) => (
              <button
                key={m.id}
                type="button"
                title={m.lead ? tr('ui.teamChat.mentionNameLead', { name: m.name }) : tr('ui.teamChat.mentionName', { name: m.name })}
                aria-label={m.lead ? tr('ui.teamChat.mentionNameLead', { name: m.name }) : tr('ui.teamChat.mentionName', { name: m.name })}
                onClick={() => addMention(m)}
                className={cn(
                  'relative hidden h-9 items-center gap-1.5 rounded-full border px-2 text-[12.5px] transition-colors sm:inline-flex md:h-8',
                  speaker === m.name ? 'border-accent text-accent-ink' : 'border-line text-fg-dim hover:border-fg-dim hover:text-fg',
                )}
              >
                <span className="max-w-[7rem] truncate">{m.name}</span>
                {speaker === m.name && <span className="think-bars" aria-label={tr('ui.teamChat.replying')}><i /><i /><i /></span>}
              </button>
            ))}
            {members.length > 5 && <span className="hidden text-[12px] text-fg-dim sm:inline">+{members.length - 5}</span>}
            {chatId && isDesktop() && !popout && (
              <button
                type="button"
                onClick={() => void desktop.openThreadWindow(chatId, { title: activeChat?.title, teamId }).catch(() => {})}
                aria-label={tr('ui.home.openInNewWindow')}
                title={tr('ui.home.openInNewWindow')}
                className="inline-flex h-11 min-w-11 flex-none items-center justify-center rounded-lg px-2.5 text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg md:h-9 md:min-w-9"
              >
                <svg aria-hidden width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M15 3h6v6" /><path d="M10 14 21 3" /><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6" /></svg>
              </button>
            )}
            {chatId && (
              <button
                type="button"
                onClick={() => setParams({})}
                className="inline-flex h-11 items-center rounded-lg px-2.5 text-[12.5px] text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg md:h-9"
              >
                {tr('ui.teamChat.newChat')}
              </button>
            )}
          </div>
        </header>

        <div ref={scrollRef} role="log" aria-live="polite" aria-relevant="additions text" className="relative min-h-0 flex-1 overscroll-contain overflow-y-auto">
          {empty ? (
            <div className="mx-auto flex min-h-full w-full max-w-[720px] flex-col justify-center px-4 pb-16 pt-10 sm:px-6">
              <div className="flex flex-col items-center text-center">
                <AgentBadge name={info.team.name} team size="lg" />
                <h2 className="mt-4 text-[28px] font-bold leading-tight tracking-[-0.015em] sm:text-[30px]">{tr('ui.teamChat.talkToTheWholeTeam')}</h2>
                <p className="mt-2 max-w-md text-[15px] text-fg-dim">
                  {lead ? tr('ui.teamChat.leadAnswersUnlessYouMention', { name: lead.name }) : tr('ui.teamChat.oneAgentAnswersUnlessYouMention')}
                </p>
              </div>
              <div className="mt-6">{composer}</div>
              <div className="mt-4 flex flex-wrap justify-center gap-2">
                {members.map((m) => (
                  <button key={m.id} type="button" onClick={() => addMention(m)}
                    className="min-h-11 rounded-full border border-line bg-panel px-3.5 text-[13px] text-fg-dim transition-colors hover:border-fg-dim hover:text-fg md:min-h-9">
                    {tr('ui.teamChat.askName', { name: m.name })}
                  </button>
                ))}
                {members.length > 1 && (
                  <button type="button" onClick={() => addMention(EVERYONE)}
                    className="min-h-11 rounded-full border border-line bg-panel px-3.5 text-[13px] text-fg-dim transition-colors hover:border-fg-dim hover:text-fg md:min-h-9">
                    {tr('ui.teamChat.askEveryone')}
                  </button>
                )}
              </div>
              <p className="mt-5 text-center text-[13px] text-fg-dim">
                {tr('ui.teamChat.orTalkToOneAgent')}{' '}
                <button type="button" onClick={() => navigate(newChatHref(undefined, { popout }))} className="underline-offset-2 hover:text-fg hover:underline">{tr('ui.teamChat.startAOneToOneChat')}</button>
              </p>
            </div>
          ) : (
            <div className="py-4">
              {messages.map((message, index) => {
                const run = runHeaders.get(index);
                return (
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
                      streaming={running && index === messages.length - 1 && message.role === 'assistant'}
                      sessionId={chatId ?? undefined}
                      onSendAction={!running ? (msg) => { void sendUiAction(msg); } : undefined}
                      foldSteps={runFolds.folded(runOfStep.get(message.id))}
                      hasRunHeader={(() => { const stepRun = runOfStep.get(message.id); return stepRun ? hasRunHeader(stepRun) : false; })()}
                      activeApprovalIds={activeApprovalIds}
                    />
                  </Fragment>
                );
              })}
              {running && (
                <div role="status" className="mx-auto w-full max-w-3xl px-4 py-3 sm:px-6">
                  <div className="flex items-center gap-2.5 text-[13px] text-fg-dim">
                    <span className="think-bars"><i /><i /><i /><i /></span>
                    {status || (speaker ? tr('ui.teamChat.speakerIsWorking', { speaker }) : tr('ui.teamChat.pickingWhoAnswers'))}
                  </div>
                </div>
              )}
              {!running && status && (
                <p className="mx-auto w-full max-w-3xl px-4 py-3 text-[13px] text-fg-dim sm:px-6">{status}</p>
              )}
            </div>
          )}

          {question && (
            <QuestionCard
              question={question}
              onAnswer={(answer) => questionAction(question, 'answer', answer)}
              onCancel={() => questionAction(question, 'cancel')}
              onStopTimer={() => questionAction(question, 'stop_timer')}
            />
          )}

          {approvals.map((a) => a.access ? (
            <ChatApprovalCard key={a.request_id} approval={a}>
              <AccessRequestCard
                access={a.access}
                agentName={a.access.agent || undefined}
                onAnswer={(grant) => void respondApproval(a.request_id, !!grant, false, false, undefined, false, grant ?? undefined)}
              />
            </ChatApprovalCard>
          ) : isAppControlApproval(a) ? (
            <div key={a.request_id} className="mx-auto my-4 w-[calc(100%-3rem)] max-w-[720px]">
              <Tier2ApprovalCard
                approval={speaker ? { ...a, agent_name: speaker } : a}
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
                  ...(speaker ? [{ label: tr('ui.teamChat.askedBy'), value: speaker }] : []),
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
          ))}
        </div>

        {!empty && (
          <div className="relative flex-none px-3 pb-4 pt-2 sm:px-6">
            {composer}
          </div>
        )}
      </div>
    </div>
  );
}
