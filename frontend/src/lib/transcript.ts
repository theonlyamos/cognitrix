import type { ChatMessage, ToolArtifact } from '@/context/SessionContext';
import { parsePersistedUiBlocks, type UiBlockState } from '@/lib/uiBlockParser';
import { parseCard, type Card } from '@/lib/cards';
import { parseLookedPage, type SentPage } from '@/lib/pageContent';
import { parseFileRefs, type ProducedFileRef } from '@/lib/producedFiles';
import {
  parseNoticesFromOutcome,
  parseWidgetsFromOutcome,
  type ChangeNoticePayload,
  type InlineWidgetPayload,
} from '@/lib/uiActions';

import { dateLocale, tr } from '@/lib/i18n';
/** Raw session.chat entry as the backend persists it. Roles are inconsistent
 *  in case ('User' vs 'user') and tool results carry no `type` — parse, don't
 *  pattern-match, anywhere else. */
export interface BackendChatEntry {
  role?: string;
  name?: string;
  type?: string;
  /** A failed turn closed in history ("[No answer: ...]"). */
  turn_error?: boolean;
  content?: unknown;
  tool_calls?: { name?: string; arguments?: unknown; tool_call_id?: string | null }[];
  tool_call_id?: string | null;
  outcome?: { status?: unknown; artifacts?: unknown; card?: unknown; files?: unknown; page?: unknown; undo?: unknown; notices?: unknown; widget?: unknown; widgets?: unknown };
  artifact?: unknown;
  duration?: number;
  /** turn_timing: when the reply finished (ISO, UTC). Older rows lack it. */
  at?: string;
  prompt_tokens?: number | null;
  completion_tokens?: number | null;
  /** turn_timing: the files the turn made (cognitrix/produced_files). */
  files?: unknown;
  /** steer: the note added when a turn was picked up after a restart (sessions/resume.py). */
  resumed?: boolean;
  /** assistant: the model's reasoning for this reply, saved apart from its words. */
  reasoning?: string;
  /** assistant: how long it thought before its first word or tool call (ms). */
  reasoning_ms?: number;
  /** The content is only the reply's words (sessions/base.py saved_format): a <think> in it is text. */
  words_only?: boolean;
  /** Phase 2 UI blocks persisted alongside the reply. */
  ui_blocks?: unknown;
}

export type TranscriptTool = {
  id?: string | null;
  name: string;
  args: string;
  result?: string | null;
  status?: 'running' | 'done' | 'error' | 'stopped';
  artifacts?: ToolArtifact[];
  card?: Card;
  files?: ProducedFileRef[];
  page?: SentPage;
  notices?: ChangeNoticePayload[];
  widgets?: InlineWidgetPayload[];
};

export type TranscriptEntry =
  | { kind: 'user'; content: string; steered?: boolean; at?: string; seq?: number }
  | { kind: 'assistant'; content: string; name?: string; live?: boolean; at?: string; durationMs?: number; filesMade?: ProducedFileRef[]; failed?: boolean; thinking?: string; thinkingMs?: number; plain?: boolean; uiBlocks?: Record<string, UiBlockState>; seq?: number }
  | { kind: 'tool_calls'; content: string; name?: string; tools: TranscriptTool[]; thinking?: string; thinkingMs?: number; plain?: boolean; uiBlocks?: Record<string, UiBlockState>; seq?: number }
  | { kind: 'tool_result'; content: string; seq?: number }
  | { kind: 'image'; artifact: ToolArtifact; seq?: number }
  | { kind: 'timing'; label: string; tokens?: string; seq?: number }
  | { kind: 'summary'; content: string; seq?: number }
  | { kind: 'system'; content: string; notice?: boolean; seq?: number };

const asText = (v: unknown): string =>
  typeof v === 'string' ? v : v == null ? '' : JSON.stringify(v);

