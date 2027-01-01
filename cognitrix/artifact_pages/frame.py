"""The document an artifact page is shown in.

A page runs inside a sandboxed iframe served by ``/artifact-frame/...``: the
response's own Content-Security-Policy gives it an opaque origin (``sandbox``
without ``allow-same-origin``), so a page can never read the app's storage,
call the API as the viewer, or reach other websites (``connect-src 'none'``).
It may load scripts from a few public CDNs and fonts from Google Fonts.

A small runtime is put in front of the page's own code. It talks to the
Cognitrix window around it with ``postMessage``:

- ``window.cognitrix.ask/data/download/apps``: the page powers. The window
  checks the page declared the power and the viewer allowed it, then calls
  the API on the viewer's behalf and posts back the answer.
- comment mode: the window asks for a click, the runtime answers with where
  on the page it landed and the text there; the window sends the comment
  pins to draw.
- the page's height and theme.
"""
from __future__ import annotations

import html
import json
import os
import re
from datetime import UTC, datetime, timedelta

import jwt

from cognitrix.common.constants import JWT_ALGORITHM, JWT_SECRET_KEY

TOKEN_MINUTES = 120
_AUDIENCE = 'cognitrix-artifact-frame'
CDN_HOSTS = (
    'https://cdnjs.cloudflare.com', 'https://cdn.jsdelivr.net', 'https://unpkg.com',
    'https://cdn.tailwindcss.com', 'https://code.jquery.com',
)
MARKED_URL = 'https://cdn.jsdelivr.net/npm/marked@12.0.2/marked.min.js'
MARKED_INTEGRITY = 'sha384-/TQbtLCAerC3jgaim+N78RZSDYV7ryeoBCVqTuzRrFec2akfBkHS7ACQ3PQhvMVi'
MERMAID_URL = 'https://cdn.jsdelivr.net/npm/mermaid@11.17.2/dist/mermaid.min.js'
MERMAID_INTEGRITY = 'sha384-EOXBFmc3gx5mb+vn0vPvvGqACToJD24hhacX5Yx+8NUUQrHIle/Qi5Bg9o3zKwW2'
_MERMAID_FENCE = re.compile(
    r'(?m)^(?:[ \t]*(?:>|(?:[-*+]|\d{1,9}[.)])[ \t]))*[ \t]*(`{3,}|~{3,})[ \t]*mermaid(?=$|[ \t])',
    re.IGNORECASE,
)


def _has_mermaid(source: str) -> bool:
    return bool(_MERMAID_FENCE.search(source or ''))


def _key() -> str:
    # A key of its own: a frame token is never a sign-in token, and the
    # other way round.
    return f'{JWT_SECRET_KEY}:artifact-frame'


def frame_token(page_id: str, version: int, viewer: str, *, version_id: str = '') -> str:
    payload: dict[str, object] = {
        'p': str(page_id), 'v': int(version), 'u': str(viewer), 'aud': _AUDIENCE,
        'exp': datetime.now(UTC) + timedelta(minutes=TOKEN_MINUTES),
    }
    if version_id:
        payload['vid'] = str(version_id)
    return jwt.encode(payload, _key(), algorithm=JWT_ALGORITHM)


def read_token(token: str) -> dict | None:
    try:
        return jwt.decode(token, _key(), algorithms=[JWT_ALGORITHM], audience=_AUDIENCE)
    except jwt.PyJWTError:
        return None


def _ancestors() -> str:
    """Who may show a page in a frame: the app itself, the origins the API
    already trusts for the web app (a dev server), and the desktop window."""
    from cognitrix.config import settings

    allowed = ["'self'"]
    allowed += [
        o for o in settings.cors_origins
        if o.startswith(('http://', 'https://')) and not any(c in o for c in (' ', ';', '\r', '\n'))
    ]
    if os.environ.get('COGNITRIX_DESKTOP') == '1':
        allowed += ['tauri://localhost', 'http://tauri.localhost', 'https://tauri.localhost']
    return ' '.join(dict.fromkeys(allowed))


