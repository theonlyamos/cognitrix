import { useEffect, useState, type FormEvent } from 'react';
import { api, errorMessage } from '@/lib/api';
import { Button } from '@/lib/components/ui/button';
import { Input } from '@/lib/components/ui/input';
import { Select } from '@/lib/components/ui/select';
import { Textarea } from '@/lib/components/ui/textarea';
import { Choice, type MeetingSettings } from '@/components/MeetingExtras';
import { Modal } from '@/components/meetings/Overlay';
import {
  EngineChoice, MicChoice, NoVoiceKey, SwitchRow, VoicePicker, pickService, useVoiceServices,
} from '@/components/meetings/Speaking';
import { tr } from '@/lib/i18n';
import { liveServices } from '@/lib/speech';
import { PLATFORM, type CallSpeaking, type Meeting, type ReplyMode, type ShareLevel, type VoiceEngine } from '@/components/meetings/types';

/** How it answers and, for answers out loud, how it speaks: the same
 *  fields when sending an agent and while it is in the call. */
export function AnswerFields({ name, reply, onReply, engine, onEngine, speaking, onSpeaking, defaults, speechReady, live }: {
  name: string;
  reply: ReplyMode;
  onReply: (v: ReplyMode) => void;
  engine: VoiceEngine;
  onEngine: (v: VoiceEngine) => void;
  speaking: CallSpeaking;
  onSpeaking: (v: CallSpeaking) => void;
  defaults: MeetingSettings | null;
  speechReady: boolean;
  /** In the call already: voices can be picked too. */
  live?: boolean;
}) {
  const services = useVoiceServices(live ?? false);
  const effectiveSpeechReady = speechReady || Boolean(services?.some((p) => p.ready));
  const realtimeReady = liveServices(services)?.some((p) => p.ready) ?? true;
  const set = <K extends keyof CallSpeaking>(key: K, value: CallSpeaking[K]) => onSpeaking({ ...speaking, [key]: value });
  return (
    <>
      <fieldset className="flex flex-col gap-1">
        <legend className="mb-1 text-[12px] text-fg-dim">{tr('ui.meetings.whenSomeoneSaysItsName')}</legend>
        <Choice name={`${name}-reply`} value={reply} onChange={onReply} disabled={effectiveSpeechReady ? [] : ['voice']} options={[
          { id: 'chat', label: tr('ui.meetings.joinCallDialog.answerInChat') },
          { id: 'voice', label: effectiveSpeechReady ? tr('ui.meetings.answerOutLoud') : `${tr('ui.meetings.answerOutLoud')} (needs local TTS or a voice key)` },
          { id: 'off', label: tr('ui.meetings.joinCallDialog.justTakeNotes') },
        ]} />
      </fieldset>
      {reply === 'voice' && (
        <div className="flex flex-col gap-3 rounded-[10px] border border-line px-3 py-3">
          <EngineChoice name={`${name}-engine`} value={engine} onChange={onEngine} />
          {live && engine === 'realtime' && !realtimeReady && effectiveSpeechReady && (
            <p className="text-[11.5px] text-fg-dim">
              Talk live needs an OpenAI or Gemini key. Switch to Read aloud to use your local offline voice.
            </p>
          )}
          <MicChoice value={speaking.mic ?? defaults?.mic ?? 'speaking'} onChange={(v) => set('mic', v)} />
          {live && (
            <div className="grid gap-3 sm:grid-cols-2">
              <VoicePicker label={engine === 'realtime' ? tr('ui.meetings.callSettings.liveVoice') : tr('ui.meetings.callSettings.voice')}
                service={engine === 'realtime' ? pickService(liveServices(services), defaults?.realtime_provider ?? '') : pickService(services, defaults?.speech_provider ?? '')}
                value={(engine === 'realtime' ? speaking.realtime_voice ?? defaults?.realtime_voice : speaking.speech_voice ?? defaults?.speech_voice) ?? ''}
                onChange={(v) => set(engine === 'realtime' ? 'realtime_voice' : 'speech_voice', v)} />
            </div>
          )}
          <SwitchRow label={tr('ui.meetings.callSettings.stopWhenSomeoneTalksOver')} hint={tr('ui.meetings.callSettings.itGoesQuietAsSoon')}
            checked={speaking.stop_on_talk ?? defaults?.stop_on_talk ?? true} onChange={(v) => set('stop_on_talk', v)} />
          <SwitchRow label={tr('ui.meetings.callSettings.answerFollowUpsWithoutIts')} hint={tr('ui.meetings.callSettings.for20SecondsAfterIt')}
            checked={speaking.follow_ups ?? defaults?.follow_ups ?? false} onChange={(v) => set('follow_ups', v)} />
          {live && <NoVoiceKey providers={services} />}
        </div>
      )}
    </>
  );
}

