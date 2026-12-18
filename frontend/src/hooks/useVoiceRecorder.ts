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

/** Reported via `onError` when MediaRecorder never finishes stopping and nothing was captured. */
export class RecordingTimeoutError extends Error {
  constructor() {
    super('The recording did not finish saving in time.');
    this.name = 'RecordingTimeoutError';
  }
}

/** Message for a failure after recording began (`micErrorMessage` covers start-up). */
export function recordingErrorMessage(err: unknown): string {
  const name = (err as { name?: string })?.name;
  if (name === 'RecordingTimeoutError') return 'The recording did not finish saving. Try again.';
  if (name === 'NotAllowedError' || name === 'SecurityError' || name === 'NotReadableError' || name === 'NotFoundError') {
    return micErrorMessage(err);
  }
  return 'The recording stopped unexpectedly and could not be saved. Try again.';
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

function detachRecorder(recorder: MediaRecorder | null) {
  if (!recorder) return;
  recorder.ondataavailable = null;
  recorder.onstop = null;
  recorder.onerror = null;
}

function stopRecorderQuietly(recorder: MediaRecorder | null) {
  if (!recorder) return;
  detachRecorder(recorder);
  if (recorder.state !== 'inactive') {
    try { recorder.stop(); } catch { /* already stopped */ }
  }
}

/** Null the sample handlers and disconnect each node on its own, so one failure can't skip the rest. */
function releaseNodes(...nodes: Array<AudioNode | null | undefined>) {
  for (const n of nodes) {
    if (!n) continue;
    const worklet = n as Partial<AudioWorkletNode>;
    if (worklet.port) {
      worklet.port.onmessage = null;
      try { worklet.port.close(); } catch { /* ignore */ }
    }
    if ('onaudioprocess' in n) (n as ScriptProcessorNode).onaudioprocess = null;
    try { n.disconnect(); } catch { /* already gone */ }
  }
}

/**
 * Records the microphone into memory and hands back a compressed audio clip
 * (Opus/WebM or MP4 when supported and `preferCompressed` is true) or a 16 kHz
 * mono WAV on stop. `analyser` feeds the live waveform while recording.
 * Recording stops by itself after `maxSeconds`, calling `onLimit`.
 * `start()` throws when the mic can't be opened; failures after that
 * (MediaRecorder errors, a stop that never finishes) go to `onError`.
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
  /** Called when recording fails after it started (mid-recording or while stopping). */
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
  // True while a start() is in flight, so a second call can't open a second mic.
  const starting = useRef(false);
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
    if (stopRecorder) stopRecorderQuietly(s.mediaRecorder);
    else detachRecorder(s.mediaRecorder);
    releaseNodes(s.source, s.node, s.mute);
    s.stream.getTracks().forEach((t) => t.stop());
    void s.context.close().catch(() => undefined);
    if (clearUi) setAnalyser(null);
  }, []);

  const teardown = useCallback(() => {
    generation.current += 1;
    starting.current = false;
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
    if (session.current || starting.current) return;
    starting.current = true;
    const gen = ++generation.current;
    const stale = () => gen !== generation.current;
    setState('starting');
    setElapsed(0);
    let stream: MediaStream | null = null;
    let context: AudioContext | null = null;
    let source: MediaStreamAudioSourceNode | null = null;
    let node: AudioNode | null = null;
    let mute: GainNode | null = null;
    let mediaRecorder: MediaRecorder | null = null;
    let timer: number | undefined;
    // Drop everything acquired so far (cancelled, unmounted, or failed).
    const release = () => {
      window.clearInterval(timer);
      stopRecorderQuietly(mediaRecorder);
      releaseNodes(source, node, mute);
      stream?.getTracks().forEach((t) => t.stop());
      void context?.close().catch(() => undefined);
    };
    try {
      if (!navigator.mediaDevices?.getUserMedia) throw new Error('unsupported');
      stream = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
      if (stale()) return release();
      const Ctx: typeof AudioContext = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
      context = new Ctx();
      if (context.state === 'suspended') await context.resume();
      if (stale()) return release();
      source = context.createMediaStreamSource(stream);
      const meter = context.createAnalyser();
      meter.fftSize = 1024;
      source.connect(meter);

      // Build the MediaRecorder now but start it only once the session is
      // fully wired and tracked, so nothing records into a half-built session.
      const wantCompressed = opts?.preferCompressed ?? preferCompressedRef.current;
      const candidateMime = wantCompressed ? pickCompressedMimeType() : null;
      if (candidateMime) {
        try {
          mediaRecorder = new MediaRecorder(stream, { mimeType: candidateMime, audioBitsPerSecond: COMPRESSED_AUDIO_BPS });
        } catch {
          try {
            mediaRecorder = new MediaRecorder(stream, { mimeType: candidateMime });
          } catch {
            mediaRecorder = null; // fall back to WAV
          }
        }
      }

      const chunks: Float32Array[] = [];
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
          if (stale()) return release();
          const worklet = new AudioWorkletNode(context, 'cognitrix-collector');
          worklet.port.onmessage = (e: MessageEvent<Float32Array>) => collect(e.data);
          node = worklet;
        } catch {
          if (stale()) return release();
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

      if (stale()) return release();
      const startedAt = performance.now();
      const s: Session = {
        stream,
        context,
        source,
        node,
        mute,
        chunks,
        mediaRecorder,
        encodedChunks: [],
        encodedMime: null,
        startedAt,
        timer: 0,
        stopping: false,
        cleanedUp: false,
      };
      session.current = s;

      const recorder = mediaRecorder;
      if (recorder && candidateMime) {
        recorder.ondataavailable = (e: BlobEvent) => {
          if (e.data && e.data.size > 0) s.encodedChunks.push(e.data);
        };
        recorder.onerror = (event: Event) => {
          if (session.current !== s || s.stopping) return;
          const err = (event as Event & { error?: unknown }).error ?? new Error('Audio recording failed.');
          teardown();
          setState('idle');
          onErrorRef.current?.(err);
        };
        recorder.start();
        // Safari can report '' here: keep the type we asked for.
        s.encodedMime = normalizeAudioMimeType(recorder.mimeType || candidateMime, candidateMime);
      }

      timer = window.setInterval(() => {
        const secs = (performance.now() - startedAt) / 1000;
        setElapsed(secs);
        if (secs >= maxSeconds) onLimitRef.current?.();
      }, 250);
      s.timer = timer;
      starting.current = false;
      setAnalyser(meter);
      setState('recording');
    } catch (err) {
      if (session.current && session.current.stream === stream) session.current = null;
      release();
      if (stale()) return;
      starting.current = false;
      setState('idle');
      throw err;
    }
  }, [maxSeconds, teardown]);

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
      let stopError: unknown = null;
      if (recorder.state !== 'inactive') {
        await new Promise<void>((resolve) => {
          let settled = false;
          const timeoutId = window.setTimeout(() => {
            timedOut = true;
            finish();
          }, STOP_TIMEOUT_MS);
          const finish = () => {
            if (settled) return;
            settled = true;
            window.clearTimeout(timeoutId);
            s.finishStop = undefined;
            resolve();
          };
          s.finishStop = finish;
          const prevOnStop = recorder.onstop;
          recorder.onstop = (ev) => {
            prevOnStop?.call(recorder, ev);
            finish();
          };
          recorder.onerror = (event: Event) => {
            stopError = (event as Event & { error?: unknown }).error ?? new Error('Audio recording failed.');
            finish();
          };
          try {
            recorder.stop();
          } catch (err) {
            stopError = err;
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

      const totalSize = s.encodedChunks.reduce((sum, chunk) => sum + chunk.size, 0);
      if (stopError || (timedOut && totalSize === 0)) {
        // Don't drop the recording silently: tell the caller why it's gone.
        onErrorRef.current?.(stopError ?? new RecordingTimeoutError());
        return null;
      }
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
