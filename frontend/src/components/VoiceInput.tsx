import { useCallback, useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { errorMessage } from '@/lib/api';
import { formatDuration, getVoiceSettings, onVoiceSettingsChanged, transcribeAudio, type VoiceSettings } from '@/lib/voice';
import { micErrorMessage, recordingErrorMessage, useVoiceRecorder } from '@/hooks/useVoiceRecorder';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

export type VoiceStatus = 'idle' | 'starting' | 'recording' | 'transcribing';

const prefersCompressed = (s: VoiceSettings | null): boolean =>
  Boolean(s?.effective?.provider && s.effective.provider !== 'google' && s.effective.provider !== 'local');

/**
 * Click the mic, speak, click stop: the recording is transcribed by the
 * engine and handed to `onText`. Never sends the message by itself.
 */
export function useVoiceInput({
  onText,
  onBlock,
  keys = true,
}: {
  onText: (text: string) => void;
  /** Raw microphone samples while recording (quick ask's pause detection). */
  onBlock?: (block: Float32Array, sampleRate: number) => void;
  /** Enter stops and Escape cancels while recording. Off when the page handles keys itself. */
  keys?: boolean;
}) {
  const [settings, setSettings] = useState<VoiceSettings | null>(null);
  const settingsRef = useRef<VoiceSettings | null>(null);
  const refreshPromiseRef = useRef<Promise<VoiceSettings | null> | null>(null);
  const refreshSeqRef = useRef(0);
  const mountedRef = useRef(true);
  // Bumped by every start(), cancel() and unmount: a start() still waiting on
  // settings drops out once its token is stale, before opening the mic.
  const startTokenRef = useRef(0);
  const [pendingStart, setPendingStart] = useState(false);
  const [transcribing, setTranscribing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [needsSetup, setNeedsSetup] = useState(false);
  const abortRef = useRef<AbortController | null>(null);
  const onTextRef = useRef(onText);
  onTextRef.current = onText;
  const stopRef = useRef<() => void>(() => undefined);

  const recorder = useVoiceRecorder({
    maxSeconds: settings?.max_seconds ?? 600,
    onLimit: () => stopRef.current(),
    onBlock,
    onError: (err) => { if (mountedRef.current) setError(recordingErrorMessage(err)); },
    preferCompressed: prefersCompressed(settings),
  });

  const refreshSettings = useCallback((): Promise<VoiceSettings | null> => {
    const seq = ++refreshSeqRef.current;
    const req = getVoiceSettings()
      .then((s) => {
        if (mountedRef.current && seq === refreshSeqRef.current) {
          const valid = s && typeof s === 'object' && 'effective' in s ? s : null;
          if (valid) {
            settingsRef.current = valid;
            setSettings(valid);
            if (valid.effective?.ready) setNeedsSetup(false);
          }
        }
        return settingsRef.current;
      })
      .catch(() => settingsRef.current)
      .finally(() => {
        if (refreshPromiseRef.current === req) refreshPromiseRef.current = null;
      });
    refreshPromiseRef.current = req;
    return req;
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    void refreshSettings();
    const stopListening = onVoiceSettingsChanged(() => { void refreshSettings(); });
    return () => {
      mountedRef.current = false;
      startTokenRef.current += 1;
      stopListening();
      abortRef.current?.abort();
    };
  }, [refreshSettings]);

  const start = useCallback(async () => {
    const token = ++startTokenRef.current;
    // False once cancelled, unmounted or superseded by a newer start().
    const live = () => mountedRef.current && token === startTokenRef.current;
    setError(null);
    setNeedsSetup(false);
    setPendingStart(true);
    try {
      // Wait for any in-flight refresh, and check again if not ready yet.
      let current = refreshPromiseRef.current ? await refreshPromiseRef.current : settingsRef.current;
      if (!live()) return;
      if (!current?.effective?.ready) {
        current = await refreshSettings();
        if (!live()) return;
      }
      if (current && !current.effective?.ready) {
        setNeedsSetup(true);
        return;
      }
      try {
        await recorder.start({ preferCompressed: prefersCompressed(current) });
      } catch (err) {
        if (live()) setError(micErrorMessage(err));
      }
    } finally {
      if (live()) setPendingStart(false);
    }
  }, [recorder, refreshSettings]);

  const stop = useCallback(async () => {
    const audio = await recorder.stop();
    if (!audio) return;
    setTranscribing(true);
    const controller = new AbortController();
    abortRef.current = controller;
    try {
      const text = await transcribeAudio(audio, controller.signal);
      if (text.trim()) onTextRef.current(text);
      else setError(tr('ui.voiceInput.noSpeechWasPickedUp'));
    } catch (err) {
      if (!controller.signal.aborted) setError(errorMessage(err, tr('ui.voiceInput.couldNotTranscribeTheRecording')));
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
      setTranscribing(false);
    }
  }, [recorder]);
  stopRef.current = () => void stop();

  const cancel = useCallback(() => {
    startTokenRef.current += 1;
    setPendingStart(false);
    abortRef.current?.abort();
    abortRef.current = null;
    setTranscribing(false);
    recorder.cancel();
  }, [recorder]);

  // 'starting' covers the settings wait too, so callers don't start twice.
  const status: VoiceStatus = transcribing
    ? 'transcribing'
    : pendingStart && recorder.state === 'idle' ? 'starting' : recorder.state;

  // Enter stops, Escape cancels while the bar is showing.
  useEffect(() => {
    if (!keys || (status !== 'recording' && status !== 'transcribing')) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') { e.preventDefault(); cancel(); }
      else if (e.key === 'Enter' && status === 'recording') { e.preventDefault(); void stop(); }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [keys, status, cancel, stop]);

  return {
    status,
    active: status === 'recording' || status === 'transcribing',
    elapsed: recorder.elapsed,
    maxSeconds: settings?.max_seconds ?? 600,
    analyser: recorder.analyser,
    error,
    needsSetup,
    dismiss: () => { setError(null); setNeedsSetup(false); },
    refreshSettings,
    start,
    stop,
    cancel,
  };
}

export type VoiceInput = ReturnType<typeof useVoiceInput>;

/** Scrolling level bars drawn from the live microphone signal. */
export function Waveform({ analyser, className }: { analyser: AnalyserNode | null; className?: string }) {
  const canvasRef = useRef<HTMLCanvasElement>(null);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas || !analyser) return;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;
    const data = new Uint8Array(analyser.fftSize);
    const levels: number[] = [];
    const BAR = 3;
    const GAP = 2;
    let frame = 0;
    let raf = 0;

    const draw = () => {
      raf = requestAnimationFrame(draw);
      const dpr = window.devicePixelRatio || 1;
      const width = canvas.clientWidth;
      const height = canvas.clientHeight;
      if (canvas.width !== Math.round(width * dpr) || canvas.height !== Math.round(height * dpr)) {
        canvas.width = Math.round(width * dpr);
        canvas.height = Math.round(height * dpr);
      }
      // A new bar every other frame (~30 per second).
      if (frame++ % 2 === 0) {
        analyser.getByteTimeDomainData(data);
        let sum = 0;
        for (let i = 0; i < data.length; i++) {
          const v = (data[i] - 128) / 128;
          sum += v * v;
        }
        const rms = Math.sqrt(sum / data.length);
        levels.push(Math.min(1, Math.pow(rms * 4, 0.7)));
        const max = Math.ceil(width / (BAR + GAP)) + 1;
        if (levels.length > max) levels.splice(0, levels.length - max);
      }
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, width, height);
      ctx.fillStyle = getComputedStyle(canvas).color;
      const mid = height / 2;
      for (let i = 0; i < levels.length; i++) {
        const x = width - (levels.length - i) * (BAR + GAP);
        const h = Math.max(2, levels[i] * (height - 4));
        ctx.fillRect(x, mid - h / 2, BAR, h);
      }
    };
    draw();
    return () => cancelAnimationFrame(raf);
  }, [analyser]);

  return <canvas ref={canvasRef} aria-hidden="true" className={cn('h-8 w-full text-accent', className)} />;
}

