// Video of the tabs an agent works in, for the run's or chat's recording on the server.
//
// The server decides whether a run or chat is recorded: the first time an agent works in a
// tab for it, /recordings/start is asked (409 means it is not recorded, and nothing happens).
// While it is, the tab the agent last acted in is captured (chrome.tabCapture), and the
// offscreen page (src/offscreen.js) records it with MediaRecorder and hands over a chunk
// about every 5 seconds, which is posted to the recording's upload address in order. It
// ends when the agent lets go of its last tab, at max_seconds, when the person presses Stop
// (the agent's Stop, or the panel's Stop for the recording), when the server says recording
// was turned off (with each chunk's answer, and asked every few seconds), or when it says it
// is full (413).
//
// The person's own Stop is kept in chrome.storage.session for the server and that run or
// chat, so a restarted service worker doesn't record it again. "Not recorded" from the server
// is only remembered for the turn it was said for (or 30 s): turning recording on takes
// effect on the next tab action.
//
// When the agent moves to another tab, the tab it was in stops showing at once (its held
// frames dropped); the new one shows only once it is captured and checked. A tab Chrome
// won't capture keeps the recording paused rather than going back to the previous tab.
//
// Privacy: a frame is only kept once a check that began after it was taken says the page was
// fine to show (shouldPause in lib/screenrec.js). Until then it is held; a check that says
// no, or no check at all, throws it away and pauses the recording, so nothing is sent for
// that time.

import { call } from './lib/api.js';
import { chunkPath, fromBase64, shouldPause, startBody, uploadPath } from './lib/screenrec.js';
import { load } from './lib/store.js';

const CHECK_MS = 300;             // how often the page the agent is in is checked
const CHECK_TIMEOUT_MS = 1500;    // a check that takes longer counts as "no"
const RUN_GRACE_MS = 90_000;      // a task run's steps let go of their tabs between steps
const OFF_MS = 12 * 3600_000;     // the person stopped it here: not recorded again this browser session
const NOT_RECORDED_MS = 30_000;   // the server said this chat is not recorded: ask again on the next turn, or after this
const STATE_MS = 3000;            // how often a recording asks the server whether to stop
const STOPS_KEY = 'recordingStops';
const STOPPED_MS = 180_000;       // the agent's Stop: its winding-down calls start nothing new
const FAILED_MS = 5 * 60_000;     // the server could not start one: not asked again for a while
const UPLOAD_TRIES = 3;

// session -> { session, id, path, link, state: 'starting' | 'on', tabs, current, since, timers, uploads, dead, stopping }
const sessions = new Map();
const byId = new Map();           // recording id -> the same, until it is finished
const off = new Map();            // session -> { until, turn }: not recorded (the server said so, or it failed)
const stops = new Map();          // session -> until: the person stopped it (kept in storage.session)
let stopsLoaded = false;
const stopsReady = loadStops();
let check = async () => ({ failed: true });
let onBadge = () => {};
let looping = false;
let creating = null;

/** The driver's page check (driver.recordCheck), and how the toolbar badge is redrawn. */
export function setup({ checker, badge }) {
  if (checker) check = checker;
  if (badge) onBadge = badge;
}

export function isRecording() {
  return [...sessions.values()].some((rec) => rec.state === 'on');
}

const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function loadStops() {
  try {
    const [config, saved] = await Promise.all([load(), chrome.storage.session.get(STOPS_KEY)]);
    const kept = saved?.[STOPS_KEY]?.[String(config.server || '')] || {};
    for (const [session, until] of Object.entries(kept)) if (Number(until) > Date.now()) stops.set(session, Number(until));
  } catch {
    // nothing saved
  } finally {
    stopsLoaded = true;
  }
}

/** The person stopped recording this run or chat: remembered across worker restarts. */
async function keepStop(session, until) {
  stops.set(session, until);
  try {
    const saved = (await chrome.storage.session.get(STOPS_KEY))?.[STOPS_KEY] || {};
    const server = String((await load()).server || '');
    const mine = Object.fromEntries(Object.entries(saved[server] || {}).filter(([, t]) => Number(t) > Date.now()));
    await chrome.storage.session.set({ [STOPS_KEY]: { ...saved, [server]: { ...mine, [session]: until } } });
  } catch {
    // kept in memory only
  }
}