def content_security_policy(fmt: str = 'html') -> str:
    if fmt == 'markdown':
        return (
            "default-src 'none'; "
            "script-src 'unsafe-inline' https://cdn.jsdelivr.net; "
            "style-src 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src data: https://fonts.gstatic.com; "
            "img-src data: blob:; media-src data: blob:; "
            "connect-src 'none'; frame-src 'none'; worker-src 'none'; "
            "form-action 'none'; base-uri 'none'; "
            f"frame-ancestors {_ancestors()}; "
            "sandbox allow-scripts allow-popups"
        )
    cdns = ' '.join(CDN_HOSTS)
    return (
        "default-src 'none'; "
        f"script-src 'unsafe-inline' 'unsafe-eval' {cdns}; "
        f"style-src 'unsafe-inline' https://fonts.googleapis.com {cdns}; "
        f"font-src data: https://fonts.gstatic.com {cdns}; "
        "img-src data: blob:; media-src data: blob:; "
        "connect-src 'none'; frame-src 'none'; worker-src blob:; "
        "form-action 'none'; base-uri 'none'; "
        f"frame-ancestors {_ancestors()}; "
        "sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox allow-modals allow-forms"
    )


RUNTIME = r"""
(function(){
  var pending = {}, seq = 0, picking = false, pinLayer = null, lastPins = [];
  function call(kind, payload){
    return new Promise(function(resolve, reject){
      var id = 'c' + (++seq);
      pending[id] = {resolve: resolve, reject: reject};
      parent.postMessage({cognitrix: 1, type: 'call', id: id, kind: kind, payload: payload || {}}, '*');
    });
  }
  window.addEventListener('message', function(e){
    if (e.source !== parent) return;
    var m = e.data || {};
    if (!m.cognitrix) return;
    if (m.type === 'result' && pending[m.id]) {
      var p = pending[m.id]; delete pending[m.id];
      if (m.error) p.reject(new Error(m.error)); else p.resolve(m.value);
    } else if (m.type === 'pick') {
      picking = !!m.on;
      document.documentElement.style.cursor = picking ? 'crosshair' : '';
    } else if (m.type === 'pins') {
      lastPins = m.pins || [];
      drawPins(lastPins);
    } else if (m.type === 'theme') {
      var appliedTokens = {};
      if (m.tokens && typeof m.tokens === 'object' && !Array.isArray(m.tokens)) {
        Object.keys(m.tokens).forEach(function(k){
          if (!/^--[a-z0-9-]+$/.test(k)) return;
          var v = m.tokens[k];
          if (typeof v !== 'string') return;
          v = v.trim();
          if (!v || v.length > 256) return;
          if (/[;{}\\\r\n\u0000-\u001f\u007f]|url\s*\(/i.test(v)) return;
          document.documentElement.style.setProperty(k, v);
          appliedTokens[k] = v;
        });
      }
      if (typeof m.reduceMotion === 'boolean') {
        document.documentElement.dataset.cognitrixReduceMotion = m.reduceMotion ? 'true' : 'false';
      }
      if (m.theme === 'light' || m.theme === 'dark') {
        document.documentElement.dataset.cognitrixTheme = m.theme;
        window.dispatchEvent(new CustomEvent('cognitrix:theme', {detail: {theme: m.theme, tokens: appliedTokens, reduceMotion: document.documentElement.dataset.cognitrixReduceMotion === 'true'}}));
      }
    }
  });
  function size(){
    var d = document.documentElement;
    return {w: Math.max(d.scrollWidth, 1), h: Math.max(d.scrollHeight, document.body ? document.body.scrollHeight : 0, 1)};
  }
  function visibleText(node){
    if (!node) return '';
    var tag = node.tagName ? node.tagName.toLowerCase() : '';
    if (tag === 'style' || tag === 'script') return '';
    if (node.nodeType === 3) return node.nodeValue || '';
    var out = '';
    for (var c = node.firstChild; c; c = c.nextSibling) {
      var part = visibleText(c);
      if (part) out += (out ? ' ' : '') + part;
    }
    return out;
  }
  document.addEventListener('click', function(e){
    if (!picking) return;
    e.preventDefault(); e.stopPropagation();
    var s = size();
    var el = e.target;
    // The words under the pointer, not the whole table or section around them.
    try {
      var r = document.caretRangeFromPoint ? document.caretRangeFromPoint(e.clientX, e.clientY) : null;
      if (!r && document.caretPositionFromPoint) {
        var cp = document.caretPositionFromPoint(e.clientX, e.clientY);
        r = cp ? {startContainer: cp.offsetNode} : null;
      }
      var node = r && r.startContainer;
      if (node) el = node.nodeType === 3 ? node.parentElement : node;
    } catch (_) {}
    var inMermaid = !!(el && ((typeof SVGElement !== 'undefined' && el instanceof SVGElement) || (el.closest && (el.closest('svg') || el.closest('.md-mermaid')))));
    var rawText = inMermaid ? visibleText(el) : (el && (el.innerText || el.textContent) || '');
    var text = rawText.replace(/\s+/g, ' ').trim().slice(0, 160);
    if (!text && inMermaid) text = 'Mermaid diagram';
    picking = false;
    document.documentElement.style.cursor = '';
    parent.postMessage({cognitrix: 1, type: 'picked', anchor: {x: e.pageX / s.w, y: e.pageY / s.h, text: text}}, '*');
  }, true);
  // Links to other sites leave the frame: a new tab on the web, the default
  // browser in the desktop app. A page loaded inside the frame would just
  // show a blank box (most sites refuse to be framed).
  document.addEventListener('click', function(e){
    if (picking || e.defaultPrevented) return;
    var a = e.target && e.target.closest ? e.target.closest('a[href]') : null;
    if (!a || a.hasAttribute('download')) return;
    var href = a.getAttribute('href') || '';
    if (/^(https?:|mailto:)/i.test(href) && a.target !== '_blank') {
      a.target = '_blank';
      a.rel = 'noopener noreferrer';
    }
  });
  function drawPins(pins){
    if (!document.body) return;
    if (!pinLayer) {
      pinLayer = document.createElement('div');
      pinLayer.setAttribute('aria-hidden', 'true');
      pinLayer.setAttribute('data-cognitrix-pin-layer', '1');
      pinLayer.style.cssText = 'position:absolute;left:0;top:0;width:0;height:0;z-index:2147483646';
      document.body.appendChild(pinLayer);
      if (getComputedStyle(document.body).position === 'static') document.body.style.position = 'relative';
    }
    pinLayer.innerHTML = '';
    var s = size();
    // A pin left on an older version follows the words it was put on, when the
    // page still has them; otherwise it stays where it was.
    function findSpot(text){
      var want = String(text || '').replace(/\s+/g, ' ').trim();
      if (want.length < 4) return null;
      var head = want.slice(0, 60), best = null, bestLen = Infinity;
      var all = document.body.getElementsByTagName('*');
      for (var i = 0; i < all.length && i < 6000; i++) {
        var el = all[i];
        if (el === pinLayer || pinLayer.contains(el)) continue;
        var t = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
        if (!t || t.length >= bestLen) continue;
        if (t.slice(0, 160) === want || t.indexOf(head) === 0) { best = el; bestLen = t.length; }
      }
      if (!best) return null;
      var r = best.getBoundingClientRect();
      if (!r.width && !r.height) return null;
      return {x: r.left + window.pageXOffset + Math.min(14, r.width / 2), y: r.top + window.pageYOffset + Math.min(14, r.height / 2)};
    }
    pins.forEach(function(p){
      var spot = p.moved ? findSpot(p.text) : null;
      var left = spot ? spot.x : p.x * s.w, top = spot ? spot.y : p.y * s.h;
      var b = document.createElement('button');
      b.type = 'button';
      b.textContent = p.n;
      b.title = p.title || '';
      b.style.cssText = 'position:absolute;width:22px;height:22px;margin:-22px 0 0 0;border-radius:50% 50% 50% 4px;border:0;' +
        'background:' + (p.active ? '#c6f24e' : '#16181a') + ';color:' + (p.active ? '#0b0c0e' : '#f4f4f2') + ';font:600 11px ui-monospace,monospace;' +
        'box-shadow:0 2px 8px rgba(0,0,0,.3);cursor:pointer;left:' + left + 'px;top:' + top + 'px';
      b.addEventListener('click', function(ev){ ev.stopPropagation(); parent.postMessage({cognitrix: 1, type: 'pin', id: p.id}, '*'); });
      pinLayer.appendChild(b);
    });
  }
  var lastH = 0;
  function report(){
    var h = size().h;
    if (Math.abs(h - lastH) > 2) {
      lastH = h;
      parent.postMessage({cognitrix: 1, type: 'size', height: h}, '*');
      if (lastPins.length) drawPins(lastPins);
    }
  }
  window.addEventListener('load', function(){ report(); parent.postMessage({cognitrix: 1, type: 'ready'}, '*'); });
  window.addEventListener('cognitrix:resize', report);
  setInterval(report, 1000);
  var json = function(v){ return JSON.stringify(v === undefined ? null : v); };
  var parse = function(t){ try { return t == null ? null : JSON.parse(t); } catch (e) { return t; } };
  window.cognitrix = {
    ask: function(prompt){ return call('ask', {prompt: String(prompt || '')}); },
    data: {
      get: function(key, opts){ return call('data.get', {key: key, shared: !!(opts && opts.shared)}).then(parse); },
      set: function(key, value, opts){ return call('data.set', {key: key, value: json(value), shared: !!(opts && opts.shared)}); },
      remove: function(key, opts){ return call('data.remove', {key: key, shared: !!(opts && opts.shared)}); },
      list: function(opts){ return call('data.list', {shared: !!(opts && opts.shared)}).then(function(all){
        var out = {}; Object.keys(all || {}).forEach(function(k){ out[k] = parse(all[k]); }); return out; }); }
    },
    download: function(filename, content, mimeType){
      return call('download', {filename: String(filename || 'download.txt'), content: String(content == null ? '' : content), mime: String(mimeType || 'text/plain')});
    },
    apps: {
      list: function(){ return call('apps.list', {}); },
      call: function(app, tool, args){ return call('apps.call', {app: app, tool: tool, arguments: args || {}}); }
    }
  };
})();
"""

