import assert from 'node:assert/strict';
import { test } from 'node:test';

import { parseKeys } from '../src/lib/keys.js';
import { install } from '../src/lib/inpage.js';
import { readPage } from '../src/lib/page.js';

// ---------------------------------------------------------------------------
// 1. keys.js
// ---------------------------------------------------------------------------

test('keys.js: F1-F24, Insert, CapsLock, NumLock, PrintScreen, Space, Numpad, standalone modifiers', () => {
  assert.deepEqual(parseKeys('f1'), { key: 'F1', code: 'F1', keyCode: 112, text: undefined, modifiers: 0 });
  assert.deepEqual(parseKeys('f13'), { key: 'F13', code: 'F13', keyCode: 124, text: undefined, modifiers: 0 });
  assert.deepEqual(parseKeys('f24'), { key: 'F24', code: 'F24', keyCode: 135, text: undefined, modifiers: 0 });
  assert.equal(parseKeys('f25'), null);

  assert.deepEqual(parseKeys('Insert'), { key: 'Insert', code: 'Insert', keyCode: 45, text: undefined, modifiers: 0 });
  assert.deepEqual(parseKeys('CapsLock'), { key: 'CapsLock', code: 'CapsLock', keyCode: 20, text: undefined, modifiers: 0 });
  assert.deepEqual(parseKeys('NumLock'), { key: 'NumLock', code: 'NumLock', keyCode: 144, text: undefined, modifiers: 0 });
  assert.deepEqual(parseKeys('PrintScreen'), { key: 'PrintScreen', code: 'PrintScreen', keyCode: 44, text: undefined, modifiers: 0 });
  assert.deepEqual(parseKeys('Space'), { key: ' ', code: 'Space', keyCode: 32, text: ' ', modifiers: 0 });

  assert.deepEqual(parseKeys('Numpad0'), { key: '0', code: 'Numpad0', keyCode: 96, text: '0', modifiers: 0 });
  assert.deepEqual(parseKeys('Numpad9'), { key: '9', code: 'Numpad9', keyCode: 105, text: '9', modifiers: 0 });
  assert.deepEqual(parseKeys('NumpadAdd'), { key: '+', code: 'NumpadAdd', keyCode: 107, text: '+', modifiers: 0 });
  assert.deepEqual(parseKeys('NumpadEnter'), { key: 'Enter', code: 'NumpadEnter', keyCode: 13, text: '\r', modifiers: 0 });

  assert.deepEqual(parseKeys('Control'), { key: 'Control', code: 'ControlLeft', keyCode: 17, text: undefined, modifiers: 0 });
  assert.deepEqual(parseKeys('Shift'), { key: 'Shift', code: 'ShiftLeft', keyCode: 16, text: undefined, modifiers: 0 });
  assert.deepEqual(parseKeys('Alt'), { key: 'Alt', code: 'AltLeft', keyCode: 18, text: undefined, modifiers: 0 });
  assert.deepEqual(parseKeys('Meta'), { key: 'Meta', code: 'MetaLeft', keyCode: 91, text: undefined, modifiers: 0 });
  assert.deepEqual(parseKeys('ctrl+shift'), { key: 'Shift', code: 'ShiftLeft', keyCode: 16, text: undefined, modifiers: 2 });
});

test('keys.js: punctuation keys and + / ctrl++ chord parsing', () => {
  const cases = [
    ['/', 'Slash', 191],
    ['-', 'Minus', 189],
    ['=', 'Equal', 187],
    ['[', 'BracketLeft', 219],
    [']', 'BracketRight', 221],
    ['\\', 'Backslash', 220],
    [';', 'Semicolon', 186],
    ["'", 'Quote', 222],
    [',', 'Comma', 188],
    ['.', 'Period', 190],
    ['`', 'Backquote', 192],
  ];
  for (const [ch, code, keyCode] of cases) {
    const parsed = parseKeys(ch);
    assert.equal(parsed.key, ch);
    assert.equal(parsed.code, code);
    assert.equal(parsed.keyCode, keyCode);
    assert.equal(parsed.text, ch);
  }
  assert.deepEqual(parseKeys('+'), { key: '+', code: 'Equal', keyCode: 187, text: '+', modifiers: 0 });
  assert.deepEqual(parseKeys('ctrl++'), { key: '+', code: 'Equal', keyCode: 187, text: undefined, modifiers: 2 });
  assert.deepEqual(parseKeys('ctrl+-'), { key: '-', code: 'Minus', keyCode: 189, text: undefined, modifiers: 2 });
});