function isOff(session, turn) {
  const stopped = stops.get(session);
  if (stopped && Date.now() < stopped) return true;
  if (stopped) stops.delete(session);
  const not = off.get(session);
  if (!not) return false;
  // A new turn asks again: recording may have been turned on since.
  if (Date.now() < not.until && !(turn && not.turn && turn !== not.turn)) return true;
  off.delete(session);
  return false;
}

function markOff(session, ms, turn = '') {
  off.set(session, { until: Date.now() + ms, turn });
}

/** The agent is working in this tab for `session` (called on every window-tool call that has a tab). */
export function tabUsed(tabId, session, turn = '') {
  if (!session) return;
  if (!stopsLoaded) {
    // The person's saved Stops are read first (a restarted worker).
    stopsReady.then(() => tabUsed(tabId, session, turn));
    return;
  }
  if (isOff(session, turn)) return;
  // A tab handed to another chat is that chat's from now on.
  for (const rec of sessions.values()) if (rec.session !== session && rec.tabs.has(tabId)) tabDropped(tabId);
  let rec = sessions.get(session);
  if (rec) {
    clearTimeout(rec.timers.grace);
    rec.turn = turn || rec.turn;
    const had = rec.tabs.has(tabId);
    rec.tabs.add(tabId);
    const moved = rec.current !== tabId;
    rec.current = tabId;
    if (rec.state === 'on') {
      // The tab it was in stops showing now; this one shows once captured and checked.
      if (moved) toOffscreen({ type: 'rec-current', recId: rec.id, tabId });
      if (!had) addTab(rec, tabId);
    }
    return;
  }
  rec = { session, turn, id: '', path: '', link: null, state: 'starting', tabs: new Set([tabId]), current: tabId, since: Date.now(),
    timers: {}, uploads: Promise.resolve(), dead: false, stopping: false };
  sessions.set(session, rec);
  start(rec);
}

/** The agent let go of this tab, or it closed. */
export function tabDropped(tabId) {
  for (const rec of sessions.values()) {
    if (!rec.tabs.delete(tabId)) continue;
    if (rec.state === 'on') toOffscreen({ type: 'rec-untab', recId: rec.id, tabId });
    if (rec.current === tabId) {
      rec.current = [...rec.tabs].pop() ?? null;
      if (rec.state === 'on' && rec.current !== null) toOffscreen({ type: 'rec-current', recId: rec.id, tabId: rec.current });
    }
    if (!rec.tabs.size) windDown(rec);
  }
}

/** No tab left to record: a chat's turn is over when it lets go, while a task run lets go
 *  between its steps and goes on, so it gets a while to come back. */
function windDown(rec) {
  clearTimeout(rec.timers.grace);
  const wait = rec.session.startsWith('run:') ? RUN_GRACE_MS : 0;
  rec.timers.grace = setTimeout(() => stop(rec.session), wait);
}

/** The person pressed the agent's Stop for this chat or run. */
export function sessionStopped(session) {
  if (!session) return;
  void keepStop(session, Date.now() + STOPPED_MS);
  stop(session);
}

/** The person pressed Stop on the recording in the panel: this work is not recorded again. */
export function personStopped() {
  for (const session of [...sessions.keys()]) {
    void keepStop(session, Date.now() + OFF_MS);
    stop(session);
  }
}

/** Paused, unlinked, linked anew: every recording ends now. */
export async function stopAll() {
  await Promise.all([...sessions.keys()].map((session) => stop(session)));
}

