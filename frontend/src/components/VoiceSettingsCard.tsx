import { useEffect, useState } from 'react';
import { errorMessage } from '@/lib/api';
import { Input } from '@/lib/components/ui/input';
import { Select } from '@/lib/components/ui/select';
import { Field } from '@/components/form';
import {
  downloadLocalWhisperModel,
  getVoiceSettings,
  notifyVoiceSettingsChanged,
  saveVoiceSettings,
  type VoiceProviderOption,
  type VoiceSettings,
} from '@/lib/voice';
import { notifySpeechOptionsChanged } from '@/lib/speech';
import { tr } from '@/lib/i18n';

function isProviderReady(option: VoiceProviderOption | undefined): boolean {
  if (!option) return false;
  if (option.needs_key === false) return Boolean(option.local?.available);
  return Boolean(option.server_key || option.user_key);
}

function localModelLabel(modelId: string, downloaded: boolean): string {
  const base = modelId === 'tiny'
    ? tr('ui.voiceSettingsCard.localModelTiny')
    : modelId === 'base'
      ? tr('ui.voiceSettingsCard.localModelBase')
      : modelId === 'small'
        ? tr('ui.voiceSettingsCard.localModelSmall')
        : modelId;
  return downloaded ? tr('ui.voiceSettingsCard.localModelDownloadedSuffix', { label: base }) : base;
}

/** Settings › Voice input: which speech-to-text provider and model the mic
 *  button uses, and a key (or local Whisper model) for it. */
