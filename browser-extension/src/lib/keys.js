// Key names an agent uses ("enter", "ctrl+a", "page down") as the browser's
// debugging protocol wants them.

const NAMED = {
  enter: ['Enter', 'Enter', 13, '\r'], return: ['Enter', 'Enter', 13, '\r'], tab: ['Tab', 'Tab', 9],
  escape: ['Escape', 'Escape', 27], esc: ['Escape', 'Escape', 27], backspace: ['Backspace', 'Backspace', 8],
  delete: ['Delete', 'Delete', 46], del: ['Delete', 'Delete', 46], space: [' ', 'Space', 32, ' '],
  up: ['ArrowUp', 'ArrowUp', 38], down: ['ArrowDown', 'ArrowDown', 40], left: ['ArrowLeft', 'ArrowLeft', 37],
  right: ['ArrowRight', 'ArrowRight', 39], home: ['Home', 'Home', 36], end: ['End', 'End', 35],
  pageup: ['PageUp', 'PageUp', 33], pagedown: ['PageDown', 'PageDown', 34],
};
const MODIFIERS = { alt: 1, option: 1, ctrl: 2, control: 2, meta: 4, cmd: 4, command: 4, win: 4, super: 4, shift: 8 };

/** { key, code, keyCode, text, modifiers } for "ctrl+shift+k", or null when it can't be read. */
export function parseKeys(keys) {
  const parts = String(keys || '').toLowerCase().split('+').map((part) => part.trim().replace(/[\s_-]+/g, '')).filter(Boolean);
  if (!parts.length) return null;
  let modifiers = 0;
  const last = parts.pop();
  for (const part of parts) {
    if (!(part in MODIFIERS)) return null;
    modifiers |= MODIFIERS[part];
  }
  if (last in MODIFIERS && !parts.length) return null;
  if (last in NAMED) {
    const [key, code, keyCode, text] = NAMED[last];
    return { key, code, keyCode, text: modifiers & 7 ? undefined : text, modifiers };
  }
  if (/^f([1-9]|1[0-2])$/.test(last)) {
    const n = Number(last.slice(1));
    return { key: `F${n}`, code: `F${n}`, keyCode: 111 + n, text: undefined, modifiers };
  }
  if (last.length === 1) {
    const upper = last.toUpperCase();
    const letter = /[a-z]/.test(last);
    const digit = /[0-9]/.test(last);
    return {
      key: modifiers & 8 ? upper : last, code: letter ? `Key${upper}` : digit ? `Digit${last}` : '',
      keyCode: letter || digit ? upper.charCodeAt(0) : 0,
      text: modifiers & 7 ? undefined : (modifiers & 8 ? upper : last), modifiers,
    };
  }
  return null;
}

/** The keys that press a focused button or link, or send what was typed: Enter (Ctrl+Enter
 *  sends in many apps) and a plain Space. */
export function activates(parsed) {
  return Boolean(parsed) && (parsed.key === 'Enter' || (parsed.key === ' ' && !(parsed.modifiers & 7)));
}

export function isEnter(parsed) {
  return Boolean(parsed) && parsed.key === 'Enter' && !(parsed.modifiers & 8);
}
