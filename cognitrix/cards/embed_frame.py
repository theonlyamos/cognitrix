"""Sandboxed document host for interactive Show Card ``embed`` blocks.

An embed runs inside an iframe served from ``GET /api/v1/card-embed-frame`` so
the browser applies this response's own restrictive ``Content-Security-Policy``
rather than inheriting the parent SPA's ``script-src 'self'`` policy (which
blocks inline scripts in ``srcDoc`` iframes).

Security properties enforced by the HTTP response headers:
- ``sandbox allow-scripts`` (no ``allow-same-origin``, ``allow-popups``,
  ``allow-forms``, ``allow-modals``, or ``allow-top-navigation``): opaque origin
  even if navigated to directly.
- ``default-src 'none'`` + ``connect-src 'none'`` + ``img-src data: blob:`` +
  ``font-src data:`` + ``frame-src 'none'`` + ``worker-src 'none'`` +
  ``form-action 'none'`` + ``base-uri 'none'``: zero network exfiltration.
- ``script-src 'unsafe-inline'`` (no ``'self'``, no ``'unsafe-eval'``, no CDNs):
  allows only inline scripts delivered by the parent Cognitrix window via
  ``postMessage``.
- ``frame-ancestors`` restricted to Cognitrix's own trusted web/desktop origins.
"""
from __future__ import annotations

from cognitrix.artifact_pages.frame import _ancestors
from cognitrix.cards.spec import MAX_EMBED_HTML

CARD_EMBED_FRAME_PATH = '/api/v1/card-embed-frame'
MAX_EMBED_HTML_BYTES = MAX_EMBED_HTML

CARD_EMBED_META_CSP = (
    "default-src 'none'; "
    "script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; "
    "img-src data: blob:; "
    "font-src data:; "
    "connect-src 'none'; "
    "frame-src 'none'; "
    "worker-src 'none'; "
    "form-action 'none'; "
    "base-uri 'none'"
)


def card_embed_csp() -> str:
    """HTTP Content-Security-Policy header for the card embed frame."""
    return f'{CARD_EMBED_META_CSP}; frame-ancestors {_ancestors()}; sandbox allow-scripts'