const safeArgs = (v: unknown): string => {
  if (typeof v === 'string') return v;
  try {
    return JSON.stringify(v ?? {});
  } catch {
    return String(v);
  }
};

const safeArtifacts = (value: unknown): ToolArtifact[] | undefined => {
  if (!Array.isArray(value)) return undefined;
  const safeDimension = (dimension: unknown) => (
    dimension === undefined || (
      typeof dimension === 'number'
      && Number.isFinite(dimension)
      && Number.isInteger(dimension)
      && dimension > 0
    )
  );
  const artifacts = value.filter((item): item is ToolArtifact => {
    if (!item || typeof item !== 'object') return false;
    const candidate = item as Record<string, unknown>;
    return typeof candidate.id === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(candidate.id)
      && typeof candidate.mime_type === 'string' && candidate.mime_type.length > 0
      && (candidate.origin === undefined || candidate.origin === 'uploaded' || candidate.origin === 'generated')
      && (candidate.filename === undefined || typeof candidate.filename === 'string')
      && safeDimension(candidate.width)
      && safeDimension(candidate.height);
  });
  return artifacts.length ? artifacts.map((candidate) => ({
    id: candidate.id,
    mime_type: candidate.mime_type,
    ...(candidate.origin ? { origin: candidate.origin } : {}),
    ...(candidate.filename !== undefined ? { filename: candidate.filename } : {}),
    ...(candidate.width !== undefined ? { width: candidate.width } : {}),
    ...(candidate.height !== undefined ? { height: candidate.height } : {}),
  })) : undefined;
};

const validDate = (s: unknown): string | undefined => (
  typeof s === 'string' && !Number.isNaN(new Date(s).getTime()) ? s : undefined
);

/** A turn_timing row closes a turn: put its end time and duration on the
 *  turn's last reply, and its start time on the message that began it. */
/** The files a turn made go under its last reply (a reply-less turn gets an empty one). */
function attachFiles(out: TranscriptEntry[], files: ProducedFileRef[], seq?: number) {
  for (let i = out.length - 1; i >= 0; i--) {
    const e = out[i];
    if (e.kind === 'user' && !e.steered) break;
    if (e.kind === 'assistant') {
      e.filesMade = files;
      return;
    }
  }
  out.push({ kind: 'assistant', content: '', filesMade: files, ...(seq !== undefined ? { seq } : {}) });
}

function stampTurn(out: TranscriptEntry[], timing: BackendChatEntry) {
  const duration = typeof timing.duration === 'number' && Number.isFinite(timing.duration) && timing.duration >= 0
    ? timing.duration : undefined;
  const at = validDate(timing.at);
  let replied = false;
  for (let i = out.length - 1; i >= 0; i--) {
    const e = out[i];
    if (e.kind === 'user' && !e.steered) {
      if (at && duration !== undefined && !e.at) {
        e.at = new Date(new Date(at).getTime() - duration * 1000).toISOString();
      }
      return;
    }
    if (e.kind === 'assistant' && !replied) {
      if (e.durationMs !== undefined || e.at) return; // an earlier turn's reply
      if (duration !== undefined) e.durationMs = Math.round(duration * 1000);
      if (at) e.at = at;
      replied = true;
    }
  }
}

/** Map raw backend chat entries to render-ready transcript entries. Unknown
 *  shapes fall back to `system` so future entry types degrade gracefully.
 *  When `options.startIndex` is provided, each entry carries its server
 *  sequence number so paginated prepends preserve stable React keys. */
