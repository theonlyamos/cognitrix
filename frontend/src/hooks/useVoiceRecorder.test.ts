import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { pickCompressedMimeType, useVoiceRecorder } from './useVoiceRecorder';

interface MockAudioEnv {
  stopTrack: ReturnType<typeof vi.fn>;
  createScriptProcessor: ReturnType<typeof vi.fn>;
  emitPcm: (samples: Float32Array) => void;
  closeContext: ReturnType<typeof vi.fn>;
}

function setupAudioMocks(): MockAudioEnv {
  const stopTrack = vi.fn();
  const stream = { getTracks: () => [{ stop: stopTrack }] } as unknown as MediaStream;
  Object.defineProperty(navigator, 'mediaDevices', {
    configurable: true,
    value: { getUserMedia: vi.fn(async () => stream) },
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
      addModule: vi.fn(async () => {
        throw new Error('no worklet in jsdom');
      }),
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
    stopTrack,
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
  static instances: MockRecorderRecord[] = [];
  static chunkPayload = new Uint8Array([1, 2, 3, 4]);

  state: RecordingState = 'inactive';
  mimeType: string;
  ondataavailable: ((e: BlobEvent) => void) | null = null;
  onstop: ((e: Event) => void) | null = null;
  onerror: ((e: Event) => void) | null = null;
  start = vi.fn(() => {
    this.state = 'recording';
  });
  stop = vi.fn(() => {
    if (this.state === 'inactive') return;
    this.state = 'inactive';
    if (FakeMediaRecorder.chunkPayload.byteLength > 0) {
      this.ondataavailable?.({
        data: new Blob([FakeMediaRecorder.chunkPayload], { type: this.mimeType }),
      } as BlobEvent);
    }
    this.onstop?.(new Event('stop'));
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
    this.mimeType = options?.mimeType || 'audio/webm;codecs=opus';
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

describe('useVoiceRecorder compression & fallback', () => {
  beforeEach(() => {
    FakeMediaRecorder.supported = new Set(['audio/webm;codecs=opus']);
    FakeMediaRecorder.throwOnBitrate = false;
    FakeMediaRecorder.throwAlways = false;
    FakeMediaRecorder.instances = [];
    FakeMediaRecorder.chunkPayload = new Uint8Array([1, 2, 3, 4]);
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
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

    now = 2500; // 1.5s elapsed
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

    now = 1200; // 0.2s < 0.3s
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

  it('falls back to audio/wav when preferCompressed is false', async () => {
    const env = setupAudioMocks();
    vi.stubGlobal('MediaRecorder', FakeMediaRecorder);

    const { result } = renderHook(() => useVoiceRecorder({ preferCompressed: false }));
    await act(async () => {
      await result.current.start();
    });

    expect(FakeMediaRecorder.instances).toHaveLength(0);
    // 0.5 seconds at 16 kHz = 8000 samples (> 0.3s threshold)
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

    // Also verify fallback when MediaRecorder constructor throws.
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
});
