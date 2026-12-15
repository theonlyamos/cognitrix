import { useEffect } from 'react';
import { useNavigate } from 'react-router-dom';

/** A message from the service worker asking this window to show a page. */
interface OpenMessage {
  type: 'cognitrix:open';
  url: string;
}

const isOpenMessage = (data: unknown): data is OpenMessage =>
  Boolean(data) && (data as OpenMessage).type === 'cognitrix:open' && typeof (data as OpenMessage).url === 'string';

const inApp = (url: string) => url.startsWith('/') && !url.startsWith('//');

/** Opens the page a pressed notification points at inside the running app
 *  (no reload, so an unsent message stays in its box). The service worker
 *  asks over postMessage and reloads the window itself only when no answer
 *  comes back (sw.js). Page notifications without a worker ask with a
 *  `cognitrix:open` window event. */
export default function OpenFromNotifications() {
  const navigate = useNavigate();
  useEffect(() => {
    const open = (url: string) => {
      if (inApp(url)) navigate(url);
    };
    const onWorker = (event: MessageEvent) => {
      if (!isOpenMessage(event.data)) return;
      open(event.data.url);
      event.ports?.[0]?.postMessage({ type: 'cognitrix:opened' });
    };
    const onWindow = (event: Event) => {
      const url = (event as CustomEvent<unknown>).detail;
      if (typeof url === 'string') open(url);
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
