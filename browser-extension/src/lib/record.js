// Teach a task: what is recorded while the person shows a task in a tab.
// `record` is injected into the page as text, so it must stand alone (no
// imports, no outer variables). The steps have the shape the server's teach
// flow already reads (cognitrix/computer/sandbox/recorder.py): a click or
// typing with the control it went to, a key press, and a page that opened.

export const MAX_STEPS = 400;
export const SECRET = '{password}';

/** Add a step to the list: typing into the same field again replaces what was typed
 *  there, and the same click twice in a row is kept once. Returns the list. */
export function addStep(steps, step) {
  if (!step || typeof step !== 'object' || !step.kind) return steps;
  const last = steps[steps.length - 1];
  if (last && step.kind === 'type' && last.kind === 'type' && last.target === step.target && last.app === step.app) {
    steps[steps.length - 1] = step;
    return steps;
  }
  // Enter in a form also presses its button: that press is part of the Enter, not a step of its own.
  if (last && step.kind === 'click' && step.implicit && last.kind === 'key' && last.keys === 'Enter') return steps;
  if (last && step.kind === 'window_opened' && last.kind === 'window_opened' && last.app === step.app && last.window === step.window) return steps;
  if (steps.length < MAX_STEPS) steps.push(step);
  return steps;
}

/** A page of the demonstration (`doc` names the document, as its recorder does). It is listed
 *  once, before anything done on it. Told again for the same document, it only gets the
 *  title it did not have yet. */
export function pageOpened(teach, doc, app, title) {
  if (doc && doc === teach.doc && teach.opened) {
    if (!teach.opened.window && title) teach.opened.window = title;
    return;
  }
  const before = teach.steps.length;
  addStep(teach.steps, { kind: 'window_opened', app: app || '', window: title || '' });
  const last = teach.steps[teach.steps.length - 1];
  teach.doc = doc || '';
  teach.opened = last && last.kind === 'window_opened' && (teach.steps.length > before || last.app === (app || '')) ? last : null;
}

/** Take in a step a page's recorder told. A step from a page not listed yet lists the page
 *  first: a click on a page still loading must not come before the page it was made on. */
export function takeStep(teach, told) {
  if (!told || typeof told !== 'object') return;
  const { doc = '', rec = '', ...step } = told;
  // Only steps of this recording: one told late by the recording before it, in the same
  // tab, is not this one's.
  if (rec !== teach.id) return;
  if (doc && doc !== teach.doc) pageOpened(teach, doc, step.app, step.window);
  addStep(teach.steps, step);
}

/** The page changed its address without loading anew (a single-page app's own navigation):
 *  the same document, but a new page to the person, so it is listed. */
export function routeOpened(teach, app, title) {
  addStep(teach.steps, { kind: 'window_opened', app: app || '', window: title || '' });
  const last = teach.steps[teach.steps.length - 1];
  if (last && last.kind === 'window_opened') teach.opened = last;
}

/** One line a person can read, for the list in the panel. */
export function stepText(step) {
  if (step.kind === 'click') return `Click ${step.target || 'the page'}`;
  if (step.kind === 'type') return `Type ${JSON.stringify(step.text || '')}${step.target ? ` into ${step.target}` : ''}`;
  if (step.kind === 'key') return `Press ${step.keys}`;
  if (step.kind === 'window_opened') return `Page: ${step.window || step.app}`;
  return '';
}

/** Words that mark a field as one whose content is never recorded, wherever they show:
 *  in what the page calls the field, or in what a person sees beside it. */
export const SENSITIVE = /pass(word|code|phrase)?\b|\bpin\b|one[- ]?time|\botp\b|\b2fa\b|verification code|security (code|answer|question)|secret|\btoken\b|api[- ]?key|card|credit|debit|\bcvc\b|\bcvv\b|\bcsc\b|expir|\bcc-|ccnum|iban|\bbic\b|swift|account (number|no)|routing|sort code|\bssn\b|social security|national (id|insurance)|tax (id|number)|passport|licen[cs]e (number|no)/i;

/** Does this typed text look like a card or account number, whatever the field is called?
 *  A long run of digits (spaces and dashes aside) is left out rather than guessed about. */
export function looksSecret(value) {
  const digits = String(value || '').replace(/[\s-]/g, '');
  return /^\d{12,19}$/.test(digits) || /\b(?:\d[ -]?){13,19}\b/.test(String(value || ''));
}

/** Runs in the page: tell the extension what the person does. Nothing is sent anywhere
 *  until they press Done; a password or card number is never recorded, only that one was typed.
 *  `sensitive` is SENSITIVE's source, passed in because this function is injected as text. */
