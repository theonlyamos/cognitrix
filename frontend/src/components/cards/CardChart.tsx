import { useId, useMemo, useState, type KeyboardEvent } from 'react';
import { dateLocale, tr } from '@/lib/i18n';
import { cn } from '@/lib/utils';

export type CardChartKind = 'bar' | 'line' | 'area' | 'pie' | 'scatter';

export interface CardChartReferenceLine {
  value: number;
  label?: string;
}

export interface CardChartSeries {
  name: string;
  values: number[];
}

export interface CardChartData {
  type?: 'chart';
  kind: CardChartKind;
  title?: string;
  unit?: string;
  labels: string[];
  series: CardChartSeries[];
  referenceLine?: CardChartReferenceLine;
}

export interface CardChartProps {
  chart: CardChartData;
  referenceLine?: CardChartReferenceLine;
  selectedIndex?: number;
  onSelectPoint?: (index: number, label: string) => void;
}

/** Unified chart series tokens from app.css (--chart-1..5). */
export const CHART_SERIES_COLORS = [
  'var(--chart-1)',
  'var(--chart-2)',
  'var(--chart-3)',
  'var(--chart-4)',
  'var(--chart-5)',
] as const;

/** Stroke dash patterns paired with series index so multi-series lines never rely on color alone. */
const SERIES_DASHES: readonly (string | undefined)[] = [
  undefined,
  '6 3',
  '2 2.5',
  '8 3 2 3',
  '4 4',
];

type MarkerShape = 'circle' | 'square' | 'diamond' | 'triangle' | 'cross';
const SERIES_MARKERS: readonly MarkerShape[] = ['circle', 'square', 'diamond', 'triangle', 'cross'];

const fmt = (n: number): string => {
  if (!Number.isFinite(n)) return '0';
  const abs = Math.abs(n);
  if (abs >= 1_000_000) return `${(n / 1_000_000).toFixed(abs >= 10_000_000 ? 0 : 1)}M`;
  if (abs >= 10_000) return `${(n / 1000).toFixed(abs >= 100_000 ? 0 : 1)}k`;
  return Number.isInteger(n)
    ? n.toLocaleString(dateLocale())
    : n.toLocaleString(dateLocale(), { maximumFractionDigits: 2 });
};

function niceBound(value: number): number {
  if (value === 0) return 0;
  const sign = value < 0 ? -1 : 1;
  const abs = Math.abs(value);
  const pow = 10 ** Math.floor(Math.log10(abs));
  const step = [1, 2, 2.5, 5, 10].find((s) => s * pow >= abs) ?? 10;
  return sign * step * pow;
}

function seriesColor(index: number): string {
  return CHART_SERIES_COLORS[index % CHART_SERIES_COLORS.length];
}

function seriesDash(index: number, multiSeries: boolean): string | undefined {
  return multiSeries ? SERIES_DASHES[index % SERIES_DASHES.length] : undefined;
}

function seriesMarker(index: number): MarkerShape {
  return SERIES_MARKERS[index % SERIES_MARKERS.length];
}

