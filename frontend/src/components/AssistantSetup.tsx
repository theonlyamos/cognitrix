import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { api, errorMessage } from '@/lib/api';
import { Button } from '@/lib/components/ui/button';
import { Input } from '@/lib/components/ui/input';
import { Select } from '@/lib/components/ui/select';
import ProviderIcon, { ProviderSelect } from '@/components/ProviderIcon';
import { Field } from '@/components/form';
import ModelPicker from '@/components/ModelPicker';
import HarnessNote from '@/components/HarnessNote';
import { LimitBar } from '@/components/HarnessLimits';
import { AGENTS_CHANGED_EVENT, HARNESS_INSTALL, HARNESS_MODES, HARNESS_PROVIDERS, MODELS, isAskHarness, isCustomAcpHarness, isHarness, providerLabel, setCustomAcpLabels } from '@/lib/providers';
import { useCustomAcpLabelsVersion } from '@/hooks/useCustomAcpHarnesses';
import { type LimitWindow, resetClock } from '@/lib/harnessLimits';
import { SignInWaiting, useChatGPTSignIn } from '@/components/settings/ChatGPTPlan';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

interface ProviderOption {
  id: string;
  label?: string;
  needs_key: boolean;
  has_key: boolean;
  default_model: string;
  /** Connected by signing in (ChatGPT plan), not with a key. */
  sign_in?: boolean;
  /** Its credential is only added in Settings (Google Vertex AI's key file). */
  settings_key?: boolean;
  /** A coding agent CLI (Claude Code, Codex, ...) signed in on this computer. */
  harness?: boolean;
  installed?: boolean;
}

/** A specialist the assistant can hand work to (cognitrix/agents/starter_team.py). */
export interface StarterAgent {
  key: string;
  name: string;
  description: string;
  /** This person doesn't have it yet. */
  missing: boolean;
}

export interface OnboardingStatus {
  needs_setup: boolean;
  has_agents: boolean;
  suggested: { name: string; provider: string; model: string };
  providers: ProviderOption[];
  /** Absent on an older engine. */
  starter_team?: StarterAgent[];
}

/** One engine the first-run wizard offers (GET /onboarding/engines). */
export interface SetupEngine {
  id: string;
  label: string;
  kind: 'harness' | 'chatgpt';
  installed: boolean;
  /** null: not known (a CLI that never reports its plan, or not asked yet). */
  signed_in: boolean | null;
  plan: string;
  /** Percent of the week (or month) left, when known; always null for ChatGPT. */
  left: number | null;
  windows: LimitWindow[];
  resets_at: string | null;
  default_model: string;
  models: string[];
  recommended: boolean;
  /** Why it is (or isn't) the pick, one line. */
  reason: string;
  /** Why it can't be used at all (e.g. someone else's ChatGPT account), else null. */
  blocked: string | null;
  /** Models whose own limit is used up (Opus's week) while the others still run: model -> why. */
  blocked_models?: Record<string, string>;
}

interface EnginesScan {
  engines: SetupEngine[];
  recommended: string | null;
  server_mode: boolean;
}

/** A specialist with the model proposed for it (GET /onboarding/team-plan). */
interface TeamPick {
  key: string;
  name: string;
  provider: string;
  model: string;
  reason: string;
  /** On a coding agent CLI: what it may do there (read_only, ask, edit, full). */
  harness_mode?: string | null;
}

/** A specialist that couldn't run on its chosen engine and uses the Assistant's model. */
interface TeamFallback {
  key: string;
  name: string;
  provider: string;
  model: string;
  reason: string;
}

/** A specialist's default mode on a CLI (starter_team.default_harness_mode). */
const defaultTeamMode = (key: string) => (key === 'reviewer' || key === 'researcher' ? 'read_only' : 'edit');

function keyNote(option: ProviderOption | undefined): string {
  if (!option) return '';
  if (option.harness) return option.installed ? 'installed' : 'not installed';
  if (!option.needs_key) return 'no key needed';
  if (option.sign_in) return option.has_key ? 'signed in' : 'needs sign-in';
  return option.has_key ? 'key found' : 'needs a key';
}

/** Can run the assistant (as agents/engines.py usable(), less the nearly-out check). */
const usable = (e: SetupEngine) => e.installed && e.signed_in !== false && !e.blocked;
/** The backend's MIN_LEFT: below this, an engine isn't suggested. */
const MIN_LEFT = 5;

/** The weekly window, else the longest one. */
function weekly(e: SetupEngine): LimitWindow | undefined {
  return e.windows.find((w) => /week/i.test(w.id) || /week/i.test(w.label) || w.kind === 'weekly')
    ?? [...e.windows].sort((a, b) => (b.minutes ?? 0) - (a.minutes ?? 0))[0];
}

function nearlyOut(e: SetupEngine): number | null {
  if (e.left !== null && e.left !== undefined) return e.left < MIN_LEFT ? 100 - e.left : null;
  const w = weekly(e);
  return w && 100 - w.used < MIN_LEFT ? Math.round(w.used) : null;
}

