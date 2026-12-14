// The side panel: ask an agent about the page you are on, and send pages on.

import { ApiError, ask, json, lists, send, stop } from './lib/api.js';
import { escapeHtml, renderMarkdown, withoutThinking } from './lib/markdown.js';
import { MAX_TEXT, readPage } from './lib/page.js';
import { pageOpened, record, routeOpened, SENSITIVE, stepText, stopRecording, takeStep } from './lib/record.js';
import { capture } from './lib/shot.js';
import { KINDS, doneText, nameOf, sendBody, targetOf, webLink, whatIsSent } from './lib/send.js';
import { hostOf, originPattern, readable } from './lib/server.js';
import { neverAllowed, siteOf } from './lib/sites.js';
import { linked, load, onChange, save, takeIntent } from './lib/store.js';

const $ = (id) => document.getElementById(id);
const version = chrome.runtime.getManifest().version;

const state = {
  config: null,
  data: { agents: [], chats: [], projects: [], collections: [] },
  tab: null,            // { id, url, title, canRead }
  include: true,        // send the page with the next message
  selection: null,      // from the right-click menu: { text, tabId, url } of the page it was made on
  sessionId: '',
  busy: false,
  abort: null,
  stopWanted: false,    // Stop was pressed before the turn's chat was known
  port: null,           // open while the panel is: the background worker keeps the browser connected
  sendPage: null,       // the page the Send dialog is about
};

// ---------------------------------------------------------------------------
// The tab the panel sits beside
// ---------------------------------------------------------------------------

// The panel opened as an ordinary page (sidepanel.html?tab=12) looks at that tab.
const pinned = Number(new URLSearchParams(location.search).get('tab')) || 0;

async function activeTab() {
  if (pinned) return chrome.tabs.get(pinned).catch(() => null);
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  return tab || null;
}

async function inject(tabId, func, args = [], atOnce = false) {
  try {
    // `atOnce`: do not wait for the page to finish loading (the default waits until it is idle).
    const [out] = await chrome.scripting.executeScript({ target: { tabId }, func, args, ...(atOnce ? { injectImmediately: true } : {}) });
    return out?.result ?? null;
  } catch {
    return null;
  }
}

async function lookAtTab(known) {
  const tab = await activeTab();
  if (!tab) {
    state.tab = null;
    drawChip();
    return;
  }
  let url = tab.url || (known && known.tabId === tab.id ? known.url : '') || '';
  let title = tab.title || (known && known.tabId === tab.id ? known.title : '') || '';
  // Where the browser lets this extension in (the toolbar button was pressed
  // on this tab, or the site is allowed), the page says what it is.
  const seen = await inject(tab.id, () => ({ url: location.href, title: document.title }));
  if (seen) {
    url = seen.url;
    title = seen.title;
  }
  state.tab = { id: tab.id, url, title, canRead: Boolean(seen), active: tab.active, windowId: tab.windowId };
  // The switch shows whether this tab is one the agent was let into.
  // A selection belongs to the page it was made on, and nowhere else.
  if (state.selection && (state.selection.tabId !== tab.id || state.selection.url !== url)) state.selection = null;
  drawChip();
}

function drawChip() {
  const tab = state.tab;
  const chip = $('chip');
  const action = $('chip-action');
  const pageOn = state.config?.page !== false;
  action.onclick = null;
  action.textContent = '';
  chip.classList.remove('off');
  if (!pageOn) {
    $('chip-title').textContent = 'Pages are not shared';
    $('chip-sub').textContent = '"Ask about pages" is off in settings';
    chip.classList.add('off');
  } else if (!tab) {
    $('chip-title').textContent = 'No page';
    $('chip-sub').textContent = '';
    chip.classList.add('off');
  } else if (tab.url && !readable(tab.url)) {
    $('chip-title').textContent = tab.title || 'This page';
    $('chip-sub').textContent = 'The browser does not let extensions read this page';
    chip.classList.add('off');
  } else if (!tab.canRead) {
    $('chip-title').textContent = tab.title || 'This tab';
    $('chip-sub').textContent = tab.url ? `${hostOf(tab.url)} · not shared yet` : 'Not shared yet';
    action.textContent = tab.url ? 'Share' : 'How?';
    action.onclick = () => (tab.url ? allowSite(tab.url) : explainSharing());
    chip.classList.add('off');
  } else {
    $('chip-title').textContent = tab.title || hostOf(tab.url) || 'This page';
    $('chip-sub').textContent = state.include
      ? `${hostOf(tab.url)} · ${state.selection ? 'your selection goes with your message' : 'goes with your message'}`
      : `${hostOf(tab.url)} · not included`;
    action.textContent = state.include ? 'Leave out' : 'Include';
    action.onclick = () => {
      state.include = !state.include;
      drawChip();
    };
    if (!state.include) chip.classList.add('off');
  }
  $('input').placeholder = !actProblem() ? 'Ask, or say what to do in this tab'
    : pageOn && tab?.canRead && state.include ? 'Ask about this page' : 'Ask anything';
  $('sendto').disabled = !pageOn || !tab || !(tab.canRead || tab.url);
}

