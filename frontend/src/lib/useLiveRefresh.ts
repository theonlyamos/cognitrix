import { useEffect, useRef } from 'react';

/** How often an open project page checks for chats that started, finished or now wait on the person. */
const REFRESH_MS = 15_000;

/** Calls ``refresh`` every few seconds while the page is visible, and right away when it comes back into view. */
export function useLiveRefresh(refresh: () => void) {
  const latest = useRef(refresh);
  latest.current = refresh;
  useEffect(() => {
    const tick = () => { if (document.visibilityState === 'visible') latest.current(); };
    const timer = window.setInterval(tick, REFRESH_MS);
    window.addEventListener('focus', tick);
    document.addEventListener('visibilitychange', tick);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener('focus', tick);
      document.removeEventListener('visibilitychange', tick);
    };
  }, []);
}
