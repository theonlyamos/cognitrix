import { splitPage } from '@/lib/pageContent';
/**
 * Select text in an agent's reply and press Reply: the selection goes into
 * the next message as a quote, so the agent knows which part is meant.
 *
 * A quote travels as a Markdown blockquote at the top of the message
 * ("> picked text", a blank line, then what the person typed). Models read
 * that as "about this part"; the chat shows it as a quote above the words.
 */

/** Longest quote kept, so a select-all doesn't paste a whole reply back. */
export const MAX_QUOTE_CHARS = 2000;

export interface LineRange {
  start: number;
  end: number;
}

export interface SelectionReading {
  text: string;
  rect: DOMRect;
  box: DOMRect;
}

function normalizeQuote(text: string): string {
  return text.replace(/\r\n?/g, '\n').replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
}

/** Tidy picked text: trim, collapse runs of blank lines, cap the length. */
export function cleanQuote(text: string): string {
  const tidy = normalizeQuote(text);
  return tidy.length > MAX_QUOTE_CHARS ? `${tidy.slice(0, MAX_QUOTE_CHARS).trimEnd()}…` : tidy;
}

/** Format a quote picked from a file preview with filename and optional line range. */
export function formatFileQuote(
  text: string,
  fileName: string,
  lines?: LineRange | null,
): string {
  const body = normalizeQuote(text);
  if (!body) return '';
  const cleanName = fileName.trim();
  if (!cleanName) return cleanQuote(body);
  const range = lines && lines.start > 0
    ? (lines.end > lines.start ? `L${lines.start}-L${lines.end}` : `L${lines.start}`)
    : '';
  const header = range ? `${cleanName}:${range}` : cleanName;
  return cleanQuote(`${header}\n${body}`);
}

/** The message as sent: each quote as a blockquote, then the person's words. */
export function withQuotes(text: string, quotes: string[]): string {
  const blocks = quotes.map(cleanQuote).filter(Boolean)
    .map((q) => q.split('\n').map((line) => (line ? `> ${line}` : '>')).join('\n'));
  if (!blocks.length) return text;
  return [...blocks, text].filter(Boolean).join('\n\n');
}

/** Split a sent message back into its leading quotes and the rest. */
export function splitQuotes(content: string): { quotes: string[]; text: string } {
  const quotes: string[] = [];
  const paragraphs = content.split(/\n[ \t]*\n/);
  let i = 0;
  for (; i < paragraphs.length; i += 1) {
    const lines = paragraphs[i].split('\n');
    if (!lines.every((line) => /^>( |$)/.test(line))) break;
    quotes.push(lines.map((line) => line.replace(/^> ?/, '')).join('\n'));
  }
  if (!quotes.length) return { quotes, text: content };
  return { quotes, text: paragraphs.slice(i).join('\n\n') };
}

/** The reply text the selection sits in, or null when it isn't one. */
export function replySourceOf(node: Node | null): HTMLElement | null {
  const el = node instanceof HTMLElement ? node : node?.parentElement ?? null;
  return el?.closest<HTMLElement>('[data-reply-source]') ?? null;
}

/** The file preview container a selection sits in, or null when outside. */
export function fileQuoteSourceOf(node: Node | null, container?: HTMLElement | null): HTMLElement | null {
  if (!node || (container && !container.contains(node))) return null;
  const el = node instanceof HTMLElement ? node : node.parentElement;
  const source = el?.closest<HTMLElement>('[data-file-quote-source]') ?? null;
  if (!source || (container && !container.contains(source))) return null;
  return source;
}

function lineElementForBoundary(node: Node, offset: number, source: HTMLElement, isEnd: boolean): HTMLElement | null {
  if (node instanceof HTMLElement) {
    const direct = node.closest<HTMLElement>('[data-file-line]');
    if (direct && source.contains(direct)) return direct;
    if (node.childNodes.length > 0) {
      const idx = isEnd
        ? Math.max(0, Math.min(offset - 1, node.childNodes.length - 1))
        : Math.max(0, Math.min(offset, node.childNodes.length - 1));
      const child = node.childNodes[idx];
      if (child instanceof HTMLElement) {
        const match = child.closest<HTMLElement>('[data-file-line]') ?? child.querySelector<HTMLElement>('[data-file-line]');
        if (match && source.contains(match)) return match;
      }
    }
    return null;
  }
  const el = node.parentElement?.closest<HTMLElement>('[data-file-line]') ?? null;
  return el && source.contains(el) ? el : null;
}