BASE_STYLE = """
:root{color-scheme:light dark}
:root[data-cognitrix-theme="light"]{color-scheme:light}
:root[data-cognitrix-theme="dark"]{color-scheme:dark}
html,body{margin:0}
body{font-family:'Space Grotesk',-apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,sans-serif;line-height:1.6;background:#fff;color:#16181a}
@media (prefers-color-scheme:dark){body{background:#141619;color:#f4f4f2}}
:root[data-cognitrix-theme="light"] body{background:#fff;color:#16181a}
:root[data-cognitrix-theme="dark"] body{background:#141619;color:#f4f4f2}
:root[data-cognitrix-reduce-motion="true"] *,:root[data-cognitrix-reduce-motion="true"] ::before,:root[data-cognitrix-reduce-motion="true"] ::after{animation-duration:.001ms !important;animation-iteration-count:1 !important;transition-duration:.001ms !important}
@media print{:root[data-cognitrix-theme] body,body{background:#fff;color:#16181a}[data-cognitrix-pin-layer]{display:none !important}}
"""

MARKDOWN_STYLE = """
.md{max-width:760px;margin:0 auto;padding:28px 22px 60px;font-size:15.5px}
.md h1{font-size:28px;line-height:1.25;margin:0 0 14px}
.md h2{font-size:21px;margin:30px 0 10px}
.md h3{font-size:17px;margin:24px 0 8px}
.md a{color:#4e6b00}
.md code{font-family:'JetBrains Mono',ui-monospace,monospace;font-size:.88em;background:rgba(127,127,127,.15);padding:1px 5px;border-radius:4px}
.md pre{background:rgba(127,127,127,.12);padding:14px 16px;border-radius:8px;overflow:auto}
.md pre code{background:none;padding:0}
.md table{border-collapse:collapse;width:100%;font-size:14px;margin:14px 0}
.md th,.md td{border-bottom:1px solid rgba(127,127,127,.25);padding:7px 9px;text-align:left}
.md blockquote{margin:14px 0;padding:2px 16px;border-left:3px solid #c6f24e;color:inherit;opacity:.85}
.md img{max-width:100%}
.md .raw{white-space:pre-wrap;font-family:inherit}
.md-mermaid{margin:16px 0;overflow-x:auto}
.md-mermaid svg{display:block;margin:0 auto;max-width:100%;height:auto}
.md-mermaid-fallback{margin-top:6px;font-size:12px;opacity:.65}
@media (prefers-color-scheme:dark){.md a{color:#c6f24e}}
:root[data-cognitrix-theme="light"] .md a{color:#4e6b00}
:root[data-cognitrix-theme="dark"] .md a{color:#c6f24e}
@media print{.md{max-width:none;padding:0;font-size:11.5pt}.md h1,.md h2,.md h3,.md h4,.md h5,.md h6{break-after:avoid;page-break-after:avoid}.md tr,.md figure,.md-mermaid{break-inside:avoid;page-break-inside:avoid}.md thead{display:table-header-group}.md pre{white-space:pre-wrap;word-break:break-word}:root[data-cognitrix-theme] .md a,.md a{color:#16181a;text-decoration:underline}}
"""

