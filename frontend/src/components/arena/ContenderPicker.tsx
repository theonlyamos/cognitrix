import { X } from 'lucide-react';
import { Select } from '@/lib/components/ui/select';
import { LETTERS, MAX_CONTENDERS, type ArenaOptions, type ContenderPick } from '@/lib/arena';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

/** Rows of "agent + model": 2 to 4 contenders for a match or a prompt set run. */
export default function ContenderPicker({ options, value, onChange }: {
  options: ArenaOptions;
  value: ContenderPick[];
  onChange: (next: ContenderPick[]) => void;
}) {
  const set = (index: number, patch: Partial<ContenderPick>) =>
    onChange(value.map((c, i) => (i === index ? { ...c, ...patch } : c)));
  const remove = (index: number) => onChange(value.filter((_, i) => i !== index));
  const add = () => onChange([...value, { agent_id: '', model: '' }]);
  const agentOf = (id: string) => options.agents.find((a) => a.id === id);

  return (
    <div className="space-y-2">
      {value.map((pick, index) => {
        const agent = agentOf(pick.agent_id);
        return (
          <div key={index} className="flex items-center gap-2">
            <span
              aria-hidden
              className="flex h-7 w-7 flex-none items-center justify-center rounded-full bg-panel-2 font-mono text-[12px] font-semibold text-fg"
            >
              {LETTERS[index]}
            </span>
            <Select
              aria-label={tr('ui.arena.contenderPicker.contenderItemAgent', { item: LETTERS[index] })}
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
              aria-label={tr('ui.arena.contenderPicker.contenderItemModel', { item: LETTERS[index] })}
              value={pick.model}
              onChange={(e) => set(index, { model: e.target.value })}
              className="min-w-0 flex-1"
            >
              <option value="">{agent ? (agent.model ? tr('ui.arena.contenderPicker.itsOwnModelModel', { model: agent.model }) : tr('ui.arena.contenderPicker.itsOwnModel')) : tr('ui.arena.contenderPicker.mainAssistantSModel')}</option>
              <optgroup label={tr('ui.arena.contenderPicker.models')}>
                {options.models.map((m) => (
                  <option key={m.id} value={m.id}>{m.detail ? `${m.label} · ${m.detail}` : m.label}</option>
                ))}
              </optgroup>
              {options.clis.length > 0 && (
                <optgroup label={tr('ui.arena.contenderPicker.codingAgentClis')}>
                  {options.clis.flatMap((cli) =>
                    cli.models.map((model) => (
                      <option
                        key={`${cli.provider}/${model}`}
                        value={`${cli.provider}/${model}`}
                        disabled={!cli.available}
                        title={cli.why || undefined}
                      >
                        {`${cli.label} · ${model}`}
                      </option>
                    )),
                  )}
                </optgroup>
              )}
            </Select>
            <button
              type="button"
              onClick={() => remove(index)}
              disabled={value.length <= 2}
              aria-label={tr('ui.arena.contenderPicker.removeContenderItem', { item: LETTERS[index] })}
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
