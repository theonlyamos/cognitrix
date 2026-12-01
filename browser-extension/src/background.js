// The extension's background worker: opens the side panel from the toolbar
// button, the right-click menu and the shortcut, and hands the panel what was
// asked for. It keeps nothing running between those.

import { reportOnce } from './lib/socket.js';
import { linked, load, setIntent } from './lib/store.js';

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

// When a switch changes and no side panel is open to say so, tell the server.
chrome.storage.onChanged.addListener(async (changes, area) => {
  if (area !== 'local' || !('page' in changes || 'paused' in changes)) return;
  const panels = await chrome.runtime.getContexts({ contextTypes: ['SIDE_PANEL'] }).catch(() => []);
  if (!panels.length) await reportOnce(chrome.runtime.getManifest().version);
});