/** Can an agent work in the tab the panel sits beside? '' when it can, else why not. */
function actProblem(tab = state.tab) {
  if (state.config?.paused) return 'paused';
  if (!tab?.url) return 'no-tab';
  return neverAllowed(tab.url, state.config.server);
}

async function allowSite(url) {
  // Asked from a click, so the browser shows its own permission prompt.
  let origin = '';
  try {
    origin = new URL(url).origin;
  } catch {
    return;
  }
  const ok = await chrome.permissions.request({ origins: [originPattern(origin)] }).catch(() => false);
  if (ok) await lookAtTab();
  else explainSharing();
}

function originOf(url) {
  try {
    return new URL(url).origin;
  } catch {
    return url;
  }
}

function explainSharing() {
  banner('To share this tab, click the Cognitrix button in the toolbar while you are on it. '
    + 'To stop being asked, turn on "Read pages on any site" in settings.', 'warn', [['Settings', openSettings]]);
}

/** The tab is not showing what the panel says it is (another tab came to the front, or it went to another page). */
class Moved extends Error {}

const MOVED = 'This tab changed while it was being read, so nothing was sent. Check the page shown below, then try again.';
const PAUSED = 'This browser is paused. Nothing is shared until you turn it back on in settings.';
const PAGE_OFF = '"Ask about pages" is off, so pages are not sent from this browser. Turn it on in settings.';

/** The tab as it is now, if it still shows the document `page` was read from. */
async function sameDocument(tab, page) {
  const now = await chrome.tabs.get(tab.id).catch(() => null);
  if (!now || now.windowId !== tab.windowId) return null;
  const seen = await inject(tab.id, () => ({ url: location.href, doc: performance.timeOrigin }));
  return seen && seen.url === page.url && seen.doc === page.doc ? now : null;
}

/** The saved choices as they are now (not as they were when the panel was
 *  drawn), applied to a page about to leave: '' when it may go, or why not. */
async function mayShare(page) {
  const config = await load();
  state.config = config;
  if (!linked(config)) return 'unlinked';
  if (config.paused) return 'paused';
  if (page && config.page === false) return 'off';
  if (page && config.picture === false) delete page.shot;
  return '';
}

function refuse(why) {
  if (why === 'unlinked') showUnlinked();
  else banner(why === 'paused' ? PAUSED : PAGE_OFF, 'warn', [['Settings', openSettings]]);
}

/** Read the page the chip shows. Null when it can't be read or isn't shared;
 *  throws Moved when the tab no longer shows that page. The text, the
 *  selection and the picture all come from one document in one tab. */
async function readCurrent(tab = state.tab) {
  if (!tab || (await mayShare({}))) return null;
  if (!pinned) {
    const front = await activeTab();
    if (!front || front.id !== tab.id) throw new Moved();
  }
  const page = await inject(tab.id, readPage, [MAX_TEXT]);
  if (!page) return null;
  if (page.url !== tab.url) throw new Moved();
  const chosen = state.selection;
  if (chosen && chosen.tabId === tab.id && chosen.url === page.url && !page.selection) page.selection = chosen.text;
  if (state.config.picture !== false) {
    // The browser pictures whichever tab is in front of the window: take it
    // only while that is this document, and keep it only if it still was after.
    const before = await sameDocument(tab, page);
    const shot = before?.active ? await capture(before) : '';
    const after = shot ? await sameDocument(tab, page) : null;
    if (shot && after?.active) page.shot = shot;
  }
  tab.doc = page.doc; // which document this was, for a last check before anything is sent
  delete page.doc;
  return page;
}

/** Is `tab` (as it was when the message was written) still the tab beside the panel, on the same page? */
async function unchanged(tab) {
  if (!tab) return true;
  if (state.tab?.id !== tab.id) return false;
  const now = await chrome.tabs.get(tab.id).catch(() => null);
  if (!now || now.windowId !== tab.windowId) return false;
  const seen = tab.canRead ? await inject(tab.id, () => ({ url: location.href, doc: performance.timeOrigin })) : null;
  if (seen) return seen.url === tab.url && (!tab.doc || seen.doc === tab.doc);
  return !now.url || !tab.url || now.url === tab.url;
}

