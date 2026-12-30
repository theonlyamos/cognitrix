import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { Input } from '@/lib/components/ui/input';
import { Select } from '@/lib/components/ui/select';
import { Choice } from '@/components/MeetingExtras';
import { getSpeechOptions, onSpeechOptionsChanged, voiceLabel, type SpeechProviderOption } from '@/lib/speech';
import type { MicMode, VoiceEngine } from '@/components/meetings/types';
import { tr } from '@/lib/i18n';

/** The voice services and their voices, and which are ready (keyed or local offline TTS). */
type SpeechProviderMeta = SpeechProviderOption & { needs_key?: boolean };

const isKeylessSpeech = (provider: SpeechProviderOption): boolean =>
  provider.id === 'local' || (provider as SpeechProviderMeta).needs_key === false;

export function hasReadySpeech(providers: SpeechProviderOption[] | null): boolean {
  return Boolean(providers?.some((p) => p.ready));
}

export function useVoiceServices(open = true) {
  const [providers, setProviders] = useState<SpeechProviderOption[] | null>(null);
  useEffect(() => {
    if (!open) return;
    let gone = false;
    const fetchOptions = () => getSpeechOptions()
      .then((o) => { if (!gone) setProviders(o.providers); })
      .catch(() => { if (!gone) setProviders([]); });
    void fetchOptions();
    const stop = onSpeechOptionsChanged(() => void fetchOptions());
    return () => { gone = true; stop(); };
  }, [open]);
  return providers;
}

/** The service a setting picks: the chosen one if it has a key, else the first that does. */
export function pickService(providers: SpeechProviderOption[] | null, wanted: string): SpeechProviderOption | undefined {
  const ready = (providers ?? []).filter((p) => p.ready);
  return ready.find((p) => p.id === wanted) ?? ready[0];
}

export function EngineChoice({ name, value, onChange }: { name: string; value: VoiceEngine; onChange: (v: VoiceEngine) => void }) {
  return (
    <fieldset className="flex flex-col gap-1">
      <legend className="mb-1 text-[12px] text-fg-dim">{tr('ui.meetings.speaking.howItTalks')}</legend>
      <Choice name={name} value={value} onChange={onChange} options={[
        { id: 'speech', label: tr('ui.meetings.speaking.readAloud') },
        { id: 'realtime', label: tr('ui.meetings.speaking.talkLive') },
      ]} />
      <span className="text-[11.5px] leading-snug text-fg-dim">
        {value === 'realtime'
          ? tr('ui.meetings.speaking.aLiveVoiceModelHears')
          : tr('ui.meetings.speaking.itsModelWritesTheAnswer')}
      </span>
    </fieldset>
  );
}

export function MicChoice({ value, onChange }: { value: MicMode; onChange: (v: MicMode) => void }) {
  return (
    <label className="flex flex-col gap-1 text-[12px] text-fg-dim">
      {tr('ui.meetings.speaking.itsMicrophoneInTheCall')}
      <Select value={value} onChange={(e) => onChange(e.target.value as MicMode)} className="h-9">
        <option value="speaking">{tr('ui.meetings.speaking.mutedOnOnlyWhileIt')}</option>
        <option value="join">{tr('ui.meetings.speaking.onFromWhenItJoins')}</option>
        <option value="manual">{tr('ui.meetings.speaking.leaveItToMeNever')}</option>
      </Select>
    </label>
  );
}

export function SwitchRow({ label, hint, checked, onChange }: { label: string; hint: string; checked: boolean; onChange: (v: boolean) => void }) {
  return (
    <label className="flex items-start gap-3">
      <span className="min-w-0 flex-1">
        <span className="block text-[13px] font-medium">{label}</span>
        <span className="block text-[12px] text-fg-dim">{hint}</span>
      </span>
      <input type="checkbox" role="switch" checked={checked} onChange={(e) => onChange(e.target.checked)} className="mt-1 h-4 w-4 flex-none accent-[var(--accent)]" />
    </label>
  );
}

const OTHER_VOICE = '__other__';

/** A voice from one service; '' is the service's own first voice. Fish
 *  Audio voices are ids: its listed ones by name, or any id typed in. */
