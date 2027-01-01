import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';
import { fmtTook } from '@/lib/messageTime';

interface ThinkRange {
  start: number;
  end: number;
  contentStart: number;
  contentEnd: number;
  closed: boolean;
}

const isOpenThinkAt = (text: string, idx: number) =>
  text[idx] === '<' && text.slice(idx, idx + 7).toLowerCase() === '<think>';

const isCloseThinkAt = (text: string, idx: number) =>
  text[idx] === '<' && text.slice(idx, idx + 8).toLowerCase() === '</think>';

/**
 * Find `<think>...</think>` ranges outside Markdown inline code spans and
 * fenced code blocks (both backtick and tilde fences, including unclosed fences
 * while streaming).
 */
export function findThinkRanges(text: string): ThinkRange[] {
  if (!/<think>/i.test(text)) return [];
  const ranges: ThinkRange[] = [];
  const n = text.length;
  let i = 0;
  let inThink = false;
  let thinkStart = -1;
  let contentStart = -1;

  while (i < n) {
    // 1. Fenced code block at start of line: ``` or ~~~
    if (i === 0 || text[i - 1] === '\n') {
      let k = i;
      while (k < n && (text[k] === ' ' || text[k] === '\t')) k += 1;
      const ch = text[k];
      if (ch === '`' || ch === '~') {
        let fenceLen = 0;
        while (k + fenceLen < n && text[k + fenceLen] === ch) fenceLen += 1;
        if (fenceLen >= 3) {
          let lineEnd = text.indexOf('\n', k + fenceLen);
          if (lineEnd === -1) lineEnd = n;
          const info = text.slice(k + fenceLen, lineEnd);
          // CommonMark: backtick fence info strings cannot contain backticks.
          if (ch === '~' || !info.includes('`')) {
            if (inThink) {
              // Inside <think>, only skip a fenced block if a matching closing
              // fence appears before closing </think> (case-insensitive).
              let foundClose = false;
              let pos = lineEnd < n ? lineEnd + 1 : n;
              if (!/<\/think>/i.test(info)) {
                while (pos < n) {
                  let nextNl = text.indexOf('\n', pos);
                  if (nextNl === -1) nextNl = n;
                  let c = pos;
                  while (c < nextNl && (text[c] === ' ' || text[c] === '\t')) c += 1;
                  let closeLen = 0;
                  while (c + closeLen < nextNl && text[c + closeLen] === ch) closeLen += 1;
                  if (closeLen >= fenceLen) {
                    let tail = c + closeLen;
                    while (tail < nextNl && (text[tail] === ' ' || text[tail] === '\t' || text[tail] === '\r')) tail += 1;
                    if (tail === nextNl) {
                      pos = nextNl < n ? nextNl + 1 : n;
                      foundClose = true;
                      break;
                    }
                  }
                  if (/<\/think>/i.test(text.slice(pos, nextNl))) {
                    break;
                  }
                  pos = nextNl < n ? nextNl + 1 : n;
                }
              }
              if (foundClose) {
                i = pos;
                continue;
              }
              // Unclosed fence or </think> came first: advance past the fence
              // marker only so </think> is never swallowed.
              i = k + fenceLen;
              continue;
            }
            let pos = lineEnd < n ? lineEnd + 1 : n;
            while (pos < n) {
              let nextNl = text.indexOf('\n', pos);
              if (nextNl === -1) nextNl = n;
              let c = pos;
              while (c < nextNl && (text[c] === ' ' || text[c] === '\t')) c += 1;
              let closeLen = 0;
              while (c + closeLen < nextNl && text[c + closeLen] === ch) closeLen += 1;
              if (closeLen >= fenceLen) {
                let tail = c + closeLen;
                while (tail < nextNl && (text[tail] === ' ' || text[tail] === '\t' || text[tail] === '\r')) tail += 1;
                if (tail === nextNl) {
                  pos = nextNl < n ? nextNl + 1 : n;
                  break;
                }
              }
              pos = nextNl < n ? nextNl + 1 : n;
            }
            i = pos;
            continue;
          }
        }
      }
    }

    // 2. Inline code span: `...` (matched run of N backticks, not crossing blank lines)
    if (text[i] === '`') {
      let tickLen = 0;
      while (i + tickLen < n && text[i + tickLen] === '`') tickLen += 1;
      let j = i + tickLen;
      let closedAt = -1;
      let sawNewline = false;
      while (j < n) {
        if (text[j] === '\n') {
          sawNewline = true;
          let blankCheck = j + 1;
          if (blankCheck < n && text[blankCheck] === '\r') blankCheck += 1;
          while (blankCheck < n && (text[blankCheck] === ' ' || text[blankCheck] === '\t')) blankCheck += 1;
          if (blankCheck < n && text[blankCheck] === '\n') break;
          j += 1;
          continue;
        }
        if (inThink && isCloseThinkAt(text, j)) {
          // Only allow an inline code span to contain </think> when it is
          // tightly quoted on the same line (e.g. `</think>` or `` `</think>` ``);
          // otherwise abort so a stray backtick cannot swallow a real </think>.
          if (!sawNewline) {
            let after = j + 8;
            while (after < n && (text[after] === ' ' || text[after] === '\t')) after += 1;
            if (tickLen > 1 && text[after] === '`') {
              let innerTicks = 0;
              while (after + innerTicks < n && text[after + innerTicks] === '`') innerTicks += 1;
              if (innerTicks < tickLen) {
                after += innerTicks;
                while (after < n && (text[after] === ' ' || text[after] === '\t')) after += 1;
              }
            }
            let closeLen = 0;
            while (after + closeLen < n && text[after + closeLen] === '`') closeLen += 1;
            if (closeLen === tickLen) {
              closedAt = after + closeLen;
            }
          }
          break;
        }
        if (text[j] === '`') {
          let closeLen = 0;
          while (j + closeLen < n && text[j + closeLen] === '`') closeLen += 1;
          if (closeLen === tickLen) {
            closedAt = j + closeLen;
            break;
          }
          j += closeLen;
          continue;
        }
        j += 1;
      }
      i = closedAt !== -1 ? closedAt : i + tickLen;
      continue;
    }

    // 3. Literal <think> / </think> outside code spans & fences
    if (text[i] === '<') {
      if (!inThink && isOpenThinkAt(text, i)) {
        inThink = true;
        thinkStart = i;
        contentStart = i + 7;
        i += 7;
        continue;
      }
      if (inThink && isCloseThinkAt(text, i)) {
        ranges.push({ start: thinkStart, end: i + 8, contentStart, contentEnd: i, closed: true });
        inThink = false;
        thinkStart = -1;
        contentStart = -1;
        i += 8;
        continue;
      }
    }

    i += 1;
  }

  if (inThink) {
    ranges.push({ start: thinkStart, end: n, contentStart, contentEnd: n, closed: false });
  }
  return ranges;
}