// ---------------------------------------------------------------------------
// Drawing
// ---------------------------------------------------------------------------

function banner(text, tone = '', actions = []) {
  const el = $('banner');
  if (!text) {
    el.classList.add('hidden');
    el.replaceChildren();
    return;
  }
  el.className = `banner ${tone}`;
  const p = document.createElement('p');
  p.textContent = text;
  el.replaceChildren(p);
  if (actions.length) {
    const row = document.createElement('div');
    row.className = 'row';
    for (const [label, fn, primary] of actions) {
      const b = document.createElement('button');
      b.textContent = label;
      if (primary) b.className = 'primary';
      b.onclick = fn;
      row.append(b);
    }
    el.append(row);
  }
}

function openSettings() {
  chrome.runtime.openOptionsPage();
}

function emptyState() {
  const box = $('messages');
  if (box.children.length) return;
  const wrap = document.createElement('div');
  wrap.className = 'empty';
  wrap.innerHTML = '<h2>Ask about this page</h2><div>Your agent reads the page you are on and answers here. Nothing is read until you ask.</div>';
  const starters = document.createElement('div');
  starters.className = 'starters';
  for (const text of ['Summarize this page', 'What are the key points?', 'Explain this simply']) {
    const b = document.createElement('button');
    b.textContent = text;
    b.onclick = () => submit(text);
    starters.append(b);
  }
  wrap.append(starters);
  box.append(wrap);
}

function addMessage(kind, text, page) {
  const box = $('messages');
  box.querySelector('.empty')?.remove();
  const el = document.createElement('div');
  el.className = `msg ${kind}`;
  if (kind === 'agent') el.innerHTML = renderMarkdown(text);
  else el.textContent = text;
  if (page) {
    const tag = document.createElement('div');
    tag.className = 'pagetag';
    tag.innerHTML = '<svg viewBox="0 0 24 24"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/></svg>'
      + `<span>${escapeHtml(page.title || hostOf(page.url) || 'Page')}${page.selection ? ' (selection)' : ''}</span>`;
    el.append(tag);
  }
  box.append(el);
  box.scrollTop = box.scrollHeight;
  return el;
}

function setBusy(busy) {
  state.busy = busy;
  $('go').textContent = busy ? 'Stop' : 'Ask';
  $('go').classList.toggle('primary', !busy);
  $('agent').disabled = busy;
  $('new').disabled = busy;
}

function fill(select, items, chosen, empty) {
  select.replaceChildren();
  if (!items.length) {
    const o = document.createElement('option');
    o.value = '';
    o.textContent = empty;
    select.append(o);
  }
  for (const item of items) {
    const o = document.createElement('option');
    o.value = String(item.id);
    o.textContent = nameOf(item);
    select.append(o);
  }
  if (chosen && items.some((i) => String(i.id) === String(chosen))) select.value = String(chosen);
}

// ---------------------------------------------------------------------------
// Asking
// ---------------------------------------------------------------------------

function explain(error) {
  if (error.code === 'not_linked' || error.status === 401) {
    showUnlinked();
    return 'This browser is not linked any more.';
  }
  if (error.code === 'paused') return 'This browser is paused. Turn it back on in settings.';
  return error.message || 'Something went wrong.';
}

function openChat() {
  if (state.sessionId) chrome.tabs.create({ url: webLink(state.config.server, { session_id: state.sessionId }) });
}

/** End the turn on the server. Closing the stream alone would leave it running. */
function stopTurn() {
  state.stopWanted = true;
  if (!state.turnStarted) return; // asked for as soon as the server says which chat it is
  const listening = state.abort;
  stop(state.sessionId).catch(() => {}).finally(() => setTimeout(() => listening?.abort(), 3000));
}

