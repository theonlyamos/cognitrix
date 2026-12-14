// The extension's background worker. It opens the side panel from the toolbar
// button, the right-click menu and the shortcut, and hands the panel what was
// asked for. It also holds this browser's one connection to the server: while
// the browser is linked (agents can work in tabs whenever it is open), so
// an agent's calls can reach the tab driver.

import { badge, handleCall, handleMessage, isShared, recordCheck, releaseAll, setStopHandler, settingsChanged, shareTab, forgetTabs } from './driver.js';
import { keepConnected, reportOnce } from './lib/socket.js';
import * as recorder from './recorder.js';
import { linked, load, setIntent } from './lib/store.js';

const version = chrome.runtime.getManifest().version;

const MENUS = [
  { id: 'ask-page', title: 'Ask Cognitrix about this page', contexts: ['page'] },
  { id: 'send-page', title: 'Send this page to Cognitrix…', contexts: ['page'] },
  { id: 'ask-selection', title: 'Ask Cognitrix about “%s”', contexts: ['selection'] },
  { id: 'send-link', title: 'Send this link to Cognitrix…', contexts: ['link'] },
];

chrome.runtime.onInstalled.addListener(async (details) => {
  chrome.contextMenus.removeAll(() => {
    for (const menu of MENUS) chrome.contextMenus.create(menu);
  });
  if (details.reason === 'install' && !linked(await load())) chrome.runtime.openOptionsPage();
});

function openPanel(tab) {
  // Must be called before anything is awaited, or the browser refuses it.
  if (tab?.windowId !== undefined) chrome.sidePanel.open({ windowId: tab.windowId }).catch(() => {});
}

function about(tab) {
  // Which window, tab and page it was asked on: the panel checks these before it reads anything.
  return { tabId: tab?.id ?? null, windowId: tab?.windowId ?? null, url: tab?.url || '', title: tab?.title || '' };
}

chrome.action.onClicked.addListener((tab) => {
  openPanel(tab);
  setIntent({ kind: 'ask', ...about(tab) });
});

chrome.commands.onCommand.addListener((command, tab) => {
  if (command !== 'open-panel') return;
  openPanel(tab);
  setIntent({ kind: 'ask', ...about(tab) });
});

chrome.contextMenus.onClicked.addListener((info, tab) => {
  openPanel(tab);
  if (info.menuItemId === 'ask-page') setIntent({ kind: 'ask', ...about(tab) });
  else if (info.menuItemId === 'send-page') setIntent({ kind: 'send', ...about(tab) });
  else if (info.menuItemId === 'ask-selection') {
    setIntent({ kind: 'ask', ...about(tab), selection: String(info.selectionText || '').slice(0, 8000) });
  } else if (info.menuItemId === 'send-link') {
    setIntent({ kind: 'send', tabId: null, windowId: tab?.windowId ?? null, url: String(info.linkUrl || ''), title: String(info.linkUrl || ''), linkOnly: true });
  }
});

// ---------------------------------------------------------------------------
// The connection
// ---------------------------------------------------------------------------

let connection = null;
const panels = new Set();

/** Agents can act here: the browser gives the debugger. */
function canAct() {
  return Boolean(chrome.debugger);
}

async function sync() {
  const config = await load();
  const wanted = linked(config) && (panels.size > 0 || canAct(config));
  if (wanted && !connection) {
    connection = keepConnected({
      version, onCall: handleCall,
      onMessage: (message) => {
        // A chat's Stop is over when the server says it heard it, or when that turn ends.
        // A task run's Stop is for the whole run: a step ending does not answer it. It is
        // kept, and sent again, until the server says the run is cancelled or over.
        const run = String(message.session_id || '').startsWith('run:');
        if (message.type === 'stop_ack' || (message.type === 'turn_end' && !run)) heardStop(message);
        else if (message.type === 'turn_end') flushStops();
        return handleMessage(message);
      },
      onState: (on) => { if (on) flushStops(); },
      onGone: () => {
        connection = null;
        releaseAll();
      },
    });
  } else if (!wanted && connection) {
    connection.close();
    connection = null;
    await releaseAll();
  } else if (connection) {
    connection.wake();
  }
  flushStops();
}

