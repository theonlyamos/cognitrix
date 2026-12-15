import { useCallback, useEffect, useRef } from 'react';

/**
 * How often streamed words are put on the page, in milliseconds.
 *
 * A model can send a hundred pieces of text a second. Drawing each one as it
 * arrived (the chat page run again, the chat laid out and painted again) kept
 * a processor core busy for as long as a reply was being written. The first
 * words still show at once; after that they are added in small groups, often
 * enough that the text still reads as flowing.
 */
export const STREAM_FLUSH_MS = 60;

export interface GroupedText {
  /** Words that just arrived. */
  add: (text: string) => void;
  /** Put what is waiting on the page now (before anything else changes the chat). */
  flush: () => void;
}

/**
 * Collects streamed text and hands it to `apply` in groups, at most once
 * every STREAM_FLUSH_MS. Text that arrives after a quiet moment is applied
 * straight away. Call `flush()` before any other change to what the text is
 * part of, so things stay in the order they came.
 */
export function useGroupedText(apply: (text: string) => void): GroupedText {
  const applyRef = useRef(apply);
  applyRef.current = apply;
  const waiting = useRef('');
  const timer = useRef<number | null>(null);
  const last = useRef(0);

  const flush = useCallback(() => {
    if (timer.current !== null) {
      window.clearTimeout(timer.current);
      timer.current = null;
    }
    const text = waiting.current;
    if (!text) return;
    waiting.current = '';
    last.current = Date.now();
    applyRef.current(text);
  }, []);

  const add = useCallback((text: string) => {
    waiting.current += text;
    if (timer.current !== null) return;
    const wait = STREAM_FLUSH_MS - (Date.now() - last.current);
    if (wait <= 0) flush();
    else timer.current = window.setTimeout(flush, wait);
  }, [flush]);

  useEffect(() => () => {
    if (timer.current !== null) window.clearTimeout(timer.current);
  }, []);

  return { add, flush };
}