export function parseChatEntries(
  chat: BackendChatEntry[] | null | undefined,
  options?: { startIndex?: number },
): TranscriptEntry[] {
  const out: TranscriptEntry[] = [];
  const baseSeq = typeof options?.startIndex === 'number' ? options.startIndex : undefined;
  // Tool results are separate `role: 'tool'` messages; index them by
  // tool_call_id so each tool call can carry its own result for display.
  const resultsById: Record<string, { content: string; status: 'done' | 'error' | 'stopped'; artifacts?: ToolArtifact[]; card?: Card; files?: ProducedFileRef[]; page?: SentPage; notices?: ChangeNoticePayload[]; widgets?: InlineWidgetPayload[] }> = {};
  for (const m of chat || []) {
    if (String(m.role || '').toLowerCase() === 'tool' && m.tool_call_id) {
      const outcomeStatus = m.outcome?.status;
      const notices = parseNoticesFromOutcome(m.outcome);
      const widgets = parseWidgetsFromOutcome(m.outcome);
      resultsById[m.tool_call_id] = {
        content: asText(m.content),
        status: outcomeStatus === 'stopped'
          ? 'stopped'
          : outcomeStatus === 'success' || !m.outcome
            ? 'done'
            : 'error',
        artifacts: safeArtifacts(m.outcome?.artifacts),
        card: parseCard(m.outcome?.card) ?? undefined,
        files: parseFileRefs(m.outcome?.files),
        page: parseLookedPage(m.outcome?.page),
        ...(notices.length ? { notices } : {}),
        ...(widgets.length ? { widgets } : {}),
      };
    }
  }
  const pairedResultIds = new Set<string>();
  for (const m of chat || []) {
    if (
      String(m.role || '').toLowerCase() !== 'assistant'
      || m.type !== 'tool_calls'
    ) continue;
    for (const tool of m.tool_calls || []) {
      if (
        tool.tool_call_id
        && Object.prototype.hasOwnProperty.call(resultsById, tool.tool_call_id)
      ) {
        pairedResultIds.add(tool.tool_call_id);
      }
    }
  }
  const items = chat || [];
  for (let rawIdx = 0; rawIdx < items.length; rawIdx += 1) {
    const m = items[rawIdx];
    const seq = baseSeq !== undefined ? baseSeq + rawIdx : undefined;
    const seqTag = seq !== undefined ? { seq } : {};
    const role = String(m.role || '').toLowerCase();
    const type = m.type || '';
    const content = asText(m.content);
    // Thinking saved apart from the reply stays apart: the folded block shows
    // it, while copy, export, read-aloud and Chill use only the words.
    const reasoning = role === 'assistant' && typeof m.reasoning === 'string' ? m.reasoning.trim() : '';
    const thoughtMs = role === 'assistant' && typeof m.reasoning_ms === 'number' && m.reasoning_ms > 0 ? { thinkingMs: m.reasoning_ms } : {};
    // Coding agent CLIs keep their thinking inline in <think> tags, with only its time saved apart.
    const wordsOnly = role === 'assistant' && m.words_only === true;
    const thought = reasoning ? { thinking: reasoning, plain: true, ...thoughtMs } : { ...thoughtMs, ...(wordsOnly ? { plain: true } : {}) };
    const uiBlocks = role === 'assistant' ? parsePersistedUiBlocks(m.ui_blocks) : undefined;
    const uiBlockTag = uiBlocks ? { uiBlocks } : {};

    if (role === 'user' && type === 'summary') {
      out.push({ kind: 'summary', content, ...seqTag });
    } else if (role === 'user' && type === 'image') {
      const artifact = safeArtifacts([m.artifact])?.[0];
      if (artifact?.mime_type.startsWith('image/')) {
        out.push({ kind: 'image', artifact: { ...artifact, origin: artifact.origin || 'uploaded' }, ...seqTag });
      }
    } else if (role === 'user' && type === 'text') {
      if (content.trim()) out.push({ kind: 'user', content, ...seqTag });
    } else if (role === 'user' && type === 'steer' && m.resumed) {
      // Not the person's words: a note that the turn carried on after a restart.
      out.push({ kind: 'system', content: tr('ui.transcript.pickedUpAfterRestart'), notice: true, ...seqTag });
    } else if (role === 'user' && type === 'steer') {
      // Sent while the agent was working; read between its steps.
      if (content.trim()) out.push({ kind: 'user', content, steered: true, ...seqTag });
    } else if (role === 'user' && (type === 'image_selection' || type === 'screenshot')) {
      // Internal selection bookkeeping and tool-turn screenshot refs are never transcript UI state.
    } else if (role === 'assistant' && type === 'tool_calls') {
      out.push({
        kind: 'tool_calls',
        content,
        name: m.name || undefined,
        ...thought,
        ...uiBlockTag,
        ...seqTag,
        tools: (m.tool_calls || []).map((tool) => {
          const result = tool.tool_call_id
            ? resultsById[tool.tool_call_id]
            : undefined;
          return {
            id: tool.tool_call_id || undefined,
            name: tool.name || 'tool',
            args: safeArgs(tool.arguments),
            result: result?.content,
            status: result?.status,
            artifacts: result?.artifacts,
            ...(result?.card ? { card: result.card } : {}),
            ...(result?.files ? { files: result.files } : {}),
            ...(result?.page ? { page: result.page } : {}),
            ...(result?.notices?.length ? { notices: result.notices } : {}),
            ...(result?.widgets?.length ? { widgets: result.widgets } : {}),
          };
        }),
      });
    } else if (role === 'assistant') {
      // A round that only thought (type 'thinking') has no words, only its thinking.
      if (content.trim() || reasoning || uiBlocks) out.push({ kind: 'assistant', content, name: m.name || undefined, ...thought, ...uiBlockTag, ...seqTag, ...(m.turn_error ? { failed: true } : {}) });
    } else if (role === 'tool') {
      if (!m.tool_call_id || !pairedResultIds.has(m.tool_call_id)) {
        out.push({ kind: 'tool_result', content, ...seqTag });
      }
    } else if (role === 'system' && type === 'turn_timing') {
      const tokens =
        m.prompt_tokens || m.completion_tokens
          ? `${(m.prompt_tokens ?? 0).toLocaleString(dateLocale())} → ${(m.completion_tokens ?? 0).toLocaleString(dateLocale())} tok`
          : undefined;
      const made = parseFileRefs(m.files);
      if (made) attachFiles(out, made, seq);
      out.push({ kind: 'timing', label: content || 'turn', tokens, ...seqTag });
      stampTurn(out, m);
    } else if (content.trim()) {
      out.push({ kind: 'system', content, ...seqTag });
    }
  }
  return out;
}

