// What the tab driver runs inside a page, in a world of its own that the
// page's scripts can't see. `install` must stand alone (it is sent as text):
// no imports, no outer variables.

export function install() {
  if (globalThis.__cgx) return true;
  const MARK = 'data-cognitrix-overlay';
  const SELECTOR = 'a[href], button, input:not([type="hidden"]), select, textarea, summary, [role="button"], '
    + '[role="link"], [role="checkbox"], [role="radio"], [role="tab"], [role="menuitem"], [role="option"], '
    + '[role="switch"], [role="textbox"], [role="combobox"], [contenteditable=""], [contenteditable="true"], '
    + '[onclick], [tabindex]:not([tabindex="-1"])';
  const clip = (text, n) => String(text || '').replace(/\s+/g, ' ').trim().slice(0, n);

  const shown = (el) => {
    if (el.closest(`[${MARK}]`)) return false;
    if (el.checkVisibility && !el.checkVisibility({ checkOpacity: false, checkVisibilityCSS: true })) return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 1 && rect.height > 1;
  };

  const roleOf = (el) => {
    const given = (el.getAttribute('role') || '').toLowerCase();
    if (given) return given;
    const tag = el.tagName.toLowerCase();
    if (tag === 'a') return 'link';
    if (tag === 'button' || tag === 'summary') return 'button';
    if (tag === 'select') return 'combobox';
    if (tag === 'textarea' || el.isContentEditable) return 'textbox';
    if (tag === 'input') {
      const type = (el.type || 'text').toLowerCase();
      if (type === 'checkbox' || type === 'radio') return type;
      if (['submit', 'button', 'reset', 'image'].includes(type)) return 'button';
      return 'textbox';
    }
    return 'button';
  };

  const nameOf = (el) => {
    const labelled = el.getAttribute('aria-labelledby');
    if (labelled) {
      const text = labelled.split(/\s+/).map((id) => document.getElementById(id)?.innerText || '').join(' ');
      if (text.trim()) return clip(text, 80);
    }
    const tag = el.tagName.toLowerCase();
    const own = el.getAttribute('aria-label') || (el.labels && el.labels[0] && el.labels[0].innerText)
      || (tag === 'input' && ['submit', 'button', 'reset'].includes(el.type) ? el.value : '')
      || (tag === 'input' || tag === 'textarea' || tag === 'select' ? '' : el.innerText)
      || el.getAttribute('placeholder') || el.getAttribute('title') || el.getAttribute('alt')
      || el.querySelector?.('img[alt]')?.getAttribute('alt') || el.getAttribute('name') || '';
    return clip(own, 80);
  };

  const hintOf = (el) => `${el.getAttribute('autocomplete') || ''} ${el.getAttribute('name') || ''} ${el.id || ''}`.toLowerCase();

  // A password or card field: typing into it, or submitting a form that holds one, asks first.
  // The same test as secretField in lib/commit.js, so a field and its form are judged alike.
  const sensitive = (el) => {
    if (!el || !el.tagName) return false;
    const hint = hintOf(el);
    return (el.getAttribute('type') || '').toLowerCase() === 'password' || /current-password|new-password/.test(hint)
      || /\bcc-(number|csc|exp)|card.?(number|num|no)\b|\b(cvc|cvv|ccnum|cardnumber|securitycode)\b/.test(hint);
  };

  // Those, and other codes and numbers: never read out, and dotted over in pictures.
  const secret = (el) => Boolean(el && el.tagName) && (sensitive(el) || /one-time-code|\b(iban|ssn|otp)\b/.test(hintOf(el)));

  const valueOf = (el) => {
    const tag = el.tagName.toLowerCase();
    if (secret(el)) return el.value ? '(hidden)' : '';
    if (tag === 'input') {
      const type = (el.type || 'text').toLowerCase();
      if (type === 'checkbox' || type === 'radio') return el.checked ? 'checked' : 'not checked';
      if (['submit', 'button', 'reset', 'image', 'file'].includes(type)) return null;
      return clip(el.value, 80);
    }
    if (tag === 'textarea') return clip(el.value, 80);
    if (tag === 'select') return clip(el.selectedOptions[0]?.innerText || '', 80);
    if (el.isContentEditable) return clip(el.innerText, 80);
    return null;
  };

  // What a control is, for deciding whether using it needs the person's OK (lib/commit.js).
  const describe = (el) => {
    if (!el || !el.tagName) return null;
    const tag = el.tagName.toLowerCase();
    const form = el.form || el.closest?.('form');
    return {
      tag, role: roleOf(el), name: nameOf(el), type: (el.getAttribute('type') || '').toLowerCase(),
      autocomplete: el.getAttribute('autocomplete') || '', nameAttr: el.getAttribute('name') || '', id: el.id || '',
      // Something that takes typing, and whether it is a control at all (not just page text).
      field: Boolean(el.isContentEditable) || tag === 'textarea' || tag === 'select'
        || (tag === 'input' && !['submit', 'button', 'reset', 'image', 'checkbox', 'radio', 'file', 'range', 'color'].includes((el.type || 'text').toLowerCase()))
        || ['textbox', 'searchbox', 'combobox'].includes((el.getAttribute('role') || '').toLowerCase()),
      control: Boolean(el.matches && el.matches(SELECTOR)),
      // An embedded page: what is typed or clicked there goes to the page it shows now, which the
      // driver looks up itself (the address written on the element may be long out of date).
      isFrame: tag === 'iframe' || tag === 'frame',
      rect: tag === 'iframe' || tag === 'frame'
        ? { left: el.getBoundingClientRect().left + el.clientLeft, top: el.getBoundingClientRect().top + el.clientTop } : null,
      editable: Boolean(el.isContentEditable), scripted: tag !== 'a' || !el.getAttribute('href') || el.getAttribute('href').startsWith('#')
        || /^\s*(javascript|data|vbscript):/i.test(el.getAttribute('href')) || el.hasAttribute('onclick'),
      form: form ? {
        method: (form.getAttribute('method') || 'get').toLowerCase(),
        secret: Array.from(form.elements || []).some(sensitive),
      } : null,
    };
  };

  const state = { els: [], beat: Date.now(), masked: [], maskTimer: null };

  // True when a click at the control's middle would land on it (or its label): not on something
  // over it, and not on another control inside it (a button in a focusable panel is its own control).
  const reachable = (el, at) => {
    const hit = document.elementFromPoint(at.x, at.y);
    if (!hit) return false;
    if (hit === el || hit.closest(SELECTOR) === el) return true;
    const label = hit.closest('label');
    return Boolean(label && label.control === el);
  };

  const centre = (el) => {
    const rect = el.getBoundingClientRect();
    return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
  };

  globalThis.__cgx = {
    /** Number the page's controls. Returns what look_at_window lists. */
    collect() {
      const found = Array.from(document.querySelectorAll(SELECTOR)).filter(shown).slice(0, 500);
      state.els = found;
      const vw = window.innerWidth;
      const vh = window.innerHeight;
      return {
        url: location.href, title: document.title || '', width: vw, height: vh, ratio: window.devicePixelRatio || 1,
        scrollX: Math.round(window.scrollX), scrollY: Math.round(window.scrollY), pageHeight: Math.round(document.documentElement.scrollHeight),
        controls: found.map((el, index) => {
          const at = centre(el);
          return {
            n: index + 1, role: roleOf(el), name: nameOf(el), value: valueOf(el),
            // A place to click is only given when a click there would reach this control
            // (one cut off by a scrolling panel has its middle over something else).
            x: Math.round(at.x), y: Math.round(at.y),
            inView: at.x >= 0 && at.y >= 0 && at.x <= vw && at.y <= vh && reachable(el, at),
            off: Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true'),
          };
        }),
      };
    },
    /** A numbered control, scrolled into view: where to click it and what it is. */
    target(n) {
      const el = state.els[n - 1];
      if (!el || !el.isConnected) return null;
      let at = centre(el);
      if (at.x < 0 || at.y < 0 || at.x > window.innerWidth || at.y > window.innerHeight) {
        el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
        at = centre(el);
      }
      if (!reachable(el, at)) {
        // Cut off by a scrolling panel, or under something: bring it into its panel's view and try once more.
        el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
        at = centre(el);
      }
      return { ...at, what: describe(el), isSelect: el.tagName === 'SELECT', covered: !reachable(el, at) };
    },
    /** The element under a point, or the focused one when no point is given: its control when it is part of one. */
    pick(x, y) {
      let el = x === null || x === undefined ? document.activeElement : document.elementFromPoint(x, y);
      if (el && el !== document.body) el = el.closest(SELECTOR) || el;
      return el && el !== document.body && el !== document.documentElement ? el : null;
    },
    describe,
    /** Focus a control (or keep the focused one) and select what it holds, ready to be typed over. */
    focus(n) {
      const el = n ? state.els[n - 1] : document.activeElement;
      if (!el || !el.isConnected || el === document.body) return null;
      if (el.tagName === 'SELECT') return { what: describe(el), isSelect: true };
      el.focus();
      if (typeof el.select === 'function') el.select();
      else if (el.isContentEditable) {
        const range = document.createRange();
        range.selectNodeContents(el);
        const selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(range);
      }
      return { what: describe(el), isSelect: false, empty: !(el.value || el.innerText) };
    },
    /** Pick the option of a <select> whose text matches. */
    choose(n, text) {
      const el = n ? state.els[n - 1] : document.activeElement;
      if (!el || el.tagName !== 'SELECT') return false;
      const want = String(text).trim().toLowerCase();
      const option = Array.from(el.options).find((o) => o.innerText.trim().toLowerCase() === want || o.value.toLowerCase() === want)
        || Array.from(el.options).find((o) => o.innerText.trim().toLowerCase().includes(want));
      if (!option) return false;
      el.value = option.value;
      el.dispatchEvent(new Event('input', { bubbles: true }));
      el.dispatchEvent(new Event('change', { bubbles: true }));
      return true;
    },
    /** Before a picture: dot over this document's secret fields. Put back by unmask(), or by
     *  itself after `ms` if the driver is gone by then (the page is never left changed). */
    mask(ms) {
      this.unmask();
      state.maskTimer = setTimeout(() => this.unmask(), ms || 8000);
      for (const el of document.querySelectorAll('input, textarea')) {
        if (!secret(el) || !el.value || (el.getAttribute('type') || '').toLowerCase() === 'password') continue;
        state.masked.push([el, '-webkit-text-security', el.style.getPropertyValue('-webkit-text-security'), el.style.getPropertyPriority('-webkit-text-security')]);
        el.style.setProperty('-webkit-text-security', 'disc', 'important');
      }
      return state.masked.length;
    },
    unmask() {
      clearTimeout(state.maskTimer);
      for (const [el, prop, value, priority] of state.masked) {
        if (value) el.style.setProperty(prop, value, priority);
        else el.style.removeProperty(prop);
      }
      state.masked = [];
      return true;
    },
    /** The driver is still here. Without this for a few seconds the sign takes itself away. */
    beat() {
      state.beat = Date.now();
      return true;
    },
    /** Show, or take away, the sign that an agent is working in this tab. */
    overlay(agent) {
      document.querySelectorAll(`[${MARK}]`).forEach((old) => old.remove());
      if (!agent) return;
      const host = document.createElement('div');
      host.setAttribute(MARK, '');
      host.style.cssText = 'all:initial;position:fixed;inset:0;z-index:2147483647;pointer-events:none;';
      const root = host.attachShadow({ mode: 'closed' });
      const glow = document.createElement('div');
      glow.style.cssText = 'position:fixed;inset:0;box-shadow:inset 0 0 0 3px #6d5ef5, inset 0 0 22px rgba(109,94,245,.55);pointer-events:none;';
      const pill = document.createElement('div');
      pill.style.cssText = 'position:fixed;left:50%;bottom:18px;transform:translateX(-50%);display:flex;gap:10px;'
        + 'align-items:center;padding:8px 10px 8px 14px;border-radius:999px;background:#1c1b29;color:#fff;'
        + 'font:13px/1.3 system-ui,sans-serif;box-shadow:0 6px 24px rgba(0,0,0,.35);pointer-events:auto;';
      const label = document.createElement('span');
      label.textContent = `${agent} is working in this tab`;
      const stop = document.createElement('button');
      stop.textContent = 'Stop';
      stop.style.cssText = 'all:unset;cursor:pointer;padding:4px 12px;border-radius:999px;background:#ff6b5e;color:#1c1b29;font:600 13px system-ui,sans-serif;';
      stop.addEventListener('click', (event) => {
        // Only a real click by the person counts; the agent's own clicks are refused in the driver.
        if (event.isTrusted && typeof globalThis.cognitrixStop === 'function') globalThis.cognitrixStop('stop');
      });
      pill.append(label, stop);
      root.append(glow, pill);
      document.documentElement.append(host);
      // If the driver goes away without saying (the debugging bar was closed), don't leave the sign up.
      state.beat = Date.now();
      const watch = setInterval(() => {
        if (!host.isConnected) clearInterval(watch);
        else if (Date.now() - state.beat > 6000) {
          host.remove();
          clearInterval(watch);
        }
      }, 1000);
    },
    /** Where the Stop pill is, so the driver never clicks it for an agent. */
    pill() {
      const host = document.querySelector(`[${MARK}]`);
      if (!host) return null;
      return { left: window.innerWidth / 2 - 220, right: window.innerWidth / 2 + 220, top: window.innerHeight - 70, bottom: window.innerHeight };
    },
  };
  return true;
}