// ---------------------------------------------------------------------------
// 2. inpage.js & page.js (Shadow DOM, iframes, select options, input types, visualViewport)
// ---------------------------------------------------------------------------

function makeEl(tag, opts = {}) {
  const attrs = { ...(opts.attrs || {}) };
  const el = {
    nodeType: 1,
    tagName: tag.toUpperCase(),
    type: opts.type || attrs.type || '',
    value: opts.value ?? '',
    innerText: opts.innerText ?? '',
    checked: Boolean(opts.checked),
    disabled: Boolean(opts.disabled),
    isConnected: true,
    isContentEditable: Boolean(opts.isContentEditable),
    options: opts.options || [],
    selectedOptions: opts.selectedOptions || [],
    files: opts.files || [],
    shadowRoot: opts.shadowRoot || null,
    contentDocument: opts.contentDocument || null,
    clientLeft: opts.clientLeft || 0,
    clientTop: opts.clientTop || 0,
    childNodes: opts.childNodes || [],
    ownerDocument: opts.ownerDocument || null,
    getAttribute: (name) => (name in attrs ? attrs[name] : null),
    hasAttribute: (name) => name in attrs,
    getBoundingClientRect: () => opts.rect || { left: 10, top: 20, width: 100, height: 30, right: 110, bottom: 50 },
    closest: (sel) => (opts.closest ? opts.closest(sel) : null),
    matches: (sel) => {
      if (opts.matches) return opts.matches(sel);
      if (sel.includes('iframe') && el.tagName === 'IFRAME') return true;
      if (sel.includes('button') && el.tagName === 'BUTTON') return true;
      if (sel.includes('select') && el.tagName === 'SELECT') return true;
      if (sel.includes('input') && el.tagName === 'INPUT' && el.type !== 'hidden') return true;
      return false;
    },
    scrollIntoView: () => {},
  };
  return el;
}

