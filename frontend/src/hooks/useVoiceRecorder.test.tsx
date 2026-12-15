import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { RecordingTimeoutError, normalizeAudioMimeType, pickCompressedMimeType, recordingErrorMessage, useVoiceRecorder } from './useVoiceRecorder';

interface MockAudioEnv {
  stopTracks: Array<ReturnType<typeof vi.fn>>;
  stopTrack: ReturnType<typeof vi.fn>;
  createScriptProcessor: ReturnType<typeof vi.fn>;
  emitPcm: (samples: Float32Array) => void;
  closeContext: ReturnType<typeof vi.fn>;
}

function setupAudioMocks(addModule?: () => Promise<void>): MockAudioEnv {
  const stopTracks: Array<ReturnType<typeof vi.fn>> = [];
  const firstStop = vi.fn();
  const getUserMedia = vi.fn(async () => {
    const trackStop = stopTracks.length === 0 ? firstStop : vi.fn();
    stopTracks.push(trackStop);
    return { getTracks: () => [{ stop: trackStop }] } as unknown as MediaStream;
  });
  Object.defineProperty(navigator, 'mediaDevices', {
    configurable: true,
    value: { getUserMedia },
  });

  let processorHandler: ((e: { inputBuffer: { getChannelData: (c: number) => Float32Array } }) => void) | null = null;
  const createScriptProcessor = vi.fn(() => {
    const proc = {
      connect: vi.fn(),
      disconnect: vi.fn(),
      set onaudioprocess(fn: typeof processorHandler) {
        processorHandler = fn;
      },
      get onaudioprocess() {
        return processorHandler;
      },
    };
    return proc;
  });
  const closeContext = vi.fn(async () => undefined);

  class FakeAudioContext {
    sampleRate = 16000;
    state = 'running';
    destination = {};
    // Force fallback to ScriptProcessorNode in jsdom where AudioWorklet isn't implemented.
    audioWorklet = {
      addModule: vi.fn(addModule ?? (async () => {
        throw new Error('no worklet in jsdom');
      })),
    };
    resume = vi.fn(async () => undefined);
    close = closeContext;
    createMediaStreamSource = vi.fn(() => ({ connect: vi.fn(), disconnect: vi.fn() }));
    createAnalyser = vi.fn(() => ({ fftSize: 0 }));
    createGain = vi.fn(() => ({ gain: { value: 1 }, connect: vi.fn(), disconnect: vi.fn() }));
    createScriptProcessor = createScriptProcessor;
  }

  vi.stubGlobal('AudioContext', FakeAudioContext);
  return {
    stopTracks,
    stopTrack: firstStop,
    createScriptProcessor,
    closeContext,
    emitPcm(samples: Float32Array) {
      processorHandler?.({ inputBuffer: { getChannelData: () => samples } });
    },
  };
}

interface MockRecorderRecord {
  options: MediaRecorderOptions | undefined;
  instance: FakeMediaRecorder;
}

class FakeMediaRecorder {
  static supported = new Set<string>(['audio/webm;codecs=opus']);
  static throwOnBitrate = false;
  static throwAlways = false;
  static deferStop = false;
  static reportedMime: string | null = null;
  static instances: MockRecorderRecord[] = [];
  static chunkPayload = new Uint8Array([1, 2, 3, 4]);

  state: RecordingState = 'inactive';
  mimeType: string;
  ondataavailable: ((e: BlobEvent) => void) | null = null;
  onstop: ((e: Event) => void) | null = null;
  onerror: ((e: Event) => void) | null = null;
  deferredOnStop: (() => void) | null = null;

  start = vi.fn(() => {
    this.state = 'recording';
  });
  stop = vi.fn(() => {
    if (this.state === 'inactive') return;
    this.state = 'inactive';
    const emit = () => {
      if (FakeMediaRecorder.chunkPayload.byteLength > 0) {
        this.ondataavailable?.({
          data: new Blob([FakeMediaRecorder.chunkPayload], { type: this.mimeType }),
        } as BlobEvent);
      }
      this.onstop?.(new Event('stop'));
    };
    if (FakeMediaRecorder.deferStop) {
      this.deferredOnStop = emit;
    } else {
      emit();
    }
  });