/** A call's own settings, open while the agent is joining or in the call. */
export function CallSettingsDialog({ open, meeting, onClose, onSaved }: {
  open: boolean;
  meeting: Meeting;
  onClose: () => void;
  onSaved: () => void;
}) {
  const services = useVoiceServices(open);
  const speechReady = services === null || services.some((p) => p.ready);
  const [defaults, setDefaults] = useState<MeetingSettings | null>(null);
  const [reply, setReply] = useState<ReplyMode>('chat');
  const [engine, setEngine] = useState<VoiceEngine>('speech');
  const [speaking, setSpeaking] = useState<CallSpeaking>({});
  const [context, setContext] = useState('');
  const [watch, setWatch] = useState('');
  const [share, setShare] = useState<ShareLevel>('call');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (!open) return;
    setError('');
    setReply(meeting.reply_mode ?? 'chat');
    setSpeaking({ ...(meeting.call_settings ?? {}) });
    setContext(meeting.context ?? '');
    setWatch((meeting.watch_words ?? []).join(', '));
    setShare(meeting.share ?? 'call');
    api.get<MeetingSettings>('/meetings/settings').then((r) => {
      setDefaults(r.data);
      setEngine((meeting.voice_engine || r.data.voice_engine || 'speech') as VoiceEngine);
    }).catch(() => setEngine((meeting.voice_engine || 'speech') as VoiceEngine));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, meeting.id]);

  const save = async (event?: FormEvent) => {
    event?.preventDefault();
    setBusy(true);
    setError('');
    try {
      await api.put(`/meetings/${meeting.id}/settings`, {
        reply_mode: reply, voice_engine: engine, share, context, watch_words: watch, speaking,
      });
      onSaved();
      onClose();
    } catch (e) {
      setError(errorMessage(e, tr('ui.meetings.callSettings.couldNotChangeTheCall')));
    } finally {
      setBusy(false);
    }
  };

  const where = PLATFORM[meeting.platform ?? ''] ?? 'the call';
  return (
    <Modal open={open} title={tr('ui.meetings.callSettings.callSettings')} onClose={onClose} footer={(
      <>
        <p className="hidden min-w-0 flex-1 basis-[220px] text-[11.5px] leading-snug text-fg-dim sm:block">{tr('ui.meetings.callSettings.changesApplyFromTheNext')}</p>
        <Button type="button" size="sm" variant="ghost" className="ml-auto" onClick={onClose}>{tr('ui.meetings.callSettings.cancel')}</Button>
        <Button type="button" size="sm" disabled={busy} onClick={() => void save()}>{busy ? tr('ui.meetings.callSettings.saving') : tr('ui.meetings.callSettings.save')}</Button>
      </>
    )}>
      <form onSubmit={(e) => void save(e)} className="flex flex-col gap-3.5 pt-1">
        <div className="grid gap-3 sm:grid-cols-2">
          <label className="flex flex-col gap-1 text-[12px] text-fg-dim">
            {tr('ui.meetings.callSettings.meeting')}
            <Input value={`${where}${meeting.url ? ` · ${meeting.url}` : ''}`} readOnly disabled className="h-9" />
          </label>
          <label className="flex flex-col gap-1 text-[12px] text-fg-dim">
            {tr('ui.meetings.callSettings.nameInTheCall')}
            <Input value={meeting.bot_name ?? ''} readOnly disabled className="h-9" />
          </label>
        </div>
        <AnswerFields name={`call-${meeting.id}`} reply={reply} onReply={setReply} engine={engine} onEngine={setEngine}
          speaking={speaking} onSpeaking={setSpeaking} defaults={defaults} speechReady={speechReady} live />
        <label className="flex flex-col gap-1 text-[12px] text-fg-dim">
          {tr('ui.meetings.callSettings.backgroundForTheAgent')}
          <Textarea value={context} onChange={(e) => setContext(e.target.value)} rows={3} maxLength={6000}
            placeholder={tr('ui.meetings.callSettings.theAgendaWhoIsIn')} />
        </label>
        <div className="grid gap-3 sm:grid-cols-2">
          <label className="flex flex-col gap-1 text-[12px] text-fg-dim">
            {tr('ui.meetings.callSettings.alertMeIfTheseCome')}
            <Input value={watch} onChange={(e) => setWatch(e.target.value)} maxLength={2000} placeholder={tr('ui.meetings.callSettings.budgetMyName')} className="h-9" />
          </label>
          <label className="flex flex-col gap-1 text-[12px] text-fg-dim">
            {tr('ui.meetings.callSettings.answersMayUse')}
            <Select value={share} onChange={(e) => setShare(e.target.value as ShareLevel)} className="h-9">
              <option value="call">{tr('ui.meetings.callSettings.onlyTheCallAndIts')}</option>
              <option value="work">{tr('ui.meetings.callSettings.alsoYourMemoryKnowledgeAnd')}</option>
            </Select>
          </label>
        </div>
        {error && <p role="alert" className="text-[12.5px] text-danger-ink">{error}</p>}
        <button type="submit" hidden />
      </form>
    </Modal>
  );
}
