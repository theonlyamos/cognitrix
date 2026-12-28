import { useEffect, useMemo, useRef, useState } from 'react';
import { Check, Columns2, Rows2, UnfoldVertical } from 'lucide-react';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

export interface CardDiffProps {
  title?: string;
  before: string;
  after: string;
  beforeLabel?: string;
  afterLabel?: string;
  language?: string;
  layout?: 'auto' | 'unified' | 'split';
  collapseUnchanged?: boolean;
}

const MAX_LINES_PER_SIDE = 500;
const CONTEXT_LINES = 3;
const SPLIT_BREAKPOINT_PX = 680;

type DiffOp = 'equal' | 'add' | 'remove';

interface DiffLine {
  op: DiffOp;
  text: string;
  oldNum: number | null;
  newNum: number | null;
}

type DiffChunk =
  | { kind: 'lines'; lines: DiffLine[] }
  | { kind: 'collapsed'; id: number; lines: DiffLine[] };

interface SplitRow {
  left: DiffLine | null;
  right: DiffLine | null;
}

function splitLines(text: string): string[] {
  if (text.length === 0) return [];
  return text.replace(/\r\n/g, '\n').split('\n');
}

/** Bounded LCS line diff (<=500 lines/side), trimming common prefix/suffix first. */
function computeLineDiff(beforeText: string, afterText: string): {
  lines: DiffLine[];
  added: number;
  removed: number;
  truncated: boolean;
  totalBefore: number;
  totalAfter: number;
} {
  const rawA = splitLines(beforeText);
  const rawB = splitLines(afterText);
  const truncated = rawA.length > MAX_LINES_PER_SIDE || rawB.length > MAX_LINES_PER_SIDE;
  const a = truncated ? rawA.slice(0, MAX_LINES_PER_SIDE) : rawA;
  const b = truncated ? rawB.slice(0, MAX_LINES_PER_SIDE) : rawB;

  let prefix = 0;
  const minLen = Math.min(a.length, b.length);
  while (prefix < minLen && a[prefix] === b[prefix]) prefix += 1;

  let suffix = 0;
  while (
    suffix < minLen - prefix &&
    a[a.length - 1 - suffix] === b[b.length - 1 - suffix]
  ) {
    suffix += 1;
  }

  const midA = a.slice(prefix, a.length - suffix);
  const midB = b.slice(prefix, b.length - suffix);
  const m = midA.length;
  const n = midB.length;

  const lines: DiffLine[] = [];
  let oldNum = 1;
  let newNum = 1;

  for (let i = 0; i < prefix; i += 1) {
    lines.push({ op: 'equal', text: a[i], oldNum: oldNum++, newNum: newNum++ });
  }

  let added = 0;
  let removed = 0;

  if (m === 0 && n > 0) {
    for (let j = 0; j < n; j += 1) {
      lines.push({ op: 'add', text: midB[j], oldNum: null, newNum: newNum++ });
      added += 1;
    }
  } else if (n === 0 && m > 0) {
    for (let i = 0; i < m; i += 1) {
      lines.push({ op: 'remove', text: midA[i], oldNum: oldNum++, newNum: null });
      removed += 1;
    }
  } else if (m > 0 && n > 0) {
    const stride = n + 1;
    const dp = new Int32Array((m + 1) * stride);
    for (let i = m - 1; i >= 0; i -= 1) {
      const rowOffset = i * stride;
      const nextOffset = (i + 1) * stride;
      for (let j = n - 1; j >= 0; j -= 1) {
        if (midA[i] === midB[j]) {
          dp[rowOffset + j] = dp[nextOffset + j + 1] + 1;
        } else {
          const down = dp[nextOffset + j];
          const right = dp[rowOffset + j + 1];
          dp[rowOffset + j] = down >= right ? down : right;
        }
      }
    }

    let i = 0;
    let j = 0;
    while (i < m && j < n) {
      if (midA[i] === midB[j]) {
        lines.push({ op: 'equal', text: midA[i], oldNum: oldNum++, newNum: newNum++ });
        i += 1;
        j += 1;
      } else if (dp[(i + 1) * stride + j] >= dp[i * stride + j + 1]) {
        lines.push({ op: 'remove', text: midA[i], oldNum: oldNum++, newNum: null });
        removed += 1;
        i += 1;
      } else {
        lines.push({ op: 'add', text: midB[j], oldNum: null, newNum: newNum++ });
        added += 1;
        j += 1;
      }
    }
    while (i < m) {
      lines.push({ op: 'remove', text: midA[i], oldNum: oldNum++, newNum: null });
      removed += 1;
      i += 1;
    }
    while (j < n) {
      lines.push({ op: 'add', text: midB[j], oldNum: null, newNum: newNum++ });
      added += 1;
      j += 1;
    }
  }

  for (let i = a.length - suffix; i < a.length; i += 1) {
    lines.push({ op: 'equal', text: a[i], oldNum: oldNum++, newNum: newNum++ });
  }

  return { lines, added, removed, truncated, totalBefore: rawA.length, totalAfter: rawB.length };
}

