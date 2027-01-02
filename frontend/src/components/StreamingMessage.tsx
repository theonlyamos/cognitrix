import { memo, useMemo } from 'react';
import MarkdownMessage from '@/components/MarkdownMessage';
import { VdomHost } from '@/components/ui-runtime/VdomHost';
import { uiBlockScope, type UiBlockState } from '@/lib/uiBlockParser';

const OPEN_FENCE_BODY_RE = /^[ \t]*(`{3,}|~{3,})(.*)$/;
const CLOSE_FENCE_BODY_RE = /^[ \t]*(`{3,}|~{3,})[ \t]*$/;
const UI_FENCE_OPEN_RE = /^[ ]{0,3}(`{3,})(.*)$/;
const UI_FENCE_CLOSE_RE = /^[ ]{0,3}(`+)[ \t]*$/;
const UI_FENCE_ATTR_RE = /([A-Za-z_][A-Za-z0-9_-]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"']+))/g;
const SAFE_BLOCK_ID_RE = /[^A-Za-z0-9_.:-]+/g;
const PARTIAL_CLOSING_BACKTICKS_RE = /^[ ]{0,3}`{1,2}$/;
const BLOCKQUOTE_PREFIX_RE = /^[ ]{0,3}>[ \t]?/;
const BLANK_LINE_RE = /^[ \t]*$/;
const LIST_ITEM_RE = /^[ ]{0,3}(?:[-*+]|\d{1,9}[.)])[ \t]/;
const ORDERED_LIST_ITEM_RE = /^[ ]{0,3}\d{1,9}([.)])[ \t]/;
const UNORDERED_LIST_ITEM_RE = /^[ ]{0,3}([-*+])[ \t]/;
const THEMATIC_BREAK_RE = /^[ ]{0,3}(?:(-[ \t]*){3,}|(\*[ \t]*){3,}|(_[ \t]*){3,})$/;
const INDENTED_CONTINUATION_RE = /^(?: {4}|\t)/;
const REF_OR_FOOTNOTE_DEF_RE = /^[ ]{0,3}\[[^\]]+\]:/;

function listMarkerKind(line: string): string | null {
  if (THEMATIC_BREAK_RE.test(line)) return null;
  const ordered = ORDERED_LIST_ITEM_RE.exec(line);
  if (ordered) return `ol:${ordered[1]}`;
  const unordered = UNORDERED_LIST_ITEM_RE.exec(line);
  if (unordered) return `ul:${unordered[1]}`;
  return null;
}

function stripBlockquotePrefix(line: string): { depth: number; rest: string } {
  let rest = line;
  let depth = 0;
  while (true) {
    const match = BLOCKQUOTE_PREFIX_RE.exec(rest);
    if (!match) break;
    depth += 1;
    rest = rest.slice(match[0].length);
  }
  return { depth, rest };
}

/**
 * Partition Markdown into stable top-level blocks separated by blank lines,
 * keeping fenced code blocks (``` / ~~~) — including indented/blockquote fences
 * and unclosed fences during streaming — and 4-space/tab list continuations
 * intact. Documents containing reference link or GFM footnote definitions
 * outside code fences are kept unified as a single block so references resolve.
 */
