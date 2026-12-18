// The offscreen page that records an agent's tabs (src/recorder.js drives it). Each tab is
// captured as a stream; the one the agent is in is drawn onto a canvas a few times a second,
// and the canvas is what MediaRecorder records (so switching tabs does not end the video).
//
// A frame is taken while its tab's gate is open, then held. It is only drawn once a check
// that began after it was taken says the page was fine to show ("rec-gate", ok). A check that
// says no, or none for a while, drops what is held and pauses the recorder: the time a page
// was not fine to show is not in the video at all.

import { toBase64 } from './lib/screenrec.js';

const FPS = 5;
const BITRATE = 1_000_000;
const SLICE_MS = 5000;
const MAX_SIDE = 1280;
const STALE_MS = 2000;    // no answer from the checks this long: the gate shuts
const HELD_MAX = 12;

// recId -> { canvas, ctx, track, recorder, tabs: Map(tabId -> tab), current, n, sends, ranMs, resumedAt, timer }
const recs = new Map();

function mimeType() {
  for (const type of ['video/webm;codecs=vp8', 'video/webm;codecs=vp9', 'video/webm']) {
    if (MediaRecorder.isTypeSupported(type)) return type;
  }
  return '';
}

function open(recId) {
  if (recs.has(recId)) return { ok: true };
  const canvas = document.createElement('canvas');
  const rec = { canvas, ctx: canvas.getContext('2d'), track: null, recorder: null, tabs: new Map(), current: null,
    n: 0, sends: Promise.resolve(), ranMs: 0, resumedAt: 0, timer: 0 };
  rec.timer = setInterval(() => tick(recId, rec), Math.round(1000 / FPS));
  recs.set(recId, rec);
  return { ok: true };
}

async function addTab(recId, tabId, streamId) {
  const rec = recs.get(recId);
  if (!rec) return { ok: false, error: 'no recording' };
  if (rec.tabs.has(tabId)) return { ok: true };
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: false,
    video: { mandatory: { chromeMediaSource: 'tab', chromeMediaSourceId: streamId, maxWidth: MAX_SIDE, maxHeight: MAX_SIDE, maxFrameRate: FPS } },
  });
  const video = document.createElement('video');
  video.muted = true;
  video.srcObject = stream;
  await video.play().catch(() => {});
  const tab = { stream, video, open: false, held: [], heardAt: 0 };
  if (recs.get(recId) !== rec) {
    stopStream(stream);
    return { ok: false, error: 'no recording' };
  }
  rec.tabs.set(tabId, tab);
  // The tab closed, or the browser ended the capture.
  for (const track of stream.getVideoTracks()) {
    track.addEventListener('ended', () => {
      dropTab(rec, tabId);
      chrome.runtime.sendMessage({ target: 'worker', type: 'rec-tab-ended', recId, tabId }).catch(() => {});
    });
  }
  return { ok: true };
}

function stopStream(stream) {
  for (const track of stream.getTracks()) track.stop();
}

function drop(tab) {
  for (const frame of tab.held) frame.bitmap.close();
  tab.held = [];
}

function dropTab(rec, tabId) {
  const tab = rec.tabs.get(tabId);
  if (!tab) return;
  rec.tabs.delete(tabId);
  drop(tab);
  stopStream(tab.stream);
  if (rec.current === tabId) pauseRec(rec);
}

/** The agent moved to another tab: nothing of it shows until it has been checked. */
function setCurrent(rec, tabId) {
  if (rec.current === tabId) return;
  const before = rec.tabs.get(rec.current);
  if (before) {
    drop(before);
    before.open = false;
  }
  rec.current = tabId;
  const now = rec.tabs.get(tabId);
  if (now) {
    drop(now);
    now.open = false;
  }
  pauseRec(rec);
}

function shut(rec, tab) {
  tab.open = false;
  drop(tab);
  pauseRec(rec);
}

function pauseRec(rec) {
  if (rec.recorder?.state === 'recording') {
    rec.recorder.pause();
    rec.ranMs += Date.now() - rec.resumedAt;
  }
}

/** Take a frame of the current tab, if its gate is open. */
async function tick(recId, rec) {
  const tab = rec.tabs.get(rec.current);
  if (!tab) return;
  if (tab.open && Date.now() - tab.heardAt > STALE_MS) {
    shut(rec, tab);
    return;
  }
  if (!tab.open || tab.video.readyState < 2 || !tab.video.videoWidth) return;
  const at = Date.now();
  let bitmap;
  try {
    bitmap = await createImageBitmap(tab.video);
  } catch {
    return;
  }
  // The gate may have shut, or the tab changed, while the frame was being taken.
  if (!tab.open || rec.tabs.get(rec.current) !== tab || recs.get(recId) !== rec) {
    bitmap.close();
    return;
  }
  tab.held.push({ at, bitmap });
  while (tab.held.length > HELD_MAX) tab.held.shift().bitmap.close();
}

