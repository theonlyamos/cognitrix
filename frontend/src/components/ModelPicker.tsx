import { useEffect, useId, useMemo, useRef, useState } from 'react';
import { currentModels, useProviderModels } from '@/lib/liveModels';
import { cn } from '@/lib/utils';
import { modelName } from '@/lib/plain';
import { tr } from '@/lib/i18n';

const CUSTOM = '__custom__';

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
  /** The value is only a default filled in (a new agent), nothing saved: when
   *  the provider has retired it, the picker moves to one it lists. A value
   *  that came with a provider change counts the same. */
  provisional?: boolean;
  /** The agent whose own key and address a chat on this provider uses. */
  agentId?: string | null;
}

/**
 * A model choice: the provider's recent models (less any it has retired),
 * then whatever else the provider lists for the engine's key, newest first,
 * then "Custom…" for any other model name.
 */
export default function ModelPicker({
  provider, value, onChange, id, ariaLabel, disabled, className, leading = [], provisional = false, agentId,
}: Props) {
  const autoId = useId();
  const selectId = id || `model-${autoId}`;
  const { found } = useProviderModels(provider, true, agentId);
  const [customOpen, setCustomOpen] = useState(false);
  // A provider switched here comes with the parent's default model: not a choice yet.
  const lastProvider = useRef(provider);
  const [switched, setSwitched] = useState(false);
  if (lastProvider.current !== provider) {
    lastProvider.current = provider;
    if (!switched) setSwitched(true);
  }
  const isDefault = provisional || switched;

  const recent = useMemo(() => currentModels(provider, found, isDefault ? [] : [value]), [provider, found, value, isDefault]);
  const more = useMemo(() => found.models.filter((m) => !recent.includes(m)), [found, recent]);
  const label = (m: string) => found.names?.[m] || modelName(m) || m;
  const known = leading.some((o) => o.value === value) || recent.includes(value) || more.includes(value);
  // Settled: not an older list (or another account's) shown while a new one comes.
  const answered = (found.live || Boolean(found.fetched_at)) && !found.updating && !found.provisional;

  // A default the provider no longer offers: its best listed model instead.
  useEffect(() => {
    if (!isDefault || !answered || !value || known) return;
    const next = recent[0] || more[0];
    if (next && next !== value) onChange(next);
  }, [isDefault, answered, value, known, recent, more, onChange]);

  const custom = customOpen || (!known && value !== '' && !(isDefault && answered));

  const pick = (next: string) => {
    if (next === CUSTOM) {
      setCustomOpen(true);
      setSwitched(false);
      if (known) onChange('');
      return;
    }
    setCustomOpen(false);
    setSwitched(false);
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
