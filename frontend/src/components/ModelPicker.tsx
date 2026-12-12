import { useEffect, useId, useMemo, useState } from 'react';
import { api } from '@/lib/api';
import { MODELS } from '@/lib/providers';
import { cn } from '@/lib/utils';
import { modelName } from '@/lib/plain';
import { tr } from '@/lib/i18n';

const CUSTOM = '__custom__';

export interface LiveModels {
  /** What the provider lists for the engine's key, newest first, retiring ones left out. */
  models: string[];
  live: boolean;
  reason?: string;
  /** The provider's own display names, where it gives them. */
  names?: Record<string, string>;
  /** Retired or retiring models and the date they stop working. */
  retired?: Record<string, string>;
  /** `models` is everything the key can use, so a built-in model missing from it is gone. */
  complete?: boolean;
}

const EMPTY: LiveModels = { models: [], live: false };

const record = (value: unknown): Record<string, string> =>
  value && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, string>) : {};

// One request per provider per page load; the server caches for 10 minutes.
const liveCache = new Map<string, Promise<LiveModels>>();

export function fetchProviderModels(provider: string): Promise<LiveModels> {
  if (!provider) return Promise.resolve(EMPTY);
  let pending = liveCache.get(provider);
  if (!pending) {
    pending = api
      .get<LiveModels>(`/providers/${encodeURIComponent(provider)}/models`)
      .then((r) => ({
        models: Array.isArray(r.data?.models) ? r.data.models : [],
        live: Boolean(r.data?.live),
        reason: r.data?.reason,
        names: record(r.data?.names),
        retired: record(r.data?.retired),
        complete: Boolean(r.data?.complete),
      }))
      .catch(() => EMPTY);
    liveCache.set(provider, pending);
  }
  return pending;
}

/** Forget fetched lists (after a key change, and in tests). */
export function clearModelCache() {
  liveCache.clear();
}

/**
 * The built-in models still worth offering: those the provider hasn't
 * retired and, when its list is complete, still lists. `keep` stays whatever
 * (the model already picked, so a picker never loses it).
 */
export function currentModels(provider: string, found: LiveModels, keep: string[] = []): string[] {
  const builtIn = MODELS[provider] || [];
  const retired = found.retired || {};
  const listed = new Set(found.models);
  const checkListed = Boolean(found.complete) && found.models.length > 0;
  return builtIn.filter((m) => keep.includes(m) || (!(m in retired) && (!checkListed || listed.has(m))));
}

interface Props {
  provider: string;
  value: string;
  onChange: (model: string) => void;
  id?: string;
  /** Accessible name when there's no visible <label htmlFor>. */
  ariaLabel?: string;
  disabled?: boolean;
  className?: string;
  /** Extra choices shown first, e.g. [{ value: '', label: 'App setting' }]. */
  leading?: { value: string; label: string }[];
}

/**
 * A model choice: the provider's recent models (less any it has retired),
 * then whatever else the provider lists for the engine's key, newest first,
 * then "Custom…" for any other model name.
 */
export default function ModelPicker({ provider, value, onChange, id, ariaLabel, disabled, className, leading = [] }: Props) {
  const autoId = useId();
  const selectId = id || `model-${autoId}`;
  const [found, setFound] = useState<LiveModels>(EMPTY);
  const [customOpen, setCustomOpen] = useState(false);

  useEffect(() => {
    let alive = true;
    setFound(EMPTY);
    fetchProviderModels(provider).then((r) => { if (alive) setFound(r); });
    return () => { alive = false; };
  }, [provider]);

  const recent = useMemo(() => currentModels(provider, found, [value]), [provider, found, value]);
  const more = useMemo(() => found.models.filter((m) => !recent.includes(m)), [found, recent]);
  const label = (m: string) => found.names?.[m] || modelName(m) || m;
  const known = leading.some((o) => o.value === value) || recent.includes(value) || more.includes(value);
  const custom = customOpen || (!known && value !== '');

  const pick = (next: string) => {
    if (next === CUSTOM) {
      setCustomOpen(true);
      if (known) onChange('');
      return;
    }
    setCustomOpen(false);
    onChange(next);
  };

  return (
    <div className={cn('flex flex-col gap-2', className)}>
      <select
        id={selectId}
        aria-label={ariaLabel}
        value={custom ? CUSTOM : value}
        disabled={disabled}
        onChange={(e) => pick(e.target.value)}
        className="h-11 w-full rounded border border-line bg-bg px-3 font-mono text-[13px] text-fg transition-colors focus:border-accent disabled:opacity-50 md:h-10"
      >
        {leading.map((o) => <option key={`lead-${o.value}`} value={o.value}>{o.label}</option>)}
        {!known && !custom && value === '' && leading.length === 0 && <option value="">{tr('ui.modelPicker.chooseAModel')}</option>}
        {recent.length > 0 && (
          <optgroup label={tr('ui.modelPicker.recent')}>
            {recent.map((m) => <option key={m} value={m}>{label(m)}</option>)}
          </optgroup>
        )}
        {more.length > 0 && (
          <optgroup label={tr('ui.modelPicker.fromYourAccount')}>
            {more.map((m) => <option key={m} value={m}>{label(m)}</option>)}
          </optgroup>
        )}
        <option value={CUSTOM}>{tr('ui.modelPicker.custom')}</option>
      </select>
      {custom && (
        <input
          aria-label={tr('ui.modelPicker.customModelName')}
          value={value}
          autoFocus={customOpen}
          disabled={disabled}
          onChange={(e) => onChange(e.target.value)}
          placeholder={tr('ui.modelPicker.typeAModelName')}
          className="h-11 w-full rounded border border-line bg-bg px-3 font-mono text-[13px] text-fg placeholder:text-fg-dim focus:border-accent md:h-10"
        />
      )}
    </div>
  );
}
