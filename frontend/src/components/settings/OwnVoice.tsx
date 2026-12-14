import { useEffect, useRef, useState } from 'react';
import { Mic, Square, Upload } from 'lucide-react';
import { api, errorMessage } from '@/lib/api';
import {
  getSpeechOptions, notifySpeechOptionsChanged, onSpeechOptionsChanged, setSpeechPrefs, useSpeechPrefs, voiceLabel,
  type SpeechProviderOption,
} from '@/lib/speech';
import { formatDuration } from '@/lib/voice';
import { micErrorMessage, useVoiceRecorder } from '@/hooks/useVoiceRecorder';
import { Waveform } from '@/components/VoiceInput';
import { Group, SettingRow, buttonClass, primaryButtonClass, quietButtonClass } from './ui';
import { tr } from '@/lib/i18n';

const MIN_SECONDS = 10;
const MAX_RECORD_SECONDS = 120;
const MAX_UPLOAD_SECONDS = 300;
const READY_POLL_MS = 4000;
const READY_WAIT_MS = 5 * 60_000;
const UNFINISHED = new Set(['created', 'training', '']);
const SCRIPT = 'Hi, this is my voice. I am recording it so my agents can read their answers aloud the way I sound. '
  + 'I like clear plans, short meetings and good coffee. Today I will go over the launch, the budget and who owns '
  + 'each next step, then I will send a short summary to everyone after the call.';

interface Made {
  id: string;
  title: string;
  state: string;
}