  static isTypeSupported(mime: string): boolean {
    return FakeMediaRecorder.supported.has(mime);
  }

  constructor(_stream: MediaStream, options?: MediaRecorderOptions) {
    if (FakeMediaRecorder.throwAlways) {
      throw new Error('MediaRecorder unavailable');
    }
    if (FakeMediaRecorder.throwOnBitrate && options?.audioBitsPerSecond !== undefined) {
      throw new Error('audioBitsPerSecond unsupported');
    }
    this.mimeType = FakeMediaRecorder.reportedMime ?? options?.mimeType ?? 'audio/webm;codecs=opus';
    FakeMediaRecorder.instances.push({ options, instance: this });
  }
}

describe('pickCompressedMimeType', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('picks MIME types in preference order and returns null when unsupported', () => {
    FakeMediaRecorder.supported = new Set(['audio/mp4', 'audio/ogg;codecs=opus', 'audio/webm', 'audio/webm;codecs=opus']);
    vi.stubGlobal('MediaRecorder', FakeMediaRecorder);
    expect(pickCompressedMimeType()).toBe('audio/webm;codecs=opus');

    FakeMediaRecorder.supported = new Set(['audio/mp4', 'audio/webm']);
    expect(pickCompressedMimeType()).toBe('audio/webm');

    FakeMediaRecorder.supported = new Set(['audio/mp4', 'audio/ogg;codecs=opus']);
    expect(pickCompressedMimeType()).toBe('audio/ogg;codecs=opus');

    FakeMediaRecorder.supported = new Set(['audio/mp4']);
    expect(pickCompressedMimeType()).toBe('audio/mp4');

    FakeMediaRecorder.supported = new Set();
    expect(pickCompressedMimeType()).toBeNull();

    vi.stubGlobal('MediaRecorder', undefined);
    expect(pickCompressedMimeType()).toBeNull();
  });
});

describe('normalizeAudioMimeType', () => {
  it('rewrites video/* container types to audio/* and falls back safely', () => {
    expect(normalizeAudioMimeType('video/webm;codecs=opus')).toBe('audio/webm');
    expect(normalizeAudioMimeType('video/mp4')).toBe('audio/mp4');
    expect(normalizeAudioMimeType('audio/ogg;codecs=opus')).toBe('audio/ogg');
    expect(normalizeAudioMimeType('application/octet-stream', 'audio/ogg;codecs=opus')).toBe('audio/ogg');
    expect(normalizeAudioMimeType('', '')).toBe('audio/webm');
  });
});