export function partitionMarkdownBlocks(content: string): string[] {
  if (!content) return [];
  const normalized = content.replace(/\r\n?/g, '\n');
  const lines = normalized.split('\n');

  // Pass 1: detect reference link or GFM footnote definitions outside fences.
  let scanFenceChar: '`' | '~' | null = null;
  let scanFenceLen = 0;
  let scanFenceQuoteDepth = 0;
  for (const line of lines) {
    const { depth: quoteDepth, rest } = stripBlockquotePrefix(line);
    if (scanFenceChar !== null) {
      if (scanFenceQuoteDepth > 0 && quoteDepth < scanFenceQuoteDepth) {
        scanFenceChar = null;
        scanFenceLen = 0;
        scanFenceQuoteDepth = 0;
      } else {
        const close = CLOSE_FENCE_BODY_RE.exec(rest);
        if (close && close[1][0] === scanFenceChar && close[1].length >= scanFenceLen) {
          scanFenceChar = null;
          scanFenceLen = 0;
          scanFenceQuoteDepth = 0;
        }
        continue;
      }
    }
    if (REF_OR_FOOTNOTE_DEF_RE.test(line)) {
      return [normalized];
    }
    const open = OPEN_FENCE_BODY_RE.exec(rest);
    if (open) {
      const marker = open[1];
      const info = open[2];
      const char = marker[0] as '`' | '~';
      if (char === '~' || !info.includes('`')) {
        scanFenceChar = char;
        scanFenceLen = marker.length;
        scanFenceQuoteDepth = quoteDepth;
      }
    }
  }

  // Pass 2: partition blocks while preserving fences and list continuations.
  const blocks: string[] = [];
  let current: string[] = [];
  let pendingBlanks: string[] = [];
  let fenceChar: '`' | '~' | null = null;
  let fenceLen = 0;
  let fenceQuoteDepth = 0;
  let activeListKind: string | null = null;

  const flush = () => {
    if (current.length > 0) {
      blocks.push(current.join('\n'));
      current = [];
    }
    activeListKind = null;
  };

  for (const line of lines) {
    const { depth: quoteDepth, rest } = stripBlockquotePrefix(line);

    if (fenceChar !== null) {
      if (fenceQuoteDepth > 0 && quoteDepth < fenceQuoteDepth) {
        // Blockquote ended; implicitly close the inner fence and handle `line` below.
        fenceChar = null;
        fenceLen = 0;
        fenceQuoteDepth = 0;
      } else {
        current.push(line);
        const close = CLOSE_FENCE_BODY_RE.exec(rest);
        if (close && close[1][0] === fenceChar && close[1].length >= fenceLen) {
          fenceChar = null;
          fenceLen = 0;
          fenceQuoteDepth = 0;
        }
        continue;
      }
    }

    if (BLANK_LINE_RE.test(line)) {
      if (current.length > 0) {
        pendingBlanks.push(line);
      }
      continue;
    }

    const lineListKind = listMarkerKind(line);
    if (pendingBlanks.length > 0) {
      const isListBlock = activeListKind !== null || current.some((l) => LIST_ITEM_RE.test(l));
      const isLooseListItem =
        activeListKind !== null && lineListKind !== null && lineListKind === activeListKind;
      const isContinuation =
        INDENTED_CONTINUATION_RE.test(line) ||
        (isListBlock && /^ {2,}/.test(line)) ||
        isLooseListItem;
      if (isContinuation) {
        current.push(...pendingBlanks);
      } else {
        flush();
      }
      pendingBlanks = [];
    }

    if (lineListKind !== null && activeListKind === null && !INDENTED_CONTINUATION_RE.test(line)) {
      activeListKind = lineListKind;
    }

    const open = OPEN_FENCE_BODY_RE.exec(rest);
    if (open) {
      const marker = open[1];
      const info = open[2];
      const char = marker[0] as '`' | '~';
      if (char === '~' || !info.includes('`')) {
        fenceChar = char;
        fenceLen = marker.length;
        fenceQuoteDepth = quoteDepth;
      }
    }

    current.push(line);
  }

  flush();
  return blocks;
}

export type StreamingSegment =
  | { kind: 'markdown'; content: string }
  | {
      kind: 'ui';
      blockId: string;
      generatedId?: true;
      title?: string;
      fenceBody: string;
      closed: boolean;
    };

function cleanFenceBlockId(raw: string | undefined): string {
  return (raw ?? '')
    .trim()
    .replace(SAFE_BLOCK_ID_RE, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 64);
}

function sanitizeFenceBlockId(raw: string | undefined, fallbackIndex: number): string {
  return cleanFenceBlockId(raw) || `ui-block-${fallbackIndex}`;
}

function parseUiFenceInfo(info: string): { isUi: boolean; requestedId?: string; title?: string } {
  const trimmed = info.trim();
  if (!trimmed) return { isUi: false };
  const spaceIdx = trimmed.search(/\s/);
  const first = spaceIdx === -1 ? trimmed : trimmed.slice(0, spaceIdx);
  const rest = spaceIdx === -1 ? '' : trimmed.slice(spaceIdx + 1);
  if (first.toLowerCase() !== 'cognitrix-ui') return { isUi: false };

  const attrs: Record<string, string> = {};
  UI_FENCE_ATTR_RE.lastIndex = 0;
  let match: RegExpExecArray | null;
  while ((match = UI_FENCE_ATTR_RE.exec(rest)) !== null) {
    const key = match[1].toLowerCase();
    const val = match[2] ?? match[3] ?? match[4] ?? '';
    attrs[key] = val;
  }
  return {
    isUi: true,
    requestedId: attrs.id,
    title: attrs.title?.trim() || undefined,
  };
}