/** Extract the server sequence index from a sequence-keyed history message id, or null. */
export function historySeqOf(id: string): number | null {
  const match = /^hist-s(\d+)(?:-[a-z]+)?$/.exec(id);
  return match ? Number(match[1]) : null;
}

/** Reduce a transcript to the plain chat bubbles Home renders (drops tool
 *  chatter and timing rows so a restored thread looks like the live one). */
export function toChatMessages(
  entries: TranscriptEntry[],
  options: { speakers?: boolean } = {},
): ChatMessage[] {
  const out: ChatMessage[] = [];
  // Group chats label each reply with the agent who wrote it.
  const who = (name?: string) => (options.speakers && name ? { speaker: name } : {});
  const idFor = (e: TranscriptEntry, suffix = '') => (
    e.seq !== undefined ? `hist-s${e.seq}${suffix}` : `hist-${out.length}`
  );
  for (const e of entries) {
    if (e.kind === 'user') out.push({ id: idFor(e), role: 'user', content: e.content, ...(e.steered ? { steered: true } : {}), ...(e.at ? { timestamp: e.at } : {}) });
    else if (e.kind === 'image') {
      const last = out[out.length - 1];
      if (last?.role === 'user') {
        last.artifacts = [...(last.artifacts || []), e.artifact];
      } else {
        out.push({ id: idFor(e), role: 'user', content: '', artifacts: [e.artifact] });
      }
    }
    else if (e.kind === 'system' && e.notice) out.push({ id: idFor(e), role: 'system', content: e.content });
    else if (e.kind === 'assistant') {
      out.push({
        id: idFor(e),
        role: 'assistant',
        content: e.content,
        ...who(e.name),
        ...(e.at ? { timestamp: e.at } : {}),
        ...(e.durationMs !== undefined ? { durationMs: e.durationMs } : {}),
        ...(e.filesMade ? { filesMade: e.filesMade } : {}),
        ...(e.failed ? { failed: true } : {}),
        ...(e.thinking ? { thinking: e.thinking } : {}),
        ...(e.thinkingMs ? { thinkingMs: e.thinkingMs } : {}),
        ...(e.plain ? { plain: true } : {}),
        ...(e.uiBlocks ? { uiBlocks: e.uiBlocks } : {}),
      });
    }
    else if (e.kind === 'tool_calls') {
      // The assistant's preamble (if any) first, then the tools it invoked as a
      // chip row — matches how the live stream renders a tool round.
      if (e.content.trim() || e.thinking || e.uiBlocks) {
        out.push({
          id: idFor(e, '-p'), role: 'assistant', content: e.content, ...who(e.name),
          ...(e.thinking ? { thinking: e.thinking } : {}),
          ...(e.thinkingMs ? { thinkingMs: e.thinkingMs } : {}),
          ...(e.plain ? { plain: true } : {}),
          ...(e.uiBlocks ? { uiBlocks: e.uiBlocks } : {}),
        });
      }
      if (e.tools.length)
        out.push({
          id: idFor(e, '-t'),
          role: 'tool',
          ...who(e.name),
          content: '',
          tools: e.tools.map((t) => ({
            ...(t.id ? { id: t.id } : {}),
            name: t.name,
            status: t.status ?? 'error',
            params: t.args,
            result: t.result ?? undefined,
            artifacts: t.artifacts,
            ...(t.card ? { card: t.card } : {}),
            ...(t.files ? { files: t.files } : {}),
            ...(t.page ? { page: t.page } : {}),
            ...(t.notices?.length ? { notices: t.notices } : {}),
            ...(t.widgets?.length ? { widgets: t.widgets } : {}),
          })),
        });
    }
  }
  return out;
}