// Stops the server has not said it heard yet (the connection was down when Stop was
// pressed, or dropped just after). They are kept with the browser session, so a worker
// that was put to sleep still has them, and sent again on every connection until the
// server answers or that chat's turn ends.
const STOP_KEEP_MS = 12 * 3600_000;
let stopsChanging = Promise.resolve();

function changeStops(fn) {
  stopsChanging = stopsChanging.then(async () => {
    const { unsentStops = [] } = await chrome.storage.session.get('unsentStops');
    const kept = fn(unsentStops.filter((stop) => Date.now() - stop.at < STOP_KEEP_MS));
    await chrome.storage.session.set({ unsentStops: kept });
    return kept;
  }).catch(() => []);
  return stopsChanging;
}

async function flushStops() {
  const stops = await changeStops((list) => list);
  for (const stop of stops) connection?.send({ type: 'stop', session_id: stop.session, turn: stop.turn });
}

function heardStop(message) {
  const session = String(message.session_id || '');
  const turn = String(message.turn || '');
  // A run's Stop names whichever step was in the tab; the answer is for the run.
  const whole = session.startsWith('run:');
  changeStops((list) => list.filter((stop) => !(stop.session === session && (whole || !turn || !stop.turn || stop.turn === turn))));
}

setStopHandler((session, turn) => {
  changeStops((list) => [...list.filter((stop) => !(stop.session === session && stop.turn === turn)), { session, turn, at: Date.now() }])
    .then(flushStops);
});

// A side panel is open for as long as its port is.
chrome.runtime.onConnect.addListener((port) => {
  if (port.name !== 'panel') return;
  panels.add(port);
  sync();
  port.onDisconnect.addListener(() => {
    panels.delete(port);
    sync();
  });
});

// Recording the agent's tabs (src/recorder.js): the page check gates frames, and the badge shows it.
recorder.setup({ checker: recordCheck, badge });
recorder.init();

// The side panel shares a tab with the agent, or takes it back. The offscreen recorder hands
// over chunks, and the panel's Stop ends a recording.
chrome.runtime.onMessage.addListener((message, sender, respond) => {
  if (sender.id !== chrome.runtime.id || !message) return false;
  if (typeof message.type === 'string' && message.type.startsWith('rec-') && message.target !== 'offscreen') {
    return recorder.onMessage(message, respond);
  }
  if (typeof message.tabId !== 'number') return false;
  if (message.type === 'share-tab') shareTab(message.tabId, Boolean(message.on), String(message.chat || '')).then(() => respond(true));
  else if (message.type === 'is-shared') isShared(message.tabId).then(respond);
  else return false;
  return true;
});

chrome.storage.onChanged.addListener(async (changes, area) => {
  if (area !== 'local') return;
  if ('deviceToken' in changes || 'server' in changes) {
    // Another link: the old connection is for the old one.
    connection?.close();
    connection = null;
    await releaseAll();
    await forgetTabs(); // tabs shared under the old link are not the new one's
    await changeStops(() => []);
    await sync();
    return;
  }
  if (!('page' in changes || 'paused' in changes)) return;
  const config = await load();
  if (config.paused || !canAct(config)) await releaseAll();
  else await settingsChanged(); // a script on a site that just lost its permission ends now
  await sync();
  // Tell the server what changed, through the open connection or a short one.
  if (connection) await connection.state();
  else await reportOnce(version);
});

// The browser may put this worker to sleep; an alarm brings the connection back.
chrome.alarms.create('keep-connected', { periodInMinutes: 1 });
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === 'keep-connected') sync();
});
chrome.runtime.onStartup.addListener(sync);
sync();
