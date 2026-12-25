import { useEffect, useRef, type RefObject } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { useNotifications, type AppNotification } from '@/context/NotificationsContext';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

export function timeAgo(ms: number): string {
  const seconds = Math.max(0, Math.round((Date.now() - ms) / 1000));
  if (seconds < 60) return 'now';
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours}h`;
  return `${Math.round(hours / 24)}d`;
}

const NEEDS_YOU = new Set(['approval', 'question']);

export function NotificationRow({ n, onOpen }: { n: AppNotification; onOpen: (n: AppNotification) => void }) {
  const urgent = NEEDS_YOU.has(n.event) || n.event === 'engine' || n.event === 'task_failed';
  return (
      <button
        type="button"
        onClick={() => onOpen(n)}
        className="flex w-full items-start gap-3 rounded-lg px-2.5 py-2.5 text-left transition-colors hover:bg-panel-2"
      >
        <span
          aria-hidden="true"
          className={cn(
            'mt-1.5 h-2 w-2 flex-none rounded-full',
            n.read ? 'bg-transparent' : urgent ? 'bg-warn' : 'bg-accent',
          )}
        />
        <span className="min-w-0 flex-1">
          <span className={cn('block text-[13.5px]', n.read ? 'text-fg-dim' : 'font-medium text-fg')}>{n.title}</span>
          <span className="block truncate text-[12.5px] text-fg-dim">{n.body}</span>
        </span>
        <span className="flex-none font-mono text-[11px] text-fg-dim">{timeAgo(n.createdAt)}</span>
      </button>
  );
}

/** The bell's dropdown: newest notifications, split into "needs you" and the rest. */
export default function NotificationPopover({ onClose, placement = 'below', triggerRef }: {
  onClose: () => void;
  /** below: under a top bar button. sidebar: up from the sidebar's footer. */
  placement?: 'below' | 'sidebar';
  /** Trigger button whose clicks toggle the popover rather than triggering outside-dismiss. */
  triggerRef?: RefObject<HTMLElement | null>;
}) {
  const { notifications, markAllRead, markRead, inbox } = useNotifications();
  const navigate = useNavigate();
  const ref = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        onClose();
        triggerRef?.current?.focus();
      }
    };
    const onClick = (e: MouseEvent) => {
      const target = e.target as Node;
      if (ref.current?.contains(target) || triggerRef?.current?.contains(target)) return;
      onClose();
    };
    document.addEventListener('keydown', onKey);
    document.addEventListener('mousedown', onClick);
    return () => {
      document.removeEventListener('keydown', onKey);
      document.removeEventListener('mousedown', onClick);
    };
  }, [onClose, triggerRef]);

  const open = (n: AppNotification) => {
    markRead(n.id);
    onClose();
    if (n.href) navigate(n.href);
  };

  const recent = notifications.slice(0, 8);

  return (
    <div
      ref={ref}
      role="dialog"
      aria-label={tr('ui.notificationPopover.notifications')}
      className={cn(
        'w-[380px] max-w-[calc(100vw-24px)] overflow-hidden rounded-xl border border-line bg-panel shadow-panel',
        placement === 'below'
          ? 'absolute right-0 top-[46px]'
          : 'fixed bottom-[calc(4.25rem+env(safe-area-inset-bottom,0px))] left-[calc(0.75rem+env(safe-area-inset-left,0px))] z-[60] md:bottom-3 md:left-[60px]',
      )}
    >
      <div className="flex items-center justify-between border-b border-line px-3.5 py-3">
        <span className="text-[14px] font-semibold">{tr('ui.notificationPopover.notifications')}</span>
        <button type="button" onClick={markAllRead} className="inline-flex min-h-11 items-center text-[12.5px] text-fg-dim hover:text-fg md:min-h-0">
          {tr('ui.notificationPopover.markAllRead')}
        </button>
      </div>
      {inbox.length > 0 && (
        <Link
          to="/inbox"
          onClick={onClose}
          className="mx-2 mt-2 flex min-h-11 items-center gap-2 rounded-lg border border-warn/40 bg-warn/10 px-3 py-2.5 text-[13px] md:min-h-0"
        >
          <span className="font-mono text-[10px] tracking-[0.1em] text-warn-ink">{tr('ui.notificationPopover.needsYouLength', { length: inbox.length })}</span>
          <span className="flex-1 truncate text-fg">{tr('ui.notificationPopover.openYourInboxToAnswer')}</span>
        </Link>
      )}
      {recent.length === 0 ? (
        <p className="px-4 py-8 text-center text-[13px] text-fg-dim">{tr('ui.notificationPopover.nothingYetTaskResultsAnd')}</p>
      ) : (
        <ul className="max-h-[360px] overflow-y-auto p-1.5">
          {recent.map((n) => (
            <li key={n.id}>
              <NotificationRow n={n} onOpen={open} />
            </li>
          ))}
        </ul>
      )}
      <div className="flex justify-between border-t border-line px-3.5 py-1.5 text-[12.5px] md:py-2.5">
        <Link to="/inbox" onClick={onClose} className="inline-flex min-h-11 items-center text-accent-ink hover:underline md:min-h-0">{tr('ui.notificationPopover.openInbox')}</Link>
        <Link to="/inbox?tab=recent" onClick={onClose} className="inline-flex min-h-11 items-center text-fg-dim hover:text-fg md:min-h-0">{tr('ui.notificationPopover.allNotificationsAndSettings')}</Link>
      </div>
    </div>
  );
}
