import { useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useOptionalNotifications, type AppNotification } from '@/context/NotificationsContext';
import { desktop } from '@/lib/desktop';
import { tr } from '@/lib/i18n';

function Toast({ n, onDismiss }: { n: AppNotification; onDismiss: () => void }) {
  const navigate = useNavigate();
  const urgent = Boolean(n.urgent) || n.event === 'approval' || n.event === 'question';

  const dismissRef = useRef(onDismiss);
  dismissRef.current = onDismiss;

  // Approvals and questions stay until answered or dismissed; the rest fade.
  useEffect(() => {
    if (urgent) return;
    const id = setTimeout(() => dismissRef.current(), 7000);
    return () => clearTimeout(id);
  }, [urgent]);

  return (
    <div role="status" className="w-[336px] max-w-[calc(100vw-24px)] rounded-xl border border-line bg-panel-2 p-3.5 shadow-panel">
      <div className="flex items-start gap-2">
        <div className="min-w-0 flex-1">
          <div className="text-[13.5px] font-semibold">{n.title}</div>
          <div className="mt-1 text-[12.5px] leading-relaxed text-fg-dim break-words line-clamp-3">{n.body}</div>
        </div>
        <button type="button" aria-label={tr('ui.appAlerts.dismiss')} onClick={onDismiss} className="grid h-6 w-6 flex-none place-items-center rounded text-fg-dim hover:text-fg">
          <svg width="10" height="10" viewBox="0 0 10 10" aria-hidden="true"><path d="M0 0l10 10M10 0 0 10" stroke="currentColor" /></svg>
        </button>
      </div>
      {n.href && (
        <button
          type="button"
          onClick={() => {
            onDismiss();
            navigate(n.href!);
          }}
          className="mt-3 h-8 w-full rounded-md bg-accent text-[12.5px] font-semibold text-accent-foreground"
        >
          {urgent ? tr('ui.appAlerts.review') : tr('ui.appAlerts.open')}
        </button>
      )}
    </div>
  );
}

/** "Get notified": offered once, the first time something happened that the
 *  person would have been told about, on a browser never asked before. */
function PushOffer({ onAccept, onDecline }: { onAccept: () => Promise<boolean>; onDecline: () => void }) {
  const [busy, setBusy] = useState(false);
  return (
    <div role="status" className="w-[336px] max-w-[calc(100vw-24px)] rounded-xl border border-line bg-panel-2 p-3.5 shadow-panel">
      <div className="flex items-start gap-2.5">
        <span className="mt-0.5 grid h-7 w-7 flex-none place-items-center rounded-lg bg-accent text-accent-foreground" aria-hidden="true">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
            <path d="M6 8a6 6 0 1 1 12 0c0 7 3 9 3 9H3s3-2 3-9" />
            <path d="M10.3 21a1.94 1.94 0 0 0 3.4 0" />
          </svg>
        </span>
        <div className="min-w-0 flex-1">
          <div className="text-[13.5px] font-semibold">{tr('ui.appAlerts.getNotifiedTitle')}</div>
          <div className="mt-1 text-[12.5px] leading-relaxed text-fg-dim">{tr('ui.appAlerts.getNotifiedBody')}</div>
        </div>
      </div>
      <div className="mt-3 flex gap-2">
        <button
          type="button"
          onClick={onDecline}
          disabled={busy}
          className="h-8 flex-1 rounded-md border border-line text-[12.5px] text-fg-dim hover:text-fg disabled:opacity-60"
        >
          {tr('ui.appAlerts.notNow')}
        </button>
        <button
          type="button"
          disabled={busy}
          onClick={() => {
            setBusy(true);
            void onAccept().finally(() => setBusy(false));
          }}
          className="h-8 flex-1 rounded-md bg-accent text-[12.5px] font-semibold text-accent-foreground disabled:opacity-60"
        >
          {tr('ui.appAlerts.turnOnNotifications')}
        </button>
      </div>
    </div>
  );
}

/** In-app toasts (bottom right) and the "engine stopped" banner. */
export default function AppAlerts() {
  const ctx = useOptionalNotifications();
  if (!ctx) return null;
  const { toasts, dismissToast, engine, pushOffer, acceptPushOffer, declinePushOffer } = ctx;
  const engineDown = engine && (engine.status === 'stopped' || engine.status === 'failed');

  return (
    <>
      {engineDown && (
        <div role="alert" className="flex flex-none items-center gap-3 border-b border-danger/40 bg-danger/10 px-4 py-2 text-[13px]">
          <span className="h-2 w-2 flex-none rounded-full bg-danger" aria-hidden="true" />
          <span className="min-w-0 flex-1 truncate">
            <strong className="font-semibold">{tr('ui.appAlerts.theLocalEngineStopped')}</strong>{' '}
            <span className="text-fg-dim">{engine.error ?? tr('ui.appAlerts.chatsAndTasksArePaused')}</span>
          </span>
          <button type="button" onClick={() => desktop.openFolder('logs')} className="h-7 rounded-md border border-line px-2.5 text-[12.5px] text-fg-dim hover:text-fg">
            {tr('ui.appAlerts.openLog')}
          </button>
          <button type="button" onClick={() => desktop.restartEngine()} className="h-7 rounded-md bg-accent px-3 text-[12.5px] font-semibold text-accent-foreground">
            {tr('ui.appAlerts.restartEngine')}
          </button>
        </div>
      )}
      <div className="pointer-events-none fixed bottom-[calc(0.75rem+env(safe-area-inset-bottom,0px))] right-[calc(0.75rem+env(safe-area-inset-right,0px))] z-[60] flex flex-col gap-2">
        {pushOffer && (
          <div className="pointer-events-auto">
            <PushOffer onAccept={acceptPushOffer} onDecline={declinePushOffer} />
          </div>
        )}
        {toasts.map((n) => (
          <div key={n.id} className="pointer-events-auto">
            <Toast n={n} onDismiss={() => dismissToast(n.id)} />
          </div>
        ))}
      </div>
    </>
  );
}
