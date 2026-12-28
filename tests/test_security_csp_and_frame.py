"""Phase 0 security hardening tests: CSP (desktop + web + allowlist),
Tauri navigation scheme restriction, and artifact frame sanitization & theme bridge.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parent.parent


def _parse_csp_directives(policy: str) -> dict[str, str]:
    directives: dict[str, str] = {}
    for part in policy.split(';'):
        part = part.strip()
        if not part:
            continue
        name, _, value = part.partition(' ')
        directives[name] = value.strip()
    return directives


# ---------------------------------------------------------------------------
# 1. Desktop & Web CSP + COGNITRIX_IMAGE_ALLOWLIST
# ---------------------------------------------------------------------------

def test_default_csp_blocks_blanket_external_images(monkeypatch):
    from cognitrix.api import main

    monkeypatch.delenv('COGNITRIX_CSP', raising=False)
    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    monkeypatch.delenv('COGNITRIX_IMAGE_ALLOWLIST', raising=False)

    policy = main._content_security_policy()
    assert policy == main._DEFAULT_CSP
    directives = _parse_csp_directives(policy)
    assert directives['img-src'] == "'self' data: blob:"
    assert 'https:' not in directives['img-src']
    assert 'http:' not in directives['img-src']
    assert directives['script-src'] == "'self' 'wasm-unsafe-eval'"
    assert "'unsafe-eval'" not in directives['script-src']
    assert directives['object-src'] == "'none'"
    assert directives['frame-ancestors'] == "'none'"


def test_desktop_csp_is_strict_and_reenabled(monkeypatch, tmp_path):
    from cognitrix.api import main

    build = tmp_path / 'dist'
    build.mkdir()
    (build / 'index.html').write_text('<!doctype html><title>Cognitrix</title>', encoding='utf-8')
    monkeypatch.setattr(main, 'FRONTEND_BUILD_DIR', build)
    monkeypatch.delenv('COGNITRIX_CSP', raising=False)
    monkeypatch.delenv('COGNITRIX_IMAGE_ALLOWLIST', raising=False)
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')

    policy = main._content_security_policy()
    assert policy == main._DESKTOP_CSP
    assert policy != ''

    directives = _parse_csp_directives(policy)
    assert directives['default-src'] == "'self'"
    assert directives['script-src'] == "'self' 'wasm-unsafe-eval'"
    assert "'unsafe-eval'" not in directives['script-src']
    assert directives['style-src'] == "'self' 'unsafe-inline'"
    assert directives['img-src'] == "'self' data: blob:"
    assert directives['media-src'] == "'self' data: blob:"
    assert directives['font-src'] == "'self' data:"
    assert directives['connect-src'] == (
        "'self' http://127.0.0.1:* ws://127.0.0.1:* ws: wss: "
        "ipc: http://ipc.localhost https://ipc.localhost"
    )
    assert directives['worker-src'] == "'self' blob:"
    assert directives['object-src'] == "'none'"
    assert directives['base-uri'] == "'self'"
    assert directives['form-action'] == "'self'"
    assert directives['frame-ancestors'] == "'none'"

    # Tailscale requests still receive the tighter web _DEFAULT_CSP (no Tauri IPC).
    tailscale_policy = main._content_security_policy(through_tailscale=True)
    assert tailscale_policy == main._DEFAULT_CSP
    assert 'ipc:' not in tailscale_policy

    # SecurityHeaders middleware sends _DESKTOP_CSP on HTML pages.
    client = TestClient(main.app)
    res = client.get('/home')
    assert res.status_code == 200
    assert res.headers['content-security-policy'] == main._DESKTOP_CSP


def test_csp_off_and_custom_override_work_on_desktop_and_web(monkeypatch):
    from cognitrix.api import main

    monkeypatch.delenv('COGNITRIX_IMAGE_ALLOWLIST', raising=False)
    for desktop in (False, True):
        if desktop:
            monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
        else:
            monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)

        for off_val in ('off', 'OFF', '0', 'false', 'none'):
            monkeypatch.setenv('COGNITRIX_CSP', off_val)
            assert main._content_security_policy() == ''

        monkeypatch.setenv('COGNITRIX_CSP', "default-src 'self'; object-src 'none'")
        assert main._content_security_policy() == "default-src 'self'; object-src 'none'"


def test_image_allowlist_valid_hosts_via_env_and_app_settings(monkeypatch):
    from cognitrix import app_settings
    from cognitrix.api import main

    monkeypatch.delenv('COGNITRIX_CSP', raising=False)
    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    monkeypatch.delenv('COGNITRIX_IMAGE_ALLOWLIST', raising=False)

    # Via env var (also works when app_settings._env_fallback is False).
    monkeypatch.setattr(app_settings, '_env_fallback', False)
    monkeypatch.setenv(
        'COGNITRIX_IMAGE_ALLOWLIST',
        'https://cdn.example.com, https://IMAGES.Example.Org:8443, https://cdn.example.com',
    )
    web_policy = main._content_security_policy()
    web_directives = _parse_csp_directives(web_policy)
    assert web_directives['img-src'] == "'self' data: blob: https://cdn.example.com https://images.example.org:8443"

    # Desktop CSP also honors COGNITRIX_IMAGE_ALLOWLIST.
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    desktop_policy = main._content_security_policy()
    desktop_directives = _parse_csp_directives(desktop_policy)
    assert desktop_directives['img-src'] == "'self' data: blob: https://cdn.example.com https://images.example.org:8443"
    assert 'ipc:' in desktop_directives['connect-src']

    # App setting override takes precedence over env var.
    app_settings.override('COGNITRIX_IMAGE_ALLOWLIST', 'https://assets.cognitrix.dev')
    try:
        overridden = _parse_csp_directives(main._content_security_policy())
        assert overridden['img-src'] == "'self' data: blob: https://assets.cognitrix.dev"
    finally:
        app_settings.override('COGNITRIX_IMAGE_ALLOWLIST', None)


@pytest.mark.parametrize('bad_entry', [
    "https://cdn.example.com; script-src 'unsafe-inline'",
    "https://cdn.example.com https://other.example.com",
    "https://cdn.example.com\nscript-src 'unsafe-inline'",
    "https://cdn.example.com\r\nX-Injected: 1",
    "https://*.example.com",
    "*",
    "http://insecure.example.com",
    "javascript:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "https://cdn.example.com/path",
    "https://cdn.example.com?q=1",
    "https://cdn.example.com#frag",
    "https://user:pass@cdn.example.com",
    "https://bad_host.example.com",
    "https://-leading.example.com",
    "https://cdn.example.com:99999",
    "'unsafe-inline'",
    "https://cdn.example.com\\evil",
])
def test_image_allowlist_rejects_injection_and_malformed_entries(monkeypatch, bad_entry):
    from cognitrix.api import main

    monkeypatch.delenv('COGNITRIX_CSP', raising=False)
    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)

    assert main._parse_image_allowlist(bad_entry) == []

    # Mixed with a valid origin: only the valid origin survives.
    monkeypatch.setenv('COGNITRIX_IMAGE_ALLOWLIST', f'https://good.example.com, {bad_entry}')
    policy = main._content_security_policy()
    directives = _parse_csp_directives(policy)
    assert directives['img-src'] == "'self' data: blob: https://good.example.com"
    assert len(directives) == len(_parse_csp_directives(main._DEFAULT_CSP))


# ---------------------------------------------------------------------------
# 2. Tauri desktop navigation hardening (desktop/src-tauri/src/lib.rs)
# ---------------------------------------------------------------------------

def test_tauri_allow_navigation_blocks_data_scheme():
    lib_rs = (REPO_ROOT / 'desktop' / 'src-tauri' / 'src' / 'lib.rs').read_text(encoding='utf-8')

    match = re.search(
        r'pub\(crate\)\s+fn\s+allow_navigation\s*\([^)]*\)\s*->\s*bool\s*\{(?P<body>.*?)\n\}',
        lib_rs,
        re.DOTALL,
    )
    assert match is not None, 'allow_navigation function not found in desktop/src-tauri/src/lib.rs'
    body = match.group('body')

    # Must block top-level data: navigation.
    assert 'url.scheme() == "data"' not in body
    assert '"data"' not in body

    # Must keep the intended allowed schemes/origins.
    assert 'if local_app || engine || dev_ui || url.scheme() == "about" || url.scheme() == "blob"' in body

    # External browser fallback must also never open data: URLs.
    browser_match = re.search(
        r'fn\s+is_browser_link\s*\([^)]*\)\s*->\s*bool\s*\{(?P<body>.*?)\n\}',
        lib_rs,
        re.DOTALL,
    )
    assert browser_match is not None
    assert 'matches!(url.scheme(), "http" | "https" | "mailto")' in browser_match.group('body')


# ---------------------------------------------------------------------------
# 3. Artifact frame.py Markdown sanitization & theme token bridge
# ---------------------------------------------------------------------------

def _extract_markdown_script(doc: str) -> str:
    scripts = re.findall(r'<script>(.*?)</script>', doc, re.DOTALL)
    assert len(scripts) >= 2
    return scripts[-1]


def test_frame_markdown_sanitization_and_theme_bridge_present():
    from cognitrix.artifact_pages import frame

    doc = frame.render('# Hello', 'markdown', 'Test')
    script = _extract_markdown_script(doc)

    # Uses inert <template> and strict allowlist sanitizer + meta CSP.
    assert 'document.createElement("template")' in script
    assert 'sanitizeMarkdown(tpl.content)' in script
    assert 'ALLOWED_TAGS' in script
    assert 'GLOBAL_ATTRS' in script
    assert 'TAG_ATTRS' in script
    assert 'http-equiv="Content-Security-Policy"' in doc
    for tag in ('script', 'iframe', 'object', 'embed', 'style', 'template', 'svg', 'math', 'foreignobject'):
        assert tag in script

    # Tightened fmt == 'markdown' CSP drops unsafe-eval, allow-forms, allow-modals, allow-popups-to-escape-sandbox.
    md_csp = frame.content_security_policy('markdown')
    md_directives = _parse_csp_directives(md_csp)
    assert "'unsafe-eval'" not in md_directives['script-src']
    assert 'https://cdn.jsdelivr.net' in md_directives['script-src']
    assert md_directives['connect-src'] == "'none'"
    assert md_directives['form-action'] == "'none'"
    assert md_directives['base-uri'] == "'none'"
    assert 'allow-scripts' in md_directives['sandbox']
    assert 'allow-same-origin' not in md_directives['sandbox']
    assert 'allow-forms' not in md_directives['sandbox']
    assert 'allow-modals' not in md_directives['sandbox']
    assert 'allow-popups-to-escape-sandbox' not in md_directives['sandbox']

    # Default HTML CSP remains backward-compatible for interactive HTML artifacts.
    html_csp = frame.content_security_policy()
    assert 'sandbox allow-scripts' in html_csp
    assert 'allow-same-origin' not in html_csp

    # Runtime theme handler validates CSS custom properties and reduceMotion.
    assert '/^--[a-z0-9-]+$/' in frame.RUNTIME
    assert 'url\\s*\\(' in frame.RUNTIME
    assert 'dataset.cognitrixReduceMotion' in frame.RUNTIME
    assert 'dataset.cognitrixTheme' in frame.RUNTIME
    assert 'data-cognitrix-reduce-motion="true"' in frame.BASE_STYLE


def test_frame_runtime_and_markdown_sanitizer_behavior_in_node():
    node = shutil.which('node')
    if not node:
        pytest.skip('node is not installed in this environment')

    from cognitrix.artifact_pages import frame

    md_script = _extract_markdown_script(frame.render('# Test', 'markdown', 'Test'))
    fn_match = re.search(r'(function sanitizeMarkdown\(root\)\{.*?\})if\(window\.marked\)', md_script)
    assert fn_match is not None, 'sanitizeMarkdown function not found in rendered markdown script'
    sanitize_fn_src = fn_match.group(1)

    node_env = {k: v for k, v in os.environ.items() if k not in ('LD_LIBRARY_PATH', 'LD_PRELOAD')}

    # 1. Verify both RUNTIME and the rendered markdown script are valid JS syntax.
    for label, js in (('RUNTIME', frame.RUNTIME), ('markdown_script', md_script)):
        check = subprocess.run([node, '--check'], input=js, text=True, capture_output=True, timeout=15, env=node_env)
        assert check.returncode == 0, f'{label} JS syntax error: {check.stderr}'

    # 2. Execute RUNTIME theme handler with valid + malicious payloads.
    runtime_harness = r"""