/** SVG geometric marker drawn with paths/circles (avoids extra <rect> nodes). */
function PointMarker({
  cx,
  cy,
  shape,
  color,
  size = 3.5,
  emphasized = false,
}: {
  cx: number;
  cy: number;
  shape: MarkerShape;
  color: string;
  size?: number;
  emphasized?: boolean;
}) {
  const r = emphasized ? size + 1.5 : size;
  const stroke = emphasized ? 'var(--fg)' : 'var(--panel)';
  const strokeWidth = emphasized ? 1.5 : 1;

  switch (shape) {
    case 'circle':
      return <circle cx={cx} cy={cy} r={r} fill={color} stroke={stroke} strokeWidth={strokeWidth} data-marker="circle" />;
    case 'square': {
      const d = `M ${cx - r} ${cy - r} H ${cx + r} V ${cy + r} H ${cx - r} Z`;
      return <path d={d} fill={color} stroke={stroke} strokeWidth={strokeWidth} data-marker="square" />;
    }
    case 'diamond': {
      const dr = r * 1.15;
      const d = `M ${cx} ${cy - dr} L ${cx + dr} ${cy} L ${cx} ${cy + dr} L ${cx - dr} ${cy} Z`;
      return <path d={d} fill={color} stroke={stroke} strokeWidth={strokeWidth} data-marker="diamond" />;
    }
    case 'triangle': {
      const dr = r * 1.15;
      const d = `M ${cx} ${cy - dr} L ${cx + dr} ${cy + dr * 0.85} L ${cx - dr} ${cy + dr * 0.85} Z`;
      return <path d={d} fill={color} stroke={stroke} strokeWidth={strokeWidth} data-marker="triangle" />;
    }
    case 'cross': {
      const d = `M ${cx - r} ${cy} H ${cx + r} M ${cx} ${cy - r} V ${cy + r}`;
      return (
        <path
          d={d}
          fill="none"
          stroke={color}
          strokeWidth={emphasized ? 2.4 : 2}
          strokeLinecap="round"
          data-marker="cross"
        />
      );
    }
  }
}

function LegendMarker({ index, multiSeries, showDash }: { index: number; multiSeries: boolean; showDash: boolean }) {
  const color = seriesColor(index);
  const shape = seriesMarker(index);
  const dash = seriesDash(index, multiSeries);
  return (
    <svg width="18" height="10" viewBox="0 0 18 10" aria-hidden="true" className="flex-none">
      {showDash && (
        <line
          x1="1"
          y1="5"
          x2="17"
          y2="5"
          stroke={color}
          strokeWidth="2"
          strokeDasharray={dash}
          strokeLinecap="round"
        />
      )}
      <PointMarker cx={9} cy={5} shape={shape} color={color} size={3} />
    </svg>
  );
}

function InspectTooltip({
  label,
  items,
  unit,
  isSelected,
}: {
  label: string;
  items: Array<{ name: string; value: number; color: string; index: number; pct?: number }>;
  unit?: string;
  isSelected: boolean;
}) {
  return (
    <div
      role="status"
      aria-live="polite"
      data-testid="chart-tooltip"
      className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 rounded-md border border-line bg-panel px-2.5 py-1.5 text-[12px] text-fg"
    >
      <span className="font-mono text-[11px] font-semibold text-fg">
        {label}
        {isSelected && <span className="ml-1.5 text-accent-ink">(selected)</span>}
      </span>
      {items.map((item) => (
        <span key={item.index} className="inline-flex items-center gap-1.5 font-mono text-[11.5px] tabular-nums">
          <LegendMarker index={item.index} multiSeries={items.length > 1} showDash={false} />
          {item.name && <span className="font-sans text-fg-dim">{item.name}:</span>}
          <span className="text-fg">
            {fmt(item.value)}
            {unit ? ` ${unit}` : ''}
            {item.pct !== undefined ? ` (${item.pct}%)` : ''}
          </span>
        </span>
      ))}
    </div>
  );
}

