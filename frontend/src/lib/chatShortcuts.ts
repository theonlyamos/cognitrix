import type { WaitingMessage } from '@/components/WaitingMessages';
import { stripInlineThinking } from '@/components/ThinkingBlock';

const OVERLAY_SELECTOR = [
  '[role="dialog"]',
  '[role="alertdialog"]',
  '[aria-modal="true"]',
  '[role="menu"]',
  '[role="listbox"]',
  '[data-popover]',
  '[data-drawer]',
  '[data-selection-reply]',
  '[aria-controls="primary-navigation"][aria-expanded="true"]',
].join(',');

const INTERACTIVE_SELECTOR = [
  'input',
  'textarea',
  'select',
  'button',
  'a',
  'summary',
  '[role="textbox"]',
  '[role="button"]',
  '[role="menuitem"]',
  '[role="combobox"]',
  '[role="option"]',
  '[role="tab"]',
  '[role="checkbox"]',
  '[role="radio"]',
  '[role="switch"]',
  '[data-terminal-drawer]',
].join(',');

const NEAR_BOTTOM_PX = 48;

export function isPlainKey(
  event: {
    key: string;
    defaultPrevented: boolean;
    isComposing?: boolean;
    nativeEvent?: { isComposing?: boolean };
    repeat: boolean;
    ctrlKey: boolean;
    metaKey: boolean;
    altKey: boolean;
    shiftKey: boolean;
  },
  key: string,
): boolean {
  const composing = Boolean(event.isComposing || event.nativeEvent?.isComposing);
  return (
    event.key === key
    && !event.defaultPrevented
    && !composing
    && !event.repeat
    && !event.ctrlKey
    && !event.metaKey
    && !event.altKey
    && !event.shiftKey
  );
}

export function hasOpenOverlay(doc: Document = document): boolean {
  return Boolean(doc.querySelector(OVERLAY_SELECTOR));
}

export function isInteractiveElement(node: EventTarget | null): boolean {
  if (!(node instanceof Element)) return false;
  if (node.closest(INTERACTIVE_SELECTOR)) return true;
  const editable = node.closest('[contenteditable]');
  if (editable && editable.getAttribute('contenteditable')?.toLowerCase() !== 'false') {
    return true;
  }
  return node instanceof HTMLElement && node.isContentEditable;
}

export function isAtOrNearBottom(el: HTMLElement | null, atBottom: boolean): boolean {
  if (!el || !atBottom) return false;
  const distance = el.scrollHeight - el.scrollTop - el.clientHeight;
  return distance <= NEAR_BOTTOM_PX;
}

/** Reasoning the model streamed inside <think> tags is not part of the answer. */
export function stripThinking(text: string): string {
  return stripInlineThinking(text).trim();
}

/** Reorder waiting messages by id list, ignoring stale ids and preserving unknown items. */
export function applyWaitingOrder(list: WaitingMessage[], ids: string[]): WaitingMessage[] {
  const byId = new Map(list.map((m) => [m.id, m]));
  const seen = new Set<string>();
  const next: WaitingMessage[] = [];
  for (const id of ids) {
    if (seen.has(id)) continue;
    const msg = byId.get(id);
    if (msg) {
      next.push(msg);
      seen.add(id);
    }
  }
  for (const msg of list) {
    if (!seen.has(msg.id)) next.push(msg);
  }
  return next;
}
