import { useEffect, useMemo, useRef, useState } from 'react';
import { X } from 'lucide-react';
import { Select } from '@/lib/components/ui/select';
import { MAX_CONTENDERS, type ArenaOptions, type ContenderPick } from '@/lib/arena';
import {
  MODELS_CHANGED_EVENT,
  UPDATING_POLL_MS,
  fetchProviderModels,
  listKey,
  type LiveModels,
} from '@/lib/liveModels';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

const UPDATING_MAX_POLLS = 60;

function cliModelsFor(
  cli: ArenaOptions['clis'][number],
  live: LiveModels | undefined,
  keep: string[],
): string[] {
  const base = Array.from(new Set((cli.models ?? []).filter(Boolean)));
  const retired = !live || live.provisional ? {} : live.retired || {};
  const listed = new Set(live?.models ?? []);
  const checkListed = Boolean(live && live.complete && !live.provisional);
  const filteredBase = base.filter(
    (m) => keep.includes(m) || (!(m in retired) && (!checkListed || listed.has(m))),
  );
  return Array.from(new Set([...filteredBase, ...(live?.models ?? []).filter(Boolean)]));
}

function cliModelLabels(models: string[], names: Record<string, string>): Record<string, string> {
  const base = Object.fromEntries(models.map((m) => [m, (names[m] || '').trim() || m]));
  const count = new Map<string, number>();
  for (const m of models) count.set(base[m], (count.get(base[m]) || 0) + 1);
  const out: Record<string, string> = {};
  for (const m of models) {
    if ((count.get(base[m]) || 0) < 2) {
      out[m] = base[m];
      continue;
    }
    const cut = m.lastIndexOf('/');
    out[m] = cut > 0 ? `${base[m]} (${m.slice(0, cut)})` : `${base[m]} (${m})`;
  }
  const again = new Map<string, number>();
  for (const m of models) again.set(out[m], (again.get(out[m]) || 0) + 1);
  for (const m of models) {
    if ((again.get(out[m]) || 0) > 1) out[m] = `${base[m]} (${m})`;
  }
  return out;
}