test('inpage.js: Shadow DOM, same-origin & cross-origin iframes, select options, HTML input types, visualViewport', () => {
  const shadowBtn = makeEl('button', {
    innerText: 'Shadow Submit',
    rect: { left: 100, top: 100, width: 80, height: 24 },
  });
  const shadowRoot = {
    querySelectorAll: (sel) => (sel === '*' ? [shadowBtn] : [shadowBtn]),
    elementFromPoint: (x, y) => (x === 140 && y === 112 ? shadowBtn : null),
  };
  const host = makeEl('my-widget', { shadowRoot, matches: () => false });

  const frameBtn = makeEl('button', {
    innerText: 'Inside Frame',
    rect: { left: 10, top: 10, width: 60, height: 20 },
  });
  const sameOriginDoc = {
    querySelectorAll: (sel) => (sel === '*' ? [frameBtn] : [frameBtn]),
    elementFromPoint: () => frameBtn,
  };
  frameBtn.ownerDocument = sameOriginDoc;
  const sameFrame = makeEl('iframe', {
    attrs: { src: 'https://same.example/sub' },
    rect: { left: 200, top: 300, width: 300, height: 200 },
    clientLeft: 2,
    clientTop: 2,
    contentDocument: sameOriginDoc,
  });

  const crossFrame = makeEl('iframe', {
    attrs: { src: 'https://other.example/widget', title: 'Payment Frame' },
    rect: { left: 0, top: 500, width: 300, height: 100 },
    contentDocument: null,
  });

  const opts = Array.from({ length: 25 }, (_, i) => ({ text: `Opt ${i + 1}`, value: `v${i + 1}` }));
  const selectEl = makeEl('select', {
    attrs: { name: 'country' },
    options: opts,
    selectedOptions: [opts[0]],
    rect: { left: 10, top: 50, width: 120, height: 30 },
  });
  const fileEl = makeEl('input', { type: 'file', attrs: { name: 'avatar' }, rect: { left: 10, top: 90, width: 120, height: 30 } });
  const rangeEl = makeEl('input', { type: 'range', value: '42', attrs: { name: 'vol' }, rect: { left: 10, top: 130, width: 120, height: 30 } });
  const colorEl = makeEl('input', { type: 'color', value: '#ff0000', attrs: { name: 'bg' }, rect: { left: 10, top: 170, width: 50, height: 30 } });
  const dateEl = makeEl('input', { type: 'date', value: '2026-12-23', attrs: { name: 'when' }, rect: { left: 10, top: 210, width: 120, height: 30 } });
  const timeEl = makeEl('input', { type: 'time', value: '14:30', attrs: { name: 'at' }, rect: { left: 10, top: 250, width: 100, height: 30 } });

  const topEls = [host, sameFrame, crossFrame, selectEl, fileEl, rangeEl, colorEl, dateEl, timeEl];
  const topDoc = {
    body: { nodeType: 1, tagName: 'BODY' },
    documentElement: { scrollHeight: 1200 },
    activeElement: null,
    title: 'Test Page',
    querySelectorAll: (sel) => {
      if (sel === '*') return topEls;
      if (sel === 'iframe, frame') return [sameFrame, crossFrame];
      return [];
    },
    elementFromPoint: (x, y) => {
      if (x === 140 && y === 112) return host;
      return selectEl;
    },
  };

  delete globalThis.__cgx;
  globalThis.document = topDoc;
  globalThis.location = { href: 'https://same.example/' };
  globalThis.window = {
    innerWidth: 1000,
    innerHeight: 800,
    devicePixelRatio: 1,
    scrollX: 0,
    scrollY: 0,
    visualViewport: { width: 500, height: 400, scale: 2, offsetLeft: 10, offsetTop: 20 },
  };

  try {
    install();
    const collected = globalThis.__cgx.collect();
    assert.equal(collected.crossOriginFrames.length, 1);
    assert.equal(collected.crossOriginFrames[0].title, 'Payment Frame');

    const names = collected.controls.map((c) => `${c.role}:${c.name}`);
    assert.ok(names.includes('button:Shadow Submit'), `expected shadow button in ${names}`);
    assert.ok(names.includes('button:Inside Frame'), `expected same-origin iframe button in ${names}`);
    assert.ok(names.includes('file:avatar'));
    assert.ok(names.includes('slider:vol'));
    assert.ok(names.includes('color:bg'));
    assert.ok(names.includes('date:when'));
    assert.ok(names.includes('time:at'));

    const selCtrl = collected.controls.find((c) => c.role === 'combobox');
    assert.equal(selCtrl.options.length, 20);
    assert.equal(selCtrl.totalOptions, 25);

    // Check visualViewport scaling on shadowBtn: rect centre is (140, 112)
    // toViewport: ((140 - 10) * 2, (112 - 20) * 2) = (260, 184)
    const shCtrl = collected.controls.find((c) => c.name === 'Shadow Submit');
    assert.equal(shCtrl.x, 260);
    assert.equal(shCtrl.y, 184);

    // Check same-origin iframe offset: frame (200+2, 300+2) + btn centre (40, 20) = (242, 322)
    // toViewport: ((242 - 10) * 2, (322 - 20) * 2) = (464, 604)
    const frCtrl = collected.controls.find((c) => c.name === 'Inside Frame');
    assert.equal(frCtrl.x, 464);
    assert.equal(frCtrl.y, 604);

    // Check target() recomputes live iframe offset after scrollIntoView() moves the iframe
    // Start iframe off-screen at top=900; scrollIntoView moves it to top=100.
    globalThis.window.visualViewport = { width: 1000, height: 800, scale: 1, offsetLeft: 0, offsetTop: 0 };
    let iframeTop = 900;
    sameFrame.getBoundingClientRect = () => ({ left: 200, top: iframeTop, width: 300, height: 200 });
    frameBtn.scrollIntoView = () => { iframeTop = 100; };
    const scrolledTarget = globalThis.__cgx.target(frCtrl.n);
    // Live frame (200+2, 100+2) + btn centre (40, 20) = (242, 122), NOT stale (242, 922)
    assert.equal(scrolledTarget.x, 242);
    assert.equal(scrolledTarget.y, 122);

    // Check deep elementFromPoint in pick()
    assert.equal(globalThis.__cgx.pick(140, 112), shadowBtn);
  } finally {
    delete globalThis.__cgx;
    delete globalThis.document;
    delete globalThis.location;
    delete globalThis.window;
  }
});