const listeners = {};
const dispatched = [];
const styleProps = {};
const docEl = {
  dataset: {},
  scrollWidth: 800,
  scrollHeight: 600,
  style: {
    cursor: '',
    setProperty(k, v) { styleProps[k] = v; },
  },
};
const parentWin = { postMessage() {} };
globalThis.parent = parentWin;
globalThis.window = {
  addEventListener(type, fn) { (listeners[type] ||= []).push(fn); },
  dispatchEvent(ev) { dispatched.push(ev); },
  pageXOffset: 0,
  pageYOffset: 0,
};
globalThis.document = {
  documentElement: docEl,
  body: { scrollHeight: 600, style: {} },
  addEventListener() {},
};
globalThis.CustomEvent = function(type, init) { this.type = type; this.detail = init && init.detail; };
globalThis.setInterval = () => 0;

""" + frame.RUNTIME + r"""

const onMessage = listeners.message[0];

// Ignored: wrong source
onMessage({
  source: {},
  data: { cognitrix: 1, type: 'theme', theme: 'dark', tokens: { '--spoof': '#fff' }, reduceMotion: true },
});

// Accepted: valid + malicious tokens
onMessage({
  source: parentWin,
  data: {
    cognitrix: 1,
    type: 'theme',
    theme: 'dark',
    reduceMotion: true,
    tokens: {
      '--bg-primary': '#0b0c0e',
      '--accent-color': 'rgb(198, 242, 78)',
      '--font-size-1': '15px',
      'background': 'red',
      '--BadUpper': '#fff',
      '--bad_underscore': '#fff',
      '--semicolon': 'red; color: blue',
      '--brace-open': '{ color: red }',
      '--brace-close': 'red } body { color: blue',
      '--url-exfil': 'url(https://evil.example/leak.png)',
      '--url-spaced': 'URL (https://evil.example/leak.png)',
      '--newline': 'red\ncolor: blue',
      '--backslash': 'red\\75rl(x)',
      '--non-string': 123,
      '--too-long': 'a'.repeat(300),
      '--empty': '   ',
    },
  },
});