async function submit(text) {
  if (state.busy) return;
  // Before anything is awaited: a second Enter or click must find the panel busy.
  setBusy(true);
  state.stopWanted = false;
  state.turnStarted = false;
  const message = String(text ?? $('input').value).trim();
  // The tab this message is about, taken once: the page that is read, the tab the agent is
  // let into and the site it is allowed are all this one, whatever comes to the front meanwhile.
  const tab = state.tab ? { ...state.tab } : null;
  let page = null;
  let reply = null;
  let asked = null;
  let delivered = false; // the server took the message (and the page with it)
  let stopped = false;
  let waiting = false;
  let raw = '';           // the reply as it came, thinking and all
  let textSoFar = '';
  try {
    const agentId = $('agent').value;
    if (!agentId) {
      banner('You have no agents yet. Make one in Cognitrix first.', 'warn');
      return;
    }
    let why = await mayShare(null);
    if (why) {
      refuse(why);
      return;
    }
    if (state.include && state.config.page !== false && tab?.canRead) page = await readCurrent(tab);
    if ((!message && !page) || state.stopWanted) return;
    // Reading takes a moment: pause, "Ask about pages" or the picture may have been switched off meanwhile.
    why = await mayShare(page);
    if (why) {
      page = null;
      refuse(why);
      return;
    }
    const actTab = tab && !actProblem(tab) ? tab : null;
    if ((page || actTab) && !(await unchanged(tab))) throw new Moved();
    banner('');
    $('input').value = '';
    grow();
    asked = addMessage('user', message || 'Summarize this page', page);
    reply = addMessage('agent', '');
    reply.classList.add('dots');
    state.abort = new AbortController();
    // The tab the panel sat beside is the agent's to work in, from this message on. It is
    // shared when the server says which chat the message started, never before: a message
    // that fails shares nothing, and no other chat can pick the tab up.
    await ask({ agent_id: agentId, message, page: page || undefined, session_id: state.sessionId || undefined,
      project_id: state.sessionId ? undefined : state.config.projectId || undefined,
      act_on: actTab ? originOf(actTab.url) : undefined }, // only the site is needed, not the whole address
    (event, data) => {
      if (event === 'start') {
        delivered = true;
        state.turnStarted = true;
        state.sessionId = String(data.session_id || state.sessionId);
        if (actTab && state.sessionId) chrome.runtime.sendMessage({ type: 'share-tab', tabId: actTab.id, on: true, chat: state.sessionId }).catch(() => {});
        // The chat had been set to work on another computer in Cognitrix: say that asking here changed it.
        if (data.moved) banner('This chat now works in this browser again. Pick its usual computer in Cognitrix to change that.', '');
        $('open').disabled = !state.sessionId;
        if (state.stopWanted) stopTurn();
      } else if (event === 'chunk') {
        if (waiting) banner(''); // it was answered: the turn is moving again
        waiting = false;
        raw += String(data.content || '');
        textSoFar = withoutThinking(raw);
        if (!textSoFar) return;
        reply.classList.remove('dots');
        reply.innerHTML = renderMarkdown(textSoFar);
        $('messages').scrollTop = $('messages').scrollHeight;
      } else if (event === 'waiting') {
        waiting = Boolean(data.on);
        if (data.on) {
          banner(data.on === 'approval' ? 'The agent needs your OK before it goes on. Answer in Cognitrix.'
            : 'The agent has a question for you. Answer it in Cognitrix.', 'warn', [['Open in Cognitrix', openChat, true]]);
        } else banner('');
      } else if (event === 'stopped') {
        stopped = true;
      } else if (event === 'error') {
        throw new Error(String(data.detail || 'The agent could not finish.'));
      }
    }, state.abort.signal);
    if (waiting) banner('');
    if (!textSoFar) reply.textContent = stopped ? 'Stopped.' : '(No reply)';
  } catch (error) {
    if (error instanceof Moved) {
      await lookAtTab();
      banner(MOVED, 'warn');
    } else if (!reply) {
      banner(explain(error), 'warn');
    } else if (error?.name === 'AbortError') {
      if (!textSoFar) reply.textContent = 'Stopped.';
    } else if (delivered && !(error instanceof ApiError) && error?.name === 'TypeError') {
      // The connection dropped; the turn itself goes on.
      banner('Lost the connection to Cognitrix. The agent is still working on this: open the chat to see its reply.',
        'warn', [['Open in Cognitrix', openChat, true]]);
      if (!textSoFar) reply.remove();
    } else {
      reply.className = 'msg error';
      reply.textContent = explain(error);
    }
  } finally {
    reply?.classList.remove('dots');
    if (delivered) {
      // The page went with this message; later ones in the same chat don't need it again.
      if (page) state.include = false;
      state.selection = null;
    } else if (asked) {
      // Nothing was taken: the question, the page and the selection stay for another try.
      asked.remove();
      if (!$('input').value) $('input').value = message;
      grow();
    }
    state.abort = null;
    setBusy(false);
    drawChip();
    $('open').disabled = !state.sessionId;
  }
}

function newChat() {
  state.sessionId = '';
  state.include = true;
  state.selection = null;
  $('messages').replaceChildren();
  $('open').disabled = true;
  emptyState();
  drawChip();
}

