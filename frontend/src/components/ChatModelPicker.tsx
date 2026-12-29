import { useEffect, useMemo, useRef, useState, type KeyboardEvent as ReactKeyboardEvent } from 'react';
import { api } from '@/lib/api';
import { isCustomAcpHarness, isHarness, providerLabel, setCustomAcpLabels } from '@/lib/providers';
import { useCustomAcpHarnesses, useCustomAcpLabelsVersion } from '@/hooks/useCustomAcpHarnesses';
import ProviderIcon from '@/components/ProviderIcon';
import { MODELS_CHANGED_EVENT, currentModels, useProviderModels } from '@/lib/liveModels';
import { composerBtn, composerPopover } from '@/components/composerStyles';
import { cn } from '@/lib/utils';
import { modelName } from '@/lib/plain';
import { tr } from '@/lib/i18n';

export interface ChatModel {
  provider: string;
  model: string;
}

interface ProviderOption {
  id: string;
  default_model: string;
  label?: string;
}

// Which providers the engine can use (has a key or plan). Asked once per page load.
let optionsPending: Promise<ProviderOption[]> | null = null;
function fetchChatProviders(): Promise<ProviderOption[]> {
  if (!optionsPending) {
    optionsPending = api
      .get<{ providers: ProviderOption[] }>('/providers/chat-options')
      .then((r) => {
        const rows = Array.isArray(r.data?.providers) ? r.data.providers : [];
        const acpLabeled = rows
          .filter((p) => isCustomAcpHarness(p.id) && p.label)
          .map((p) => ({ provider_key: p.id, label: p.label }));
        if (acpLabeled.length) setCustomAcpLabels(acpLabeled, { merge: true });
        return rows;
      })
      .catch(() => {
        optionsPending = null;
        return [];
      });
  }
  return optionsPending;
}

/** Test hook. */
export function clearChatProviderCache() {
  optionsPending = null;
}

if (typeof window !== 'undefined') {
  window.addEventListener(MODELS_CHANGED_EVENT, (e: Event) => {
    if ((e as CustomEvent<{ key?: string }>).detail?.key === '*') {
      clearChatProviderCache();
    }
  });
}

/** "anthropic/claude-sonnet-5.5" -> "claude-sonnet-5.5" for the button. */
/** The model's name as people say it: "Claude Sonnet 5.5". */
export function shortModel(model: string): string {
  return modelName(model) || model;
}

const Check = () => (
  <svg aria-hidden width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round" className="flex-none text-accent-ink"><path d="M20 6 9 17l-5-5" /></svg>
);

interface Props {
  /** The agent's own provider and model. */
  agentLlm?: { provider?: string | null; model?: string | null } | null;
  /** The model picked for this chat; null uses the agent's. */
  value: ChatModel | null;
  onChange: (value: ChatModel | null) => void;
  disabled?: boolean;
  /** Text on the button instead of the model's name. */
  buttonLabel?: string;
  /** The chat's agent, so its own key's models are listed. */
  agentId?: string | number | null;
}

const listedTime = (iso?: string) =>
  iso ? new Date(iso).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' }) : '';

/** Names for the list: the provider's own, or the familiar one. Where two
 *  differ only by route (openai/gpt-5.5 and github-copilot/gpt-5.5) both
 *  get the route added, so they can be told apart by sight and by ear. */
export function modelLabels(models: string[], names: Record<string, string> = {}): Record<string, string> {
  const base = Object.fromEntries(models.map((m) => [m, names[m] || shortModel(m)]));
  const count = new Map<string, number>();
  for (const m of models) count.set(base[m], (count.get(base[m]) || 0) + 1);
  const out: Record<string, string> = {};
  for (const m of models) {
    if ((count.get(base[m]) || 0) < 2) { out[m] = base[m]; continue; }
    const cut = m.lastIndexOf('/');
    out[m] = cut > 0 ? `${base[m]} (${m.slice(0, cut)})` : `${base[m]} (${m})`;
  }
  // Still the same (e.g. no route to tell them apart): use the full id.
  const again = new Map<string, number>();
  for (const m of models) again.set(out[m], (again.get(out[m]) || 0) + 1);
  for (const m of models) if ((again.get(out[m]) || 0) > 1) out[m] = `${base[m]} (${m})`;
  return out;
}

/**
 * Provider -> model choice for the chat box. Picks only change what this chat
 * sends with each message; the agent's saved model stays as it is.
 */