console.log(JSON.stringify({
  dataset: docEl.dataset,
  styleProps,
  dispatched,
}));
"""
    res = subprocess.run([node, '-e', runtime_harness], text=True, capture_output=True, timeout=15, env=node_env)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out['dataset'] == {'cognitrixTheme': 'dark', 'cognitrixReduceMotion': 'true'}
    assert out['styleProps'] == {
        '--bg-primary': '#0b0c0e',
        '--accent-color': 'rgb(198, 242, 78)',
        '--font-size-1': '15px',
    }
    assert len(out['dispatched']) == 1
    assert out['dispatched'][0] == {
        'type': 'cognitrix:theme',
        'detail': {
            'theme': 'dark',
            'tokens': {
                '--bg-primary': '#0b0c0e',
                '--accent-color': 'rgb(198, 242, 78)',
                '--font-size-1': '15px',
            },
            'reduceMotion': True,
        },
    }

    # 3. Execute sanitizeMarkdown against dangerous elements, attributes, and URL schemes.
    sanitizer_harness = sanitize_fn_src + r"""

function makeEl(tag, attrs) {
  const el = {
    tag: tag.toLowerCase(),
    removed: false,
    attributes: Object.entries(attrs || {}).map(([name, value]) => ({ name, value })),
    remove() { this.removed = true; },
    removeAttribute(name) { this.attributes = this.attributes.filter(a => a.name !== name); },
    removeAttributeNS(_ns, local) { this.attributes = this.attributes.filter(a => a.name !== 'xlink:' + local); },
  };
  return el;
}

