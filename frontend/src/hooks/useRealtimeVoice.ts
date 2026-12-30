import { useCallback, useEffect, useRef, useState } from 'react';
import { api, errorMessage } from '@/lib/api';
import { micErrorMessage } from '@/hooks/useVoiceRecorder';
import { websocketUrl } from '@/lib/sandbox';
import { resample } from '@/lib/wav';
import {
  approvalSpeech,
  classicFallbackReason,
  getLiveVoicePrefs,
  isClassicLiveFallback,
  isExitCommand,
  parseApprovalAnswer,
  questionAnswer,
  questionSpeech,
  type LiveVoiceStartResponse,
} from '@/lib/liveVoice';
import type { LivePhase, LiveVoiceOptions } from '@/hooks/useLiveVoice';

export interface RealtimeActiveTool {
  name: string;
  label?: string;
  details?: Record<string, unknown>;
}

export interface RealtimeVoiceOptions extends LiveVoiceOptions {
  sessionId?: string | null;
  agentId?: string | null;
  /** Override the saved Desktop mode preference for this session. */
  desktopMode?: boolean;
  /** Currently running desktop/agent tool to narrate aloud in Desktop mode. */
  activeTool?: RealtimeActiveTool | null;
  /** The live model can't be used (no key, refused): use the other engine. */
  onFallback: (reason: string) => void;
}

type LiveStart = LiveVoiceStartResponse;

type ToolCall = { call_id: string; name: string; args: Record<string, unknown> };

// Same collector as the other engine: blocks of 1024 samples.
const WORKLET = `
class LiveCollector extends AudioWorkletProcessor {
  constructor() { super(); this.buf = new Float32Array(1024); this.n = 0; }
  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (ch) {
      for (let i = 0; i < ch.length; i++) {
        this.buf[this.n++] = ch[i];
        if (this.n === this.buf.length) { this.port.postMessage(this.buf.slice(0)); this.n = 0; }
      }
    }
    return true;
  }
}
registerProcessor('cognitrix-realtime-collector', LiveCollector);
`;

const REPLY_CHARS = 6000;