describe('useVoiceRecorder', () => {
  beforeEach(() => {
    FakeMediaRecorder.supported = new Set(['audio/webm;codecs=opus']);
    FakeMediaRecorder.throwOnBitrate = false;
    FakeMediaRecorder.throwAlways = false;
    FakeMediaRecorder.deferStop = false;
    FakeMediaRecorder.reportedMime = null;
    FakeMediaRecorder.instances = [];
    FakeMediaRecorder.chunkPayload = new Uint8Array([1, 2, 3, 4]);
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('releases the mic when the component goes away during the permission prompt', async () => {
    const stopTrack = vi.fn();
    let grant: (s: MediaStream) => void = () => undefined;
    Object.defineProperty(navigator, 'mediaDevices', {
      configurable: true,
      value: { getUserMedia: vi.fn(() => new Promise<MediaStream>((r) => { grant = r; })) },
    });
    const AudioCtx = vi.fn();
    vi.stubGlobal('AudioContext', AudioCtx);

    const { result, unmount } = renderHook(() => useVoiceRecorder());
    let started: Promise<void> = Promise.resolve();
    act(() => { started = result.current.start(); });
    unmount();
    await act(async () => {
      grant({ getTracks: () => [{ stop: stopTrack }] } as unknown as MediaStream);
      await started;
    });

    expect(stopTrack).toHaveBeenCalled();
    expect(AudioCtx).not.toHaveBeenCalled();
  });

  it('cancel during the permission prompt leaves nothing recording', async () => {
    const stopTrack = vi.fn();
    let grant: (s: MediaStream) => void = () => undefined;
    Object.defineProperty(navigator, 'mediaDevices', {
      configurable: true,
      value: { getUserMedia: vi.fn(() => new Promise<MediaStream>((r) => { grant = r; })) },
    });
    const { result } = renderHook(() => useVoiceRecorder());
    let started: Promise<void> = Promise.resolve();
    act(() => { started = result.current.start(); });
    expect(result.current.state).toBe('starting');
    act(() => result.current.cancel());
    await act(async () => {
      grant({ getTracks: () => [{ stop: stopTrack }] } as unknown as MediaStream);
      await started;
    });
    expect(stopTrack).toHaveBeenCalled();
    expect(result.current.state).toBe('idle');
  });

  it('records compressed audio/webm via MediaRecorder with 24 kbps and skips PCM collector without onBlock', async () => {
    const env = setupAudioMocks();
    vi.stubGlobal('MediaRecorder', FakeMediaRecorder);

    let now = 1000;
    vi.spyOn(performance, 'now').mockImplementation(() => now);

    const { result } = renderHook(() => useVoiceRecorder());
    await act(async () => {
      await result.current.start();
    });

    expect(result.current.state).toBe('recording');
    expect(result.current.analyser).not.toBeNull();
    expect(FakeMediaRecorder.instances).toHaveLength(1);
    expect(FakeMediaRecorder.instances[0].options).toEqual({
      mimeType: 'audio/webm;codecs=opus',
      audioBitsPerSecond: 24_000,
    });
    expect(env.createScriptProcessor).not.toHaveBeenCalled();

    now = 2500;
    let blob: Blob | null = null;
    await act(async () => {
      blob = await result.current.stop();
    });

    expect(blob).not.toBeNull();
    expect(blob!.type).toBe('audio/webm');
    expect(blob!.size).toBe(4);
    expect(result.current.state).toBe('idle');
    expect(env.stopTrack).toHaveBeenCalled();
  });

  it('normalises a non-audio MediaRecorder mimeType (video/webm -> audio/webm)', async () => {
    setupAudioMocks();
    FakeMediaRecorder.reportedMime = 'video/webm;codecs=opus';
    vi.stubGlobal('MediaRecorder', FakeMediaRecorder);

    let now = 1000;
    vi.spyOn(performance, 'now').mockImplementation(() => now);

    const { result } = renderHook(() => useVoiceRecorder());
    await act(async () => {
      await result.current.start();
    });

    now = 2000;
    let blob: Blob | null = null;
    await act(async () => {
      blob = await result.current.stop();
    });

    expect(blob).not.toBeNull();
    expect(blob!.type).toBe('audio/webm');
  });

  it('retries MediaRecorder without audioBitsPerSecond if bitrate option throws', async () => {
    setupAudioMocks();
    FakeMediaRecorder.throwOnBitrate = true;
    vi.stubGlobal('MediaRecorder', FakeMediaRecorder);

    let now = 1000;
    vi.spyOn(performance, 'now').mockImplementation(() => now);

    const { result } = renderHook(() => useVoiceRecorder());
    await act(async () => {
      await result.current.start();
    });

    expect(FakeMediaRecorder.instances).toHaveLength(1);
    expect(FakeMediaRecorder.instances[0].options).toEqual({ mimeType: 'audio/webm;codecs=opus' });

    now = 2000;
    let blob: Blob | null = null;
    await act(async () => {
      blob = await result.current.stop();
    });
    expect((blob as Blob | null)?.type).toBe('audio/webm');
  });

  it('forwards raw samples to onBlock while recording compressed audio', async () => {
    const env = setupAudioMocks();
    vi.stubGlobal('MediaRecorder', FakeMediaRecorder);

    let now = 1000;
    vi.spyOn(performance, 'now').mockImplementation(() => now);

    const onBlock = vi.fn();
    const { result } = renderHook(() => useVoiceRecorder({ onBlock }));
    await act(async () => {
      await result.current.start();
    });

    expect(env.createScriptProcessor).toHaveBeenCalled();
    env.emitPcm(new Float32Array([0.1, -0.1]));
    expect(onBlock).toHaveBeenCalledWith(expect.any(Float32Array), 16000);

    now = 2000;
    let blob: Blob | null = null;
    await act(async () => {
      blob = await result.current.stop();
    });
    expect((blob as Blob | null)?.type).toBe('audio/webm');
  });

  it('returns null for compressed recordings shorter than 0.3s', async () => {
    setupAudioMocks();
    vi.stubGlobal('MediaRecorder', FakeMediaRecorder);

    let now = 1000;
    vi.spyOn(performance, 'now').mockImplementation(() => now);

    const { result } = renderHook(() => useVoiceRecorder());
    await act(async () => {
      await result.current.start();
    });

    now = 1200;
    let blob: Blob | null = null;
    await act(async () => {
      blob = await result.current.stop();
    });

    expect(blob).toBeNull();
    expect(result.current.state).toBe('idle');
  });

  it('returns null when compressed recording has zero bytes', async () => {
    setupAudioMocks();
    FakeMediaRecorder.chunkPayload = new Uint8Array(0);
    vi.stubGlobal('MediaRecorder', FakeMediaRecorder);

    let now = 1000;
    vi.spyOn(performance, 'now').mockImplementation(() => now);

    const { result } = renderHook(() => useVoiceRecorder());
    await act(async () => {
      await result.current.start();
    });

    now = 2000;
    let blob: Blob | null = null;
    await act(async () => {
      blob = await result.current.stop();
    });

    expect(blob).toBeNull();
  });

  it('stops MediaRecorder cleanly on cancel without leaking tracks', async () => {
    const env = setupAudioMocks();
    vi.stubGlobal('MediaRecorder', FakeMediaRecorder);

    const { result } = renderHook(() => useVoiceRecorder());
    await act(async () => {
      await result.current.start();
    });

    const rec = FakeMediaRecorder.instances[0].instance;
    act(() => {
      result.current.cancel();
    });

    expect(rec.stop).toHaveBeenCalled();
    expect(env.stopTrack).toHaveBeenCalled();
    expect(result.current.state).toBe('idle');
  });

  it('handles stop -> cancel -> start without late onstop wiping the new session or leaking the mic', async () => {
    const env = setupAudioMocks();
    FakeMediaRecorder.deferStop = true;
    vi.stubGlobal('MediaRecorder', FakeMediaRecorder);

    let now = 1000;
    vi.spyOn(performance, 'now').mockImplementation(() => now);

    const { result } = renderHook(() => useVoiceRecorder());
    await act(async () => {
      await result.current.start();
    });
    const firstRec = FakeMediaRecorder.instances[0].instance;
    now = 2000;

    // Begin stop; onstop has not fired yet.
    let stopPromise: Promise<Blob | null> = Promise.resolve(null);
    act(() => {
      stopPromise = result.current.stop();
    });

    // Cancel while stop is awaiting onstop: must abort stop and release track 1 immediately.
    act(() => {
      result.current.cancel();
    });
    expect(env.stopTracks[0]).toHaveBeenCalled();

    // Start a brand-new recording session.
    FakeMediaRecorder.deferStop = false;
    await act(async () => {
      await result.current.start();
    });
    expect(result.current.state).toBe('recording');
    expect(result.current.analyser).not.toBeNull();

    // Now the stale recorder's onstop fires late.
    let firstBlob: Blob | null = null;
    await act(async () => {
      firstRec.deferredOnStop?.();
      firstBlob = await stopPromise;
    });

    expect(firstBlob).toBeNull();
    // New session must remain untouched and its mic must still be live.
    expect(result.current.state).toBe('recording');
    expect(result.current.analyser).not.toBeNull();
    expect(env.stopTracks[1]).not.toHaveBeenCalled();
  });

  it('times out and cleans up the mic if MediaRecorder.onstop never fires', async () => {
    const env = setupAudioMocks();
    FakeMediaRecorder.deferStop = true;
    vi.stubGlobal('MediaRecorder', FakeMediaRecorder);
    vi.useFakeTimers();
    const onError = vi.fn();

    const { result } = renderHook(() => useVoiceRecorder({ onError }));
    await act(async () => {
      await result.current.start();
    });

    let stopPromise: Promise<Blob | null> = Promise.resolve(null);
    act(() => {
      stopPromise = result.current.stop();
    });

    let blob: Blob | null = new Blob(['sentinel']);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
      blob = await stopPromise;
    });

    expect(blob).toBeNull();
    expect(result.current.state).toBe('idle');
    expect(result.current.analyser).toBeNull();
    expect(env.stopTracks[0]).toHaveBeenCalled();
    // The lost recording is reported, not dropped silently.
    expect(onError).toHaveBeenCalledWith(expect.any(RecordingTimeoutError));
  });

  it('attaches MediaRecorder.onerror in start() and surfaces mid-recording errors', async () => {
    const env = setupAudioMocks();
    vi.stubGlobal('MediaRecorder', FakeMediaRecorder);
    const onError = vi.fn();

    const { result } = renderHook(() => useVoiceRecorder({ onError }));
    await act(async () => {
      await result.current.start();
    });

    const rec = FakeMediaRecorder.instances[0].instance;
    expect(rec.onerror).toBeTypeOf('function');

    const boom = Object.assign(new Error('device lost'), { name: 'NotReadableError' });
    act(() => {
      rec.onerror?.(Object.assign(new Event('error'), { error: boom }));
    });

    expect(onError).toHaveBeenCalledWith(boom);
    expect(result.current.state).toBe('idle');
    expect(result.current.analyser).toBeNull();
    expect(env.stopTracks[0]).toHaveBeenCalled();
  });

  it('falls back to audio/wav when preferCompressed is false', async () => {
    const env = setupAudioMocks();
    vi.stubGlobal('MediaRecorder', FakeMediaRecorder);

    const { result } = renderHook(() => useVoiceRecorder({ preferCompressed: false }));
    await act(async () => {
      await result.current.start();
    });

    expect(FakeMediaRecorder.instances).toHaveLength(0);
    env.emitPcm(new Float32Array(8000).fill(0.2));

    let blob: Blob | null = null;
    await act(async () => {
      blob = await result.current.stop();
    });

    expect(blob).not.toBeNull();
    expect(blob!.type).toBe('audio/wav');
    expect(blob!.size).toBeGreaterThan(44);
  });

  it('uses updated preferCompressed prop when settings arrive after mount', async () => {
    const env = setupAudioMocks();
    vi.stubGlobal('MediaRecorder', FakeMediaRecorder);

    const { result, rerender } = renderHook(
      ({ preferCompressed }: { preferCompressed: boolean }) => useVoiceRecorder({ preferCompressed }),
      { initialProps: { preferCompressed: true } },
    );

    rerender({ preferCompressed: false });

    await act(async () => {
      await result.current.start();
    });

    expect(FakeMediaRecorder.instances).toHaveLength(0);
    env.emitPcm(new Float32Array(8000).fill(0.1));

    let blob: Blob | null = null;
    await act(async () => {
      blob = await result.current.stop();
    });
    expect((blob as Blob | null)?.type).toBe('audio/wav');
  });

  it('falls back to audio/wav when MediaRecorder is unavailable or throws on construction', async () => {
    const env = setupAudioMocks();
    vi.stubGlobal('MediaRecorder', undefined);

    const { result } = renderHook(() => useVoiceRecorder());
    await act(async () => {
      await result.current.start();
    });

    env.emitPcm(new Float32Array(8000).fill(0.25));

    let blob: Blob | null = null;
    await act(async () => {
      blob = await result.current.stop();
    });

    expect(blob).not.toBeNull();
    expect(blob!.type).toBe('audio/wav');

    FakeMediaRecorder.throwAlways = true;
    vi.stubGlobal('MediaRecorder', FakeMediaRecorder);
    await act(async () => {
      await result.current.start();
    });
    env.emitPcm(new Float32Array(8000).fill(0.25));

    let secondBlob: Blob | null = null;
    await act(async () => {
      secondBlob = await result.current.stop();
    });
    expect((secondBlob as Blob | null)?.type).toBe('audio/wav');
  });

  describe('AudioWorklet path', () => {
    let urls: { create: ReturnType<typeof vi.fn>; revoke: ReturnType<typeof vi.fn> };
    let workletNodes: Array<{ port: { onmessage: ((e: MessageEvent) => void) | null; close: ReturnType<typeof vi.fn> }; connect: ReturnType<typeof vi.fn>; disconnect: ReturnType<typeof vi.fn> }>;
    const origCreate = URL.createObjectURL;
    const origRevoke = URL.revokeObjectURL;

    beforeEach(() => {
      urls = { create: vi.fn(() => 'blob:worklet'), revoke: vi.fn() };
      URL.createObjectURL = urls.create as unknown as typeof URL.createObjectURL;
      URL.revokeObjectURL = urls.revoke as unknown as typeof URL.revokeObjectURL;
      workletNodes = [];
      vi.stubGlobal('AudioWorkletNode', vi.fn(function FakeWorkletNode() {
        const n = { port: { onmessage: null, close: vi.fn() }, connect: vi.fn(), disconnect: vi.fn() };
        workletNodes.push(n);
        return n;
      }));
    });
    afterEach(() => {
      URL.createObjectURL = origCreate;
      URL.revokeObjectURL = origRevoke;
    });

    it('collects samples through an AudioWorkletNode and fully detaches it on cancel', async () => {
      const env = setupAudioMocks(async () => undefined);
      vi.stubGlobal('MediaRecorder', FakeMediaRecorder);
      const onBlock = vi.fn();
      const { result } = renderHook(() => useVoiceRecorder({ onBlock }));
      await act(async () => { await result.current.start(); });

      expect(result.current.state).toBe('recording');
      expect(env.createScriptProcessor).not.toHaveBeenCalled();
      expect(workletNodes).toHaveLength(1);
      expect(urls.revoke).toHaveBeenCalledWith('blob:worklet');
      workletNodes[0].port.onmessage?.({ data: new Float32Array([0.5]) } as MessageEvent);
      expect(onBlock).toHaveBeenCalledWith(expect.any(Float32Array), 16000);

      act(() => result.current.cancel());
      expect(workletNodes[0].port.onmessage).toBeNull();
      expect(workletNodes[0].port.close).toHaveBeenCalled();
      expect(workletNodes[0].disconnect).toHaveBeenCalled();
      expect(env.stopTrack).toHaveBeenCalled();
      expect(env.closeContext).toHaveBeenCalled();
    });

    it('does not start MediaRecorder until the worklet module has loaded', async () => {
      let loaded: () => void = () => undefined;
      setupAudioMocks(() => new Promise<void>((r) => { loaded = r; }));
      vi.stubGlobal('MediaRecorder', FakeMediaRecorder);
      const { result } = renderHook(() => useVoiceRecorder({ onBlock: vi.fn() }));
      let started: Promise<void> = Promise.resolve();
      act(() => { started = result.current.start(); });
      await act(async () => { await Promise.resolve(); await Promise.resolve(); });

      expect(FakeMediaRecorder.instances).toHaveLength(1);
      const rec = FakeMediaRecorder.instances[0].instance;
      expect(rec.start).not.toHaveBeenCalled();

      await act(async () => { loaded(); await started; });
      expect(rec.start).toHaveBeenCalledTimes(1);
      expect(result.current.state).toBe('recording');
    });

    for (const how of ['cancel', 'unmount'] as const) {
      it(`${how} during addModule() releases the mic and never starts MediaRecorder`, async () => {
        let loaded: () => void = () => undefined;
        const env = setupAudioMocks(() => new Promise<void>((r) => { loaded = r; }));
        vi.stubGlobal('MediaRecorder', FakeMediaRecorder);
        const { result, unmount } = renderHook(() => useVoiceRecorder({ onBlock: vi.fn() }));
        let started: Promise<void> = Promise.resolve();
        act(() => { started = result.current.start(); });
        await act(async () => { await Promise.resolve(); await Promise.resolve(); });
        expect(FakeMediaRecorder.instances).toHaveLength(1);

        if (how === 'cancel') act(() => result.current.cancel());
        else unmount();
        await act(async () => { loaded(); await started; });

        const rec = FakeMediaRecorder.instances[0].instance;
        expect(rec.start).not.toHaveBeenCalled();
        expect(rec.ondataavailable).toBeNull();
        expect(rec.onerror).toBeNull();
        expect(workletNodes).toHaveLength(0);
        expect(env.stopTrack).toHaveBeenCalled();
        expect(env.closeContext).toHaveBeenCalled();
        expect(urls.revoke).toHaveBeenCalledWith('blob:worklet');
        if (how === 'cancel') expect(result.current.state).toBe('idle');
      });
    }
  });

  it('ignores a second start() while the first is still opening the mic', async () => {
    setupAudioMocks();
    vi.stubGlobal('MediaRecorder', FakeMediaRecorder);
    const { result } = renderHook(() => useVoiceRecorder());
    await act(async () => {
      await Promise.all([result.current.start(), result.current.start()]);
    });
    expect((navigator.mediaDevices.getUserMedia as ReturnType<typeof vi.fn>)).toHaveBeenCalledTimes(1);
    expect(FakeMediaRecorder.instances).toHaveLength(1);
    expect(result.current.state).toBe('recording');
  });

  it('reports MediaRecorder.onerror during stop() via onError instead of discarding silently', async () => {
    const env = setupAudioMocks();
    FakeMediaRecorder.deferStop = true;
    vi.stubGlobal('MediaRecorder', FakeMediaRecorder);
    const onError = vi.fn();
    const { result } = renderHook(() => useVoiceRecorder({ onError }));
    await act(async () => { await result.current.start(); });
    const rec = FakeMediaRecorder.instances[0].instance;

    let stopPromise: Promise<Blob | null> = Promise.resolve(null);
    act(() => { stopPromise = result.current.stop(); });
    const boom = new Error('encoder died');
    let blob: Blob | null = new Blob(['sentinel']);
    await act(async () => {
      rec.onerror?.(Object.assign(new Event('error'), { error: boom }));
      blob = await stopPromise;
    });

    expect(blob).toBeNull();
    expect(onError).toHaveBeenCalledWith(boom);
    expect(result.current.state).toBe('idle');
    expect(env.stopTrack).toHaveBeenCalled();
  });

  it('keeps the requested type when Safari reports an empty MediaRecorder.mimeType (audio/mp4)', async () => {
    setupAudioMocks();
    FakeMediaRecorder.supported = new Set(['audio/mp4']);
    FakeMediaRecorder.reportedMime = '';
    vi.stubGlobal('MediaRecorder', FakeMediaRecorder);
    let now = 1000;
    vi.spyOn(performance, 'now').mockImplementation(() => now);

    const { result } = renderHook(() => useVoiceRecorder());
    await act(async () => { await result.current.start(); });
    expect(FakeMediaRecorder.instances[0].options?.mimeType).toBe('audio/mp4');

    now = 2000;
    let blob: Blob | null = null;
    await act(async () => { blob = await result.current.stop(); });
    expect((blob as Blob | null)?.type).toBe('audio/mp4');
  });

  it('words mid-recording failures differently from start-up failures', () => {
    expect(recordingErrorMessage(new RecordingTimeoutError())).toMatch(/did not finish saving/);
    expect(recordingErrorMessage(new Error('x'))).toMatch(/stopped unexpectedly/);
    expect(recordingErrorMessage(Object.assign(new Error('x'), { name: 'NotReadableError' }))).toMatch(/in use by another app/);
  });
});