const MicIcon = () => (
  <svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <rect x="9" y="2" width="6" height="12" rx="3" />
    <path d="M5 10a7 7 0 0 0 14 0M12 17v5M8 22h8" />
  </svg>
);

export function MicButton({ voice, disabled, className }: { voice: VoiceInput; disabled?: boolean; className?: string }) {
  return (
    <button
      type="button"
      onClick={() => void voice.start()}
      disabled={disabled || voice.status === 'starting'}
      aria-label={tr('ui.voiceInput.voiceInput')}
      title={tr('ui.voiceInput.voiceInput')}
      className={cn(
        'grid h-11 w-11 place-items-center rounded text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg disabled:cursor-not-allowed disabled:opacity-60 md:h-8 md:w-8',
        voice.status === 'starting' && 'animate-pulse text-accent-ink',
        className,
      )}
    >
      <MicIcon />
    </button>
  );
}

/** Replaces the text box while recording or transcribing. */
export function VoiceBar({ voice }: { voice: VoiceInput }) {
  const transcribing = voice.status === 'transcribing';
  const nearLimit = voice.maxSeconds - voice.elapsed <= 30;
  return (
    <div className="flex min-h-11 items-center gap-2 px-1.5 py-1" role="group" aria-label={tr('ui.voiceInput.voiceRecording')}>
      <button
        type="button"
        onClick={voice.cancel}
        aria-label={transcribing ? tr('ui.voiceInput.cancelTranscription') : tr('ui.voiceInput.cancelRecording')}
        title={tr('ui.voiceInput.cancelEsc')}
        className="grid h-11 w-11 flex-none place-items-center rounded text-fg-dim transition-colors hover:bg-panel-2 hover:text-danger-ink md:h-8 md:w-8"
      >
        <svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round"><path d="M6 6l12 12M18 6L6 18" /></svg>
      </button>
      <div className="min-w-0 flex-1">
        {transcribing ? (
          <div className="flex h-8 items-center gap-2 font-mono text-[11.5px] text-fg-dim">
            <svg className="h-3.5 w-3.5 animate-spin text-accent-ink" viewBox="0 0 24 24" aria-hidden><circle cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="3" fill="none" className="opacity-25" /><path d="M4 12a8 8 0 0 1 8-8" stroke="currentColor" strokeWidth="3" fill="none" strokeLinecap="round" /></svg>
            {tr('ui.voiceInput.transcribing_1e75')}
          </div>
        ) : (
          <Waveform analyser={voice.analyser} />
        )}
      </div>
      <span
        className={cn('flex-none font-mono text-[11.5px] tabular-nums', nearLimit && !transcribing ? 'text-danger-ink' : 'text-fg-dim')}
        aria-hidden="true"
      >
        {transcribing ? '' : formatDuration(voice.elapsed)}
      </span>
      <span className="sr-only" role="status" aria-live="polite">
        {transcribing ? tr('ui.voiceInput.transcribing') : tr('ui.voiceInput.recordingPressEnterOrThe')}
      </span>
      <button
        type="button"
        onClick={() => void voice.stop()}
        disabled={transcribing}
        aria-label={tr('ui.voiceInput.stopRecording')}
        title={tr('ui.voiceInput.stopEnter')}
        className="grid h-11 w-11 flex-none place-items-center rounded bg-danger text-bg transition hover:brightness-105 disabled:opacity-50 md:h-8 md:w-8"
      >
        <svg aria-hidden="true" width="12" height="12" viewBox="0 0 24 24" fill="currentColor"><rect x="5" y="5" width="14" height="14" rx="2" /></svg>
      </button>
    </div>
  );
}

/** Errors and the "set it up first" hint, shown under the composer. */
export function VoiceNotice({ voice }: { voice: VoiceInput }) {
  if (voice.needsSetup) {
    return (
      <div role="alert" className="mt-1.5 font-mono text-[10.5px] text-fg-dim">
        {tr('ui.voiceInput.voiceInputNeedsASpeech')}{' '}
        <Link to="/settings/voice" className="text-accent-ink hover:underline">{tr('ui.voiceInput.setItUpInSettings')}</Link>
        <button type="button" onClick={voice.dismiss} className="ml-2 hover:text-fg" aria-label={tr('ui.voiceInput.dismiss')}>✕</button>
      </div>
    );
  }
  if (!voice.error) return null;
  return (
    <div role="alert" className="mt-1.5 font-mono text-[10.5px] text-danger-ink">
      {voice.error}
      <button type="button" onClick={voice.dismiss} className="ml-2 text-fg-dim hover:text-fg" aria-label={tr('ui.voiceInput.dismiss')}>✕</button>
    </div>
  );
}