async function start(rec) {
  const config = await load();
  rec.link = { server: config.server, deviceToken: config.deviceToken };
  let made;
  try {
    made = await (await call('/recordings/start', { method: 'POST', body: startBody(rec.session), link: rec.link })).json();
  } catch (error) {
    // 409: this run or chat is not recorded (yet: the person or the agent may turn it on).
    // Anything else: not now.
    markOff(rec.session, error?.status === 409 ? NOT_RECORDED_MS : FAILED_MS, rec.turn);
    if (sessions.get(rec.session) === rec) sessions.delete(rec.session);
    return;
  }
  rec.id = String(made?.id || '');
  rec.path = uploadPath(config.server, made?.upload_url);
  if (rec.id) byId.set(rec.id, rec);
  const gone = rec.stopping || sessions.get(rec.session) !== rec;
  if (!rec.id || !rec.path || gone) {
    if (!gone) {
      markOff(rec.session, FAILED_MS);
      sessions.delete(rec.session);
    }
    if (rec.id) await finish(rec, 0);
    return;
  }
  try {
    await ensureOffscreen();
    const opened = await toOffscreen({ type: 'rec-open', recId: rec.id });
    if (!opened?.ok) throw new Error('no recorder');
  } catch {
    sessions.delete(rec.session);
    markOff(rec.session, FAILED_MS);
    await finish(rec, 0);
    await closeOffscreenIfIdle();
    return;
  }
  if (rec.stopping) {
    // Stopped while the recorder was being set up: stop() left it to this.
    await toOffscreen({ type: 'rec-stop', recId: rec.id });
    await finish(rec, 0);
    await closeOffscreenIfIdle();
    return;
  }
  rec.state = 'on';
  rec.since = Date.now();
  const seconds = Number(made.max_seconds) || 0;
  if (seconds > 0) rec.timers.max = setTimeout(() => stop(rec.session), seconds * 1000);
  rec.timers.state = setInterval(() => askState(rec), STATE_MS);
  for (const tabId of [...rec.tabs]) await addTab(rec, tabId);
  if (rec.current !== null && rec.tabs.has(rec.current)) toOffscreen({ type: 'rec-current', recId: rec.id, tabId: rec.current });
  if (!rec.tabs.size) windDown(rec); // none could be captured, or all were let go meanwhile
  publish();
  loop();
}

/** Start capturing a tab into the recording. False when the browser would not give it: the
 *  recording stays paused while the agent is in that tab (never the tab it was in before). */
async function addTab(rec, tabId) {
  try {
    const streamId = await chrome.tabCapture.getMediaStreamId({ targetTabId: tabId });
    const added = await toOffscreen({ type: 'rec-tab', recId: rec.id, tabId, streamId });
    if (!added?.ok) throw new Error(added?.error || 'not captured');
    return true;
  } catch (error) {
    console.warn(`Cognitrix: tab ${tabId} could not be recorded:`, String(error?.message || error));
    return false;
  }
}

/** Has recording been turned off for this run or chat (or the recording finished)? */
async function askState(rec) {
  if (rec.state !== 'on' || rec.stopping || !rec.id) return;
  try {
    const out = await (await call(`/recordings/${encodeURIComponent(rec.id)}/state`, { link: rec.link })).json();
    if (out?.stop) turnedOff(rec);
  } catch (error) {
    if (error?.status === 404) turnedOff(rec);
  }
}

/** The server says stop: no more frames are taken, what was taken is sent, and the chat is
 *  asked again on its next turn. */
function turnedOff(rec) {
  if (sessions.get(rec.session) !== rec) return;
  markOff(rec.session, NOT_RECORDED_MS, rec.turn);
  stop(rec.session);
}

async function stop(session) {
  const rec = sessions.get(session);
  if (!rec) return;
  sessions.delete(session);
  rec.stopping = true;
  clearTimeout(rec.timers.grace);
  clearTimeout(rec.timers.max);
  clearInterval(rec.timers.state);
  publish();
  if (rec.state !== 'on') return; // start() finishes it when the server answers
  const stopped = await Promise.race([toOffscreen({ type: 'rec-stop', recId: rec.id }).catch(() => null), pause(10_000).then(() => null)]);
  await rec.uploads;
  const seconds = Number(stopped?.seconds);
  await finish(rec, Number.isFinite(seconds) ? seconds : (Date.now() - rec.since) / 1000);
  await closeOffscreenIfIdle();
}

async function finish(rec, seconds) {
  byId.delete(rec.id);
  try {
    await call(`/recordings/${encodeURIComponent(rec.id)}/finish`, {
      method: 'POST', body: { duration_s: Math.round(seconds * 10) / 10 }, link: rec.link });
  } catch (error) {
    console.warn('Cognitrix: the recording could not be finished:', String(error?.message || error));
  }
}

