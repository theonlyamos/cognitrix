import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { Lock, RotateCcw, SlidersHorizontal } from 'lucide-react';
import { resolveSafeApiEndpoint } from '@/components/widgets/AuthSecretCardWidget';
import { useOptionalTheme, type ThemeMode } from '@/context/ThemeContext';
import { api, errorMessage } from '@/lib/api';
import { tr } from '@/lib/i18n';
import { setSpeechPrefs, useSpeechPrefs } from '@/lib/speech';
import {
  broadcastUiSync,
  dispatchLocalUiActions,
  executeAppControlUndo,
  isSafeInternalRoute,
  parseUndoError,
  type InlineWidgetPayload,
  type StageLink,
} from '@/lib/uiActions';
import { cn } from '@/lib/utils';

type ControlKind = 'toggle' | 'select' | 'segmented' | 'number';
type AllowedMethod = 'POST' | 'PUT' | 'PATCH';

interface ControlOption {
  value: string;
  label: string;
}

interface ParsedControl {
  key: string;
  payloadKey: string;
  label: string;
  description?: string;
  type: ControlKind;
  initialValue: boolean | string | number;
  options: ControlOption[];
  min?: number;
  max?: number;
  step?: number;
  endpoint?: string;
  method: AllowedMethod;
}

const isRecord = (v: unknown): v is Record<string, unknown> =>
  Boolean(v) && typeof v === 'object' && !Array.isArray(v);

function resolveMethod(raw: unknown, fallback: AllowedMethod = 'PUT'): AllowedMethod {
  if (typeof raw === 'string') {
    const up = raw.trim().toUpperCase();
    if (up === 'POST' || up === 'PUT' || up === 'PATCH') return up;
  }
  return fallback;
}

function normalizeOptions(raw: unknown): ControlOption[] {
  if (!Array.isArray(raw)) return [];
  const out: ControlOption[] = [];
  for (const item of raw) {
    if (typeof item === 'string') {
      out.push({ value: item, label: item });
    } else if (isRecord(item)) {
      const value = item.value !== undefined ? String(item.value) : '';
      if (!value) continue;
      const label = typeof item.label === 'string' && item.label.trim() ? item.label.trim() : value;
      out.push({ value, label });
    }
  }
  return out;
}

function parseControls(raw: unknown, defaultEndpoint?: unknown, defaultMethod?: unknown): ParsedControl[] {
  if (!Array.isArray(raw)) return [];
  const fallbackEndpoint = typeof defaultEndpoint === 'string' ? defaultEndpoint : undefined;
  const fallbackMethod = resolveMethod(defaultMethod, 'PUT');
  const out: ParsedControl[] = [];

  for (const item of raw) {
    if (!isRecord(item)) continue;
    const key =
      (typeof item.key === 'string' && item.key.trim())
      || (typeof item.name === 'string' && item.name.trim())
      || (typeof item.id === 'string' && item.id.trim())
      || '';
    if (!key) continue;

    const rawType = String(item.type ?? item.kind ?? 'toggle').trim().toLowerCase();
    const type: ControlKind =
      rawType === 'select' || rawType === 'segmented' || rawType === 'number' || rawType === 'toggle'
        ? rawType
        : 'toggle';

    const label = typeof item.label === 'string' && item.label.trim() ? item.label.trim() : key;
    const description =
      (typeof item.description === 'string' && item.description.trim())
      || (typeof item.detail === 'string' && item.detail.trim())
      || (typeof item.hint === 'string' && item.hint.trim())
      || undefined;

    const options = normalizeOptions(item.options);
    const rawVal = item.value ?? item.defaultValue ?? item.checked;

    let initialValue: boolean | string | number;
    if (type === 'toggle') {
      initialValue = Boolean(rawVal);
    } else if (type === 'number') {
      const n = typeof rawVal === 'number' ? rawVal : Number(rawVal ?? 0);
      initialValue = Number.isFinite(n) ? n : 0;
    } else {
      initialValue = rawVal !== undefined && rawVal !== null ? String(rawVal) : (options[0]?.value ?? '');
    }

    const payloadKey =
      typeof item.payload_key === 'string' && item.payload_key.trim() ? item.payload_key.trim() : key;
    const endpoint = typeof item.endpoint === 'string' ? item.endpoint : fallbackEndpoint;
    const method = resolveMethod(item.method, fallbackMethod);

    out.push({
      key,
      payloadKey,
      label,
      ...(description ? { description } : {}),
      type,
      initialValue,
      options,
      ...(typeof item.min === 'number' ? { min: item.min } : {}),
      ...(typeof item.max === 'number' ? { max: item.max } : {}),
      ...(typeof item.step === 'number' ? { step: item.step } : {}),
      ...(endpoint ? { endpoint } : {}),
      method,
    });
  }

  return out;
}