function PieChart({
  chart,
  selectedIndex,
  onSelectPoint,
}: {
  chart: CardChartData;
  selectedIndex?: number;
  onSelectPoint?: (index: number, label: string) => void;
}) {
  const [inspectedIndex, setInspectedIndex] = useState<number | null>(null);
  const rawValues = chart.series[0]?.values ?? [];
  const values = chart.labels.map((_, i) => Math.max(0, Number.isFinite(rawValues[i]) ? rawValues[i] : 0));
  const rawTotal = values.reduce((a, b) => a + b, 0);
  const hasPositiveTotal = rawTotal > 0;
  const total = hasPositiveTotal ? rawTotal : 1;
  const n = chart.labels.length;
  const validInspected =
    inspectedIndex !== null && inspectedIndex >= 0 && inspectedIndex < n ? inspectedIndex : null;
  const activeIndex =
    validInspected ?? (selectedIndex !== undefined && selectedIndex >= 0 && selectedIndex < n ? selectedIndex : null);

  const handleKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.target !== e.currentTarget) return;
    if (!n) return;
    if (e.key === 'ArrowRight') {
      e.preventDefault();
      setInspectedIndex((prev) => {
        const clampedPrev = prev !== null && prev >= 0 && prev < n ? prev : null;
        const base = clampedPrev ?? activeIndex;
        return base === null ? 0 : (base + 1) % n;
      });
    } else if (e.key === 'ArrowLeft') {
      e.preventDefault();
      setInspectedIndex((prev) => {
        const clampedPrev = prev !== null && prev >= 0 && prev < n ? prev : null;
        const base = clampedPrev ?? activeIndex;
        return base === null ? n - 1 : (base - 1 + n) % n;
      });
    } else if (e.key === 'Home') {
      e.preventDefault();
      setInspectedIndex(0);
    } else if (e.key === 'End') {
      e.preventDefault();
      setInspectedIndex(n - 1);
    } else if ((e.key === 'Enter' || e.key === ' ') && activeIndex !== null) {
      e.preventDefault();
      onSelectPoint?.(activeIndex, chart.labels[activeIndex]);
    } else if (e.key === 'Escape') {
      setInspectedIndex(null);
    }
  };

  let angle = -Math.PI / 2;
  const slices = hasPositiveTotal
    ? values.map((v, i) => {
        const start = angle;
        const sweep = (v / total) * Math.PI * 2;
        angle += sweep;
        const large = sweep > Math.PI ? 1 : 0;
        const isActive = activeIndex === i;
        const isSelected = selectedIndex === i;
        const radius = isActive || isSelected ? 54 : 50;
        const p = (a: number) => `${60 + radius * Math.cos(a)} ${60 + radius * Math.sin(a)}`;
        const d =
          values.length === 1 || v === rawTotal
            ? `M 60 ${60 - radius} A ${radius} ${radius} 0 1 1 59.99 ${60 - radius} Z`
            : `M 60 60 L ${p(start)} A ${radius} ${radius} 0 ${large} 1 ${p(angle)} Z`;
        return (
          <path
            key={i}
            d={d}
            fill={seriesColor(i)}
            stroke={isSelected ? 'var(--fg)' : 'var(--panel)'}
            strokeWidth={isSelected ? '2.5' : '1.5'}
            data-point-index={i}
            data-selected={isSelected ? 'true' : undefined}
            className={cn(
              'cursor-pointer transition-opacity motion-reduce:transition-none',
              activeIndex !== null && !isActive && 'opacity-75',
            )}
            onMouseEnter={() => setInspectedIndex(i)}
            onClick={() => {
              setInspectedIndex(i);
              onSelectPoint?.(i, chart.labels[i]);
            }}
          />
        );
      })
    : null;

  const activePct =
    activeIndex !== null && hasPositiveTotal ? Math.round((values[activeIndex] / rawTotal) * 100) : 0;

  return (
    <div
      tabIndex={0}
      role="group"
      aria-label={chart.title || tr('ui.cards.cardChart.pieChart')}
      onKeyDown={handleKeyDown}
      onMouseLeave={() => setInspectedIndex(null)}
      className="min-h-[180px] rounded-md p-1 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      <div className="flex flex-wrap items-center gap-5">
        <svg
          viewBox="0 0 120 120"
          width="132"
          height="132"
          role="img"
          aria-label={chart.title || tr('ui.cards.cardChart.pieChart')}
        >
          {hasPositiveTotal ? (
            slices
          ) : (
            <circle
              cx="60"
              cy="60"
              r="50"
              fill="none"
              stroke="var(--line)"
              strokeWidth="2"
              strokeDasharray="4 4"
              data-testid="pie-empty-ring"
            />
          )}
        </svg>
        <ul className="space-y-1.5 text-[12.5px]">
          {chart.labels.map((label, i) => {
            const isSelected = selectedIndex === i;
            const isActive = activeIndex === i;
            const pct = hasPositiveTotal ? Math.round((values[i] / rawTotal) * 100) : 0;
            return (
              <li key={i}>
                <button
                  type="button"
                  onMouseEnter={() => setInspectedIndex(i)}
                  onFocus={() => setInspectedIndex(i)}
                  onClick={() => {
                    setInspectedIndex(i);
                    onSelectPoint?.(i, label);
                  }}
                  aria-pressed={isSelected}
                  className={cn(
                    'flex min-h-11 items-center gap-2 rounded px-1.5 py-0.5 text-left transition-colors motion-reduce:transition-none md:min-h-6',
                    isActive || isSelected ? 'bg-panel-2 text-fg' : 'text-fg hover:bg-panel-2/60',
                  )}
                >
                  <LegendMarker index={i} multiSeries={false} showDash={false} />
                  <span className="font-medium">{label}</span>
                  <span className="font-mono text-[11px] tabular-nums text-fg-dim">
                    {fmt(values[i])}
                    {chart.unit ? ` ${chart.unit}` : ''} · {pct}%
                  </span>
                </button>
              </li>
            );
          })}
        </ul>
      </div>
      {activeIndex !== null && (
        <InspectTooltip
          label={chart.labels[activeIndex]}
          unit={chart.unit}
          isSelected={selectedIndex === activeIndex}
          items={[
            {
              name: chart.series[0]?.name || '',
              value: values[activeIndex],
              color: seriesColor(activeIndex),
              index: activeIndex,
              pct: activePct,
            },
          ]}
        />
      )}
    </div>
  );
}

