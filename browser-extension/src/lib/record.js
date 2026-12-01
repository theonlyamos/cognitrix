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
  if (last && step.kind === 'window_opened' && last.kind === 'window_opened' && last.app === step.app && last.window === step.window) return steps;
  if (steps.length < MAX_STEPS) steps.push(step);
  return steps;
}

/** One line a person can read, for the list in the panel. */
export function stepText(step) {
  if (step.kind === 'click') return `Click ${step.target || 'the page'}`;
  if (step.kind === 'type') return `Type ${JSON.stringify(step.text || '')}${step.target ? ` into ${step.target}` : ''}`;
  if (step.kind === 'key') return `Press ${step.keys}`;
  if (step.kind === 'window_opened') return `Page: ${step.window || step.app}`;
  return '';
}

/** Runs in the page: tell the extension what the person does. Nothing is sent anywhere
 *  until they press Done; a password or card number is never recorded, only that one was typed. */
export function record() {
  window.__cgxTeachOn = true;
  if (window.__cgxTeach) return true;
  window.__cgxTeach = true;
  const SELECTOR = 'a[href], button, input, select, textarea, summary, [role="button"], [role="link"], [role="checkbox"], '
    + '[role="radio"], [role="tab"], [role="menuitem"], [role="option"], [role="switch"], [role="textbox"], [role="combobox"]';
  const clip = (text, n) => String(text || '').replace(/\s+/g, ' ').trim().slice(0, n);
  const roleOf = (el) => {
    const given = (el.getAttribute('role') || '').toLowerCase();
    if (given) return given;
    const tag = el.tagName.toLowerCase();
    if (tag === 'a') return 'link';
    if (tag === 'select') return 'list';
    if (tag === 'textarea') return 'field';
    if (tag === 'input') {
      const type = (el.type || 'text').toLowerCase();
      if (type === 'checkbox' || type === 'radio') return type;
      return ['submit', 'button', 'reset', 'image'].includes(type) ? 'button' : 'field';
    }
    return tag === 'button' || tag === 'summary' ? 'button' : 'item';
  };
  const nameOf = (el) => {
    const tag = el.tagName.toLowerCase();
    return clip(el.getAttribute('aria-label') || (el.labels && el.labels[0] && el.labels[0].innerText)
      || (tag === 'input' && ['submit', 'button', 'reset'].includes(el.type) ? el.value : '')
      || (tag === 'input' || tag === 'textarea' || tag === 'select' ? '' : el.innerText)
      || el.getAttribute('placeholder') || el.getAttribute('title') || el.getAttribute('alt') || el.getAttribute('name') || '', 60);
  };
  const secret = (el) => {
    const hint = `${el.getAttribute('autocomplete') || ''} ${el.getAttribute('name') || ''} ${el.id || ''}`.toLowerCase();
    return (el.getAttribute('type') || '').toLowerCase() === 'password'
      || /password|one-time-code|\bcc-|card.?(number|num|no)\b|\b(cvc|cvv|ccnum|cardnumber|securitycode|iban|ssn|otp)\b/.test(hint);
  };
  const describe = (el) => `the ${roleOf(el)} ${JSON.stringify(nameOf(el))}`;
  const tell = (step) => {
    if (!window.__cgxTeachOn) return;
    try {
      chrome.runtime.sendMessage({ type: 'teach-step', step: { ...step, app: location.host, window: clip(document.title, 80) } });
    } catch {
      // the extension went away
    }
  };
  document.addEventListener('click', (event) => {
    if (!event.isTrusted || !(event.target instanceof Element)) return;
    const el = event.target.closest(SELECTOR);
    if (!el) return; // a click on plain page text does nothing worth repeating
    const tag = el.tagName.toLowerCase();
    if (tag === 'select' || tag === 'textarea' || (tag === 'input' && roleOf(el) === 'field')) return; // what goes in is recorded
    tell({ kind: 'click', target: describe(el) });
  }, true);
  document.addEventListener('change', (event) => {
    const el = event.target;
    if (!event.isTrusted || !(el instanceof Element)) return;
    const tag = el.tagName.toLowerCase();
    if (tag === 'select') tell({ kind: 'type', text: clip(el.selectedOptions[0]?.innerText, 200), target: describe(el) });
    else if (tag === 'textarea' || (tag === 'input' && roleOf(el) === 'field')) {
      tell({ kind: 'type', text: secret(el) ? '{password}' : clip(el.value, 200), target: describe(el) });
    }
  }, true);
  document.addEventListener('keydown', (event) => {
    if (!event.isTrusted || event.isComposing) return;
    if (event.key === 'Enter' && !(event.target instanceof HTMLTextAreaElement)) tell({ kind: 'key', keys: 'Enter' });
    else if (event.key === 'Escape') tell({ kind: 'key', keys: 'Escape' });
  }, true);
  return true;
}

/** Runs in the page: stop telling. */
export function stopRecording() {
  window.__cgxTeachOn = false;
  return true;
}
