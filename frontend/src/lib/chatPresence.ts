/**
 * Which chat the person is looking at, so an approval or question from that
 * chat doesn't also pop a notification. Home sets it; NotificationsContext
 * reads it.
 */
let viewing: string | null = null;
const listeners = new Set<(sessionId: string | null) => void>();

export function setViewingChat(sessionId: string | null): void {
  const next = sessionId || null;
  if (viewing === next) return;
  viewing = next;
  for (const listener of listeners) listener(viewing);
}

/** The chat currently shown in this window, if any. */
export function getViewingChat(): string | null {
  return viewing;
}

/** Run `listener` whenever the chat shown in this window changes. */
export function subscribeViewingChat(listener: (sessionId: string | null) => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

/** True when this chat is open and the window is in front of the person. */
export function isLookingAtChat(sessionId: string | null | undefined): boolean {
  if (!sessionId || viewing !== sessionId || typeof document === 'undefined') return false;
  return !document.hidden && document.hasFocus();
}
