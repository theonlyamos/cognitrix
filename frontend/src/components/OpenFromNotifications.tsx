import { useEffect } from 'react';
import { useNavigate } from 'react-router-dom';
import { safeAppPath } from '@/lib/desktop';

/** A message from the service worker asking this window to show a page. */
interface OpenMessage {
  type: 'cognitrix:open';
  url: string;
}

const isOpenMessage = (data: unknown): data is OpenMessage =>
  Boolean(data) && (data as OpenMessage).type === 'cognitrix:open' && typeof (data as OpenMessage).url === 'string';

/** A page of this site to open, or null (other sites, "//host", "/\host"). */
const inApp = (url: unknown): string | null => safeAppPath(url);

/** Only our own worker (/sw.js on this origin) may ask. */
function fromOurWorker(event: MessageEvent): boolean {
  if (event.origin && event.origin !== window.location.origin) return false;
  if (typeof ServiceWorker === 'undefined' || !(event.source instanceof ServiceWorker)) return false;
  try {
    const script = new URL(event.source.scriptURL);
    return script.origin === window.location.origin && script.pathname === '/sw.js';
  } catch {
    return false;
  }
}

/** Opens the page a pressed notification points at inside the running app
 *  (no reload, so an unsent message stays in its box). The service worker
 *  asks over postMessage and reloads the window itself only when no answer
 *  comes back (sw.js). Page notifications without a worker ask with a
 *  `cognitrix:open` window event. */
export default function OpenFromNotifications() {
  const navigate = useNavigate();
  useEffect(() => {
    const onWorker = (event: MessageEvent) => {
      if (!isOpenMessage(event.data) || !fromOurWorker(event)) return;
      const path = inApp(event.data.url);
      if (!path) return;  // no answer: the worker opens it some other way
      navigate(path);
      event.ports?.[0]?.postMessage({ type: 'cognitrix:opened' });
    };
    const onWindow = (event: Event) => {
      const path = inApp((event as CustomEvent<unknown>).detail);
      if (path) navigate(path);
    };
    const worker = typeof navigator !== 'undefined' && 'serviceWorker' in navigator ? navigator.serviceWorker : null;
    worker?.addEventListener('message', onWorker);
    window.addEventListener('cognitrix:open', onWindow);
    return () => {
      worker?.removeEventListener('message', onWorker);
      window.removeEventListener('cognitrix:open', onWindow);
    };
  }, [navigate]);
  return null;
}