export function VoicePicker({ label, service, value, onChange }: {
  label: string; service?: SpeechProviderOption; value: string; onChange: (v: string) => void;
}) {
  const listed = !!service?.voices.includes(value);
  const [typing, setTyping] = useState(false);
  const custom = !!service?.custom_voices && (typing || (!!value && !listed));
  return (
    <div className="flex flex-col gap-1 text-[12px] text-fg-dim">
      <label className="flex flex-col gap-1">
        {label}
        <Select value={custom ? OTHER_VOICE : listed ? value : ''} disabled={!service} className="h-9"
          onChange={(e) => {
            const next = e.target.value;
            setTyping(next === OTHER_VOICE);
            if (next !== OTHER_VOICE) onChange(next);
          }}>
          <option value="">{service ? tr('ui.meetings.speaking.labelDefault', { label: service.label }) : tr('ui.meetings.speaking.noVoiceReadyYet')}</option>
          {service?.voices.map((v) => <option key={v} value={v}>{voiceLabel(service, v)}</option>)}
          {service?.custom_voices && <option value={OTHER_VOICE}>{tr('ui.meetings.speaking.anotherVoiceId')}</option>}
        </Select>
      </label>
      {custom && (
        <Input value={listed ? '' : value} onChange={(e) => onChange(e.target.value.trim())} maxLength={64}
          placeholder={tr('ui.meetings.speaking.voiceIdFromFishAudio')} aria-label={tr('ui.meetings.speaking.voiceId')}
          className="h-9 font-mono" />
      )}
    </div>
  );
}

export function ServicePicker({ label, providers, value, onChange }: {
  label: string; providers: SpeechProviderOption[] | null; value: string; onChange: (v: string) => void;
}) {
  return (
    <label className="flex flex-col gap-1 text-[12px] text-fg-dim">
      {label}
      <Select value={value} onChange={(e) => onChange(e.target.value)} className="h-9">
        <option value="">{tr('ui.meetings.speaking.automaticFirstReady')}</option>
        {(providers ?? []).map((p) => (
          <option key={p.id} value={p.id} disabled={!p.ready}>
            {p.ready
              ? p.label
              : isKeylessSpeech(p)
                ? tr('ui.meetings.speaking.labelNotInstalled', { label: p.label })
                : tr('ui.meetings.speaking.labelNoKey', { label: p.label })}
          </option>
        ))}
      </Select>
    </label>
  );
}

export function NoVoiceKey({ providers }: { providers: SpeechProviderOption[] | null }) {
  if (!providers || providers.some((p) => p.ready)) return null;
  return (
    <p className="text-[12px] text-warn-ink">
      {tr('ui.meetings.speaking.speakingOutLoudNeedsA')}{' '}
      <Link to="/settings/voice" className="text-accent-ink hover:underline">{tr('ui.meetings.speaking.configureVoiceUnderSettingsVoice')}</Link>
    </p>
  );
}

const OTHER_MODEL = '__other';

export function ModelInput({ value, onChange, placeholder, models }: {
  value: string; onChange: (v: string) => void; placeholder: string; models?: { id: string; label: string }[];
}) {
  const known = !value || !!models?.some((m) => m.id === value);
  const [typing, setTyping] = useState(!known);
  useEffect(() => { if (!known) setTyping(true); }, [known]);
  if (!models?.length) {
    return (
      <label className="flex flex-col gap-1 text-[12px] text-fg-dim">
        {tr('ui.meetings.speaking.liveVoiceModel')}
        <Input value={value} onChange={(e) => onChange(e.target.value)} maxLength={80} placeholder={placeholder} className="h-9" />
      </label>
    );
  }
  return (
    <div className="flex flex-col gap-1.5">
      <label className="flex flex-col gap-1 text-[12px] text-fg-dim">
        {tr('ui.meetings.speaking.liveVoiceModel')}
        <Select value={typing ? OTHER_MODEL : value} className="h-9"
          onChange={(e) => {
            const v = e.target.value;
            if (v === OTHER_MODEL) { setTyping(true); return; }
            setTyping(false);
            onChange(v);
          }}>
          <option value="">{placeholder}</option>
          {models.map((m) => <option key={m.id} value={m.id}>{m.label}</option>)}
          <option value={OTHER_MODEL}>{tr('ui.meetings.speaking.anotherModel')}</option>
        </Select>
      </label>
      {typing && (
        <Input value={value} onChange={(e) => onChange(e.target.value)} maxLength={80} autoFocus
          aria-label={tr('ui.meetings.speaking.liveVoiceModel')} placeholder={placeholder} className="h-9" />
      )}
    </div>
  );
}