const nodes = [
  makeEl('script', {}),
  makeEl('iframe', { src: 'https://evil.example', srcdoc: '<p>x</p>' }),
  makeEl('object', { data: 'evil.swf' }),
  makeEl('embed', { src: 'evil.swf' }),
  makeEl('form', { action: 'https://evil.example' }),
  makeEl('base', { href: 'https://evil.example' }),
  makeEl('meta', { 'http-equiv': 'refresh' }),
  makeEl('link', { rel: 'stylesheet', href: 'https://evil.example/a.css' }),
  makeEl('style', {}),
  makeEl('template', {}),
  makeEl('svg', { onload: 'alert(1)' }),
  makeEl('set', { attributeName: 'href', to: 'javascript:alert(1)' }),
  makeEl('animate', { attributeName: 'href', values: 'javascript:alert(1)' }),
  makeEl('animateMotion', { path: 'M0,0' }),
  makeEl('animateTransform', { attributeName: 'transform' }),
  makeEl('math', {}),
  makeEl('foreignObject', {}),
  makeEl('use', { 'xlink:href': 'javascript:alert(1)' }),
  makeEl('button', { formaction: 'javascript:alert(1)', srcdoc: '<script>' }),
  makeEl('input', { type: 'text', value: 'x' }),
  makeEl('input', { type: 'checkbox' }),
  makeEl('img', { src: 'data:image/png;base64,iVBORw0KGgo=', onerror: 'alert(1)', ONLOAD: 'alert(2)', style: 'width:1px', alt: 'ok' }),
  makeEl('img', { src: 'data:text/html,<script>alert(1)</script>' }),
  makeEl('img', { src: 'data:image/svg+xml;base64,PHN2Zz4=' }),
  makeEl('img', { src: 'https://evil.example/tracker.png' }),
  makeEl('img', { src: '//evil.example/tracker.png' }),
  makeEl('img', { src: '/\\evil.example/tracker.png' }),
  makeEl('img', { src: '/assets/chart.png' }),
  makeEl('a', { href: 'javascript:alert(1)', onclick: 'alert(2)', style: 'color:red' }),
  makeEl('a', { href: '  JaVa\tScRiPt:alert(1)' }),
  makeEl('a', { href: 'vbscript:msgbox(1)' }),
  makeEl('a', { href: 'data:text/html;base64,PHNjcmlwdD4=' }),
  makeEl('a', { href: '//evil.example/phish' }),
  makeEl('a', { href: '/\\evil.example/phish' }),
  makeEl('a', { href: 'https://cognitrix.dev/docs', target: '_blank', rel: 'noopener' }),
  makeEl('a', { href: 'mailto:team@cognitrix.dev' }),
  makeEl('a', { href: '#section-1' }),
  makeEl('a', { href: '/docs/guide' }),
  makeEl('div', { style: 'background:url(https://evil.example/leak)', class: 'note' }),
  makeEl('code', { class: 'language-mermaid', style: 'color:red' }),
  makeEl('input', { type: 'checkbox', disabled: '', checked: '', onclick: 'alert(1)', style: 'display:block' }),
];

const root = {
  querySelectorAll(selector) {
    if (selector === '*') return nodes.filter(n => !n.removed);
    const wanted = new Set(selector.split(',').map(s => s.trim().toLowerCase()));
    return nodes.filter(n => !n.removed && wanted.has(n.tag));
  },
};

sanitizeMarkdown(root);