function grow() {
  const input = $('input');
  input.style.height = 'auto';
  input.style.height = `${Math.min(input.scrollHeight, 160)}px`;
}

// ---------------------------------------------------------------------------
// Send to
// ---------------------------------------------------------------------------

async function openSend(intent) {
  let why = await mayShare({});
  if (why) {
    refuse(why);
    return;
  }
  let page = null;
  if (intent?.linkOnly) page = { url: intent.url, title: intent.title || intent.url, text: '', selection: '' };
  else {
    try {
      page = (await readCurrent()) || (state.tab?.url ? { url: state.tab.url, title: state.tab.title, text: '', selection: '' } : null);
    } catch (error) {
      if (!(error instanceof Moved)) throw error;
      await lookAtTab();
      banner(MOVED, 'warn');
      return;
    }
  }
  if (!page || !/^https?:\/\//i.test(page.url || '')) {
    explainSharing();
    return;
  }
  why = await mayShare(page);
  if (why) {
    refuse(why);
    return;
  }
  state.sendPage = page;
  $('send-page').textContent = page.title || page.url;
  $('send-note').value = '';
  $('send-error').classList.add('hidden');
  drawSend();
  $('send-dialog').showModal();
}

function dropSend() {
  state.sendPage = null;
  if ($('send-dialog').open) $('send-dialog').close();
}

function drawSend() {
  const kind = $('send-kind').value || 'agent';
  // Said from what will actually be sent, for where it is going.
  $('send-what').textContent = whatIsSent(kind, state.sendPage);
  const target = targetOf(kind);
  $('send-agent-row').classList.toggle('hidden', kind === 'knowledge' || kind === 'chat');
  $('send-note-row').classList.toggle('hidden', kind === 'knowledge');
  $('send-target-row').classList.toggle('hidden', !target);
  if (target) {
    $('send-target-label').textContent = target.label;
    fill($('send-target'), state.data[target.list], kind === 'project' ? state.config.projectId : '', `No ${target.label.toLowerCase()}s yet`);
  }
}

async function submitSend(event) {
  event.preventDefault();
  if ($('send-go').disabled || !state.sendPage) return;
  $('send-go').disabled = true;
  const kind = $('send-kind').value;
  // The dialog may have been open a while: the choices as they are now decide.
  const why = await mayShare(state.sendPage);
  if (why) {
    $('send-go').disabled = false;
    dropSend();
    refuse(why);
    return;
  }
  drawSend();
  const made = sendBody({ kind, page: state.sendPage, note: $('send-note').value, agentId: $('send-agent').value,
    targetId: $('send-target').value, chats: state.data.chats });
  const error = $('send-error');
  if (made.error) {
    error.textContent = made.error;
    error.classList.remove('hidden');
    $('send-go').disabled = false;
    return;
  }
  try {
    const result = await send(made.body);
    dropSend();
    const link = webLink(state.config.server, result);
    banner(doneText(kind), '', link ? [['Open in Cognitrix', () => chrome.tabs.create({ url: link })]] : []);
  } catch (err) {
    error.textContent = explain(err);
    error.classList.remove('hidden');
  } finally {
    $('send-go').disabled = false;
  }
}

// ---------------------------------------------------------------------------
// Starting up
// ---------------------------------------------------------------------------

function showUnlinked() {
  $('bottom').classList.add('hidden');
  $('messages').replaceChildren();
  for (const id of ['agent', 'new', 'sendto', 'open']) $(id).disabled = true;
  banner('Link this browser to your Cognitrix account to ask your agents about the pages you are on.', '',
    [['Link this browser', openSettings, true]]);
}

async function start() {
  state.config = await load();
  if (!linked(state.config)) {
    showUnlinked();
    return;
  }
  $('bottom').classList.remove('hidden');
  for (const id of ['agent', 'new', 'sendto']) $(id).disabled = false;
  $('open').disabled = !state.sessionId;
  banner(state.config.paused ? PAUSED : '', 'warn', [['Settings', openSettings]]);
  emptyState();
  // The background worker holds the connection; it stays up while this panel is open.
  state.port ??= openPort();
  try {
    state.data = await lists();
  } catch (error) {
    banner(explain(error), 'warn', [['Settings', openSettings]]);
    return;
  }
  fill($('agent'), state.data.agents, state.config.agentId, 'No agents yet');
  fill($('send-agent'), state.data.agents, state.config.agentId, 'No agents yet');
  await handleIntent();
}

