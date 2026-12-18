import { useCallback, useEffect, useState } from 'react';
import { errorMessage } from '@/lib/api';
import {
  currentEndpoint, disablePush, enablePush, getPushState, pushSupported, removePushDevice, sendTestPush,
  type PushState,
} from '@/lib/push';
import { Toggle } from '@/pages/Notifications';
import { mutedEvents, useOptionalNotifications } from '@/context/NotificationsContext';
import { tr } from '@/lib/i18n';

/** Notifications › Push: reach this device when Cognitrix isn't open. */
export function PushCard() {
  const [state, setState] = useState<PushState | null>(null);
  const [here, setHere] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<{ ok: boolean; text: string } | null>(null);
  const notifications = useOptionalNotifications();
  const prefs = notifications?.prefs;
  const pushVersion = notifications?.pushVersion ?? 0;
  const notifyPushChanged = notifications?.notifyPushChanged;

  const load = useCallback(async () => {
    try {
      const [next, endpoint] = await Promise.all([getPushState(), currentEndpoint().catch(() => null)]);
      setState(next);
      setHere(endpoint);
    } catch {
      setState({ available: false, public_key: '', subscriptions: [] });
    }
  }, []);

  // Again when push was switched on or off elsewhere (the offer, another tab).
  useEffect(() => { void load(); }, [load, pushVersion]);

  if (!state?.available) return null;

  const supported = pushSupported();
  const onHere = Boolean(here && state.subscriptions.some((s) => s.endpoint === here));
  const others = state.subscriptions.filter((s) => s.endpoint !== here);

  const run = async (work: () => Promise<void>, done?: string) => {
    setBusy(true);
    setNote(null);
    try {
      await work();
      if (done) setNote({ ok: true, text: done });
    } catch (err) {
      setNote({ ok: false, text: errorMessage(err, err instanceof Error ? err.message : tr('ui.pushCard.thatDidNotWork')) });
    } finally {
      await load();
      setBusy(false);
    }
  };

  return (
    <div className="mt-5 rounded-[14px] border border-line bg-panel">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2 px-4 py-3">
        <div className="min-w-0 flex-1 basis-[200px]">
          <h2 className="text-[13.5px] font-medium">{tr('ui.pushCard.pushToThisDevice')}</h2>
          <p className="mt-0.5 text-[12px] leading-snug text-fg-dim">
            {supported
              ? tr('ui.pushCard.approvalsAgentAlertsAndTask')
              : tr('ui.pushCard.thisBrowserCanTReceive')}
          </p>
        </div>
        {onHere && (
          <button
            type="button"
            disabled={busy}
            onClick={() => void run(sendTestPush, tr('ui.pushCard.sentItShouldAppearIn'))}
            className="h-9 rounded-lg px-2.5 text-[12.5px] text-fg-dim hover:bg-panel-2 hover:text-fg disabled:opacity-60 md:h-8"
          >
            {tr('ui.pushCard.sendTest')}
          </button>
        )}
        <Toggle
          label={tr('ui.pushCard.pushToThisDevice')}
          checked={onHere}
          disabled={busy || !supported}
          onChange={(on) => void run(async () => {
            try {
              if (on) await enablePush(state.public_key, prefs ? mutedEvents(prefs) : []);
              else await disablePush();
            } finally {
              notifyPushChanged?.();
            }
          })}
        />
      </div>
      {note && <p role={note.ok ? 'status' : 'alert'} className={`px-4 pb-3 text-[12.5px] ${note.ok ? 'text-fg-dim' : 'text-danger-ink'}`}>{note.text}</p>}
      {others.length > 0 && (
        <ul className="border-t border-line">
          {others.map((device) => (
            <li key={device.id} className="flex items-center gap-3 border-b border-line px-4 py-2.5 text-[13px] last:border-b-0">
              <span className="min-w-0 flex-1 truncate">{device.label}</span>
              <button
                type="button"
                disabled={busy}
                onClick={() => void run(() => removePushDevice(device.id))}
                className="text-[12.5px] text-fg-dim hover:text-fg disabled:opacity-60"
              >
                {tr('ui.pushCard.turnOff')}
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