/** Session timestamps come in two shapes: "Tue Jul 03 2026 14:30:45" (the
 *  model's strftime default) and ISO ("2026-07-03T20:08:54"). */
export function parseSessionDate(s: string | null | undefined): Date | null {
  if (!s) return null;
  let d = new Date(s);
  if (isNaN(d.getTime())) d = new Date(s.replace(' ', 'T'));
  return isNaN(d.getTime()) ? null : d;
}

export function fmtDuration(startedAt?: string | null, completedAt?: string | null): string {
  const a = parseSessionDate(startedAt);
  const b = parseSessionDate(completedAt);
  if (!a || !b) return '';
  const secs = Math.max(0, Math.round((b.getTime() - a.getTime()) / 1000));
  if (secs < 60) return `${secs}s`;
  const mins = Math.floor(secs / 60);
  if (mins < 60) return `${mins}m ${secs % 60}s`;
  return `${Math.floor(mins / 60)}h ${String(mins % 60).padStart(2, '0')}m`;
}

export function fmtRelative(s: string | null | undefined): string {
  const d = parseSessionDate(s);
  if (!d) return '';
  const secs = Math.round((Date.now() - d.getTime()) / 1000);
  if (secs < 60) return tr('ui.time.justNow');
  if (secs < 3600) return tr('ui.time.mAgoShort', { n: Math.floor(secs / 60) });
  if (secs < 86400) return tr('ui.time.hAgoShort', { n: Math.floor(secs / 3600) });
  if (secs < 7 * 86400) return tr('ui.time.dAgoShort', { n: Math.floor(secs / 86400) });
  return d.toLocaleDateString(dateLocale());
}