async function handleIntent() {
  // Every window's panel hears of a request; only the one in the window it was made in takes it.
  const here = pinned ? null : (await chrome.windows.getCurrent().catch(() => null))?.id ?? null;
  const intent = await takeIntent((asked) => (pinned
    ? asked.tabId == null || asked.tabId === pinned
    : asked.windowId == null || here == null || asked.windowId === here));
  await lookAtTab(intent);
  if (!intent || !linked(state.config)) return;
  // It was asked on one tab and page. If something else is in front by now, it is not about that.
  const tab = state.tab;
  const onIt = Boolean(tab) && intent.tabId === tab.id && (!intent.url || !tab.url || intent.url === tab.url);
  if (!intent.linkOnly && intent.tabId != null && !onIt) {
    if (intent.kind === 'send' || intent.selection) banner(MOVED, 'warn');
    return;
  }
  if (intent.kind === 'send') await openSend(intent);
  else if (intent.selection && tab) {
    state.selection = { text: intent.selection, tabId: tab.id, url: tab.url };
    state.include = true;
    drawChip();
    $('input').focus();
  } else {
    state.include = true;
    drawChip();
    $('input').focus();
  }
}

$('send-kind').append(...KINDS.map((k) => Object.assign(document.createElement('option'), { value: k.id, textContent: k.label })));
$('send-kind').onchange = drawSend;
$('send-form').onsubmit = submitSend;
$('send-cancel').onclick = dropSend;
$('send-dialog').addEventListener('close', () => {
  state.sendPage = null; // nothing read from a page is kept once the dialog is gone
});
// ---------------------------------------------------------------------------
// Teach a task: the person shows it once in the tab; a skill is written from it
// ---------------------------------------------------------------------------

function teachBanner() {
  const n = state.teach.steps.filter((step) => step.kind !== 'window_opened').length;
  banner(`Recording what you do in this tab${n ? ` (${n} step${n === 1 ? '' : 's'} so far)` : ''}. Do the task once, then press Done. `
    + 'Passwords and card numbers are never recorded.', 'warn', [['Done', finishTeach, true], ['Cancel', cancelTeach]]);
}

const startRecorder = (tabId, teach) => inject(tabId, record, [SENSITIVE.source, teach.id], true);

let teachStarting = false;

async function startTeach() {
  if (state.teach || state.busy || teachStarting) return;
  teachStarting = true;
  try {
    await beginTeach();
  } finally {
    teachStarting = false;
  }
}

async function beginTeach() {
  const tab = state.tab;
  if (!tab?.canRead) {
    banner('To teach a task, share this tab first: click the Cognitrix button in the toolbar while you are on it.', 'warn');
    return;
  }
  if (state.config?.paused) {
    banner(PAUSED, 'warn', [['Settings', openSettings]]);
    return;
  }
  // The recording belongs to the link it was started under: what it gathers goes there only.
  const saved = await load();
  const teach = { id: `${Date.now()}-${Math.random().toString(36).slice(2)}`, tabId: tab.id,
    link: { server: saved.server || '', deviceToken: saved.deviceToken || '' }, steps: [], doc: '', opened: null };
  const doc = await startRecorder(tab.id, teach);
  if (!doc) {
    banner('This page cannot be recorded.', 'warn');
    return;
  }
  if (state.teach) return;
  pageOpened(teach, doc, hostOf(tab.url), tab.title || '');
  teach.url = tab.url || '';
  teach.urlDoc = doc;
  state.teach = teach;
  teachBanner();
}

/** Stop recording and forget what was recorded (Cancel, Pause, the browser unlinked or linked anew). */
async function cancelTeach() {
  const teach = state.teach;
  state.teach = null; // first, so nothing still on its way is added or sent
  if ($('teach-dialog').open) $('teach-dialog').close();
  banner('');
  if (teach) await inject(teach.tabId, stopRecording, [true]);
}