console.log(JSON.stringify(nodes.map(n => ({
  tag: n.tag,
  removed: n.removed,
  attrs: Object.fromEntries(n.attributes.map(a => [a.name, a.value])),
}))));
"""
    sres = subprocess.run([node, '-e', sanitizer_harness], text=True, capture_output=True, timeout=15, env=node_env)
    assert sres.returncode == 0, sres.stderr
    sanitized = json.loads(sres.stdout)

    # First 21 nodes are disallowed tags (including SVG, SMIL <set>/<animate*>, <math>, <foreignObject>,
    # <use>, <button>, and non-disabled/non-checkbox <input>) -> all removed with attrs stripped.
    for entry in sanitized[:21]:
        assert entry['removed'] is True, f"Expected <{entry['tag']}> to be removed"
        assert entry['attrs'] == {}, f"Expected <{entry['tag']}> attrs stripped, got {entry['attrs']}"

    remaining = sanitized[21:]
    assert remaining[0] == {'tag': 'img', 'removed': False, 'attrs': {'src': 'data:image/png;base64,iVBORw0KGgo=', 'alt': 'ok'}}
    assert remaining[1] == {'tag': 'img', 'removed': False, 'attrs': {}}
    assert remaining[2] == {'tag': 'img', 'removed': False, 'attrs': {}}
    assert remaining[3] == {'tag': 'img', 'removed': False, 'attrs': {}}
    assert remaining[4] == {'tag': 'img', 'removed': False, 'attrs': {}}
    assert remaining[5] == {'tag': 'img', 'removed': False, 'attrs': {}}
    assert remaining[6] == {'tag': 'img', 'removed': False, 'attrs': {'src': '/assets/chart.png'}}
    assert remaining[7] == {'tag': 'a', 'removed': False, 'attrs': {}}
    assert remaining[8] == {'tag': 'a', 'removed': False, 'attrs': {}}
    assert remaining[9] == {'tag': 'a', 'removed': False, 'attrs': {}}
    assert remaining[10] == {'tag': 'a', 'removed': False, 'attrs': {}}
    assert remaining[11] == {'tag': 'a', 'removed': False, 'attrs': {}}
    assert remaining[12] == {'tag': 'a', 'removed': False, 'attrs': {}}
    assert remaining[13] == {'tag': 'a', 'removed': False, 'attrs': {'href': 'https://cognitrix.dev/docs', 'target': '_blank', 'rel': 'noopener'}}
    assert remaining[14] == {'tag': 'a', 'removed': False, 'attrs': {'href': 'mailto:team@cognitrix.dev'}}
    assert remaining[15] == {'tag': 'a', 'removed': False, 'attrs': {'href': '#section-1'}}
    assert remaining[16] == {'tag': 'a', 'removed': False, 'attrs': {'href': '/docs/guide'}}
    assert remaining[17] == {'tag': 'div', 'removed': False, 'attrs': {'class': 'note'}}
    assert remaining[18] == {'tag': 'code', 'removed': False, 'attrs': {'class': 'language-mermaid'}}
    assert remaining[19] == {'tag': 'input', 'removed': False, 'attrs': {'type': 'checkbox', 'disabled': '', 'checked': ''}}


async def test_artifact_frame_route_applies_format_specific_csp(monkeypatch):
    from types import SimpleNamespace
    from cognitrix.api.routes import artifact_pages
    from cognitrix.artifact_pages import frame

    async def fake_read_source(_page, _number, *, version_id=''):
        return '# Hello'

    monkeypatch.setattr(artifact_pages.store, 'read_source_async', fake_read_source)

    md_page = SimpleNamespace(format='markdown', title='Notes')
    md_resp = await artifact_pages._frame_response(md_page, 1)
    assert md_resp.headers['content-security-policy'] == frame.content_security_policy('markdown')
    assert "'unsafe-eval'" not in md_resp.headers['content-security-policy']
    assert 'allow-popups-to-escape-sandbox' not in md_resp.headers['content-security-policy']

    html_page = SimpleNamespace(format='html', title='Widget')
    html_resp = await artifact_pages._frame_response(html_page, 1)
    assert html_resp.headers['content-security-policy'] == frame.content_security_policy('html')


def test_card_embed_frame_endpoint_serves_independent_restrictive_csp(monkeypatch):
    from cognitrix.api import main
    from cognitrix.cards import embed_frame

    monkeypatch.delenv('COGNITRIX_CSP', raising=False)
    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)

    client = TestClient(main.app)
    res = client.get(embed_frame.CARD_EMBED_FRAME_PATH)
    assert res.status_code == 200
    assert res.headers['content-type'].startswith('text/html')
    assert res.headers['x-content-type-options'] == 'nosniff'
    assert res.headers['referrer-policy'] == 'no-referrer'

    policy = res.headers['content-security-policy']
    assert policy == embed_frame.card_embed_csp()
    directives = _parse_csp_directives(policy)
    assert directives['default-src'] == "'none'"
    # Independent of SPA's script-src 'self': allows inline scripts inside the opaque sandbox only.
    assert directives['script-src'] == "'unsafe-inline'"
    assert "'unsafe-eval'" not in directives['script-src']
    assert directives['style-src'] == "'unsafe-inline'"
    assert directives['img-src'] == 'data: blob:'
    assert directives['font-src'] == 'data:'
    assert directives['connect-src'] == "'none'"
    assert directives['frame-src'] == "'none'"
    assert directives['worker-src'] == "'none'"
    assert directives['form-action'] == "'none'"
    assert directives['base-uri'] == "'none'"
    assert directives['sandbox'] == 'allow-scripts'
    assert 'allow-same-origin' not in directives['sandbox']
    assert "'self'" in directives['frame-ancestors']

    # Desktop mode includes Tauri origins in frame-ancestors
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    desktop_res = client.get(embed_frame.CARD_EMBED_FRAME_PATH)
    assert desktop_res.status_code == 200
    desktop_directives = _parse_csp_directives(desktop_res.headers['content-security-policy'])
    assert 'tauri://localhost' in desktop_directives['frame-ancestors']


def test_card_embed_shell_runtime_validation_and_one_shot_render():
    from cognitrix.cards import embed_frame

    node = shutil.which('node')
    if not node:
        pytest.skip('node is not installed')
    node_env = {k: v for k, v in os.environ.items() if k != 'LD_LIBRARY_PATH'}

    harness = r"""