/** Resolve 1-based line numbers for a selection inside a numbered file preview. */
export function selectionLineRange(range: Range, source: HTMLElement): LineRange | null {
  const startEl = lineElementForBoundary(range.startContainer, range.startOffset, source, false);
  let endEl = lineElementForBoundary(range.endContainer, range.endOffset, source, true);
  if (!startEl || !endEl) return null;

  // Triple-clicking or dragging to the very start of the next line leaves
  // endOffset at 0 on that line with zero characters selected inside it.
  if (endEl !== startEl && range.endOffset === 0 && endEl.contains(range.endContainer)) {
    const probe = document.createRange();
    probe.setStart(endEl, 0);
    probe.setEnd(range.endContainer, range.endOffset);
    if (probe.toString() === '') {
      const prev = endEl.previousElementSibling?.closest<HTMLElement>('[data-file-line]') ?? null;
      if (prev && source.contains(prev)) endEl = prev;
    }
  }

  const start = Number(startEl.getAttribute('data-file-line'));
  const end = Number(endEl.getAttribute('data-file-line'));
  if (!Number.isInteger(start) || !Number.isInteger(end) || start < 1 || end < 1) return null;
  return { start: Math.min(start, end), end: Math.max(start, end) };
}

function extractLineRangeText(range: Range, source: HTMLElement, lines: LineRange): string {
  const rows = Array.from(source.querySelectorAll<HTMLElement>('[data-file-line]'));
  const picked: string[] = [];
  for (const row of rows) {
    const num = Number(row.getAttribute('data-file-line'));
    if (num < lines.start || num > lines.end) continue;
    const textHost = row.querySelector<HTMLElement>('[data-file-line-text]') ?? row;
    const slice = document.createRange();
    slice.selectNodeContents(textHost);
    if (textHost.contains(range.startContainer)) {
      slice.setStart(range.startContainer, range.startOffset);
    }
    if (textHost.contains(range.endContainer)) {
      slice.setEnd(range.endContainer, range.endOffset);
    }
    picked.push(slice.toString());
  }
  return picked.join('\n');
}

/** Read the current selection if it belongs to a FileViewer text/code/markdown preview. */
export function readFileQuoteSelection(container: HTMLElement | null): SelectionReading | null {
  if (!container || typeof window === 'undefined') return null;
  const sel = window.getSelection();
  if (!sel || sel.isCollapsed || sel.rangeCount === 0) return null;
  const anchorSource = fileQuoteSourceOf(sel.anchorNode, container);
  const focusSource = fileQuoteSourceOf(sel.focusNode, container);
  if (!anchorSource || anchorSource !== focusSource) return null;
  const range = sel.getRangeAt(0);
  const fileName = anchorSource.getAttribute('data-file-name') || '';
  const lineRange = selectionLineRange(range, anchorSource);
  const raw = lineRange && lineRange.end > lineRange.start
    ? extractLineRangeText(range, anchorSource, lineRange)
    : sel.toString();
  const text = formatFileQuote(raw, fileName, lineRange);
  if (!text) return null;
  const rects = Array.from(range.getClientRects?.() ?? []).filter((r) => r.width > 0 || r.height > 0);
  const box = range.getBoundingClientRect?.() ?? new DOMRect();
  return { text, rect: rects[0] ?? box, box };
}

/** A one-line label for a sent message: its words, or the quote when it has none. */
export function askLabel(content: string): string {
  const { quotes, text } = splitQuotes(splitPage(content).text);
  if (text.trim()) return text;
  return quotes.length ? `“${quotes[0]}”` : ''; // i18n-ignore
}
