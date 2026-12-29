import { useId } from 'react';
import { HARNESS_INSTALL, HARNESS_MODES, NO_TOOL_HARNESSES, hasFastMode, isAskHarness, isHarness, providerLabel } from '@/lib/providers';
import { useSystemInfo } from '@/hooks/useSystemInfo';
import { tr } from '@/lib/i18n';

/** Under a provider picker set to a coding agent CLI: whether it's installed,
 *  how to get it, and what it may do to files. */
export default function HarnessNote({
  provider, mode, onModeChange, fast, onFastChange, selectClass = '',
}: {
  provider: string; mode: string; onModeChange: (mode: string) => void;
  /** The CLI's fast mode, for CLIs that have one. Left out, no switch is shown. */
  fast?: boolean; onFastChange?: (fast: boolean) => void;
  selectClass?: string;
}) {
  const { info } = useSystemInfo();
  const id = useId();
  if (!isHarness(provider)) return null;
  const label = providerLabel(provider);
  const installed = info?.harnesses?.includes(provider);
  const installHint = HARNESS_INSTALL[provider];
  // Only some CLIs can hand their permission prompts to Cognitrix.
  const modes = HARNESS_MODES.filter((m) => m.value !== 'ask' || isAskHarness(provider));
  const current = modes.find((m) => m.value === mode) || modes.find((m) => m.value === 'edit')!;
  return (
    <div className="space-y-2 text-[12px] font-normal leading-relaxed text-fg-dim">
      <p>
        {tr('ui.harnessNote.runs')}{' '}{label}{' '}{tr('ui.harnessNote.onThisComputerSignedIn')}{' '}{label}{tr('ui.harnessNote.sOwnToolsInThe')}
        {NO_TOOL_HARNESSES.includes(provider)
          ? tr('ui.harnessNote.butCanTUseThis')
          : tr('ui.harnessNote.andCanAlsoUseThis')}
        {tr('ui.harnessNote.itWorksInTheDesktop')}
      </p>
      {info && !installed && (
        <p role="status" className="text-danger-ink">
          {tr('ui.harnessNote.labelIsnTInstalledOn', { label })}{' '}
          {installHint && <code className="font-mono text-fg">{installHint}</code>}
        </p>
      )}
      {info && installed && installHint && <p>{tr('ui.harnessNote.labelIsInstalledIfIt', { label, pop: installHint.split(', then ').pop() })}</p>}
      <label htmlFor={id} className="flex flex-col gap-1 text-[13px] font-medium text-fg">
        {tr('ui.harnessNote.whatItCanDo')}
        <select id={id} value={current.value} onChange={(e) => onModeChange(e.target.value)} className={selectClass}>
          {modes.map((m) => <option key={m.value} value={m.value}>{m.label}</option>)}
        </select>
        <span className="text-[12px] font-normal text-fg-dim">{current.detail}</span>
      </label>
      {onFastChange && hasFastMode(provider) && (
        <label className="flex items-start gap-2 text-[13px] font-medium text-fg">
          <input
            type="checkbox"
            checked={!!fast}
            onChange={(e) => onFastChange(e.target.checked)}
            className="mt-0.5 h-4 w-4 flex-none accent-[var(--accent)]"
          />
          <span className="flex flex-col gap-0.5">
            {tr('ui.harnessNote.fastMode')}
            <span className="text-[12px] font-normal text-fg-dim">
              {tr('ui.harnessNote.valueYouCanAlsoSwitch', { value: provider === 'codex'
                ? tr('ui.harnessNote.quickerRepliesOnGpt6')
                : tr('ui.harnessNote.quickerRepliesOnOpusAnd') })}
            </span>
          </span>
        </label>
      )}
    </div>
  );
}
