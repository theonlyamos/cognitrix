// Key names an agent uses ("enter", "ctrl+a", "page down") as the browser's
// debugging protocol wants them.

const NAMED = {
  enter: ['Enter', 'Enter', 13, '\r'], return: ['Enter', 'Enter', 13, '\r'], tab: ['Tab', 'Tab', 9],
  escape: ['Escape', 'Escape', 27], esc: ['Escape', 'Escape', 27], backspace: ['Backspace', 'Backspace', 8],
  delete: ['Delete', 'Delete', 46], del: ['Delete', 'Delete', 46], insert: ['Insert', 'Insert', 45],
  ins: ['Insert', 'Insert', 45], space: [' ', 'Space', 32, ' '], spacebar: [' ', 'Space', 32, ' '],
  up: ['ArrowUp', 'ArrowUp', 38], arrowup: ['ArrowUp', 'ArrowUp', 38],
  down: ['ArrowDown', 'ArrowDown', 40], arrowdown: ['ArrowDown', 'ArrowDown', 40],
  left: ['ArrowLeft', 'ArrowLeft', 37], arrowleft: ['ArrowLeft', 'ArrowLeft', 37],
  right: ['ArrowRight', 'ArrowRight', 39], arrowright: ['ArrowRight', 'ArrowRight', 39],
  home: ['Home', 'Home', 36], end: ['End', 'End', 35],
  pageup: ['PageUp', 'PageUp', 33], pagedown: ['PageDown', 'PageDown', 34],
  capslock: ['CapsLock', 'CapsLock', 20], numlock: ['NumLock', 'NumLock', 144],
  scrolllock: ['ScrollLock', 'ScrollLock', 145], printscreen: ['PrintScreen', 'PrintScreen', 44],
  prtsc: ['PrintScreen', 'PrintScreen', 44], snapshot: ['PrintScreen', 'PrintScreen', 44],
  pause: ['Pause', 'Pause', 19], break: ['Pause', 'Pause', 19],
  contextmenu: ['ContextMenu', 'ContextMenu', 93], menu: ['ContextMenu', 'ContextMenu', 93],
  numpadmultiply: ['*', 'NumpadMultiply', 106, '*'], 'numpad*': ['*', 'NumpadMultiply', 106, '*'],
  numpadadd: ['+', 'NumpadAdd', 107, '+'], 'numpad+': ['+', 'NumpadAdd', 107, '+'],
  numpadsubtract: ['-', 'NumpadSubtract', 109, '-'], 'numpad-': ['-', 'NumpadSubtract', 109, '-'],
  numpaddecimal: ['.', 'NumpadDecimal', 110, '.'], 'numpad.': ['.', 'NumpadDecimal', 110, '.'],
  numpaddivide: ['/', 'NumpadDivide', 111, '/'], 'numpad/': ['/', 'NumpadDivide', 111, '/'],
  numpadenter: ['Enter', 'NumpadEnter', 13, '\r'],
  numpadequal: ['=', 'NumpadEqual', 187, '='], 'numpad=': ['=', 'NumpadEqual', 187, '='],
};

const PUNCTUATION = {
  '/': ['/', 'Slash', 191, '?'], '?': ['?', 'Slash', 191, '?'],
  '-': ['-', 'Minus', 189, '_'], '_': ['_', 'Minus', 189, '_'],
  '=': ['=', 'Equal', 187, '+'], '+': ['+', 'Equal', 187, '+'],
  '[': ['[', 'BracketLeft', 219, '{'], '{': ['{', 'BracketLeft', 219, '{'],
  ']': [']', 'BracketRight', 221, '}'], '}': ['}', 'BracketRight', 221, '}'],
  '\\': ['\\', 'Backslash', 220, '|'], '|': ['|', 'Backslash', 220, '|'],
  ';': [';', 'Semicolon', 186, ':'], ':': [':', 'Semicolon', 186, ':'],
  "'": ["'", 'Quote', 222, '"'], '"': ['"', 'Quote', 222, '"'],
  ',': [',', 'Comma', 188, '<'], '<': ['<', 'Comma', 188, '<'],
  '.': ['.', 'Period', 190, '>'], '>': ['>', 'Period', 190, '>'],
  '`': ['`', 'Backquote', 192, '~'], '~': ['~', 'Backquote', 192, '~'],
};