test('page.js: readPage pierces Shadow DOM and same-origin iframes, notes cross-origin iframes', () => {
  const txt = (v) => ({ nodeType: 3, nodeValue: v });
  const shadowPara = { nodeType: 1, tagName: 'P', childNodes: [txt('Shadow text')], getAttribute: () => null };
  const widget = {
    nodeType: 1,
    tagName: 'MY-CARD',
    shadowRoot: { childNodes: [shadowPara] },
    childNodes: [],
    getAttribute: () => null,
  };
  const frameBody = { nodeType: 1, tagName: 'BODY', childNodes: [txt('Same origin iframe text')], getAttribute: () => null };
  const sameFrame = {
    nodeType: 1,
    tagName: 'IFRAME',
    contentDocument: { body: frameBody },
    childNodes: [],
    getAttribute: () => null,
  };
  const crossFrame = {
    nodeType: 1,
    tagName: 'IFRAME',
    contentDocument: null,
    childNodes: [],
    getAttribute: (k) => (k === 'title' ? 'Ad Frame' : null),
  };
  const body = {
    nodeType: 1,
    tagName: 'BODY',
    innerText: 'Main text',
    childNodes: [txt('Main text'), widget, sameFrame, crossFrame],
    getAttribute: () => null,
  };
  globalThis.document = {
    body,
    title: 'Page',
    documentElement: {},
    querySelectorAll: () => [],
  };
  globalThis.location = { href: 'https://example.com/' };
  globalThis.performance = { timeOrigin: 123 };
  globalThis.window = {
    getSelection: () => '',
    getComputedStyle: () => ({ display: 'block', visibility: 'visible' }),
  };

  try {
    const out = readPage(10000);
    assert.ok(out.text.includes('Main text'));
    assert.ok(out.text.includes('Shadow text'));
    assert.ok(out.text.includes('Same origin iframe text'));
    assert.ok(out.text.includes('[Cross-origin iframe: Ad Frame]'));
  } finally {
    delete globalThis.document;
    delete globalThis.location;
    delete globalThis.performance;
    delete globalThis.window;
  }
});

// ---------------------------------------------------------------------------
// 3. driver.js (CDP primitives, pill avoidance, dialogs, upload, manage, wait)
// ---------------------------------------------------------------------------

function makeFakeChrome({ pillRect = null, dialogOnNav = false } = {}) {
  const cdpCalls = [];
  const listeners = { event: [], detach: [], removed: [] };
  const sessionData = { agentWork: [] };
  const tabMeta = { id: 1, windowId: 10, url: 'https://example.com/page', title: 'Example', status: 'complete' };

  const chrome = {
    storage: {
      local: { get: async () => ({ server: 'https://cog.example.com', paused: false }) },
      session: {
        get: async () => ({ ...sessionData }),
        set: async (patch) => Object.assign(sessionData, patch),
      },
    },
    action: {
      setBadgeBackgroundColor: () => {},
      setBadgeText: () => {},
      setTitle: () => {},
    },
    tabs: {
      get: async (id) => (id === 1 ? { ...tabMeta } : null),
      update: async (id, patch) => ({ ...tabMeta, ...patch }),
      remove: async () => {},
      onRemoved: { addListener: (fn) => listeners.removed.push(fn) },
    },
    windows: {
      update: async () => ({}),
    },
    runtime: {
      getContexts: async () => [],
    },
    debugger: {
      onEvent: { addListener: (fn) => listeners.event.push(fn) },
      onDetach: { addListener: (fn) => listeners.detach.push(fn) },
      attach: async () => {},
      detach: async () => {},
      getTargets: async () => [{ type: 'page', tabId: 1, url: tabMeta.url, title: tabMeta.title }],
      sendCommand: async (target, method, params) => {
        cdpCalls.push({ method, params });
        if (method === 'Page.getFrameTree') return { frameTree: { frame: { id: 'f1', url: tabMeta.url }, childFrames: [] } };
        if (method === 'Page.createIsolatedWorld') return { executionContextId: 99 };
        if (method === 'Page.getNavigationHistory') {
          return {
            currentIndex: 1,
            entries: [
              { id: 10, url: 'https://example.com/prev' },
              { id: 11, url: 'https://example.com/page' },
              { id: 12, url: 'https://example.com/next' },
            ],
          };
        }
        if (method === 'Page.navigate' && dialogOnNav) {
          for (const fn of listeners.event) {
            fn({ tabId: 1 }, 'Page.javascriptDialogOpening', { type: 'confirm', message: 'Leave?', defaultPrompt: '' });
          }
        }
        if (method === 'DOM.describeNode') return { node: { backendNodeId: 777 } };
        if (method === 'Runtime.evaluate') {
          const expr = params.expression || '';
          if (expr === 'typeof __cgx') return { result: { value: 'object' } };
          if (expr === '__cgx.pill()') return { result: { value: pillRect } };
          if (expr.startsWith('__cgx.target(')) {
            return {
              result: {
                value: {
                  x: pillRect ? (pillRect.left + pillRect.right) / 2 : 120,
                  y: pillRect ? (pillRect.top + pillRect.bottom) / 2 : 80,
                  isSelect: false,
                  covered: false,
                  what: { tag: 'button', role: 'button', name: 'Go', type: 'button' },
                },
              },
            };
          }
          if (expr.startsWith('__cgx.collect(')) {
            return {
              result: {
                value: {
                  url: tabMeta.url,
                  title: tabMeta.title,
                  width: 1000,
                  height: 800,
                  ratio: 1,
                  scrollX: 0,
                  scrollY: 0,
                  pageHeight: 800,
                  controls: [],
                  crossOriginFrames: [],
                },
              },
            };
          }
          if (expr.startsWith('__cgx.element(')) {
            return { result: { objectId: 'obj-file-1' } };
          }
          if (expr.startsWith('__cgx.hasSelector(')) {
            return { result: { value: true } };
          }
          if (expr.startsWith('__cgx.pick(')) return { result: {} };
        }
        if (method === 'Runtime.callFunctionOn') {
          return { result: { value: { tag: 'input', role: 'file', name: 'doc', type: 'file' } } };
        }
        return {};
      },
    },
  };
  return { chrome, cdpCalls, listeners };
}

