import { memo, useMemo } from 'react';
import MarkdownMessage from '@/components/MarkdownMessage';

const OPEN_FENCE_BODY_RE = /^[ \t]*(`{3,}|~{3,})(.*)$/;
const CLOSE_FENCE_BODY_RE = /^[ \t]*(`{3,}|~{3,})[ \t]*$/;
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

export interface StreamingMessageProps {
  stableId: string;
  content: string;
  streaming: boolean;
  canOpenFile?: (path: string) => boolean;
  onOpenFile?: (path: string) => void;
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
  canOpenFile,
  onOpenFile,
}: StreamingMessageProps) {
  const blocks = useMemo(() => partitionMarkdownBlocks(content), [content]);

  if (blocks.length === 0 && !streaming) return null;

  const items = blocks.length > 0 ? blocks : [''];
  const lastIndex = items.length - 1;

  return (
    <>
      {items.map((block, index) => (
        <div
          key={`${stableId}:b:${index}`}
          data-streaming-block={index}
          className="first:[&>*:first-child]:mt-0 last:[&>*:last-child]:mb-0"
        >
          {block ? (
            <StreamingBlock
              content={block}
              canOpenFile={canOpenFile}
              onOpenFile={onOpenFile}
            />
          ) : null}
          {streaming && index === lastIndex && <span className="caret" />}
        </div>
      ))}
    </>
  );
});

export default StreamingMessage;
