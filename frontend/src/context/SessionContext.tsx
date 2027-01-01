import React, { createContext, useCallback, useContext, useRef, useState, type SetStateAction } from 'react';
import type { HydrationPayload } from '@/components/ui-runtime/vdomTypes';
import { useGroupedText } from '@/hooks/useGroupedText';
import { parseCard, type Card } from '@/lib/cards';
import { migrateCardState } from '@/lib/cardStateStore';
import { registerInteractiveCard, unregisterInteractiveCard } from '@/lib/interactiveCardRegistry';
import type { SentPage } from '@/lib/pageContent';
import { appendThinking, withSavedReply, withThinkingTime, type SavedReply } from '@/lib/savedReply';
import type { ProducedFileRef } from '@/lib/producedFiles';
import type { ChangeNoticePayload, InlineWidgetPayload } from '@/lib/uiActions';
import { getUiBlock, registerUiBlock, updateUiBlockRuntime } from '@/lib/uiBlockRegistry';

export type ToolStatus = 'running' | 'done' | 'error' | 'stopped';

export interface ToolArtifact {
  id: string;
  mime_type: string;
  origin?: 'uploaded' | 'generated';
  filename?: string;
  width?: number;
  height?: number;
}

export interface ToolUse {
  /** tool_call_id — pairs the started chip with its completion. */
  id?: string;
  name: string;
  status: ToolStatus;
  /** Tool-call arguments (pretty JSON string), shown when the chip expands. */
  params?: string;
  /** Tool output preview (may be truncated), shown when the chip expands. */
  result?: string;
  artifacts?: ToolArtifact[];
  /** A card the agent showed with Show Card (lib/cards). */
  card?: Card;
  /** Files the agent shared with Share File (lib/producedFiles). */
  files?: ProducedFileRef[];
  /** A tab the agent looked at in the person's browser (lib/pageContent). */
  page?: SentPage;
  /** Structured Tier 1 change notices attached to the tool outcome (lib/uiActions). */
  notices?: ChangeNoticePayload[];
  /** Native inline widgets attached to the tool outcome (lib/uiActions). */
  widgets?: InlineWidgetPayload[];
}

export interface ChatMessage {
  id: string;
  role: 'user' | 'assistant' | 'system' | 'tool';
  content: string;
  timestamp?: string;
  /** How long the agent took to answer (ms), on the turn's final reply. */
  durationMs?: number;
  /** Session-owned images attached to this user turn. */
  artifacts?: ToolArtifact[];
  /** Tool chips for a `role: 'tool'` row (the agent's tool activity). */
  tools?: ToolUse[];
  /** Group chats: the agent who wrote this message. */
  speaker?: string;
  /** Sent while the agent was working, and read between its steps. */
  steered?: boolean;
  /** An error shown in place of the turn's reply (the turn didn't finish). */
  failed?: boolean;
  /** The turn's final reply: the files the turn made (shelf and picked results). */
  filesMade?: ProducedFileRef[];
  /** The model's thinking for this reply, saved apart from its words (older
   *  and coding agent CLI replies keep theirs inline in <think> tags). */
  thinking?: string;
  /** How long the model thought before this reply (ms), as the server timed it. */
  thinkingMs?: number;
  /** How many of the row's <think> blocks thinkingMs covers (live rows only). */
  thinkingTimedBlocks?: number;
  /** Dedicated `thinking` SSE stream state on a live assistant row. */
  thinkingStream?: 'live' | 'done';
  /** Number of separated thinking blocks streamed onto this row. */
  thinkingBlocks?: number;
  /** The content is only the reply's words, as saved: no inline <think> tags
   *  to take out (a literal tag in it is part of what was said). */
  plain?: boolean;
  /** The server saved this step: new words start a new row. */
  closed?: boolean;
  /** Phase 2 live & persisted interactive UI blocks keyed by blockId. */
  uiBlocks?: Record<string, UiBlockState>;
}

export interface UiBlockState {
  blockId: string;
  title?: string;
  source: string;
  rev: number;
  complete: boolean;
  fallbackMarkdown?: string;
  fallbackReason?: string;
  hydrations: Record<string, HydrationPayload>;
}

export interface UiBlockPatchEvent {
  type?: string;
  block_id?: string;
  rev?: number;
  source?: string;
  complete?: boolean;
  markdown_fallback?: string;
  title?: string | null;
  session_id?: string;
}

