import { tr } from '@/lib/i18n';
export interface WaitingMessage {
  id: string;
  content: string;
  source?: string;
}

interface Props {
  messages: WaitingMessage[];
  /** Stop the current step; waiting messages are sent right after. */
  onSendNow: () => void;
  onEdit: (message: WaitingMessage) => void;
  onRemove: (message: WaitingMessage) => void;
  sendingNow?: boolean;
}

/**
 * Messages sent while the agent is working. They wait at the end of the chat
 * until the agent reads them after its current step (or, if it finishes
 * first, they start the next turn).
 */
export function WaitingMessages({ messages, onSendNow, onEdit, onRemove, sendingNow }: Props) {
  if (!messages.length) return null;
  const link = 'min-h-11 rounded px-1 underline decoration-line underline-offset-2 transition-colors hover:text-fg md:min-h-0';
  return (
    <div aria-label={tr('ui.waitingMessages.messagesWaitingForTheAgent')}>
      {messages.map((message) => (
        // Same width and right alignment as a sent message (ChatMessageRow).
        <div key={message.id} className="mx-auto flex w-full max-w-3xl flex-col items-end px-4 py-2.5 sm:px-6">
          <span className="sr-only">{tr('ui.waitingMessages.you')}</span>
          <div className="min-w-0 max-w-[85%] whitespace-pre-wrap break-words rounded-2xl border border-dashed border-fg-dim/50 px-4 py-2.5 leading-relaxed text-fg-dim">
            {message.content}
          </div>
          <div className="mt-1.5 flex max-w-[85%] flex-wrap items-center justify-end gap-x-3 gap-y-1 font-mono text-[11px] text-fg-dim">
            <span className="text-accent-ink">
              {tr('ui.waitingMessages.waiting')}<span className="hidden sm:inline">{' '}{tr('ui.waitingMessages.readAfterThisStep')}</span>
              {message.source && message.source !== 'web' ? tr('ui.waitingMessages.fromSource', { source: message.source }) : ''}
            </span>
            <button type="button" onClick={onSendNow} disabled={sendingNow} className={`${link} text-fg disabled:opacity-60`}>
              {sendingNow ? tr('ui.waitingMessages.sending') : tr('ui.waitingMessages.sendNow')}
            </button>
            <button type="button" onClick={() => onEdit(message)} className={link}>{tr('ui.waitingMessages.edit')}</button>
            <button type="button" onClick={() => onRemove(message)} className={link}>{tr('ui.waitingMessages.remove')}</button>
          </div>
        </div>
      ))}
    </div>
  );
}