function StageLinkControl({
  link,
  onOpenStage,
  labelOverride,
}: {
  link: StageLink;
  onOpenStage?: (stage: Record<string, unknown>, link: StageLink) => void;
  labelOverride?: string;
}) {
  const cls =
    'inline-flex min-h-[44px] items-center gap-1 text-[12.5px] font-medium text-accent-ink underline-offset-2 hover:underline sm:min-h-0';
  const label = labelOverride ?? link.label;
  if (link.stage && onOpenStage) {
    return (
      <button type="button" onClick={() => onOpenStage(link.stage!, link)} className={cls}>
        {label}
      </button>
    );
  }
  if (link.route && isSafeInternalRoute(link.route)) {
    return (
      <Link to={link.route} className={cls}>
        {label}
      </Link>
    );
  }
  return null;
}

const APPEARANCE_MODES: { value: ThemeMode; label: string }[] = [
  { value: 'light', label: 'Light' }, // i18n-ignore
  { value: 'dark', label: 'Dark' }, // i18n-ignore
  { value: 'system', label: 'System' }, // i18n-ignore
];

export interface SettingsCardWidgetProps {
  widget: InlineWidgetPayload;
  onOpenStage?: (stage: Record<string, unknown>, link: StageLink) => void;
}

export function SettingsCardWidget({ widget, onOpenStage }: SettingsCardWidgetProps) {
  const uid = useId();
  const data = isRecord(widget.data) ? widget.data : {};
  const canEdit = widget.can_edit !== false;
  const section = typeof data.section === 'string' ? data.section.trim().toLowerCase() : '';
  const settingKey = typeof data.setting_key === 'string' ? data.setting_key.trim() : '';
  const note = typeof data.note === 'string' && data.note.trim() ? data.note.trim() : '';
  const stageLink = widget.stage_link ?? null;

  const controls = useMemo(
    () => parseControls(data.controls, data.endpoint, data.method),
    [data.controls, data.endpoint, data.method],
  );

  const [values, setValues] = useState<Record<string, boolean | string | number>>(() => {
    const init: Record<string, boolean | string | number> = {};
    for (const c of controls) init[c.key] = c.initialValue;
    return init;
  });
  const [numberDrafts, setNumberDrafts] = useState<Record<string, string>>(() => {
    const init: Record<string, string> = {};
    for (const c of controls) {
      if (c.type === 'number') init[c.key] = String(c.initialValue);
    }
    return init;
  });
  const committedRef = useRef<Record<string, boolean | string | number>>({ ...values });

  const controlsKey = useMemo(() => JSON.stringify(controls), [controls]);
  const latestControlsRef = useRef(controls);
  latestControlsRef.current = controls;

  useEffect(() => {
    const next: Record<string, boolean | string | number> = {};
    const drafts: Record<string, string> = {};
    for (const c of latestControlsRef.current) {
      next[c.key] = c.initialValue;
      if (c.type === 'number') drafts[c.key] = String(c.initialValue);
    }
    committedRef.current = next;
    setValues(next);
    setNumberDrafts(drafts);
  }, [controlsKey]);

  const [savingKey, setSavingKey] = useState<string | null>(null);
  const [controlError, setControlError] = useState<{
    ctrl: ParsedControl;
    nextValue: boolean | string | number;
    message: string;
  } | null>(null);

  const [activeUndoId, setActiveUndoId] = useState<string | null>(widget.undo_id ?? null);
  const [undoState, setUndoState] = useState<'idle' | 'busy' | 'undone' | 'error'>('idle');
  const [undoError, setUndoError] = useState<string | null>(null);

  useEffect(() => {
    setActiveUndoId(widget.undo_id ?? null);
    setUndoState('idle');
    setUndoError(null);
  }, [widget.undo_id]);

  const theme = useOptionalTheme();
  const refreshTheme = theme?.refresh;
  const [fallbackMode, setFallbackMode] = useState<ThemeMode>('system');
  const activeMode = theme?.mode ?? fallbackMode;
  const speechPrefs = useSpeechPrefs();

  const applyControlChange = useCallback(
    async (ctrl: ParsedControl, nextValue: boolean | string | number) => {
      if (!canEdit) return;
      const previousCommitted = committedRef.current[ctrl.key] ?? ctrl.initialValue;

      setValues((prev) => ({ ...prev, [ctrl.key]: nextValue }));
      if (ctrl.type === 'number') {
        setNumberDrafts((prev) => ({ ...prev, [ctrl.key]: String(nextValue) }));
      }
      setControlError(null);
      setSavingKey(ctrl.key);

      const apiPath = resolveSafeApiEndpoint(ctrl.endpoint);
      if (!apiPath) {
        if (ctrl.endpoint && ctrl.endpoint.trim()) {
          setValues((prev) => ({ ...prev, [ctrl.key]: previousCommitted }));
          if (ctrl.type === 'number') {
            setNumberDrafts((prev) => ({ ...prev, [ctrl.key]: String(previousCommitted) }));
          }
          setControlError({
            ctrl,
            nextValue,
            message: 'Could not save setting.', // i18n-ignore
          });
        } else {
          committedRef.current = { ...committedRef.current, [ctrl.key]: nextValue };
        }
        setSavingKey(null);
        return;
      }

      const payload =
        ctrl.method === 'PUT' && apiPath === '/settings/app'
          ? { values: { [ctrl.payloadKey]: nextValue } }
          : { [ctrl.payloadKey]: nextValue };

      try {
        const res = await api.request<{ undo_id?: string }>({
          url: apiPath,
          method: ctrl.method,
          data: payload,
        });
        committedRef.current = { ...committedRef.current, [ctrl.key]: nextValue };
        if (res.data && typeof res.data.undo_id === 'string' && res.data.undo_id.trim()) {
          setActiveUndoId(res.data.undo_id.trim());
          setUndoState('idle');
        }
      } catch (err) {
        // Roll back to last committed value on failure.
        setValues((prev) => ({ ...prev, [ctrl.key]: previousCommitted }));
        if (ctrl.type === 'number') {
          setNumberDrafts((prev) => ({ ...prev, [ctrl.key]: String(previousCommitted) }));
        }
        setControlError({
          ctrl,
          nextValue,
          message: errorMessage(err, 'Could not save setting.'), // i18n-ignore
        });
      } finally {
        setSavingKey(null);
      }
    },
    [canEdit],
  );

  const handleUndo = useCallback(async () => {
    if (!activeUndoId || undoState === 'busy' || undoState === 'undone') return;
    setUndoState('busy');
    setUndoError(null);
    try {
      const res = await executeAppControlUndo(activeUndoId);
      setUndoState('undone');
      broadcastUiSync({ type: 'undo_settled', undo_id: activeUndoId, state: 'undone' });
      const stores = res.refresh_stores ?? [];
      if (stores.length > 0) {
        broadcastUiSync({ type: 'refresh_store', stores });
        if (stores.includes('theme')) void refreshTheme?.();
      }
      if (res.ui_actions && res.ui_actions.length > 0) {
        dispatchLocalUiActions(res.ui_actions);
      }
    } catch (err) {
      const parsed = parseUndoError(err);
      setUndoState('error');
      if (parsed.kind === 'expired') {
        setUndoError('Undo window expired.'); // i18n-ignore
      } else if (parsed.kind === 'forbidden') {
        setUndoError('Admin access is required to undo.'); // i18n-ignore
      } else if (parsed.kind === 'stale') {
        setUndoError(parsed.detail.message || 'Setting changed since this update.'); // i18n-ignore
      } else {
        setUndoError('Could not undo this change.'); // i18n-ignore
      }
    }
  }, [activeUndoId, undoState, refreshTheme]);

  const effectiveStageLink: StageLink | null =
    stageLink
    ?? (section
      ? {
          label: 'Open in Stage', // i18n-ignore
          route: `/settings/${encodeURIComponent(section)}`,
          stage: { kind: 'settings', section },
        }
      : null);

  return (
    <div
      data-widget-id={widget.widget_id || undefined}
      data-widget-kind="settings_card"
      className="max-w-2xl rounded-xl border border-line border-l-[3px] border-l-accent-ink bg-panel px-3.5 py-3 text-[13px] text-fg"
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0 space-y-0.5">
          <div className="flex flex-wrap items-center gap-2">
            <span className="inline-flex items-center gap-1.5 font-medium text-fg">
              <SlidersHorizontal size={14} className="shrink-0 text-accent-ink" aria-hidden="true" />
              <span>{widget.title || tr('ui.inlineWidgetCard.settings')}</span>
            </span>
            <span className="inline-flex items-center rounded-full bg-ok/12 px-2 py-0.5 text-[11px] font-medium text-ok">
              {'Live synced' /* i18n-ignore */}
            </span>
            {!canEdit && (
              <span className="inline-flex items-center gap-1 rounded-full border border-warn-ink/35 bg-warn/15 px-2 py-0.5 text-[11px] font-medium text-warn-ink">
                <Lock size={11} aria-hidden="true" />
                <span>{'Admin only' /* i18n-ignore */}</span>
              </span>
            )}
            {savingKey && (
              <span role="status" className="text-[11.5px] text-fg-dim">
                {'Saving…' /* i18n-ignore */}
              </span>
            )}
          </div>
          {widget.subtitle && <p className="text-[12.5px] text-fg-dim">{widget.subtitle}</p>}
          {note && <p className="text-[12px] text-fg-dim">{note}</p>}
        </div>

        <div className="flex shrink-0 flex-wrap items-center gap-2">
          {activeUndoId && undoState !== 'undone' && (
            <button
              type="button"
              disabled={!canEdit || undoState === 'busy'}
              onClick={() => void handleUndo()}
              className="inline-flex min-h-[32px] items-center gap-1 rounded-md border border-line bg-panel-2 px-2 py-1 text-[12px] font-medium text-fg hover:text-accent-ink disabled:opacity-50"
            >
              <RotateCcw size={12} aria-hidden="true" />
              <span>
                {undoState === 'busy'
                  ? 'Undoing…' // i18n-ignore
                  : 'Undo' // i18n-ignore
                }
              </span>
            </button>
          )}
          {undoState === 'undone' && (
            <span role="status" className="rounded-full bg-panel-2 px-2 py-0.5 text-[11px] text-fg-dim">
              {'Undone' /* i18n-ignore */}
            </span>
          )}
          {effectiveStageLink && (
            <StageLinkControl link={effectiveStageLink} onOpenStage={onOpenStage} />
          )}
        </div>
      </div>

      {controls.length > 0 && (
        <div className="mt-3 divide-y divide-line rounded-lg border border-line bg-panel-2/40">
          {controls.map((ctrl) => {
            const ctrlId = `${uid}-${ctrl.key}`;
            const curVal = values[ctrl.key] ?? ctrl.initialValue;
            const disabled = !canEdit || savingKey !== null;

            return (
              <div key={ctrl.key} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2.5">
                <div className="min-w-0 flex-1 basis-[180px]">
                  <label htmlFor={ctrlId} className="block text-[12.5px] font-medium text-fg">
                    {ctrl.label}
                  </label>
                  {ctrl.description && (
                    <p className="text-[11.5px] text-fg-dim">{ctrl.description}</p>
                  )}
                </div>

                {ctrl.type === 'toggle' && (
                  <input
                    id={ctrlId}
                    type="checkbox"
                    checked={curVal === true}
                    disabled={disabled}
                    onChange={(e) => void applyControlChange(ctrl, e.target.checked)}
                    className="h-4 w-4 rounded border-line accent-accent disabled:opacity-50"
                  />
                )}

                {ctrl.type === 'select' && (
                  <select
                    id={ctrlId}
                    value={String(curVal)}
                    disabled={disabled}
                    onChange={(e) => void applyControlChange(ctrl, e.target.value)}
                    className="h-9 rounded-lg border border-line bg-panel px-2 text-[12.5px] text-fg outline-none focus:border-accent disabled:opacity-50"
                  >
                    {ctrl.options.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                )}

                {ctrl.type === 'segmented' && (
                  <div
                    id={ctrlId}
                    role="radiogroup"
                    aria-label={ctrl.label}
                    className="inline-flex gap-0.5 rounded-lg border border-line bg-panel p-0.5"
                  >
                    {ctrl.options.map((opt) => {
                      const selected = String(curVal) === opt.value;
                      return (
                        <button
                          key={opt.value}
                          type="button"
                          role="radio"
                          aria-checked={selected}
                          disabled={disabled}
                          onClick={() => void applyControlChange(ctrl, opt.value)}
                          className={cn(
                            'rounded-md px-2.5 py-1 text-[12px] font-medium transition-colors disabled:opacity-50',
                            selected ? 'bg-accent text-accent-foreground' : 'text-fg-dim hover:text-fg',
                          )}
                        >
                          {opt.label}
                        </button>
                      );
                    })}
                  </div>
                )}

                {ctrl.type === 'number' && (
                  <div className="flex items-center gap-1.5">
                    <input
                      id={ctrlId}
                      type="number"
                      min={ctrl.min}
                      max={ctrl.max}
                      step={ctrl.step}
                      disabled={disabled}
                      value={numberDrafts[ctrl.key] ?? String(curVal)}
                      onChange={(e) =>
                        setNumberDrafts((prev) => ({ ...prev, [ctrl.key]: e.target.value }))
                      }
                      onBlur={() => {
                        const raw = numberDrafts[ctrl.key] ?? '';
                        const num = Number(raw);
                        if (raw.trim() !== '' && Number.isFinite(num) && num !== curVal) {
                          void applyControlChange(ctrl, num);
                        }
                      }}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter') {
                          e.preventDefault();
                          const raw = numberDrafts[ctrl.key] ?? '';
                          const num = Number(raw);
                          if (raw.trim() !== '' && Number.isFinite(num) && num !== curVal) {
                            void applyControlChange(ctrl, num);
                          }
                        }
                      }}
                      className="h-9 w-24 rounded-lg border border-line bg-panel px-2 font-mono text-[12.5px] text-fg outline-none focus:border-accent disabled:opacity-50"
                    />
                    <button
                      type="button"
                      disabled={disabled}
                      onClick={() => {
                        const raw = numberDrafts[ctrl.key] ?? '';
                        const num = Number(raw);
                        if (raw.trim() !== '' && Number.isFinite(num)) {
                          void applyControlChange(ctrl, num);
                        }
                      }}
                      className="inline-flex h-9 items-center rounded-lg border border-line bg-panel px-2.5 text-[12px] font-medium text-fg hover:text-accent-ink disabled:opacity-50"
                    >
                      {/* i18n-ignore */}
                      Apply
                    </button>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      {controls.length === 0 && section === 'appearance' && (
        <div className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-line bg-panel-2/40 px-3 py-2.5">
          {/* i18n-ignore */}
          <span className="text-[12.5px] font-medium text-fg">Color mode</span>
          <div
            role="radiogroup"
            aria-label="Color mode" // i18n-ignore
            className="inline-flex gap-0.5 rounded-lg border border-line bg-panel p-0.5"
          >
            {APPEARANCE_MODES.map((m) => {
              const selected = activeMode === m.value;
              return (
                <button
                  key={m.value}
                  type="button"
                  role="radio"
                  aria-checked={selected}
                  disabled={!canEdit}
                  onClick={() => {
                    if (theme) theme.setMode(m.value);
                    else setFallbackMode(m.value);
                  }}
                  className={cn(
                    'rounded-md px-2.5 py-1 text-[12px] font-medium transition-colors disabled:opacity-50',
                    selected ? 'bg-accent text-accent-foreground' : 'text-fg-dim hover:text-fg',
                  )}
                >
                  {m.label}
                </button>
              );
            })}
          </div>
        </div>
      )}

      {controls.length === 0 && section === 'voice' && (
        <div className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-line bg-panel-2/40 px-3 py-2.5">
          <label htmlFor={`${uid}-voice-read-aloud`} className="text-[12.5px] font-medium text-fg">
            {/* i18n-ignore */}
            Read replies aloud
          </label>
          <input
            id={`${uid}-voice-read-aloud`}
            type="checkbox"
            checked={speechPrefs.autoRead}
            disabled={!canEdit}
            onChange={(e) => setSpeechPrefs({ autoRead: e.target.checked })}
            className="h-4 w-4 rounded border-line accent-accent disabled:opacity-50"
          />
        </div>
      )}

      {controls.length === 0 && section && section !== 'appearance' && section !== 'voice' && settingKey && (
        <div className="mt-2 text-[12px] text-fg-dim">
          {/* i18n-ignore */}
          Setting: <code className="font-mono text-fg">{settingKey}</code>
        </div>
      )}

      {controlError && (
        <div
          role="alert"
          className="mt-2.5 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-danger-ink/35 bg-danger/10 px-2.5 py-2 text-[12px] text-danger-ink"
        >
          <span>{controlError.message}</span>
          <button
            type="button"
            onClick={() => void applyControlChange(controlError.ctrl, controlError.nextValue)}
            className="rounded border border-danger-ink/35 bg-panel px-2 py-0.5 text-[11.5px] font-medium text-danger-ink hover:bg-panel-2"
          >
            {/* i18n-ignore */}
            Retry
          </button>
        </div>
      )}

      {undoError && (
        <div role="alert" className="mt-2 text-[12px] text-danger-ink">
          {undoError}
        </div>
      )}
    </div>
  );
}