const MODIFIERS = { alt: 1, option: 1, ctrl: 2, control: 2, meta: 4, cmd: 4, command: 4, win: 4, super: 4, shift: 8 };

const STANDALONE_MODS = {
  ctrl: ['Control', 'ControlLeft', 17], control: ['Control', 'ControlLeft', 17],
  controlleft: ['Control', 'ControlLeft', 17], controlright: ['Control', 'ControlRight', 17],
  shift: ['Shift', 'ShiftLeft', 16], shiftleft: ['Shift', 'ShiftLeft', 16], shiftright: ['Shift', 'ShiftRight', 16],
  alt: ['Alt', 'AltLeft', 18], option: ['Alt', 'AltLeft', 18],
  altleft: ['Alt', 'AltLeft', 18], altright: ['Alt', 'AltRight', 18],
  meta: ['Meta', 'MetaLeft', 91], cmd: ['Meta', 'MetaLeft', 91], command: ['Meta', 'MetaLeft', 91],
  win: ['Meta', 'MetaLeft', 91], super: ['Meta', 'MetaLeft', 91],
  metaleft: ['Meta', 'MetaLeft', 91], metaright: ['Meta', 'MetaRight', 91],
};

function splitChord(keys) {
  const raw = String(keys || '');
  if (!raw) return [];
  if (raw === ' ') return ['space'];
  const hadTrailingSpace = /\+\s+$/.test(raw);
  const trimmed = raw.trim();
  if (!trimmed) return [];
  if (trimmed === '+') return ['+'];
  const safe = trimmed.replace(/numpad\s*\+/gi, 'numpadadd');
  let list;
  if (/\+\s*\+$/.test(safe)) {
    const head = safe.replace(/\+\s*\+$/, '');
    list = [...head.split('+'), '+'];
  } else {
    list = safe.split('+');
  }
  const out = list.map((part) => {
    const t = part.trim().toLowerCase();
    if (t.length <= 1) return t;
    return t.replace(/[\s_-]+/g, '');
  }).filter(Boolean);
  if (hadTrailingSpace) out.push('space');
  return out;
}

const SHIFT_DIGITS = { '0': ')', '1': '!', '2': '@', '3': '#', '4': '$', '5': '%', '6': '^', '7': '&', '8': '*', '9': '(' };

/** { key, code, keyCode, text, modifiers } for "ctrl+shift+k", or null when it can't be read. */
export function parseKeys(keys, extraModifiers = 0) {
  const parts = splitChord(keys);
  if (!parts.length) return null;
  let modifiers = Number(extraModifiers) || 0;
  const last = parts.pop();
  for (const part of parts) {
    if (!(part in MODIFIERS)) return null;
    modifiers |= MODIFIERS[part];
  }
  if (last in STANDALONE_MODS) {
    const [key, code, keyCode] = STANDALONE_MODS[last];
    return { key, code, keyCode, text: undefined, modifiers };
  }
  if (last in NAMED) {
    const [key, code, keyCode, text] = NAMED[last];
    return { key, code, keyCode, text: modifiers & 7 ? undefined : text, modifiers };
  }
  if (/^f([1-9]|1[0-9]|2[0-4])$/.test(last)) {
    const n = Number(last.slice(1));
    return { key: `F${n}`, code: `F${n}`, keyCode: 111 + n, text: undefined, modifiers };
  }
  if (/^numpad([0-9])$/.test(last)) {
    const d = Number(last.slice(6));
    return { key: String(d), code: `Numpad${d}`, keyCode: 96 + d, text: modifiers & 7 ? undefined : String(d), modifiers };
  }
  if (last in PUNCTUATION) {
    const [baseKey, code, keyCode, shiftedKey] = PUNCTUATION[last];
    const key = modifiers & 8 ? shiftedKey : baseKey;
    return { key, code, keyCode, text: modifiers & 7 ? undefined : key, modifiers };
  }
  if (last.length === 1) {
    const upper = last.toUpperCase();
    const letter = /[a-z]/.test(last);
    const digit = /[0-9]/.test(last);
    const resolved = letter
      ? (modifiers & 8 ? upper : last)
      : digit
        ? (modifiers & 8 ? SHIFT_DIGITS[last] : last)
        : last;
    return {
      key: resolved, code: letter ? `Key${upper}` : digit ? `Digit${last}` : '',
      keyCode: letter || digit ? upper.charCodeAt(0) : 0,
      text: modifiers & 7 ? undefined : resolved, modifiers,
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
