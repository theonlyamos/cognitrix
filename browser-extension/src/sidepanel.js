// The side panel: ask an agent about the page you are on, and send pages on.

import { ask, lists, send } from './lib/api.js';
import { escapeHtml, renderMarkdown } from './lib/markdown.js';
import { MAX_TEXT, readPage } from './lib/page.js';
import { capture } from './lib/shot.js';
import { KINDS, doneText, nameOf, sendBody, targetOf, webLink } from './lib/send.js';
import { hostOf, originPattern, readable } from './lib/server.js';
import { keepConnected } from './lib/socket.js';
import { linked, load, onChange, save, takeIntent } from './lib/store.js';

const $ = (id) => document.getElementById(id);
const version = chrome.runtime.getManifest().version;

const state = {
  config: null,
  data: { agents: [], chats: [], projects: [], collections: [] },
  tab: null,            // { id, url, title, canRead }
  include: true,        // send the page with the next message
  selection: '',        // from the right-click menu
  sessionId: '',
  busy: false,
  abort: null,
  connection: null,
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

async function inject(tabId, func, args = []) {
  try {
    const [out] = await chrome.scripting.executeScript({ target: { tabId }, func, args });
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
  $('input').placeholder = pageOn && tab?.canRead && state.include ? 'Ask about this page' : 'Ask anything';
  $('sendto').disabled = !pageOn || !tab || !(tab.canRead || tab.url);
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

function explainSharing() {
  banner('To share this tab, click the Cognitrix button in the toolbar while you are on it. '
    + 'To stop being asked, turn on "Read pages on any site" in settings.', 'warn', [['Settings', openSettings]]);
}

async function readCurrent() {
  const tab = state.tab;
  if (!tab || state.config?.page === false) return null;
  const page = await inject(tab.id, readPage, [MAX_TEXT]);
  if (!page) return null;
  if (state.selection && !page.selection) page.selection = state.selection;
  if (state.config.picture !== false) {
    // The tab may have changed since the chip was drawn: only picture the one that was read.
    const now = await chrome.tabs.get(tab.id).catch(() => null);
    const shot = now && (!now.url || now.url === page.url) ? await capture(now) : '';
    if (shot) page.shot = shot;
  }
  return page;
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

async function submit(text) {
  if (state.busy) return;
  const agentId = $('agent').value;
  const message = String(text ?? $('input').value).trim();
  if (!agentId) {
    banner('You have no agents yet. Make one in Cognitrix first.', 'warn');
    return;
  }
  const wantsPage = state.include && state.config.page !== false && state.tab?.canRead;
  const page = wantsPage ? await readCurrent() : null;
  if (!message && !page) return;
  banner('');
  $('input').value = '';
  grow();
  addMessage('user', message || 'Summarize this page', page);
  const reply = addMessage('agent', '');
  reply.classList.add('dots');
  setBusy(true);
  state.abort = new AbortController();
  let textSoFar = '';
  try {
    await ask({ agent_id: agentId, message, page: page || undefined, session_id: state.sessionId || undefined,
      project_id: state.sessionId ? undefined : state.config.projectId || undefined },
    (event, data) => {
      if (event === 'chunk') {
        textSoFar += String(data.content || '');
        reply.classList.remove('dots');
        reply.innerHTML = renderMarkdown(textSoFar);
        $('messages').scrollTop = $('messages').scrollHeight;
      } else if (event === 'done') {
        state.sessionId = String(data.session_id || state.sessionId);
      } else if (event === 'error') {
        throw new Error(String(data.detail || 'The agent could not finish.'));
      }
    }, state.abort.signal);
    if (!textSoFar) reply.textContent = '(No reply)';
  } catch (error) {
    if (error?.name === 'AbortError') {
      if (!textSoFar) reply.textContent = 'Stopped.';
    } else {
      reply.className = 'msg error';
      reply.textContent = explain(error);
    }
  } finally {
    reply.classList.remove('dots');
    // The page went with this message; later ones in the same chat don't need it again.
    if (page) state.include = false;
    state.selection = '';
    setBusy(false);
    drawChip();
    $('open').disabled = !state.sessionId;
  }
}

function newChat() {
  state.sessionId = '';
  state.include = true;
  state.selection = '';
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
  if (!linked(state.config)) return;
  let page = null;
  if (intent?.linkOnly) page = { url: intent.url, title: intent.title || intent.url, text: '', selection: '' };
  else page = (await readCurrent()) || (state.tab?.url ? { url: state.tab.url, title: state.tab.title, text: '', selection: '' } : null);
  if (!page || !/^https?:\/\//i.test(page.url || '')) {
    explainSharing();
    return;
  }
  state.sendPage = page;
  $('send-page').textContent = `${page.title || page.url}${page.text ? '' : ' (address only)'}`;
  $('send-note').value = '';
  $('send-error').classList.add('hidden');
  drawSend();
  $('send-dialog').showModal();
}

function drawSend() {
  const kind = $('send-kind').value || 'agent';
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
  const kind = $('send-kind').value;
  const made = sendBody({ kind, page: state.sendPage, note: $('send-note').value, agentId: $('send-agent').value,
    targetId: $('send-target').value, chats: state.data.chats });
  const error = $('send-error');
  if (made.error) {
    error.textContent = made.error;
    error.classList.remove('hidden');
    return;
  }
  $('send-go').disabled = true;
  try {
    const result = await send(made.body);
    $('send-dialog').close();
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
  state.connection?.close();
  state.connection = null;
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
  banner(state.config.paused ? 'This browser is paused. Nothing is shared until you turn it back on in settings.' : '',
    'warn', [['Settings', openSettings]]);
  emptyState();
  state.connection ??= keepConnected({ version, onGone: showUnlinked });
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
  const intent = await takeIntent();
  await lookAtTab(intent);
  if (!intent || !linked(state.config)) return;
  if (intent.kind === 'send') await openSend(intent);
  else if (intent.selection) {
    state.selection = intent.selection;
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
$('send-cancel').onclick = () => $('send-dialog').close();
$('settings').onclick = openSettings;
$('new').onclick = newChat;
$('sendto').onclick = () => openSend(null);
$('open').onclick = () => state.sessionId && chrome.tabs.create({ url: webLink(state.config.server, { session_id: state.sessionId }) });
$('go').onclick = () => (state.busy ? state.abort?.abort() : submit());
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
chrome.tabs.onUpdated.addListener((tabId, change) => {
  if (state.tab && tabId === state.tab.id && (change.status === 'complete' || change.title)) lookAtTab();
});
chrome.storage.session.onChanged.addListener((changes) => {
  if (changes.intent?.newValue) handleIntent();
});
onChange(async (changes) => {
  const before = linked(state.config || {});
  state.config = await load();
  if ('deviceToken' in changes || 'server' in changes) {
    if (linked(state.config) !== before || 'deviceToken' in changes) {
      state.connection?.close();
      state.connection = null;
      newChat();
      await start();
    }
    return;
  }
  if ('page' in changes || 'paused' in changes) {
    await state.connection?.state();
    banner(state.config.paused ? 'This browser is paused. Nothing is shared until you turn it back on in settings.' : '',
      'warn', [['Settings', openSettings]]);
    drawChip();
  }
});

start();