export interface UiHydrateEvent {
  type?: string;
  block_id?: string;
  node_id?: string;
  kind?: string;
  status?: string;
  data?: Record<string, unknown>;
  error?: string;
  session_id?: string;
}

export interface UiBlockFallbackEvent {
  type?: string;
  block_id?: string;
  reason?: string;
  markdown_fallback?: string;
  title?: string | null;
  session_id?: string;
}

export interface CardDeltaEvent {
  type?: string;
  tool_call_id?: string;
  session_id?: string;
  card?: unknown;
  seq?: number;
}

interface SessionContextType {
  messages: ChatMessage[];
  currentAgentId: string | null;
  isStreaming: boolean;
  addMessage: (role: ChatMessage['role'], content: string, extra?: Partial<ChatMessage>) => void;
  attachArtifactsToLatestUser: (artifacts: ToolArtifact[]) => void;
  /** @deprecated Use attachArtifactsToLatestUser. */
  addArtifactsToLastUser: (artifacts: ToolArtifact[]) => void;
  appendToLastMessage: (content: string) => void;
  /** Append a dedicated `thinking` SSE delta onto the active assistant row. */
  appendThinkingDelta: (delta: string, speaker?: string) => void;
  /** A tool started: append a running chip to the current tool row, or open one. */
  addToolCall: (name: string, opts?: { id?: string; params?: string }) => void;
  /** A tool finished: flip its most-recent running chip to done/error + result. */
  resolveToolCall: (name: string, status: 'done' | 'error', opts?: { id?: string; sessionId?: string; result?: string; artifacts?: ToolArtifact[]; card?: Card; files?: ProducedFileRef[]; page?: SentPage; notices?: ChangeNoticePayload[]; widgets?: InlineWidgetPayload[] }) => void;
  /** Live `card_delta` SSE update: patch the running `show_card` tool in-place. */
  applyCardDelta: (event: CardDeltaEvent) => void;
  /** Live `ui_block_patch` SSE update: patch the Phase 2 UI block in-place. */
  applyUiBlockPatch: (event: UiBlockPatchEvent) => void;
  /** Live `ui_hydrate` SSE update: attach resolved hydration data to a UI block. */
  applyUiHydrate: (event: UiHydrateEvent) => void;
  /** Live `ui_block_fallback` SSE update: switch a UI block to clean Markdown fallback. */
  applyUiBlockFallback: (event: UiBlockFallbackEvent) => void;
  /** The files a turn made: shown under its final reply. */
  attachFilesMade: (files: ProducedFileRef[]) => void;
  /** Mark every still-running tool in the active transcript as user-stopped. */
  stopRunningTools: () => void;
  /** Mark every still-running tool as failed when the turn terminates in error. */
  failRunningTools: (result?: string) => void;
  clearMessages: () => void;
  /** A turn ended: stamp its final reply with how long it took. */
  markTurnDuration: () => void;
  /** The server's time for the thinking of the reply being written now. */
  markThinkingTime: (ms: number) => void;
  /** The server saved the step being written (a `reply_saved` event). */
  markReplySaved: (saved: SavedReply & { ui_blocks?: unknown; session_id?: string }) => void;
  setMessages: (messages: ChatMessage[]) => void;
  setAgentId: (agentId: string | null) => void;
  setIsStreaming: (isStreaming: boolean) => void;
}

export function isShowCardToolName(name: string): boolean {
  const normalized = name.trim().toLowerCase().replace(/[\s-]+/g, '_');
  return normalized === 'show_card' || normalized.endsWith('__show_card');
}

const SAFE_UI_BLOCK_ID_RE = /^[A-Za-z0-9_.:-]{1,64}$/;

function isPlainRecord(value: unknown): value is Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false;
  const proto = Object.getPrototypeOf(value);
  return proto === Object.prototype || proto === null;
}

/** Validate and normalize a Phase 2 UI block identifier. */
export function sanitizeUiBlockId(raw: unknown): string | null {
  if (typeof raw !== 'string') return null;
  const trimmed = raw.trim().slice(0, 64);
  if (!trimmed || trimmed.includes('..') || !SAFE_UI_BLOCK_ID_RE.test(trimmed)) return null;
  return trimmed;
}

