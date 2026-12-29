import { useSyncExternalStore } from 'react';
import { api } from '@/lib/api';
import { evaluateDerived, safeEvaluateExpr, type ExprValue } from '@/lib/cardExpr';
import { isExprRef, type Card, type CardBlock, type ExprOr } from '@/lib/cards';

const MAX_REGISTERED_CARDS = 200;
const MAX_REPEAT_ITEMS = 50;

const registry = new Map<string, Card>();
const listeners = new Set<() => void>();

function emit(): void {
  for (const listener of Array.from(listeners)) {
    listener();
  }
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

/** Canonical storage key for an interactive card in the Stage registry. */
export function interactiveCardKey(
  sessionId: string | null | undefined,
  cardId: string,
): string {
  const scope = sessionId && sessionId.trim() ? sessionId.trim() : 'local';
  return `${scope}:${cardId}`;
}

/** Register or update an interactive card in-place and notify subscribers. */
export function registerInteractiveCard(
  sessionId: string | null | undefined,
  card: Card,
): string {
  const cardId = card.id?.trim() || 'card';
  const key = interactiveCardKey(sessionId, cardId);
  const existing = registry.get(key);
  if (existing === card) return key;

  // Refresh insertion order for LRU eviction.
  if (registry.has(key)) {
    registry.delete(key);
  }
  registry.set(key, card);

  while (registry.size > MAX_REGISTERED_CARDS) {
    const oldestKey = registry.keys().next().value;
    if (oldestKey === undefined) break;
    registry.delete(oldestKey);
  }

  emit();
  return key;
}

/** Synchronously read a registered interactive card. */
export function getInteractiveCard(
  sessionId: string | null | undefined,
  cardId: string,
): Card | undefined {
  if (!cardId) return undefined;
  return registry.get(interactiveCardKey(sessionId, cardId));
}

/** Remove a single registered interactive card. */
export function unregisterInteractiveCard(
  sessionId: string | null | undefined,
  cardId: string,
): void {
  if (!cardId) return;
  const key = interactiveCardKey(sessionId, cardId);
  if (registry.delete(key)) {
    emit();
  }
}

/** Clear all registered interactive cards (primarily for tests). */
export function clearInteractiveCardRegistry(): void {
  if (registry.size === 0) return;
  registry.clear();
  emit();
}

/** React hook subscribing to a single interactive card by `(sessionId, cardId)`. */
export function useInteractiveCard(
  sessionId: string | null | undefined,
  cardId: string,
): Card | undefined {
  const key = cardId ? interactiveCardKey(sessionId, cardId) : '';
  return useSyncExternalStore(
    subscribe,
    () => (key ? registry.get(key) : undefined),
    () => (key ? registry.get(key) : undefined),
  );
}

interface MdScope {
  state: Record<string, ExprValue>;
  item?: unknown;
  index?: number;
}

function escapeCell(raw: string): string {
  return raw.replace(/\\/g, '\\\\').replace(/\|/g, '\\|').replace(/\r?\n/g, ' ').trim();
}

function formatStateValue(value: unknown): string {
  if (value === null || value === undefined) return '—';
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

function evalMdExpr(expr: string, scope: MdScope, fallback: ExprValue = null): ExprValue {
  return safeEvaluateExpr(expr, scope.state, fallback, {
    item: scope.item,
    index: scope.index,
  });
}

function isTruthyMd(val: ExprValue): boolean {
  if (val === null || val === false || val === 0 || val === '') return false;
  if (Array.isArray(val)) return val.length > 0;
  if (typeof val === 'object') return Object.keys(val).length > 0;
  return Boolean(val);
}

function resolveMdString(val: ExprOr<string> | undefined, scope: MdScope, fallback = ''): string {
  if (val === undefined) return fallback;
  if (!isExprRef(val)) return val;
  const out = evalMdExpr(val.$expr, scope, fallback);
  if (out === null || out === undefined) return fallback;
  return typeof out === 'string' ? out : String(out);
}

function resolveMdNumber(val: ExprOr<number> | undefined, scope: MdScope, fallback = 0): number {
  if (val === undefined) return fallback;
  if (!isExprRef(val)) return val;
  const out = evalMdExpr(val.$expr, scope, fallback);
  return typeof out === 'number' && Number.isFinite(out) ? out : fallback;
}

function resolveMdStrings(val: ExprOr<string[]>, scope: MdScope): string[] {
  const raw = isExprRef(val) ? evalMdExpr(val.$expr, scope, []) : val;
  if (!Array.isArray(raw)) return [];
  return raw.map((entry) => (entry === null || entry === undefined ? '' : String(entry)));
}

function resolveMdNumbers(val: ExprOr<number[]>, scope: MdScope): number[] {
  const raw = isExprRef(val) ? evalMdExpr(val.$expr, scope, []) : val;
  if (!Array.isArray(raw)) return [];
  return raw.map((n) => (typeof n === 'number' && Number.isFinite(n) ? n : 0));
}

function resolveMdTableRows(
  block: Extract<CardBlock, { type: 'table' }>,
  scope: MdScope,
): string[][] {
  const keys = block.columnKeys ?? block.columns;
  if (!isExprRef(block.rows)) {
    return block.rows.map((row) => row.map((cell) => resolveMdString(cell, scope, '')));
  }
  const evaluated = evalMdExpr(block.rows.$expr, scope, []);
  if (!Array.isArray(evaluated)) return [];
  const out: string[][] = [];
  for (const row of evaluated) {
    if (Array.isArray(row)) {
      out.push(
        block.columns.map((_, idx) => {
          const v = row[idx];
          return v === null || v === undefined ? '' : String(v);
        }),
      );
    } else if (row && typeof row === 'object') {
      const rec = row as Record<string, unknown>;
      out.push(
        keys.map((k, idx) => {
          const col = block.columns[idx];
          const v = Object.prototype.hasOwnProperty.call(rec, k)
            ? rec[k]
            : Object.prototype.hasOwnProperty.call(rec, col)
              ? rec[col]
              : '';
          return v === null || v === undefined ? '' : String(v);
        }),
      );
    }
  }
  return out;
}

function renderBlockToMarkdown(block: CardBlock, headingDepth = 2, scope: MdScope = { state: {} }): string {
  if (block.visibleWhen && !isTruthyMd(evalMdExpr(block.visibleWhen, scope, false))) {
    return '';
  }

  if (block.type === 'repeat') {
    const items = Array.isArray(block.items) ? block.items : evalMdExpr(block.items, scope, []);
    if (!Array.isArray(items) || items.length === 0) return '';
    return items
      .slice(0, MAX_REPEAT_ITEMS)
      .map((entry, idx) =>
        renderBlockToMarkdown(block.template, headingDepth, { state: scope.state, item: entry, index: idx }),
      )
      .filter(Boolean)
      .join('\n\n');
  }

  if (block.repeat) {
    const items = Array.isArray(block.repeat.items) ? block.repeat.items : evalMdExpr(block.repeat.items, scope, []);
    if (!Array.isArray(items) || items.length === 0) return '';
    const template: CardBlock = block.repeat.template ?? { ...block, repeat: undefined, visibleWhen: undefined };
    return items
      .slice(0, MAX_REPEAT_ITEMS)
      .map((entry, idx) =>
        renderBlockToMarkdown(template, headingDepth, { state: scope.state, item: entry, index: idx }),
      )
      .filter(Boolean)
      .join('\n\n');
  }

  const headingPrefix = '#'.repeat(Math.min(6, Math.max(2, headingDepth)));
  switch (block.type) {
    case 'text':
      return resolveMdString(block.text, scope, '').trim();

    case 'fields': {
      const lines = block.items.map((item) => {
        const label = resolveMdString(item.label, scope, '');
        const value = resolveMdString(item.value, scope, '');
        const unit = item.unit !== undefined ? resolveMdString(item.unit, scope, '') : '';
        const change = item.change !== undefined ? resolveMdString(item.change, scope, '') : '';
        const unitPart = unit ? ` ${unit}` : '';
        const changePart = change ? ` (${change})` : '';
        return `- **${label}:** ${value}${unitPart}${changePart}`;
      });
      return lines.join('\n');
    }

    case 'table': {
      const parts: string[] = [];
      const title = block.title !== undefined ? resolveMdString(block.title, scope, '') : '';
      if (title) parts.push(`${headingPrefix} ${title}`);
      const header = `| ${block.columns.map(escapeCell).join(' | ')} |`;
      const sep = `| ${block.columns.map((_, idx) => (block.numeric?.[idx] ? '---:' : '---')).join(' | ')} |`;
      const rows = resolveMdTableRows(block, scope).map((row) => `| ${row.map(escapeCell).join(' | ')} |`);
      parts.push([header, sep, ...rows].join('\n'));
      return parts.join('\n\n');
    }

    case 'chart': {
      const parts: string[] = [];
      const title = block.title !== undefined ? resolveMdString(block.title, scope, '') : '';
      const unit = block.unit !== undefined ? resolveMdString(block.unit, scope, '') : '';
      const chartTitle = [title, unit].filter(Boolean).join(' · ');
      if (chartTitle) parts.push(`${headingPrefix} ${chartTitle}`);
      const labels = resolveMdStrings(block.labels, scope);
      const resolvedSeries = block.series.map((s) => ({
        name: resolveMdString(s.name, scope, '') || 'Value',
        values: resolveMdNumbers(s.values, scope),
      }));
      const headers = ['Label', ...resolvedSeries.map((s) => s.name)];
      const header = `| ${headers.map(escapeCell).join(' | ')} |`;
      const sep = `| --- | ${resolvedSeries.map(() => '---:').join(' | ')} |`;
      const rows = labels.map((label, rowIdx) => {
        const vals = resolvedSeries.map((s) => {
          const v = s.values[rowIdx];
          return typeof v === 'number' && Number.isFinite(v) ? String(v) : '0';
        });
        return `| ${[escapeCell(label), ...vals].join(' | ')} |`;
      });
      parts.push([header, sep, ...rows].join('\n'));
      return parts.join('\n\n');
    }

    case 'image':
      return block.external
        ? `[${block.alt || 'External image'}](${block.url})`
        : `![${block.alt || 'Image'}](${block.url})`;

    case 'divider':
      return '---';

    case 'actions': {
      const links = block.buttons
        .filter((btn): btn is typeof btn & { url: string } => Boolean(btn.url))
        .map((btn) => `- [${resolveMdString(btn.label, scope, 'Link')}](${btn.url})`);
      return links.join('\n');
    }

    case 'section': {
      const parts: string[] = [];
      const title = block.title !== undefined ? resolveMdString(block.title, scope, '') : '';
      if (title) parts.push(`${headingPrefix} ${title}`);
      for (const child of block.blocks) {
        const rendered = renderBlockToMarkdown(child, headingDepth + 1, scope);
        if (rendered) parts.push(rendered);
      }
      return parts.join('\n\n');
    }

    case 'stack':
    case 'grid': {
      const parts: string[] = [];
      for (const child of block.blocks) {
        const rendered = renderBlockToMarkdown(child, headingDepth, scope);
        if (rendered) parts.push(rendered);
      }
      return parts.join('\n\n');
    }

    case 'tabs': {
      const parts: string[] = [];
      for (const tab of block.tabs) {
        const label = resolveMdString(tab.label, scope, tab.id);
        const body = tab.blocks
          .map((child) => renderBlockToMarkdown(child, headingDepth + 1, scope))
          .filter(Boolean)
          .join('\n\n');
        if (body) parts.push(`${headingPrefix} ${label}\n\n${body}`);
      }
      return parts.join('\n\n');
    }

    case 'diff': {
      const parts: string[] = [];
      const title = block.title !== undefined ? resolveMdString(block.title, scope, '') : '';
      if (title) parts.push(`${headingPrefix} ${title}`);
      const before = resolveMdString(block.before, scope, '');
      const after = resolveMdString(block.after, scope, '');
      const beforeLines = before.split('\n').map((l) => `- ${l}`);
      const afterLines = after.split('\n').map((l) => `+ ${l}`);
      parts.push(`\`\`\`diff\n${[...beforeLines, ...afterLines].join('\n')}\n\`\`\``);
      return parts.join('\n\n');
    }

    case 'code': {
      const parts: string[] = [];
      const filename = block.filename !== undefined ? resolveMdString(block.filename, scope, '') : '';
      if (filename) parts.push(`**${filename}**`);
      const code = resolveMdString(block.code, scope, '');
      parts.push(`\`\`\`${block.language || ''}\n${code}\n\`\`\``);
      return parts.join('\n\n');
    }

    case 'callout': {
      const title = block.title !== undefined ? resolveMdString(block.title, scope, '') : '';
      const text = resolveMdString(block.text, scope, '');
      const header = title ? `> **${title}**\n> ` : '> ';
      return `${header}${text.replace(/\n/g, '\n> ')}`;
    }

    case 'progress': {
      const label = block.label !== undefined ? resolveMdString(block.label, scope, 'Progress') : 'Progress';
      const rawSteps = isExprRef(block.steps) ? evalMdExpr(block.steps.$expr, scope, []) : block.steps;
      const resolvedSteps = Array.isArray(rawSteps) ? rawSteps : [];
      if (block.mode === 'steps' || (resolvedSteps.length > 0 && block.value === undefined)) {
        const lines = resolvedSteps
          .map((s) => {
            if (typeof s === 'string') return `- [ ] **${s}** (pending)`;
            if (!s || typeof s !== 'object') return '';
            const rec = s as Record<string, unknown>;
            const sLabel = resolveMdString(rec.label as ExprOr<string> | undefined, scope, '');
            const status = resolveMdString(rec.status as ExprOr<string> | undefined, scope, 'pending');
            const detail = rec.detail !== undefined ? resolveMdString(rec.detail as ExprOr<string>, scope, '') : '';
            return `- [${status === 'done' ? 'x' : ' '}] **${sLabel}** (${status})${detail ? ` — ${detail}` : ''}`;
          })
          .filter(Boolean);
        return [`**${label}**`, ...lines].join('\n');
      }
      const val = resolveMdNumber(block.value, scope, 0);
      const max = resolveMdNumber(block.max, scope, 100) || 100;
      const pct = Math.round((Math.max(0, Math.min(max, val)) / max) * 100);
      return `**${label}:** ${pct}% (${val}/${max})`;
    }

    case 'slider':
    case 'toggle':
    case 'select':
    case 'input': {
      const label = resolveMdString(block.label, scope, block.stateKey);
      const cur = scope.state[block.stateKey];
      return `- **${label}:** ${formatStateValue(cur)}`;
    }

    case 'embed':
      return [`${headingPrefix} ${block.title}`, block.fallback].join('\n\n');

    default:
      return '';
  }
}

/** Render a card (and optional interactive state snapshot) as clean Markdown. */
export function renderCardToMarkdown(
  card: Card,
  currentState?: Record<string, unknown>,
): string {
  const mergedBase: Record<string, unknown> = {
    ...(card.state ?? {}),
    ...(currentState ?? {}),
  };
  const evaluatedState = evaluateDerived(mergedBase, card.derived);
  const scope: MdScope = { state: evaluatedState };

  const parts: string[] = [];
  const title = card.title?.trim() || 'Interactive Card';
  parts.push(`# ${title}`);
  if (card.subtitle?.trim()) {
    parts.push(`_${card.subtitle.trim()}_`);
  }

  for (const block of card.blocks) {
    const rendered = renderBlockToMarkdown(block, 2, scope);
    if (rendered) parts.push(rendered);
  }

  const stateToShow = currentState && Object.keys(currentState).length > 0 ? currentState : undefined;
  if (stateToShow) {
    const rows = Object.entries(stateToShow).map(
      ([key, value]) => `| ${escapeCell(key)} | ${escapeCell(formatStateValue(value))} |`,
    );
    parts.push(
      ['## Current State', '', '| Key | Value |', '| --- | --- |', ...rows].join('\n'),
    );
  }

  return `${parts.join('\n\n')}\n`;
}

/** Snapshot an interactive card (plus optional current state) as a Markdown artifact page. */
export async function saveCardAsArtifact(
  card: Card,
  currentState?: Record<string, unknown>,
): Promise<{ id: string; title: string }> {
  const title = card.title?.trim() || 'Interactive Card';
  const content = renderCardToMarkdown(card, currentState);
  const { data } = await api.post<{ id: string; title?: string }>('/artifact-pages', {
    title,
    format: 'markdown',
    content,
  });
  return {
    id: String(data.id),
    title: data.title?.trim() || title,
  };
}