function buildChunks(lines: DiffLine[], collapseUnchanged: boolean): DiffChunk[] {
  if (!collapseUnchanged || lines.length === 0) {
    return [{ kind: 'lines', lines }];
  }

  const changedIndices: number[] = [];
  lines.forEach((line, idx) => {
    if (line.op !== 'equal') changedIndices.push(idx);
  });
  if (changedIndices.length === 0) {
    return [{ kind: 'lines', lines }];
  }

  const visible = new Array<boolean>(lines.length).fill(false);
  for (const idx of changedIndices) {
    const start = Math.max(0, idx - CONTEXT_LINES);
    const end = Math.min(lines.length - 1, idx + CONTEXT_LINES);
    for (let k = start; k <= end; k += 1) visible[k] = true;
  }

  const chunks: DiffChunk[] = [];
  let collapsedId = 0;
  let i = 0;
  while (i < lines.length) {
    if (visible[i]) {
      const start = i;
      while (i < lines.length && visible[i]) i += 1;
      chunks.push({ kind: 'lines', lines: lines.slice(start, i) });
    } else {
      const start = i;
      while (i < lines.length && !visible[i]) i += 1;
      const hidden = lines.slice(start, i);
      if (hidden.length <= 2) {
        chunks.push({ kind: 'lines', lines: hidden });
      } else {
        chunks.push({ kind: 'collapsed', id: collapsedId++, lines: hidden });
      }
    }
  }
  return chunks;
}

function toSplitRows(lines: DiffLine[]): SplitRow[] {
  const rows: SplitRow[] = [];
  let i = 0;
  while (i < lines.length) {
    if (lines[i].op === 'equal') {
      rows.push({ left: lines[i], right: lines[i] });
      i += 1;
      continue;
    }
    const removed: DiffLine[] = [];
    const added: DiffLine[] = [];
    while (i < lines.length && lines[i].op !== 'equal') {
      if (lines[i].op === 'remove') removed.push(lines[i]);
      else added.push(lines[i]);
      i += 1;
    }
    const maxLen = Math.max(removed.length, added.length);
    for (let k = 0; k < maxLen; k += 1) {
      rows.push({ left: removed[k] ?? null, right: added[k] ?? null });
    }
  }
  return rows;
}

const lineNumCell = 'w-10 select-none px-1.5 text-right align-top text-[11px] tabular-nums text-fg-dim';
const rowTint = (op: DiffOp) => (op === 'add' ? 'bg-ok/10' : op === 'remove' ? 'bg-danger/10' : '');