export function VoiceSettingsCard() {
  const [settings, setSettings] = useState<VoiceSettings | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [model, setModel] = useState('');
  const [apiKey, setApiKey] = useState('');
  const [busy, setBusy] = useState(false);
  const [downloading, setDownloading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState<string | null>(null);

  useEffect(() => {
    getVoiceSettings()
      .then((s) => { setSettings(s); setModel(s.model); })
      .catch((e) => setLoadError(errorMessage(e, tr('ui.voiceSettingsCard.couldNotLoadVoiceSettings'))));
  }, []);

  useEffect(() => {
    if (settings && window.location.hash === '#voice-input') {
      document.getElementById('voice-input')?.scrollIntoView({ block: 'start' });
    }
  }, [settings]);

  if (loadError) return <p role="alert" className="text-[12.5px] text-danger-ink">{loadError}</p>;
  if (!settings) return <p className="text-[13px] text-fg-dim">{tr('ui.voiceSettingsCard.loading')}</p>;

  const providerId = settings.provider || settings.effective.provider;
  const option = settings.providers.find((p) => p.id === providerId);
  const isLocal = option?.needs_key === false;
  const isReady = isProviderReady(option);
  const activeLocalModel = isLocal
    ? ((settings.provider === option.id ? model : settings.effective.model) || option.default_model)
    : '';
  const localDownloaded = Boolean(isLocal && option?.local?.models?.[activeLocalModel]?.downloaded);

  const save = async (update: Parameters<typeof saveVoiceSettings>[0], message: string) => {
    setBusy(true);
    setError(null);
    setSaved(null);
    try {
      const next = await saveVoiceSettings(update);
      setSettings(next);
      setModel(next.model);
      setSaved(message);
      notifyVoiceSettingsChanged();
      if (update.api_key !== undefined) notifySpeechOptionsChanged();  // read-aloud voices follow the keys
    } catch (e) {
      setError(errorMessage(e, tr('ui.voiceSettingsCard.couldNotSaveVoiceSettings')));
    } finally {
      setBusy(false);
    }
  };

  const changeProvider = (next: string) => {
    setApiKey('');
    void save({ provider: next }, tr('ui.voiceSettingsCard.providerSaved'));
  };

  const saveModel = (explicitModel?: string) => {
    if (!settings.provider) return;
    const nextModel = (explicitModel ?? model).trim();
    if (nextModel === settings.model) return;
    setModel(nextModel);
    void save({ provider: settings.provider, model: nextModel }, tr('ui.voiceSettingsCard.modelSaved'));
  };

  const saveKey = () => {
    if (!apiKey.trim() || !providerId) return;
    void save({ provider: providerId, api_key: apiKey.trim() }, tr('ui.voiceSettingsCard.keySaved'));
    setApiKey('');
  };

  const removeKey = () => void save({ provider: providerId, api_key: '' }, tr('ui.voiceSettingsCard.keyRemoved'));

  const downloadModel = async () => {
    if (!isLocal || !activeLocalModel) return;
    setDownloading(true);
    setError(null);
    setSaved(null);
    try {
      const res = await downloadLocalWhisperModel(activeLocalModel);
      if (res.settings) {
        setSettings(res.settings);
        setModel(res.settings.model);
      }
      setSaved(res.already_present
        ? tr('ui.voiceSettingsCard.localModelAlreadyReady', { model: res.model })
        : tr('ui.voiceSettingsCard.localModelDownloaded', { model: res.model }));
      notifyVoiceSettingsChanged();
    } catch (e) {
      setError(errorMessage(e, tr('ui.voiceSettingsCard.couldNotDownloadLocalModel')));
    } finally {
      setDownloading(false);
    }
  };

  const autoLabel = settings.effective.provider
    ? `Auto (${settings.providers.find((p) => p.id === settings.effective.provider)?.label})`
    : tr('ui.voiceSettingsCard.autoNoProviderReady');

  return (
    <div className="space-y-3">
      <p className="text-[13px] leading-relaxed text-fg-dim">
        {tr('ui.voiceSettingsCard.theMicButtonInThe')}
      </p>

      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <Field label={tr('ui.voiceSettingsCard.provider')}>
          <Select value={settings.provider} onChange={(e) => changeProvider(e.target.value)} disabled={busy || downloading}>
            <option value="">{autoLabel}</option>
            {settings.providers.map((p) => (
              <option key={p.id} value={p.id}>
                {p.label}
                {isProviderReady(p) ? ' ✓' : ''}
              </option>
            ))}
          </Select>
        </Field>
        <Field
          label={isLocal ? tr('ui.voiceSettingsCard.modelSize') : tr('ui.voiceSettingsCard.model')}
          hint={settings.provider ? undefined : tr('ui.voiceSettingsCard.pickAProviderToChange')}
        >
          {isLocal ? (
            <Select
              value={activeLocalModel}
              onChange={(e) => saveModel(e.target.value)}
              disabled={busy || downloading || !settings.provider}
            >
              {(option?.models || []).map((m) => (
                <option key={m} value={m}>
                  {localModelLabel(m, Boolean(option?.local?.models?.[m]?.downloaded))}
                </option>
              ))}
            </Select>
          ) : (
            <Input
              list="voice-model-suggestions"
              value={settings.provider ? model : settings.effective.model}
              placeholder={option?.default_model || tr('ui.voiceSettingsCard.modelName')}
              onChange={(e) => setModel(e.target.value)}
              onBlur={() => saveModel()}
              onKeyDown={(e) => { if (e.key === 'Enter') { e.preventDefault(); saveModel(); } }}
              disabled={busy || !settings.provider}
            />
          )}
        </Field>
        {!isLocal && (
          <datalist id="voice-model-suggestions">
            {(option?.models || []).map((m) => <option key={m} value={m} />)}
          </datalist>
        )}
      </div>

      {option && isLocal && (
        <div className="space-y-2 rounded-[10px] border border-line bg-bg px-3 py-2.5 text-[12.5px] text-fg-dim">
          <p>{tr('ui.voiceSettingsCard.localWhisperPrivacyNote')}</p>
          {option.local?.available ? (
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span>
                {localDownloaded
                  ? tr('ui.voiceSettingsCard.localModelReadyOffline', {
                    model: activeLocalModel,
                    backend: option.local.backend,
                  })
                  : tr('ui.voiceSettingsCard.localModelNotDownloaded', {
                    model: activeLocalModel,
                    backend: option.local.backend,
                  })}
              </span>
              {!localDownloaded && option.local?.can_download !== false && (
                <button
                  type="button"
                  onClick={() => void downloadModel()}
                  disabled={busy || downloading}
                  className="h-11 flex-none rounded-lg border border-line px-3 text-[12.5px] text-fg hover:bg-panel-2 disabled:opacity-60 md:h-9"
                >
                  {downloading
                    ? tr('ui.voiceSettingsCard.downloadingModel')
                    : tr('ui.voiceSettingsCard.downloadModel')}
                </button>
              )}
            </div>
          ) : option.local?.whisper_cpp_configured && !option.local?.whisper_cpp_found ? (
            <p className="text-danger-ink">{tr('ui.voiceSettingsCard.localWhisperCppMissing')}</p>
          ) : (
            <p>{tr('ui.voiceSettingsCard.localWhisperNotInstalled')}</p>
          )}
        </div>
      )}

      {option && !isLocal && (
        <div className="rounded-[10px] border border-line bg-bg px-3 py-2.5">
          {option.server_key && !option.user_key ? (
            <p className="text-[12.5px] text-fg-dim">
              {tr('ui.voiceSettingsCard.usingTheEngineSLabel', { label: option.label })}
            </p>
          ) : option.user_key ? (
            <div className="flex items-center justify-between gap-3 text-[12.5px]">
              <span className="text-fg-dim">
                {tr('ui.voiceSettingsCard.yourLabelKey', { label: option.label })}{' '}<span className="font-mono text-fg">{option.key_hint}</span>{' '}{tr('ui.voiceSettingsCard.isSaved')}
              </span>
              <button type="button" onClick={removeKey} disabled={busy} className="text-danger-ink hover:underline disabled:opacity-60">
                {tr('ui.voiceSettingsCard.remove')}
              </button>
            </div>
          ) : (
            <p className="text-[12.5px] text-fg-dim">
              {tr('ui.voiceSettingsCard.noLabelKeyOnThis', { label: option.label })}{' '}
              <a href={option.key_url} target="_blank" rel="noreferrer" className="text-accent-ink hover:underline">{tr('ui.voiceSettingsCard.getAKey')}</a>
            </p>
          )}
          <form
            className="mt-2 flex gap-2"
            onSubmit={(e) => { e.preventDefault(); saveKey(); }}
          >
            <Input
              type="password"
              autoComplete="off"
              aria-label={tr('ui.voiceSettingsCard.labelApiKeyForVoice', { label: option.label })}
              placeholder={tr('ui.voiceSettingsCard.labelApiKey', { label: option.label })}
              value={apiKey}
              onChange={(e) => setApiKey(e.target.value)}
              disabled={busy}
            />
            <button
              type="submit"
              disabled={busy || !apiKey.trim()}
              className="h-11 flex-none rounded-lg border border-line px-3 text-[13px] hover:bg-panel-2 disabled:opacity-60 md:h-10"
            >
              {tr('ui.voiceSettingsCard.saveKey')}
            </button>
          </form>
        </div>
      )}

      <div aria-live="polite" className="min-h-[1rem] text-[12px]">
        {error ? (
          <span role="alert" className="text-danger-ink">{error}</span>
        ) : saved ? (
          <span className="text-fg-dim">{saved}</span>
        ) : !isReady && settings.effective.provider === '' ? (
          <span className="text-fg-dim">
            Voice input is off until Local (Whisper) is installed or a cloud speech-to-text key is added. Spoken replies can use local offline TTS (kokoro-onnx, piper, or espeak-ng) or browser voices without a key.
          </span>
        ) : null}
      </div>
    </div>
  );
}