/**
 * Partition streamed assistant Markdown into Markdown segments and fenced
 * ```` ```cognitrix-ui ```` live UI blocks (preserving unclosed streaming fences
 * and matching `cognitrix/ui_stream/parser.py` fence/ID allocation rules).
 */
export function partitionStreamingSegments(content: string): StreamingSegment[] {
  if (!content) return [];
  const normalized = content.replace(/\r\n?/g, '\n');
  const lines = normalized.split('\n');

  const segments: StreamingSegment[] = [];
  let mdLines: string[] = [];
  let normalFence: { char: '`' | '~'; len: number; quoteDepth: number } | null = null;
  let activeUi: {
    blockId: string;
    generatedId: boolean;
    title?: string;
    markerLen: number;
    bodyLines: string[];
  } | null = null;
  let blockCounter = 0;
  const usedBlockIds = new Set<string>();

  const allocateBlockId = (requested: string | undefined): { blockId: string; generatedId: boolean } => {
    blockCounter += 1;
    const base = sanitizeFenceBlockId(requested, blockCounter);
    let candidate = base;
    let suffix = 2;
    let suffixed = false;
    while (usedBlockIds.has(candidate)) {
      candidate = `${base.slice(0, 58)}-${suffix}`;
      suffix += 1;
      suffixed = true;
    }
    usedBlockIds.add(candidate);
    // Treat both unnamed fences and message-local collision-renamed explicit
    // IDs (e.g. a second `id="metrics"` becoming `metrics-2`) as non-canonical
    // so later tool rounds don't misalign against turn-wide server suffixes.
    const generatedId = cleanFenceBlockId(requested).length === 0 || suffixed;
    return { blockId: candidate, generatedId };
  };

  const flushMarkdown = () => {
    if (mdLines.length === 0) return;
    const mdText = mdLines.join('\n');
    mdLines = [];
    for (const block of partitionMarkdownBlocks(mdText)) {
      segments.push({ kind: 'markdown', content: block });
    }
  };

  for (const line of lines) {
    if (activeUi !== null) {
      const closeMatch = UI_FENCE_CLOSE_RE.exec(line);
      if (closeMatch && closeMatch[1].length >= activeUi.markerLen) {
        segments.push({
          kind: 'ui',
          blockId: activeUi.blockId,
          ...(activeUi.generatedId ? { generatedId: true } : {}),
          ...(activeUi.title ? { title: activeUi.title } : {}),
          fenceBody: activeUi.bodyLines.join('\n'),
          closed: true,
        });
        activeUi = null;
        continue;
      }
      activeUi.bodyLines.push(line);
      continue;
    }

    const { depth: quoteDepth, rest } = stripBlockquotePrefix(line);
    if (normalFence !== null) {
      if (normalFence.quoteDepth > 0 && quoteDepth < normalFence.quoteDepth) {
        normalFence = null;
      } else {
        mdLines.push(line);
        const close = CLOSE_FENCE_BODY_RE.exec(rest);
        if (close && close[1][0] === normalFence.char && close[1].length >= normalFence.len) {
          normalFence = null;
        }
        continue;
      }
    }

    const uiOpen = UI_FENCE_OPEN_RE.exec(line);
    if (uiOpen && !uiOpen[2].includes('`')) {
      const parsed = parseUiFenceInfo(uiOpen[2]);
      if (parsed.isUi) {
        flushMarkdown();
        const allocated = allocateBlockId(parsed.requestedId);
        activeUi = {
          blockId: allocated.blockId,
          generatedId: allocated.generatedId,
          title: parsed.title,
          markerLen: uiOpen[1].length,
          bodyLines: [],
        };
        continue;
      }
    }

    const open = OPEN_FENCE_BODY_RE.exec(rest);
    if (open) {
      const marker = open[1];
      const info = open[2];
      const char = marker[0] as '`' | '~';
      if (char === '~' || !info.includes('`')) {
        normalFence = { char, len: marker.length, quoteDepth };
      }
    }

    mdLines.push(line);
  }

  flushMarkdown();

  if (activeUi !== null) {
    const bodyLines = [...activeUi.bodyLines];
    if (bodyLines.length > 0 && PARTIAL_CLOSING_BACKTICKS_RE.test(bodyLines[bodyLines.length - 1])) {
      bodyLines.pop();
    }
    segments.push({
      kind: 'ui',
      blockId: activeUi.blockId,
      ...(activeUi.generatedId ? { generatedId: true } : {}),
      ...(activeUi.title ? { title: activeUi.title } : {}),
      fenceBody: bodyLines.join('\n'),
      closed: false,
    });
  }

  return segments;
}

