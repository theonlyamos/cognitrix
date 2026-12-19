// Regression checks for the PR #351 recording privacy gaps. Each asserts the safe
// behaviour, so each fails until its gap is fixed.
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { privateFields, shouldPause } from '../src/lib/screenrec.js';

function input(attrs) {
  return {
    nodeType: 1,
    tagName: 'INPUT',
    attrs: { ...attrs },
    getAttribute(name) { return name in this.attrs ? this.attrs[name] : null; },
    getBoundingClientRect: () => ({ width: 200, height: 30, top: 100, left: 10, bottom: 130, right: 210 }),
  };
}

/** A fake page: `els` are what document.querySelectorAll('*') returns. */
function page(els) {
  const fake = { observed: null, targets: [] };
  const doc = { activeElement: null, querySelectorAll: () => els, addEventListener: () => {} };
  globalThis.window = { innerHeight: 800, innerWidth: 1200, getComputedStyle: () => ({ visibility: 'visible', display: 'block', opacity: '1' }) };
  globalThis.document = doc;
  globalThis.MutationObserver = class {
    constructor(fn) { fake.observed = fn; }
    observe(target) { fake.targets.push(target); }
  };
  privateFields(); // first check of a new document always pauses; start from a settled one
  return fake;
}

function cleanup() {
  delete globalThis.window;
  delete globalThis.document;
  delete globalThis.MutationObserver;
}

test('gap 2: a password revealed with a show-password toggle keeps the recording paused', () => {
  const box = input({ type: 'password' });
  const fake = page([box]);
  try {
    assert.equal(shouldPause({ fields: privateFields() }), true, 'masked password on screen pauses');
    box.attrs.type = 'text'; // the eye icon
    fake.observed([{ type: 'attributes', target: box, attributeName: 'type' }]);
    assert.equal(shouldPause({ fields: privateFields() }), true, 'revealed password must still pause');
    assert.equal(shouldPause({ fields: privateFields() }), true, 'and keep pausing while it is shown');
  } finally {
    cleanup();
  }
});

test('gap 3: a card field with autocomplete off pauses the recording', () => {
  const card = input({ type: 'text', name: 'cardnumber', autocomplete: 'off', inputmode: 'numeric' });
  const cvc = input({ type: 'text', id: 'cvc', autocomplete: 'off' });
  page([card, cvc]);
  try {
    assert.equal(shouldPause({ fields: privateFields() }), true);
  } finally {
    cleanup();
  }
});

test('gap 1a: card fields added inside an open shadow root are watched between checks', () => {
  const card = input({ type: 'text', autocomplete: 'cc-number' });
  const root = { nodeType: 11, firstElementChild: null, querySelectorAll: () => [card], querySelector: () => card };
  const host = { nodeType: 1, tagName: 'PAYMENT-FORM', shadowRoot: root, getAttribute: () => null, querySelector: () => null };
  const fake = page([host]);
  try {
    // Changes inside a shadow root never reach an observer on `document`, so the root itself
    // must be observed for the "appeared between two checks" protection to cover it.
    assert.ok(fake.targets.includes(root), 'the open shadow root is observed');
  } finally {
    cleanup();
  }
});

test('gap 1b: a card field that is not the first child of a shadow root is still seen', () => {
  const label = { nodeType: 1, tagName: 'LABEL', getAttribute: () => null, querySelector: () => null };
  const card = input({ type: 'text', autocomplete: 'cc-number' });
  const root = { nodeType: 11, firstElementChild: label, children: [label, card],
    querySelectorAll: (sel) => (sel === 'input' ? [card] : [label, card]), querySelector: (sel) => (sel === 'input' ? card : label) };
  const host = { nodeType: 1, tagName: 'PAYMENT-FORM', shadowRoot: root, getAttribute: () => null, querySelector: () => null };
  const fake = page([]);
  try {
    fake.observed([{ type: 'childList', addedNodes: [host] }]); // shown, then gone before the next check
    assert.equal(shouldPause({ fields: privateFields() }), true);
  } finally {
    cleanup();
  }
});
