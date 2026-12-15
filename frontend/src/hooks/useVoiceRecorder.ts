import { useCallback, useEffect, useRef, useState } from 'react';
import { concatFloat32, encodeWav, resample } from '@/lib/wav';
import { normalizeAudioMimeType } from '@/lib/voice';

export { normalizeAudioMimeType };

export type RecorderState = 'idle' | 'starting' | 'recording';

const COMPRESSED_MIME_TYPES = [
  'audio/webm;codecs=opus',
  'audio/webm',
  'audio/ogg;codecs=opus',
  'audio/mp4',
] as const;

const COMPRESSED_AUDIO_BPS = 24_000;
const STOP_TIMEOUT_MS = 1800;

/** Pick the best browser-supported compressed audio MIME type, or null to fall back to WAV. */
export function pickCompressedMimeType(): string | null {
  if (typeof MediaRecorder === 'undefined' || typeof MediaRecorder.isTypeSupported !== 'function') {
    return null;
  }
  for (const mime of COMPRESSED_MIME_TYPES) {
    try {
      if (MediaRecorder.isTypeSupported(mime)) return mime;
    } catch {
      // Ignore probe errors on quirky browser implementations.
    }
  }
  return null;
}

// Collects raw samples off the audio thread. Loaded from a Blob URL so it
// needs no separate file in the build.
const WORKLET = `
class CollectorProcessor extends AudioWorkletProcessor {
  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (ch) this.port.postMessage(ch.slice(0));
    return true;
  }
}
registerProcessor('cognitrix-collector', CollectorProcessor);
`;

/** Turn a getUserMedia failure into something a person can act on. */
export function micErrorMessage(err: unknown): string {
  const name = (err as { name?: string })?.name;
  if (name === 'NotAllowedError' || name === 'SecurityError') {
    return /Windows/i.test(navigator.userAgent)
      ? 'Microphone access is blocked. Allow it for this app, and check Windows Settings › Privacy › Microphone.'
      : 'Microphone access is blocked. Allow it in your browser or system settings and try again.';
  }
  if (name === 'NotFoundError' || name === 'OverconstrainedError') return 'No microphone was found.';
  if (name === 'NotReadableError') return 'The microphone is in use by another app.';
  if (typeof navigator !== 'undefined' && !navigator.mediaDevices?.getUserMedia) {
    return 'This browser can’t record audio here. Voice input needs HTTPS or localhost.';
  }
  return 'Could not start the microphone.';
}

interface Session {
  stream: MediaStream;
  context: AudioContext;
  source: MediaStreamAudioSourceNode;
  node: AudioNode | null;
  mute: GainNode | null;
  chunks: Float32Array[];
  mediaRecorder: MediaRecorder | null;
  encodedChunks: Blob[];
  encodedMime: string | null;
  startedAt: number;
  timer: number;
  stopping: boolean;
  cleanedUp: boolean;
  finishStop?: () => void;
}

function stopRecorderQuietly(recorder: MediaRecorder | null) {
  if (!recorder) return;
  recorder.ondataavailable = null;
  recorder.onstop = null;
  recorder.onerror = null;
  if (recorder.state !== 'inactive') {
    try { recorder.stop(); } catch { /* already stopped */ }
  }
}

/**
 * Records the microphone into memory and hands back a compressed audio clip
 * (Opus/WebM or MP4 when supported and `preferCompressed` is true) or a 16 kHz
 * mono WAV on stop. `analyser` feeds the live waveform while recording.
 * Recording stops by itself after `maxSeconds`, calling `onLimit`.
 */