/** Bar, line, area, pie and scatter charts drawn as tokenized SVG with non-color encodings,
 *  interactive inspect tooltip, keyboard arrow scrubbing, optional reference line, and selection. */
export function CardChart({ chart, referenceLine, selectedIndex, onSelectPoint }: CardChartProps) {
  const [inspectedIndex, setInspectedIndex] = useState<number | null>(null);
  const patternPrefix = useId().replace(/:/g, '');

  const refLine = referenceLine ?? chart.referenceLine;
  const n = chart.labels.length;
  const hasData = n > 0 && chart.series.length > 0;

  const domain = useMemo(() => {
    if (!hasData) return { min: 0, max: 1, span: 1 };
    const all = chart.series.flatMap((s) => s.values.filter((v) => Number.isFinite(v)));
    if (refLine && Number.isFinite(refLine.value)) all.push(refLine.value);
    const rawMin = Math.min(0, ...all);
    const rawMax = Math.max(0, ...all);
    const min = rawMin < 0 ? niceBound(rawMin) : 0;
    const max = rawMax > 0 ? niceBound(rawMax) : min < 0 ? 0 : 1;
    return { min, max, span: max - min || 1 };
  }, [chart.series, hasData, refLine]);

  if (!hasData) {
    return (
      <div
        role="img"
        aria-label={chart.title || tr('ui.cards.cardChart.kindChart', { kind: chart.kind })}
        className="flex min-h-[180px] items-center justify-center rounded-md border border-line bg-panel-2/40 text-[12.5px] text-fg-dim"
      >
        {tr('ui.cards.cardChart.noChartData')}
      </div>
    );
  }

  if (chart.kind === 'pie') {
    return <PieChart chart={chart} selectedIndex={selectedIndex} onSelectPoint={onSelectPoint} />;
  }

  const W = 480;
  const H = 180;
  const left = 40;
  const right = 12;
  const bottom = 24;
  const top = 16;
  const plotW = W - left - right;
  const { min, max, span } = domain;
  const y = (v: number) => top + (H - top - bottom) * (1 - (v - min) / span);
  const band = plotW / n;
  const x = (i: number) => left + band * i + band / 2;
  const ticks = [min, min + span / 2, max];
  const every = Math.max(1, Math.ceil(n / 12));
  const multiSeries = chart.series.length > 1;
  const validInspected =
    inspectedIndex !== null && inspectedIndex >= 0 && inspectedIndex < n ? inspectedIndex : null;
  const activeIndex =
    validInspected ?? (selectedIndex !== undefined && selectedIndex >= 0 && selectedIndex < n ? selectedIndex : null);

  const handleKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key === 'ArrowRight') {
      e.preventDefault();
      setInspectedIndex((prev) => {
        const clampedPrev = prev !== null && prev >= 0 && prev < n ? prev : null;
        const base = clampedPrev ?? activeIndex;
        return base === null ? 0 : (base + 1) % n;
      });
    } else if (e.key === 'ArrowLeft') {
      e.preventDefault();
      setInspectedIndex((prev) => {
        const clampedPrev = prev !== null && prev >= 0 && prev < n ? prev : null;
        const base = clampedPrev ?? activeIndex;
        return base === null ? n - 1 : (base - 1 + n) % n;
      });
    } else if (e.key === 'Home') {
      e.preventDefault();
      setInspectedIndex(0);
    } else if (e.key === 'End') {
      e.preventDefault();
      setInspectedIndex(n - 1);
    } else if ((e.key === 'Enter' || e.key === ' ') && activeIndex !== null) {
      e.preventDefault();
      onSelectPoint?.(activeIndex, chart.labels[activeIndex]);
    } else if (e.key === 'Escape') {
      setInspectedIndex(null);
    }
  };

  const chartLabel = chart.title || tr('ui.cards.cardChart.kindChart', { kind: chart.kind });
  const showAllMarkers = chart.kind === 'scatter' || n <= 24;

  return (
    <div
      tabIndex={0}
      role="group"
      aria-label={chartLabel}
      onKeyDown={handleKeyDown}
      onMouseLeave={() => setInspectedIndex(null)}
      className="min-h-[180px] rounded-md p-0.5 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      <svg
        viewBox={`0 0 ${W} ${H}`}
        className="h-auto min-h-[180px] w-full"
        role="img"
        aria-label={chartLabel}
      >
        {/* Subtle non-color hatch patterns for multi-series bar charts (uses <path>, no zero-width rects) */}
        {chart.kind === 'bar' && multiSeries && (
          <defs>
            <pattern id={`${patternPrefix}-bar-1`} width="6" height="6" patternUnits="userSpaceOnUse">
              <path d="M 0 6 L 6 0 M -1 1 L 1 -1 M 5 7 L 7 5" stroke="var(--panel)" strokeWidth="1.2" opacity="0.45" />
            </pattern>
            <pattern id={`${patternPrefix}-bar-2`} width="6" height="6" patternUnits="userSpaceOnUse">
              <path d="M 0 3 H 6" stroke="var(--panel)" strokeWidth="1.2" opacity="0.45" />
            </pattern>
            <pattern id={`${patternPrefix}-bar-3`} width="6" height="6" patternUnits="userSpaceOnUse">
              <circle cx="3" cy="3" r="1" fill="var(--panel)" opacity="0.5" />
            </pattern>
            <pattern id={`${patternPrefix}-bar-4`} width="6" height="6" patternUnits="userSpaceOnUse">
              <path d="M 0 0 L 6 6 M 6 0 L 0 6" stroke="var(--panel)" strokeWidth="1" opacity="0.4" />
            </pattern>
          </defs>
        )}

        {/* Grid lines & Y-axis ticks */}
        {ticks.map((t, i) => (
          <g key={i}>
            <line
              x1={left}
              x2={W - right}
              y1={y(t)}
              y2={y(t)}
              stroke="var(--line)"
              strokeDasharray={t === 0 ? undefined : '2 3'}
            />
            <text
              x={left - 6}
              y={y(t) + 3}
              textAnchor="end"
              fontSize="9.5"
              fill="var(--fg-dim)"
              fontFamily="var(--font-code)"
            >
              {fmt(t)}
            </text>
          </g>
        ))}

        {/* Active inspect / selection vertical guide */}
        {activeIndex !== null && (
          <line
            x1={x(activeIndex)}
            x2={x(activeIndex)}
            y1={top}
            y2={H - bottom}
            stroke="var(--fg-dim)"
            strokeWidth="1"
            strokeDasharray="2 2"
            opacity="0.65"
          />
        )}

        {/* Bar chart */}
        {chart.kind === 'bar' &&
          chart.series.map((s, si) => {
            const w = Math.min(34, (band * 0.72) / chart.series.length);
            const bw = Math.max(0.6, w - Math.min(2, w * 0.25));
            const color = seriesColor(si);
            const patternIdx = si % 5;
            return s.values.slice(0, n).map((rawV, i) => {
              const v = Number.isFinite(rawV) ? rawV : 0;
              const bx = x(i) - (w * chart.series.length) / 2 + si * w;
              const h = Math.abs(y(v) - y(0));
              const by = Math.min(y(v), y(0));
              const isSelected = selectedIndex === i;
              const isActive = activeIndex === i;
              return (
                <g key={`${si}-${i}`}>
                  <rect
                    x={bx}
                    y={by}
                    width={bw}
                    height={Math.max(1, h)}
                    rx="2"
                    fill={color}
                    fillOpacity={activeIndex !== null && !isActive ? 0.55 : 0.92}
                    stroke={isSelected ? 'var(--fg)' : isActive ? 'var(--accent-ink)' : 'none'}
                    strokeWidth={isSelected ? 1.5 : isActive ? 1 : 0}
                    data-point-index={i}
                    data-selected={isSelected ? 'true' : undefined}
                  />
                  {multiSeries && patternIdx > 0 && (
                    <rect
                      x={bx}
                      y={by}
                      width={bw}
                      height={Math.max(1, h)}
                      rx="2"
                      fill={`url(#${patternPrefix}-bar-${patternIdx})`}
                      pointerEvents="none"
                    />
                  )}
                  {n <= 12 && !multiSeries && (
                    <text
                      x={bx + bw / 2}
                      y={by - 4}
                      textAnchor="middle"
                      fontSize="9.5"
                      fill="var(--fg-dim)"
                      fontFamily="var(--font-code)"
                    >
                      {fmt(v)}
                    </text>
                  )}
                </g>
              );
            });
          })}

        {/* Line & Area charts */}
        {(chart.kind === 'line' || chart.kind === 'area') &&
          chart.series.map((s, si) => {
            const color = seriesColor(si);
            const dash = seriesDash(si, multiSeries);
            const shape = seriesMarker(si);
            const vals = s.values.slice(0, n).map((v) => (Number.isFinite(v) ? v : 0));
            const pts = vals.map((v, i) => `${x(i)},${y(v)}`).join(' ');
            const baseY = y(Math.max(min, 0));
            return (
              <g key={si} data-series-index={si}>
                {chart.kind === 'area' && vals.length > 0 && (
                  <polygon points={`${x(0)},${baseY} ${pts} ${x(vals.length - 1)},${baseY}`} fill={color} opacity="0.14" />
                )}
                <polyline
                  points={pts}
                  fill="none"
                  stroke={color}
                  strokeWidth="2"
                  strokeDasharray={dash}
                  strokeLinejoin="round"
                  strokeLinecap="round"
                  data-dash={dash ?? 'solid'}
                />
                {vals.map((v, i) => {
                  const isEmphasized = activeIndex === i || selectedIndex === i;
                  if (!showAllMarkers && !isEmphasized && i !== n - 1) return null;
                  return (
                    <PointMarker
                      key={i}
                      cx={x(i)}
                      cy={y(v)}
                      shape={shape}
                      color={color}
                      size={multiSeries ? 3.5 : 3}
                      emphasized={isEmphasized}
                    />
                  );
                })}
              </g>
            );
          })}

        {/* Scatter chart */}
        {chart.kind === 'scatter' &&
          chart.series.map((s, si) => {
            const color = seriesColor(si);
            const shape = seriesMarker(si);
            const vals = s.values.slice(0, n).map((v) => (Number.isFinite(v) ? v : 0));
            const spread = multiSeries ? (si - (chart.series.length - 1) / 2) * Math.min(8, band * 0.16) : 0;
            return (
              <g key={si} data-series-index={si}>
                {vals.map((v, i) => {
                  const isEmphasized = activeIndex === i || selectedIndex === i;
                  return (
                    <PointMarker
                      key={i}
                      cx={x(i) + spread}
                      cy={y(v)}
                      shape={shape}
                      color={color}
                      size={4}
                      emphasized={isEmphasized}
                    />
                  );
                })}
              </g>
            );
          })}

        {/* Optional reference line */}
        {refLine && Number.isFinite(refLine.value) && (
          <g data-testid="chart-reference-line">
            <line
              x1={left}
              x2={W - right}
              y1={y(refLine.value)}
              y2={y(refLine.value)}
              stroke="var(--warn-ink)"
              strokeWidth="1.5"
              strokeDasharray="5 3"
            />
            <text
              x={W - right - 2}
              y={Math.max(top + 8, y(refLine.value) - 4)}
              textAnchor="end"
              fontSize="9.5"
              fontWeight="600"
              fill="var(--warn-ink)"
              fontFamily="var(--font-code)"
            >
              {refLine.label ? `${refLine.label} (${fmt(refLine.value)})` : fmt(refLine.value)}
            </text>
          </g>
        )}

        {/* X-axis labels */}
        {chart.labels.map((label, i) =>
          i % every === 0 ? (
            <text
              key={i}
              x={x(i)}
              y={H - 6}
              textAnchor="middle"
              fontSize="10"
              fill={activeIndex === i || selectedIndex === i ? 'var(--fg)' : 'var(--fg-dim)'}
              fontWeight={activeIndex === i || selectedIndex === i ? '600' : '400'}
              fontFamily="var(--font-code)"
            >
              {label.length > 8 ? `${label.slice(0, 7)}…` : label}
            </text>
          ) : null,
        )}

        {/* Interactive hit targets per label column (strictly positive width) */}
        {chart.labels.map((label, i) => (
          <rect
            key={`hit-${i}`}
            x={left + band * i}
            y={top}
            width={Math.max(1, band)}
            height={Math.max(1, H - top - bottom)}
            fill="transparent"
            className="cursor-pointer"
            data-hit-index={i}
            aria-label={label}
            onMouseEnter={() => setInspectedIndex(i)}
            onClick={() => {
              setInspectedIndex(i);
              onSelectPoint?.(i, label);
            }}
          />
        ))}
      </svg>

      {activeIndex !== null && (
        <InspectTooltip
          label={chart.labels[activeIndex]}
          unit={chart.unit}
          isSelected={selectedIndex === activeIndex}
          items={chart.series.map((s, si) => ({
            name: s.name || (multiSeries ? tr('ui.cards.cardChart.seriesValue', { value: si + 1 }) : ''),
            value: Number.isFinite(s.values[activeIndex]) ? s.values[activeIndex] : 0,
            color: seriesColor(si),
            index: si,
          }))}
        />
      )}

      {multiSeries && (
        <div className="mt-1.5 flex flex-wrap gap-3 text-[11.5px] text-fg-dim">
          {chart.series.map((s, i) => (
            <span key={i} className="inline-flex items-center gap-1.5">
              <LegendMarker
                index={i}
                multiSeries={multiSeries}
                showDash={chart.kind === 'line' || chart.kind === 'area'}
              />
              <span>{s.name || tr('ui.cards.cardChart.seriesValue', { value: i + 1 })}</span>
            </span>
          ))}
        </div>
      )}
    </div>
  );
}