export interface StreamingMessageProps {
  stableId: string;
  content: string;
  streaming: boolean;
  sessionId?: string;
  uiBlocks?: Record<string, UiBlockState>;
  canOpenFile?: (path: string) => boolean;
  onOpenFile?: (path: string) => void;
  onSendAction?: (message: string) => void;
  onOpenStage?: (blockId: string, title?: string, scope?: string) => void;
}

type UiSegment = Extract<StreamingSegment, { kind: 'ui' }>;

/**
 * Pair streamed `cognitrix-ui` fences with the server's canonical block
 * metadata. The server allocates block ids per *turn* (a second tool round's
 * first block is `ui-block-2`) while fences are numbered per message, so ids
 * are matched exactly first and the remaining fences then take the remaining
 * server blocks in order. Server blocks left over render on their own.
 */
export function matchUiSegmentsToServerBlocks(
  segments: StreamingSegment[],
  uiBlocks: Record<string, UiBlockState> | undefined,
): { matches: Map<UiSegment, UiBlockState>; unmatched: UiBlockState[] } {
  const matches = new Map<UiSegment, UiBlockState>();
  const serverBlocks = uiBlocks ? Object.values(uiBlocks) : [];
  if (serverBlocks.length === 0) return { matches, unmatched: [] };
  const uiSegments = segments.filter((s): s is UiSegment => s.kind === 'ui');
  const claimed = new Set<string>();
  // Only exact-match fences with non-colliding explicit author IDs; message-local
  // generated IDs (ui-block-1, ui-block-2, ...) and collision-renamed explicit IDs
  // (e.g. repeated `id="metrics"` -> `metrics-2`) can overlap with a later tool
  // round's server-assigned IDs (metrics-2, metrics-3) and must match in order.
  for (let segIdx = 0; segIdx < uiSegments.length; segIdx += 1) {
    const segment = uiSegments[segIdx];
    if (segment.generatedId) continue;
    const exact = uiBlocks?.[segment.blockId];
    if (!exact || claimed.has(exact.blockId)) continue;
    // Also guard against a later literal `id="metrics-2"` stealing an earlier
    // unmatched `id="metrics"` fence's turn-wide collision-renamed server block.
    const stolenFromEarlier = uiSegments.slice(0, segIdx).some((earlier) => {
      if (matches.has(earlier)) return false;
      const prefix = `${earlier.blockId.slice(0, 58)}-`;
      if (!exact.blockId.startsWith(prefix)) return false;
      return /^\d+$/.test(exact.blockId.slice(prefix.length));
    });
    if (stolenFromEarlier) continue;
    matches.set(segment, exact);
    claimed.add(exact.blockId);
  }
  const remaining = serverBlocks.filter((block) => !claimed.has(block.blockId));
  for (const segment of uiSegments) {
    if (matches.has(segment)) continue;
    const next = remaining.shift();
    if (!next) break;
    matches.set(segment, next);
    claimed.add(next.blockId);
  }
  return { matches, unmatched: serverBlocks.filter((block) => !claimed.has(block.blockId)) };
}

/** The server rejected this block: its raw fence source must never run. */
function isServerRejected(block: UiBlockState): boolean {
  return Boolean(block.fallbackReason?.trim()) || (block.complete && !block.source.trim());
}

// i18n-ignore
const REJECTED_BLOCK_REASON = 'Interactive view unavailable.';

/** The fallback reason to render with, set for every server-rejected block. */
function serverFallbackReason(block: UiBlockState | undefined): string | undefined {
  if (!block) return undefined;
  if (block.fallbackReason?.trim()) return block.fallbackReason;
  return isServerRejected(block) ? REJECTED_BLOCK_REASON : undefined;
}

const StreamingBlock = memo(function StreamingBlock({
  content,
  canOpenFile,
  onOpenFile,
}: {
  content: string;
  canOpenFile?: (path: string) => boolean;
  onOpenFile?: (path: string) => void;
}) {
  return (
    <MarkdownMessage
      content={content}
      canOpenFile={canOpenFile}
      onOpenFile={onOpenFile}
    />
  );
});