/** Rows of "agent + model": 2 to 4 contenders for a match or a prompt set run. */
export default function ContenderPicker({ options, value, onChange }: {
  options: ArenaOptions;
  value: ContenderPick[];
  onChange: (next: ContenderPick[]) => void;
}) {
  const availableKey = options.clis
    .filter((cli) => cli.available && cli.provider)
    .map((cli) => cli.provider)
    .join('\0');
  const availableProviders = useMemo(
    () => (availableKey ? Array.from(new Set(availableKey.split('\0'))) : []),
    [availableKey],
  );
  const savedAgentModelsByProvider = useMemo(() => {
    const byProvider = new Map<string, string[]>();
    for (const a of options.agents) {
      if (!a.cli || !a.provider) continue;
      const model = (a.model || '').trim();
      if (!model) continue;
      const list = byProvider.get(a.provider);
      if (list) {
        if (!list.includes(model)) list.push(model);
      } else {
        byProvider.set(a.provider, [model]);
      }
    }
    return byProvider;
  }, [options.agents]);
  const [liveByProvider, setLiveByProvider] = useState<Record<string, { gen: number; found: LiveModels }>>({});
  const resetGenRef = useRef(0);

  useEffect(() => {
    setLiveByProvider((prev) => {
      const active = new Set(availableProviders);
      const keys = Object.keys(prev);
      if (keys.every((k) => active.has(k))) return prev;
      const next: Record<string, { gen: number; found: LiveModels }> = {};
      for (const k of keys) {
        if (active.has(k)) next[k] = prev[k];
      }
      return next;
    });
    if (availableProviders.length === 0) return;
    let alive = true;
    const timers = new Map<string, number>();
    const polls = new Map<string, number>();
    const tickets = new Map<string, number>();

    const stopPoll = (provider: string) => {
      const timerId = timers.get(provider);
      if (timerId !== undefined) {
        window.clearTimeout(timerId);
        timers.delete(provider);
      }
    };

    const apply = (provider: string, gen: number, next: LiveModels) => {
      setLiveByProvider((prev) => {
        const existing = prev[provider];
        const terminalProvisional = Boolean(next.provisional && !next.updating);
        const missing = next.failed
          || terminalProvisional
          || (!next.live && next.models.length === 0 && !next.fetched_at);
        if (
          missing
          && existing
          && existing.gen === gen
          && existing.found.models.length > 0
          && !existing.found.provisional
        ) {
          if (!existing.found.updating) return prev;
          return { ...prev, [provider]: { gen, found: { ...existing.found, updating: false } } };
        }
        if (terminalProvisional) {
          if (!existing) return prev;
          const updated = { ...prev };
          delete updated[provider];
          return updated;
        }
        return { ...prev, [provider]: { gen, found: next } };
      });
    };

    const settle = (provider: string) => {
      setLiveByProvider((prev) => {
        const existing = prev[provider];
        if (!existing || !existing.found.updating) return prev;
        if (existing.found.provisional) {
          const next = { ...prev };
          delete next[provider];
          return next;
        }
        return { ...prev, [provider]: { ...existing, found: { ...existing.found, updating: false } } };
      });
    };

    const load = (provider: string) => {
      stopPoll(provider);
      const ticket = (tickets.get(provider) ?? 0) + 1;
      const gen = resetGenRef.current;
      tickets.set(provider, ticket);
      void fetchProviderModels(provider).then((res) => {
        if (!alive || tickets.get(provider) !== ticket) return;
        apply(provider, gen, res);
        const count = polls.get(provider) ?? 0;
        const waiting = Boolean(res.updating) || (Boolean(res.failed) && count > 0);
        if (!waiting) {
          polls.set(provider, 0);
          return;
        }
        if (count >= UPDATING_MAX_POLLS) {
          polls.set(provider, 0);
          settle(provider);
          return;
        }
        polls.set(provider, count + 1);
        const id = window.setTimeout(() => {
          timers.delete(provider);
          if (alive && tickets.get(provider) === ticket) load(provider);
        }, UPDATING_POLL_MS);
        timers.set(provider, id);
      });
    };

    for (const provider of availableProviders) load(provider);

    const onChanged = (e: Event) => {
      const key = (e as CustomEvent<{ key?: string }>).detail?.key;
      if (!key) return;
      if (key === '*') {
        resetGenRef.current += 1;
        for (const provider of availableProviders) {
          polls.set(provider, 0);
          load(provider);
        }
        return;
      }
      for (const provider of availableProviders) {
        if (key === listKey(provider)) {
          polls.set(provider, 0);
          load(provider);
        }
      }
    };

    window.addEventListener(MODELS_CHANGED_EVENT, onChanged);
    return () => {
      alive = false;
      for (const timerId of timers.values()) window.clearTimeout(timerId);
      timers.clear();
      polls.clear();
      window.removeEventListener(MODELS_CHANGED_EVENT, onChanged);
    };
  }, [availableProviders]);

  const set = (index: number, patch: Partial<ContenderPick>) =>
    onChange(value.map((c, i) => (i === index ? { ...c, ...patch } : c)));
  const remove = (index: number) => onChange(value.filter((_, i) => i !== index));
  const add = () => onChange([...value, { agent_id: '', model: '' }]);
  const agentOf = (id: string) => options.agents.find((a) => a.id === id);

  return (
    <div className="space-y-2">
      {value.map((pick, index) => {
        const agent = agentOf(pick.agent_id);
        const cliGroups = options.clis
          .map((cli) => {
            const prefix = `${cli.provider}/`;
            const selectedModel = pick.model.startsWith(prefix) ? pick.model.slice(prefix.length) : '';
            const savedForCli = savedAgentModelsByProvider.get(cli.provider) ?? [];
            const keep = selectedModel ? [selectedModel, ...savedForCli] : savedForCli;
            const live = cli.available ? liveByProvider[cli.provider]?.found : undefined;
            const models = cliModelsFor(cli, live, keep);
            const mergedNames = { ...(cli.names ?? {}), ...(live?.names ?? {}) };
            const labels = cliModelLabels(models, mergedNames);
            return { cli, models, labels };
          })
          .filter((group) => group.models.length > 0);
        const hasSelectedModel = !pick.model
          || options.models.some((m) => m.id === pick.model)
          || cliGroups.some(({ cli, models }) => models.some((m) => `${cli.provider}/${m}` === pick.model));

        return (
          <div key={index} className="flex items-center gap-2">
            <span
              aria-hidden
              className="flex h-7 w-7 flex-none items-center justify-center rounded-full bg-panel-2 font-mono text-[12px] font-semibold text-fg"
            >
              {index + 1}
            </span>
            <Select
              aria-label={tr('ui.arena.contenderPicker.contenderItemAgent', { item: index + 1 })}
              value={pick.agent_id}
              onChange={(e) => set(index, { agent_id: e.target.value })}
              className="min-w-0 flex-1"
            >
              <option value="">{tr('ui.arena.contenderPicker.modelOnly')}</option>
              {options.agents.map((a) => (
                <option key={a.id} value={a.id}>{a.main ? tr('ui.arena.contenderPicker.nameMain', { name: a.name }) : a.name}</option>
              ))}
            </Select>
            <Select
              aria-label={tr('ui.arena.contenderPicker.contenderItemModel', { item: index + 1 })}
              value={pick.model}
              onChange={(e) => set(index, { model: e.target.value })}
              className="min-w-0 flex-1"
            >
              <option value="">{agent ? (agent.model ? tr('ui.arena.contenderPicker.itsOwnModelModel', { model: agent.model }) : tr('ui.arena.contenderPicker.itsOwnModel')) : tr('ui.arena.contenderPicker.mainAssistantSModel')}</option>
              {!hasSelectedModel && (
                <option key={pick.model} value={pick.model}>{pick.model}</option>
              )}
              {options.models.length > 0 && (
                <optgroup label={tr('ui.arena.contenderPicker.models')}>
                  {options.models.map((m) => (
                    <option key={m.id} value={m.id}>{m.detail ? `${m.label} · ${m.detail}` : m.label}</option>
                  ))}
                </optgroup>
              )}
              {cliGroups.map(({ cli, models, labels }) => (
                <optgroup key={cli.provider} label={cli.label}>
                  {models.map((model) => (
                    <option
                      key={`${cli.provider}/${model}`}
                      value={`${cli.provider}/${model}`}
                      disabled={!cli.available}
                      title={cli.why || undefined}
                    >
                      {`${cli.label} · ${labels[model]}`}
                    </option>
                  ))}
                </optgroup>
              ))}
            </Select>
            <button
              type="button"
              onClick={() => remove(index)}
              disabled={value.length <= 2}
              aria-label={tr('ui.arena.contenderPicker.removeContenderItem', { item: index + 1 })}
              className={cn(
                'flex h-9 w-9 flex-none items-center justify-center rounded-lg text-fg-dim hover:bg-panel-2 hover:text-fg',
                value.length <= 2 && 'invisible',
              )}
            >
              <X size={15} aria-hidden />
            </button>
          </div>
        );
      })}
      {value.length < MAX_CONTENDERS && (
        <button type="button" onClick={add} className="text-[13px] font-medium text-accent-ink hover:underline">
          {tr('ui.arena.contenderPicker.addContender')}
        </button>
      )}
    </div>
  );
}