const shellScript = """ + json.dumps(embed_frame.SHELL_SCRIPT) + r""";

function runScenario({ framed }) {
  const listeners = {};
  const parentPosted = [];
  const dispatched = [];
  const styleProps = {};
  const classes = new Set();
  const docEl = {
    dataset: {},
    classList: { toggle(name, on) { if (on) classes.add(name); else classes.delete(name); } },
    style: {
      colorScheme: '',
      setProperty(k, v) { styleProps[k] = v; },
    },
  };

  const makeNode = (tag, text, attrs = {}) => ({
    nodeType: 1,
    tagName: tag.toUpperCase(),
    textContent: text,
    attrs: { ...attrs },
    childNodes: [],
    parentNode: null,
    hasAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attrs, name); },
    getAttribute(name) { return this.attrs[name] ?? ''; },
    setAttribute(name, val) { this.attrs[name] = String(val); },
    appendChild(child) {
      child.parentNode = this;
      this.childNodes.push(child);
      return child;
    },
    removeChild(child) {
      const idx = this.childNodes.indexOf(child);
      if (idx >= 0) this.childNodes.splice(idx, 1);
      child.parentNode = null;
      return child;
    },
    replaceChild(next, prev) {
      const idx = this.childNodes.indexOf(prev);
      if (idx >= 0) {
        next.parentNode = this;
        this.childNodes[idx] = next;
        prev.parentNode = null;
      }
      return prev;
    },
    get firstChild() { return this.childNodes[0] || null; },
    querySelectorAll(sel) {
      if (sel !== 'script') return [];
      return this.childNodes.filter(n => n.tagName === 'SCRIPT');
    },
  });

  const head = makeNode('head', '');
  const body = makeNode('body', '');
  const executedScripts = [];
  const origBodyReplace = body.replaceChild.bind(body);
  body.replaceChild = (next, prev) => {
    if (next.tagName === 'SCRIPT') executedScripts.push(next.textContent);
    return origBodyReplace(next, prev);
  };

  const parentWin = { postMessage(msg, target) { parentPosted.push({ msg, target }); } };
  const fakeWindow = {
    addEventListener(type, fn) { (listeners[type] ||= []).push(fn); },
    dispatchEvent(ev) { dispatched.push(ev); },
  };
  fakeWindow.parent = framed ? parentWin : fakeWindow;

  globalThis.window = fakeWindow;
  globalThis.CustomEvent = class { constructor(type, init) { this.type = type; this.detail = init?.detail; } };
  globalThis.Event = class { constructor(type) { this.type = type; } };
  globalThis.DOMParser = class {
    parseFromString(html) {
      const pHead = makeNode('head', '');
      const pBody = makeNode('body', '');
      pHead.appendChild(makeNode('style', '.demo{color:var(--accent)}'));
      pHead.appendChild(makeNode('base', '', { href: 'https://evil.example/' }));
      pBody.appendChild(makeNode('div', html));
      pBody.appendChild(makeNode('script', 'window.__inline = 1;'));
      pBody.appendChild(makeNode('script', 'evil()', { src: 'https://evil.example/a.js' }));
      return { head: pHead, body: pBody };
    }
  };
  globalThis.document = {
    documentElement: docEl,
    head,
    body,
    createElement(tag) { return makeNode(tag, ''); },
    importNode(node) { return makeNode(node.tagName.toLowerCase(), node.textContent, node.attrs); },
    dispatchEvent(ev) { dispatched.push(ev); },
  };

  eval(shellScript);

  const emit = (source, data) => {
    for (const fn of listeners.message || []) fn({ source, data });
  };

  // Foreign source must be rejected
  emit({}, {
    cognitrix: 1,
    type: 'render',
    html: '<p>hijack</p>',
    theme: 'dark',
    tokens: { '--accent': '#ff0000' },
  });

  // Legitimate first render from parent
  emit(parentWin, {
    cognitrix: 1,
    type: 'render',
    html: '<p>first</p>',
    theme: 'dark',
    reduceMotion: true,
    tokens: {
      '--accent': '#c6f24e',
      '--bad-url': 'url(https://evil.example/leak)',
      '--bad-semi': 'red; color: blue',
      'not-custom': '#fff',
    },
  });

  // Second render must be ignored (one-shot)
  emit(parentWin, {
    cognitrix: 1,
    type: 'render',
    html: '<p>second</p>',
    theme: 'light',
    tokens: { '--accent': '#000000' },
  });

  // Subsequent theme update must still apply
  emit(parentWin, {
    cognitrix: 1,
    type: 'theme',
    theme: 'light',
    reduceMotion: false,
    tokens: { '--accent': '#111111' },
  });

  return {
    parentPosted,
    styleProps,
    classes: Array.from(classes),
    dataset: docEl.dataset,
    headTags: head.childNodes.map(n => n.tagName),
    bodyDivs: body.childNodes.filter(n => n.tagName === 'DIV').map(n => n.textContent),
    executedScripts,
    themeEvents: dispatched.filter(e => e.type === 'cognitrix:theme').map(e => e.detail),
  };
}

