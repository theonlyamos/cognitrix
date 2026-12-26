import type { ActiveViewSnapshot } from '@/lib/uiActions';

/** A question typed elsewhere (the dashboard's ask bar) that the chat page
 *  puts in its message box once, ready to send. */
export const CHAT_DRAFT_KEY = 'cognitrix.chatDraft';

export function saveChatDraft(text: string): void {
  try {
    if (text) sessionStorage.setItem(CHAT_DRAFT_KEY, text);
    else sessionStorage.removeItem(CHAT_DRAFT_KEY);
  } catch {
    /* storage blocked */
  }
}

export function takeChatDraft(): string {
  try {
    const text = sessionStorage.getItem(CHAT_DRAFT_KEY) || '';
    if (text) sessionStorage.removeItem(CHAT_DRAFT_KEY);
    return text;
  } catch {
    return '';
  }
}

/** Set beside a draft when the chat should send it as soon as it is connected
 *  (Create app's Build button or ⌘K Ask Assistant). */
export const CHAT_AUTOSEND_KEY = 'cognitrix.chatDraftSend';

let autoSendClearTimer: ReturnType<typeof setTimeout> | null = null;

export function saveChatAutoSend(on = true): void {
  if (autoSendClearTimer !== null) {
    clearTimeout(autoSendClearTimer);
    autoSendClearTimer = null;
  }
  try {
    if (on) sessionStorage.setItem(CHAT_AUTOSEND_KEY, '1');
    else sessionStorage.removeItem(CHAT_AUTOSEND_KEY);
  } catch {
    /* storage blocked */
  }
}

export function takeChatAutoSend(): boolean {
  try {
    const on = sessionStorage.getItem(CHAT_AUTOSEND_KEY) === '1';
    // Cleared a moment later, so a second render (React's strict mode) still sees it.
    if (on) {
      if (autoSendClearTimer !== null) clearTimeout(autoSendClearTimer);
      autoSendClearTimer = setTimeout(() => {
        autoSendClearTimer = null;
        try {
          sessionStorage.removeItem(CHAT_AUTOSEND_KEY);
        } catch {
          /* ignore */
        }
      }, 0);
    }
    return on;
  } catch {
    return false;
  }
}

/** Pending active_view override handed off beside a chat draft (e.g. from ⌘K Ask Assistant). */
export const CHAT_ACTIVE_VIEW_KEY = 'cognitrix.chatDraftActiveView';

export interface PendingActiveViewResult {
  hasOverride: boolean;
  value: ActiveViewSnapshot | null;
}

let activeViewClearTimer: ReturnType<typeof setTimeout> | null = null;

export function saveChatPendingActiveView(view: ActiveViewSnapshot | null): void {
  if (activeViewClearTimer !== null) {
    clearTimeout(activeViewClearTimer);
    activeViewClearTimer = null;
  }
  try {
    sessionStorage.setItem(CHAT_ACTIVE_VIEW_KEY, JSON.stringify(view));
  } catch {
    /* storage blocked */
  }
}

export function takeChatPendingActiveView(): PendingActiveViewResult {
  try {
    const raw = sessionStorage.getItem(CHAT_ACTIVE_VIEW_KEY);
    if (raw === null) return { hasOverride: false, value: null };
    // Cleared a moment later, so a second render (React's strict mode) still sees it.
    if (activeViewClearTimer !== null) clearTimeout(activeViewClearTimer);
    activeViewClearTimer = setTimeout(() => {
      activeViewClearTimer = null;
      try {
        if (sessionStorage.getItem(CHAT_ACTIVE_VIEW_KEY) === raw) {
          sessionStorage.removeItem(CHAT_ACTIVE_VIEW_KEY);
        }
      } catch {
        /* ignore */
      }
    }, 0);
    const parsed: unknown = JSON.parse(raw);
    if (parsed === null) {
      return { hasOverride: true, value: null };
    }
    if (
      parsed &&
      typeof parsed === 'object' &&
      !Array.isArray(parsed) &&
      typeof (parsed as { route?: unknown }).route === 'string' &&
      (parsed as { route: string }).route.startsWith('/')
    ) {
      return { hasOverride: true, value: parsed as ActiveViewSnapshot };
    }
    return { hasOverride: false, value: null };
  } catch {
    return { hasOverride: false, value: null };
  }
}
