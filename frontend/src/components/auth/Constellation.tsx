import { useEffect, useState } from 'react';
import { cn } from '@/lib/utils';

/** A device on the map: ``me`` is this device, ``on`` another in the group,
 *  ``ghost`` one that could be added, ``new`` this device while it joins. */
export interface Star {
  x: number;
  y: number;
  label?: string;
  sub?: string;
  state: 'me' | 'on' | 'ghost' | 'new';
}

/** [from, to, kind]: a pairing line between two stars (indexes into ``stars``). */
export type Link = [number, number, ('ghost' | 'new')?];

/** Devices drawn as stars, pairing drawn as the line between them. Coordinates
 *  are in the ``width`` x ``height`` box; the drawing scales to fit its parent. */
export function Constellation({ stars, links, width = 760, height = 800, rings, className }: {
  stars: Star[];
  links: Link[];
  width?: number;
  height?: number;
  /** Faint orbits around the first star (first run: where other devices could go). */
  rings?: number[];
  className?: string;
}) {
  const centre = stars[0];
  // On a phone the map is a short band: bigger words so they stay readable.
  const narrow = useNarrow();
  const big = narrow ? 1.5 : 1;
  // Fit the drawing to its stars (and room for their labels) so a small box,
  // like the band on a phone, still shows them at a readable size.
  const xs = stars.map((s) => s.x);
  const ys = stars.map((s) => s.y);
  const left = Math.max(0, Math.min(...xs) - 60);
  const top = Math.max(0, Math.min(...ys) - 60);
  const right = Math.min(width + 120, Math.max(...stars.map((s) => s.x + (s.label ? 20 + s.label.length * 9 * big : 20))) + 30);
  const bottom = Math.min(height, Math.max(...ys) + 60);
  // Never zoom in past a calm size: a lone star shouldn't fill a desktop screen.
  const w = Math.max(narrow ? 560 : 640, right - left);
  const h = Math.max(narrow ? 380 : 440, bottom - top);
  const box = stars.length
    ? `${(left + right) / 2 - w / 2} ${(top + bottom) / 2 - h / 2} ${w} ${h}`
    : `0 0 ${width} ${height}`;
  return (
    <svg viewBox={box} preserveAspectRatio="xMidYMid meet" overflow="visible" aria-hidden className={cn('h-full w-full', className)}>
      {rings && centre && rings.map((r) => (
        <circle key={r} cx={centre.x} cy={centre.y} r={r} fill="none" stroke="rgb(var(--fg-rgb) / .16)" strokeDasharray="2 8" />
      ))}
      {links.map(([a, b, kind], i) => {
        const A = stars[a];
        const B = stars[b];
        if (!A || !B) return null;
        return (
          <line key={i} x1={A.x} y1={A.y} x2={B.x} y2={B.y}
            stroke={kind === 'new' ? 'var(--accent)' : kind === 'ghost' ? 'rgb(var(--fg-rgb) / .3)' : 'rgb(var(--accent-ink-rgb) / .75)'}
            strokeWidth={kind === 'ghost' ? 1 : 2}
            strokeDasharray={kind === 'new' ? '8 12' : kind === 'ghost' ? '3 7' : undefined}
            className={kind === 'new' ? 'auth-draw' : undefined} />
        );
      })}
      {stars.map((s, i) => {
        const lit = s.state === 'me' || s.state === 'new';
        return (
          <g key={i}>
            {s.state === 'ghost' ? (
              <circle cx={s.x} cy={s.y} r={9} fill="none" stroke="rgb(var(--fg-dim-rgb))" strokeDasharray="3 4" />
            ) : (
              <>
                {lit && <circle cx={s.x} cy={s.y} r={14} fill="var(--accent)" className="auth-pulse" />}
                <circle cx={s.x} cy={s.y} r={lit ? 13 : 9} fill={lit ? 'var(--accent)' : 'var(--fg)'} stroke="var(--bg)" strokeWidth={3} />
              </>
            )}
            {s.label && (
              <text x={s.x + 20} y={s.y - 2 * big} fill={s.state === 'ghost' ? 'var(--fg-dim)' : 'var(--fg)'}
                stroke="var(--bg)" strokeWidth={5} strokeLinejoin="round" paintOrder="stroke"
                fontSize={16 * big} fontWeight={700} fontFamily="'Space Grotesk', system-ui, sans-serif">{s.label}</text>
            )}
            {s.sub && (
              <text x={s.x + 20} y={s.y + 16 * big} fill="var(--fg-dim)" stroke="var(--bg)" strokeWidth={4} strokeLinejoin="round"
                paintOrder="stroke" fontSize={12 * big} fontFamily="'JetBrains Mono', ui-monospace, monospace">{s.sub}</text>
            )}
          </g>
        );
      })}
    </svg>
  );
}

function useNarrow(): boolean {
  const query = '(max-width: 640px)';
  const [narrow, setNarrow] = useState(() => typeof window !== 'undefined' && !!window.matchMedia?.(query).matches);
  useEffect(() => {
    const list = window.matchMedia?.(query);
    if (!list) return;
    const on = () => setNarrow(list.matches);
    list.addEventListener?.('change', on);
    return () => list.removeEventListener?.('change', on);
  }, []);
  return narrow;
}