console.log(JSON.stringify({
  framed: runScenario({ framed: true }),
  topLevel: runScenario({ framed: false }),
}));
"""
    res = subprocess.run([node, '-e', harness], text=True, capture_output=True, timeout=15, env=node_env)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)

    # Top-level navigation does not post ready and refuses all messages
    assert out['topLevel']['parentPosted'] == []
    assert out['topLevel']['executedScripts'] == []
    assert out['topLevel']['bodyDivs'] == []

    # Framed execution
    framed = out['framed']
    assert framed['parentPosted'] == [{'msg': {'cognitrix': 1, 'type': 'ready'}, 'target': '*'}]
    assert framed['headTags'] == ['STYLE']  # <base> ignored
    assert framed['bodyDivs'] == ['<p>first</p>']  # foreign source & second render ignored
    assert framed['executedScripts'] == ['window.__inline = 1;']  # external src script stripped
    assert framed['styleProps'] == {'--accent': '#111111'}  # invalid tokens rejected, theme update applied
    assert framed['dataset'] == {'cognitrixTheme': 'light', 'cognitrixReduceMotion': 'false'}
    assert framed['themeEvents'] == [
        {'theme': 'dark', 'tokens': {'--accent': '#c6f24e'}, 'reduceMotion': True},
        {'theme': 'light', 'tokens': {'--accent': '#111111'}, 'reduceMotion': False},
    ]


def test_card_embed_shell_html_byte_limit_and_non_burning_one_shot_guard():
    from cognitrix.cards import embed_frame, spec

    node = shutil.which('node')
    if not node:
        pytest.skip('node is not installed')
    node_env = {k: v for k, v in os.environ.items() if k != 'LD_LIBRARY_PATH'}

    harness = r"""
const shellScript = """ + json.dumps(embed_frame.SHELL_SCRIPT) + r""";
const MAX_BYTES = """ + str(spec.MAX_EMBED_HTML) + r""";

function runCase({ disableTextEncoder = false, messages }) {
  const listeners = {};
  const parseCalls = [];
  const docEl = {
    dataset: {},
    classList: { toggle() {} },
    style: { colorScheme: '', setProperty() {} },
  };
  const makeNode = (tag, text, attrs = {}) => ({
    nodeType: 1,
    tagName: tag.toUpperCase(),
    textContent: text,
    attrs: { ...attrs },
    childNodes: [],
    parentNode: null,
    hasAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attrs, name); },
    getAttribute(name) { return this.attrs[name] ?? ''; },
    setAttribute(name, val) { this.attrs[name] = String(val); },
    appendChild(child) { child.parentNode = this; this.childNodes.push(child); return child; },
    removeChild(child) {
      const idx = this.childNodes.indexOf(child);
      if (idx >= 0) this.childNodes.splice(idx, 1);
      child.parentNode = null;
      return child;
    },
    replaceChild(next, prev) {
      const idx = this.childNodes.indexOf(prev);
      if (idx >= 0) { next.parentNode = this; this.childNodes[idx] = next; prev.parentNode = null; }
      return prev;
    },
    get firstChild() { return this.childNodes[0] || null; },
    querySelectorAll() { return []; },
  });

  const head = makeNode('head', '');
  const body = makeNode('body', '');
  const parentWin = { postMessage() {} };
  const fakeWindow = {
    parent: parentWin,
    addEventListener(type, fn) { (listeners[type] ||= []).push(fn); },
    dispatchEvent() {},
  };

  const origTextEncoder = globalThis.TextEncoder;
  if (disableTextEncoder) {
    globalThis.TextEncoder = undefined;
  }
  try {
    globalThis.window = fakeWindow;
    globalThis.CustomEvent = class { constructor(type, init) { this.type = type; this.detail = init?.detail; } };
    globalThis.Event = class { constructor(type) { this.type = type; } };
    globalThis.DOMParser = class {
      parseFromString(html) {
        parseCalls.push(Buffer.byteLength(html, 'utf8'));
        const pHead = makeNode('head', '');
        const pBody = makeNode('body', '');
        pBody.appendChild(makeNode('div', html));
        return { head: pHead, body: pBody };
      }
    };
    globalThis.document = {
      documentElement: docEl,
      head,
      body,
      createElement(tag) { return makeNode(tag, ''); },
      importNode(node) { return makeNode(node.tagName.toLowerCase(), node.textContent, node.attrs); },
      dispatchEvent() {},
    };

    eval(shellScript);

    for (const msg of messages) {
      for (const fn of listeners.message || []) {
        fn({ source: parentWin, data: msg });
      }
    }
  } finally {
    globalThis.TextEncoder = origTextEncoder;
  }

  return {
    parseCalls,
    mountedBytes: body.childNodes.map(n => Buffer.byteLength(n.textContent, 'utf8')),
  };
}

