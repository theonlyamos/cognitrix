import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';
import { fmtTook } from '@/lib/messageTime';

/** The model's reasoning (the text inside its <think> tags), in order. */
export const thinkingText = (text: string) => {
  const parts: string[] = [];
  for (const m of text.matchAll(/<think>([\s\S]*?)(?:<\/think>|$)/g)) {
    if (m[1].trim()) parts.push(m[1].trim());
  }
  return parts.join('\n\n');
};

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
  if (plain || !content.includes('<think>')) return content;
  return content
    .replace(/<think>[\s\S]*?<\/think>/g, '')
    .replace(/<think>[\s\S]*$/, '')
    .replace(/^(?:[ \t]*\r?\n)+/, '')
    .trimEnd();
};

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
  const preview = live && !open ? latestThought(text) : '';
  return (
    <div className={cn('mb-2', className)}>
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="inline-flex min-h-11 items-center gap-2 text-[13px] text-fg-dim transition-colors hover:text-fg md:min-h-0"
        title={open ? tr('ui.chatMessageRow.hideThinking') : tr('ui.chatMessageRow.showThinking')}
      >
        {live ? (
          <span aria-hidden className="think-bars"><i /><i /><i /><i /></span>
        ) : (
          <svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><path d="M9 18h6M10 22h4M12 2a7 7 0 0 0-4 12.7V17h8v-2.3A7 7 0 0 0 12 2z" /></svg>
        )}
        <span className="tabular-nums">{label}</span>
        <svg aria-hidden="true" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" className={cn('transition-transform', open && 'rotate-90')}><path d="m9 18 6-6-6-6" /></svg>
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
