import { useId, useState } from 'react';
import { AgentBadge } from '@/components/StartChat';
import { AVATAR_HUES } from '@/lib/agentAvatar';
import { Link, useNavigate } from 'react-router-dom';
import { api, errorMessage } from '@/lib/api';
import ModelPicker from '@/components/ModelPicker';
import ProviderIcon from '@/components/ProviderIcon';
import { BASE_URLS, HARNESS_PROVIDERS, MODELS, PROVIDERS, ignoresTemperature, isCustomAcpHarness, isHarness, providerLabel } from '@/lib/providers';
import { useCustomAcpHarnesses } from '@/hooks/useCustomAcpHarnesses';
import HarnessNote from '@/components/HarnessNote';
import PlanNote from '@/components/PlanNote';
import { REASONING_LEVELS } from '@/lib/reasoning';
import { SERVICE_TIERS, normalizeServiceTier, supportsServiceTier } from '@/lib/speed';
import { handleFor, payloadFrom, promptSummary, type TabProps } from '@/lib/agentDraft';
import { Card, Check, Eyebrow, buttonClass, inputClass, linkButtonClass } from '@/components/agent/ui';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';
import Lessons from '@/components/agent/Lessons';

const labelClass = 'flex flex-col gap-1.5 text-[13px] font-medium';

