import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';

/** How close to the end still counts as "at the bottom", in pixels. */
const NEAR_END = 24;

const distanceToEnd = (el: HTMLElement) => el.scrollHeight - el.scrollTop - el.clientHeight;

/**
 * Keep a scrolling log pinned to its newest content, but only while the person
 * is at the bottom. Scrolling up (wheel, touch, keys, scrollbar) lets go at
 * once, even mid-stream; scrolling back down to the end, or calling `follow()`
 * (a "jump to latest" button, sending a message), picks it up again.
 *
 * Anything that makes the content taller follows while pinned: new messages,
 * streamed text, cards that show up under the last message, images that load.
 *
 * `enabled: false` pauses the following (the content still isn't pulled);
 * `resetKey` re-pins and jumps to the end when it changes (another chat).
 * Put the returned `ref` on the scrolling element (it may mount later).
 */
export function useStickToBottom(
  { enabled = true, resetKey }: { enabled?: boolean; resetKey?: unknown } = {},
) {
  const [el, setEl] = useState<HTMLElement | null>(null);
  const scrollerRef = useRef<HTMLElement | null>(null);
  scrollerRef.current = el;
  const ref = useCallback((node: HTMLElement | null) => setEl(node), []);
  const following = useRef(true);
  const [atBottom, setAtBottom] = useState(true);
  const enabledRef = useRef(enabled);
  enabledRef.current = enabled;

  const setFollowing = useCallback((value: boolean) => {
    following.current = value;
    setAtBottom(value);
  }, []);

  // Where we last saw (or put) the scroll position, to tell the person's
  // scrolling apart from our own.
  const lastTop = useRef(0);
  const toEnd = useCallback((smooth = false) => {
    const node = scrollerRef.current;
    if (!node) return;
    if (smooth && typeof node.scrollTo === 'function') node.scrollTo({ top: node.scrollHeight, behavior: 'smooth' });
    else { node.scrollTop = node.scrollHeight; lastTop.current = node.scrollTop; }
  }, []);

  /** Pin to the bottom again and go there. */
  const follow = useCallback((smooth = false) => {
    setFollowing(true);
    toEnd(smooth);
  }, [setFollowing, toEnd]);

  // Watch the person's own scrolling.
  useEffect(() => {
    if (!el) return;
    lastTop.current = el.scrollTop;
    let lastHeight = el.scrollHeight;
    const onScroll = () => {
      const top = el.scrollTop;
      const height = el.scrollHeight;
      // Moved up while the content didn't shrink (shrinking can clamp the
      // position on its own): that's the person, even a nudge near the end.
      // A smooth jump down to the end only ever moves down, so it keeps
      // following; reaching the end moving down (or by a shrink) re-pins.
      if (top < lastTop.current - 1 && height >= lastHeight) {
        if (following.current) setFollowing(false);
      } else if (distanceToEnd(el) <= NEAR_END) {
        if (!following.current) setFollowing(true);
      }
      lastTop.current = top;
      lastHeight = height;
    };
    // Let go before the scroll event lands, so a reply growing in the same
    // frame can't drag the page back down under a small trackpad nudge.
    const letGo = () => { if (following.current && el.scrollHeight > el.clientHeight + 1) setFollowing(false); };
    const onWheel = (e: WheelEvent) => { if (e.deltaY < 0) letGo(); };
    let touchY: number | null = null;
    const onTouchStart = (e: TouchEvent) => { touchY = e.touches[0]?.clientY ?? null; };
    const onTouchMove = (e: TouchEvent) => {
      const y = e.touches[0]?.clientY;
      if (touchY != null && y != null && y > touchY + 2) letGo(); // finger down = content scrolls up
      touchY = y ?? touchY;
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.target instanceof HTMLElement && e.target.closest('input, textarea, [contenteditable="true"], select')) return;
      if (e.key === 'ArrowUp' || e.key === 'PageUp' || e.key === 'Home') letGo();
    };
    el.addEventListener('scroll', onScroll, { passive: true });
    el.addEventListener('wheel', onWheel, { passive: true });
    el.addEventListener('touchstart', onTouchStart, { passive: true });
    el.addEventListener('touchmove', onTouchMove, { passive: true });
    el.addEventListener('keydown', onKey);
    return () => {
      el.removeEventListener('scroll', onScroll);
      el.removeEventListener('wheel', onWheel);
      el.removeEventListener('touchstart', onTouchStart);
      el.removeEventListener('touchmove', onTouchMove);
      el.removeEventListener('keydown', onKey);
    };
  }, [el, setFollowing]);

  // Follow anything that makes the content taller while pinned.
  useEffect(() => {
    if (!el || typeof ResizeObserver === 'undefined') return;
    const stick = () => {
      if (following.current && enabledRef.current) { el.scrollTop = el.scrollHeight; lastTop.current = el.scrollTop; }
    };
    const sizes = new ResizeObserver(stick);
    const watchChildren = () => {
      sizes.disconnect();
      sizes.observe(el);
      for (const child of Array.from(el.children)) sizes.observe(child);
    };
    watchChildren();
    const children = typeof MutationObserver === 'undefined' ? null : new MutationObserver(() => { watchChildren(); stick(); });
    children?.observe(el, { childList: true });
    stick();
    return () => { sizes.disconnect(); children?.disconnect(); };
  }, [el]);

  // Switching on (a reply starts streaming) or another chat: catch up.
  useLayoutEffect(() => {
    if (enabled && following.current) toEnd();
  }, [enabled, toEnd]);
  const firstReset = useRef(true);
  useLayoutEffect(() => {
    if (firstReset.current) { firstReset.current = false; return; }
    follow();
  }, [resetKey, follow]);

  /** Call after rendering new content when a ResizeObserver may not fire (tests, old browsers). */
  const stickNow = useCallback(() => {
    if (following.current && enabledRef.current) toEnd();
  }, [toEnd]);

  return { ref, atBottom, follow, stickNow, followingRef: following };
}
