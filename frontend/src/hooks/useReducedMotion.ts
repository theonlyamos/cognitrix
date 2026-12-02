import { useEffect, useState } from 'react';
import { prefersReducedMotion } from '@/lib/theme/artwork';

/** Whether the computer asks for less motion, following changes while the app is open. */
export function useReducedMotion(): boolean {
  const [reduced, setReduced] = useState(prefersReducedMotion);
  useEffect(() => {
    let query: MediaQueryList | undefined;
    try {
      query = window.matchMedia?.('(prefers-reduced-motion: reduce)');
    } catch {
      return undefined;
    }
    if (!query) return undefined;
    const onChange = () => setReduced(query.matches);
    onChange();
    query.addEventListener?.('change', onChange);
    return () => query.removeEventListener?.('change', onChange);
  }, []);
  return reduced;
}