export default function GeneralTab({ agent, draft, update, overview, catalog, remove }: TabProps) {
  const navigate = useNavigate();
  const { enabledHarnesses: customAcpHarnesses } = useCustomAcpHarnesses();
  const ids = { name: useId(), desc: useId(), provider: useId(), model: useId(), reasoning: useId(), speedTier: useId(), temp: useId(), max: useId(), base: useId(), backup: useId(), backupModel: useId(), prompt: useId() };
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const noTemperature = ignoresTemperature(draft.provider, draft.model);
  const words = draft.systemPrompt.trim() ? draft.systemPrompt.trim().split(/\s+/).length : 0;

  const changeProvider = (next: string) => {
    const customDefault = customAcpHarnesses.find((h) => h.provider_key === next)?.models?.[0];
    update({
      provider: next,
      model: MODELS[next]?.[0] || customDefault || '',
      baseUrl: BASE_URLS[next] || '',
      ...(supportsServiceTier(next) ? {} : { serviceTier: '' }),
    });
  };

  const teams = overview?.teams || [];
  const teamLine = teams.length
    ? teams.map((t) => {
      const others = t.members.filter((m) => m.id !== agent.id).map((m) => handleFor(m.name));
      return tr('ui.agent.generalTab.teamValueNameValue2Mention', { value: t.leader_id === agent.id ? 'you lead' : 'you are in', name: t.name, value2: others.length ? ` with ${others.join(', ')}` : '' });
    }).join('\n')
    : '';

  const duplicate = async () => {
    setBusy(true);
    setError('');
    try {
      const payload = payloadFrom(agent.id, draft, catalog, agent.tools || []);
      delete payload.id;
      payload.name = `${draft.name.trim() || agent.name} (copy)`;
      const res = await api.post<{ id: string }>('/agents', payload);
      if (res.data?.id) navigate(`/agents/${res.data.id}/general`);
    } catch (e) {
      setError(errorMessage(e, tr('ui.agent.generalTab.couldNotCopyTheAgent')));
    } finally {
      setBusy(false);
    }
  };

  const exportFile = () => {
    const payload = payloadFrom(agent.id, draft, catalog, agent.tools || []);
    delete payload.id;
    const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `${(draft.name || 'agent').trim().replace(/[^\w-]+/g, '-').toLowerCase()}.agent.json`;
    a.click();
    URL.revokeObjectURL(url);
  };

  return (
    <div className="flex flex-col gap-[18px]">
      <Card title={tr('ui.agent.generalTab.identity')} description={tr('ui.agent.generalTab.howTheAgentShowsUp')}>
        <div className="grid grid-cols-1 gap-x-[18px] gap-y-3.5 md:grid-cols-2">
          <label htmlFor={ids.name} className={labelClass}>
            {tr('ui.agent.generalTab.name')}
            <input id={ids.name} value={draft.name} onChange={(e) => update({ name: e.target.value })} className={inputClass} />
          </label>
          <div className={labelClass}>
            {tr('ui.agent.generalTab.mentionName')}
            <div className="flex h-11 items-center rounded border border-dashed border-line px-3 font-mono text-[13px] font-normal text-fg-dim md:h-10">
              {handleFor(draft.name || agent.name)}
            </div>
            <span className="text-[12px] font-normal text-fg-dim">{tr('ui.agent.generalTab.madeFromTheNameTeammates')}</span>
          </div>
          <label htmlFor={ids.desc} className={cn(labelClass, 'md:col-span-2')}>
            {tr('ui.agent.generalTab.shortDescription')}
            <input id={ids.desc} value={draft.description} maxLength={300} onChange={(e) => update({ description: e.target.value })}
              placeholder={tr('ui.agent.generalTab.whatThisAgentIsFor')} className={inputClass} />
            <span className="text-[12px] font-normal text-fg-dim">{tr('ui.agent.generalTab.shownOnTheAgentList')}</span>
          </label>
          <div className={cn(labelClass, 'md:col-span-2')}>
            {tr('ui.agent.generalTab.thumbnail')}
            <div className="flex flex-wrap items-center gap-3 font-normal">
              <AgentBadge name={draft.name || agent.name} avatar={{ emoji: draft.avatarEmoji, hue: draft.avatarHue }} size="lg" />
              <div role="radiogroup" aria-label={tr('ui.agent.generalTab.thumbnailColour')} className="flex flex-wrap items-center gap-1.5">
                <button
                  type="button"
                  role="radio"
                  aria-checked={draft.avatarHue === null}
                  onClick={() => update({ avatarHue: null })}
                  className={cn('h-11 rounded-md border px-2.5 text-[12px] md:h-7', draft.avatarHue === null ? 'border-fg text-fg' : 'border-line text-fg-dim hover:border-fg-dim')}
                >
                  {tr('ui.agent.generalTab.auto')}
                </button>
                {AVATAR_HUES.map((hue) => (
                  <button
                    key={hue}
                    type="button"
                    role="radio"
                    aria-checked={draft.avatarHue === hue}
                    aria-label={tr('ui.agent.generalTab.colourValue', { value: AVATAR_HUES.indexOf(hue) + 1 })}
                    onClick={() => update({ avatarHue: hue })}
                    style={{ background: `hsl(${hue} 65% 52%)` }}
                    className={cn('h-11 w-11 rounded-md border-2 md:h-7 md:w-7', draft.avatarHue === hue ? 'border-fg' : 'border-transparent')}
                  />
                ))}
              </div>
              <input
                value={draft.avatarEmoji}
                onChange={(e) => update({ avatarEmoji: e.target.value.replace(/\p{ASCII}/gu, "").slice(0, 8) })}
                aria-label={tr('ui.agent.generalTab.thumbnailEmoji')}
                placeholder={tr('ui.agent.generalTab.emoji')}
                className={cn(inputClass, 'w-24 text-center')}
              />
            </div>
            <span className="text-[12px] font-normal text-fg-dim">{tr('ui.agent.generalTab.shownInTheChatList')}</span>
          </div>
        </div>
      </Card>

      <Card title={tr('ui.agent.generalTab.model')} description={tr('ui.agent.generalTab.providerKeysAreSetIn')}>
        <div className="grid grid-cols-1 gap-x-[18px] gap-y-3.5 md:grid-cols-2">
          <label htmlFor={ids.provider} className={labelClass}>
            {tr('ui.agent.generalTab.provider')}
            <span className="relative block">
            <ProviderIcon provider={draft.provider} size={16} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2" />
            <select id={ids.provider} value={draft.provider} onChange={(e) => changeProvider(e.target.value)} className={cn(inputClass, 'pl-9')}>
              <optgroup label={tr('ui.agent.generalTab.modelProviders')}>
                {[...new Set([...PROVIDERS, ...(isHarness(draft.provider) ? [] : [draft.provider])])].map((p) => <option key={p} value={p}>{providerLabel(p)}</option>)}
              </optgroup>
              <optgroup label={tr('ui.agent.generalTab.codingAgentsOnThisComputer')}>
                {[
                  ...new Set([
                    ...HARNESS_PROVIDERS,
                    ...customAcpHarnesses.map((h) => h.provider_key),
                    ...(isCustomAcpHarness(draft.provider) ? [draft.provider] : []),
                  ]),
                ].map((p) => <option key={p} value={p}>{providerLabel(p)}</option>)}
              </optgroup>
            </select>
            </span>
          </label>
          <div className={labelClass}>
            <label htmlFor={ids.model}>{tr('ui.agent.generalTab.model')}</label>
            <ModelPicker id={ids.model} provider={draft.provider} value={draft.model} onChange={(model) => update({ model })} className="font-normal"
              agentId={agent?.id ? String(agent.id) : null} />
          </div>
          {draft.provider === 'chatgpt' && <div className="md:col-span-2"><PlanNote provider={draft.provider} /></div>}
          {isHarness(draft.provider) && (
            <div className="md:col-span-2">
              <HarnessNote provider={draft.provider} mode={draft.harnessMode} onModeChange={(harnessMode) => update({ harnessMode })} fast={draft.fastMode} onFastChange={(fastMode) => update({ fastMode })} selectClass={inputClass} />
            </div>
          )}
          <label htmlFor={ids.reasoning} className={labelClass}>
            {tr('ui.agent.generalTab.reasoning')}
            <select id={ids.reasoning} value={draft.reasoning} onChange={(e) => update({ reasoning: e.target.value })} className={inputClass}>
              <option value="">{tr('ui.agent.generalTab.providerDefault')}</option>
              {REASONING_LEVELS.map((l) => <option key={l.value} value={l.value}>{l.label}</option>)}
            </select>
            <span className="text-[12px] font-normal text-fg-dim">{tr('ui.agent.generalTab.howHardItThinksBefore')}</span>
          </label>
          {supportsServiceTier(draft.provider) && (
            <label htmlFor={ids.speedTier} className={labelClass}>
              {tr('ui.agent.generalTab.speedTier')}
              <select
                id={ids.speedTier}
                aria-label={tr('ui.agent.generalTab.speedTier')}
                value={draft.serviceTier}
                onChange={(e) => update({ serviceTier: normalizeServiceTier(e.target.value) })}
                className={inputClass}
              >
                <option value="">{tr('ui.agent.generalTab.appDefault')}</option>
                {SERVICE_TIERS.map((tier) => (
                  <option key={tier.value} value={tier.value}>{tier.label}</option>
                ))}
              </select>
              <span className="text-[12px] font-normal text-fg-dim">
                {SERVICE_TIERS.find((tier) => tier.value === draft.serviceTier)?.detail
                  ?? tr('ui.agent.generalTab.followsTheAppWideDefault')}
              </span>
            </label>
          )}
        </div>
        <details className="mt-4">
          <summary className="cursor-pointer text-[13px] text-fg-dim hover:text-fg">{tr('ui.agent.generalTab.advancedTemperatureMaxTokensCustom')}</summary>
          <div className="mt-3 grid grid-cols-1 gap-x-[18px] gap-y-3.5 md:grid-cols-3">
            <label htmlFor={ids.temp} className={labelClass}>
              {tr('ui.agent.generalTab.temperatureValue', { value: noTemperature ? tr('ui.agent.generalTab.notUsed') : `· ${draft.temperature.toFixed(2)}` })}
              <input id={ids.temp} type="range" min={0} max={1} step={0.05} value={draft.temperature} disabled={noTemperature}
                onChange={(e) => update({ temperature: Number(e.target.value) })}
                className="mt-3 h-2 w-full cursor-pointer appearance-none rounded-full bg-panel-2 accent-[var(--accent)] disabled:cursor-not-allowed disabled:opacity-40" />
            </label>
            {!isHarness(draft.provider) && (
              <>
                <label htmlFor={ids.max} className={labelClass}>
                  {tr('ui.agent.generalTab.maxTokens')}
                  <input id={ids.max} inputMode="numeric" value={draft.maxTokens} onChange={(e) => update({ maxTokens: e.target.value.replace(/[^\d]/g, '') })}
                    placeholder={tr('ui.agent.generalTab.providerDefault')} className={cn(inputClass, 'font-normal')} />
                </label>
                <label htmlFor={ids.base} className={labelClass}>
                  {tr('ui.agent.generalTab.baseUrl')}
                  <input id={ids.base} value={draft.baseUrl} onChange={(e) => update({ baseUrl: e.target.value })}
                    placeholder={BASE_URLS[draft.provider] || 'https://…'} className={cn(inputClass, 'font-mono text-[12px] font-normal')} />
                </label>
              </>
            )}
          </div>
          <div className="mt-3.5 grid grid-cols-1 gap-x-[18px] gap-y-3.5 md:grid-cols-3">
            <label htmlFor={ids.backup} className={labelClass}>
              {tr('ui.agent.generalTab.backupModel')}
              <select id={ids.backup} value={draft.backupProvider} className={inputClass}
                onChange={(e) => {
                  const next = e.target.value;
                  const customDefault = customAcpHarnesses.find((h) => h.provider_key === next)?.models?.[0];
                  update({ backupProvider: next, backupModel: MODELS[next]?.[0] || customDefault || '' });
                }}>
                <option value="">{tr('ui.agent.generalTab.automatic')}</option>
                <option value="none">{tr('ui.agent.generalTab.neverSwitch')}</option>
                <optgroup label={tr('ui.agent.generalTab.modelProviders')}>
                  {PROVIDERS.filter((p) => p !== 'chatgpt').map((p) => <option key={p} value={p}>{providerLabel(p)}</option>)}
                </optgroup>
                <optgroup label={tr('ui.agent.generalTab.codingAgentsOnThisComputer')}>
                  {[
                    ...new Set([
                      ...HARNESS_PROVIDERS,
                      ...customAcpHarnesses.map((h) => h.provider_key),
                      ...(isCustomAcpHarness(draft.backupProvider) ? [draft.backupProvider] : []),
                    ]),
                  ].map((p) => <option key={p} value={p}>{providerLabel(p)}</option>)}
                </optgroup>
              </select>
            </label>
            {draft.backupProvider && draft.backupProvider !== 'none' && (
              <div className={labelClass}>
                <label htmlFor={ids.backupModel}>{tr('ui.agent.generalTab.backupModelName')}</label>
                <ModelPicker id={ids.backupModel} provider={draft.backupProvider} value={draft.backupModel} onChange={(backupModel) => update({ backupModel })} className="font-normal" />
              </div>
            )}
            <p className="self-end text-[12px] text-fg-dim md:col-span-1">{tr('ui.agent.generalTab.usedWhenThisAgentS')}</p>
          </div>
        </details>
      </Card>

      <Card title={tr('ui.agent.generalTab.instructions')} description={tr('ui.agent.generalTab.yourPartOfTheSystem')}>
        <label htmlFor={ids.prompt} className="sr-only">{tr('ui.agent.generalTab.systemPrompt')}</label>
        <textarea id={ids.prompt} rows={10} value={draft.systemPrompt} onChange={(e) => update({ systemPrompt: e.target.value })}
          placeholder={tr('ui.agent.generalTab.youAreAHelpfulAssistant')}
          className="w-full resize-y rounded border border-line bg-bg p-3 font-mono text-[12.5px] leading-relaxed text-fg placeholder:text-fg-dim focus:border-accent" />
        <div className="mt-1.5 text-[12px] text-fg-dim">{words} {words === 1 ? tr('ui.agent.generalTab.word') : tr('ui.agent.generalTab.words')}</div>
      </Card>

      <Card
        title={tr('ui.agent.generalTab.memory')}
        description={tr('ui.agent.generalTab.notesThisAgentKeepsAbout')}
        aside={<Link to="/settings/memory" className={linkButtonClass}>{tr('ui.agent.generalTab.seeMemories')}</Link>}
      >
        <div className="flex flex-col gap-4">
          <Check
            checked={draft.memoryReadGlobal}
            onChange={(memoryReadGlobal) => update({ memoryReadGlobal })}
            label={tr('ui.agent.generalTab.useYourSharedMemories')}
            detail={tr('ui.agent.generalTab.offForAgentsThatShouldn')}
          />
          <Check
            checked={draft.memoryReadGlobal && draft.memorySaveGlobal}
            disabled={!draft.memoryReadGlobal}
            onChange={(memorySaveGlobal) => update({ memorySaveGlobal })}
            label={tr('ui.agent.generalTab.saveNewMemoriesForAll')}
            detail={tr('ui.agent.generalTab.offKeepsWhatItLearns')}
          />
        </div>
        {agent?.id && <Lessons agentId={String(agent.id)} />}
      </Card>

      <Card>
        <Eyebrow>{tr('ui.agent.generalTab.whatTheAgentIsTold')}</Eyebrow>
        <pre className="mt-3 whitespace-pre-wrap font-mono text-[12.5px] leading-relaxed text-fg">{promptSummary(draft, teamLine)}</pre>
        <p className="mt-2.5 text-[12px] text-fg-dim">{tr('ui.agent.generalTab.aSummaryOfWhatEvery')}</p>
      </Card>

      <Card tone="danger">
        <div className="flex flex-wrap items-center gap-2.5">
          <div className="min-w-[240px] flex-1">
            <h2 className="text-[15px] font-semibold">{tr('ui.agent.generalTab.copyOrRemove')}</h2>
            <p className="mt-0.5 text-[13px] text-fg-dim">{tr('ui.agent.generalTab.deletingRemovesTheAgentFrom')}</p>
          </div>
          <button type="button" onClick={() => void duplicate()} disabled={busy} className={buttonClass}>{tr('ui.agent.generalTab.duplicate')}</button>
          <button type="button" onClick={exportFile} className={buttonClass}>{tr('ui.agent.generalTab.exportAsFile')}</button>
          {(agent.my_role || 'owner') === 'owner' && (
            <button type="button" onClick={remove} className={cn(buttonClass, 'border-danger/60 text-danger-ink hover:bg-danger/10')}>{tr('ui.agent.generalTab.deleteAgent')}</button>
          )}
        </div>
        {error && <p role="alert" className="mt-2 text-[12.5px] text-danger-ink">{error}</p>}
      </Card>
    </div>
  );
}