test('driver.js: mouse primitives, key hold, repeat, scroll (x,y), upload, manage, wait, dialog, pill', async () => {
  const { chrome, cdpCalls, listeners } = makeFakeChrome();
  globalThis.chrome = chrome;
  const { handleCall, releaseAll, shareTab, forgetTabs } = await import('../src/driver.js');
  const ctx = { session_id: 'chat-1', turn: 't1', agent: 'Ada', coords_normalized: false };
  try {
    await shareTab(1, true, 'chat-1');

    // Look first so tab.view is populated
    const lookRes = await handleCall({ tool: 'Look At Window', args: { window_id: 1 }, ctx });
    assert.equal(lookRes.ok, true);

    // Move Mouse In Window
    const moveRes = await handleCall({ tool: 'Move Mouse In Window', args: { window_id: 1, x: 50, y: 60 }, ctx });
    assert.equal(moveRes.ok, true);
    assert.ok(cdpCalls.some((c) => c.method === 'Input.dispatchMouseEvent' && c.params.type === 'mouseMoved' && c.params.x === 50 && c.params.y === 60));

    // Drag In Window
    cdpCalls.length = 0;
    const dragRes = await handleCall({
      tool: 'Drag In Window',
      args: { window_id: 1, start_x: 10, start_y: 20, end_x: 110, end_y: 120, steps: 4, duration_ms: 0, button: 'left' },
      ctx,
    });
    assert.equal(dragRes.ok, true);
    const dragEvents = cdpCalls.filter((c) => c.method === 'Input.dispatchMouseEvent').map((c) => c.params.type);
    assert.deepEqual(dragEvents, ['mouseMoved', 'mousePressed', 'mouseMoved', 'mouseMoved', 'mouseMoved', 'mouseMoved', 'mouseReleased']);

    // Mouse Button In Window
    cdpCalls.length = 0;
    const downRes = await handleCall({ tool: 'Mouse Button In Window', args: { window_id: 1, action: 'down', button: 'middle', x: 30, y: 40 }, ctx });
    assert.equal(downRes.ok, true);
    assert.ok(cdpCalls.some((c) => c.method === 'Input.dispatchMouseEvent' && c.params.type === 'mousePressed' && c.params.button === 'middle'));

    // Click In Window with middle button, clicks: 3, modifiers: ['ctrl', 'shift']
    cdpCalls.length = 0;
    const clickRes = await handleCall({
      tool: 'Click In Window',
      args: { window_id: 1, x: 40, y: 50, button: 'middle', clicks: 3, modifiers: ['ctrl', 'shift'] },
      ctx,
    });
    assert.equal(clickRes.ok, true);
    const presses = cdpCalls.filter((c) => c.method === 'Input.dispatchMouseEvent' && c.params.type === 'mousePressed');
    assert.equal(presses.length, 3);
    assert.equal(presses[0].params.button, 'middle');
    assert.equal(presses[0].params.modifiers, 10); // Ctrl(2) | Shift(8)

    // Key Hold In Window (using Python's `key` parameter AND `keys` alias) & Press Key In Window repeat
    cdpCalls.length = 0;
    const holdKeyRes = await handleCall({ tool: 'Key Hold In Window', args: { window_id: 1, key: 'shift', action: 'down' }, ctx });
    assert.equal(holdKeyRes.ok, true);
    assert.ok(cdpCalls.some((c) => c.method === 'Input.dispatchKeyEvent' && c.params.type === 'rawKeyDown' && c.params.key === 'Shift'));

    cdpCalls.length = 0;
    const holdAliasRes = await handleCall({ tool: 'Key Hold In Window', args: { window_id: 1, keys: 'Shift', action: 'up' }, ctx });
    assert.equal(holdAliasRes.ok, true);
    assert.ok(cdpCalls.some((c) => c.method === 'Input.dispatchKeyEvent' && c.params.type === 'keyUp' && c.params.key === 'Shift'));

    cdpCalls.length = 0;
    const repRes = await handleCall({ tool: 'Press Key In Window', args: { window_id: 1, keys: 'Tab', repeat: 3 }, ctx });
    assert.equal(repRes.ok, true);
    assert.equal(cdpCalls.filter((c) => c.method === 'Input.dispatchKeyEvent' && c.params.type === 'rawKeyDown').length, 3);

    // Scroll Window with (x, y)
    cdpCalls.length = 0;
    const scrRes = await handleCall({ tool: 'Scroll Window', args: { window_id: 1, x: 250, y: 350, direction: 'down', amount: 2 }, ctx });
    assert.equal(scrRes.ok, true);
    assert.ok(cdpCalls.some((c) => c.method === 'Input.dispatchMouseEvent' && c.params.type === 'mouseWheel' && c.params.x === 250 && c.params.y === 350));

    // Upload File
    cdpCalls.length = 0;
    const upRes = await handleCall({ tool: 'Upload File', args: { window_id: 1, element: 1, files: ['/tmp/a.pdf'] }, ctx });
    assert.equal(upRes.ok, true);
    assert.ok(cdpCalls.some((c) => c.method === 'DOM.setFileInputFiles' && c.params.backendNodeId === 777 && c.params.files[0] === '/tmp/a.pdf'));

    // Manage Window: focus, back, forward, reload
    const focRes = await handleCall({ tool: 'Manage Window', args: { window_id: 1, action: 'focus' }, ctx });
    assert.equal(focRes.ok, true);
    const backRes = await handleCall({ tool: 'Manage Window', args: { window_id: 1, action: 'back' }, ctx });
    assert.equal(backRes.ok, true);
    assert.ok(cdpCalls.some((c) => c.method === 'Page.navigateToHistoryEntry' && c.params.entryId === 10));

    // JS Dialog auto-dismiss
    cdpCalls.length = 0;
    for (const fn of listeners.event) {
      fn({ tabId: 1 }, 'Page.javascriptDialogOpening', { type: 'alert', message: 'Hello!', defaultPrompt: '' });
    }
    assert.ok(cdpCalls.some((c) => c.method === 'Page.handleJavaScriptDialog' && c.params.accept === true));

    // Wait In Window (selector)
    const waitRes = await handleCall({ tool: 'Wait In Window', args: { window_id: 1, selector: '#ready', timeout_ms: 500 }, ctx });
    assert.equal(waitRes.ok, true);
  } finally {
    await releaseAll();
    await forgetTabs();
  }
});

test('driver.js: __cgx.pill() collision avoidance refuses clicks on Stop pill', async () => {
  const { chrome } = makeFakeChrome({ pillRect: { left: 280, right: 720, top: 730, bottom: 800 } });
  globalThis.chrome = chrome;
  const { handleCall, releaseAll, shareTab, forgetTabs } = await import('../src/driver.js');
  const ctx = { session_id: 'chat-2', turn: 't2', agent: 'Ada', coords_normalized: false };
  try {
    await shareTab(1, true, 'chat-2');
    await handleCall({ tool: 'Look At Window', args: { window_id: 1 }, ctx });
    const res = await handleCall({ tool: 'Click In Window', args: { window_id: 1, x: 500, y: 760 }, ctx });
    assert.equal(res.ok, false);
    assert.match(res.message, /Stop pill/);
  } finally {
    await releaseAll();
    await forgetTabs();
  }
});
