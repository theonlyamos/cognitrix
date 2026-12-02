import { useEffect, useMemo, useRef, useState } from 'react';
import { useOptionalTheme } from '@/context/ThemeContext';
import { artworkAspect, artworkColors, artworkImage, backdropFit } from '@/lib/theme/artwork';
import { useReducedMotion } from '@/hooks/useReducedMotion';
import { cn } from '@/lib/utils';

/** The theme's drawing as an image, painted in the theme's colours for the surface it sits on. */
function useArtworkSrc(surface: 'bg' | 'panel') {
  const artwork = useOptionalTheme()?.artwork ?? null;
  const still = useReducedMotion();
  return useMemo(() => {
    if (!artwork) return null;
    return {
      src: artworkImage(artwork.svg, artworkColors(artwork.tokens, artwork.tokens[surface]), still),
      strength: artwork.strength,
      aspect: artworkAspect(artwork.svg),
    };
  }, [artwork, surface, still]);
}

/** A band at the top of the sidebar that fades out under the first items. */
export function SidebarArtwork({ className }: { className?: string }) {
  const art = useArtworkSrc('panel');
  if (!art) return null;
  // The band gets its own room (the spacer) and only fades out under the first label.
  return (
    <>
      <div
        aria-hidden="true"
        data-testid="sidebar-artwork"
        className={cn('pointer-events-none absolute inset-x-0 top-0 z-0 h-[96px] overflow-hidden [mask-image:linear-gradient(#000_55%,transparent)]', className)}
        style={{ opacity: art.strength }}
      >
        <img src={art.src} alt="" draggable={false} className="h-full w-full select-none object-cover object-bottom" />
      </div>
      <div aria-hidden="true" className={cn('h-[76px] flex-none md:h-[54px]', className)} />
    </>
  );
}

/** A larger scene above a new chat's greeting and on the Dashboard. */
export function ArtworkScene({ className, fade = 'round' }: { className?: string; fade?: 'round' | 'left' }) {
  const art = useArtworkSrc('bg');
  if (!art) return null;
  return (
    <div
      aria-hidden="true"
      data-testid="artwork-scene"
      className={cn(
        'pointer-events-none overflow-hidden',
        fade === 'round'
          ? '[mask-image:radial-gradient(ellipse_62%_78%_at_50%_55%,#000_55%,transparent_100%)]'
          : '[mask-image:linear-gradient(to_right,transparent,#000_35%)]',
        className,
      )}
      style={{ opacity: art.strength }}
    >
      <img src={art.src} alt="" draggable={false} className="h-full w-full select-none object-cover" />
    </div>
  );
}

/**
 * The drawing behind a whole chat, faint, staying put while messages scroll
 * over it. It covers the thread from the bottom up and fades in gradually
 * from the top, so there is no band where it starts. A drawing too wide to
 * fill the height without losing its sides stops short and its own top edge
 * fades out too.
 */
export function ChatHorizon({ className }: { className?: string }) {
  const art = useArtworkSrc('bg');
  const box = useRef<HTMLDivElement>(null);
  const [size, setSize] = useState<{ w: number; h: number } | null>(null);
  const shown = !!art;

  useEffect(() => {
    const el = box.current;
    if (!el) return;
    const measure = () => setSize((old) => {
      const w = el.clientWidth;
      const h = el.clientHeight;
      return old && old.w === w && old.h === h ? old : { w, h };
    });
    measure();
    if (typeof ResizeObserver === 'undefined') return;
    const watcher = new ResizeObserver(measure);
    watcher.observe(el);
    return () => watcher.disconnect();
  }, [shown]);

  if (!art) return null;
  const fit = size && size.w > 0 && size.h > 0 ? backdropFit(size.w, size.h, art.aspect, size.w < 640 ? 2 : 1.3) : null;
  return (
    <div
      ref={box}
      aria-hidden="true"
      data-testid="chat-horizon"
      className={cn(
        'pointer-events-none absolute inset-0 z-0 overflow-hidden',
        '[mask-image:linear-gradient(to_bottom,rgba(0,0,0,0.12),rgba(0,0,0,0.5)_30%,rgba(0,0,0,0.85)_55%,#000_75%)]',
        className,
      )}
      style={{ opacity: art.strength * 0.4 }}
    >
      {fit && (
        <img
          src={art.src}
          alt=""
          draggable={false}
          data-reaches-top={fit.reachesTop ? 'true' : 'false'}
          className={cn(
            'absolute bottom-0 left-1/2 max-w-none -translate-x-1/2 select-none',
            !fit.reachesTop && '[mask-image:linear-gradient(to_bottom,transparent,#000_35%)]',
          )}
          style={{ width: fit.width, height: fit.height }}
        />
      )}
    </div>
  );
}
