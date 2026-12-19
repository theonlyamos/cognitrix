import { useEffect, useState } from 'react';
import { Check, RotateCcw } from 'lucide-react';
import { Button } from '@/lib/components/ui/button';
import { parseStamp } from '@/lib/artifactPages';
import { dateLocale, tr } from '@/lib/i18n';
import {
  TOAST_MS, dismissDoneToast, markThreadDone, reopenThread, useDoneToast, type DoneTarget,
} from '@/lib/threadDone';
import { cn } from '@/lib/utils';

/** A chat as the done controls need it. */
export interface DoneChat extends DoneTarget {
  settled?: boolean;
  settled_at?: string | null;
}

const doneDate = (stamp?: string | null) =>
  parseStamp(stamp)?.toLocaleString(dateLocale(), { dateStyle: 'medium', timeStyle: 'short' }) ?? '';

/**
 * ✓ Done in the chat header; Reopen once the thread is done. Desktop shows
 * the icon and its label, phones the icon alone in a 44 px target. Disabled
 * while the chat is working (the server refuses with 409 then).
 */
export function ThreadDoneButton({ chat, running }: { chat: DoneChat; running: boolean }) {
  const [saving, setSaving] = useState(false);
  const done = !!chat.settled;
  const label = done ? tr('ui.threadDone.reopen') : tr('ui.threadDone.done');
  const name = done ? tr('ui.threadDone.reopenThisThread') : tr('ui.threadDone.markAsDone');
  const act = async () => {
    setSaving(true);
    try {
      await (done ? reopenThread(chat) : markThreadDone(chat));
    } finally {
      setSaving(false);
    }
  };
  return (
    <button
      type="button"
      onClick={() => void act()}
      disabled={running || saving}
      aria-label={name}
      title={running ? tr('ui.threadDone.waitForTheChatToFinish') : name}
      data-testid="thread-done-button"
      className={cn(
        'inline-flex h-11 min-w-11 flex-none items-center justify-center gap-1.5 rounded-lg text-[13px] font-medium transition-colors',
        'disabled:cursor-not-allowed disabled:opacity-45 md:h-[34px] md:min-w-0 md:border md:border-line md:bg-panel md:px-[11px]',
        done ? 'text-fg-dim hover:bg-panel-2 hover:text-fg' : 'text-fg hover:bg-panel-2',
      )}
    >
      {done
        ? <RotateCcw aria-hidden className="h-3.5 w-3.5 flex-none" strokeWidth={2.2} />
        : <Check aria-hidden className="h-3.5 w-3.5 flex-none" strokeWidth={2.4} />}
      <span className="hidden md:inline">{label}</span>
    </button>
  );
}

/** "Done · {date} · Reopen" at the top of a done thread. */
export function ThreadDoneBanner({ chat, running }: { chat: DoneChat; running: boolean }) {
  const [saving, setSaving] = useState(false);
  if (!chat.settled) return null;
  const when = doneDate(chat.settled_at);
  return (
    <div
      role="status"
      data-testid="thread-done-banner"
      className="flex items-center gap-2 rounded-[10px] border border-ok/45 bg-ok/10 py-2 pl-3 pr-2 text-[13.5px] text-fg"
    >
      <Check aria-hidden className="h-3.5 w-3.5 flex-none text-ok" strokeWidth={2.4} />
      <span className="min-w-0 flex-1 truncate">
        <b className="font-semibold">{tr('ui.threadDone.done')}</b>
        {when && <> · {when}</>}
      </span>
      <Button
        type="button"
        variant="outline"
        size="sm"
        disabled={running || saving}
        onClick={() => {
          setSaving(true);
          void reopenThread(chat).finally(() => setSaving(false));
        }}
      >
        {tr('ui.threadDone.reopen')}
      </Button>
    </div>
  );
}

/** Under the message box of a done thread. */
export function ThreadDoneHint() {
  return (
    <p data-testid="thread-done-hint" className="px-1 pt-1.5 text-center text-[12px] text-fg-dim">
      {tr('ui.threadDone.sendingAMessageReopensThisThread')}
    </p>
  );
}

/**
 * "Marked as done · Undo" for about six seconds after a thread is marked
 * done (from the header or a sidebar row). Undo reopens it, and pins it
 * again if marking it done removed its pin.
 */
export function ThreadDoneToast() {
  const toast = useDoneToast();
  const [undoing, setUndoing] = useState(false);
  useEffect(() => {
    if (!toast) return;
    const which = toast.seq;
    const timer = window.setTimeout(() => dismissDoneToast(which), TOAST_MS);
    return () => window.clearTimeout(timer);
  }, [toast]);
  if (!toast) return null;
  const undo = async () => {
    setUndoing(true);
    try {
      await reopenThread(toast.chat, { repin: toast.unpinned });
    } finally {
      setUndoing(false);
      dismissDoneToast(toast.seq);
    }
  };
  return (
    <div
      role="status"
      data-testid="thread-done-toast"
      className="fixed inset-x-2.5 bottom-24 z-50 flex items-center gap-2.5 rounded-xl border border-line bg-panel-2 py-2.5 pl-3 pr-2 text-[13.5px] text-fg shadow-lg md:inset-x-auto md:right-6 md:w-[336px]"
    >
      {toast.error ? (
        <span className="min-w-0 flex-1">{toast.error}</span>
      ) : (
        <>
          <span aria-hidden className="grid h-5 w-5 flex-none place-items-center rounded-full bg-ok/15 text-ok">
            <Check className="h-3 w-3" strokeWidth={2.6} />
          </span>
          <span className="min-w-0 flex-1">
            <b className="font-semibold">{tr('ui.threadDone.markedAsDone')}</b>
            {toast.unpinned && <span className="block text-[12px] text-fg-dim">{tr('ui.threadDone.itsPinWasRemoved')}</span>}
          </span>
          <Button type="button" variant="ghost" size="sm" disabled={undoing} onClick={() => void undo()}>
            {tr('ui.threadDone.undo')}
          </Button>
        </>
      )}
      <button
        type="button"
        aria-label={tr('ui.threadDone.dismiss')}
        onClick={() => dismissDoneToast(toast.seq)}
        className="grid h-11 w-11 flex-none place-items-center rounded-lg text-fg-dim hover:bg-panel-2 hover:text-fg md:h-7 md:w-7"
      >
        <svg aria-hidden width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round"><path d="M6 6l12 12M18 6L6 18" /></svg>
      </button>
    </div>
  );
}
