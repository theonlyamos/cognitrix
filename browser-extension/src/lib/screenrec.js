// Recording an agent's tabs as video: the rules that decide when no frame may be kept,
// and how the server's recording addresses are reached. The capture itself is in
// src/recorder.js (background) and src/offscreen.js (the MediaRecorder).

/** A field whose content shows on screen and must never be in a recording: a password
 *  box (also once a show-password toggle made it plain text), a card field the page names
 *  as one (`secret`, set by privateFields), or one the page marks as part of a payment card
 *  (autocomplete "cc-…", also as one of several tokens, as in "billing cc-number"). */
export function privateInput(field) {
  if (!field || typeof field !== 'object') return false;
  if (field.secret === true) return true;
  if (String(field.type || '').toLowerCase() === 'password') return true;
  return String(field.autocomplete || '').toLowerCase().split(/\s+/).some((token) => token.startsWith('cc-'));
}

/** Must frames of this page be left out right now? Yes on a page agents may never use, when
 *  the page could not be checked, and while a private field is focused or on screen. */
export function shouldPause(check) {
  if (!check || typeof check !== 'object' || check.failed) return true;
  if (check.never) return true;
  return (Array.isArray(check.fields) ? check.fields : []).some((field) => (field.focused || field.visible) && privateInput(field));
}

/** Runs in a page or an embedded page (injected as text, so it stands alone): the fields of
 *  this document that might be private, with whether each is focused or on screen. Looks
 *  into open shadow roots. Embedded pages are each checked on their own by the driver.
 *
 *  A private field can also appear and go again between two checks, and be in a frame taken
 *  then. So the first check of a document starts watching it, and every check also reports
 *  (as a `transient` field that pauses the recording) whether a private field was added,
 *  shown or focused since the last check, or the document is new since then: frames from
 *  that time are never kept. */
export function privateFields() {
  const out = [];
  const view = window;
  // Card fields named as such, for checkouts that turn autocomplete off.
  const CARD = /card.?(num|no)|cc.?(num|no)|cvc|cvv|csc|security.?code|card.?exp|cc.?exp|exp(iry|iration)?.?(date|month|year|mm|yy)/i;
  // Secret whatever its type now: a password box stays one after "show password".
  const secret = (el) => {
    if (!el || el.tagName !== 'INPUT') return false;
    if (el.__cgxSecret) return true;
    if ((el.getAttribute('type') || '').toLowerCase() === 'password') {
      el.__cgxSecret = true;
      return true;
    }
    return CARD.test(`${el.getAttribute('name') || ''} ${el.getAttribute('id') || ''}`);
  };
  const isPrivate = (el) => secret(el) || (!!el && el.tagName === 'INPUT' && /cc-/i.test(el.getAttribute('autocomplete') || ''));
  const holds = (node) => {
    if (!node || node.nodeType !== 1) return false;
    if (isPrivate(node)) return true;
    if (node.querySelector && node.querySelector('input')) {
      for (const el of node.querySelectorAll('input')) if (isPrivate(el)) return true;
    }
    return !!node.shadowRoot && [...(node.shadowRoot.children || [])].some(holds);
  };
  let watch = view.__cgxRecWatch;
  if (!watch || watch.doc !== document) {
    // A new document (navigation): nothing is known about what it showed before this check.
    watch = { doc: document, seen: true };
    view.__cgxRecWatch = watch;
    try {
      watch.roots = new WeakSet();
      watch.observer = new MutationObserver((changes) => {
        for (const change of changes) {
          if (change.type === 'attributes' ? isPrivate(change.target) || holds(change.target)
            : [...change.addedNodes].some(holds)) {
            watch.seen = true;
            return;
          }
        }
      });
      watch.observe = (root) => watch.observer.observe(root, { subtree: true, childList: true, attributes: true,
        attributeFilter: ['type', 'autocomplete', 'name', 'id', 'style', 'class', 'hidden', 'open'] });
      watch.observe(document);
      document.addEventListener('focusin', (event) => {
        const target = event.composedPath ? event.composedPath()[0] : event.target;
        if (isPrivate(target)) watch.seen = true;
      }, true);
    } catch {
      // can't watch: every check pauses (seen stays true below)
      watch.broken = true;
    }
  }
  if (watch.seen || watch.broken) out.push({ type: 'password', autocomplete: '', focused: false, visible: true, transient: true });
  watch.seen = false;
  let focused = document.activeElement;
  while (focused && focused.shadowRoot && focused.shadowRoot.activeElement) focused = focused.shadowRoot.activeElement;
  const seen = (el) => {
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    if (rect.bottom <= 0 || rect.right <= 0 || rect.top >= view.innerHeight || rect.left >= view.innerWidth) return false;
    const style = view.getComputedStyle(el);
    return style.visibility !== 'hidden' && style.display !== 'none' && Number(style.opacity) !== 0;
  };
  const walk = (root) => {
    for (const el of root.querySelectorAll('*')) {
      if (el.shadowRoot) {
        // Changes inside a shadow root never reach the observer on the document.
        if (watch.observe && !watch.roots.has(el.shadowRoot)) {
          watch.roots.add(el.shadowRoot);
          watch.observe(el.shadowRoot);
        }
        walk(el.shadowRoot);
      }
      if (!isPrivate(el)) continue;
      const type = (el.getAttribute('type') || 'text').toLowerCase();
      const autocomplete = el.getAttribute('autocomplete') || '';
      out.push({ type, autocomplete, secret: secret(el), focused: el === focused, visible: seen(el) });
    }
  };
  walk(document);
  return out;
}

/** The recording's address for chunks, as a path under /api/v1 (how api.js calls the
 *  server), or '' when it is not on the linked server: the sign-in never goes elsewhere. */
export function uploadPath(server, uploadUrl) {
  const text = String(uploadUrl || '');
  if (!text) return '';
  let url;
  try {
    url = new URL(text, `${server}/`);
  } catch {
    return '';
  }
  if (url.origin !== new URL(server).origin) return '';
  const path = url.pathname.startsWith('/api/v1/') ? url.pathname.slice('/api/v1'.length) : url.pathname;
  return `${path}${url.search}`;
}

/** Add the chunk number to an upload path. */
export function chunkPath(path, n) {
  return `${path}${path.includes('?') ? '&' : '?'}n=${n}`;
}

/** What /recordings/start is told about the work being recorded: a task run's tabs are keyed
 *  "run:<id>", a chat's by the chat id. */
export function startBody(session) {
  const id = String(session || '');
  if (id.startsWith('run:')) return { run_id: id.slice(4), source: 'browser' };
  return { chat_id: id, source: 'browser' };
}

/** Bytes as base64 (chunks travel from the offscreen page to the worker as text). */
export function toBase64(bytes) {
  let text = '';
  for (let i = 0; i < bytes.length; i += 0x8000) text += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(text);
}

export function fromBase64(text) {
  const raw = atob(String(text || ''));
  const out = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i += 1) out[i] = raw.charCodeAt(i);
  return out;
}
