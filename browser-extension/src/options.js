// The settings page: the server, linking, and what this browser shares.

import { ApiError, forgetHere, link, unlink } from './lib/api.js';
import { codeProblem, makeCodeInTab } from './lib/link.js';
import { browserName, isPlain, normalizeServer, originPattern } from './lib/server.js';
import { cleanSite, cleanSites, neverAllowed } from './lib/sites.js';
import { linked, load, onChange, save } from './lib/store.js';

const $ = (id) => document.getElementById(id);
const ALL_SITES = { origins: ['https://*/*', 'http://*/*'] };
// What acting in tabs needs from the browser. Asked for only when the person turns it on.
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

const PLAIN = 'This address is not encrypted (http). Pages you send and your sign-in could be read by others on the '
  + 'same network. Use an https address if your server has one.';

function warnIfPlain(server) {
  note('server-note', isPlain(server) ? PLAIN : '', 'warn');
}

async function draw() {
  const config = await load();
  const isLinked = linked(config);
  $('linked-card').classList.toggle('hidden', !isLinked);
  $('link-card').classList.toggle('hidden', isLinked);
  $('switches').classList.toggle('hidden', !isLinked);
  if (isLinked) {
    $('linked-title').textContent = `Linked${config.account ? ` to ${config.account}` : ''}`;
    $('linked-sub').textContent = `${config.name || 'This browser'} · ${config.server}${isPlain(config.server) ? ' · not encrypted' : ''}`;
  } else {
    $('forget-here').classList.add('hidden');
    if (document.activeElement !== $('server')) $('server').value = config.server || '';
    warnIfPlain(normalizeServer($('server').value));
  }
  $('page').checked = config.page !== false;
  $('paused').checked = Boolean(config.paused);
  $('picture').checked = config.picture !== false;
  $('anysite').checked = await chrome.permissions.contains(ALL_SITES).catch(() => false);
  $('ask-sites').checked = config.askSites !== false;
  $('sites-box').classList.toggle('hidden', config.askSites === false || !isLinked);
  const list = $('sites');
  list.replaceChildren();
  for (const site of cleanSites(config.sites)) {
    const row = document.createElement('li');
    const name = document.createElement('span');
    name.textContent = site;
    const remove = document.createElement('button');
    remove.textContent = 'Remove';
    remove.onclick = async () => save({ sites: cleanSites((await load()).sites).filter((item) => item !== site) });
    row.append(name, remove);
    list.append(row);
  }
  if (!list.children.length) {
    const none = document.createElement('li');
    none.className = 'muted small';
    none.textContent = 'None yet.';
    list.append(none);
  }
  const scripts = $('script-sites');
  scripts.replaceChildren();
  for (const site of cleanSites(config.scriptSites)) {
    const row = document.createElement('li');
    const name = document.createElement('span');
    name.textContent = site;
    const remove = document.createElement('button');
    remove.textContent = 'Remove';
    remove.onclick = async () => save({ scriptSites: cleanSites((await load()).scriptSites).filter((item) => item !== site) });
    row.append(name, remove);
    scripts.append(row);
  }
  if (!scripts.children.length) {
    const none = document.createElement('li');
    none.className = 'muted small';
    none.textContent = 'None: page scripts are off.';
    scripts.append(none);
  }
}

/** The typed server, allowed to be reached. Asked from a click so the browser can prompt. */
async function serverFromField() {
  const server = normalizeServer($('server').value);
  if (!server) {
    note('link-note', 'Type your Cognitrix address first, like cognitrix.example.com.', 'bad');
    return '';
  }
  warnIfPlain(server);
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
  warnIfPlain(server);
  if (server) await save({ server });
};
$('server').oninput = () => warnIfPlain(normalizeServer($('server').value));

$('unlink').onclick = async () => {
  $('unlink').disabled = true;
  note('linked-note', 'Unlinking…');
  const confirmed = await unlink();
  $('unlink').disabled = false;
  if (confirmed) {
    note('linked-note', '');
    note('link-note', 'Unlinked. This browser is signed out of your account.', 'good');
  } else {
    // Not confirmed: the sign-in may still be live on the server, so say so and keep a way to finish.
    note('linked-note', 'Could not reach your Cognitrix server, so this browser is still linked there. Try again when '
      + 'the server can be reached. Or forget the link here, then end it yourself in Cognitrix under Settings, Sign-ins.', 'bad');
    $('forget-here').classList.remove('hidden');
  }
  await draw();
};

$('forget-here').onclick = async () => {
  await forgetHere();
  note('linked-note', '');
  note('link-note', 'Forgotten here. This browser may still be signed in on the server until you end it in Cognitrix '
    + 'under Settings, Sign-ins.', 'warn');
  await draw();
};

$('open-app').onclick = async () => {
  const { server } = await load();
  if (server) chrome.tabs.create({ url: server });
};

$('page').onchange = () => save({ page: $('page').checked });
$('paused').onchange = () => save({ paused: $('paused').checked });
$('picture').onchange = () => save({ picture: $('picture').checked });
$('ask-sites').onchange = () => save({ askSites: $('ask-sites').checked });
$('site-add').onclick = async () => {
  const site = cleanSite($('site-new').value);
  const config = await load();
  const never = site ? neverAllowed(`https://${site}/`, config.server) : 'Type a site like example.com.';
  if (never) {
    note('sites-note', never, 'bad');
    return;
  }
  note('sites-note', '');
  $('site-new').value = '';
  await save({ sites: cleanSites([...config.sites, site]) });
};
$('site-new').onkeydown = (event) => {
  if (event.key === 'Enter') $('site-add').click();
};
$('script-site-add').onclick = async () => {
  const site = cleanSite($('script-site-new').value);
  const config = await load();
  const never = site ? neverAllowed(`https://${site}/`, config.server) : 'Type a site like example.com.';
  if (never) {
    note('script-sites-note', never, 'bad');
    return;
  }
  note('script-sites-note', '');
  $('script-site-new').value = '';
  await save({ scriptSites: cleanSites([...(config.scriptSites || []), site]) });
};
$('script-site-new').onkeydown = (event) => {
  if (event.key === 'Enter') $('script-site-add').click();
};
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
