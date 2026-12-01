// The settings page: the server, linking, and what this browser shares.

import { ApiError, link, unlink } from './lib/api.js';
import { codeProblem, makeCodeInTab } from './lib/link.js';
import { browserName, normalizeServer, originPattern } from './lib/server.js';
import { linked, load, onChange, save } from './lib/store.js';

const $ = (id) => document.getElementById(id);
const ALL_SITES = { origins: ['https://*/*', 'http://*/*'] };
const version = chrome.runtime.getManifest().version;

function note(id, text, tone = '') {
  const el = $(id);
  el.textContent = text || '';
  el.className = `note ${tone}${text ? '' : ' hidden'}`;
}

async function cognitrixTab(server) {
  const tabs = await chrome.tabs.query({ url: originPattern(server) }).catch(() => []);
  return tabs[0] || null;
}

async function draw() {
  const config = await load();
  const isLinked = linked(config);
  $('linked-card').classList.toggle('hidden', !isLinked);
  $('link-card').classList.toggle('hidden', isLinked);
  $('switches').classList.toggle('hidden', !isLinked);
  if (isLinked) {
    $('linked-title').textContent = `Linked${config.account ? ` to ${config.account}` : ''}`;
    $('linked-sub').textContent = `${config.name || 'This browser'} · ${config.server}`;
  } else if (document.activeElement !== $('server')) {
    $('server').value = config.server || '';
  }
  $('page').checked = config.page !== false;
  $('paused').checked = Boolean(config.paused);
  $('picture').checked = config.picture !== false;
  $('anysite').checked = await chrome.permissions.contains(ALL_SITES).catch(() => false);
}

/** The typed server, allowed to be reached. Asked from a click so the browser can prompt. */
async function serverFromField() {
  const server = normalizeServer($('server').value);
  if (!server) {
    note('link-note', 'Type your Cognitrix address first, like cognitrix.example.com.', 'bad');
    return '';
  }
  const ok = await chrome.permissions.request({ origins: [originPattern(server)] }).catch(() => false);
  if (!ok) {
    note('link-note', 'The extension needs your permission to reach that address.', 'bad');
    return '';
  }
  await save({ server });
  return server;
}

async function linkWith(server, code) {
  note('link-note', 'Linking…');
  try {
    await link(server, code, browserName(navigator), browserName(navigator), version);
    $('code').value = '';
    note('link-note', '');
    note('linked-note', 'Linked. Click the Cognitrix button in the toolbar on any page to ask about it.', 'good');
  } catch (error) {
    note('link-note', error instanceof ApiError ? error.message : 'Could not link this browser.', 'bad');
  }
  await draw();
}

$('link-code').onclick = async () => {
  const server = await serverFromField();
  if (server) await linkWith(server, $('code').value);
};

$('code').onkeydown = (event) => {
  if (event.key === 'Enter') $('link-code').click();
};

$('link-tab').onclick = async () => {
  const server = await serverFromField();
  if (!server) return;
  const tab = await cognitrixTab(server);
  if (!tab) {
    note('link-note', 'Open Cognitrix in a tab of this browser first, or type a code.', 'bad');
    return;
  }
  let result = null;
  try {
    const [out] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: makeCodeInTab });
    result = out?.result ?? null;
  } catch {
    result = null;
  }
  const problem = codeProblem(result);
  if (problem) {
    note('link-note', problem, 'bad');
    return;
  }
  await linkWith(server, result.code);
};

$('server').onchange = async () => {
  const server = normalizeServer($('server').value);
  if (server) await save({ server });
};

$('unlink').onclick = async () => {
  $('unlink').disabled = true;
  await unlink();
  $('unlink').disabled = false;
  note('link-note', 'Unlinked. This browser is signed out of your account.', 'good');
  await draw();
};

$('open-app').onclick = async () => {
  const { server } = await load();
  if (server) chrome.tabs.create({ url: server });
};

$('page').onchange = () => save({ page: $('page').checked });
$('paused').onchange = () => save({ paused: $('paused').checked });
$('picture').onchange = () => save({ picture: $('picture').checked });
$('anysite').onchange = async () => {
  if ($('anysite').checked) {
    const ok = await chrome.permissions.request(ALL_SITES).catch(() => false);
    $('anysite').checked = Boolean(ok);
  } else {
    // Keep reaching the server itself.
    const { server } = await load();
    await chrome.permissions.remove(ALL_SITES).catch(() => false);
    if (server) await chrome.permissions.request({ origins: [originPattern(server)] }).catch(() => false);
  }
};

onChange(draw);
chrome.permissions.onAdded.addListener(draw);
chrome.permissions.onRemoved.addListener(draw);
draw();