export function useVoiceRecorder({
  maxSeconds = 600,
  onLimit,
  onBlock,
  onError,
  preferCompressed = true,
}: {
  maxSeconds?: number;
  onLimit?: () => void;
  /** Every block of raw samples as it arrives (for pause detection). */
  onBlock?: (block: Float32Array, sampleRate: number) => void;
  /** Called if the underlying MediaRecorder errors mid-recording. */
  onError?: (err: unknown) => void;
  /** Use compressed MediaRecorder output when the browser supports it (default true). */
  preferCompressed?: boolean;
} = {}) {
  const [state, setState] = useState<RecorderState>('idle');
  const [elapsed, setElapsed] = useState(0);
  const [analyser, setAnalyser] = useState<AnalyserNode | null>(null);
  const session = useRef<Session | null>(null);
  // Bumped by cancel and unmount so a start still waiting on the permission
  // prompt (or worklet load) knows to drop what it acquired.
  const generation = useRef(0);
  const onLimitRef = useRef(onLimit);
  onLimitRef.current = onLimit;
  const onBlockRef = useRef(onBlock);
  onBlockRef.current = onBlock;
  const onErrorRef = useRef(onError);
  onErrorRef.current = onError;
  const preferCompressedRef = useRef(preferCompressed);
  preferCompressedRef.current = preferCompressed;

  const cleanupSession = useCallback((s: Session, stopRecorder: boolean, clearUi = true) => {
    if (s.cleanedUp) return;
    s.cleanedUp = true;
    window.clearInterval(s.timer);
    if (stopRecorder) {
      stopRecorderQuietly(s.mediaRecorder);
    } else if (s.mediaRecorder) {
      s.mediaRecorder.ondataavailable = null;
      s.mediaRecorder.onstop = null;
      s.mediaRecorder.onerror = null;
    }
    try { s.source.disconnect(); s.node?.disconnect(); s.mute?.disconnect(); } catch { /* already gone */ }
    s.stream.getTracks().forEach((t) => t.stop());
    void s.context.close().catch(() => undefined);
    if (clearUi) setAnalyser(null);
  }, []);

  const teardown = useCallback(() => {
    generation.current += 1;
    const s = session.current;
    session.current = null;
    if (!s) return;
    const abort = s.finishStop;
    s.finishStop = undefined;
    cleanupSession(s, true, true);
    abort?.();
  }, [cleanupSession]);

  useEffect(() => teardown, [teardown]);

  const start = useCallback(async (opts?: { preferCompressed?: boolean }) => {
    if (session.current || state !== 'idle') return;
    setState('starting');
    setElapsed(0);
    const gen = ++generation.current;
    const stale = () => gen !== generation.current;
    let stream: MediaStream | null = null;
    let context: AudioContext | null = null;
    let mediaRecorder: MediaRecorder | null = null;
    try {
      if (!navigator.mediaDevices?.getUserMedia) throw new Error('unsupported');
      stream = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
      if (stale()) {
        stream.getTracks().forEach((t) => t.stop());
        return;
      }
      const Ctx: typeof AudioContext = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
      context = new Ctx();
      if (context.state === 'suspended') await context.resume();
      if (stale()) {
        stream.getTracks().forEach((t) => t.stop());
        void context.close().catch(() => undefined);
        return;
      }
      const source = context.createMediaStreamSource(stream);
      const meter = context.createAnalyser();
      meter.fftSize = 1024;
      source.connect(meter);

      const wantCompressed = opts?.preferCompressed ?? preferCompressedRef.current;
      const candidateMime = wantCompressed ? pickCompressedMimeType() : null;
      const encodedChunks: Blob[] = [];
      let encodedMime: string | null = null;

      if (candidateMime) {
        try {
          let recorder: MediaRecorder;
          try {
            recorder = new MediaRecorder(stream, {
              mimeType: candidateMime,
              audioBitsPerSecond: COMPRESSED_AUDIO_BPS,
            });
          } catch {
            recorder = new MediaRecorder(stream, { mimeType: candidateMime });
          }
          mediaRecorder = recorder;
          recorder.ondataavailable = (e: BlobEvent) => {
            if (e.data && e.data.size > 0) encodedChunks.push(e.data);
          };
          recorder.onerror = (event: Event) => {
            if (stale()) return;
            const err = (event as Event & { error?: unknown }).error ?? new Error('Audio recording failed.');
            const active = session.current;
            if (active && active.mediaRecorder === recorder) {
              if (active.stopping) return;
              teardown();
              setState('idle');
              onErrorRef.current?.(err);
            }
          };
          recorder.start();
          encodedMime = normalizeAudioMimeType(recorder.mimeType || candidateMime, candidateMime);
        } catch {
          stopRecorderQuietly(mediaRecorder);
          mediaRecorder = null;
          encodedMime = null;
          encodedChunks.length = 0;
        }
      }

      const chunks: Float32Array[] = [];
      let node: AudioNode | null = null;
      let mute: GainNode | null = null;
      const collectPcm = !mediaRecorder;

      if (collectPcm || onBlockRef.current) {
        const rate = context.sampleRate;
        const collect = (block: Float32Array) => {
          if (collectPcm) chunks.push(block);
          onBlockRef.current?.(block, rate);
        };

        try {
          const url = URL.createObjectURL(new Blob([WORKLET], { type: 'application/javascript' }));
          try {
            await context.audioWorklet.addModule(url);
          } finally {
            URL.revokeObjectURL(url);
          }
          const worklet = new AudioWorkletNode(context, 'cognitrix-collector');
          worklet.port.onmessage = (e: MessageEvent<Float32Array>) => collect(e.data);
          node = worklet;
        } catch {
          // Older engines without AudioWorklet.
          const processor = context.createScriptProcessor(4096, 1, 1);
          processor.onaudioprocess = (e) => collect(new Float32Array(e.inputBuffer.getChannelData(0)));
          node = processor;
        }
        // Route through a muted gain so the node keeps processing without
        // playing the mic back through the speakers.
        mute = context.createGain();
        mute.gain.value = 0;
        source.connect(node);
        node.connect(mute);
        mute.connect(context.destination);
      }

      if (stale()) {
        stopRecorderQuietly(mediaRecorder);
        stream.getTracks().forEach((t) => t.stop());
        void context.close().catch(() => undefined);
        return;
      }
      const startedAt = performance.now();
      const timer = window.setInterval(() => {
        const secs = (performance.now() - startedAt) / 1000;
        setElapsed(secs);
        if (secs >= maxSeconds) onLimitRef.current?.();
      }, 250);
      const ctx = context;
      session.current = {
        stream,
        context: ctx,
        source,
        node,
        mute,
        chunks,
        mediaRecorder,
        encodedChunks,
        encodedMime,
        startedAt,
        timer,
        stopping: false,
        cleanedUp: false,
      };
      setAnalyser(meter);
      setState('recording');
    } catch (err) {
      stopRecorderQuietly(mediaRecorder);
      stream?.getTracks().forEach((t) => t.stop());
      void context?.close().catch(() => undefined);
      if (stale()) return;
      setState('idle');
      throw err;
    }
  }, [maxSeconds, state, teardown]);

  /** Stop and return the recorded audio (null when nothing was captured). */
  const stop = useCallback(async (): Promise<Blob | null> => {
    const s = session.current;
    if (!s || s.stopping) return null;

    if (s.mediaRecorder) {
      const gen = generation.current;
      s.stopping = true;
      const elapsedSeconds = (performance.now() - s.startedAt) / 1000;
      window.clearInterval(s.timer);

      const recorder = s.mediaRecorder;
      let timedOut = false;
      if (recorder.state !== 'inactive') {
        await new Promise<void>((resolve) => {
          let settled = false;
          let timeoutId: number | undefined;
          const finish = () => {
            if (settled) return;
            settled = true;
            if (timeoutId !== undefined) window.clearTimeout(timeoutId);
            s.finishStop = undefined;
            resolve();
          };
          s.finishStop = finish;
          timeoutId = window.setTimeout(() => {
            timedOut = true;
            finish();
          }, STOP_TIMEOUT_MS);
          const prevOnStop = recorder.onstop;
          recorder.onstop = (ev) => {
            prevOnStop?.call(recorder, ev);
            finish();
          };
          recorder.onerror = () => {
            finish();
          };
          try {
            recorder.stop();
          } catch {
            finish();
          }
        });
      }

      if (session.current === s) {
        session.current = null;
      }
      const stillCurrent = gen === generation.current;
      cleanupSession(s, timedOut, stillCurrent);
      if (!stillCurrent) return null;
      setState('idle');
      if (timedOut) return null;

      const totalSize = s.encodedChunks.reduce((sum, chunk) => sum + chunk.size, 0);
      if (elapsedSeconds < 0.3 || totalSize === 0) return null;

      const baseMime = normalizeAudioMimeType(recorder.mimeType || s.encodedMime, s.encodedMime || 'audio/webm');
      return new Blob(s.encodedChunks, { type: baseMime });
    }

    const rate = s.context.sampleRate;
    const chunks = s.chunks;
    teardown();
    setState('idle');
    const samples = concatFloat32(chunks);
    if (samples.length < rate * 0.3) return null; // under a third of a second
    return encodeWav(resample(samples, rate));
  }, [cleanupSession, teardown]);

  const cancel = useCallback(() => {
    teardown();
    setState('idle');
    setElapsed(0);
  }, [teardown]);

  return { state, elapsed, analyser, start, stop, cancel };
}
