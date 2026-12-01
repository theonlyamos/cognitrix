// Steps that need the person's OK every time, whatever site is allowed:
// pressing something that sends, posts, pays, deletes or submits, and typing
// into a password or card field. The page side (driver.js) describes the
// control at the moment it is used; these decide from that description.

const WORDS = ['send', 'post', 'publish', 'pay', 'buy', 'purchase', 'order', 'checkout', 'check out', 'transfer',
  'delete', 'remove', 'submit', 'confirm', 'donate', 'book', 'subscribe', 'unsubscribe', 'merge', 'sign up',
  'place order', 'tweet', 'reply', 'share', 'withdraw', 'cancel subscription', 'close account', 'deactivate'];

function reads(name) {
  const text = ` ${String(name || '').toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim()} `;
  return WORDS.find((word) => text.includes(` ${word} `)) || '';
}

function quoted(name) {
  const text = String(name || '').replace(/\s+/g, ' ').trim().slice(0, 60);
  return text ? `“${text}”` : 'a control';
}

/** A field that holds a secret: a password, or a card's number or code. */
export function secretField(el) {
  if (!el) return '';
  const type = String(el.type || '').toLowerCase();
  const hint = `${el.autocomplete || ''} ${el.nameAttr || ''} ${el.id || ''}`.toLowerCase();
  if (type === 'password' || /current-password|new-password/.test(hint)) return 'password';
  if (/\bcc-(number|csc|exp)|card.?(number|num|no)\b|\b(cvc|cvv|ccnum|cardnumber|securitycode)\b/.test(hint)) return 'card';
  return '';
}

/** Why clicking this needs the person's OK, as a short description, or ''.
 *  el: { role, name, type, tag, form: { method, secret } | null } */
export function clickNeedsOk(el, site) {
  if (!el) return '';
  const where = site ? ` on ${site}` : '';
  const submits = (el.tag === 'button' && (el.type === 'submit' || (!el.type && el.form)))
    || (el.tag === 'input' && (el.type === 'submit' || el.type === 'image'));
  if (submits && el.form && (el.form.method === 'post' || el.form.secret)) {
    return `Press ${quoted(el.name)}${where}, which submits a form`;
  }
  if (!['button', 'link', 'menuitem', 'tab', 'option', 'switch', 'checkbox', 'radio'].includes(el.role) && !submits) return '';
  if (el.role === 'link' && !el.scripted) return ''; // an ordinary link only goes somewhere
  return reads(el.name) ? `Press ${quoted(el.name)}${where}` : '';
}

/** Why pressing Enter or Space on the focused control needs the person's OK, or '':
 *  on a button or link it is a click, and Enter in a form field submits. */
export function keyNeedsOk(el, site, enter = true) {
  return clickNeedsOk(el, site) || (enter ? enterNeedsOk(el, site) : '');
}

/** Why typing into this field needs the person's OK, or ''. */
export function typeNeedsOk(el, site) {
  const kind = secretField(el);
  if (!kind) return '';
  return `Type into the ${kind === 'card' ? 'card details' : 'password'} field${site ? ` on ${site}` : ''}`;
}

/** Why pressing Enter in this field needs the person's OK, or ''. */
export function enterNeedsOk(el, site) {
  if (!el) return '';
  const where = site ? ` on ${site}` : '';
  if (el.form && (el.form.method === 'post' || el.form.secret) && el.tag !== 'textarea') {
    return `Press Enter in ${quoted(el.name || 'a form field')}${where}, which submits a form`;
  }
  if (el.editable) return `Press Enter in ${quoted(el.name || 'a message box')}${where}, which may send it`;
  return '';
}