/** True when `text` currently has an open, unclosed `<think>` block outside code. */
export const hasOpenThinkBlock = (text: string) => {
  const ranges = findThinkRanges(text);
  return ranges.length > 0 && !ranges[ranges.length - 1].closed;
};

/** The model's reasoning (the text inside its <think> tags), in order. */
export const thinkingText = (text: string) => {
  const parts: string[] = [];
  for (const r of findThinkRanges(text)) {
    const inner = text.slice(r.contentStart, r.contentEnd).trim();
    if (inner) parts.push(inner);
  }
  return parts.join('\n\n');
};

/** Strip inline `<think>...</think>` reasoning (outside Markdown code spans and fences). */
export function stripInlineThinking(text: string): string {
  const ranges = findThinkRanges(text);
  if (!ranges.length) return text;
  let out = '';
  let cursor = 0;
  for (const r of ranges) {
    out += text.slice(cursor, r.start);
    cursor = r.end;
  }
  out += text.slice(cursor);
  return out.replace(/^(?:[ \t]*\r?\n)+/, '').trimEnd();
}

/** "14s", "2m 05s": how long the model thought, rounded to whole seconds. */
export const fmtThought = (ms: number) => (ms < 60_000 ? `${Math.max(1, Math.round(ms / 1000))}s` : fmtTook(ms));

/** A finished block's line: "Thought for 14s", or without a time "Thought it through". */
export const thoughtLabel = (ms?: number) =>
  ms !== undefined && ms > 0
    ? tr('ui.chatMessageRow.thoughtFor', { time: fmtThought(ms) })
    : tr('ui.chatMessageRow.thoughtProcess');

/** When each live thinking block started (by message and block), so a
 * view drawn again (Chill paging back, a stage closing) keeps counting from
 * the block's real start instead of from zero. */