async function finishTeach() {
  const teach = state.teach;
  if (!teach || teach.stopping) return;
  // From here the recorder is not put into a page again: a retry queued by a page that was
  // loading would switch it back on under the flush below.
  teach.stopping = true;
  await inject(teach.tabId, stopRecording, [false]);
  await new Promise((resolve) => setTimeout(resolve, 200)); // what was typed last is told on stopping
  if (state.teach !== teach) return;
  teach.done = true; // nothing more is added
  banner('');
  const steps = teach.steps;
  if (!steps.some((step) => step.kind !== 'window_opened')) {
    state.teach = null;
    banner('Nothing was recorded. Press the record button and do the task in the tab.', 'warn');
    return;
  }
  // Every step that will be sent is listed, so nothing goes that was not shown.
  const list = $('teach-steps');
  list.textContent = '';
  const count = document.createElement('div');
  count.textContent = `${steps.length} step${steps.length === 1 ? '' : 's'} recorded. All of them are sent to write the skill:`;
  const lines = document.createElement('ol');
  for (const step of steps) {
    const text = stepText(step);
    if (!text) continue;
    const item = document.createElement('li');
    item.textContent = text;
    lines.append(item);
  }
  list.append(count, lines);
  $('teach-ask').classList.remove('hidden');
  $('teach-draft').classList.add('hidden');
  $('teach-error').classList.add('hidden');
  $('teach-title').value = '';
  $('teach-note').value = '';
  $('teach-go').textContent = 'Write the skill';
  $('teach-go').disabled = false;
  $('teach-dialog').showModal();
}

function teachError(error) {
  $('teach-error').textContent = explain(error);
  $('teach-error').classList.remove('hidden');
}

$('teach').onclick = startTeach;
$('teach-cancel').onclick = () => $('teach-dialog').close();
$('teach-dialog').addEventListener('close', () => {
  state.teach = null; // what was recorded is not kept once the dialog is gone
});
$('teach-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const teach = state.teach;
  if (!teach) return;
  // An answer only counts for the recording it was asked for, while its dialog is still open
  // and the browser is still linked as it was: a late one must not fill in the next recording.
  const current = () => state.teach === teach && $('teach-dialog').open
    && (state.config?.deviceToken || '') === teach.link.deviceToken && (state.config?.server || '') === teach.link.server
    && !state.config?.paused;
  $('teach-error').classList.add('hidden');
  $('teach-go').disabled = true;
  try {
    if ($('teach-draft').classList.contains('hidden')) {
      // First press: a model writes the skill from the steps. Nothing is saved yet.
      const draft = await json('/browser/teach/draft', { method: 'POST', link: teach.link, body: {
        steps: teach.steps, title: $('teach-title').value.trim(), note: $('teach-note').value.trim(),
        agent_id: $('agent').value || undefined } });
      if (!current()) return;
      $('teach-name').value = draft.name || '';
      $('teach-description').value = draft.description || '';
      $('teach-body').value = draft.body || '';
      $('teach-ask').classList.add('hidden');
      $('teach-draft').classList.remove('hidden');
      $('teach-go').textContent = 'Save skill';
    } else {
      const name = $('teach-name').value.trim();
      await json('/skills/mine', { method: 'POST', link: teach.link, body: {
        name, description: $('teach-description').value.trim(), body: $('teach-body').value } });
      if (!current()) return;
      $('teach-dialog').close();
      banner(`Saved the skill "${name}". Your agents can use it from now on; edit it under Skills in Cognitrix.`, '');
    }
  } catch (error) {
    if (current()) teachError(error);
  } finally {
    if (state.teach === teach) $('teach-go').disabled = false;
  }
});
chrome.runtime.onMessage.addListener((message, sender) => {
  const teach = state.teach;
  if (message?.type !== 'teach-step' || !teach || teach.done || sender.tab?.id !== teach.tabId) return;
  if (state.config?.paused) return; // paused: nothing is taken in
  takeStep(teach, message.step);
  if (!$('teach-dialog').open) teachBanner();
});

$('settings').onclick = openSettings;
$('new').onclick = newChat;
$('sendto').onclick = () => openSend(null);
$('open').onclick = openChat;
$('go').onclick = () => (state.busy ? stopTurn() : submit());
$('agent').onchange = async () => {
  await save({ agentId: $('agent').value });
  newChat();
};
$('input').oninput = grow;
$('input').onkeydown = (event) => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    submit();
  }
};