function normalizeHydrationPayload(raw: unknown, fallbackNodeId?: string): HydrationPayload | null {
  if (!isPlainRecord(raw)) return null;
  const rawNodeId =
    typeof raw.nodeId === 'string'
      ? raw.nodeId
      : typeof raw.node_id === 'string'
        ? raw.node_id
        : fallbackNodeId;
  const nodeId = typeof rawNodeId === 'string' ? rawNodeId.trim() : '';
  if (!nodeId || nodeId === '__proto__' || nodeId === 'constructor' || nodeId === 'prototype') {
    return null;
  }
  const status: HydrationPayload['status'] =
    raw.status === 'pending' || raw.status === 'ready' || raw.status === 'error'
      ? raw.status
      : 'ready';
  const data = isPlainRecord(raw.data) ? raw.data : undefined;
  const error =
    typeof raw.error === 'string'
      ? raw.error
      : status === 'error' && data && typeof data.error === 'string'
        ? data.error
        : undefined;
  return {
    nodeId,
    status,
    ...(data ? { data } : {}),
    ...(error !== undefined ? { error } : {}),
  };
}

function normalizeHydrationsMap(raw: unknown): Record<string, HydrationPayload> {
  if (!isPlainRecord(raw)) return {};
  const out: Record<string, HydrationPayload> = {};
  for (const [key, val] of Object.entries(raw)) {
    const payload = normalizeHydrationPayload(val, key);
    if (payload) out[payload.nodeId] = payload;
  }
  return out;
}

/** Parse persisted `ui_blocks` metadata from `reply_saved` or `session_messages` entries. */
export function parsePersistedUiBlocks(raw: unknown): Record<string, UiBlockState> | undefined {
  const entries: Array<[string | undefined, unknown]> = [];
  if (Array.isArray(raw)) {
    for (const item of raw) entries.push([undefined, item]);
  } else if (isPlainRecord(raw)) {
    for (const [key, item] of Object.entries(raw)) entries.push([key, item]);
  } else {
    return undefined;
  }

  const out: Record<string, UiBlockState> = {};
  for (const [keyId, item] of entries) {
    if (!isPlainRecord(item)) continue;
    const blockId = sanitizeUiBlockId(item.block_id ?? item.blockId ?? keyId);
    if (!blockId) continue;
    const title = typeof item.title === 'string' && item.title.trim() ? item.title.trim() : undefined;
    const source = typeof item.source === 'string' ? item.source : '';
    const rev =
      typeof item.rev === 'number' && Number.isFinite(item.rev) && item.rev > 0
        ? Math.trunc(item.rev)
        : 1;
    const complete = typeof item.complete === 'boolean' ? item.complete : true;
    const fallbackMarkdown =
      typeof item.markdown_fallback === 'string'
        ? item.markdown_fallback
        : typeof item.fallbackMarkdown === 'string'
          ? item.fallbackMarkdown
          : undefined;
    const status = typeof item.status === 'string' ? item.status.trim().toLowerCase() : '';
    const summary = typeof item.summary === 'string' ? item.summary.trim() : '';
    const explicitReason =
      typeof item.reason === 'string' && item.reason.trim()
        ? item.reason.trim()
        : typeof item.fallbackReason === 'string' && item.fallbackReason.trim()
          ? item.fallbackReason.trim()
          : '';
    const fallbackReason =
      explicitReason ||
      (status === 'fallback'
        ? summary.replace(/^(?:rejected|fallback):\s*/i, '').trim() || 'Interactive view unavailable.'
        : undefined);
    const hydrations = normalizeHydrationsMap(item.hydrated ?? item.hydrations);

    out[blockId] = {
      blockId,
      ...(title !== undefined ? { title } : {}),
      source,
      rev,
      complete,
      ...(fallbackMarkdown !== undefined ? { fallbackMarkdown } : {}),
      ...(fallbackReason !== undefined ? { fallbackReason } : {}),
      hydrations,
    };
  }

  return Object.keys(out).length > 0 ? out : undefined;
}

function findUiBlockMessageIndex(prev: ChatMessage[], blockId: string): number {
  for (let i = prev.length - 1; i >= 0; i -= 1) {
    const m = prev[i];
    if (m.role === 'user' && !m.steered) break;
    if (m.role === 'assistant' && m.uiBlocks && Object.prototype.hasOwnProperty.call(m.uiBlocks, blockId)) {
      return i;
    }
  }
  const last = prev[prev.length - 1];
  if (last && last.role === 'assistant' && !last.closed) {
    return prev.length - 1;
  }
  return -1;
}

function upsertMessageUiBlock(
  prev: ChatMessage[],
  blockId: string,
  buildBlock: (existing: UiBlockState | undefined) => UiBlockState | null,
): ChatMessage[] {
  const idx = findUiBlockMessageIndex(prev, blockId);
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
      id: Date.now().toString(),
      role: 'assistant',
      content: '',
      timestamp: new Date().toISOString(),
      uiBlocks: { [blockId]: nextBlock },
    },
  ];
}