/** Float samples to 16-bit little-endian PCM. */
export function toPcm16(samples: Float32Array): ArrayBuffer {
  const out = new Int16Array(samples.length);
  for (let i = 0; i < samples.length; i++) {
    const s = Math.max(-1, Math.min(1, samples[i]));
    out[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
  }
  return out.buffer;
}

/** 16-bit little-endian PCM to float samples. */
export function fromPcm16(data: ArrayBuffer): Float32Array {
  const ints = new Int16Array(data, 0, Math.floor(data.byteLength / 2));
  const out = new Float32Array(ints.length);
  for (let i = 0; i < ints.length; i++) out[i] = ints[i] / 0x8000;
  return out;
}

/** What to tell the live model when one of its tools is used. Kept apart from
 *  React so the approval rules can be tested: an approval is passed on only
 *  when the person's own words say the same (a high-risk one needs "approve"). */
export function approvalToolResult(approve: boolean, heard: string, risk = ''): { result: 'yes' | 'no' | null; output: string } {
  const said = parseApprovalAnswer(heard, risk);
  if (said === null) {
    return {
      result: null,
      output: `Not passed on: what the person said ("${heard || 'nothing'}") isn't a clear answer.`
        + (risk === 'high' ? ' For this one they have to say "approve" to allow it.' : '')
        + ' Ask them again.',
    };
  }
  if ((said === 'yes') !== approve) {
    return { result: null, output: `Not passed on: the person said "${heard}", which doesn't match. Ask them again.` };
  }
  return { result: said, output: said === 'yes' ? 'Approved.' : 'Denied.' };
}

/** Build a desktop progress websocket frame when Desktop mode is active and busy. */
export function buildDesktopProgressFrame(
  activeTool: RealtimeActiveTool | null | undefined,
  opts: { desktopMode: boolean; busy: boolean },
): { type: 'progress'; tool: string; label: string; details?: Record<string, unknown> } | null {
  if (!opts.desktopMode || !opts.busy || !activeTool) return null;
  const tool = String(activeTool.name ?? '').trim();
  if (!tool) return null;
  const frame: { type: 'progress'; tool: string; label: string; details?: Record<string, unknown> } = {
    type: 'progress',
    tool,
    label: String(activeTool.label ?? '').trim(),
  };
  if (activeTool.details && typeof activeTool.details === 'object') {
    frame.details = activeTool.details;
  }
  return frame;
}

/**
 * Live voice mode on a realtime speech-to-speech model (OpenAI Realtime or
 * Gemini Live). The model talks with the person and hands real work to the
 * chat's agent, which runs as an ordinary chat turn; its reply comes back to
 * the model to say. Same shape as useLiveVoice so the panel works with either.
 */
export function useRealtimeVoice(opts: RealtimeVoiceOptions) {
  const [phase, setPhase] = useState<LivePhase>('starting');
  const [muted, setMuted] = useState(false);
  const [heard, setHeard] = useState('');
  const [said, setSaid] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [analyser, setAnalyser] = useState<AnalyserNode | null>(null);
  const [engine, setEngine] = useState<{ provider: string; model: string } | null>(null);
  const [desktopMode, setDesktopMode] = useState<boolean>(
    () => (typeof opts.desktopMode === 'boolean' ? opts.desktopMode : getLiveVoicePrefs().desktopMode),
  );

  const optsRef = useRef(opts);
  optsRef.current = opts;
  const mutedRef = useRef(muted);
  mutedRef.current = muted;
  const desktopModeRef = useRef(desktopMode);
  desktopModeRef.current = desktopMode;
  const wsRef = useRef<WebSocket | null>(null);
  const inputRate = useRef(16000);
  const playRef = useRef<{ ctx: AudioContext; next: number; sources: Set<AudioBufferSourceNode> } | null>(null);
  const flags = useRef({ ready: false, reconnecting: false, hearing: false, modelTurn: false });
  const heardTurn = useRef('');
  const lastHeard = useRef('');
  const saidTurn = useRef('');
  const announced = useRef(new Set<string>());
  const spokenReplies = useRef(new Set<string>());
  const lastProgressKey = useRef('');
  const fellBack = useRef(false);
  /** Hand over to the other engine, once, with the first reason given. */
  const fallBack = useCallback((reason: string) => {
    if (fellBack.current) return;
    fellBack.current = true;
    optsRef.current.onFallback(reason);
  }, []);

  const settle = useCallback(() => {
    const f = flags.current;
    const playing = (playRef.current?.sources.size ?? 0) > 0;
    if (!f.ready || f.reconnecting) setPhase((p) => (p === 'error' ? p : 'starting'));
    else if (playing) setPhase('speaking');
    else if (f.hearing) setPhase('hearing');
    else setPhase(optsRef.current.busy ? 'waiting' : 'listening');
  }, []);

  const send = useCallback((msg: object | ArrayBuffer) => {
    const ws = wsRef.current;
    if (!ws || ws.readyState !== WebSocket.OPEN) return false;
    ws.send(msg instanceof ArrayBuffer ? msg : JSON.stringify(msg));
    return true;
  }, []);

  const flushPlayback = useCallback(() => {
    const play = playRef.current;
    if (!play) return;
    play.sources.forEach((s) => { try { s.stop(); } catch { /* ended */ } });
    play.sources.clear();
    play.next = 0;
  }, []);

  const playChunk = useCallback((data: ArrayBuffer, rate: number) => {
    const play = playRef.current;
    if (!play || !data.byteLength) return;
    const samples = fromPcm16(data);
    const buffer = play.ctx.createBuffer(1, samples.length, rate);
    buffer.getChannelData(0).set(samples);
    const source = play.ctx.createBufferSource();
    source.buffer = buffer;
    source.connect(play.ctx.destination);
    const start = Math.max(play.ctx.currentTime + 0.04, play.next);
    source.start(start);
    play.next = start + buffer.duration;
    play.sources.add(source);
    source.onended = () => {
      play.sources.delete(source);
      if (!play.sources.size) settle();
    };
    settle();
  }, [settle]);

  /** Material for the live model to talk about (it speaks in its own words). */
  const tellModel = useCallback((text: string) => send({ type: 'say', text }), [send]);

  const handleTool = useCallback(async (call: ToolCall) => {
    const o = optsRef.current;
    const agent = o.agentName || 'The agent';
    const reply = (output: string) => send({ type: 'tool_result', call_id: call.call_id, name: call.name, output });
    const words = lastHeard.current;
    switch (call.name) {
      case 'ask_agent': {
        const request = String(call.args.request ?? '').trim() || words;
        if (!request) { reply('Nothing to pass on. Ask the person what they need.'); return; }
        const sent = await o.onSend(request);
        reply(sent
          ? `${agent} is working on it in the chat. Tell the person in a few words that you're on it, then wait: don't guess or give the answer yourself. ${agent}'s reply will come to you.`
          : `Couldn't reach ${agent}. Tell the person to check the connection and try again.`);
        return;
      }
      case 'stop_agent':
        if (o.busy) o.onStop();
        reply(o.busy ? 'Stopped.' : `${agent} wasn't working on anything.`);
        return;
      case 'answer_approval': {
        const approval = o.approvals[0];
        if (!approval) { reply('There is no approval waiting.'); return; }
        const verdict = approvalToolResult(call.args.approve === true, words, approval.risk_level);
        if (verdict.result) o.onApproval(approval.request_id, verdict.result === 'yes');
        reply(verdict.output);
        return;
      }
      case 'answer_question': {
        const q = o.question;
        if (!q) { reply('There is no question waiting.'); return; }
        if (q.secret) { reply('This one has to be typed into the form on screen. Tell the person.'); return; }
        const answer = questionAnswer(String(call.args.answer ?? ''), q) ?? questionAnswer(words, q);
        if (!answer) { reply(`Not matched. ${questionSpeech(q)}`); return; }
        o.onAnswer(q, answer);
        reply('Passed on.');
        return;
      }
      case 'end_voice':
        reply('Ending voice mode.');
        window.setTimeout(() => optsRef.current.onExit(), 1800);
        return;
      default:
        reply('Unknown tool.');
    }
  }, [send]);

  const onEvent = useCallback((event: Record<string, unknown>) => {
    const f = flags.current;
    switch (event.type) {
      case 'ready':
        f.ready = true;
        f.reconnecting = false;
        inputRate.current = Number(event.input_rate) || 16000;
        setEngine({ provider: String(event.provider ?? ''), model: String(event.model ?? '') });
        if (typeof event.desktop_mode === 'boolean') {
          desktopModeRef.current = event.desktop_mode;
          setDesktopMode(event.desktop_mode);
        }
        setError(null);
        break;
      case 'reconnecting':
        f.reconnecting = true;
        break;
      case 'speech_started':
      case 'interrupted':
        flushPlayback();
        f.hearing = event.type === 'speech_started';
        break;
      case 'partial_user_text': {
        const text = String(event.text ?? '').trim();
        if (text) {
          lastHeard.current = text;
          setHeard(text);
        }
        f.hearing = true;
        break;
      }
      case 'speculative_ready':
        break;
      case 'user_text': {
        const text = String(event.text ?? '');
        heardTurn.current = event.partial ? heardTurn.current + text : text;
        lastHeard.current = heardTurn.current.trim();
        setHeard(lastHeard.current);
        f.hearing = !!event.partial;
        if (!event.partial && isExitCommand(lastHeard.current)) optsRef.current.onExit();
        break;
      }
      case 'agent_text':
        if (!f.modelTurn) { saidTurn.current = ''; f.modelTurn = true; }
        f.hearing = false;
        saidTurn.current += String(event.delta ?? '');
        setSaid(saidTurn.current);
        if (heardTurn.current && isExitCommand(heardTurn.current.trim())) optsRef.current.onExit();
        heardTurn.current = '';
        break;
      case 'turn_done':
        f.modelTurn = false;
        f.hearing = false;
        heardTurn.current = '';
        break;
      case 'tool':
        void handleTool(event as unknown as ToolCall);
        break;
      case 'error':
        if (event.fatal && !f.ready) {
          fallBack(String(event.message ?? 'The live voice model could not start.'));
          return;
        }
        setError(String(event.message ?? 'Live voice failed.'));
        if (event.fatal) {
          f.ready = false;
          setPhase('error');
          return;
        }
        break;
      default:
        break;
    }
    settle();
  }, [fallBack, flushPlayback, handleTool, settle]);

  // Start: ask for a ticket, open the microphone and the socket.
  useEffect(() => {
    if (!opts.enabled) return;
    let cancelled = false;
    const nodes: AudioNode[] = [];
    let stream: MediaStream | null = null;
    let micCtx: AudioContext | null = null;
    flags.current = { ready: false, reconnecting: false, hearing: false, modelTurn: false };
    fellBack.current = false;
    setPhase('starting');
    setError(null);
    setHeard('');
    setSaid('');
    setEngine(null);
    announced.current = new Set();
    spokenReplies.current = new Set(optsRef.current.lastReply ? [optsRef.current.lastReply.id] : []);
    lastProgressKey.current = '';

    (async () => {
      const prefs = getLiveVoicePrefs();
      const effectiveDesktopMode = typeof optsRef.current.desktopMode === 'boolean'
        ? optsRef.current.desktopMode
        : prefs.desktopMode;
      desktopModeRef.current = effectiveDesktopMode;
      setDesktopMode(effectiveDesktopMode);
      let start: LiveStart;
      try {
        const o = optsRef.current;
        const { data } = await api.post<LiveStart>('/audio/live', {
          session_id: o.sessionId || null, agent_id: o.sessionId ? null : (o.agentId || null),
          provider: prefs.liveProvider, model: prefs.liveModel,
          desktop_mode: effectiveDesktopMode,
        });
        start = data;
      } catch (err) {
        if (!cancelled) fallBack(errorMessage(err, 'The live voice model could not start.'));
        return;
      }
      if (cancelled) return;
      if (isClassicLiveFallback(start)) {
        fallBack(classicFallbackReason(start));
        return;
      }
      if (typeof start.desktop_mode === 'boolean') {
        desktopModeRef.current = start.desktop_mode;
        setDesktopMode(start.desktop_mode);
      }
      try {
        if (!navigator.mediaDevices?.getUserMedia) throw new Error('unsupported');
        stream = await navigator.mediaDevices.getUserMedia({
          audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
        });
      } catch (err) {
        if (!cancelled) { setError(micErrorMessage(err)); setPhase('error'); }
        return;
      }
      if (cancelled) { stream.getTracks().forEach((t) => t.stop()); return; }
      const Ctx: typeof AudioContext = window.AudioContext
        || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
      micCtx = new Ctx();
      if (micCtx.state === 'suspended') await micCtx.resume().catch(() => undefined);
      const outputRate = Number(start.output_rate) || 24000;
      let playCtx: AudioContext;
      try {
        playCtx = new Ctx({ sampleRate: outputRate });
      } catch {
        playCtx = new Ctx();
      }
      if (playCtx.state === 'suspended') await playCtx.resume().catch(() => undefined);
      playRef.current = { ctx: playCtx, next: 0, sources: new Set() };
      inputRate.current = Number(start.input_rate) || 16000;

      const ws = new WebSocket(websocketUrl(start.path!));
      ws.binaryType = 'arraybuffer';
      wsRef.current = ws;
      ws.onmessage = (e: MessageEvent) => {
        if (e.data instanceof ArrayBuffer) playChunk(e.data, outputRate);
        else {
          try { onEvent(JSON.parse(String(e.data))); } catch { /* not ours */ }
        }
      };
      ws.onclose = () => {
        if (cancelled || wsRef.current !== ws) return;
        wsRef.current = null;
        if (!flags.current.ready) {
          fallBack('The live voice connection closed.');
          return;
        }
        flags.current.ready = false;
        setError('The live voice connection closed. End voice mode and start it again.');
        setPhase('error');
      };

      const source = micCtx.createMediaStreamSource(stream);
      const meter = micCtx.createAnalyser();
      meter.fftSize = 1024;
      source.connect(meter);
      const rate = micCtx.sampleRate;
      const onBlock = (block: Float32Array) => {
        if (mutedRef.current || !flags.current.ready) return;
        send(toPcm16(resample(block, rate, inputRate.current)));
      };
      let node: AudioNode;
      try {
        const url = URL.createObjectURL(new Blob([WORKLET], { type: 'application/javascript' }));
        try { await micCtx.audioWorklet.addModule(url); } finally { URL.revokeObjectURL(url); }
        const worklet = new AudioWorkletNode(micCtx, 'cognitrix-realtime-collector');
        worklet.port.onmessage = (e: MessageEvent<Float32Array>) => onBlock(e.data);
        node = worklet;
      } catch {
        const processor = micCtx.createScriptProcessor(1024, 1, 1);
        processor.onaudioprocess = (e) => onBlock(new Float32Array(e.inputBuffer.getChannelData(0)));
        node = processor;
      }
      const silent = micCtx.createGain();
      silent.gain.value = 0;
      source.connect(node);
      node.connect(silent);
      silent.connect(micCtx.destination);
      nodes.push(source, meter, node, silent);
      if (!cancelled) setAnalyser(meter);
    })();

    return () => {
      cancelled = true;
      const ws = wsRef.current;
      wsRef.current = null;
      if (ws) { ws.onclose = null; ws.close(); }
      flushPlayback();
      const play = playRef.current;
      playRef.current = null;
      if (play) void play.ctx.close().catch(() => undefined);
      nodes.forEach((n) => { try { n.disconnect(); } catch { /* gone */ } });
      stream?.getTracks().forEach((t) => t.stop());
      if (micCtx) void micCtx.close().catch(() => undefined);
      setAnalyser(null);
    };
  }, [opts.enabled]); // eslint-disable-line react-hooks/exhaustive-deps

  // Approval prompts and questions: the live model asks them out loud.
  const approvalId = opts.approvals[0]?.request_id ?? '';
  const questionId = opts.question?.request_id ?? '';
  const ready = phase !== 'starting' && phase !== 'error';
  useEffect(() => {
    if (!opts.enabled || !ready) return;
    const o = optsRef.current;
    const agent = o.agentName || 'The agent';
    const approval = o.approvals[0];
    if (approval && !announced.current.has(approval.request_id)) {
      announced.current.add(approval.request_id);
      tellModel(`[${agent} needs approval] ${approvalSpeech(approval, o.agentName)} Ask the person this out loud now, `
        + 'then call answer_approval with their answer.');
      return;
    }
    const q = o.question;
    if (!approval && q && !announced.current.has(q.request_id)) {
      announced.current.add(q.request_id);
      tellModel(q.secret
        ? `[${agent} needs a sign-in] Tell the person it has to be typed into the form on screen.`
        : `[${agent} asks] ${questionSpeech(q)} Ask the person this out loud, then call answer_question with their answer.`);
    }
  }, [opts.enabled, approvalId, questionId, ready, tellModel]);

  // Forward active desktop/agent tool progress while Desktop mode is on and busy.
  const activeToolName = opts.activeTool?.name ?? '';
  const activeToolLabel = opts.activeTool?.label ?? '';
  const activeToolDetailsKey = opts.activeTool?.details ? JSON.stringify(opts.activeTool.details) : '';
  useEffect(() => {
    if (!opts.enabled || !ready) return;
    const frame = buildDesktopProgressFrame(optsRef.current.activeTool, {
      desktopMode,
      busy: opts.busy,
    });
    if (!frame) {
      if (!opts.busy || !activeToolName) lastProgressKey.current = '';
      return;
    }
    const key = `${frame.tool}\0${frame.label}\0${activeToolDetailsKey}`;
    if (key === lastProgressKey.current) return;
    lastProgressKey.current = key;
    send(frame);
  }, [opts.enabled, ready, desktopMode, opts.busy, activeToolName, activeToolLabel, activeToolDetailsKey, send]);

  // When the agent's turn ends, its reply goes to the live model to say.
  const wasBusy = useRef(opts.busy);
  useEffect(() => {
    const before = wasBusy.current;
    wasBusy.current = opts.busy;
    if (!opts.enabled) return;
    if (before && !opts.busy) {
      const reply = optsRef.current.lastReply;
      if (reply && reply.content.trim() && !spokenReplies.current.has(reply.id)) {
        spokenReplies.current.add(reply.id);
        const agent = optsRef.current.agentName || 'The agent';
        const content = reply.content.length > REPLY_CHARS ? `${reply.content.slice(0, REPLY_CHARS)}…` : reply.content;
        tellModel(`[${agent} finished. Its reply in the chat:]\n${content}\n\n`
          + 'Tell the person the answer out loud, briefly and in your own words. If it is long, say the rest is in the chat.');
      }
    }
    settle();
  }, [opts.busy, opts.enabled, settle, tellModel]);

  const toggleMute = useCallback(() => {
    setMuted((m) => !m);
    settle();
  }, [settle]);

  /** Stop the spoken answer now. */
  const interrupt = useCallback(() => {
    flushPlayback();
    send({ type: 'cancel' });
    settle();
  }, [flushPlayback, send, settle]);

  const retry = useCallback(() => {
    setError(null);
    settle();
  }, [settle]);

  const say = useCallback(async (text: string) => {
    tellModel(`Say this to the person: ${text}`);
  }, [tellModel]);

  return {
    phase, muted, heard, said, error, needsSetup: false, analyser, toggleMute, interrupt, retry, say,
    engine, fallback: null as string | null, desktopMode,
  };
}