export function record(sensitive, recording) {
  // A recording starts with nothing held over from an earlier one in the same page. Only
  // a new recording does: this is run again on a page while it loads, and what the person
  // has typed there meanwhile belongs to the recording and stays.
  if (window.__cgxTeachId !== recording && typeof window.__cgxTeachReset === 'function') window.__cgxTeachReset();
  window.__cgxTeachId = recording;
  window.__cgxTeachOn = true;
  if (window.__cgxTeach) return window.__cgxTeachDoc;
  window.__cgxTeach = true;
  // Names this document, so the panel can tell a step made here from one made on the page before.
  window.__cgxTeachDoc = `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 10)}`;
  const SENSITIVE_RE = new RegExp(sensitive, 'i');
  const SELECTOR = 'a[href], button, input, select, textarea, summary, [role="button"], [role="link"], [role="checkbox"], '
    + '[role="radio"], [role="tab"], [role="menuitem"], [role="option"], [role="switch"], [role="textbox"], [role="combobox"]';
  const clip = (text, n) => String(text || '').replace(/\s+/g, ' ').trim().slice(0, n);
  const editable = (el) => el instanceof HTMLElement && el.isContentEditable;
  const roleOf = (el) => {
    const given = (el.getAttribute('role') || '').toLowerCase();
    if (given) return given;
    const tag = el.tagName.toLowerCase();
    if (tag === 'a') return 'link';
    if (tag === 'select') return 'list';
    if (tag === 'textarea' || editable(el)) return 'field';
    if (tag === 'input') {
      const type = (el.type || 'text').toLowerCase();
      if (type === 'checkbox' || type === 'radio') return type;
      return ['submit', 'button', 'reset', 'image'].includes(type) ? 'button' : 'field';
    }
    return tag === 'button' || tag === 'summary' ? 'button' : 'item';
  };
  /** What a label says, without what its control holds: a list's label would otherwise
   *  read out every choice in the list, the chosen one included. */
  const labelText = (label) => {
    if (!label) return '';
    if (!label.querySelector('select, textarea')) return label.innerText;
    const copy = label.cloneNode(true);
    for (const held of copy.querySelectorAll('select, textarea')) held.remove();
    return copy.textContent;
  };
  /** The text of the elements aria-labelledby names. One of them may wrap the control, or
   *  be the control: what the control holds is left out there too. */
  const labelled = (el) => {
    const ids = (el.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean);
    return ids.map((id) => {
      const named = document.getElementById(id);
      if (!named || named === el || named.matches('select, textarea, input')) return '';
      return labelText(named) || '';
    }).join(' ');
  };
  const nameOf = (el) => {
    const tag = el.tagName.toLowerCase();
    const field = tag === 'input' || tag === 'textarea' || tag === 'select' || editable(el);
    return clip(el.getAttribute('aria-label') || labelled(el) || (el.labels && labelText(el.labels[0]))
      || (tag === 'input' && ['submit', 'button', 'reset'].includes(el.type) ? el.value : '')
      || (field ? '' : el.innerText)
      || el.getAttribute('placeholder') || el.getAttribute('title') || el.getAttribute('alt') || el.getAttribute('name') || '', 60);
  };
  const isField = (el) => {
    if (!(el instanceof Element)) return false;
    const tag = el.tagName.toLowerCase();
    // An input the person types in is a field whatever role the page gives it (a search box
    // with a list of suggestions is role="combobox", and what is typed there still counts).
    const typed = tag === 'input' && !['checkbox', 'radio', 'submit', 'button', 'reset', 'image', 'file', 'range', 'color', 'hidden']
      .includes((el.type || 'text').toLowerCase());
    return tag === 'textarea' || typed || editable(el);
  };
  /** Everything that says what a field is for: what the page calls it and what a person
   *  reads beside it. One sensitive word anywhere and its content is left out. */
  const secret = (el, value) => {
    if ((el.getAttribute('type') || '').toLowerCase() === 'password') return true;
    const labels = el.labels ? Array.from(el.labels).map(labelText).join(' ') : '';
    const hint = [el.getAttribute('autocomplete'), el.getAttribute('name'), el.id, el.getAttribute('aria-label'), labelled(el),
      labels, el.getAttribute('placeholder'), el.getAttribute('title'),
      labelText(el.closest('label'))].filter(Boolean).join(' ');
    if (SENSITIVE_RE.test(hint)) return true;
    // Nothing names it, so go by what was typed: a long number is not copied on a guess.
    const digits = String(value || '').replace(/[\s-]/g, '');
    return /^\d{12,19}$/.test(digits) || /\b(?:\d[ -]?){13,19}\b/.test(String(value || ''));
  };
  const describe = (el) => `the ${roleOf(el)} ${JSON.stringify(nameOf(el))}`;
  const tell = (step) => {
    if (!window.__cgxTeachOn) return;
    try {
      chrome.runtime.sendMessage({ type: 'teach-step', step: { ...step, app: location.host, window: clip(document.title, 80),
        doc: window.__cgxTeachDoc, rec: window.__cgxTeachId } });
    } catch {
      // the extension went away
    }
  };
  // Fields the person typed in whose content has not been told yet. It is told when they
  // leave the field, press Enter, or click something: always before the step that follows.
  const dirty = new Set();
  let told = new WeakMap();
  // Fields edited outside a recording: the browser's "changed" notice for them, which
  // comes when they are left, is about that earlier typing and is not told.
  const outside = new WeakSet();
  const flush = (el) => {
    if (!dirty.delete(el)) return;
    const value = editable(el) ? el.innerText : el.value;
    // The same content twice is one step: Enter tells it, and the browser's own
    // "changed" notice that follows the Enter is about the same text.
    if (told.get(el) === value) return;
    told.set(el, value);
    tell({ kind: 'type', text: secret(el, value) ? '{password}' : clip(value, 200), target: describe(el) });
  };
  const flushAll = () => {
    for (const el of [...dirty]) flush(el);
  };
  const fieldOf = (target) => {
    if (!(target instanceof Element)) return null;
    if (isField(target)) return target;
    const host = target.closest('[contenteditable]:not([contenteditable="false"])');
    return host && editable(host) ? host : null;
  };
  let enterAt = 0;
  let pressed = { el: null, at: 0 }; // a control just activated with Enter
  document.addEventListener('input', (event) => {
    if (!event.isTrusted) return;
    const el = fieldOf(event.target);
    if (!el) return;
    if (!window.__cgxTeachOn) {
      outside.add(el); // nothing is held while no recording runs
      return;
    }
    outside.delete(el);
    dirty.add(el);
  }, true);
  document.addEventListener('focusout', (event) => {
    const el = fieldOf(event.target);
    if (el) flush(el);
  }, true);
  document.addEventListener('click', (event) => {
    if (!event.isTrusted || !(event.target instanceof Element)) return;
    const el = event.target.closest(SELECTOR);
    if (!el) return; // a click on plain page text does nothing worth repeating
    const tag = el.tagName.toLowerCase();
    if (tag === 'select' || isField(el)) return; // what goes in is recorded
    flushAll();
    // Enter in a form presses its button by itself (no pointer, right after the key).
    // Enter on a link or button was told as a click on it when the key went down; the click
    // the browser then makes of it is the same step.
    if (event.detail === 0 && pressed.el === el && Date.now() - pressed.at < 600) {
      pressed = { el: null, at: 0 };
      return;
    }
    const implicit = event.detail === 0 && Date.now() - enterAt < 400;
    tell({ kind: 'click', target: describe(el), ...(implicit ? { implicit: true } : {}) });
  }, true);
  document.addEventListener('change', (event) => {
    const el = event.target;
    if (!event.isTrusted || !(el instanceof Element)) return;
    if (el.tagName.toLowerCase() === 'select') {
      // A choice is content like typing is: a list that asks for something private (which
      // card, which account) or shows a long number is recorded as chosen, not as what.
      const chosen = clip(el.selectedOptions[0]?.innerText, 200);
      tell({ kind: 'type', text: secret(el, chosen) || secret(el, el.value) ? '{password}' : chosen, target: describe(el) });
    }
    else if (isField(el)) {
      if (outside.has(el)) {
        outside.delete(el);
        return;
      }
      dirty.add(el); // filled in without typing (autofill, a picker): still told once
      flush(el);
    }
  }, true);
  document.addEventListener('keydown', (event) => {
    if (!event.isTrusted || event.isComposing) return;
    const field = fieldOf(event.target);
    const multiline = field && (field.tagName.toLowerCase() === 'textarea' || editable(field));
    const control = !field && event.target instanceof Element ? event.target.closest(SELECTOR) : null;
    if (event.key === 'Enter' && control && control.tagName.toLowerCase() !== 'select') {
      // Enter on a focused link or button presses it. Told as that, with its name: "Press
      // Enter" alone would not say what was opened.
      if (event.repeat) return;
      flushAll();
      pressed = { el: control, at: Date.now() };
      tell({ kind: 'click', target: describe(control) });
    } else if (event.key === 'Enter' && !multiline) {
      if (field) flush(field); // what was typed comes before the Enter that sends it
      enterAt = Date.now();
      tell({ kind: 'key', keys: 'Enter' });
    } else if (event.key === 'Escape') tell({ kind: 'key', keys: 'Escape' });
  }, true);
  window.addEventListener('pagehide', flushAll, true);
  window.__cgxTeachFlush = flushAll;
  window.__cgxTeachReset = () => {
    for (const el of dirty) outside.add(el);
    dirty.clear();
    told = new WeakMap();
  };
  return window.__cgxTeachDoc;
}

/** Runs in the page: stop telling (what was typed and not yet told is told first, unless dropped). */
export function stopRecording(drop) {
  if (!drop && typeof window.__cgxTeachFlush === 'function') window.__cgxTeachFlush();
  window.__cgxTeachOn = false;
  if (typeof window.__cgxTeachReset === 'function') window.__cgxTeachReset();
  return true;
}