export const StreamingMessage = memo(function StreamingMessage({
  stableId,
  content,
  streaming,
  sessionId,
  uiBlocks,
  canOpenFile,
  onOpenFile,
  onSendAction,
  onOpenStage,
}: StreamingMessageProps) {
  const segments = useMemo(() => partitionStreamingSegments(content), [content]);
  const { matches: serverMatches, unmatched: unmatchedBlocks } = useMemo(
    () => matchUiSegmentsToServerBlocks(segments, uiBlocks),
    [segments, uiBlocks],
  );

  if (segments.length === 0 && unmatchedBlocks.length === 0 && !streaming) return null;

  if (segments.length === 0 && unmatchedBlocks.length === 0) {
    return (
      <div
        key={`${stableId}:b:0`}
        data-streaming-block={0}
        className="first:[&>*:first-child]:mt-0 last:[&>*:last-child]:mb-0"
      >
        <span className="caret" />
      </div>
    );
  }

  const renderItems: Array<
    | { kind: 'segment'; segment: StreamingSegment; isLastMarkdown: boolean }
    | { kind: 'unmatched-ui'; block: UiBlockState }
  > = [];
  const lastIndex = segments.length - 1;
  for (let i = 0; i < segments.length; i += 1) {
    renderItems.push({
      kind: 'segment',
      segment: segments[i],
      isLastMarkdown: i === lastIndex && unmatchedBlocks.length === 0,
    });
  }
  for (const block of unmatchedBlocks) {
    renderItems.push({ kind: 'unmatched-ui', block });
  }

  let mdIndex = 0;

  return (
    <>
      {renderItems.map((item) => {
        if (item.kind === 'unmatched-ui') {
          const block = item.block;
          return (
            <div
              key={`${stableId}:ui:${block.blockId}`}
              data-streaming-ui-block={block.blockId}
              className="my-2.5 first:mt-0 last:mb-0"
            >
              <VdomHost
                sessionId={sessionId}
                blockId={block.blockId}
                scope={uiBlockScope(block, stableId)}
                title={block.title}
                source={block.source}
                rev={block.rev > 0 ? block.rev : undefined}
                complete={block.complete || !streaming}
                hydrations={block.hydrations}
                fallbackMarkdown={block.fallbackMarkdown}
                fallbackReason={serverFallbackReason(block)}
                layoutMode="inline"
                onSendAction={onSendAction}
                onOpenStage={onOpenStage}
              />
            </div>
          );
        }

        const { segment, isLastMarkdown } = item;
        if (segment.kind === 'ui') {
          const live = serverMatches.get(segment);
          // Once the server has spoken for a block, its metadata wins: a
          // rejected block never runs the raw fence body. Before any server
          // patch arrives the fence streams as a live preview.
          const hasServerPatch = Boolean(live && (live.rev > 0 || live.complete || isServerRejected(live)));
          const effectiveSource = hasServerPatch ? live!.source : segment.fenceBody;
          // Once server metadata supplies the source, wait for the server's
          // complete flag (or stream end) rather than the raw closing fence so
          // an intermediate patch with a deferred streaming error isn't faulted
          // before the final valid patch arrives.
          const effectiveComplete = hasServerPatch
            ? Boolean(live?.complete) || !streaming
            : !streaming || segment.closed;
          const hostBlockId = live?.blockId ?? segment.blockId;
          return (
            <div
              key={`${stableId}:ui:${segment.blockId}`}
              data-streaming-ui-block={hostBlockId}
              className="my-2.5 first:mt-0 last:mb-0"
            >
              <VdomHost
                sessionId={sessionId}
                blockId={hostBlockId}
                scope={uiBlockScope(live, stableId)}
                title={live?.title ?? segment.title}
                source={effectiveSource}
                rev={live?.rev && live.rev > 0 ? live.rev : undefined}
                complete={effectiveComplete}
                hydrations={live?.hydrations}
                fallbackMarkdown={live?.fallbackMarkdown}
                fallbackReason={serverFallbackReason(live)}
                layoutMode="inline"
                onSendAction={onSendAction}
                onOpenStage={onOpenStage}
              />
            </div>
          );
        }

        const currentMdIndex = mdIndex;
        mdIndex += 1;
        return (
          <div
            key={`${stableId}:b:${currentMdIndex}`}
            data-streaming-block={currentMdIndex}
            className="first:[&>*:first-child]:mt-0 last:[&>*:last-child]:mb-0"
          >
            {segment.content ? (
              <StreamingBlock
                content={segment.content}
                canOpenFile={canOpenFile}
                onOpenFile={onOpenFile}
              />
            ) : null}
            {streaming && isLastMarkdown && <span className="caret" />}
          </div>
        );
      })}
    </>
  );
});

export default StreamingMessage;