const blockStarts = new Map<string, number>();

/**
 * Seconds counted up while the model is thinking, from when the block
 * (``key``: its message and block number) was first seen live. Only for the
 * live line: the finished "Thought for" time is the server's own.
 */
export function useThinkingClock(live: boolean, key: string) {
  const [ms, setMs] = useState(() => {
    const started = blockStarts.get(key);
    return live && started !== undefined ? Date.now() - started : 0;
  });
  useEffect(() => {
    if (!live) return;
    let started = blockStarts.get(key);
    if (started === undefined) {
      started = Date.now();
      blockStarts.set(key, started);
      // Only live blocks need one; keep the map small.
      if (blockStarts.size > 50) blockStarts.delete(blockStarts.keys().next().value as string);
    }
    const from = started;
    const tick = () => setMs(Date.now() - from);
    tick();
    const id = window.setInterval(tick, 1000);
    return () => window.clearInterval(id);
  }, [live, key]);
  return live ? ms : 0;
}

/**
 * A reply's words without its inline reasoning, as written: only the
 * reasoning and the blank lines after it go, so indented Markdown (code)
 * keeps its indent. Replies saved as words only come back untouched.
 */
export const answerWords = (content: string, plain?: boolean) => {
  if (plain || !/<think>/i.test(content)) return content;
  return stripInlineThinking(content);
};

const HEADLINE_MAX = 72;

const capHeadline = (s: string, max = HEADLINE_MAX) => {
  if (s.length <= max) return s;
  const slice = s.slice(0, max - 1);
  const lastSpace = slice.lastIndexOf(' ');
  const clipped = lastSpace >= Math.floor(max / 2) ? slice.slice(0, lastSpace) : slice;
  return `${clipped.trimEnd()}…`;
};

const stripMarkdownInline = (s: string) =>
  s
    .replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
    .replace(/`+([^`]*)`+/g, '$1')
    .replace(/\*\*|~~|\*/g, '')
    .replace(/(^|[^\p{L}\p{N}_])(__?)(?=\S)(.*?\S)\2(?=$|[^\p{L}\p{N}_])/gu, '$1$3')
    .replace(/\s+/g, ' ')
    .trim();

const stripFencedCode = (text: string) => {
  const lines = text.split('\n');
  const kept: string[] = [];
  let fenceChar: string | null = null;
  let fenceLen = 0;
  for (const line of lines) {
    if (fenceChar === null) {
      const m = line.match(/^[ \t]*(`{3,}|~{3,})(.*)$/);
      if (m && (m[1][0] === '~' || !m[2].includes('`'))) {
        fenceChar = m[1][0];
        fenceLen = m[1].length;
        continue;
      }
      kept.push(line);
    } else {
      const trimmed = line.trim();
      if (trimmed.length >= fenceLen && [...trimmed].every((c) => c === fenceChar)) {
        fenceChar = null;
        fenceLen = 0;
      }
    }
  }
  return kept.join('\n');
};

/**
 * A concise one-line gist of finished reasoning (Option 2A): extracts the
 * latest bold Markdown heading (`**...**`) inside reasoning, or falls back to
 * the first clean sentence (<= 72 chars, Markdown stripped).
 */