// 70,007-byte ASCII HTML (<p> + 70,000 'a' + </p>)
const html70007 = '<p>' + 'a'.repeat(70000) + '</p>';
// Exact 131,072-byte ASCII HTML
const htmlExact = '<p>' + 'b'.repeat(MAX_BYTES - 7) + '</p>';
// 131,073-byte ASCII HTML (1 byte over limit)
const htmlOverAscii = '<p>' + 'c'.repeat(MAX_BYTES - 6) + '</p>';
// Multi-byte UTF-8 HTML: 45,000 3-byte chars = 45,007 UTF-16 code units (<= 131,072) but 135,007 UTF-8 bytes (> 131,072)
const htmlOverUtf8 = '<p>' + '€'.repeat(45000) + '</p>';
// Surrogate pair (4-byte UTF-8) HTML: 33,000 emoji = 66,007 UTF-16 code units (<= 131,072) but 132,007 UTF-8 bytes (> 131,072)
const htmlOverEmoji = '<p>' + '😀'.repeat(33000) + '</p>';

const out = {
  bytes: {
    html70007: Buffer.byteLength(html70007, 'utf8'),
    htmlExact: Buffer.byteLength(htmlExact, 'utf8'),
    htmlOverAscii: Buffer.byteLength(htmlOverAscii, 'utf8'),
    htmlOverUtf8CodeUnits: htmlOverUtf8.length,
    htmlOverUtf8Bytes: Buffer.byteLength(htmlOverUtf8, 'utf8'),
    htmlOverEmojiCodeUnits: htmlOverEmoji.length,
    htmlOverEmojiBytes: Buffer.byteLength(htmlOverEmoji, 'utf8'),
  },
  mount70007: runCase({
    messages: [{ cognitrix: 1, type: 'render', html: html70007 }],
  }),
  mountExact: runCase({
    messages: [{ cognitrix: 1, type: 'render', html: htmlExact }],
  }),
  rejectThenMount: runCase({
    messages: [
      { cognitrix: 1, type: 'render', html: null },
      { cognitrix: 1, type: 'render', html: htmlOverAscii },
      { cognitrix: 1, type: 'render', html: htmlOverUtf8 },
      { cognitrix: 1, type: 'render', html: htmlOverEmoji },
      { cognitrix: 1, type: 'render', html: html70007 },
      { cognitrix: 1, type: 'render', html: '<p>blocked-after-mount</p>' },
    ],
  }),
  rejectThenMountFallbackNoTextEncoder: runCase({
    disableTextEncoder: true,
    messages: [
      { cognitrix: 1, type: 'render', html: htmlOverAscii },
      { cognitrix: 1, type: 'render', html: htmlOverUtf8 },
      { cognitrix: 1, type: 'render', html: htmlOverEmoji },
      { cognitrix: 1, type: 'render', html: htmlExact },
      { cognitrix: 1, type: 'render', html: '<p>blocked-after-mount</p>' },
    ],
  }),
};

console.log(JSON.stringify(out));
"""
    res = subprocess.run([node, '-e', harness], text=True, capture_output=True, timeout=15, env=node_env)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)

    assert out['bytes']['html70007'] == 70007
    assert out['bytes']['htmlExact'] == spec.MAX_EMBED_HTML == 131072
    assert out['bytes']['htmlOverAscii'] == 131073
    assert out['bytes']['htmlOverUtf8CodeUnits'] <= spec.MAX_EMBED_HTML
    assert out['bytes']['htmlOverUtf8Bytes'] > spec.MAX_EMBED_HTML
    assert out['bytes']['htmlOverEmojiCodeUnits'] <= spec.MAX_EMBED_HTML
    assert out['bytes']['htmlOverEmojiBytes'] > spec.MAX_EMBED_HTML

    # 70,007-byte and exact 131,072-byte ASCII HTML reach DOMParser and mount
    assert out['mount70007'] == {'parseCalls': [70007], 'mountedBytes': [70007]}
    assert out['mountExact'] == {'parseCalls': [131072], 'mountedBytes': [131072]}

    # Oversized/non-string payloads are rejected before DOMParser and do NOT burn one-shot rendered flag;
    # subsequent valid render mounts, and any render after that is blocked.
    assert out['rejectThenMount'] == {'parseCalls': [70007], 'mountedBytes': [70007]}
    assert out['rejectThenMountFallbackNoTextEncoder'] == {'parseCalls': [131072], 'mountedBytes': [131072]}

    assert embed_frame.MAX_EMBED_HTML_BYTES == spec.MAX_EMBED_HTML == 128 * 1024
    assert f'MAX_HTML_BYTES = {spec.MAX_EMBED_HTML}' in embed_frame.SHELL_SCRIPT
