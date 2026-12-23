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
    if (el.closest && el.closest(`[${MARK}]`)) return false;
    if (el.checkVisibility && !el.checkVisibility({ checkOpacity: false, checkVisibilityCSS: true })) return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 1 && rect.height > 1;
  };

  const queryAllDeep = (root, selector, out = [], seen = new Set()) => {
    if (!root || !root.querySelectorAll) return out;
    const all = root.querySelectorAll('*');
    if (all.length) {
      for (const el of all) {
        if (el.hasAttribute && el.hasAttribute(MARK)) continue;
        if (!seen.has(el) && el.matches && el.matches(selector)) {
          seen.add(el);
          out.push(el);
        }
        if (el.shadowRoot) queryAllDeep(el.shadowRoot, selector, out, seen);
      }
    } else {
      for (const el of root.querySelectorAll(selector)) {
        if (el.hasAttribute && el.hasAttribute(MARK)) continue;
        if (!seen.has(el)) {
          seen.add(el);
          out.push(el);
        }
      }
    }
    return out;
  };

  const deepElementFromPoint = (doc, x, y) => {
    let hit = doc?.elementFromPoint ? doc.elementFromPoint(x, y) : null;
    const visited = new Set();
    while (hit && hit.shadowRoot && !visited.has(hit)) {
      visited.add(hit);
      const inner = hit.shadowRoot.elementFromPoint ? hit.shadowRoot.elementFromPoint(x, y) : null;
      if (!inner || inner === hit) break;
      hit = inner;
    }
    return hit;
  };

  const toViewport = (lx, ly) => {
    const vv = window.visualViewport;
    if (!vv) return { x: lx, y: ly };
    const scale = vv.scale || 1;
    return {
      x: (lx - (vv.offsetLeft || 0)) * scale,
      y: (ly - (vv.offsetTop || 0)) * scale,
    };
  };

  const deepActiveElement = (doc) => {
    let el = doc?.activeElement || null;
    const visited = new Set();
    while (el && el.shadowRoot && !visited.has(el)) {
      visited.add(el);
      const inner = el.shadowRoot.activeElement || null;
      if (!inner || inner === el) break;
      el = inner;
    }
    return el;
  };

  const viewportSize = () => {
    const vv = window.visualViewport;
    if (!vv) return { vw: window.innerWidth, vh: window.innerHeight };
    const scale = vv.scale || 1;
    return {
      vw: Math.round(vv.width * scale) || window.innerWidth,
      vh: Math.round(vv.height * scale) || window.innerHeight,
    };
  };

  const toLayout = (vx, vy) => {
    const vv = window.visualViewport;
    if (!vv) return { x: vx, y: vy };
    const scale = vv.scale || 1;
    return {
      x: vx / scale + (vv.offsetLeft || 0),
      y: vy / scale + (vv.offsetTop || 0),
    };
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
      if (type === 'range') return 'slider';
      if (type === 'file') return 'file';
      if (['color', 'date', 'time', 'datetime-local', 'month', 'week'].includes(type)) return type;
      if (['submit', 'button', 'reset', 'image'].includes(type)) return 'button';
      return 'textbox';
    }
    return 'button';
  };

  const nameOf = (el) => {
    const labelled = el.getAttribute('aria-labelledby');
    if (labelled) {
      const root = el.getRootNode?.() || el.ownerDocument || document;
      const doc = el.ownerDocument || document;
      const text = labelled.split(/\s+/).map((id) => (root.getElementById?.(id) || doc.getElementById?.(id))?.innerText || '').join(' ');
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
      if (type === 'file') return el.files?.length ? clip(Array.from(el.files).map((f) => f.name).join(', '), 80) : null;
      if (['submit', 'button', 'reset', 'image'].includes(type)) return null;
      return clip(el.value, 80);
    }
    if (tag === 'textarea') return clip(el.value, 80);
    if (tag === 'select') return clip(el.selectedOptions?.[0]?.innerText || el.selectedOptions?.[0]?.text || '', 80);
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

  const state = { els: [], frames: [], offsets: [], beat: Date.now(), masked: [], maskTimer: null, pillEl: null };

  const isOwnedShadowHit = (host, target) => {
    if (!host?.shadowRoot || !target) return false;
    let cur = target;
    let stepped = false;
    while (cur && cur !== host) {
      if (cur.matches?.(SELECTOR)) return false;
      const closestCtrl = cur.closest?.(SELECTOR);
      if (closestCtrl && closestCtrl !== host) return false;
      const tag = cur.tagName?.toLowerCase?.();
      if (tag === 'label' && cur.control && cur.control !== host) return false;
      const next = cur.parentNode || cur.host || null;
      if (!next) break;
      stepped = true;
      cur = next;
    }
    if (cur === host) return true;
    return !stepped && Boolean(host.shadowRoot.contains?.(target));
  };

  // True when a click at the control's middle would land on it (or its label): not on something
  // over it, and not on another control inside it (a button in a focusable panel is its own control).
  const reachable = (el, at, framesChain = null) => {
    const doc = el.ownerDocument || document;
    const hit = deepElementFromPoint(doc, at.x, at.y);
    if (!hit) return false;
    const label = hit.closest?.('label');
    const okLocal = hit === el || hit.closest?.(SELECTOR) === el || isOwnedShadowHit(el, hit) || Boolean(label && label.control === el);
    if (!okLocal) return false;
    if (framesChain && framesChain.length) {
      let px = at.x;
      let py = at.y;
      for (let i = framesChain.length - 1; i >= 0; i -= 1) {
        const frame = framesChain[i];
        const fRect = frame.getBoundingClientRect();
        px += fRect.left + (frame.clientLeft || 0);
        py += fRect.top + (frame.clientTop || 0);
        const parentDoc = frame.ownerDocument || document;
        if (deepElementFromPoint(parentDoc, px, py) !== frame) return false;
      }
    }
    return true;
  };

  const centre = (el) => {
    const rect = el.getBoundingClientRect();
    return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
  };

  const frameOffset = (framesChain) => {
    let x = 0;
    let y = 0;
    for (const frame of framesChain || []) {
      const fRect = frame.getBoundingClientRect();
      x += fRect.left + (frame.clientLeft || 0);
      y += fRect.top + (frame.clientTop || 0);
    }
    return { x, y };
  };

  const collectFromDoc = (doc, framesChain, entries, crossOriginFrames, depth) => {
    if (!doc || entries.length >= 500 || depth > 4) return;
    const found = queryAllDeep(doc, SELECTOR).filter(shown);
    const offset = frameOffset(framesChain);
    for (const el of found) {
      if (entries.length >= 500) break;
      entries.push({ el, offset, frames: framesChain });
    }
    const frames = queryAllDeep(doc, 'iframe, frame').filter(shown);
    for (const frame of frames) {
      if (entries.length >= 500) break;
      let childDoc = null;
      try {
        childDoc = frame.contentDocument || null;
      } catch {
        childDoc = null;
      }
      if (childDoc) {
        collectFromDoc(
          childDoc,
          [...framesChain, frame],
          entries,
          crossOriginFrames,
          depth + 1,
        );
      } else {
        crossOriginFrames.push({
          src: clip(frame.getAttribute?.('src') || '', 120),
          title: clip(frame.getAttribute?.('title') || '', 80),
        });
      }
    }
  };

  globalThis.__cgx = {
    /** Number the page's controls. Returns what look_at_window lists. */
    collect() {
      const entries = [];
      const crossOriginFrames = [];
      collectFromDoc(document, [], entries, crossOriginFrames, 0);
      state.els = entries.map((e) => e.el);
      state.frames = entries.map((e) => e.frames);
      state.offsets = entries.map((e) => e.offset);
      const { vw, vh } = viewportSize();
      const vv = window.visualViewport;
      return {
        url: location.href, title: document.title || '', width: vw, height: vh, ratio: window.devicePixelRatio || 1,
        scrollX: Math.round(window.scrollX), scrollY: Math.round(window.scrollY), pageHeight: Math.round(document.documentElement.scrollHeight),
        vvOffsetLeft: vv ? (vv.offsetLeft || 0) : 0,
        vvOffsetTop: vv ? (vv.offsetTop || 0) : 0,
        vvWidth: vv ? (vv.width || vw) : vw,
        vvHeight: vv ? (vv.height || vh) : vh,
        vvScale: vv ? (vv.scale || 1) : 1,
        crossOriginFrames,
        controls: entries.map(({ el, offset, frames }, index) => {
          const localAt = centre(el);
          const vpAt = toViewport(localAt.x + offset.x, localAt.y + offset.y);
          const item = {
            n: index + 1, role: roleOf(el), name: nameOf(el), value: valueOf(el),
            // A place to click is only given when a click there would reach this control
            // (one cut off by a scrolling panel has its middle over something else).
            x: Math.round(vpAt.x), y: Math.round(vpAt.y),
            inView: vpAt.x >= 0 && vpAt.y >= 0 && vpAt.x <= vw && vpAt.y <= vh && reachable(el, localAt, frames),
            off: Boolean(el.disabled || el.getAttribute?.('aria-disabled') === 'true'),
          };
          if (el.tagName === 'SELECT') {
            const opts = Array.from(el.options || []);
            item.options = opts.slice(0, 20).map((o) => clip(o.text || o.innerText || o.value, 40)).filter(Boolean);
            item.totalOptions = opts.length;
          }
          return item;
        }),
      };
    },
    /** A numbered control, scrolled into view: where to click it and what it is. */
    target(n) {
      const el = state.els[n - 1];
      const framesChain = state.frames ? state.frames[n - 1] : null;
      if (!el || !el.isConnected || framesChain?.some((f) => !f.isConnected)) return null;
      const { vw, vh } = viewportSize();
      const liveOffset = () => (framesChain ? frameOffset(framesChain) : (state.offsets[n - 1] || { x: 0, y: 0 }));
      let off = liveOffset();
      let localAt = centre(el);
      let vpAt = toViewport(localAt.x + off.x, localAt.y + off.y);
      if (vpAt.x < 0 || vpAt.y < 0 || vpAt.x > vw || vpAt.y > vh) {
        el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
        off = liveOffset();
        localAt = centre(el);
        vpAt = toViewport(localAt.x + off.x, localAt.y + off.y);
      }
      if (!reachable(el, localAt, framesChain)) {
        // Cut off by a scrolling panel, or under something: bring it into its panel's view and try once more.
        el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
        off = liveOffset();
        localAt = centre(el);
        vpAt = toViewport(localAt.x + off.x, localAt.y + off.y);
      }
      return { ...vpAt, what: describe(el), isSelect: el.tagName === 'SELECT', covered: !reachable(el, localAt, framesChain) };
    },
    /** Return the DOM element for control n (used by Upload File). */
    element(n) {
      const el = state.els[n - 1];
      return el && el.isConnected ? el : null;
    },
    /** Return true if a CSS selector matches in the document or any open Shadow DOM. */
    hasSelector(selector) {
      const search = (doc, depth = 0) => {
        if (!doc || depth > 4) return false;
        try {
          if (queryAllDeep(doc, selector).length > 0) return true;
        } catch {
          // not a valid CSS selector: fall through to accessible name fallback
        }
        for (const frame of queryAllDeep(doc, 'iframe, frame')) {
          try {
            if (frame.contentDocument && search(frame.contentDocument, depth + 1)) return true;
          } catch {
            // cross-origin frame
          }
        }
        return false;
      };
      if (search(document, 0)) return true;
      const want = String(selector || '').trim().toLowerCase();
      if (!want) return false;
      const entries = [];
      collectFromDoc(document, [], entries, [], 0);
      return entries.some(({ el }) => nameOf(el).toLowerCase().includes(want));
    },
    /** Return true if text appears in document.title or control names/values across top + same-origin iframes. */
    hasText(needle) {
      const want = String(needle || '');
      if (!want) return false;
      if ((document.title || '').includes(want)) return true;
      const entries = [];
      collectFromDoc(document, [], entries, [], 0);
      return entries.some(({ el }) => nameOf(el).includes(want) || String(valueOf(el) || '').includes(want));
    },
    /** Return the first element matching a CSS selector across Shadow DOM. */
    querySelector(selector) {
      return queryAllDeep(document, selector)[0] || null;
    },
    /** The element under a point, or the focused one when no point is given: its control when it is part of one. */
    pick(x, y) {
      let el;
      if (x === null || x === undefined) {
        el = deepActiveElement(document);
      } else {
        const pt = toLayout(x, y);
        el = deepElementFromPoint(document, pt.x, pt.y);
      }
      if (el && el !== document.body) el = el.closest?.(SELECTOR) || el;
      return el && el !== document.body && el !== document.documentElement ? el : null;
    },
    describe,
    /** Focus a control (or keep the focused one) and select what it holds, ready to be typed over. */
    focus(n) {
      const el = n ? state.els[n - 1] : deepActiveElement(document);
      if (!el || !el.isConnected || el === document.body) return null;
      if (el.tagName === 'SELECT') return { what: describe(el), isSelect: true };
      el.focus();
      if (typeof el.select === 'function') el.select();
      else if (el.isContentEditable) {
        const doc = el.ownerDocument || document;
        const range = doc.createRange();
        range.selectNodeContents(el);
        const selection = (doc.defaultView || window).getSelection();
        selection.removeAllRanges();
        selection.addRange(range);
      }
      return { what: describe(el), isSelect: false, empty: !(el.value || el.innerText) };
    },
    /** Pick the option of a <select> whose text matches. */
    choose(n, text) {
      const el = n ? state.els[n - 1] : deepActiveElement(document);
      if (!el || el.tagName !== 'SELECT') return false;
      const want = String(text).trim().toLowerCase();
      const option = Array.from(el.options).find((o) => (o.innerText || o.text || '').trim().toLowerCase() === want || o.value.toLowerCase() === want)
        || Array.from(el.options).find((o) => (o.innerText || o.text || '').trim().toLowerCase().includes(want));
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
      for (const el of queryAllDeep(document, 'input, textarea')) {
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
      state.pillEl = null;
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
      state.pillEl = pill;
      root.append(glow, pill);
      document.documentElement.append(host);
      // If the driver goes away without saying (the debugging bar was closed), don't leave the sign up.
      state.beat = Date.now();
      const watch = setInterval(() => {
        if (!host.isConnected) clearInterval(watch);
        else if (Date.now() - state.beat > 6000) {
          state.pillEl = null;
          host.remove();
          clearInterval(watch);
        }
      }, 1000);
    },
    /** Where the Stop pill is, so the driver never clicks it for an agent. */
    pill() {
      const host = document.querySelector(`[${MARK}]`);
      if (!host) {
        state.pillEl = null;
        return null;
      }
      const rect = state.pillEl?.getBoundingClientRect?.();
      if (rect && rect.width > 0 && rect.height > 0) {
        const tl = toViewport(rect.left, rect.top);
        const br = toViewport(rect.right, rect.bottom);
        const margin = 6;
        return { left: tl.x - margin, right: br.x + margin, top: tl.y - margin, bottom: br.y + margin };
      }
      const { vw, vh } = viewportSize();
      return { left: vw / 2 - 220, right: vw / 2 + 220, top: vh - 70, bottom: vh };
    },
  };
  return true;
}