/** The chat with `content` added to the reply being written (or a new reply started). */
function withAppendedText(prev: ChatMessage[], content: string): ChatMessage[] {
  if (prev.length === 0) return prev;
  const last = prev[prev.length - 1];
  if (last.role !== 'assistant' || last.closed) {
    // A new assistant message after the person's, or after a saved step
    return [...prev, {
      id: Date.now().toString(),
      role: 'assistant',
      content,
      timestamp: new Date().toISOString(),
    }];
  }
  const updated = [...prev];
  updated[updated.length - 1] = {
    ...last,
    content: last.content + content,
    ...(content && last.thinkingStream === 'live' ? { thinkingStream: 'done' as const } : {}),
  };
  return updated;
}

const SessionContext = createContext<SessionContextType | undefined>(undefined);

// Messages are NOT persisted locally: conversations live server-side (Session
// rows) and Home restores the active one on load. A localStorage copy would
// resurrect stale threads and fight that restore.
export function SessionProvider({ children }: { children: React.ReactNode }) {
  const [messages, setMessagesState] = useState<ChatMessage[]>([]);
  const [currentAgentId, setCurrentAgentId] = useState<string | null>(null);
  const [isStreaming, setIsStreaming] = useState(false);
  const messagesRef = useRef<ChatMessage[]>(messages);
  messagesRef.current = messages;
  const settledToolIdsRef = useRef<Set<string>>(new Set());
  const runningToolIdsRef = useRef<Set<string>>(new Set());
  const lastDeltaSeqByToolRef = useRef<Map<string, number>>(new Map());
  const streamingCardIdByToolRef = useRef<Map<string, string>>(new Map());

  const markSettledToolId = useCallback((id: string) => {
    const settled = settledToolIdsRef.current;
    settled.add(id);
    if (settled.size > 500) {
      const oldest = settled.values().next().value;
      if (oldest !== undefined) settled.delete(oldest);
    }
    runningToolIdsRef.current.delete(id);
    lastDeltaSeqByToolRef.current.delete(id);
    streamingCardIdByToolRef.current.delete(id);
  }, []);

  // Streamed words reach the page in small groups, a few times a second.
  const words = useGroupedText((text) => setMessagesState(prev => withAppendedText(prev, text)));
  const flushText = words.flush;

  // Every other change to the chat comes after the words that arrived before it.
  const change = useCallback((update: SetStateAction<ChatMessage[]>) => {
    flushText();
    setMessagesState(update);
  }, [flushText]);

  const addMessage = useCallback((role: ChatMessage['role'], content: string, extra?: Partial<ChatMessage>) => {
    const newMessage: ChatMessage = {
      id: Date.now().toString(),
      role,
      content,
      timestamp: new Date().toISOString(),
      ...extra,
    };
    change(prev => [...prev, newMessage]);
  }, [change]);

  const appendToLastMessage = words.add;

  const appendThinkingDelta = useCallback((delta: string, speaker?: string) => {
    if (!delta) return;
    change(prev => appendThinking(prev, delta, speaker));
  }, [change]);

  const attachArtifactsToLatestUser = useCallback((artifacts: ToolArtifact[]) => {
    if (!artifacts.length) return;
    change((previous) => {
      for (let index = previous.length - 1; index >= 0; index -= 1) {
        const message = previous[index];
        if (message.role !== 'user') continue;
        const byId = new Map((message.artifacts || []).map((artifact) => [artifact.id, artifact]));
        for (const artifact of artifacts) byId.set(artifact.id, artifact);
        const updated = [...previous];
        updated[index] = { ...message, artifacts: [...byId.values()] };
        return updated;
      }
      return previous;
    });
  }, [change]);

  // A tool started: append a running chip. Merge into the last row if it's
  // already a tool row (consecutive tool rounds with no text between), else
  // open a new row — a text reply in between naturally splits the rows.
  // If a running chip with the same `opts.id` was already synthesized by a
  // preceding `card_delta`, update it in-place preserving its streamed card.
  const addToolCall = useCallback((name: string, opts?: { id?: string; params?: string }) => {
    if (opts?.id) {
      settledToolIdsRef.current.delete(opts.id);
      runningToolIdsRef.current.add(opts.id);
    }
    change(prev => {
      if (opts?.id) {
        for (let i = prev.length - 1; i >= 0; i--) {
          const m = prev[i];
          if (m.role !== 'tool' || !m.tools) continue;
          let hit = -1;
          for (let j = m.tools.length - 1; j >= 0; j--) {
            const t = m.tools[j];
            if (t.status === 'running' && t.id === opts.id) {
              hit = j;
              break;
            }
          }
          if (hit === -1) continue;
          const tools = m.tools.map((t, j) => (j === hit ? {
            ...t,
            name,
            ...(opts.params !== undefined ? { params: opts.params } : {}),
          } : t));
          const copy = [...prev];
          copy[i] = { ...m, tools };
          return copy;
        }
      }
      const chip: ToolUse = { id: opts?.id, name, status: 'running', params: opts?.params };
      const last = prev[prev.length - 1];
      if (last && last.role === 'tool') {
        return [...prev.slice(0, -1), { ...last, tools: [...(last.tools || []), chip] }];
      }
      return [...prev, {
        id: `tool-${Date.now()}-${prev.length}`,
        role: 'tool',
        content: '',
        tools: [chip],
        timestamp: new Date().toISOString(),
      }];
    });
  }, [change]);

  // A tool finished: flip the matching running chip to done/error and attach its
  // result. Pair by tool_call_id when present, else by name (most recent running).
  const resolveToolCall = useCallback((name: string, status: 'done' | 'error', opts?: { id?: string; sessionId?: string; result?: string; artifacts?: ToolArtifact[]; card?: Card; files?: ProducedFileRef[]; page?: SentPage; notices?: ChangeNoticePayload[]; widgets?: InlineWidgetPayload[] }) => {
    const seqKey = opts?.id || (isShowCardToolName(name) ? '__anon_show_card__' : '');
    let prevCardId = seqKey ? streamingCardIdByToolRef.current.get(seqKey) : undefined;
    if (!prevCardId) {
      const currentMsgs = messagesRef.current;
      outer: for (let i = currentMsgs.length - 1; i >= 0; i--) {
        const m = currentMsgs[i];
        if (m.role !== 'tool' || !m.tools) continue;
        for (let j = m.tools.length - 1; j >= 0; j--) {
          const t = m.tools[j];
          if (t.status !== 'running') continue;
          if (opts?.id ? t.id === opts.id : t.name === name) {
            prevCardId = t.card?.id;
            break outer;
          }
        }
      }
    }

    if (opts?.id) {
      markSettledToolId(opts.id);
    } else if (seqKey) {
      lastDeltaSeqByToolRef.current.delete(seqKey);
      streamingCardIdByToolRef.current.delete(seqKey);
    }

    if (opts?.card) {
      if (prevCardId && prevCardId !== opts.card.id) {
        migrateCardState(opts.sessionId, prevCardId, opts.card.id);
        unregisterInteractiveCard(opts.sessionId, prevCardId);
      }
      registerInteractiveCard(opts.sessionId, opts.card);
    }
    change(prev => {
      for (let i = prev.length - 1; i >= 0; i--) {
        const m = prev[i];
        if (m.role !== 'tool' || !m.tools) continue;
        let hit = -1;
        for (let j = m.tools.length - 1; j >= 0; j--) {
          const t = m.tools[j];
          if (t.status !== 'running') continue;
          if (opts?.id ? t.id === opts.id : t.name === name) { hit = j; break; }
        }
        if (hit === -1) continue;
        const tools = m.tools.map((t, j) => (j === hit ? {
          ...t,
          status,
          result: opts?.result,
          artifacts: opts?.artifacts,
          ...(opts?.card ? { card: opts.card } : {}),
          ...(opts?.files?.length ? { files: opts.files } : {}),
          ...(opts?.page ? { page: opts.page } : {}),
          ...(opts?.notices?.length ? { notices: opts.notices } : {}),
          ...(opts?.widgets?.length ? { widgets: opts.widgets } : {}),
        } : t));
        const copy = [...prev];
        copy[i] = { ...m, tools };
        return copy;
      }
      if (
        status !== 'error'
        && !opts?.artifacts?.length
        && !opts?.card
        && !opts?.files?.length
        && !opts?.page
        && !opts?.notices?.length
        && !opts?.widgets?.length
      ) return prev;
      // Preserve terminal errors and artifact-bearing completions even if a
      // reconnect caused the matching `started` event to be missed.
      const chip: ToolUse = {
        id: opts?.id,
        name,
        status,
        result: opts?.result,
        artifacts: opts?.artifacts,
        ...(opts?.card ? { card: opts.card } : {}),
        ...(opts?.files?.length ? { files: opts.files } : {}),
        ...(opts?.page ? { page: opts.page } : {}),
        ...(opts?.notices?.length ? { notices: opts.notices } : {}),
        ...(opts?.widgets?.length ? { widgets: opts.widgets } : {}),
      };
      const last = prev[prev.length - 1];
      if (last && last.role === 'tool') {
        return [...prev.slice(0, -1), { ...last, tools: [...(last.tools || []), chip] }];
      }
      return [...prev, {
        id: `tool-${Date.now()}-${prev.length}`,
        role: 'tool',
        content: '',
        tools: [chip],
        timestamp: new Date().toISOString(),
      }];
    });
  }, [change, markSettledToolId]);

  // Streamed interactive card update: patch the matching running `show_card`
  // tool entry in-place so the message row keeps its ID and avoids remounting.
  // Streaming providers emit `card_delta` before `tool` (`started`), so if no
  // running chip exists yet (and tool_call_id isn't settled), synthesize one.
  const applyCardDelta = useCallback((event: CardDeltaEvent) => {
    if (event.tool_call_id && settledToolIdsRef.current.has(event.tool_call_id)) return;

    // Verify tool_call_id is not already settled in current messages
    if (event.tool_call_id) {
      const currentMsgs = messagesRef.current;
      for (let i = currentMsgs.length - 1; i >= 0; i--) {
        const m = currentMsgs[i];
        if (m.role !== 'tool' || !m.tools) continue;
        for (let j = m.tools.length - 1; j >= 0; j--) {
          const t = m.tools[j];
          if (t.id === event.tool_call_id && t.status !== 'running') {
            markSettledToolId(event.tool_call_id);
            return;
          }
        }
      }
    }

    const seqKey = event.tool_call_id || '__anon_show_card__';
    if (typeof event.seq === 'number') {
      const lastSeq = lastDeltaSeqByToolRef.current.get(seqKey);
      if (lastSeq !== undefined && event.seq <= lastSeq) return;
    }

    const card = parseCard(event.card);
    if (!card) return;

    if (typeof event.seq === 'number') {
      lastDeltaSeqByToolRef.current.set(seqKey, event.seq);
    }
    if (event.tool_call_id) {
      runningToolIdsRef.current.add(event.tool_call_id);
    }
    const prevStreamedId = streamingCardIdByToolRef.current.get(seqKey);
    if (prevStreamedId && prevStreamedId !== card.id) {
      migrateCardState(event.session_id, prevStreamedId, card.id);
      unregisterInteractiveCard(event.session_id, prevStreamedId);
    }
    streamingCardIdByToolRef.current.set(seqKey, card.id);

    change(prev => {
      for (let i = prev.length - 1; i >= 0; i--) {
        const m = prev[i];
        if (m.role !== 'tool' || !m.tools) continue;
        let hit = -1;
        for (let j = m.tools.length - 1; j >= 0; j--) {
          const t = m.tools[j];
          if (event.tool_call_id) {
            if (t.id === event.tool_call_id) {
              if (t.status !== 'running') return prev;
              hit = j;
              break;
            }
          } else if (t.status === 'running' && isShowCardToolName(t.name)) {
            hit = j;
            break;
          }
        }
        if (hit === -1) continue;
        const tools = m.tools.map((t, j) => (j === hit ? { ...t, card } : t));
        const copy = [...prev];
        copy[i] = { ...m, tools };
        return copy;
      }

      // Synthesize a running show_card chip when delta arrives before tool (started).
      const chip: ToolUse = {
        id: event.tool_call_id,
        name: 'show_card',
        status: 'running',
        card,
      };
      const last = prev[prev.length - 1];
      if (last && last.role === 'tool') {
        return [...prev.slice(0, -1), { ...last, tools: [...(last.tools || []), chip] }];
      }
      return [...prev, {
        id: `tool-${Date.now()}-${prev.length}`,
        role: 'tool',
        content: '',
        tools: [chip],
        timestamp: new Date().toISOString(),
      }];
    });

    registerInteractiveCard(event.session_id, card);
  }, [change, markSettledToolId]);

  const applyUiBlockPatch = useCallback((event: UiBlockPatchEvent) => {
    const blockId = sanitizeUiBlockId(event.block_id);
    if (!blockId) return;
    const sessionId =
      typeof event.session_id === 'string' && event.session_id.trim()
        ? event.session_id.trim()
        : undefined;
    const source = typeof event.source === 'string' ? event.source : '';
    const complete = Boolean(event.complete);
    const title = typeof event.title === 'string' && event.title.trim() ? event.title.trim() : undefined;
    const fallbackMarkdown =
      typeof event.markdown_fallback === 'string' ? event.markdown_fallback : undefined;
    const incomingRev =
      typeof event.rev === 'number' && Number.isFinite(event.rev) ? Math.trunc(event.rev) : undefined;

    change((prev) =>
      upsertMessageUiBlock(prev, blockId, (existing) => {
        if (existing && incomingRev !== undefined && existing.rev > 0 && incomingRev < existing.rev) {
          return null;
        }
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
        };
      }),
    );

    const reg = getUiBlock(sessionId, blockId);
    if (!(reg && incomingRev !== undefined && reg.rev > 0 && incomingRev < reg.rev)) {
      registerUiBlock({
        blockId,
        sessionId,
        title: title ?? reg?.title,
        source,
        rev: incomingRev !== undefined && incomingRev > 0 ? incomingRev : (reg?.rev ?? 0) + 1,
        complete,
        fallbackMarkdown: fallbackMarkdown ?? reg?.fallbackMarkdown,
        fallbackReason: '',
        hydrations: reg?.hydrations ?? {},
      });
    }
  }, [change]);

  const applyUiHydrate = useCallback((event: UiHydrateEvent) => {
    const blockId = sanitizeUiBlockId(event.block_id);
    if (!blockId) return;
    const payload = normalizeHydrationPayload(event);
    if (!payload) return;
    const sessionId =
      typeof event.session_id === 'string' && event.session_id.trim()
        ? event.session_id.trim()
        : undefined;

    change((prev) =>
      upsertMessageUiBlock(prev, blockId, (existing) => ({
        blockId,
        ...(existing?.title !== undefined ? { title: existing.title } : {}),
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

    const reg = getUiBlock(sessionId, blockId);
    updateUiBlockRuntime(sessionId, blockId, {
      hydrations: {
        ...(reg?.hydrations ?? {}),
        [payload.nodeId]: payload,
      },
    });
  }, [change]);

  const applyUiBlockFallback = useCallback((event: UiBlockFallbackEvent) => {
    const blockId = sanitizeUiBlockId(event.block_id);
    if (!blockId) return;
    const sessionId =
      typeof event.session_id === 'string' && event.session_id.trim()
        ? event.session_id.trim()
        : undefined;
    const fallbackReason =
      typeof event.reason === 'string' && event.reason.trim()
        ? event.reason.trim()
        : 'Interactive view unavailable.';
    const fallbackMarkdown =
      typeof event.markdown_fallback === 'string' ? event.markdown_fallback : undefined;
    const title = typeof event.title === 'string' && event.title.trim() ? event.title.trim() : undefined;

    change((prev) =>
      upsertMessageUiBlock(prev, blockId, (existing) => ({
        blockId,
        ...(title !== undefined
          ? { title }
          : existing?.title !== undefined
            ? { title: existing.title }
            : {}),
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

    const reg = getUiBlock(sessionId, blockId);
    registerUiBlock({
      blockId,
      sessionId,
      title: title ?? reg?.title,
      source: '',
      rev: Math.max(reg?.rev ?? 0, 1),
      complete: true,
      fallbackMarkdown: fallbackMarkdown ?? reg?.fallbackMarkdown,
      fallbackReason,
      hydrations: reg?.hydrations ?? {},
    });
  }, [change]);

  const stopRunningTools = useCallback(() => {
    for (const id of Array.from(runningToolIdsRef.current)) {
      markSettledToolId(id);
    }
    lastDeltaSeqByToolRef.current.delete('__anon_show_card__');
    streamingCardIdByToolRef.current.delete('__anon_show_card__');
    change(prev => prev.map(message => {
      if (!message.tools?.some(tool => tool.status === 'running')) return message;
      return {
        ...message,
        tools: message.tools.map(tool => {
          if (tool.status !== 'running') return tool;
          if (tool.id) markSettledToolId(tool.id);
          return { ...tool, status: 'stopped' as const, result: 'Stopped by user.' };
        }),
      };
    }));
  }, [change, markSettledToolId]);

  const failRunningTools = useCallback((result = 'The turn ended before this tool completed.') => {
    for (const id of Array.from(runningToolIdsRef.current)) {
      markSettledToolId(id);
    }
    lastDeltaSeqByToolRef.current.delete('__anon_show_card__');
    streamingCardIdByToolRef.current.delete('__anon_show_card__');
    change(prev => prev.map(message => {
      if (!message.tools?.some(tool => tool.status === 'running')) return message;
      return {
        ...message,
        tools: message.tools.map(tool => {
          if (tool.status !== 'running') return tool;
          if (tool.id) markSettledToolId(tool.id);
          return { ...tool, status: 'error' as const, result };
        }),
      };
    }));
  }, [change, markSettledToolId]);

  const clearMessages = useCallback(() => {
    settledToolIdsRef.current.clear();
    runningToolIdsRef.current.clear();
    lastDeltaSeqByToolRef.current.clear();
    streamingCardIdByToolRef.current.clear();
    change([]);
  }, [change]);

  // Duration runs from the person's message to the end of the turn, and goes
  // on the turn's last reply (not on a preamble before a tool round).
  const markTurnDuration = useCallback(() => {
    const now = Date.now();
    change(prev => {
      let reply = -1;
      for (let i = prev.length - 1; i >= 0; i--) {
        const m = prev[i];
        if (m.role === 'user' && !m.steered) {
          if (reply === -1 || !m.timestamp || prev[reply].durationMs !== undefined) return prev;
          const started = new Date(m.timestamp).getTime();
          if (!Number.isFinite(started)) return prev;
          const copy = [...prev];
          copy[reply] = { ...copy[reply], timestamp: new Date(now).toISOString(), durationMs: Math.max(0, now - started) };
          return copy;
        }
        if (reply === -1 && m.role === 'assistant' && m.content.trim()) reply = i;
      }
      return prev;
    });
  }, [change]);

  const markThinkingTime = useCallback((ms: number) => {
    change(prev => withThinkingTime(prev, ms));
  }, [change]);

  const markReplySaved = useCallback((saved: SavedReply & { ui_blocks?: unknown; session_id?: string }) => {
    const parsedUiBlocks = parsePersistedUiBlocks(saved.ui_blocks);
    const sessionId =
      typeof saved.session_id === 'string' && saved.session_id.trim()
        ? saved.session_id.trim()
        : undefined;
    if (parsedUiBlocks) {
      for (const block of Object.values(parsedUiBlocks)) {
        const reg = getUiBlock(sessionId, block.blockId);
        registerUiBlock({
          blockId: block.blockId,
          sessionId,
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
    change((prev) => {
      const next = withSavedReply(prev, saved);
      if (!parsedUiBlocks) return next;
      const idx = next.length - 1;
      if (idx < 0 || next[idx].role !== 'assistant') return next;
      const target = next[idx];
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
        };
      }
      const copy = [...next];
      copy[idx] = { ...target, uiBlocks: merged };
      return copy;
    });
  }, [change]);

  const attachFilesMade = useCallback((files: ProducedFileRef[]) => {
    if (!files.length) return;
    change(prev => {
      // The current turn's last reply; a turn that ended on a tool step gets an empty reply to hold them.
      for (let i = prev.length - 1; i >= 0; i--) {
        const m = prev[i];
        if (m.role === 'user' && !m.steered) break;
        if (m.role === 'assistant') {
          const copy = [...prev];
          copy[i] = { ...m, filesMade: files };
          return copy;
        }
      }
      return [...prev, { id: `files-${Date.now()}`, role: 'assistant', content: '', filesMade: files }];
    });
  }, [change]);

  const setAgentId = useCallback((agentId: string | null) => {
    setCurrentAgentId(agentId);
  }, []);

  return (
    <SessionContext.Provider value={{
      messages,
      currentAgentId,
      isStreaming,
      addMessage,
      attachArtifactsToLatestUser,
      addArtifactsToLastUser: attachArtifactsToLatestUser,
      appendToLastMessage,
      appendThinkingDelta,
      addToolCall,
      resolveToolCall,
      applyCardDelta,
      applyUiBlockPatch,
      applyUiHydrate,
      applyUiBlockFallback,
      attachFilesMade,
      stopRunningTools,
      failRunningTools,
      clearMessages,
      markTurnDuration,
      markThinkingTime,
      markReplySaved,
      setMessages: change,
      setAgentId,
      setIsStreaming,
    }}>
      {children}
    </SessionContext.Provider>
  );
}

export function useSession() {
  const context = useContext(SessionContext);
  if (!context) throw new Error('useSession must be used within SessionProvider');
  return context;
}