/** The command that signs a CLI in ("codex login"), from its install hint. */
function signInHint(id: string): string {
  const after = (HARNESS_INSTALL[id] || '').split(', then ')[1] || '';
  return after.match(/`([^`]+)`/)?.[1] ?? '';
}

/** Just the install command, without the sign-in part. */
const installCommand = (id: string) => (HARNESS_INSTALL[id] || '').split(', then ')[0];

/**
 * First-run dialog: after a user's first sign-in, offer to set up their own
 * default assistant (engine, name, model, team). Renders nothing once the
 * user has finished or skipped it (GET /onboarding says needs_setup: false).
 */
export default function AssistantSetup() {
  const [status, setStatus] = useState<OnboardingStatus | null>(null);
  const [open, setOpen] = useState(false);

  useEffect(() => {
    let cancelled = false;
    api
      .get<OnboardingStatus>('/onboarding')
      .then((r) => {
        if (cancelled) return;
        const labeled = (r.data?.providers ?? [])
          .filter((p) => isCustomAcpHarness(p.id) && p.label)
          .map((p) => ({ provider_key: p.id, label: p.label }));
        if (labeled.length) setCustomAcpLabels(labeled, { merge: true });
        setStatus(r.data);
        setOpen(Boolean(r.data?.needs_setup));
      })
      // An older engine without /onboarding, or an API key session: no dialog.
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, []);

  if (!open || !status) return null;
  return <AssistantSetupDialog status={status} onDone={() => setOpen(false)} />;
}

type Phase = 'scanning' | 'wizard' | 'legacy';

export function AssistantSetupDialog({ status, onDone }: { status: OnboardingStatus; onDone: () => void }) {
  const navigate = useNavigate();
  useCustomAcpLabelsVersion();
  const titleId = useId();
  const descId = useId();
  const [phase, setPhase] = useState<Phase>('scanning');
  const [scan, setScan] = useState<EnginesScan | null>(null);
  const [rescanning, setRescanning] = useState(false);
  const [step, setStep] = useState<1 | 2>(1);
  // Engines (a CLI or the ChatGPT plan), or a provider with a key / Ollama.
  const [source, setSource] = useState<'engine' | 'manual'>('engine');

  const [name, setName] = useState(status.suggested.name || 'Assistant');
  const [provider, setProvider] = useState(status.suggested.provider);
  const [model, setModel] = useState(status.suggested.model);
  // Only a suggestion until the person picks one (the picker swaps a retired one).
  const [modelPicked, setModelPicked] = useState(false);
  const [apiKey, setApiKey] = useState('');
  const [harnessMode, setHarnessMode] = useState('edit');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState<'create' | 'skip' | null>(null);
  const [planConnected, setPlanConnected] = useState(false);
  const starterAgents = status.starter_team ?? [];
  const [starterTeam, setStarterTeam] = useState(true);
  const [proactive, setProactive] = useState(true);
  const [team, setTeam] = useState<TeamPick[] | null>(null);
  const [teamNote, setTeamNote] = useState('');
  const [teamLoading, setTeamLoading] = useState(false);
  const teamFor = useRef('');
  // Set after creating, when some specialists fell back to the Assistant's model.
  const [fallbacks, setFallbacks] = useState<{ agentId?: string; items: TeamFallback[] } | null>(null);

  const signInProvider = status.providers.find((p) => p.sign_in)?.id || 'chatgpt';
  const engineProvider = (e: SetupEngine) => (e.kind === 'chatgpt' ? signInProvider : e.id);

  const pickEngine = useCallback((e: SetupEngine) => {
    const id = e.kind === 'chatgpt' ? signInProvider : e.id;
    setProvider(id);
    setModel(e.default_model || e.models?.[0] || MODELS[id]?.[0] || '');
    setModelPicked(false);
    setApiKey('');
    setError('');
  }, [signInProvider]);

  const loadEngines = useCallback(async (refresh: boolean) => {
    const r = await api.get<EnginesScan>('/onboarding/engines', { params: { refresh: refresh ? 1 : 0 } });
    if (!r.data || !Array.isArray(r.data.engines)) throw new Error('no engines');
    const labeled = r.data.engines
      .filter((e) => isCustomAcpHarness(e.id) && e.label)
      .map((e) => ({ provider_key: e.id, label: e.label }));
    if (labeled.length) setCustomAcpLabels(labeled, { merge: true });
    return r.data;
  }, []);

  useEffect(() => {
    const labeled = status.providers
      .filter((p) => isCustomAcpHarness(p.id) && p.label)
      .map((p) => ({ provider_key: p.id, label: p.label }));
    if (labeled.length) setCustomAcpLabels(labeled, { merge: true });
  }, [status.providers]);

  // The first scan; an older engine without it gets today's one-step form.
  useEffect(() => {
    let cancelled = false;
    loadEngines(false)
      .then((data) => {
        if (cancelled) return;
        setScan(data);
        setPhase('wizard');
        const rec = data.engines.find((e) => e.id === data.recommended && usable(e))
          ?? data.engines.find((e) => e.recommended && usable(e))
          ?? data.engines.find((e) => usable(e) && !e.blocked);
        if (rec) pickEngine(rec);
      })
      .catch(() => { if (!cancelled) setPhase('legacy'); });
    return () => { cancelled = true; };
  }, [loadEngines, pickEngine]);

  const rescan = async () => {
    setRescanning(true);
    setError('');
    try {
      const data = await loadEngines(true);
      setScan(data);
      const current = data.engines.find((e) => engineProvider(e) === provider && usable(e));
      if (source === 'engine' && !current) {
        const rec = data.engines.find((e) => e.id === data.recommended && usable(e)) ?? data.engines.find(usable);
        if (rec) pickEngine(rec);
      }
    } catch (e) {
      setError(errorMessage(e, tr('ui.assistantSetup.couldNotScanAgain')));
    } finally {
      setRescanning(false);
    }
  };

  const planSignIn = useChatGPTSignIn(() => {
    setPlanConnected(true);
    if (phase === 'wizard') void rescan();
  });

  const engines = scan?.engines ?? [];
  const chosenEngine = source === 'engine' ? engines.find((e) => engineProvider(e) === provider) : undefined;
  const option = status.providers.find((p) => p.id === provider);
  const isHarnessProvider = Boolean(option?.harness || chosenEngine?.kind === 'harness' || isHarness(provider));
  const needsPlanSignIn = Boolean(option?.sign_in && !option.has_key && !planConnected && !(chosenEngine?.signed_in));
  const needsSettingsKey = Boolean(option?.settings_key && !option.has_key);
  const askForKey = Boolean(option?.needs_key && !option.has_key && !option.sign_in && !option.settings_key);

  const changeProvider = (next: string) => {
    setProvider(next);
    const nextOption = status.providers.find((p) => p.id === next);
    setModel(nextOption?.default_model || MODELS[next]?.[0] || '');
    setModelPicked(false);
    setApiKey('');
    setError('');
  };

  const useManual = (next?: string) => {
    setSource('manual');
    const firstKeyed = status.providers.find((p) => !p.harness && !p.sign_in && p.id !== 'ollama');
    changeProvider(next || (option && !option.harness && !option.sign_in ? provider : firstKeyed?.id || 'openai'));
  };

  const backToEngines = () => {
    setSource('engine');
    const rec = engines.find((e) => e.id === scan?.recommended && usable(e)) ?? engines.find(usable);
    if (rec) pickEngine(rec);
    setError('');
  };

  const finish = (agentId: string | undefined) => {
    if (agentId) {
      localStorage.setItem('selectedAgentId', agentId);
      window.dispatchEvent(new CustomEvent(AGENTS_CHANGED_EVENT, { detail: agentId }));
      navigate('/home');
    }
    onDone();
  };

  /** What stops the assistant step from going on, or ''. */
  const assistantProblem = (): string => {
    if (!name.trim()) return tr('ui.assistantSetup.giveYourAssistantAName');
    if (phase === 'wizard' && source === 'engine') {
      if (!chosenEngine) return tr('ui.assistantSetup.pickAnEngine');
      if (chosenEngine.blocked) return chosenEngine.reason || chosenEngine.blocked;
      if (!chosenEngine.installed) return `${tr('ui.harnessNote.labelIsnTInstalledOn', { label: chosenEngine.label })} ${HARNESS_INSTALL[chosenEngine.id] || ''}`.trim();
      if (chosenEngine.signed_in === false && !(chosenEngine.kind === 'chatgpt' && planConnected)) {
        return chosenEngine.kind === 'chatgpt'
          ? tr('ui.assistantSetup.continueWithChatgptFirstOr')
          : tr('ui.assistantSetup.signInToLabelFirst', { label: chosenEngine.label });
      }
    }
    if (!model.trim()) return tr('ui.assistantSetup.chooseAModel');
    const usedUp = chosenEngine?.blocked_models?.[model.trim()];
    if (usedUp) return tr('ui.assistantSetup.modelUsedUp', { model: model.trim(), reason: usedUp });
    if (needsPlanSignIn) return tr('ui.assistantSetup.continueWithChatgptFirstOr');
    if (option?.harness && !option.installed && !chosenEngine?.installed) {
      return `${tr('ui.harnessNote.labelIsnTInstalledOn', { label: providerLabel(provider) })} ${HARNESS_INSTALL[provider] || ''}`.trim();
    }
    if (needsSettingsKey) return tr('ui.assistantSetup.addTheItemKeyFile', { item: providerLabel(provider) });
    if (askForKey && !apiKey.trim()) return tr('ui.assistantSetup.pasteYourItemApiKey', { item: providerLabel(provider) });
    return '';
  };

  const loadTeamPlan = async () => {
    const wanted = `${provider}\n${model}`;
    if (teamFor.current === wanted) return;
    teamFor.current = wanted;
    // The old plan was for another engine or model: never send it.
    setTeam(null);
    setTeamNote('');
    setTeamLoading(true);
    try {
      const r = await api.get<{ agents: TeamPick[]; note?: string }>('/onboarding/team-plan', { params: { provider, model: model.trim() } });
      if (teamFor.current !== wanted) return;
      setTeam(Array.isArray(r.data?.agents) ? r.data.agents : null);
      setTeamNote(r.data?.note || '');
    } catch {
      // An older engine: the team runs on the Assistant's provider, as before.
      // Forget the failed one, so Back and Next asks again.
      if (teamFor.current === wanted) {
        setTeam(null);
        setTeamNote('');
        setTeamLoading(false);
        teamFor.current = '';
      }
    } finally {
      if (teamFor.current === wanted) setTeamLoading(false);
    }
  };

  const next = () => {
    const problem = assistantProblem();
    if (problem) return setError(problem);
    setError('');
    setStep(2);
    void loadTeamPlan();
  };

  const create = async () => {
    const problem = assistantProblem();
    if (problem) return setError(problem);
    // Wait for the team plan of the engine and model shown.
    if (phase === 'wizard' && step === 2 && teamLoading) return;
    setError('');
    setBusy('create');
    const sendTeam = phase === 'wizard' && starterTeam && team && team.length > 0;
    try {
      const res = await api.post('/onboarding/assistant', {
        name: name.trim(),
        provider,
        model: model.trim(),
        ...(askForKey ? { api_key: apiKey.trim() } : {}),
        ...(isHarnessProvider ? { harness_mode: harnessMode } : {}),
        ...(starterAgents.length || (phase === 'wizard' && team?.length) ? { starter_team: starterTeam } : {}),
        ...(sendTeam ? {
          team: team!.map((a) => ({
            key: a.key, provider: a.provider, model: a.model, ...(a.harness_mode ? { harness_mode: a.harness_mode } : {}),
          })),
        } : {}),
        proactive,
      });
      const fell: TeamFallback[] = Array.isArray(res.data?.team_fallbacks) ? res.data.team_fallbacks : [];
      if (fell.length) setFallbacks({ agentId: res.data?.agent?.id, items: fell });
      else finish(res.data?.agent?.id);
    } catch (e) {
      setError(errorMessage(e, tr('ui.assistantSetup.couldNotCreateTheAssistant')));
    } finally {
      setBusy(null);
    }
  };

  const skip = async () => {
    setError('');
    setBusy('skip');
    try {
      const res = await api.post('/onboarding/skip');
      finish(res.data?.agent?.id);
    } catch (e) {
      setError(errorMessage(e, tr('ui.assistantSetup.couldNotSkipSetup')));
    } finally {
      setBusy(null);
    }
  };

  const manualFields = (
    <ManualFields
      status={status} provider={provider} model={model} modelPicked={modelPicked} option={option}
      apiKey={apiKey} askForKey={askForKey} needsSettingsKey={needsSettingsKey} needsPlanSignIn={needsPlanSignIn}
      planConnected={planConnected} planSignIn={planSignIn} harnessMode={harnessMode}
      hideHarnesses={phase === 'wizard'}
      onProvider={changeProvider} onModel={(m) => { setModelPicked(true); setModel(m); }}
      onApiKey={setApiKey} onHarnessMode={setHarnessMode}
    />
  );

  const nameField = (
    <Field label={tr('ui.assistantSetup.name')} required>
      <Input value={name} onChange={(e) => setName(e.target.value)} maxLength={60} placeholder={tr('ui.assistantSetup.assistant')} autoFocus />
    </Field>
  );

  const toggles = (
    <>
      {starterAgents.length > 0 && !(phase === 'wizard' && team?.length) && (
        <Toggle checked={starterTeam} onChange={setStarterTeam} title={tr('ui.assistantSetup.addAStarterTeam')}
          detail={tr('ui.assistantSetup.mapYourAssistantHandsBigger', { map: starterAgents.map((a) => a.name).join(', ') })} />
      )}
      <Toggle checked={proactive} onChange={setProactive} title={tr('ui.assistantSetup.checkInOnMyDay')} detail={tr('ui.assistantSetup.everyFewHoursItLooks')} />
    </>
  );

  const errorBox = error && (
    <p role="alert" className="rounded border border-danger/40 bg-danger/10 px-3 py-2 text-[13px] text-danger">{error}</p>
  );

  const skipButton = (
    <Button type="button" variant="ghost" onClick={() => void skip()} disabled={busy !== null}>
      {busy === 'skip' ? tr('ui.assistantSetup.skipping') : status.has_agents ? tr('ui.assistantSetup.skipForNow') : tr('ui.assistantSetup.skipAndUseDefaults')}
    </Button>
  );

  if (fallbacks) {
    return (
      <div className="fixed inset-0 z-[75] flex items-start justify-center overflow-y-auto bg-[rgba(5,6,7,.6)] p-4 pt-[max(1rem,env(safe-area-inset-top))] pb-[max(1rem,env(safe-area-inset-bottom))] sm:items-center">
        <div role="dialog" aria-modal="true" aria-labelledby={titleId}
          className="my-8 w-[560px] max-w-full overflow-hidden rounded-2xl border border-line bg-panel shadow-panel">
          <div className="space-y-2 border-b border-line px-5 pb-5 pt-6 sm:px-6">
            <h2 id={titleId} className="text-[22px] font-semibold leading-tight">{tr('ui.assistantSetup.yourAssistantIsReady')}</h2>
            <p className="text-[13.5px] leading-relaxed text-fg-dim">{tr('ui.assistantSetup.someSpecialistsFellBack')}</p>
          </div>
          <ul className="space-y-2 px-5 py-5 sm:px-6">
            {fallbacks.items.map((f) => (
              <li key={f.key} className="rounded-xl border border-line px-3.5 py-2.5 text-[12.5px] leading-relaxed">
                <span className="block text-[13.5px] font-medium text-fg">{f.name}</span>
                <span className="block text-fg-dim">
                  {tr('ui.assistantSetup.couldNotRunOnEngine', { engine: `${providerLabel(f.provider)} · ${f.model}` })}
                  {f.reason ? ` ${f.reason}` : ''}
                </span>
              </li>
            ))}
          </ul>
          <div className="flex justify-end border-t border-line bg-panel-2/60 px-5 py-4 sm:px-6">
            <Button type="button" onClick={() => finish(fallbacks.agentId)}>{tr('ui.assistantSetup.continue')}</Button>
          </div>
        </div>
      </div>
    );
  }

  const wizard = phase !== 'legacy';
  const title = !wizard ? tr('ui.assistantSetup.setUpYourAssistant') : step === 1 ? tr('ui.assistantSetup.pickYourEngine') : tr('ui.assistantSetup.yourTeamSModels');
  const intro = !wizard
    ? tr('ui.assistantSetup.cognitrixComesWithAPersonal')
    : phase === 'scanning'
      ? tr('ui.assistantSetup.checkingWhichCodingAgents')
      : step === 1
        ? tr('ui.assistantSetup.pickWhatYourAssistantRuns')
        : tr('ui.assistantSetup.yourAssistantSuggestsAModel', { engine: `${providerLabel(provider)} · ${model}` });

  return (
    <div className="fixed inset-0 z-[75] flex items-start justify-center overflow-y-auto bg-[rgba(5,6,7,.6)] p-4 pt-[max(1rem,env(safe-area-inset-top))] pb-[max(1rem,env(safe-area-inset-bottom))] sm:items-center">
      <form
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        aria-describedby={descId}
        onSubmit={(e) => {
          e.preventDefault();
          if (wizard && step === 1) next();
          else void create();
        }}
        className="my-8 w-[560px] max-w-full overflow-hidden rounded-2xl border border-line bg-panel shadow-panel"
      >
        <div className="space-y-2 border-b border-line px-5 pb-5 pt-6 sm:px-6">
          <div className="font-mono text-[10.5px] tracking-[0.14em] text-accent-ink">{tr('ui.assistantSetup.welcomeToCognitrix')}</div>
          <h2 id={titleId} className="text-[22px] font-semibold leading-tight">{title}</h2>
          {wizard && <Steps step={step} />}
          <p id={descId} className="text-[13.5px] leading-relaxed text-fg-dim">{intro}</p>
        </div>

        {phase === 'legacy' && (
          <div className="space-y-4 px-6 py-5">
            {nameField}
            {manualFields}
            {toggles}
            {errorBox}
          </div>
        )}

        {phase === 'scanning' && <ScanningList />}

        {phase === 'wizard' && step === 1 && (
          <div className="space-y-4 px-5 py-5 sm:px-6">
            {scan?.server_mode && (
              <p role="note" className="rounded border border-line bg-panel-2 px-3.5 py-2.5 text-[12.5px] leading-relaxed text-fg-dim">
                {tr('ui.assistantSetup.serverModeNote')}
              </p>
            )}
            {source === 'engine' ? (
              <EngineList
                engines={engines}
                recommended={scan?.recommended ?? null}
                selected={chosenEngine?.id ?? ''}
                onPick={pickEngine}
                planSignIn={planSignIn}
                planConnected={planConnected}
                onManual={useManual}
                serverMode={Boolean(scan?.server_mode)}
              />
            ) : (
              <div className="space-y-4">
                {manualFields}
                <button type="button" onClick={backToEngines} className="text-[12.5px] font-medium text-accent-ink hover:underline">
                  {tr('ui.assistantSetup.backToEngines')}
                </button>
              </div>
            )}
            <div className="flex justify-end">
              <button type="button" onClick={() => void rescan()} disabled={rescanning}
                className="text-[12.5px] font-medium text-accent-ink hover:underline disabled:opacity-60">
                {rescanning ? tr('ui.assistantSetup.scanning') : `↻ ${tr('ui.assistantSetup.rescan')}`}
              </button>
            </div>
            {source === 'engine' && chosenEngine && usable(chosenEngine) && (
              <div className="space-y-4 border-t border-line pt-4">
                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                  {nameField}
                  <Field label={tr('ui.assistantSetup.model')} required>
                    <ModelPicker provider={provider} value={model} provisional={!modelPicked}
                      onChange={(m) => { setModelPicked(true); setModel(m); }} />
                  </Field>
                </div>
                {Object.keys(chosenEngine.blocked_models ?? {}).length > 0 && (
                  <p className="-mt-2 text-[12px] leading-relaxed text-fg-dim">
                    {tr('ui.assistantSetup.usedUpForNow', { list: Object.keys(chosenEngine.blocked_models ?? {}).join(', ') })}
                  </p>
                )}
                {chosenEngine.kind === 'harness' && <HarnessNote provider={provider} mode={harnessMode} onModeChange={setHarnessMode} />}
              </div>
            )}
            {source === 'manual' && nameField}
            {errorBox}
          </div>
        )}

        {phase === 'wizard' && step === 2 && (
          <div className="space-y-4 px-5 py-5 sm:px-6">
            {starterTeam && (
              <TeamList
                team={team} loading={teamLoading} engines={engines} manualProvider={source === 'manual' ? provider : ''}
                engineProvider={engineProvider} onChange={setTeam}
              />
            )}
            {starterTeam && team && team.length > 0 && <SpreadNote team={team} note={teamNote} />}
            {(team?.length ?? 0) > 0 && (
              <Toggle checked={starterTeam} onChange={setStarterTeam} title={tr('ui.assistantSetup.addAStarterTeam')}
                detail={tr('ui.assistantSetup.theyRunOnTheModelsAbove')} />
            )}
            {toggles}
            {errorBox}
          </div>
        )}

        <div className="flex flex-col-reverse gap-2 border-t border-line bg-panel-2/60 px-5 py-4 sm:flex-row sm:items-center sm:justify-between sm:px-6">
          {skipButton}
          {!wizard && (
            <Button type="submit" disabled={busy !== null}>
              {busy === 'create' ? tr('ui.assistantSetup.creating') : tr('ui.assistantSetup.createAssistant')}
            </Button>
          )}
          {wizard && step === 1 && (
            <Button type="submit" disabled={busy !== null || phase === 'scanning'}>{tr('ui.assistantSetup.nextTeamModels')}</Button>
          )}
          {wizard && step === 2 && (
            <div className="flex flex-col-reverse gap-2 sm:flex-row">
              <Button type="button" variant="outline" onClick={() => { setStep(1); setError(''); }} disabled={busy !== null}>{tr('ui.assistantSetup.back')}</Button>
              <Button type="submit" disabled={busy !== null || teamLoading}>
                {busy === 'create' ? tr('ui.assistantSetup.creating') : starterTeam && team?.length ? tr('ui.assistantSetup.createAssistantAndTeam') : tr('ui.assistantSetup.createAssistant')}
              </Button>
            </div>
          )}
        </div>
      </form>
    </div>
  );
}

function Steps({ step }: { step: 1 | 2 }) {
  const items = [tr('ui.assistantSetup.pickYourEngine'), tr('ui.assistantSetup.yourTeamSModels')];
  return (
    <ol className="flex flex-wrap items-center gap-x-3 gap-y-1 pt-1 text-[12px]">
      {items.map((label, i) => {
        const n = i + 1;
        const done = n < step;
        const current = n === step;
        return (
          <li key={label} aria-current={current ? 'step' : undefined}
            className={cn('flex items-center gap-1.5', current ? 'font-medium text-fg' : 'text-fg-dim')}>
            <span className={cn('grid h-5 w-5 place-items-center rounded-full text-[11px] tabular-nums',
              current ? 'bg-accent text-accent-foreground' : done ? 'bg-panel-2 text-accent-ink' : 'border border-line text-fg-dim')}>
              {done ? '✓' : n}
            </span>
            {label}
          </li>
        );
      })}
    </ol>
  );
}

function ScanningList() {
  const rows = [...HARNESS_PROVIDERS, 'chatgpt'];
  return (
    <div className="space-y-2 px-5 py-5 sm:px-6" role="status" aria-live="polite">
      <ul className="divide-y divide-line rounded-xl border border-line">
        {rows.map((id) => (
          <li key={id} className="flex items-center gap-3 px-3.5 py-2.5">
            <ProviderIcon provider={id} size={22} />
            <span className="min-w-0 flex-1">
              <span className="block truncate text-[13.5px] font-medium">{providerLabel(id)}</span>
              <span className="block text-[12px] text-fg-dim">{tr('ui.assistantSetup.lookingOnThisComputer')}</span>
            </span>
            <span aria-hidden className="h-3.5 w-3.5 flex-none animate-spin rounded-full border-2 border-line border-t-accent" />
          </li>
        ))}
      </ul>
      <p className="text-[12px] leading-relaxed text-fg-dim">{tr('ui.assistantSetup.cognitrixOnlyLooksForThe')}</p>
    </div>
  );
}

function EngineList({
  engines, recommended, selected, onPick, planSignIn, planConnected, onManual, serverMode = false,
}: {
  engines: SetupEngine[];
  recommended: string | null;
  selected: string;
  onPick: (e: SetupEngine) => void;
  planSignIn: ReturnType<typeof useChatGPTSignIn>;
  planConnected: boolean;
  onManual: (provider?: string) => void;
  /** A shared server: no CLI runs here, so there is nothing to install or find. */
  serverMode?: boolean;
}) {
  const group = useId();
  const harnesses = engines.filter((e) => e.kind === 'harness');
  const chatgpt = engines.filter((e) => e.kind === 'chatgpt');
  const installed = harnesses.filter((e) => e.installed);
  const missing = harnesses.filter((e) => !e.installed);
  const rec = engines.find((e) => e.id === recommended) ?? engines.find((e) => e.recommended);
  const empty = installed.length === 0 && !chatgpt.some((e) => e.signed_in);

  const row = (e: SetupEngine) => (
    <EngineRow key={e.id} engine={e} group={group} checked={selected === e.id} recommended={rec?.id === e.id}
      onPick={() => onPick(e)} planSignIn={planSignIn} planConnected={planConnected} />
  );

  return (
    <div className="space-y-3">
      {rec && usable(rec) && rec.reason && (
        <p className="rounded-lg border border-accent/40 bg-accent/10 px-3.5 py-2.5 text-[12.5px] leading-relaxed text-fg">
          <span aria-hidden className="text-accent-ink">★ </span>
          {rec.reason}
        </p>
      )}
      {empty && !serverMode && (
        <div className="rounded-xl border border-line bg-panel-2 px-3.5 py-3">
          <p className="text-[13.5px] font-medium">{tr('ui.assistantSetup.noCodingAgentsFound')}</p>
          <p className="mt-0.5 text-[12.5px] leading-relaxed text-fg-dim">{tr('ui.assistantSetup.installOneSignInOnce')}</p>
        </div>
      )}
      <div role="radiogroup" aria-label={tr('ui.assistantSetup.pickYourEngine')} className="divide-y divide-line overflow-hidden rounded-xl border border-line">
        {!empty && installed.map(row)}
        {chatgpt.map(row)}
      </div>
      {missing.length > 0 && !serverMode && (
        <details open={empty} className="group rounded-xl border border-line px-3.5 py-2.5 text-[12.5px]">
          <summary className="cursor-pointer text-fg-dim">
            {tr('ui.assistantSetup.notInstalledCount', { list: missing.map((e) => e.label).join(', ') })}
          </summary>
          <ul className="mt-2 space-y-2">
            {missing.map((e) => (
              <li key={e.id} className="min-w-0">
                <div className="flex items-center gap-2 font-medium text-fg">
                  <ProviderIcon provider={e.id} size={16} />
                  {e.label}
                </div>
                <code className="mt-1 block overflow-x-auto whitespace-nowrap rounded bg-panel-2 px-2 py-1 font-mono text-[11.5px] text-fg">{installCommand(e.id)}</code>
              </li>
            ))}
          </ul>
        </details>
      )}
      {empty && (
        <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
          <div className="rounded-xl border border-line px-3.5 py-3">
            <p className="text-[13px] font-medium">{tr('ui.assistantSetup.useAnApiKeyInstead')}</p>
            <p className="mt-0.5 text-[12px] leading-relaxed text-fg-dim">{tr('ui.assistantSetup.anthropicOpenaiGoogleGroqAnd')}</p>
            <Button type="button" variant="outline" size="sm" className="mt-2" onClick={() => onManual()}>{tr('ui.assistantSetup.useAnApiKey')}</Button>
          </div>
          <div className="rounded-xl border border-line px-3.5 py-3">
            <p className="text-[13px] font-medium">{tr('ui.assistantSetup.useOllama')}</p>
            <p className="mt-0.5 text-[12px] leading-relaxed text-fg-dim">{tr('ui.assistantSetup.runsModelsOnThisComputer')}</p>
            <Button type="button" variant="outline" size="sm" className="mt-2" onClick={() => onManual('ollama')}>{tr('ui.assistantSetup.useOllama')}</Button>
          </div>
        </div>
      )}
      {!empty && (
        <button type="button" onClick={() => onManual()} className="text-[12.5px] text-fg-dim underline-offset-2 hover:text-fg hover:underline">
          {tr('ui.assistantSetup.orUseAnApiKeyOrOllama')}
        </button>
      )}
    </div>
  );
}

function EngineRow({
  engine: e, group, checked, recommended, onPick, planSignIn, planConnected,
}: {
  engine: SetupEngine;
  group: string;
  checked: boolean;
  recommended: boolean;
  onPick: () => void;
  planSignIn: ReturnType<typeof useChatGPTSignIn>;
  planConnected: boolean;
}) {
  const ready = usable(e);
  const out = ready ? nearlyOut(e) : null;
  const w = weekly(e);
  const chatgptWaiting = e.kind === 'chatgpt' && e.signed_in === false;
  const badge = !e.installed
    ? tr('ui.assistantSetup.notInstalled')
    : e.signed_in === false
      ? planConnected && e.kind === 'chatgpt' ? tr('ui.assistantSetup.connectedRescan') : tr('ui.assistantSetup.notSignedIn')
      : recommended
        ? tr('ui.assistantSetup.recommended')
        : out !== null
          ? tr('ui.assistantSetup.nearlyOut')
          : '';
  const badgeTone = recommended && ready ? 'bg-accent/15 text-accent-ink' : out !== null ? 'bg-danger/10 text-danger-ink' : 'bg-panel-2 text-fg-dim';
  const hint = signInHint(e.id);
  const sub = [e.plan || (ready ? tr('ui.harnessLimits.planUnknown') : '')].filter(Boolean).join(' · ');

  return (
    <div className={cn('px-3.5 py-3', checked && 'bg-accent/5')}>
      <label className={cn('flex items-start gap-3', ready ? 'cursor-pointer' : 'cursor-default')}>
        <input type="radio" name={group} checked={checked} disabled={!ready} onChange={onPick}
          className="mt-2 flex-none accent-[var(--accent)]" aria-describedby={`${group}-${e.id}-why`} />
        <ProviderIcon provider={e.kind === 'chatgpt' ? 'chatgpt' : e.id} size={26} className="mt-0.5" />
        <span className="min-w-0 flex-1">
          <span className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
            <span className="text-[14px] font-medium text-fg">{e.label}</span>
            {badge && <span className={cn('rounded-full px-2 py-[1px] text-[11px] font-medium', badgeTone)}>{badge}</span>}
          </span>
          {sub && <span className="block truncate font-mono text-[11px] text-fg-dim">{sub}</span>}
          <span id={`${group}-${e.id}-why`} className="block text-[12.5px] leading-relaxed text-fg-dim">
            {out !== null
              ? tr('ui.assistantSetup.notPickedNOfThisWeek', { n: out })
              : e.blocked
                ? e.reason || e.blocked
                : ready && !recommended && e.reason
                  ? e.reason
                  : ready && !e.windows.length && e.kind === 'harness' && e.signed_in === null
                    ? tr('ui.assistantSetup.doesnTShareItsLimits')
                    : ''}
            {e.kind === 'harness' && e.installed && e.signed_in === false && (
              <>
                {tr('ui.assistantSetup.installedButNoPlan')}
                {hint && <>{' '}<code className="font-mono text-[11.5px] text-fg">{hint}</code></>}
              </>
            )}
          </span>
        </span>
      </label>
      {ready && w && (
        <div className="ml-[58px] mt-1">
          <LimitBar w={w} compact />
          {w.resets_at && (
            <p className="text-[11.5px] text-fg-dim">{tr('ui.harnessLimits.resetsAt', { when: resetClock(w.resets_at) })}</p>
          )}
        </div>
      )}
      {chatgptWaiting && !planConnected && (
        <div className="ml-[58px] mt-2 space-y-2">
          <p className="text-[12px] leading-relaxed text-fg-dim">{tr('ui.assistantSetup.runsOnYourChatgptPlus')}</p>
          {!planSignIn.flowId && (
            <button type="button" onClick={() => void planSignIn.start(false)}
              className="inline-flex h-9 items-center rounded-lg bg-[#0d0d0d] px-3.5 text-[12.5px] font-medium text-white hover:bg-[#2a2a2a] dark:bg-white dark:text-[#0d0d0d] dark:hover:bg-[#e6e6e6]">
              {tr('ui.assistantSetup.continueWithChatgpt')}
            </button>
          )}
          <div className="-mx-3.5"><SignInWaiting signIn={planSignIn} /></div>
          {planSignIn.error && <p role="alert" className="text-[12px] text-danger-ink">{planSignIn.error}</p>}
        </div>
      )}
    </div>
  );
}

function TeamList({
  team, loading, engines, manualProvider, engineProvider, onChange,
}: {
  team: TeamPick[] | null;
  loading: boolean;
  engines: SetupEngine[];
  manualProvider: string;
  engineProvider: (e: SetupEngine) => string;
  onChange: (team: TeamPick[]) => void;
}) {
  const choices = useMemo(() => {
    const ids = engines.filter(usable).map(engineProvider);
    if (manualProvider && !ids.includes(manualProvider)) ids.push(manualProvider);
    for (const a of team ?? []) if (!ids.includes(a.provider)) ids.push(a.provider);
    return ids;
  }, [engines, engineProvider, manualProvider, team]);

  if (loading) return <p role="status" className="text-[12.5px] text-fg-dim">{tr('ui.assistantSetup.suggestingModels')}</p>;
  if (!team || team.length === 0) return null;

  const update = (i: number, patch: Partial<TeamPick>) => onChange(team.map((a, j) => (j === i ? { ...a, ...patch } : a)));
  const defaultFor = (id: string) => engines.find((e) => engineProvider(e) === id)?.default_model || MODELS[id]?.[0] || '';

  return (
    <ul className="divide-y divide-line rounded-xl border border-line">
      {team.map((a, i) => (
        <li key={a.key} className="flex flex-col gap-2 px-3.5 py-3 sm:flex-row sm:items-center sm:gap-3">
          <span className="min-w-0 flex-1">
            <span className="block text-[13.5px] font-medium">{a.name}</span>
            {a.reason && <span className="block text-[12px] leading-snug text-fg-dim">{a.reason}</span>}
          </span>
          <span className="flex min-w-0 flex-col gap-1.5 sm:w-[260px] sm:flex-none">
            <span className="relative block">
              <ProviderIcon provider={a.provider} size={16} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2" />
              <Select aria-label={tr('ui.assistantSetup.engineForName', { name: a.name })} value={a.provider}
                onChange={(e) => update(i, {
                  provider: e.target.value, model: defaultFor(e.target.value),
                  harness_mode: isHarness(e.target.value) ? (a.harness_mode || defaultTeamMode(a.key)) : null,
                })}
                className="pl-9">
                {choices.map((id) => <option key={id} value={id}>{providerLabel(id)}</option>)}
              </Select>
            </span>
            <ModelPicker provider={a.provider} value={a.model} ariaLabel={tr('ui.assistantSetup.modelForName', { name: a.name })}
              onChange={(m) => update(i, { model: m })} />
            {isHarness(a.provider) && (
              <Select aria-label={tr('ui.assistantSetup.whatNameCanDo', { name: a.name })}
                value={a.harness_mode || defaultTeamMode(a.key)}
                onChange={(e) => update(i, { harness_mode: e.target.value })}>
                {HARNESS_MODES.filter((m) => m.value !== 'ask' || isAskHarness(a.provider)).map((m) => (
                  <option key={m.value} value={m.value}>{m.label}</option>
                ))}
              </Select>
            )}
          </span>
        </li>
      ))}
    </ul>
  );
}

function SpreadNote({ team, note }: { team: TeamPick[]; note: string }) {
  const counts = new Map<string, number>();
  for (const a of team) counts.set(a.provider, (counts.get(a.provider) ?? 0) + 1);
  return (
    <div className="rounded-xl border border-line bg-panel-2 px-3.5 py-3 text-[12.5px] leading-relaxed">
      <p>
        <span className="font-medium text-fg">{tr('ui.assistantSetup.spreadAcrossYourPlans')}</span>{' '}
        <span className="text-fg-dim">{note || tr('ui.assistantSetup.spreadNoteDefault')}</span>
      </p>
      <ul className="mt-2 flex flex-wrap gap-1.5">
        {[...counts].map(([id, n]) => (
          <li key={id} className="inline-flex items-center gap-1.5 rounded-full border border-line bg-panel px-2 py-0.5 text-[11.5px]">
            <ProviderIcon provider={id} size={12} />
            {providerLabel(id)} · {n}
          </li>
        ))}
      </ul>
    </div>
  );
}

function Toggle({ checked, onChange, title, detail }: { checked: boolean; onChange: (v: boolean) => void; title: string; detail: string }) {
  return (
    <label className="flex cursor-pointer items-start gap-2.5 rounded border border-line bg-panel-2 px-3.5 py-3">
      <input type="checkbox" checked={checked} onChange={(e) => onChange(e.target.checked)} className="mt-[3px] accent-[var(--accent)]" />
      <span className="min-w-0">
        <span className="block text-[13.5px] font-medium">{title}</span>
        <span className="mt-0.5 block text-[12.5px] leading-relaxed text-fg-dim">{detail}</span>
      </span>
    </label>
  );
}

/** Today's provider form: a provider with a key, the ChatGPT plan, Ollama, or (on an older engine) a CLI. */
function ManualFields({
  status, provider, model, modelPicked, option, apiKey, askForKey, needsSettingsKey, needsPlanSignIn, planConnected,
  planSignIn, harnessMode, hideHarnesses, onProvider, onModel, onApiKey, onHarnessMode,
}: {
  status: OnboardingStatus;
  provider: string;
  model: string;
  modelPicked: boolean;
  option: ProviderOption | undefined;
  apiKey: string;
  askForKey: boolean;
  needsSettingsKey: boolean;
  needsPlanSignIn: boolean;
  planConnected: boolean;
  planSignIn: ReturnType<typeof useChatGPTSignIn>;
  harnessMode: string;
  /** The wizard lists the CLIs itself. */
  hideHarnesses: boolean;
  onProvider: (p: string) => void;
  onModel: (m: string) => void;
  onApiKey: (k: string) => void;
  onHarnessMode: (m: string) => void;
}) {
  return (
    <>
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
        <Field label={tr('ui.assistantSetup.provider')} hint={keyNote(option)}>
          <ProviderSelect provider={provider} value={provider} onChange={(e) => onProvider(e.target.value)}>
            <optgroup label={tr('ui.agent.generalTab.modelProviders')}>
              {status.providers.filter((p) => !p.harness).map((p) => (
                <option key={p.id} value={p.id}>
                  {providerLabel(p.id)}
                  {p.needs_key && (p.has_key || (p.sign_in && planConnected)) ? ' ✓' : ''}
                </option>
              ))}
            </optgroup>
            {!hideHarnesses && status.providers.some((p) => p.harness) && (
              <optgroup label={tr('ui.agent.generalTab.codingAgentsOnThisComputer')}>
                {status.providers.filter((p) => p.harness).map((p) => (
                  <option key={p.id} value={p.id}>
                    {(isCustomAcpHarness(p.id) && p.label) || providerLabel(p.id)}
                    {p.installed ? ' ✓' : ''}
                  </option>
                ))}
              </optgroup>
            )}
          </ProviderSelect>
        </Field>
        <Field label={tr('ui.assistantSetup.model')} required>
          <ModelPicker provider={provider} value={model} provisional={!modelPicked} onChange={onModel} />
        </Field>
      </div>

      {option?.harness && <HarnessNote provider={provider} mode={harnessMode} onModeChange={onHarnessMode} />}

      {askForKey && (
        <Field label={tr('ui.assistantSetup.apiKey')} required hint={tr('ui.assistantSetup.keptWithThisAssistant')}>
          <Input type="password" autoComplete="off" value={apiKey} onChange={(e) => onApiKey(e.target.value)} placeholder={`${provider.toUpperCase()}_API_KEY`} />
        </Field>
      )}
      {askForKey && (
        <p className="-mt-2 text-[12px] leading-relaxed text-fg-dim">
          {tr('ui.assistantSetup.noItemKeyIsSet', { item: providerLabel(provider) })}{' '}{tr('ui.assistantSetup.toTheEngineSEnv')}
        </p>
      )}
      {needsSettingsKey && (
        <p className="-mt-2 text-[12px] leading-relaxed text-fg-dim">
          {tr('ui.assistantSetup.addTheItemKeyFile', { item: providerLabel(provider) })}
        </p>
      )}
      {option?.sign_in && (
        <div className="-mt-1 space-y-2 rounded border border-line bg-panel-2 py-3 text-[12.5px] leading-relaxed text-fg-dim">
          <p className="px-3.5">
            {needsPlanSignIn ? tr('ui.assistantSetup.runsOnYourChatgptPlus') : tr('ui.assistantSetup.usingChatgptPlanYouCan')}
          </p>
          {needsPlanSignIn && !planSignIn.flowId && (
            <div className="px-3.5">
              <button type="button" onClick={() => void planSignIn.start(false)}
                className="inline-flex h-9 items-center rounded-lg bg-[#0d0d0d] px-3.5 text-[12.5px] font-medium text-white hover:bg-[#2a2a2a] dark:bg-white dark:text-[#0d0d0d]">
                {tr('ui.assistantSetup.continueWithChatgpt')}
              </button>
            </div>
          )}
          <SignInWaiting signIn={planSignIn} />
          {planSignIn.error && <p role="alert" className="px-3.5 text-danger-ink">{planSignIn.error}</p>}
        </div>
      )}
      {provider === 'ollama' && (
        <p className="-mt-2 text-[12px] leading-relaxed text-fg-dim">
          {tr('ui.assistantSetup.ollamaRunsModelsOnThis')}{' '}
          <span className="font-mono text-[11.5px]">{tr('ui.assistantSetup.ollamaPullModel', { model: model || 'llama3.2' })}</span>.
        </p>
      )}
    </>
  );
}