chrome.tabs.onActivated.addListener(() => lookAtTab());
chrome.tabs.onUpdated.addListener(async (tabId, change, tab) => {
  // While a task is being taught, a new page in that tab is recorded too. The recorder goes in
  // as soon as the new page is there (not when it has finished loading: a page can be used
  // long before its last picture arrives), and again a few times in case that was too early.
  const teach = state.teach;
  if (!teach || tabId !== teach.tabId || teach.done || teach.stopping) return;
  if (change.status === 'loading') teach.loading = true;
  else if (change.status === 'complete') teach.loading = false;
  // A page that moved on by itself names itself a moment later.
  if (change.title && !teach.loading && teach.route && teach.route === teach.opened) teach.route.window = change.title;
  if (change.url && !teach.loading) {
    // The address changed without the page loading anew (a single-page app moved on): the
    // same document, so the recorder is still there, but a new page to the person.
    if (change.url !== teach.url) {
      routeOpened(teach, hostOf(change.url), tab.title || '');
      teach.route = teach.opened;
    }
    teach.url = change.url;
    const marker = teach.route;
    setTimeout(async () => {
      // Such a page sets its title a moment after its address.
      const now = await chrome.tabs.get(tabId).catch(() => null);
      if (state.teach === teach && !teach.done && teach.opened === marker && marker && now?.title) marker.window = now.title;
      if (state.teach === teach && !$('teach-dialog').open) teachBanner();
    }, 400);
    return;
  }
  if (change.status === 'loading' || change.url) {
    for (const wait of [0, 150, 400, 1000]) {
      setTimeout(() => {
        if (state.teach === teach && !teach.done && !teach.stopping) startRecorder(tabId, teach);
      }, wait);
    }
    return;
  }
  if (change.status !== 'complete') return;
  const doc = await startRecorder(tabId, teach);
  if (doc) {
    if (state.teach === teach && !teach.done) {
      // The same document at another address: the page moved on by itself (some browsers
      // report that like a load). Otherwise a page that is listed already if something was
      // done on it while it loaded; then this only adds its title.
      const moved = doc === teach.urlDoc && teach.url && tab.url && tab.url !== teach.url;
      if (moved) routeOpened(teach, hostOf(tab.url), tab.title || '');
      else pageOpened(teach, doc, hostOf(tab.url || ''), tab.title || '');
      teach.url = tab.url || '';
      teach.urlDoc = doc;
      teach.route = moved ? teach.opened : null; // its title may come a moment later
    }
  } else if (state.teach === teach) {
    banner('This page cannot be recorded. Go back to a page you shared, or press Done.', 'warn', [['Done', finishTeach, true], ['Cancel', cancelTeach]]);
  }
});
chrome.tabs.onUpdated.addListener((tabId, change) => {
  if (state.tab && tabId === state.tab.id && (change.status === 'complete' || change.title || change.url)) lookAtTab();
});
chrome.storage.session.onChanged.addListener((changes) => {
  if (changes.intent?.newValue) handleIntent();
  if (changes.recordings) drawRecording(changes.recordings.newValue);
});

// While a run or chat is recorded, the agent's tabs are being filmed: say so, with a Stop.
function drawRecording(recordings) {
  $('recbar').classList.toggle('hidden', !(Array.isArray(recordings) && recordings.length));
}
chrome.storage.session.get('recordings').then(({ recordings }) => drawRecording(recordings)).catch(() => {});
$('rec-stop').onclick = () => {
  chrome.runtime.sendMessage({ type: 'rec-person-stop' }).catch(() => {});
  drawRecording([]);
};
onChange(async (changes) => {
  const before = linked(state.config || {});
  state.config = await load();
  // Paused, sharing switched off, unlinked or linked anew: a recording stops and what it
  // held is dropped, with any draft asked for it. It was made under the old state.
  // Only a change that is one of those: with page reading already off, a change of some other
  // preference (the picture, say) is no reason to throw a demonstration away.
  const relinked = 'deviceToken' in changes || 'server' in changes;
  const ended = relinked || ('paused' in changes && state.config.paused) || ('page' in changes && state.config.page === false);
  if (state.teach && ended) {
    await cancelTeach();
    if (state.config.paused && !('deviceToken' in changes || 'server' in changes)) banner(PAUSED, 'warn', [['Settings', openSettings]]);
  }
  if ('deviceToken' in changes || 'server' in changes) {
    if (linked(state.config) !== before || 'deviceToken' in changes) {
      newChat();
      await start();
    }
    return;
  }
  if ('page' in changes || 'paused' in changes || 'picture' in changes) {
    // A page already read for the Send dialog goes when sharing is switched off; its picture goes with the picture switch.
    if (state.sendPage) {
      if (state.config.paused || state.config.page === false) dropSend();
      else if (state.config.picture === false) {
        delete state.sendPage.shot;
        drawSend();
      }
    }
    if ('picture' in changes && !('page' in changes || 'paused' in changes)) return;
    banner(state.config.paused ? PAUSED : '', 'warn', [['Settings', openSettings]]);
    drawChip();
  }
});

function openPort() {
  const port = chrome.runtime.connect({ name: 'panel' });
  port.onDisconnect.addListener(() => {
    // The worker restarted: connect again so it knows a panel is open.
    state.port = null;
    setTimeout(() => {
      if (linked(state.config || {})) state.port ??= openPort();
    }, 1000);
  });
  return port;
}

start();