export default function ChatModelPicker({ agentLlm, value, onChange, disabled, buttonLabel, agentId }: Props) {
  const agentProvider = (agentLlm?.provider || '').toLowerCase();
  const agentModel = agentLlm?.model || '';
  useCustomAcpLabelsVersion();
  // Hydrate custom ACP labels immediately when the chat's active provider is a custom ACP harness.
  useCustomAcpHarnesses({ enabled: isCustomAcpHarness(agentProvider) || isCustomAcpHarness(value?.provider) });
  const [open, setOpen] = useState(false);
  const [providers, setProviders] = useState<ProviderOption[]>([]);
  const [provider, setProvider] = useState(value?.provider || agentProvider);
  const [custom, setCustom] = useState('');
  const rootRef = useRef<HTMLDivElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    if (!open) return;
    setProvider(value?.provider || agentProvider);
    let alive = true;
    void fetchChatProviders().then((rows) => { if (alive) setProviders(rows); });
    const onDown = (e: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') { setOpen(false); buttonRef.current?.focus(); }
    };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      alive = false;
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
    // Only when the popover opens.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  // A saved key or address changes which providers are usable: ask again.
  useEffect(() => {
    if (!open) return;
    let alive = true;
    const onChanged = (e: Event) => {
      if ((e as CustomEvent<{ key: string }>).detail?.key !== '*') return;
      clearChatProviderCache();
      void fetchChatProviders().then((rows) => { if (alive) setProviders(rows); });
    };
    window.addEventListener(MODELS_CHANGED_EVENT, onChanged);
    return () => { alive = false; window.removeEventListener(MODELS_CHANGED_EVENT, onChanged); };
  }, [open]);

  const { found: live, refreshing, refreshFailed, refresh } = useProviderModels(provider, open, agentId != null ? String(agentId) : null);

  // The rail: coding agent CLIs first, then API keys; the agent's own first in its group.
  const providerIds = useMemo(() => {
    const ids = providers.map((p) => p.id);
    if (agentProvider && !ids.includes(agentProvider)) ids.unshift(agentProvider);
    const own = (id: string) => (id === agentProvider ? 0 : 1);
    return {
      cli: ids.filter(isHarness).sort((a, b) => own(a) - own(b)),
      api: ids.filter((id) => !isHarness(id)).sort((a, b) => own(a) - own(b)),
    };
  }, [providers, agentProvider]);

  const models = useMemo(() => {
    // Built-in models the provider hasn't retired, then the rest of its list.
    const list = [...currentModels(provider, live), ...live.models];
    if (provider === agentProvider && agentModel) list.unshift(agentModel);
    if (value?.provider === provider && value.model) list.unshift(value.model);
    return Array.from(new Set(list.filter(Boolean)));
  }, [provider, live, agentProvider, agentModel, value]);
  const labels = useMemo(() => modelLabels(models, live.names), [models, live.names]);

  // Agents on a coding agent CLI get it too: a model picked for the CLI goes
  // to it with --model (or -m) on the next turn, which starts a new CLI
  // session carrying the chat so far (providers/harness.py).
  if (!agentProvider) return null;

  const current = value?.model || agentModel;
  const pick = (next: ChatModel | null) => {
    // Picking the agent's own model is the same as no override.
    if (next && next.provider === agentProvider && next.model === agentModel) next = null;
    onChange(next);
    setOpen(false);
    setCustom('');
  };
  // Arrow keys move along the rail (a row on a phone, a column on wider screens).
  const onRailKey = (e: ReactKeyboardEvent<HTMLDivElement>) => {
    const step = e.key === 'ArrowDown' || e.key === 'ArrowRight' ? 1 : e.key === 'ArrowUp' || e.key === 'ArrowLeft' ? -1 : 0;
    if (!step) return;
    const all = [...providerIds.cli, ...providerIds.api];
    const next = all[(all.indexOf(provider) + step + all.length) % all.length];
    if (!next) return;
    e.preventDefault();
    setProvider(next);
    const tabs = e.currentTarget.querySelectorAll<HTMLButtonElement>('[role="tab"]');
    tabs[all.indexOf(next)]?.focus();
  };
  const isSelected = (m: string) => (value ? value.provider === provider && value.model === m : provider === agentProvider && m === agentModel);

  return (
    <div ref={rootRef} className="min-w-0">
      <button
        ref={buttonRef}
        type="button"
        disabled={disabled}
        onClick={() => setOpen((v) => !v)}
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-label={tr('ui.chatModelPicker.modelCurrentValueChange', { current: current || 'agent default', value: value ? '' : ' (agent default)' })}
        title={value ? tr('ui.chatModelPicker.itemModelThisChatOnly', { item: providerLabel(value.provider), model: value.model }) : tr('ui.chatModelPicker.itemAgentmodelTheAgentS', { item: providerLabel(agentProvider), agentModel })}
        className={cn(composerBtn, open && 'bg-panel-2 text-fg', value && 'text-fg')}
      >
        <ProviderIcon provider={value?.provider || agentProvider} size={15} />
        <span className={cn('max-w-[10rem] truncate', !buttonLabel && 'hidden sm:inline')}>{buttonLabel || shortModel(current) || (isHarness(agentProvider) && providerLabel(agentProvider)) || tr('ui.chatModelPicker.model')}</span>
        {value && <span aria-hidden className="h-1.5 w-1.5 flex-none rounded-full bg-accent" />}
        <svg aria-hidden width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" className="hidden opacity-60 sm:block"><path d="m6 9 6 6 6-6" /></svg>
      </button>
      {open && (
        <>
          <div aria-hidden className="fixed inset-0 z-40 bg-black/40 md:hidden" onClick={() => setOpen(false)} />
          <div role="dialog" aria-label={tr('ui.chatModelPicker.modelForThisChat')}
            className={cn(composerPopover, 'md:flex md:w-[36rem] md:overflow-hidden md:p-0')}>
            <div aria-hidden className="mx-auto mb-2 h-1 w-9 rounded-full bg-line md:hidden" />
            <div className="px-2 pb-1 pt-1.5 font-mono text-[10.5px] tracking-[0.1em] text-fg-dim md:hidden">{tr('ui.chatModelPicker.modelForThisChat_05d0')}</div>
            {/* The provider rail: a row of icons on a phone, a column with names on wider screens. */}
            <div role="tablist" aria-label={tr('ui.chatModelPicker.provider')} onKeyDown={onRailKey}
              className="flex gap-1.5 overflow-x-auto px-1 pb-2 md:w-52 md:flex-none md:flex-col md:gap-0.5 md:overflow-y-auto md:border-r md:border-line md:bg-bg md:p-1.5">
              {([['cli', providerIds.cli], ['api', providerIds.api]] as const).map(([group, ids]) => ids.length > 0 && (
                <div key={group} role="presentation" className="contents md:block">
                  <div role="presentation" className="hidden px-2 pb-1 pt-2 font-mono text-[10px] tracking-[0.1em] text-fg-dim md:block">
                    {tr(group === 'cli' ? 'ui.chatModelPicker.cliGroup' : 'ui.chatModelPicker.apiGroup')}
                  </div>
                  {ids.map((id) => (
                    <button
                      key={id}
                      type="button"
                      role="tab"
                      aria-selected={id === provider}
                      tabIndex={id === provider ? 0 : -1}
                      aria-label={providerLabel(id)}
                      title={providerLabel(id)}
                      onClick={() => setProvider(id)}
                      className={cn(
                        'grid h-11 w-11 flex-none place-items-center rounded-xl border transition-colors',
                        'md:flex md:h-8 md:w-full md:items-center md:gap-2.5 md:rounded-lg md:border-0 md:px-2 md:text-left md:text-[13px]',
                        id === provider
                          ? 'border-accent bg-panel-2 text-fg md:shadow-[inset_2px_0_0_rgb(var(--accent-rgb))]'
                          : 'border-line text-fg-dim hover:bg-panel-2 hover:text-fg',
                      )}
                    >
                      <ProviderIcon provider={id} size={18} />
                      <span className="hidden min-w-0 flex-1 truncate md:block">{providerLabel(id)}</span>                    </button>
                  ))}
                </div>
              ))}
            </div>
            <div className="min-w-0 md:flex md:min-h-0 md:flex-1 md:flex-col md:p-1.5">
              <div className="flex items-center gap-2 px-2 pb-1.5 pt-1 md:pt-2">
                <ProviderIcon provider={provider} size={18} />
                <span className="truncate text-[14px] font-semibold text-fg">{providerLabel(provider)}</span>
                <span className="truncate text-[11.5px] text-fg-dim">
                  {tr(isHarness(provider) ? 'ui.chatModelPicker.cliSub' : 'ui.chatModelPicker.apiSub')}
                </span>
                <button
                  type="button"
                  onClick={() => void refresh()}
                  disabled={refreshing}
                  aria-label={tr('ui.chatModelPicker.refreshModels')}
                  title={live.fetched_at
                    ? tr('ui.chatModelPicker.refreshModelsListedAt', { time: listedTime(live.fetched_at) })
                    : tr('ui.chatModelPicker.refreshModels')}
                  className="ml-auto grid h-9 w-9 flex-none place-items-center rounded-md text-fg-dim hover:bg-panel-2 hover:text-fg disabled:opacity-60 md:h-7 md:w-7"
                >
                  <svg aria-hidden width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" className={cn(refreshing && 'animate-spin motion-reduce:animate-none')}>
                    <path d="M21 12a9 9 0 0 1-15.5 6.2L3 16" /><path d="M3 21v-5h5" /><path d="M3 12a9 9 0 0 1 15.5-6.2L21 8" /><path d="M21 3v5h-5" />
                  </svg>
                </button>
              </div>
              {!refreshing && (refreshFailed || !live.live) && (live.fetched_at ? (
                <p role="status" className="px-2 pb-1 text-[11.5px] text-fg-dim">{tr('ui.chatModelPicker.savedListShown', { time: listedTime(live.fetched_at) })}</p>
              ) : (refreshFailed || live.reason) ? (
                <p role="status" className="px-2 pb-1 text-[11.5px] text-fg-dim">{tr('ui.chatModelPicker.builtInListShown', { reason: live.reason || tr('ui.chatModelPicker.couldNotUpdate') })}</p>
              ) : null)}
              <div role="listbox" aria-label={tr('ui.chatModelPicker.itemModels', { item: providerLabel(provider) })} className="max-h-56 overflow-y-auto md:max-h-none md:min-h-0 md:flex-1">
                {models.map((m) => (
                  <button
                    key={m}
                    type="button"
                    role="option"
                    aria-selected={isSelected(m)}
                    aria-label={labels[m]}
                    onClick={() => pick({ provider, model: m })}
                    className={cn('flex min-h-11 w-full items-center gap-2.5 rounded-lg px-2 text-left text-[13px] text-fg hover:bg-panel-2 md:min-h-8', isSelected(m) && 'bg-panel-2')}
                  >
                    <ProviderIcon provider={provider} size={14} />
                    <span className="min-w-0 flex-1 truncate">{labels[m]}</span>
                    <span className="hidden max-w-[45%] truncate font-mono text-[11px] text-fg-dim sm:inline" title={m}>{m}</span>
                    {isSelected(m) && <Check />}
                  </button>
                ))}
                {models.length === 0 && <p className="px-2 py-1.5 text-[12px] text-fg-dim">{tr('ui.chatModelPicker.noModelsListedForThis')}</p>}
              </div>
              <div className="mx-1 my-1.5 h-px bg-line" />
              <button
                type="button"
                onClick={() => pick(null)}
                className={cn('flex min-h-11 w-full items-center gap-2.5 rounded-lg px-2 text-left hover:bg-panel-2 md:min-h-9', !value && 'bg-panel-2')}
              >
                <ProviderIcon provider={agentProvider} size={16} />
                <span className="min-w-0 flex-1">
                  <span className="block text-[13px] font-medium text-fg">{tr('ui.chatModelPicker.agentSModel')}</span>
                  <span className="block truncate text-[11px] text-fg-dim">{providerLabel(agentProvider)} · {agentModel || tr('ui.chatModelPicker.default')}</span>
                </span>
                {!value && <Check />}
              </button>
              <form className="flex gap-1.5 px-1 pb-1 pt-1.5" onSubmit={(e) => { e.preventDefault(); if (custom.trim()) pick({ provider, model: custom.trim() }); }}>
                <label className="sr-only" htmlFor="chat-model-custom">{tr('ui.chatModelPicker.otherModelName')}</label>
                <input
                  id="chat-model-custom"
                  value={custom}
                  onChange={(e) => setCustom(e.target.value)}
                  placeholder={tr('ui.chatModelPicker.otherModelName')}
                  className="min-w-0 flex-1 rounded-md border border-line bg-bg px-2 py-1.5 font-mono text-[12px] text-fg placeholder:text-fg-dim"
                />
                <button type="submit" disabled={!custom.trim()} className="rounded-md border border-line px-2.5 text-[12px] hover:bg-panel-2 disabled:opacity-50">{tr('ui.chatModelPicker.use')}</button>
              </form>
            </div>
          </div>
        </>
      )}
    </div>
  );
}
