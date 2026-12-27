import { useSyncExternalStore } from 'react';
import { api } from '@/lib/api';
import type { Card, CardBlock } from '@/lib/cards';

const MAX_REGISTERED_CARDS = 200;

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

function escapeCell(raw: string): string {
  return raw.replace(/\|/g, '\\|').replace(/\r?\n/g, ' ').trim();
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

function renderBlockToMarkdown(block: CardBlock, headingDepth = 2): string {
  const headingPrefix = '#'.repeat(Math.min(6, Math.max(2, headingDepth)));
  switch (block.type) {
    case 'text':
      return block.text.trim();

    case 'fields': {
      const lines = block.items.map((item) => {
        const change = item.change ? ` (${item.change})` : '';
        return `- **${item.label}:** ${item.value}${change}`;
      });
      return lines.join('\n');
    }

    case 'table': {
      const parts: string[] = [];
      if (block.title) parts.push(`${headingPrefix} ${block.title}`);
      const header = `| ${block.columns.map(escapeCell).join(' | ')} |`;
      const sep = `| ${block.columns.map((_, idx) => (block.numeric?.[idx] ? '---:' : '---')).join(' | ')} |`;
      const rows = block.rows.map((row) => `| ${row.map(escapeCell).join(' | ')} |`);
      parts.push([header, sep, ...rows].join('\n'));
      return parts.join('\n\n');
    }

    case 'chart': {
      const parts: string[] = [];
      const chartTitle = [block.title, block.unit].filter(Boolean).join(' · ');
      if (chartTitle) parts.push(`${headingPrefix} ${chartTitle}`);
      const headers = ['Label', ...block.series.map((s) => s.name || 'Value')];
      const header = `| ${headers.map(escapeCell).join(' | ')} |`;
      const sep = `| --- | ${block.series.map(() => '---:').join(' | ')} |`;
      const rows = block.labels.map((label, rowIdx) => {
        const vals = block.series.map((s) => {
          const v = s.values[rowIdx];
          return typeof v === 'number' && Number.isFinite(v) ? String(v) : '0';
        });
        return `| ${[escapeCell(label), ...vals].join(' | ')} |`;
      });
      parts.push([header, sep, ...rows].join('\n'));
      return parts.join('\n\n');
    }

    case 'image':
      return `![${block.alt || 'Image'}](${block.url})`;

    case 'divider':
      return '---';

    case 'actions': {
      const links = block.buttons
        .filter((btn): btn is typeof btn & { url: string } => Boolean(btn.url))
        .map((btn) => `- [${btn.label}](${btn.url})`);
      return links.join('\n');
    }

    case 'section': {
      const parts: string[] = [];
      if (block.title) parts.push(`${headingPrefix} ${block.title}`);
      for (const child of block.blocks) {
        const rendered = renderBlockToMarkdown(child, headingDepth + 1);
        if (rendered) parts.push(rendered);
      }
      return parts.join('\n\n');
    }

    default:
      return '';
  }
}

/** Render a card (and optional interactive state snapshot) as clean Markdown. */
export function renderCardToMarkdown(
  card: Card,
  currentState?: Record<string, unknown>,
): string {
  const parts: string[] = [];
  const title = card.title?.trim() || 'Interactive Card';
  parts.push(`# ${title}`);
  if (card.subtitle?.trim()) {
    parts.push(`_${card.subtitle.trim()}_`);
  }

  for (const block of card.blocks) {
    const rendered = renderBlockToMarkdown(block, 2);
    if (rendered) parts.push(rendered);
  }

  if (currentState && Object.keys(currentState).length > 0) {
    const rows = Object.entries(currentState).map(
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
