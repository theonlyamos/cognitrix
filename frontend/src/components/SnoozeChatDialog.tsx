import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { Clock, X } from 'lucide-react';
import { tr } from '@/lib/i18n';

export type SnoozePreset = '1h' | '3h' | 'tomorrow' | 'next_week';

export interface SnoozePayload {
  preset?: SnoozePreset;
  until?: string;
}

interface SnoozeChatDialogProps {
  title: string;
  onSnooze: (payload: SnoozePayload) => Promise<void>;
  onClose: () => void;
}

function defaultCustomLocal(): string {
  const target = new Date(Date.now() + 2 * 60 * 60 * 1000);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${target.getFullYear()}-${pad(target.getMonth() + 1)}-${pad(target.getDate())}T${pad(target.getHours())}:${pad(target.getMinutes())}`;
}

/** Pick when a snoozed thread should automatically resurface in active chats. */
export function SnoozeChatDialog({ title, onSnooze, onClose }: SnoozeChatDialogProps) {
  const [custom, setCustom] = useState(defaultCustomLocal);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const dialog = useRef<HTMLDivElement>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  useEffect(() => {
    dialog.current?.querySelector<HTMLElement>('button[data-preset]')?.focus();
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') onCloseRef.current(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  const submit = async (payload: SnoozePayload) => {
    setBusy(true);
    setError('');
    try {
      await onSnooze(payload);
      onClose();
    } catch {
      setError(tr('ui.snoozeDialog.couldNotSnooze'));
    } finally {
      setBusy(false);
    }
  };

  const submitCustom = (event: React.FormEvent) => {
    event.preventDefault();
    const parsed = new Date(custom);
    if (!custom || Number.isNaN(parsed.getTime()) || parsed.getTime() <= Date.now()) {
      setError(tr('ui.snoozeDialog.pickAFutureTime'));
      return;
    }
    void submit({ until: parsed.toISOString() });
  };

  const presets: { key: SnoozePreset; label: string }[] = [
    { key: '1h', label: tr('ui.snoozeDialog.inOneHour') },
    { key: '3h', label: tr('ui.snoozeDialog.inThreeHours') },
    { key: 'tomorrow', label: tr('ui.snoozeDialog.tomorrowMorning') },
    { key: 'next_week', label: tr('ui.snoozeDialog.nextWeek') },
  ];

  return createPortal(
    <div
      className="fixed inset-0 z-50 flex items-end justify-center bg-black/45 md:items-center"
      onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}
    >
      <div
        ref={dialog}
        role="dialog"
        aria-modal="true"
        aria-label={tr('ui.snoozeDialog.snoozeTitle', { title })}
        className="sheet-safe flex max-h-[92dvh] w-full flex-col overflow-hidden rounded-t-2xl border border-line bg-panel shadow-2xl md:w-[400px] md:rounded-2xl"
      >
        <header className="flex flex-none items-center gap-2 border-b border-line px-4 py-3">
          <Clock size={16} aria-hidden className="flex-none text-fg-dim" />
          <h2 className="min-w-0 flex-1 truncate text-[15px] font-semibold">
            {tr('ui.snoozeDialog.snoozeTitle', { title })}
          </h2>
          <button
            type="button"
            onClick={onClose}
            aria-label={tr('ui.snoozeDialog.close')}
            className="grid h-9 w-9 place-items-center rounded-md text-fg-dim hover:bg-panel-2 hover:text-fg"
          >
            <X size={16} />
          </button>
        </header>
        <div className="space-y-4 px-4 py-4">
          <p className="text-[13px] leading-relaxed text-fg-dim">
            {tr('ui.snoozeDialog.description')}
          </p>
          <div className="grid grid-cols-2 gap-2">
            {presets.map((preset) => (
              <button
                key={preset.key}
                type="button"
                data-preset={preset.key}
                disabled={busy}
                onClick={() => void submit({ preset: preset.key })}
                className="min-h-11 rounded-lg border border-line bg-bg px-3 py-2 text-left text-[13px] font-medium text-fg transition-colors hover:border-fg-dim hover:bg-panel-2 disabled:opacity-60 md:min-h-9"
              >
                {preset.label}
              </button>
            ))}
          </div>
          <form onSubmit={submitCustom} className="space-y-2 border-t border-line pt-3">
            <label htmlFor="snooze-custom-until" className="block text-[12px] font-medium text-fg-dim">
              {tr('ui.snoozeDialog.pickDateAndTime')}
            </label>
            <div className="flex items-center gap-2">
              <input
                id="snooze-custom-until"
                type="datetime-local"
                value={custom}
                disabled={busy}
                onChange={(e) => { setCustom(e.target.value); setError(''); }}
                className="min-h-10 min-w-0 flex-1 rounded-lg border border-line bg-bg px-2.5 text-[13px] text-fg md:min-h-8"
              />
              <button
                type="submit"
                disabled={busy}
                className="min-h-10 flex-none rounded-lg bg-accent px-3.5 text-[13px] font-medium text-accent-foreground transition hover:brightness-105 disabled:opacity-60 md:min-h-8"
              >
                {tr('ui.snoozeDialog.snooze')}
              </button>
            </div>
          </form>
          {error && <p role="alert" className="text-[12.5px] text-danger-ink">{error}</p>}
        </div>
      </div>
    </div>,
    document.body,
  );
}