/** A check's answer: `at` is when it began, so frames taken before then are what it is about. */
function gate(recId, rec, tabId, ok, at) {
  const tab = rec.tabs.get(tabId);
  if (!tab) return;
  tab.heardAt = Date.now();
  if (!ok) {
    if (rec.current === tabId) shut(rec, tab);
    else {
      tab.open = false;
      drop(tab);
    }
    return;
  }
  const ready = tab.held.filter((frame) => frame.at <= at);
  tab.held = tab.held.filter((frame) => frame.at > at);
  const last = ready.pop();
  for (const frame of ready) frame.bitmap.close();
  tab.open = true;
  if (last && rec.current === tabId) draw(recId, rec, last.bitmap);
  else last?.bitmap.close();
}

function draw(recId, rec, bitmap) {
  if (!rec.recorder) {
    // Sized by the first frame kept, and the same size from then on.
    const scale = Math.min(1, MAX_SIDE / Math.max(bitmap.width, bitmap.height));
    rec.canvas.width = Math.max(2, Math.round(bitmap.width * scale / 2) * 2);
    rec.canvas.height = Math.max(2, Math.round(bitmap.height * scale / 2) * 2);
    const stream = rec.canvas.captureStream(0);
    [rec.track] = stream.getVideoTracks();
    const type = mimeType();
    rec.recorder = new MediaRecorder(stream, { ...(type ? { mimeType: type } : {}), videoBitsPerSecond: BITRATE });
    rec.recorder.addEventListener('dataavailable', (event) => send(recId, rec, event.data));
    rec.recorder.start(SLICE_MS);
    rec.resumedAt = Date.now();
  } else if (rec.recorder.state === 'paused') {
    rec.recorder.resume();
    rec.resumedAt = Date.now();
  }
  const { width, height } = rec.canvas;
  const scale = Math.min(width / bitmap.width, height / bitmap.height);
  const w = bitmap.width * scale;
  const h = bitmap.height * scale;
  rec.ctx.fillStyle = '#000';
  rec.ctx.fillRect(0, 0, width, height);
  rec.ctx.drawImage(bitmap, (width - w) / 2, (height - h) / 2, w, h);
  bitmap.close();
  rec.track.requestFrame();
}

/** Hand a chunk to the worker, numbered, after the ones before it. */
function send(recId, rec, blob) {
  if (!blob || !blob.size) return;
  const n = rec.n;
  rec.n += 1;
  rec.sends = rec.sends.then(async () => {
    const bytes = new Uint8Array(await blob.arrayBuffer());
    await chrome.runtime.sendMessage({ target: 'worker', type: 'rec-chunk', recId, n, data: toBase64(bytes) });
  }).catch(() => {});
}

async function stop(recId) {
  const rec = recs.get(recId);
  if (!rec) return { ok: true, seconds: 0 };
  recs.delete(recId);
  clearInterval(rec.timer);
  if (rec.recorder && rec.recorder.state !== 'inactive') {
    if (rec.recorder.state === 'recording') rec.ranMs += Date.now() - rec.resumedAt;
    // The last chunk comes before `stop`.
    await new Promise((resolve) => {
      rec.recorder.addEventListener('stop', resolve, { once: true });
      rec.recorder.stop();
    });
  }
  await rec.sends;
  for (const tabId of [...rec.tabs.keys()]) dropTab(rec, tabId);
  rec.track?.stop();
  return { ok: true, seconds: rec.ranMs / 1000 };
}

async function handle(message) {
  const recId = String(message.recId || '');
  const rec = recs.get(recId);
  const tabId = Number(message.tabId);
  switch (message.type) {
    case 'rec-open': return open(recId);
    case 'rec-tab': return addTab(recId, tabId, String(message.streamId || ''));
    case 'rec-untab': if (rec) dropTab(rec, tabId); return { ok: true };
    case 'rec-current': if (rec) setCurrent(rec, tabId); return { ok: true };
    case 'rec-gate': if (rec) gate(recId, rec, tabId, message.ok === true, Number(message.at) || 0); return { ok: true };
    case 'rec-stop': return stop(recId);
    default: return { ok: false, error: 'unknown' };
  }
}

chrome.runtime.onMessage.addListener((message, sender, respond) => {
  if (sender.id !== chrome.runtime.id || message?.target !== 'offscreen') return false;
  handle(message).then(respond, (error) => respond({ ok: false, error: String(error?.message || error) }));
  return true;
});
