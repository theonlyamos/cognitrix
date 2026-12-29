import { useEffect, useId, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from 'react';
import * as TabsPrimitive from '@radix-ui/react-tabs';
import { ArrowDown, ArrowUp, ArrowUpDown, Search, X } from 'lucide-react';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

// ---------------------------------------------------------------------------
// Formatting helpers
// ---------------------------------------------------------------------------

function formatSliderReadout(
  value: number,
  format: 'number' | 'currency' | 'percent' = 'number',
  unit?: string,
  currency = 'USD',
): string {
  const safe = Number.isFinite(value) ? value : 0;
  if (format === 'currency') {
    try {
      return new Intl.NumberFormat('en-US', {
        style: 'currency',
        currency: /^[A-Z]{3}$/.test(currency) ? currency : 'USD',
        maximumFractionDigits: Number.isInteger(safe) ? 0 : 2,
      }).format(safe);
    } catch {
      return `${currency} ${safe}`;
    }
  }
  if (format === 'percent') {
    const numStr = Number.isInteger(safe) ? String(safe) : safe.toFixed(1);
    return `${numStr}%`;
  }
  const numStr = Number.isInteger(safe)
    ? safe.toLocaleString('en-US')
    : safe.toLocaleString('en-US', { maximumFractionDigits: 3 });
  return unit ? `${numStr} ${unit}` : numStr;
}

function parseSortableNumber(cell: string): number | null {
  const cleaned = cell.replace(/[,$€£%\s]/g, '');
  if (!cleaned || cleaned === '-' || cleaned === '–' || cleaned === '—') return null;
  const n = Number(cleaned);
  return Number.isFinite(n) ? n : null;
}

// ---------------------------------------------------------------------------
// CardSlider
// ---------------------------------------------------------------------------

export interface CardSliderProps {
  label: string;
  value: number;
  min: number;
  max: number;
  step?: number;
  unit?: string;
  format?: 'number' | 'currency' | 'percent';
  currency?: string;
  description?: string;
  disabled?: boolean;
  onChange: (value: number) => void;
}

export function CardSlider({
  label,
  value,
  min,
  max,
  step = 1,
  unit,
  format = 'number',
  currency = 'USD',
  description,
  disabled = false,
  onChange,
}: CardSliderProps) {
  const id = useId();
  const safeMin = Number.isFinite(min) ? min : 0;
  const rawMax = Number.isFinite(max) ? max : safeMin + 100;
  const safeMax = Math.max(safeMin, rawMax);
  const safeStep = typeof step === 'number' && Number.isFinite(step) && step > 0 ? step : 1;
  const isDisabled = disabled || safeMax === safeMin;
  const clamped = Number.isFinite(value) ? Math.min(safeMax, Math.max(safeMin, value)) : safeMin;
  const formatted = formatSliderReadout(clamped, format, unit, currency);

  return (
    <div className="min-w-0 space-y-1">
      <div className="flex items-baseline justify-between gap-2">
        <label htmlFor={id} className="truncate text-[13px] font-medium text-fg">
          {label}
        </label>
        <output
          htmlFor={id}
          className="flex-none font-mono text-[12.5px] font-semibold tabular-nums text-accent-ink"
        >
          {formatted}
        </output>
      </div>
      <div className="flex min-h-11 items-center touch-pan-y md:min-h-8">
        <input
          id={id}
          type="range"
          min={safeMin}
          max={safeMax}
          step={safeStep}
          value={clamped}
          disabled={isDisabled}
          aria-valuetext={formatted}
          onChange={(e) => {
            const next = Number(e.target.value);
            if (Number.isFinite(next)) onChange(next);
          }}
          className="h-2 w-full cursor-pointer rounded-full bg-panel-2 accent-accent-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50"
        />
      </div>
      {description && <p className="text-[12px] leading-snug text-fg-dim">{description}</p>}
    </div>
  );
}

// ---------------------------------------------------------------------------
// CardToggle
// ---------------------------------------------------------------------------

export interface CardToggleProps {
  label: string;
  checked: boolean;
  description?: string;
  disabled?: boolean;
  onChange: (checked: boolean) => void;
}

export function CardToggle({
  label,
  checked,
  description,
  disabled = false,
  onChange,
}: CardToggleProps) {
  const labelId = useId();
  const descId = useId();

  return (
    <div className="flex min-h-11 items-center justify-between gap-3 md:min-h-0">
      <div className="min-w-0 flex-1">
        <div id={labelId} className="text-[13px] font-medium leading-snug text-fg">
          {label}
        </div>
        {description && (
          <div id={descId} className="mt-0.5 text-[12px] leading-snug text-fg-dim">
            {description}
          </div>
        )}
      </div>
      <button
        type="button"
        role="switch"
        aria-checked={checked}
        aria-labelledby={labelId}
        aria-describedby={description ? descId : undefined}
        disabled={disabled}
        onClick={() => onChange(!checked)}
        className={cn(
          'relative inline-flex h-6 w-11 flex-none cursor-pointer items-center rounded-full border transition-colors before:content-[""] before:absolute before:-inset-y-2.5 before:inset-x-0 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50 motion-reduce:transition-none',
          checked
            ? 'border-[var(--accent)] bg-[var(--accent)]'
            : 'border-line bg-panel-2',
        )}
      >
        <span
          aria-hidden="true"
          className={cn(
            'pointer-events-none block h-4 w-4 rounded-full shadow-sm transition-transform motion-reduce:transition-none',
            checked
              ? 'translate-x-5 bg-[var(--on-accent)]'
              : 'translate-x-1 bg-fg-dim',
          )}
        />
      </button>
    </div>
  );
}

// ---------------------------------------------------------------------------
// CardSelect
// ---------------------------------------------------------------------------

export interface CardSelectOption {
  value: string;
  label: string;
}

export interface CardSelectProps {
  label: string;
  value: string;
  options: CardSelectOption[];
  variant?: 'auto' | 'segmented' | 'dropdown';
  description?: string;
  disabled?: boolean;
  onChange: (value: string) => void;
}

const SEGMENTED_MAX_OPTIONS = 4;
const SEGMENTED_MAX_LABEL_LEN = 16;
const SEGMENTED_MIN_WIDTH_PX = 320;

export function CardSelect({
  label,
  value,
  options,
  variant = 'auto',
  description,
  disabled = false,
  onChange,
}: CardSelectProps) {
  const id = useId();
  const containerRef = useRef<HTMLDivElement>(null);
  const radioRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const [narrow, setNarrow] = useState(false);

  useEffect(() => {
    if (variant !== 'auto') return undefined;
    const el = containerRef.current;
    if (!el || typeof ResizeObserver === 'undefined') return undefined;
    const ro = new ResizeObserver((entries) => {
      const width = entries[0]?.contentRect?.width ?? 0;
      if (width > 0) setNarrow(width < SEGMENTED_MIN_WIDTH_PX);
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, [variant]);

  const canSegment =
    options.length > 0 &&
    options.length <= SEGMENTED_MAX_OPTIONS &&
    options.every((o) => o.label.length <= SEGMENTED_MAX_LABEL_LEN);

  const useSegmented =
    variant === 'segmented' || (variant === 'auto' && canSegment && !narrow);

  const selectedIdx = options.findIndex((o) => o.value === value);
  const tabbableIdx = selectedIdx >= 0 ? selectedIdx : 0;

  const handleRadioKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (disabled || options.length === 0) return;
    const curIdx = selectedIdx >= 0 ? selectedIdx : 0;
    let nextIdx: number | null = null;
    if (e.key === 'ArrowRight' || e.key === 'ArrowDown') {
      nextIdx = (curIdx + 1) % options.length;
    } else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') {
      nextIdx = (curIdx - 1 + options.length) % options.length;
    } else if (e.key === 'Home') {
      nextIdx = 0;
    } else if (e.key === 'End') {
      nextIdx = options.length - 1;
    }
    if (nextIdx !== null) {
      e.preventDefault();
      onChange(options[nextIdx].value);
      radioRefs.current[nextIdx]?.focus();
    }
  };

  return (
    <div ref={containerRef} className="min-w-0 space-y-1.5">
      <label htmlFor={useSegmented ? undefined : id} id={`${id}-lbl`} className="block text-[13px] font-medium text-fg">
        {label}
      </label>

      {useSegmented ? (
        <div
          role="radiogroup"
          aria-labelledby={`${id}-lbl`}
          onKeyDown={handleRadioKeyDown}
          className="inline-flex max-w-full flex-wrap gap-1 rounded-md border border-line bg-panel-2 p-1"
        >
          {options.map((opt, idx) => {
            const selected = opt.value === value;
            return (
              <button
                key={`${opt.value}-${idx}`}
                ref={(el) => {
                  radioRefs.current[idx] = el;
                }}
                type="button"
                role="radio"
                aria-checked={selected}
                tabIndex={disabled ? -1 : idx === tabbableIdx ? 0 : -1}
                disabled={disabled}
                onClick={() => onChange(opt.value)}
                className={cn(
                  'inline-flex min-h-11 items-center justify-center rounded px-3 py-1 text-[13px] font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50 motion-reduce:transition-none md:min-h-8',
                  selected
                    ? 'bg-[var(--accent)] text-[var(--on-accent)]'
                    : 'text-fg-dim hover:bg-panel hover:text-fg',
                )}
              >
                {opt.label}
              </button>
            );
          })}
        </div>
      ) : (
        <select
          id={id}
          value={value}
          disabled={disabled}
          onChange={(e) => onChange(e.target.value)}
          className="min-h-11 w-full rounded-md border border-line bg-panel px-2.5 py-1.5 text-[16px] text-fg transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50 md:min-h-9 md:text-[13px]"
        >
          {options.map((opt, idx) => (
            <option key={`${opt.value}-${idx}`} value={opt.value}>
              {opt.label}
            </option>
          ))}
        </select>
      )}

      {description && <p className="text-[12px] leading-snug text-fg-dim">{description}</p>}
    </div>
  );
}

// ---------------------------------------------------------------------------
// CardInput
// ---------------------------------------------------------------------------

export interface CardInputProps {
  label: string;
  value: string | number;
  inputType?: 'text' | 'number' | 'search';
  placeholder?: string;
  unit?: string;
  min?: number;
  max?: number;
  step?: number;
  error?: string;
  description?: string;
  disabled?: boolean;
  onChange: (value: string | number) => void;
}

export function CardInput({
  label,
  value,
  inputType = 'text',
  placeholder,
  unit,
  min,
  max,
  error,
  description,
  disabled = false,
  onChange,
}: CardInputProps) {
  const id = useId();
  const errorId = `${id}-err`;
  const descId = `${id}-desc`;
  const [draft, setDraft] = useState<string>(value === undefined || value === null ? '' : String(value));
  const focusedRef = useRef(false);
  const draftRef = useRef(draft);
  draftRef.current = draft;
  const prevValueRef = useRef<string | number>(value);

  // Sync external updates without wiping transient numeric drafts or out-of-range error drafts on blur
  useEffect(() => {
    const incoming = value === undefined || value === null ? '' : String(value);
    if (inputType !== 'number') {
      prevValueRef.current = value;
      setDraft(incoming);
      return;
    }
    if (prevValueRef.current !== value) {
      prevValueRef.current = value;
      if (!focusedRef.current || Number(draftRef.current) !== Number(value)) {
        setDraft(incoming);
      }
    }
  }, [value, inputType]);

  const numericError = useMemo(() => {
    if (inputType !== 'number' || draft.trim() === '') return undefined;
    const parsed = Number(draft);
    if (!Number.isFinite(parsed)) return tr('ui.cards.primitives.cardControls.enterAValidNumber');
    if (min !== undefined && parsed < min) return tr('ui.cards.primitives.cardControls.mustBeAtLeastMin', { min });
    if (max !== undefined && parsed > max) return tr('ui.cards.primitives.cardControls.mustBeAtMostMax', { max });
    return undefined;
  }, [draft, inputType, min, max]);

  const activeError = error || numericError;
  const describedBy = activeError ? errorId : description ? descId : undefined;

  const handleChange = (raw: string) => {
    setDraft(raw);
    if (inputType === 'number') {
      if (raw.trim() === '') return;
      const parsed = Number(raw);
      if (Number.isFinite(parsed)) {
        if ((min === undefined || parsed >= min) && (max === undefined || parsed <= max)) {
          onChange(parsed);
        }
      }
      return;
    }
    onChange(raw);
  };

  return (
    <div className="min-w-0 space-y-1">
      <label htmlFor={id} className="block text-[13px] font-medium text-fg">
        {label}
      </label>
      <div
        className={cn(
          'flex min-h-11 items-center gap-1.5 rounded-md border bg-panel px-2.5 transition-colors focus-within:ring-2 focus-within:ring-ring md:min-h-9',
          activeError ? 'border-danger-ink' : 'border-line',
        )}
      >
        {inputType === 'search' && (
          <Search className="h-3.5 w-3.5 flex-none text-fg-dim" aria-hidden="true" />
        )}
        <input
          id={id}
          type={inputType === 'search' ? 'search' : 'text'}
          inputMode={inputType === 'number' ? 'decimal' : undefined}
          value={draft}
          placeholder={placeholder}
          disabled={disabled}
          aria-invalid={activeError ? 'true' : undefined}
          aria-describedby={describedBy}
          onFocus={() => {
            focusedRef.current = true;
          }}
          onBlur={() => {
            focusedRef.current = false;
            if (inputType === 'number' && draft.trim() === '' && value !== undefined && value !== null) {
              setDraft(String(value));
            }
          }}
          onChange={(e) => handleChange(e.target.value)}
          className="min-w-0 flex-1 bg-transparent py-1.5 text-[16px] text-fg placeholder:text-fg-dim focus:outline-none disabled:cursor-not-allowed disabled:opacity-50 md:text-[13px]"
        />
        {inputType === 'search' && draft.length > 0 && !disabled && (
          <button
            type="button"
            aria-label={tr('ui.cards.primitives.cardControls.clearSearch')}
            onClick={() => handleChange('')}
            className="inline-flex min-h-11 min-w-11 flex-none items-center justify-center rounded text-fg-dim hover:bg-panel-2 hover:text-fg md:h-6 md:w-6 md:min-h-0 md:min-w-0"
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        )}
        {unit && (
          <span className="flex-none font-mono text-[12px] text-fg-dim">{unit}</span>
        )}
      </div>
      {activeError && (
        <p id={errorId} role="alert" className="text-[11.5px] text-danger-ink">
          {activeError}
        </p>
      )}
      {!activeError && description && (
        <p id={descId} className="text-[12px] leading-snug text-fg-dim">{description}</p>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// CardTabs (@radix-ui/react-tabs, preserves active tab on stream)
// ---------------------------------------------------------------------------

export interface CardTabsItem {
  id: string;
  label: string;
  content: ReactNode;
}

export interface CardTabsProps {
  tabs: CardTabsItem[];
  variant?: 'underline' | 'pill';
  value?: string;
  defaultValue?: string;
  onValueChange?: (id: string) => void;
}

export function CardTabs({
  tabs,
  variant = 'underline',
  value,
  defaultValue,
  onValueChange,
}: CardTabsProps) {
  const [internalTab, setInternalTab] = useState<string>(
    () => defaultValue || tabs[0]?.id || '',
  );

  const ids = useMemo(() => new Set(tabs.map((t) => t.id)), [tabs]);
  const isControlled = value !== undefined;
  const candidate = isControlled ? value : internalTab;
  // Preserve active tab across streaming tab appends; fall back only if missing
  const activeTab = ids.has(candidate) ? candidate : tabs[0]?.id || '';

  const handleChange = (next: string) => {
    if (!isControlled) setInternalTab(next);
    onValueChange?.(next);
  };

  if (tabs.length === 0) return null;

  return (
    <TabsPrimitive.Root value={activeTab} onValueChange={handleChange} className="min-w-0 space-y-3">
      <TabsPrimitive.List
        className={cn(
          'flex flex-nowrap items-center gap-1 overflow-x-auto',
          variant === 'underline'
            ? 'border-b border-line'
            : 'rounded-md border border-line bg-panel-2 p-1',
        )}
      >
        {tabs.map((tab) => (
          <TabsPrimitive.Trigger
            key={tab.id}
            value={tab.id}
            className={cn(
              'inline-flex min-h-11 flex-none items-center justify-center whitespace-nowrap px-3 py-1.5 text-[13px] font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring motion-reduce:transition-none md:min-h-8',
              variant === 'underline'
                ? '-mb-px border-b-2 border-transparent text-fg-dim hover:text-fg data-[state=active]:border-[var(--accent-ink)] data-[state=active]:text-fg'
                : 'rounded text-fg-dim hover:bg-panel hover:text-fg data-[state=active]:bg-[var(--accent)] data-[state=active]:text-[var(--on-accent)]',
            )}
          >
            {tab.label}
          </TabsPrimitive.Trigger>
        ))}
      </TabsPrimitive.List>

      {tabs.map((tab) => (
        <TabsPrimitive.Content key={tab.id} value={tab.id} className="min-w-0 focus-visible:outline-none">
          {tab.content}
        </TabsPrimitive.Content>
      ))}
    </TabsPrimitive.Root>
  );
}

// ---------------------------------------------------------------------------
// CardTable (sortable, searchable, selectable, maxVisibleRows, sticky Stage header)
// ---------------------------------------------------------------------------

export interface CardTableProps {
  title?: string;
  columns: string[];
  rows: string[][];
  numeric?: boolean[];
  searchable?: boolean;
  sortable?: boolean;
  maxVisibleRows?: number;
  layoutMode?: 'inline' | 'stage';
  selectedRowIndex?: number | null;
  onSelectRow?: (rowIndex: number, row: string[]) => void;
}

const DEFAULT_INLINE_MAX_ROWS = 12;

export function CardTable({
  title,
  columns,
  rows,
  numeric,
  searchable = false,
  sortable = false,
  maxVisibleRows,
  layoutMode = 'inline',
  selectedRowIndex = null,
  onSelectRow,
}: CardTableProps) {
  const [query, setQuery] = useState('');
  const [sortCol, setSortCol] = useState<number | null>(null);
  const [sortDir, setSortDir] = useState<'asc' | 'desc'>('asc');
  const [expanded, setExpanded] = useState(false);

  const indexedRows = useMemo(
    () => rows.map((cells, originalIndex) => ({ cells, originalIndex })),
    [rows],
  );

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!searchable || !q) return indexedRows;
    return indexedRows.filter((entry) =>
      entry.cells.some((cell) => cell.toLowerCase().includes(q)),
    );
  }, [indexedRows, query, searchable]);

  const sorted = useMemo(() => {
    if (!sortable || sortCol === null || sortCol < 0 || sortCol >= columns.length) {
      return filtered;
    }
    const mult = sortDir === 'desc' ? -1 : 1;
    const isNumCol = Boolean(numeric?.[sortCol]);
    return [...filtered].sort((a, b) => {
      const ca = a.cells[sortCol] ?? '';
      const cb = b.cells[sortCol] ?? '';
      if (isNumCol) {
        const na = parseSortableNumber(ca);
        const nb = parseSortableNumber(cb);
        if (na !== null && nb !== null) {
          if (na !== nb) return (na - nb) * mult;
          return a.originalIndex - b.originalIndex;
        }
        if (na !== null) return -1;
        if (nb !== null) return 1;
      }
      const cmp = ca.localeCompare(cb, undefined, { numeric: true, sensitivity: 'base' });
      return cmp !== 0 ? cmp * mult : a.originalIndex - b.originalIndex;
    });
  }, [filtered, sortable, sortCol, sortDir, columns.length, numeric]);

  const toggleSort = (colIdx: number) => {
    if (!sortable) return;
    if (sortCol !== colIdx) {
      setSortCol(colIdx);
      setSortDir('asc');
    } else if (sortDir === 'asc') {
      setSortDir('desc');
    } else {
      setSortCol(null);
      setSortDir('asc');
    }
  };

  const inlineCap = maxVisibleRows ?? DEFAULT_INLINE_MAX_ROWS;
  const shouldTruncate = layoutMode === 'inline' && !expanded && sorted.length > inlineCap;
  const visibleRows = shouldTruncate ? sorted.slice(0, inlineCap) : sorted;
  const stickyFirstCol = columns.length >= 4;

  return (
    <div className="min-w-0 space-y-2">
      {(title || searchable) && (
        <div className="flex flex-wrap items-center justify-between gap-2">
          {title && (
            <div className="font-mono text-[10px] uppercase tracking-[0.12em] text-fg-dim">
              {title}
            </div>
          )}
          {searchable && (
            <div className="relative flex min-h-11 w-full items-center rounded-md border border-line bg-panel px-2 sm:w-56 md:min-h-8">
              <Search className="mr-1.5 h-3.5 w-3.5 flex-none text-fg-dim" aria-hidden="true" />
              <input
                type="search"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder={tr('ui.cards.primitives.cardControls.filterRows')}
                aria-label={title ? tr('ui.cards.primitives.cardControls.filterTitle', { title }) : tr('ui.cards.primitives.cardControls.filterTable')}
                className="min-w-0 flex-1 bg-transparent py-1 text-[16px] text-fg placeholder:text-fg-dim focus:outline-none md:text-[12.5px]"
              />
              {query && (
                <button
                  type="button"
                  aria-label={tr('ui.cards.primitives.cardControls.clearFilter')}
                  onClick={() => setQuery('')}
                  className="inline-flex min-h-11 min-w-11 items-center justify-center rounded text-fg-dim hover:text-fg md:h-6 md:w-6 md:min-h-0 md:min-w-0"
                >
                  <X className="h-3 w-3" aria-hidden="true" />
                </button>
              )}
            </div>
          )}
        </div>
      )}

      <div
        className={cn(
          'overflow-x-auto rounded-md',
          layoutMode === 'stage' && 'max-h-[70vh] overflow-y-auto',
        )}
      >
        <table role={onSelectRow ? 'grid' : undefined} className="w-full border-collapse text-[13px]">
          <thead className={cn(layoutMode === 'stage' && 'sticky top-0 z-10 bg-panel')}>
            <tr>
              {columns.map((col, i) => {
                const isNumeric = Boolean(numeric?.[i]);
                const ariaSort =
                  !sortable
                    ? undefined
                    : sortCol === i
                      ? sortDir === 'asc'
                        ? 'ascending'
                        : 'descending'
                      : 'none';
                return (
                  <th
                    key={i}
                    scope="col"
                    aria-sort={ariaSort}
                    className={cn(
                      'border-b border-line px-2 py-1.5 font-mono text-[10px] font-normal uppercase tracking-[0.1em] text-fg-dim',
                      isNumeric ? 'text-right' : 'text-left',
                      stickyFirstCol && i === 0 && 'max-sm:sticky max-sm:left-0 max-sm:z-10 max-sm:bg-panel',
                    )}
                  >
                    {sortable ? (
                      <button
                        type="button"
                        onClick={() => toggleSort(i)}
                        className={cn(
                          'inline-flex min-h-11 items-center gap-1 uppercase tracking-[0.1em] text-fg-dim transition-colors hover:text-fg focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring md:min-h-8',
                          isNumeric && 'flex-row-reverse',
                        )}
                      >
                        <span>{col}</span>
                        {sortCol === i ? (
                          sortDir === 'asc' ? (
                            <ArrowUp className="h-3 w-3 text-accent-ink" aria-hidden="true" />
                          ) : (
                            <ArrowDown className="h-3 w-3 text-accent-ink" aria-hidden="true" />
                          )
                        ) : (
                          <ArrowUpDown className="h-3 w-3 opacity-50" aria-hidden="true" />
                        )}
                      </button>
                    ) : (
                      col
                    )}
                  </th>
                );
              })}
            </tr>
          </thead>
          <tbody>
            {visibleRows.length === 0 ? (
              <tr>
                <td colSpan={columns.length} className="px-2 py-3 text-center text-[12.5px] text-fg-dim">
                  {query ? tr('ui.cards.primitives.cardControls.noMatchingRows') : tr('ui.cards.primitives.cardControls.noRows')}
                </td>
              </tr>
            ) : (
              visibleRows.map(({ cells, originalIndex }) => {
                const isSelected = selectedRowIndex === originalIndex;
                const clickable = Boolean(onSelectRow);
                return (
                  <tr
                    key={originalIndex}
                    tabIndex={clickable ? 0 : undefined}
                    aria-selected={clickable ? isSelected : undefined}
                    data-selected={isSelected ? 'true' : undefined}
                    onClick={clickable ? () => onSelectRow?.(originalIndex, cells) : undefined}
                    onKeyDown={
                      clickable
                        ? (e) => {
                            if (e.key === 'Enter' || e.key === ' ') {
                              e.preventDefault();
                              onSelectRow?.(originalIndex, cells);
                            }
                          }
                        : undefined
                    }
                    className={cn(
                      'border-b border-line last:border-b-0 transition-colors motion-reduce:transition-none',
                      clickable && 'cursor-pointer hover:bg-panel-2/70 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring',
                      isSelected && 'bg-accent/15',
                    )}
                  >
                    {cells.map((cell, i) => (
                      <td
                        key={i}
                        className={cn(
                          'px-2 py-1.5',
                          numeric?.[i] && 'text-right font-mono text-[12px] tabular-nums',
                          stickyFirstCol && i === 0 && 'max-sm:sticky max-sm:left-0 max-sm:bg-panel',
                        )}
                      >
                        {cell}
                      </td>
                    ))}
                  </tr>
                );
              })
            )}
          </tbody>
        </table>
      </div>

      {layoutMode === 'inline' && sorted.length > inlineCap && (
        <button
          type="button"
          onClick={() => setExpanded((prev) => !prev)}
          className="inline-flex min-h-11 items-center font-mono text-[11.5px] text-accent-ink hover:underline md:min-h-8"
        >
          {expanded ? tr('ui.cards.primitives.cardControls.showFewerRows') : tr('ui.cards.primitives.cardControls.showAllLengthRows', { length: sorted.length })}
        </button>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// CardMetricSparkline (64x18 tokenized SVG)
// ---------------------------------------------------------------------------

export interface CardMetricSparklineProps {
  values: number[];
  tone?: 'neutral' | 'good' | 'bad' | 'ok' | 'warn' | 'danger' | 'info';
  label?: string;
}

function sparklineStroke(tone: CardMetricSparklineProps['tone']): string {
  switch (tone) {
    case 'good':
    case 'ok':
      return 'var(--ok-ink, var(--ok))';
    case 'bad':
    case 'danger':
      return 'var(--danger-ink)';
    case 'warn':
      return 'var(--warn-ink)';
    case 'info':
      return 'var(--info-ink)';
    default:
      return 'var(--chart-1)';
  }
}

export function CardMetricSparkline({
  values,
  tone = 'neutral',
  label,
}: CardMetricSparklineProps) {
  const finite = values.filter((n) => typeof n === 'number' && Number.isFinite(n));
  if (finite.length < 2) return null;

  const W = 64;
  const H = 18;
  const padX = 2;
  const padY = 2.5;
  const min = Math.min(...finite);
  const max = Math.max(...finite);
  const span = max - min || 1;
  const stepX = (W - padX * 2) / (finite.length - 1);

  const coords = finite.map((v, i) => {
    const x = padX + i * stepX;
    const y = padY + (H - padY * 2) * (1 - (v - min) / span);
    return { x: Number(x.toFixed(2)), y: Number(y.toFixed(2)) };
  });

  const points = coords.map((p) => `${p.x},${p.y}`).join(' ');
  const last = coords[coords.length - 1];
  const color = sparklineStroke(tone);

  return (
    <svg
      width={W}
      height={H}
      viewBox={`0 0 ${W} ${H}`}
      role="img"
      aria-label={label ? tr('ui.cards.primitives.cardControls.labelTrend', { label }) : tr('ui.cards.primitives.cardControls.sparklineTrend')}
      className="mt-1 block overflow-visible"
    >
      <polyline
        points={points}
        fill="none"
        stroke={color}
        strokeWidth="1.5"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      <circle cx={last.x} cy={last.y} r="2" fill={color} />
    </svg>
  );
}