export function CardDiff({
  title,
  before,
  after,
  beforeLabel = 'Before',
  afterLabel = 'After',
  language,
  layout = 'auto',
  collapseUnchanged = true,
}: CardDiffProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const [containerWidth, setContainerWidth] = useState<number>(0);
  const [expandedHunks, setExpandedHunks] = useState<ReadonlySet<number>>(() => new Set());

  useEffect(() => {
    setExpandedHunks(new Set());
  }, [before, after, collapseUnchanged]);

  useEffect(() => {
    if (layout !== 'auto') return undefined;
    const el = containerRef.current;
    if (!el) return undefined;

    const measure = () => {
      const w = el.getBoundingClientRect?.().width || el.clientWidth || 0;
      setContainerWidth(w);
    };
    measure();

    if (typeof ResizeObserver === 'undefined') return undefined;
    const ro = new ResizeObserver((entries) => {
      const width = entries[0]?.contentRect?.width;
      if (typeof width === 'number') setContainerWidth(width);
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, [layout]);

  const diff = useMemo(() => computeLineDiff(before, after), [before, after]);
  const chunks = useMemo(() => buildChunks(diff.lines, collapseUnchanged), [diff.lines, collapseUnchanged]);

  const identical = before === after || (diff.added === 0 && diff.removed === 0 && !diff.truncated);
  const resolvedLayout: 'unified' | 'split' =
    layout === 'auto' ? (containerWidth >= SPLIT_BREAKPOINT_PX ? 'split' : 'unified') : layout;

  const expandChunk = (id: number) => {
    setExpandedHunks((prev) => {
      const next = new Set(prev);
      next.add(id);
      return next;
    });
  };

  return (
    <div
      ref={containerRef}
      data-diff-layout={resolvedLayout}
      className="overflow-hidden rounded-md border border-line bg-panel text-fg"
    >
      <div className="flex flex-wrap items-center gap-2 border-b border-line bg-panel-2/60 px-3 py-2 text-[12px]">
        <span className="inline-flex items-center gap-1.5 font-medium text-fg">
          {resolvedLayout === 'split' ? (
            <Columns2 className="h-3.5 w-3.5 text-fg-dim" aria-hidden="true" />
          ) : (
            <Rows2 className="h-3.5 w-3.5 text-fg-dim" aria-hidden="true" />
          )}
          {title || `${beforeLabel} → ${afterLabel}`}
        </span>
        {language && (
          <span className="rounded border border-line bg-panel px-1.5 py-0.5 font-mono text-[10px] uppercase tracking-[0.08em] text-fg-dim">
            {language}
          </span>
        )}
        <span className="ml-auto inline-flex items-center gap-2 font-mono text-[11.5px] tabular-nums">
          {diff.added > 0 && (
            <span className="text-[var(--ok-ink,var(--ok))]">
              <span aria-hidden="true">+</span>
              {diff.added}
              <span className="sr-only">{' '}{tr('ui.cards.primitives.cardDiff.additions')}</span>
            </span>
          )}
          {diff.removed > 0 && (
            <span className="text-danger-ink">
              <span aria-hidden="true">-</span>
              {diff.removed}
              <span className="sr-only">{' '}{tr('ui.cards.primitives.cardDiff.removals')}</span>
            </span>
          )}
        </span>
      </div>

      {diff.truncated && !identical && (
        <div className="border-b border-line bg-warn/10 px-3 py-1.5 font-mono text-[11px] text-warn-ink">
          {tr('ui.cards.primitives.cardDiff.showingFirstMaxLinesPer', { MAX_LINES_PER_SIDE, totalBefore: diff.totalBefore, totalAfter: diff.totalAfter })}
        </div>
      )}

      {identical ? (
        <div className="flex items-center gap-2 px-3 py-3 text-[13px] text-fg-dim">
          <Check className="h-4 w-4 text-[var(--ok-ink,var(--ok))]" aria-hidden="true" />
          <span>{tr('ui.cards.primitives.cardDiff.noDifferences')}</span>
        </div>
      ) : resolvedLayout === 'split' ? (
        <div className="overflow-x-auto">
          <table className="w-full table-fixed border-collapse font-mono text-[12px] leading-[1.6]">
            <colgroup>
              <col className="w-10" />
              <col className="w-5" />
              <col />
              <col className="w-10" />
              <col className="w-5" />
              <col />
            </colgroup>
            <thead>
              <tr className="border-b border-line bg-panel-2/40 text-left font-sans text-[11px] font-medium text-fg-dim">
                <th colSpan={3} className="px-2.5 py-1.5">{beforeLabel}</th>
                <th colSpan={3} className="border-l border-line px-2.5 py-1.5">{afterLabel}</th>
              </tr>
            </thead>
            <tbody>
              {chunks.map((chunk, ci) => {
                if (chunk.kind === 'collapsed' && !expandedHunks.has(chunk.id)) {
                  return (
                    <tr key={`c-${ci}`} className="border-y border-line bg-panel-2/50">
                      <td colSpan={6} className="p-0">
                        <button
                          type="button"
                          onClick={() => expandChunk(chunk.id)}
                          className="flex min-h-11 w-full items-center justify-center gap-1.5 px-3 py-1 font-sans text-[11.5px] text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg motion-reduce:transition-none md:min-h-9"
                        >
                          <UnfoldVertical className="h-3.5 w-3.5" aria-hidden="true" />
                          {tr('ui.cards.primitives.cardDiff.showLengthUnchangedLines', { length: chunk.lines.length })}
                        </button>
                      </td>
                    </tr>
                  );
                }
                const rows = toSplitRows(chunk.lines);
                return rows.map((row, ri) => (
                  <tr key={`${ci}-${ri}`}>
                    <td className={cn(lineNumCell, row.left ? rowTint(row.left.op) : 'bg-panel-2/50')}>
                      {row.left?.oldNum ?? ''}
                    </td>
                    <td
                      className={cn(
                        'select-none text-center align-top',
                        row.left ? rowTint(row.left.op) : 'bg-panel-2/50',
                        row.left?.op === 'remove' ? 'text-danger-ink' : 'text-fg-dim',
                      )}
                    >
                      {row.left?.op === 'remove' ? (
                        <>
                          <span aria-hidden="true">-</span>
                          <span className="sr-only">{tr('ui.cards.primitives.cardDiff.removed')}</span>
                        </>
                      ) : (
                        ''
                      )}
                    </td>
                    <td
                      className={cn(
                        'whitespace-pre-wrap break-all pr-2',
                        row.left ? rowTint(row.left.op) : 'bg-panel-2/50',
                      )}
                    >
                      {row.left ? row.left.text || ' ' : ''}
                    </td>

                    <td className={cn(lineNumCell, 'border-l border-line', row.right ? rowTint(row.right.op) : 'bg-panel-2/50')}>
                      {row.right?.newNum ?? ''}
                    </td>
                    <td
                      className={cn(
                        'select-none text-center align-top',
                        row.right ? rowTint(row.right.op) : 'bg-panel-2/50',
                        row.right?.op === 'add' ? 'text-[var(--ok-ink,var(--ok))]' : 'text-fg-dim',
                      )}
                    >
                      {row.right?.op === 'add' ? (
                        <>
                          <span aria-hidden="true">+</span>
                          <span className="sr-only">{tr('ui.cards.primitives.cardDiff.added')}</span>
                        </>
                      ) : (
                        ''
                      )}
                    </td>
                    <td
                      className={cn(
                        'whitespace-pre-wrap break-all pr-2',
                        row.right ? rowTint(row.right.op) : 'bg-panel-2/50',
                      )}
                    >
                      {row.right ? row.right.text || ' ' : ''}
                    </td>
                  </tr>
                ));
              })}
            </tbody>
          </table>
        </div>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full table-fixed border-collapse font-mono text-[12px] leading-[1.6]">
            <colgroup>
              <col className="w-10" />
              <col className="w-10" />
              <col className="w-5" />
              <col />
            </colgroup>
            <tbody>
              {chunks.map((chunk, ci) => {
                if (chunk.kind === 'collapsed' && !expandedHunks.has(chunk.id)) {
                  return (
                    <tr key={`c-${ci}`} className="border-y border-line bg-panel-2/50">
                      <td colSpan={4} className="p-0">
                        <button
                          type="button"
                          onClick={() => expandChunk(chunk.id)}
                          className="flex min-h-11 w-full items-center justify-center gap-1.5 px-3 py-1 font-sans text-[11.5px] text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg motion-reduce:transition-none md:min-h-9"
                        >
                          <UnfoldVertical className="h-3.5 w-3.5" aria-hidden="true" />
                          {tr('ui.cards.primitives.cardDiff.showLengthUnchangedLines', { length: chunk.lines.length })}
                        </button>
                      </td>
                    </tr>
                  );
                }
                return chunk.lines.map((line, li) => (
                  <tr key={`${ci}-${li}`} className={rowTint(line.op)}>
                    <td className={lineNumCell}>{line.oldNum ?? ''}</td>
                    <td className={lineNumCell}>{line.newNum ?? ''}</td>
                    <td
                      className={cn(
                        'select-none text-center align-top',
                        line.op === 'add'
                          ? 'text-[var(--ok-ink,var(--ok))]'
                          : line.op === 'remove'
                            ? 'text-danger-ink'
                            : 'text-fg-dim',
                      )}
                    >
                      {line.op === 'add' ? (
                        <>
                          <span aria-hidden="true">+</span>
                          <span className="sr-only">{tr('ui.cards.primitives.cardDiff.added')}</span>
                        </>
                      ) : line.op === 'remove' ? (
                        <>
                          <span aria-hidden="true">-</span>
                          <span className="sr-only">{tr('ui.cards.primitives.cardDiff.removed')}</span>
                        </>
                      ) : (
                        ''
                      )}
                    </td>
                    <td className="whitespace-pre-wrap break-all pr-2">{line.text || ' '}</td>
                  </tr>
                ));
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
