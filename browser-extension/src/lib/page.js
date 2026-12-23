// Reading the page the person is on. `readPage` runs inside the page (it is
// injected with chrome.scripting), so it must stand alone: no imports, no
// outer variables. It only runs when the person asks about or sends a page.

export const MAX_TEXT = 120000;

export function readPage(maxText) {
  const limit = Number(maxText) || 120000;
  const TEXT_NODE = 3;
  const ELEMENT_NODE = 1;
  const selection = String(window.getSelection ? window.getSelection() : '').trim().slice(0, 8000);
  const skip = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'SVG', 'CANVAS', 'OBJECT', 'EMBED',
    'NAV', 'FOOTER', 'ASIDE', 'FORM', 'BUTTON', 'SELECT', 'DIALOG']);
  const block = new Set(['P', 'DIV', 'SECTION', 'ARTICLE', 'MAIN', 'HEADER', 'LI', 'UL', 'OL', 'TR', 'TABLE', 'PRE',
    'BLOCKQUOTE', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'BR', 'HR', 'DT', 'DD', 'FIGCAPTION', 'DETAILS', 'SUMMARY']);
  const hidden = (el) => {
    if (el.hidden || el.getAttribute?.('aria-hidden') === 'true') return true;
    const type = el.tagName === 'INPUT' ? String(el.type || '').toLowerCase() : '';
    if (type === 'password' || type === 'hidden') return true;
    const view = el.ownerDocument?.defaultView || window;
    const style = view.getComputedStyle(el);
    return style.display === 'none' || style.visibility === 'hidden';
  };
  // Shown at all: neither it nor anything it sits in is hidden (a closed
  // dialog's article, the last page's <main> a single-page app left behind).
  const shown = (el) => {
    for (let at = el; at && at !== document.documentElement;) {
      if (at.nodeType === ELEMENT_NODE && hidden(at)) return false;
      at = at.parentElement || (at.getRootNode && at.getRootNode().host) || null;
    }
    return true;
  };
  const pick = () => {
    const main = Array.from(document.querySelectorAll('main, [role="main"]')).filter(shown)[0];
    const articles = Array.from(document.querySelectorAll('article')).filter(shown);
    const article = articles.sort((a, b) => (b.innerText || '').length - (a.innerText || '').length)[0];
    const bodyLength = (document.body?.innerText || '').length;
    for (const candidate of [article, main]) {
      // Only when it holds most of what the page says: a small <article> on a
      // big page (one comment, one card) is not the page.
      if (candidate && (candidate.innerText || '').length > Math.max(400, bodyLength * 0.4)) return candidate;
    }
    return document.body;
  };
  const parts = [];
  let size = 0;
  const walk = (node, keepChrome, depth = 0) => {
    if (!node || size > limit) return;
    if (node.nodeType === TEXT_NODE) {
      const text = String(node.nodeValue || '').replace(/\s+/g, ' ');
      if (text.trim()) {
        parts.push(text);
        size += text.length;
      }
      return;
    }
    if (node.nodeType !== ELEMENT_NODE) return;
    const tag = node.tagName.toUpperCase();
    if (tag === 'IFRAME' || tag === 'FRAME') {
      if (hidden(node) || depth >= 4) return;
      let frameDoc = null;
      let crossOrigin = false;
      try {
        frameDoc = node.contentDocument || null;
        if (!frameDoc) crossOrigin = true;
      } catch {
        crossOrigin = true;
      }
      if (frameDoc) {
        if (frameDoc.body) {
          parts.push('\n');
          walk(frameDoc.body, keepChrome, depth + 1);
          parts.push('\n');
        }
      } else if (crossOrigin) {
        const label = node.getAttribute?.('title') || node.getAttribute?.('src') || 'embedded frame';
        const note = `\n[Cross-origin iframe: ${String(label).slice(0, 120)}]\n`;
        parts.push(note);
        size += note.length;
      }
      return;
    }
    if (skip.has(tag) && !(keepChrome && (tag === 'FORM' || tag === 'ASIDE'))) return;
    if (hidden(node)) return;
    const isBlock = block.has(tag);
    if (isBlock) parts.push('\n');
    if (/^H[1-6]$/.test(tag)) parts.push('#'.repeat(Number(tag[1])) + ' ');
    if (tag === 'LI') parts.push('- ');
    if (node.shadowRoot) {
      for (const child of node.shadowRoot.childNodes || []) walk(child, keepChrome, depth);
    }
    for (const child of node.childNodes || []) walk(child, keepChrome, depth);
    if (tag === 'TD' || tag === 'TH') parts.push(' | ');
    if (isBlock) parts.push('\n');
  };
  const read = (root) => {
    parts.length = 0;
    size = 0;
    walk(root, root !== document.body, 0);
    return parts.join('').replace(/[ \t]+\n/g, '\n').replace(/\n[ \t]+/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
  };
  const root = pick();
  let text = root ? read(root) : '';
  // A thin <main> or <article>: read the whole page instead, with the same things left out.
  if (text.length < 200 && document.body && root !== document.body) text = read(document.body);
  return {
    url: location.href,
    title: document.title || '',
    doc: performance.timeOrigin, // which load of the page this was read from
    selection,
    text: text.slice(0, limit),
  };
}