export function thinkingHeadline(text: string): string {
  if (!text || !text.trim()) return '';
  const body = stripFencedCode(text);
  // Prefer bold headings at line/paragraph starts (e.g. `**Checking auth**`).
  let latest = '';
  for (const m of body.matchAll(/(?:^|\n)[ \t]*(?:#{1,6}[ \t]+)?\*\*([^\n*]+?)\*\*/g)) {
    const clean = stripMarkdownInline(m[1]).replace(/:+$/, '').trim();
    if (clean) latest = clean;
  }
  if (!latest) {
    for (const m of body.matchAll(/\*\*([^\n*]+?)\*\*/g)) {
      const clean = stripMarkdownInline(m[1]).replace(/:+$/, '').trim();
      if (clean) latest = clean;
    }
  }
  if (latest) return capHeadline(latest);

  // Fall back to the first clean sentence with Markdown stripped.
  const firstLine = body
    .split('\n')
    .map((l) => l.replace(/^[ \t]*(?:#{1,6}[ \t]+|>[ \t]*|[-*+][ \t]+|\d+\.[ \t]+)/, '').trim())
    .find(Boolean);
  if (!firstLine) return '';
  const clean = stripMarkdownInline(firstLine);
  if (!clean) return '';
  const sent = clean.match(/^(.+?[.!?])(?:\s|$)/);
  return capHeadline(sent ? sent[1] : clean);
}

/** The live line: "Thinking…", then "Thinking · 8s" once a second has passed. */
export const thinkingLabel = (ms: number) =>
  ms >= 1000 ? tr('ui.chatMessageRow.thinkingFor', { time: fmtThought(ms) }) : tr('ui.home.thinking');

/** The newest bit of reasoning (its last line), for the live preview. */
export const latestThought = (text: string) => {
  const lines = text.split('\n').map((l) => l.trim()).filter(Boolean);
  const last = lines[lines.length - 1] ?? '';
  return last.length > 160 ? `…${last.slice(-160).replace(/^\S*\s/, '')}` : last;
};

/**
 * The model's reasoning, folded under one quiet line. While it is still
 * thinking the line shows the same moving bars as the wait before the first
 * word, counting up the seconds, with a faded preview of its latest
 * thought under it. The moment it
 * stops (even if tools run next) the preview folds away and the line says
 * how long it thought ("Thought for 14s"). Either way a press opens the
 * full text.
 */
export function ThinkingBlock({ text, live, ms, className, clockKey = '' }: { text: string; live: boolean; ms?: number; className?: string; clockKey?: string }) {
  const [open, setOpen] = useState(false);
  // The time comes from the server, so a page that joined mid-reply shows
  // the whole of it. A finished block never says "Thinking": without a time
  // (older saved replies) it says it thought it through.
  const counted = useThinkingClock(live, clockKey);
  const label = live ? thinkingLabel(counted) : thoughtLabel(ms);
  const headline = !live && !open ? thinkingHeadline(text) : '';
  const preview = live && !open ? latestThought(text) : '';
  return (
    <div className={cn('mb-2', className)}>
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="inline-flex min-h-11 max-w-full items-center gap-2 text-[13px] text-fg-dim transition-colors hover:text-fg md:min-h-0"
        title={open ? tr('ui.chatMessageRow.hideThinking') : tr('ui.chatMessageRow.showThinking')}
      >
        {live ? (
          <span aria-hidden className="think-bars flex-none"><i /><i /><i /><i /></span>
        ) : (
          <svg aria-hidden="true" className="flex-none" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><path d="M9 18h6M10 22h4M12 2a7 7 0 0 0-4 12.7V17h8v-2.3A7 7 0 0 0 12 2z" /></svg>
        )}
        <span className="flex-none tabular-nums">{label}</span>
        {headline && (
          <span aria-hidden="true" className="min-w-0 truncate font-normal text-fg-dim/80">
            · {headline}
          </span>
        )}
        <svg aria-hidden="true" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" className={cn('flex-none transition-transform', open && 'rotate-90')}><path d="m9 18 6-6-6-6" /></svg>
      </button>
      {preview && <ThoughtPreview text={preview} className="-mt-1 ml-[22px] max-w-[min(calc(100%-22px),34rem)] text-[12.5px] md:mt-1" />}
      {open && (
        <div className="mt-1.5 max-h-80 overflow-y-auto whitespace-pre-wrap break-words border-l-2 border-line pl-3 text-[13px] leading-relaxed text-fg-dim">
          {text}
        </div>
      )}
    </div>
  );
}

/**
 * One faded line of the latest thought. When it is too long for the line, the
 * newest words stay in view and the older start fades out on the left.
 */
export function ThoughtPreview({ text, className }: { text: string; className?: string }) {
  const ref = useRef<HTMLDivElement>(null);
  const [clipped, setClipped] = useState(false);
  useLayoutEffect(() => {
    const el = ref.current;
    // Overflow to the left isn't in scrollWidth: compare the words' own width.
    const words = el?.firstElementChild as HTMLElement | null;
    if (el && words) setClipped(words.offsetWidth > el.clientWidth + 1);
  }, [text]);
  return (
    <div
      ref={ref}
      aria-hidden
      data-thought-preview=""
      className={cn('flex w-fit justify-end overflow-hidden whitespace-nowrap text-fg-dim/80', clipped && 'think-preview', className)}
    >
      <span className="flex-none">{text}</span>
    </div>
  );
}