SHELL_SCRIPT = r"""(function(){
  var TOKEN_NAME_RE = /^--[a-z0-9-]+$/;
  var UNSAFE_VAL_RE = /[;{}\\\r\n\u0000-\u001f\u007f]|url\s*\(/i;
  var MAX_HTML_BYTES = __MAX_HTML_BYTES__;
  var textEncoder = typeof TextEncoder === 'function' ? new TextEncoder() : null;
  var rendered = false;

  function utf8ByteLength(str) {
    if (textEncoder) return textEncoder.encode(str).length;
    var bytes = 0;
    for (var i = 0; i < str.length; i++) {
      var code = str.charCodeAt(i);
      if (code < 0x80) {
        bytes += 1;
      } else if (code < 0x800) {
        bytes += 2;
      } else if (code >= 0xd800 && code <= 0xdbff && i + 1 < str.length) {
        var next = str.charCodeAt(i + 1);
        if (next >= 0xdc00 && next <= 0xdfff) {
          bytes += 4;
          i++;
        } else {
          bytes += 3;
        }
      } else {
        bytes += 3;
      }
    }
    return bytes;
  }

  function isValidHtml(rawHtml) {
    return typeof rawHtml === 'string' && utf8ByteLength(rawHtml) <= MAX_HTML_BYTES;
  }

  function applyTheme(d) {
    if (!d || typeof d !== 'object') return;
    var root = document.documentElement;
    var appliedTokens = {};
    if (d.tokens && typeof d.tokens === 'object' && !Array.isArray(d.tokens)) {
      var keys = Object.keys(d.tokens);
      for (var i = 0; i < keys.length; i++) {
        var k = keys[i];
        var v = d.tokens[k];
        if (TOKEN_NAME_RE.test(k) && typeof v === 'string') {
          v = v.trim();
          if (v && v.length <= 256 && !UNSAFE_VAL_RE.test(v)) {
            root.style.setProperty(k, v);
            appliedTokens[k] = v;
          }
        }
      }
    }
    if (typeof d.reduceMotion === 'boolean') {
      root.classList.toggle('reduce-motion', d.reduceMotion);
      root.dataset.cognitrixReduceMotion = d.reduceMotion ? 'true' : 'false';
    }
    if (d.theme === 'dark' || d.theme === 'light') {
      var dark = d.theme === 'dark';
      root.classList.toggle('dark', dark);
      root.style.colorScheme = dark ? 'dark' : 'light';
      root.dataset.cognitrixTheme = d.theme;
      try {
        window.dispatchEvent(new CustomEvent('cognitrix:theme', {
          detail: {
            theme: d.theme,
            tokens: appliedTokens,
            reduceMotion: root.dataset.cognitrixReduceMotion === 'true'
          }
        }));
      } catch (_) {}
    }
  }

  function runScript(oldScript, targetParent, replaceInPlace) {
    if (oldScript.hasAttribute && oldScript.hasAttribute('src')) {
      if (replaceInPlace && oldScript.parentNode) oldScript.parentNode.removeChild(oldScript);
      return;
    }
    var s = document.createElement('script');
    var t = oldScript.getAttribute ? oldScript.getAttribute('type') : '';
    if (t) s.setAttribute('type', t);
    s.textContent = oldScript.textContent || '';
    if (replaceInPlace && oldScript.parentNode) {
      oldScript.parentNode.replaceChild(s, oldScript);
    } else if (targetParent) {
      targetParent.appendChild(s);
    }
  }

  function mountHtml(rawHtml) {
    if (!isValidHtml(rawHtml)) return false;
    var parser = new DOMParser();
    var parsed = parser.parseFromString(rawHtml, 'text/html');
    var headScripts = [];
    if (parsed.head) {
      var headNodes = Array.prototype.slice.call(parsed.head.childNodes);
      for (var i = 0; i < headNodes.length; i++) {
        var hn = headNodes[i];
        if (hn.nodeType !== 1) continue;
        var htag = hn.tagName ? hn.tagName.toLowerCase() : '';
        if (htag === 'style') {
          document.head.appendChild(document.importNode(hn, true));
        } else if (htag === 'script') {
          headScripts.push(hn);
        }
      }
    }
    while (document.body.firstChild) {
      document.body.removeChild(document.body.firstChild);
    }
    if (parsed.body) {
      var bodyNodes = Array.prototype.slice.call(parsed.body.childNodes);
      for (var j = 0; j < bodyNodes.length; j++) {
        document.body.appendChild(document.importNode(bodyNodes[j], true));
      }
    }
    for (var k = 0; k < headScripts.length; k++) {
      runScript(headScripts[k], document.head, false);
    }
    var bodyScripts = Array.prototype.slice.call(document.body.querySelectorAll('script'));
    for (var m = 0; m < bodyScripts.length; m++) {
      runScript(bodyScripts[m], null, true);
    }
    try { document.dispatchEvent(new Event('DOMContentLoaded', { bubbles: true })); } catch (_) {}
    try { window.dispatchEvent(new Event('load')); } catch (_) {}
    return true;
  }

  window.addEventListener('message', function(e) {
    if (window.parent === window) return;
    if (!e || e.source !== window.parent) return;
    var d = e.data;
    if (!d || typeof d !== 'object' || d.cognitrix !== 1) return;
    if (d.type === 'theme') {
      applyTheme(d);
    } else if (d.type === 'render') {
      if (rendered || !isValidHtml(d.html)) return;
      rendered = true;
      applyTheme(d);
      mountHtml(d.html);
    }
  });

  if (window.parent !== window) {
    try { window.parent.postMessage({ cognitrix: 1, type: 'ready' }, '*'); } catch (_) {}
  }
})();""".replace('__MAX_HTML_BYTES__', str(MAX_EMBED_HTML_BYTES))


def render_shell() -> str:
    """Return the static sandboxed host document for card embeds."""
    return '\n'.join([
        '<!doctype html>',
        '<html>',
        '<head>',
        '<meta charset="utf-8">',
        f'<meta http-equiv="Content-Security-Policy" content="{CARD_EMBED_META_CSP}">',
        '<style>',
        'html,body{margin:0;padding:0;background:var(--panel);color:var(--fg);font-family:var(--font-ui,system-ui,sans-serif);}',
        'html.reduce-motion *,html.reduce-motion ::before,html.reduce-motion ::after{animation-duration:.001ms!important;animation-iteration-count:1!important;transition-duration:.001ms!important;}',
        '@media (prefers-reduced-motion:reduce){*,::before,::after{animation-duration:.001ms!important;animation-iteration-count:1!important;transition-duration:.001ms!important;}}',
        '</style>',
        '</head>',
        '<body>',
        f'<script>{SHELL_SCRIPT}</script>',
        '</body>',
        '</html>',
    ])