/** A chunk from the offscreen recorder: posted after the ones before it. */
function chunk(message) {
  const rec = byId.get(String(message.recId || ''));
  if (!rec) return;
  const n = Number(message.n);
  const bytes = fromBase64(message.data);
  rec.uploads = rec.uploads.then(async () => {
    if (rec.dead) return;
    for (let attempt = 1; attempt <= UPLOAD_TRIES; attempt += 1) {
      try {
        const answer = await call(chunkPath(rec.path, n), { method: 'POST', bytes, link: rec.link });
        // Recording was turned off: the chunks already taken still go, nothing new is taken.
        const out = await answer.json().catch(() => null);
        if (out?.stop) setTimeout(() => turnedOff(rec), 0);
        return;
      } catch (error) {
        // 413: the recording is as long as the server keeps. A chunk that never got there
        // breaks the video after it, so the recording ends either way.
        if (error?.status === 413 || attempt === UPLOAD_TRIES || (error?.status >= 400 && error?.status < 500)) {
          rec.dead = true;
          setTimeout(() => stop(rec.session), 0);
          return;
        }
        await pause(1000 * attempt);
      }
    }
  });
}

/** Messages from the offscreen recorder and the panel. Returns true when it answers later. */
export function onMessage(message, respond) {
  if (message.type === 'rec-chunk') {
    chunk(message);
    respond(true);
    return false;
  }
  if (message.type === 'rec-tab-ended') {
    tabDropped(Number(message.tabId));
    return false;
  }
  if (message.type === 'rec-person-stop') {
    personStopped();
    respond(true);
    return false;
  }
  return false;
}

// ---------------------------------------------------------------------------
// The check that gates frames
// ---------------------------------------------------------------------------

async function loop() {
  if (looping) return;
  looping = true;
  try {
    while (isRecording()) {
      for (const rec of [...sessions.values()]) {
        if (rec.state !== 'on' || rec.current === null) continue;
        const tabId = rec.current;
        const at = Date.now(); // frames taken before this are what the answer is about
        const verdict = await Promise.race([check(tabId).catch(() => ({ failed: true })), pause(CHECK_TIMEOUT_MS).then(() => ({ failed: true }))]);
        // An answer about a tab the agent has left since says nothing about the one it is in.
        if (sessions.get(rec.session) !== rec || rec.current !== tabId) continue;
        toOffscreen({ type: 'rec-gate', recId: rec.id, tabId, ok: !shouldPause(verdict), at });
      }
      await pause(CHECK_MS);
    }
  } finally {
    looping = false;
  }
}

// ---------------------------------------------------------------------------
// The offscreen page
// ---------------------------------------------------------------------------

function toOffscreen(message) {
  return chrome.runtime.sendMessage({ target: 'offscreen', ...message }).catch(() => null);
}

async function hasOffscreen() {
  const found = await chrome.runtime.getContexts({ contextTypes: ['OFFSCREEN_DOCUMENT'] });
  return found.length > 0;
}

async function ensureOffscreen() {
  if (await hasOffscreen()) return;
  creating ??= chrome.offscreen.createDocument({
    url: 'offscreen.html', reasons: ['USER_MEDIA'],
    justification: 'Records the tabs an agent works in while its run or chat is being recorded.',
  }).finally(() => { creating = null; });
  await creating;
}

async function closeOffscreenIfIdle() {
  if (sessions.size || byId.size) return;
  try {
    if (await hasOffscreen()) await chrome.offscreen.closeDocument();
  } catch {
    // already closed
  }
}

/** What the panel shows, and the badge. */
function publish() {
  const on = [...sessions.values()].filter((rec) => rec.state === 'on').map((rec) => ({ session: rec.session, id: rec.id, since: rec.since }));
  chrome.storage.session.set({ recordings: on }).catch(() => {});
  try {
    onBadge();
  } catch {
    // no toolbar button
  }
}

/** The worker started (again): a recorder left from before it has nobody to send to. */
export async function init() {
  await chrome.storage.session.set({ recordings: [] }).catch(() => {});
  if (!creating) {
    try {
      if (await hasOffscreen()) await chrome.offscreen.closeDocument();
    } catch {
      // none
    }
  }
}