/** How long an audio file plays, read by the browser; undefined when it can't tell. */
async function fileSeconds(file: Blob): Promise<number | undefined> {
  const Ctx: typeof AudioContext | undefined = typeof window !== 'undefined'
    ? window.AudioContext || (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext
    : undefined;
  if (!Ctx || typeof file.arrayBuffer !== 'function') return undefined;
  const context = new Ctx();
  try {
    const decoded = await context.decodeAudioData(await file.arrayBuffer());
    return decoded.duration;
  } catch {
    return undefined;
  } finally {
    void context.close().catch(() => undefined);
  }
}

/** Settings › Voice: make a Fish Audio voice from a recording of your own
 *  voice, then have replies and meeting answers read in it. */
export function OwnVoiceSettings() {
  const prefs = useSpeechPrefs();
  const [fish, setFish] = useState<SpeechProviderOption | null | undefined>(undefined);
  const [title, setTitle] = useState('My voice');
  const [consent, setConsent] = useState(false);
  const [clip, setClip] = useState<{ audio: Blob; name: string; seconds?: number } | null>(null);
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const [note, setNote] = useState('');
  const [confirming, setConfirming] = useState('');
  /** A voice just made here, still training at Fish: picked once it is ready
   *  (unless another voice is picked first). */
  const [waiting, setWaiting] = useState<{ id: string; since: number } | null>(null);
  /** The voice whose meeting change failed: its button offers to try again. */
  const [meetingFailed, setMeetingFailed] = useState('');
  const fileRef = useRef<HTMLInputElement>(null);
  /** Bumped by every new recording or file: a slower, older one never wins. */
  const picks = useRef(0);
  const mounted = useRef(Date.now());
  const recorder = useVoiceRecorder({
    maxSeconds: MAX_RECORD_SECONDS,
    onLimit: () => void stopRecording(),
    preferCompressed: false,
  });

  const load = () => getSpeechOptions()
    .then((o) => setFish(o.providers.find((p) => p.id === 'fish') ?? null))
    .catch(() => setFish(null));
  useEffect(() => {
    void load();
    return onSpeechOptionsChanged(() => void load());  // e.g. the Fish key was just saved above
  }, []);

  const startRecording = async () => {
    picks.current += 1;
    setError('');
    setClip(null);
    try {
      await recorder.start();
    } catch (err) {
      setError(micErrorMessage(err));
    }
  };

  async function stopRecording() {
    if (recorder.state === 'starting') {
      recorder.cancel();  // still waiting for the microphone: never start after Stop
      return;
    }
    const seconds = recorder.elapsed;
    const pick = picks.current;
    const audio = await recorder.stop();
    if (audio && pick === picks.current) setClip({ audio, name: 'Recording', seconds });
  }

  const pickFile = async (file: File | undefined) => {
    const pick = ++picks.current;
    setError('');
    setClip(null);  // a rejected file never leaves the last one ready to send
    if (!file) return;
    if (file.size > 25 * 1024 * 1024) {
      setError(tr('ui.settings.ownVoice.thatFileIsTooLarge'));
      return;
    }
    const seconds = await fileSeconds(file);
    if (pick !== picks.current) return;  // another file or a recording came after this one
    if (seconds !== undefined && seconds > MAX_UPLOAD_SECONDS) {
      setError(tr('ui.settings.ownVoice.thatRecordingIsLongerThan', { minutes: MAX_UPLOAD_SECONDS / 60 }));
      return;
    }
    setClip({ audio: file, name: file.name, seconds });
  };

  const pickVoice = async (voice: string) => {
    setSpeechPrefs({ provider: 'fish', voice });
    notifySpeechOptionsChanged();
    try {
      const meetings = (await api.get<{ voice_engine?: string }>('/meetings/settings')).data;
      await api.put('/meetings/settings', { speech_provider: 'fish', speech_voice: voice });
      setMeetingFailed('');
      setNote(meetings?.voice_engine === 'realtime'
        ? tr('ui.settings.ownVoice.meetingsTalkLiveSoSwitch')
        : tr('ui.settings.ownVoice.repliesAndMeetingAnswersWill'));
    } catch {
      setMeetingFailed(voice);
      setNote(tr('ui.settings.ownVoice.repliesOnThisDeviceWill'));
    }
  };

  /** The person picked a voice: it wins over one still training. */
  const choose = (voice: string) => {
    setWaiting(null);
    void pickVoice(voice);
  };

  // A voice can take a moment at Fish: the one in use stays until it is ready.
  // Voices still training when the page opened are checked too.
  const unfinished = (fish?.own_voices ?? []).filter((v) => UNFINISHED.has(fish?.voice_states?.[v] ?? 'trained'));
  const watchKey = [waiting?.id ?? '', ...unfinished].join(',');
  useEffect(() => {
    const ids = watchKey.split(',').filter(Boolean);
    if (!ids.length) return;
    let gone = false;
    const timer = window.setInterval(async () => {
      if (waiting && Date.now() - waiting.since > READY_WAIT_MS) {
        setWaiting(null);
        setNote(tr('ui.settings.ownVoice.stillGettingReadyCheckBack'));
        return;
      }
      if (!waiting && Date.now() - mounted.current > READY_WAIT_MS) {
        window.clearInterval(timer);
        return;
      }
      let changed = false;
      for (const id of new Set(ids)) {
        try {
          const state = (await api.get<Made>(`/audio/fish/voices/${id}`)).data.state;
          if (gone || UNFINISHED.has(state ?? '')) continue;
          changed = true;
          if (waiting?.id === id) {
            setWaiting(null);
            if (state === 'trained') await pickVoice(id);
            else setError(tr('ui.settings.ownVoice.fishAudioCouldNotMake'));
          }
        } catch {
          /* try again on the next tick */
        }
      }
      if (changed && !gone) await load();
    }, READY_POLL_MS);
    return () => { gone = true; window.clearInterval(timer); };
  }, [watchKey, waiting]);

  const make = async () => {
    if (!clip || !consent) return;
    setBusy('make');
    setError('');
    setNote('');
    try {
      const type = clip.audio.type || 'audio/wav';
      const params: Record<string, unknown> = { title: title.trim() || 'My voice', consent: true };
      if (clip.seconds !== undefined) params.seconds = Math.round(clip.seconds * 10) / 10;
      const made = (await api.post<Made>('/audio/fish/voices', clip.audio, {
        params,
        headers: { 'Content-Type': type },
        timeout: 240_000,
      })).data;
      setClip(null);
      await load();
      notifySpeechOptionsChanged();
      if (made.state === 'trained') await pickVoice(made.id);
      else setWaiting({ id: made.id, since: Date.now() });
    } catch (err) {
      setError(errorMessage(err, tr('ui.settings.ownVoice.couldNotMakeTheVoice')));
    } finally {
      setBusy('');
    }
  };

  const remove = async (voice: string, localOnly = false) => {
    setBusy(voice);
    setError('');
    try {
      // Also stops meetings asking for it. ``local_only``: a voice on another Fish account leaves the list only.
      await api.delete(`/audio/fish/voices/${voice}`, localOnly ? { params: { local_only: true } } : undefined);
      if (prefs.provider === 'fish' && prefs.voice === voice) setSpeechPrefs({ voice: '' });
      if (waiting?.id === voice) setWaiting(null);
      setConfirming('');
      await load();
      notifySpeechOptionsChanged();
    } catch (err) {
      setError(errorMessage(err, tr('ui.settings.ownVoice.couldNotDeleteTheVoice')));
    } finally {
      setBusy('');
    }
  };

  if (fish === undefined) return null;
  if (!fish?.ready) {
    return (
      <Group>
        <SettingRow label={tr('ui.settings.ownVoice.yourOwnVoice')}
          detail={tr('ui.settings.ownVoice.agentsCanReadRepliesAnd')} />
      </Group>
    );
  }

  const own = fish.own_voices ?? [];
  const recording = recorder.state !== 'idle';
  const short = clip?.seconds !== undefined && clip.seconds < MIN_SECONDS;
  return (
    <>
      <Group>
        {own.map((voice) => {
          const inUse = prefs.provider === 'fish' && prefs.voice === voice;
          const state = fish.voice_states?.[voice] ?? 'trained';
          const ready = state === 'trained';
          const elsewhere = state === 'elsewhere';
          const detail = elsewhere ? tr('ui.settings.ownVoice.notOnTheFishAccount')
            : state === 'failed' ? tr('ui.settings.ownVoice.fishAudioCouldNotMake')
              : !ready ? tr('ui.settings.ownVoice.gettingReady')
                : inUse && meetingFailed === voice ? tr('ui.settings.ownVoice.repliesOnThisDeviceWill')
                  : inUse ? tr('ui.settings.ownVoice.readingRepliesOnThisDevice') : tr('ui.settings.ownVoice.yourFishAudioVoice');
          return (
            <SettingRow key={voice} label={voiceLabel(fish, voice)} detail={detail}>
              {ready && (!inUse || meetingFailed === voice) && (
                <button type="button" className={buttonClass} onClick={() => choose(voice)}>
                  {inUse ? tr('ui.settings.ownVoice.tryMeetingsAgain') : tr('ui.settings.ownVoice.useThisVoice')}
                </button>
              )}
              {confirming === voice ? (
                <>
                  <button type="button" className={buttonClass} disabled={busy === voice} onClick={() => void remove(voice, elsewhere)}>
                    {busy === voice ? tr('ui.settings.ownVoice.deleting')
                      : elsewhere ? tr('ui.settings.ownVoice.removeFromList') : tr('ui.settings.ownVoice.deleteForGood')}
                  </button>
                  <button type="button" className={quietButtonClass} onClick={() => setConfirming('')}>{tr('ui.settings.ownVoice.keep')}</button>
                </>
              ) : (
                <button type="button" className={quietButtonClass} onClick={() => setConfirming(voice)}>{tr('ui.settings.ownVoice.delete')}</button>
              )}
            </SettingRow>
          );
        })}
        <div className="flex flex-col gap-3 px-3.5 py-3">
          <div>
            <div className="text-[13.5px] font-medium">{own.length ? tr('ui.settings.ownVoice.makeAnotherVoice') : tr('ui.settings.ownVoice.makeYourOwnVoice')}</div>
            <p className="mt-0.5 text-[12px] leading-snug text-fg-dim">
              {tr('ui.settings.ownVoice.recordYourselfReadingFor30')}
            </p>
          </div>
          <blockquote className="rounded-lg border border-line bg-panel-2 px-3 py-2 text-[12.5px] leading-relaxed text-fg-dim">{SCRIPT}</blockquote>
          <div className="flex flex-wrap items-center gap-2">
            {recording ? (
              <>
                <button type="button" className={buttonClass} onClick={() => void stopRecording()}>
                  <Square className="mr-1.5 h-3.5 w-3.5" aria-hidden />{tr('ui.settings.ownVoice.stop')}
                </button>
                <Waveform analyser={recorder.analyser} className="h-7 w-28" />
                <span className="font-mono text-[12px] tabular-nums text-fg-dim">{formatDuration(recorder.elapsed)} / {formatDuration(MAX_RECORD_SECONDS)}</span>
              </>
            ) : (
              <>
                <button type="button" className={buttonClass} onClick={() => void startRecording()} disabled={!!busy}>
                  <Mic className="mr-1.5 h-3.5 w-3.5" aria-hidden />{clip ? tr('ui.settings.ownVoice.recordAgain') : tr('ui.settings.ownVoice.record')}
                </button>
                <button type="button" className={buttonClass} onClick={() => fileRef.current?.click()} disabled={!!busy}>
                  <Upload className="mr-1.5 h-3.5 w-3.5" aria-hidden />{tr('ui.settings.ownVoice.uploadARecording')}
                </button>
                <input ref={fileRef} type="file" hidden accept="audio/wav,audio/mpeg,audio/mp4,audio/x-m4a,audio/ogg,audio/opus,audio/flac,audio/webm,.wav,.mp3,.m4a,.opus,.flac"
                  aria-label={tr('ui.settings.ownVoice.recordingOfYourVoice')} onChange={(e) => { void pickFile(e.target.files?.[0]); e.target.value = ''; }} />
              </>
            )}
            {clip && !recording && (
              <span className="text-[12px] text-fg-dim">
                {clip.seconds !== undefined ? tr('ui.settings.ownVoice.recordedDuration', { duration: formatDuration(clip.seconds) }) : clip.name}
              </span>
            )}
          </div>
          {short && <p className="text-[12px] text-warn-ink">{tr('ui.settings.ownVoice.thatIsShortReadFor', { MIN_SECONDS })}</p>}
          <label className="flex max-w-[320px] flex-col gap-1 text-[12px] text-fg-dim">
            {tr('ui.settings.ownVoice.name')}
            <input value={title} onChange={(e) => setTitle(e.target.value)} maxLength={60}
              className="h-9 rounded-lg border border-line bg-panel-2 px-2 text-[12.5px] text-fg outline-none focus:border-accent md:h-8" />
          </label>
          <label className="flex items-start gap-2 text-[12.5px]">
            <input type="checkbox" checked={consent} onChange={(e) => setConsent(e.target.checked)} className="mt-0.5 accent-[var(--accent)]" />
            <span>{tr('ui.settings.ownVoice.thisIsMyOwnVoice')}</span>
          </label>
          <div>
            <button type="button" className={primaryButtonClass} disabled={!clip || !consent || short || !!busy || recording} onClick={() => void make()}>
              {busy === 'make' ? tr('ui.settings.ownVoice.makingTheVoice') : tr('ui.settings.ownVoice.makeVoice')}
            </button>
          </div>
        </div>
      </Group>
      {note && <p className="mt-2 text-[12px] text-fg-dim">{note}</p>}
      {error && <p role="alert" className="mt-2 text-[12.5px] text-danger-ink">{error}</p>}
    </>
  );
}