_FULL_DOC_PRINT_STYLE = '<style>@media print{[data-cognitrix-pin-layer]{display:none !important}}</style>'


def _runtime_tag() -> str:
    return f'<script>{RUNTIME}</script>'


def render(source: str, fmt: str, title: str) -> str:
    """The full document for one version of a page."""
    safe_title = html.escape(title or 'Artifact')
    if fmt in ('sheet', 'whiteboard'):
        # Read-only view (public links, viewers, the dashboard); editors use the app's own editor.
        from cognitrix.artifact_pages import documents

        return (
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{safe_title}</title><style>{BASE_STYLE}</style>{_runtime_tag()}</head>'
            f'<body>{documents.render(fmt, source)}</body></html>'
        )
    if fmt == 'markdown':
        payload = json.dumps(source).replace('</', '<\\/')
        mermaid_tag = (
            f'<script src="{MERMAID_URL}" integrity="{MERMAID_INTEGRITY}" crossorigin="anonymous"></script>'
            if _has_mermaid(source)
            else ''
        )
        return (
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
            'script-src \'unsafe-inline\' https://cdn.jsdelivr.net; '
            'style-src \'unsafe-inline\' https://fonts.googleapis.com; '
            'font-src data: https://fonts.gstatic.com; '
            'img-src data: blob:; media-src data: blob:; '
            'connect-src \'none\'; object-src \'none\'; form-action \'none\'; base-uri \'none\'">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{safe_title}</title><style>{BASE_STYLE}{MARKDOWN_STYLE}</style>'
            f'{_runtime_tag()}<script src="{MARKED_URL}" integrity="{MARKED_INTEGRITY}" crossorigin="anonymous"></script>{mermaid_tag}</head>'
            '<body><article class="md" id="md"></article>'
            f'<script>(function(){{var src={payload};var el=document.getElementById("md");'
            'function sanitizeMarkdown(root){'
            'var ALLOWED_TAGS={p:1,br:1,hr:1,h1:1,h2:1,h3:1,h4:1,h5:1,h6:1,ul:1,ol:1,li:1,'
            'blockquote:1,pre:1,code:1,em:1,strong:1,b:1,i:1,u:1,del:1,s:1,mark:1,sub:1,sup:1,'
            'table:1,thead:1,tbody:1,tfoot:1,tr:1,th:1,td:1,caption:1,colgroup:1,col:1,'
            'a:1,img:1,span:1,div:1,details:1,summary:1,input:1,dl:1,dt:1,dd:1,kbd:1,abbr:1,'
            'small:1,figure:1,figcaption:1};'
            'var GLOBAL_ATTRS={class:1,title:1,dir:1,lang:1};'
            'var TAG_ATTRS={a:{href:1,target:1,rel:1},img:{src:1,alt:1,width:1,height:1,loading:1},'
            'ol:{start:1,reversed:1,type:1},li:{value:1},th:{colspan:1,rowspan:1,align:1,scope:1},'
            'td:{colspan:1,rowspan:1,align:1,scope:1},col:{span:1,align:1},colgroup:{span:1,align:1},'
            'details:{open:1},input:{type:1,checked:1,disabled:1}};'
            'function stripAll(n){Array.prototype.slice.call(n.attributes||[]).forEach(function(a){'
            'n.removeAttribute(a.name);'
            'if(a.name.toLowerCase()==="xlink:href"&&n.removeAttributeNS){try{n.removeAttributeNS("http://www.w3.org/1999/xlink","href");}catch(_){}}'
            '});}'
            'root.querySelectorAll("script,iframe,object,embed,style,template,svg,math,foreignobject").forEach(function(n){stripAll(n);n.remove();});'
            'root.querySelectorAll("*").forEach(function(node){'
            'var tag=String(node.tagName||node.tag||"").toLowerCase();'
            'if(!ALLOWED_TAGS[tag]){stripAll(node);node.remove();return;}'
            'var attrs=Array.prototype.slice.call(node.attributes||[]);'
            'if(tag==="input"){var isCb=false,isDis=false;attrs.forEach(function(a){'
            'var k=a.name.toLowerCase();'
            'if(k==="type"&&String(a.value||"").trim().toLowerCase()==="checkbox")isCb=true;'
            'if(k==="disabled")isDis=true;});'
            'if(!isCb||!isDis){stripAll(node);node.remove();return;}}'
            'var allowedForTag=TAG_ATTRS[tag]||{};'
            'attrs.forEach(function(attr){'
            'var name=attr.name.toLowerCase();'
            'var ok=!!(GLOBAL_ATTRS[name]||allowedForTag[name]||/^aria-[a-z0-9-]+$/.test(name)||/^data-[a-z0-9-]+$/.test(name));'
            'if(!ok||name.indexOf("on")===0||name==="style"||name==="srcdoc"||name.indexOf("xlink:")===0){'
            'node.removeAttribute(attr.name);'
            'if(name==="xlink:href"&&node.removeAttributeNS){try{node.removeAttributeNS("http://www.w3.org/1999/xlink","href");}catch(_){}}return;}'
            'if(tag==="a"&&name==="href"){'
            'var clean=String(attr.value||"").replace(/[\\u0000-\\u001f\\u007f]+/g,"").trim();'
            'if(!/^(?:https?:\\/\\/|mailto:|#|\\/(?![\\/\\\\]))/i.test(clean)){node.removeAttribute(attr.name);}return;}'
            'if(tag==="a"&&name==="target"){'
            'if(String(attr.value||"").trim().toLowerCase()!=="_blank"){node.removeAttribute(attr.name);}return;}'
            'if(tag==="img"&&name==="src"){'
            'var srcClean=String(attr.value||"").replace(/[\\u0000-\\u001f\\u007f]+/g,"").trim();'
            'if(!/^(?:data:image\\/(?:png|jpeg|jpg|gif|webp);base64,|\\/(?![\\/\\\\]))/i.test(srcClean)){node.removeAttribute(attr.name);}return;}'
            '});});}'
            'if(window.marked){var tpl=document.createElement("template");'
            'tpl.innerHTML=window.marked.parse(src,{mangle:false,headerIds:false});'
            'sanitizeMarkdown(tpl.content);el.textContent="";el.appendChild(tpl.content);'
            'var blocks=Array.prototype.filter.call(el.querySelectorAll("pre > code"),function(code){'
            'return Array.prototype.some.call(code.classList,function(c){return /^language-mermaid$/i.test(c);});'
            '});'
            'if(blocks.length){'
            'var boxes=[];'
            'blocks.forEach(function(code){'
            'var pre=code.parentElement;if(!pre||!pre.parentNode)return;'
            'var box=document.createElement("div");box.className="md-mermaid";'
            'box.setAttribute("data-mermaid-source",code.textContent||"");'
            'pre.parentNode.insertBefore(box,pre);box.appendChild(pre);boxes.push(box);'
            '});'
            'function isDark(){var t=document.documentElement.dataset.cognitrixTheme;'
            'if(t==="dark")return true;if(t==="light")return false;'
            'return !!(window.matchMedia&&window.matchMedia("(prefers-color-scheme: dark)").matches);}'
            'function showFallback(box,codeSrc,caption){'
            'box.innerHTML="";var pre=document.createElement("pre");var code=document.createElement("code");'
            'code.className="language-mermaid";code.textContent=codeSrc;pre.appendChild(code);box.appendChild(pre);'
            'if(caption){var note=document.createElement("div");note.className="md-mermaid-fallback";'
            'note.textContent=caption;box.appendChild(note);}}'
            'function cleanupOrphans(id,box){'
            '["d"+id,id].forEach(function(eid){var o=document.getElementById(eid);if(o&&(!box||!box.contains(o)))o.remove();});}'
            'var renderSeq=0,diagramSeq=0,lastDark=null,renderChain=Promise.resolve(),initialized=false,fallbackTimer=null;'
            'function renderDiagrams(force){'
            'var dark=isDark();if(!force&&lastDark===dark)return;lastDark=dark;'
            'var seq=++renderSeq;initialized=true;'
            'if(fallbackTimer){clearTimeout(fallbackTimer);fallbackTimer=null;}'
            'if(!window.mermaid){'
            'boxes.forEach(function(box){showFallback(box,box.getAttribute("data-mermaid-source")||"","Mermaid renderer unavailable");});'
            'window.dispatchEvent(new Event("cognitrix:resize"));return;}'
            'renderChain=renderChain.then(function(){'
            'if(seq!==renderSeq)return;'
            'window.mermaid.initialize({startOnLoad:false,securityLevel:"strict",suppressErrorRendering:true,theme:dark?"dark":"default"});'
            'return boxes.reduce(function(acc,box){'
            'return acc.then(function(){'
            'if(seq!==renderSeq)return;'
            'var codeSrc=box.getAttribute("data-mermaid-source")||"";'
            'var id="cognitrix-mmd-"+(++diagramSeq);'
            'return Promise.resolve().then(function(){return window.mermaid.render(id,codeSrc);})'
            '.then(function(out){'
            'if(seq!==renderSeq){cleanupOrphans(id,box);return;}'
            'if(!out||!out.svg){showFallback(box,codeSrc,"Diagram source (could not render syntax)");return;}'
            'box.innerHTML=out.svg;'
            'if(out.bindFunctions)out.bindFunctions(box);})'
            '.catch(function(){'
            'cleanupOrphans(id,box);'
            'if(seq!==renderSeq)return;showFallback(box,codeSrc,"Diagram source (could not render syntax)");});'
            '});'
            '},Promise.resolve());'
            '}).then(function(){if(seq===renderSeq)window.dispatchEvent(new Event("cognitrix:resize"));});'
            '}'
            'window.addEventListener("cognitrix:theme",function(){renderDiagrams(!initialized);});'
            'if(window.parent===window){renderDiagrams(true);}'
            'else{var armFallback=function(){if(initialized||fallbackTimer)return;'
            'fallbackTimer=setTimeout(function(){fallbackTimer=null;if(!initialized)renderDiagrams(true);},150);};'
            'if(document.readyState==="complete"){armFallback();}else{window.addEventListener("load",armFallback);}}'
            'var mq=window.matchMedia?window.matchMedia("(prefers-color-scheme: dark)"):null;'
            'if(mq){var onScheme=function(){if(initialized&&!document.documentElement.dataset.cognitrixTheme)renderDiagrams(false);};'
            'if(mq.addEventListener)mq.addEventListener("change",onScheme);else if(mq.addListener)mq.addListener(onScheme);}'
            '}}'
            'else{var p=document.createElement("pre");p.className="raw";p.setAttribute("data-cognitrix-raw-markdown","1");p.textContent=src;el.appendChild(p);}'
            '})();</script></body></html>'
        )
    text = source.lstrip()
    lowered = text[:400].lower()
    if '<html' in lowered or lowered.startswith('<!doctype'):
        # Put the runtime first in <head> so it is there before the page's scripts run.
        index = lowered.find('<head')
        if index != -1:
            close = text.find('>', index)
            if close != -1:
                return text[:close + 1] + '<meta charset="utf-8">' + _FULL_DOC_PRINT_STYLE + _runtime_tag() + text[close + 1:]
        index = lowered.find('<html')
        close = text.find('>', index)
        if close != -1:
            return text[:close + 1] + '<head><meta charset="utf-8">' + _FULL_DOC_PRINT_STYLE + _runtime_tag() + '</head>' + text[close + 1:]
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{safe_title}</title><style>{BASE_STYLE}</style>{_runtime_tag()}</head>'
        f'<body>{source}</body></html>'
    )
