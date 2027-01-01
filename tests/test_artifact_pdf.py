"""PDF export for Markdown and HTML artifact pages."""
from __future__ import annotations

import asyncio
import base64
import json
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

import fitz
import httpx
import pytest
from fastapi import FastAPI

from tests.test_artifact_pages import _as, _ctx, _page_id, _tool, _user, db  # noqa: F401

_PNG_1X1_B64 = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='


def _pdf_text(data: bytes) -> str:
    doc = fitz.open(stream=data, filetype='pdf')
    try:
        return '\n'.join(page.get_text() for page in doc)
    finally:
        doc.close()


def _client_for(user):
    from cognitrix.api.routes.artifact_pages import artifact_pages_api
    from cognitrix.common.security import jwt_only

    app = FastAPI()
    app.include_router(artifact_pages_api)
    app.dependency_overrides[jwt_only] = lambda: _ctx(user)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test')


async def test_markdown_and_html_pdf_download(db, monkeypatch):  # noqa: F811
    from cognitrix.computer.sandbox import client, pagecheck

    monkeypatch.setattr(pagecheck, 'find_browser', lambda: None)
    monkeypatch.setattr(client, 'sandbox_mode', lambda: None)

    amos = await _user('Amos', 'amos_pdf@example.com')
    _as(amos)
    md_id = _page_id(await _tool(
        'publish_artifact',
        title='Résumé — Q1 Report',
        content='# Quarterly Summary\n\n| Metric | Value |\n|---|---|\n| Revenue | ~~100~~ 120 |\n',
        format='markdown',
    ))
    html_id = _page_id(await _tool(
        'publish_artifact',
        title='Invoice.pdf',
        content='<h1>Invoice 42</h1><p>Total due: $500</p>',
        format='html',
    ))

    async with _client_for(amos) as http:
        md_resp = await http.get(f'/artifact-pages/{md_id}/pdf')
        html_resp = await http.get(f'/artifact-pages/{html_id}/pdf')

    assert md_resp.status_code == 200
    assert md_resp.headers['content-type'] == 'application/pdf'
    assert md_resp.headers['cache-control'] == 'private, no-store'
    assert md_resp.headers['x-content-type-options'] == 'nosniff'
    assert md_resp.headers['x-cognitrix-pdf-engine'] == 'pymupdf'
    cd_md = md_resp.headers['content-disposition']
    assert cd_md == (
        "attachment; filename=\"Resume Q1 Report.pdf\"; "
        "filename*=UTF-8''R%C3%A9sum%C3%A9%20%E2%80%94%20Q1%20Report.pdf"
    )
    assert md_resp.content.startswith(b'%PDF-')
    md_text = _pdf_text(md_resp.content)
    assert 'Quarterly Summary' in md_text
    assert 'Revenue' in md_text and '120' in md_text

    assert html_resp.status_code == 200
    assert html_resp.headers['content-type'] == 'application/pdf'
    assert html_resp.headers['content-disposition'] == (
        "attachment; filename=\"Invoice.pdf\"; filename*=UTF-8''Invoice.pdf"
    )
    assert html_resp.content.startswith(b'%PDF-')
    html_text = _pdf_text(html_resp.content)
    assert 'Invoice 42' in html_text
    assert 'Total due: $500' in html_text


async def test_sheet_and_whiteboard_return_400(db, monkeypatch):  # noqa: F811
    from cognitrix.artifact_pages import pdf
    from cognitrix.artifact_pages.store import PageError
    from cognitrix.computer.sandbox import client, pagecheck

    monkeypatch.setattr(pagecheck, 'find_browser', lambda: None)
    monkeypatch.setattr(client, 'sandbox_mode', lambda: None)

    amos = await _user('Amos', 'amos_fmt@example.com')
    _as(amos)
    sheet_id = _page_id(await _tool(
        'publish_artifact', title='Budget', content='{"tabs":[{"name":"Sheet1","cells":{}}]}', format='sheet',
    ))
    board_id = _page_id(await _tool(
        'publish_artifact', title='Diagram', content='{"items":[]}', format='whiteboard',
    ))

    async with _client_for(amos) as http:
        assert (await http.get(f'/artifact-pages/{sheet_id}/pdf')).status_code == 400
        assert (await http.get(f'/artifact-pages/{board_id}/pdf')).status_code == 400

    with pytest.raises(PageError) as exc:
        await pdf.render_pdf(SimpleNamespace(format='sheet', title='Budget'), '{}', str(amos.id))
    assert exc.value.code == 'unsupported_format' and exc.value.status == 400


async def test_version_pinning_concurrent_sibling_and_access_control(db, monkeypatch):  # noqa: F811
    from cognitrix.api.routes import artifact_pages as routes
    from cognitrix.artifact_pages import store
    from cognitrix.artifact_pages.models import ArtifactVersion
    from cognitrix.computer.sandbox import client, pagecheck

    monkeypatch.setattr(pagecheck, 'find_browser', lambda: None)
    monkeypatch.setattr(client, 'sandbox_mode', lambda: None)

    amos = await _user('Amos', 'amos_ver@example.com')
    kofi = await _user('Kofi', 'kofi_ver@example.com')
    stranger = await _user('Esi', 'esi_ver@example.com')

    _as(amos)
    pid = _page_id(await _tool('publish_artifact', title='Spec', content='# Alpha v1', format='markdown'))
    await routes.set_sharing(
        pid,
        routes.SharingUpdate(people=[routes.ShareEntry(user_id=str(kofi.id), role='view')], share_version=1),
        _ctx(amos),
    )
    await _tool('publish_artifact', title='Spec', content='# Secret v2', format='markdown', artifact_id=pid)

    page = await store.get_page(pid)
    v2_head_id = page.head_version_id

    sibling_md = '# Concurrent Sibling v2'
    sibling = ArtifactVersion(
        page_id=pid, number=2, size_bytes=len(sibling_md), sha256='0' * 64,
        note='Peer branch', created='2026-12-30 12:00:00',
    )
    await sibling.save()
    store.version_source_path(pid, str(sibling.id)).write_text(sibling_md, encoding='utf-8')

    async with _client_for(stranger) as http_stranger:
        assert (await http_stranger.get(f'/artifact-pages/{pid}/pdf')).status_code == 404

    async with _client_for(kofi) as http_kofi:
        # Viewer gets frozen v1 by default and cannot access v2 or siblings.
        r_v1 = await http_kofi.get(f'/artifact-pages/{pid}/pdf')
        assert r_v1.status_code == 200
        assert 'x-cognitrix-pdf-engine' not in r_v1.headers
        assert 'Alpha v1' in _pdf_text(r_v1.content)
        assert (await http_kofi.get(f'/artifact-pages/{pid}/pdf?v=2')).status_code == 404
        assert (await http_kofi.get(f'/artifact-pages/{pid}/pdf?version_id={v2_head_id}')).status_code == 404
        assert (await http_kofi.get(f'/artifact-pages/{pid}/pdf?v=2&version_id={sibling.id}')).status_code == 404

    async with _client_for(amos) as http_amos:
        r_head = await http_amos.get(f'/artifact-pages/{pid}/pdf')
        r_old = await http_amos.get(f'/artifact-pages/{pid}/pdf?v=1')
        r_sib = await http_amos.get(f'/artifact-pages/{pid}/pdf?v=2&version_id={sibling.id}')
        assert r_head.status_code == 200 and 'Secret v2' in _pdf_text(r_head.content)
        assert r_head.headers.get('x-cognitrix-pdf-engine') == 'pymupdf'
        assert r_old.status_code == 200 and 'Alpha v1' in _pdf_text(r_old.content)
        assert r_sib.status_code == 200 and 'Concurrent Sibling v2' in _pdf_text(r_sib.content)


async def test_fallback_order_chromium_then_sandbox_then_pymupdf(monkeypatch):
    from cognitrix.artifact_pages import pdf
    from cognitrix.computer import DriverError
    from cognitrix.computer.sandbox import client, pagecheck

    page = SimpleNamespace(format='markdown', title='Order Test')

    # Tier 1: local Chromium succeeds
    monkeypatch.setattr(pagecheck, 'find_browser', lambda: '/usr/bin/chromium')
    monkeypatch.setattr(pagecheck, 'print_pdf_html', lambda html, csp, **kw: b'%PDF-1.4\nlocal-chromium')
    data, engine = await pdf.render_pdf(page, '# Hi', 'u1')
    assert data == b'%PDF-1.4\nlocal-chromium' and engine == 'chromium'

    # Tier 2: local Chromium fails -> sandbox /pagepdf succeeds
    def fail_local(*args, **kwargs):
        raise pagecheck.PageCheckError('crash')

    sent = {}

    class GoodBox:
        def request(self, method, path, body=None, timeout=None):
            sent.update(method=method, path=path, body=body, timeout=timeout)
            return {'ok': True, 'pdf': base64.b64encode(b'%PDF-1.4\nsandbox-chromium').decode('ascii')}

    monkeypatch.setattr(pagecheck, 'print_pdf_html', fail_local)
    monkeypatch.setattr(client, 'sandbox_mode', lambda: 'docker')
    monkeypatch.setattr(client, 'get_manager', lambda: SimpleNamespace(sandbox=lambda owner: GoodBox()))

    data, engine = await pdf.render_pdf(page, '# Hi', 'u1')
    assert data == b'%PDF-1.4\nsandbox-chromium' and engine == 'sandbox'
    assert sent['method'] == 'POST' and sent['path'] == '/pagepdf' and sent['timeout'] == 120
    assert '<!doctype html>' in sent['body']['html'] and "default-src 'none'" in sent['body']['csp']

    # Tier 3a: sandbox raises DriverError('not_found') -> PyMuPDF fallback
    class NotFoundBox:
        def request(self, method, path, body=None, timeout=None):
            raise DriverError('not_found')

    monkeypatch.setattr(client, 'get_manager', lambda: SimpleNamespace(sandbox=lambda owner: NotFoundBox()))
    data, engine = await pdf.render_pdf(page, '# Fallback Heading', 'u1')
    assert engine == 'pymupdf' and data.startswith(b'%PDF-')
    assert 'Fallback Heading' in _pdf_text(data)

    # Tier 3b: sandbox returns not_found JSON -> PyMuPDF fallback
    class JsonErrorBox:
        def request(self, method, path, body=None, timeout=None):
            return {'ok': False, 'error': 'not_found', 'message': 'old image'}

    monkeypatch.setattr(client, 'get_manager', lambda: SimpleNamespace(sandbox=lambda owner: JsonErrorBox()))
    data, engine = await pdf.render_pdf(page, '# Second Fallback', 'u1')
    assert engine == 'pymupdf' and data.startswith(b'%PDF-')
    assert 'Second Fallback' in _pdf_text(data)


def test_supervisor_pagepdf_endpoint(monkeypatch):
    from cognitrix.computer.sandbox import pagecheck, supervisor

    monkeypatch.setenv('COGNITRIX_SANDBOX_TOKEN', 'test-secret')
    monkeypatch.setattr(supervisor, 'free_memory_mb', lambda: 1024)
    sup = supervisor.Supervisor()
    server = supervisor.make_server(sup, port=0, host='127.0.0.1')
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        def post_raw(path: str, raw: bytes, headers: dict[str, str] | None = None) -> tuple[int, dict]:
            hdrs = {'Authorization': 'Bearer test-secret', 'Content-Type': 'application/json'}
            if headers is not None:
                hdrs = headers
            req = urllib.request.Request(
                f'http://127.0.0.1:{port}{path}',
                data=raw,
                headers=hdrs,
                method='POST',
            )
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
                    return resp.status, json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read())

        def post(path: str, body: dict) -> dict:
            status, data = post_raw(path, json.dumps(body).encode())
            assert status == 200
            return data

        # 401 unauthorized
        status, unauth = post_raw('/pagepdf', b'{}', headers={'Content-Type': 'application/json'})
        assert status == 401 and unauth['error'] == 'unauthorized'

        # 400 invalid JSON and non-dict JSON
        status, bad_json = post_raw('/pagepdf', b'{not-json')
        assert status == 400 and bad_json['error'] == 'bad_request'
        status, non_dict = post_raw('/pagepdf', b'[1, 2, 3]')
        assert status == 400 and non_dict['error'] == 'bad_request'

        # 413 oversized payload
        monkeypatch.setattr(supervisor, 'MAX_PAGEPDF_BYTES', 32)
        status, too_big = post_raw('/pagepdf', b'{"html":"' + b'a' * 64 + b'"}')
        assert status == 413 and too_big['error'] == 'payload_too_large'
        monkeypatch.setattr(supervisor, 'MAX_PAGEPDF_BYTES', 8 * 1024 * 1024)

        # Success
        monkeypatch.setattr(pagecheck, 'find_browser', lambda: '/usr/bin/chromium')
        monkeypatch.setattr(pagecheck, 'print_pdf_html', lambda html, csp, **kw: b'%PDF-1.4\nfrom-sup')
        ok = post('/pagepdf', {'html': '<p>Hi</p>', 'csp': "default-src 'none'"})
        assert ok['ok'] is True
        assert base64.b64decode(ok['pdf']) == b'%PDF-1.4\nfrom-sup'

        # PageCheckError -> browser_failed
        def boom(*args, **kwargs):
            raise pagecheck.PageCheckError('chromium crashed')

        monkeypatch.setattr(pagecheck, 'print_pdf_html', boom)
        failed = post('/pagepdf', {'html': '<p>Hi</p>', 'csp': ''})
        assert failed == {'ok': False, 'error': 'browser_failed', 'message': 'chromium crashed'}

        # Low memory guard
        monkeypatch.setattr(supervisor, 'free_memory_mb', lambda: 128)
        low_mem = post('/pagepdf', {'html': '<p>Hi</p>', 'csp': ''})
        assert low_mem['ok'] is False and low_mem['error'] == 'low_memory'
        monkeypatch.setattr(supervisor, 'free_memory_mb', lambda: 1024)

        # Semaphore busy guard
        busy_sem = threading.Semaphore(0)
        monkeypatch.setattr(supervisor, '_PAGEPDF_SEM', busy_sem)
        monkeypatch.setattr(supervisor, '_PAGEPDF_ACQUIRE_TIMEOUT', 0.05)
        busy = post('/pagepdf', {'html': '<p>Hi</p>', 'csp': ''})
        assert busy['ok'] is False and busy['error'] == 'busy'

        # No browser
        monkeypatch.setattr(pagecheck, 'find_browser', lambda: None)
        no_b = post('/pagepdf', {'html': '<p>Hi</p>', 'csp': ''})
        assert no_b == {'ok': False, 'error': 'no_browser', 'message': 'No Chromium on this computer.'}
    finally:
        server.shutdown()
        server.server_close()


def test_html_sanitization_in_pymupdf_fallback():
    from cognitrix.artifact_pages import pdf

    raw_html = (
        '<!doctype html><html><head>'
        '<base href="https://evil.test/">'
        '<meta http-equiv="refresh" content="0;url=https://evil.test">'
        '<link rel="stylesheet" href="/etc/passwd">'
        '<style>@import url("https://evil.test/steal.css"); '
        'body { background: url("/etc/passwd"); color: #16181a; }</style>'
        '<script>alert("xss")</script>'
        '</head><body>'
        '<iframe src="https://evil.test/frame"></iframe>'
        '<object data="/etc/passwd"></object>'
        '<embed src="/etc/passwd">'
        '<noscript><img src="https://evil.test/ns.png"></noscript>'
        '<p style="background-image: url(https://evil.test/bg.png)">Visible Paragraph</p>'
        '<img src="/etc/passwd" alt="local-file">'
        '<img src="https://remote.test/pixel.png" srcset="https://remote.test/2x.png 2x" alt="remote">'
        f'<img src="data:image/png;base64,{_PNG_1X1_B64}" alt="safe">'
        '</body></html>'
    )
    cleaned = pdf._sanitize_html(raw_html)
    for forbidden in ('<script', '<iframe', '<object', '<embed', '<link', '<meta', '<base', '<noscript',
                      '/etc/passwd', 'evil.test', 'remote.test', '@import'):
        assert forbidden not in cleaned
    assert f'data:image/png;base64,{_PNG_1X1_B64}' in cleaned

    pdf_bytes = pdf._render_pymupdf(raw_html, 'html')
    assert pdf_bytes.startswith(b'%PDF-')
    assert 'Visible Paragraph' in _pdf_text(pdf_bytes)
    doc = fitz.open(stream=pdf_bytes, filetype='pdf')
    try:
        assert len(doc[0].get_images()) == 1
    finally:
        doc.close()


def test_css_sanitizer_linear_redos_and_obfuscation_resistance():
    from cognitrix.artifact_pages import pdf

    # Linear O(n) performance on unclosed url(...) / nested calls / long whitespace (ReDoS regression).
    for payload in (
        'url(' + ' ' * 5000,
        'url(' * 5000,
        '@import ' + ' ' * 5000,
        '/*' + 'a' * 5000,
    ):
        t0 = time.monotonic()
        res = pdf._sanitize_css(payload)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.2, f'CSS sanitizer took {elapsed:.3f}s on {payload[:20]!r}'
        assert 'http' not in res

    # Hex escapes, image-set, -webkit-image-set, and dangerous data: URIs
    obfuscated = (
        '@\\69 mport url("https://evil.test/a.css"); '
        'a { background: \\75 rl("https://evil.test/hex.png"); } '
        'b { background: u/*x*/rl(https://evil.test/comment.png); } '
        'c { background: image-set(url("https://evil.test/1x.png") 1x, url("https://evil.test/2x.png") 2x); } '
        'd { background: -webkit-image-set("https://evil.test/1x.png" 1x); } '
        'e { background: url("data:image/svg+xml;base64,PHN2Zz4="); } '
        'f { background: url("data:text/html,<script>alert(1)</script>"); } '
        f'g {{ background: url("data:image/png;base64,{_PNG_1X1_B64}"); }}'
    )
    cleaned = pdf._sanitize_css(obfuscated)
    for bad in ('evil.test', '@import', 'image-set', 'svg+xml', 'text/html', '<script'):
        assert bad not in cleaned.lower()
    assert f'url("data:image/png;base64,{_PNG_1X1_B64}")' in cleaned


def test_html_sanitization_extended_elements_and_attributes():
    from cognitrix.artifact_pages import pdf

    raw_html = (
        '<body background="https://evil.test/bg.png">'
        '<input type="image" src="https://evil.test/btn.png">'
        '<video poster="https://evil.test/poster.png" src="https://evil.test/vid.mp4"></video>'
        '<img src="data:image/svg+xml;base64,PHN2Zz4=">'
        '<svg><feImage href="https://evil.test/fe.png"></feImage>'
        '<svg:image xlink:href="https://evil.test/svg.png"></svg:image>'
        '<use x:href="https://evil.test/sprite.svg#icon"></use></svg>'
        '<a href="javascript:alert(1)">bad-js</a>'
        '<a href="https://example.com/ok">good-link</a>'
        f'<img src="data:image/png;base64,{_PNG_1X1_B64}">'
        '</body>'
    )
    cleaned = pdf._sanitize_html(raw_html)
    for forbidden in ('evil.test', 'svg+xml', 'javascript:', 'background=', 'poster='):
        assert forbidden not in cleaned.lower()
    assert 'https://example.com/ok' in cleaned
    assert f'data:image/png;base64,{_PNG_1X1_B64}' in cleaned


async def test_pdf_concurrency_cap_returns_503_when_saturated(monkeypatch):
    from cognitrix.artifact_pages import pdf
    from cognitrix.artifact_pages.store import PageError
    from cognitrix.computer.sandbox import client, pagecheck

    started = threading.Event()
    release = threading.Event()

    def slow_print(html, csp, **kw):
        started.set()
        release.wait(timeout=5)
        return b'%PDF-1.4\nok'

    monkeypatch.setattr(pdf, '_PDF_MAX_CONCURRENT', 1)
    monkeypatch.setattr(pdf, '_PDF_ACQUIRE_TIMEOUT', 0.05)
    monkeypatch.setattr(pagecheck, 'find_browser', lambda: '/usr/bin/chromium')
    monkeypatch.setattr(pagecheck, 'print_pdf_html', slow_print)
    monkeypatch.setattr(client, 'sandbox_mode', lambda: None)

    page = SimpleNamespace(format='markdown', title='Cap')
    first = asyncio.create_task(pdf.render_pdf(page, '# One', 'u1'))
    await asyncio.to_thread(started.wait, 2.0)

    with pytest.raises(PageError) as exc:
        await pdf.render_pdf(page, '# Two', 'u1')
    assert exc.value.code == 'pdf_busy' and exc.value.status == 503

    release.set()
    data, engine = await first
    assert data == b'%PDF-1.4\nok' and engine == 'chromium'

    # Slot released: subsequent render succeeds.
    data2, engine2 = await pdf.render_pdf(page, '# Three', 'u1')
    assert data2 == b'%PDF-1.4\nok' and engine2 == 'chromium'


def test_frame_print_css_and_pin_layer_attribute(monkeypatch):
    from cognitrix.artifact_pages import frame
    from cognitrix.config import settings

    md_html = frame.render('# Title', 'markdown', 'Doc')
    assert "pinLayer.setAttribute('data-cognitrix-pin-layer', '1');" in md_html
    assert '@media print{:root[data-cognitrix-theme] body,body{background:#fff;color:#16181a}[data-cognitrix-pin-layer]{display:none !important}}' in md_html
    assert '.md{max-width:none;padding:0;font-size:11.5pt}' in md_html
    assert '.md h1,.md h2,.md h3,.md h4,.md h5,.md h6{break-after:avoid;page-break-after:avoid}' in md_html
    assert '.md tr,.md figure,.md-mermaid{break-inside:avoid;page-break-inside:avoid}' in md_html
    assert '.md thead{display:table-header-group}' in md_html
    assert '.md pre,.md blockquote,.md table' not in md_html
    assert '.md pre{white-space:pre-wrap;word-break:break-word}' in md_html
    assert ':root[data-cognitrix-theme] .md a,.md a{color:#16181a;text-decoration:underline}' in md_html

    frag_html = frame.render('<p>Hello</p>', 'html', 'Frag')
    assert "pinLayer.setAttribute('data-cognitrix-pin-layer', '1');" in frag_html
    assert '@media print{:root[data-cognitrix-theme] body,body{background:#fff;color:#16181a}[data-cognitrix-pin-layer]{display:none !important}}' in frag_html

    # Full-document HTML injects pin-layer hide print CSS without overriding page body colors.
    full_with_head = frame.render('<!doctype html><html><head><title>Dark</title></head><body>Hi</body></html>', 'html', 'Dark')
    assert '<style>@media print{[data-cognitrix-pin-layer]{display:none !important}}</style>' in full_with_head
    assert 'background:#fff' not in full_with_head

    full_no_head = frame.render('<html><body>Hi</body></html>', 'html', 'Dark2')
    assert '<style>@media print{[data-cognitrix-pin-layer]{display:none !important}}</style>' in full_no_head
    assert 'background:#fff' not in full_no_head

    # _ancestors() rejects CR/LF in configured origins.
    monkeypatch.setattr(settings, 'cors_origins', [
        'https://good.example',
        'https://bad.example\r\nX-Injected: 1',
        'https://also-bad.example\nfoo',
    ])
    ancestors = frame._ancestors()
    assert 'https://good.example' in ancestors
    assert 'bad.example' not in ancestors
    assert '\r' not in ancestors and '\n' not in ancestors


def test_pdf_content_disposition_edge_cases():
    from cognitrix.api.routes.artifact_pages import _pdf_content_disposition

    assert _pdf_content_disposition('.pdf') == (
        "attachment; filename=\"artifact.pdf\"; filename*=UTF-8''artifact.pdf"
    )
    assert _pdf_content_disposition('  .PDF  ') == (
        "attachment; filename=\"artifact.pdf\"; filename*=UTF-8''artifact.pdf"
    )
    cd_long = _pdf_content_disposition('word ' * 40)
    assert ' .pdf"' not in cd_long and '..pdf"' not in cd_long
    assert '%20.pdf' not in cd_long
    cd_dots = _pdf_content_disposition('a.' * 80)
    assert '..pdf"' not in cd_dots


def test_onepage_strips_crlf_from_csp():
    from cognitrix.computer.sandbox import pagecheck

    hosting = pagecheck._OnePage('<p>Hi</p>', "default-src 'none'\r\nX-Injected: evil")
    try:
        with urllib.request.urlopen(hosting.url, timeout=5) as resp:  # noqa: S310
            assert resp.status == 200
            assert resp.read() == b'<p>Hi</p>'
            assert resp.headers.get('X-Injected') is None
            csp = resp.headers.get('Content-Security-Policy') or ''
            assert '\r' not in csp and '\n' not in csp
            assert "default-src 'none'" in csp
    finally:
        hosting.close()


def test_print_pdf_html_drives_cdp_and_validates_pdf(monkeypatch):
    from cognitrix.computer.sandbox import pagecheck

    calls: list[tuple[str, dict | None]] = []
    waited: list[tuple[str, int | None]] = []
    pumped: list[float] = []

    class FakeDT:
        def __init__(self) -> None:
            self.events: list[dict] = []

        def wait_for(self, method: str, seconds: float, *, since: int | None = None) -> bool:
            waited.append((method, since))
            return True

        def pump(self, seconds: float) -> None:
            pumped.append(seconds)

    class FakePage:
        def __init__(self, browser: str, *, timeout: float = 30, no_sandbox: bool = False) -> None:
            self.dt = FakeDT()
            self.browser = browser
            self.timeout = timeout
            self.no_sandbox = no_sandbox

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

        def call(self, method: str, params: dict | None = None, timeout: float | None = None) -> dict:
            calls.append((method, params))
            if method == 'Page.navigate':
                return {'frameId': '1'}
            if method == 'Runtime.evaluate':
                return {'result': {'type': 'object', 'value': {'rawMarkdown': False}}}
            if method == 'Page.printToPDF':
                return {'data': base64.b64encode(b'%PDF-1.4\ncdp-pdf').decode('ascii')}
            return {}

    monkeypatch.setattr(pagecheck, '_Page', FakePage)
    out = pagecheck.print_pdf_html('<p>Hello</p>', "default-src 'none'", browser='/usr/bin/chromium', settle=0.5)
    assert out == b'%PDF-1.4\ncdp-pdf'
    assert calls[0] == ('Emulation.setEmulatedMedia', {
        'features': [{'name': 'prefers-color-scheme', 'value': 'light'}],
    })
    assert calls[1][0] == 'Page.navigate' and calls[1][1]['url'].startswith('http://127.0.0.1:')
    assert waited == [('Page.loadEventFired', 0)]
    assert calls[2][0] == 'Runtime.evaluate'
    assert calls[2][1]['awaitPromise'] is True and calls[2][1]['returnByValue'] is True
    assert pumped == [0.5]
    assert calls[3] == ('Page.printToPDF', {
        'printBackground': True,
        'preferCSSPageSize': True,
        'paperWidth': 8.27,
        'paperHeight': 11.69,
        'marginTop': 0.5,
        'marginBottom': 0.5,
        'marginLeft': 0.5,
        'marginRight': 0.5,
        'transferMode': 'ReturnAsBase64',
    })

    # Invalid PDF header raises PageCheckError
    def bad_pdf_call(self, method: str, params: dict | None = None, timeout: float | None = None) -> dict:
        if method == 'Page.printToPDF':
            return {'data': base64.b64encode(b'not-a-pdf').decode('ascii')}
        return {}

    monkeypatch.setattr(FakePage, 'call', bad_pdf_call)
    with pytest.raises(pagecheck.PageCheckError):
        pagecheck.print_pdf_html('<p>Hello</p>', '', browser='/usr/bin/chromium')


async def test_print_pdf_html_buffered_load_timeout_exception_and_raw_markdown_fallback(monkeypatch):
    from cognitrix.artifact_pages import pdf
    from cognitrix.computer.sandbox import client, pagecheck

    # 1. Already-buffered Page.loadEventFired before wait_for is seen via since=start.
    dt = pagecheck._DevTools(ws=None)  # type: ignore[arg-type]
    dt.events.append({'method': 'Network.requestWillBeSent'})
    start = len(dt.events)
    dt.events.append({'method': 'Page.loadEventFired'})
    assert dt.wait_for('Page.loadEventFired', 0.0, since=start) is True
    # Without since, wait_for only looks at events arriving after the call.
    assert dt.wait_for('Page.loadEventFired', 0.0) is False

    # 2. wait_for timeout raises PageCheckError
    class TimeoutPage:
        def __init__(self, browser: str, *, timeout: float = 30, no_sandbox: bool = False) -> None:
            self.dt = SimpleNamespace(
                events=[],
                wait_for=lambda method, seconds, *, since=None: False,
                pump=lambda seconds: None,
            )

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

        def call(self, method: str, params: dict | None = None, timeout: float | None = None) -> dict:
            return {'frameId': '1'} if method == 'Page.navigate' else {}

    monkeypatch.setattr(pagecheck, '_Page', TimeoutPage)
    with pytest.raises(pagecheck.PageCheckError, match='Timed out waiting for the page to load'):
        pagecheck.print_pdf_html('<p>Slow</p>', '', browser='/usr/bin/chromium')

    # 3. Runtime.evaluate exceptionDetails raises PageCheckError
    class EvalErrorPage(TimeoutPage):
        def __init__(self, browser: str, *, timeout: float = 30, no_sandbox: bool = False) -> None:
            super().__init__(browser, timeout=timeout, no_sandbox=no_sandbox)
            self.dt.wait_for = lambda method, seconds, *, since=None: True

        def call(self, method: str, params: dict | None = None, timeout: float | None = None) -> dict:
            if method == 'Runtime.evaluate':
                return {'exceptionDetails': {'text': 'Uncaught ReferenceError'}}
            return {'frameId': '1'} if method == 'Page.navigate' else {}

    monkeypatch.setattr(pagecheck, '_Page', EvalErrorPage)
    with pytest.raises(pagecheck.PageCheckError, match='Uncaught ReferenceError'):
        pagecheck.print_pdf_html('<p>Err</p>', '', browser='/usr/bin/chromium')

    # 4. rawMarkdown: True raises PageCheckError and render_pdf falls back to PyMuPDF
    class RawMarkdownPage(EvalErrorPage):
        def call(self, method: str, params: dict | None = None, timeout: float | None = None) -> dict:
            if method == 'Runtime.evaluate':
                return {'result': {'type': 'object', 'value': {'rawMarkdown': True}}}
            return {'frameId': '1'} if method == 'Page.navigate' else {}

    monkeypatch.setattr(pagecheck, '_Page', RawMarkdownPage)
    with pytest.raises(pagecheck.PageCheckError, match='Markdown renderer unavailable'):
        pagecheck.print_pdf_html('<article id="md"><pre class="raw"># Raw</pre></article>', '', browser='/usr/bin/chromium')

    monkeypatch.setattr(pagecheck, 'find_browser', lambda: '/usr/bin/chromium')
    monkeypatch.setattr(client, 'sandbox_mode', lambda: None)
    data, engine = await pdf.render_pdf(
        SimpleNamespace(format='markdown', title='Backup'), '# Backup Heading', 'u1',
    )
    assert engine == 'pymupdf'
    assert 'Backup Heading' in _pdf_text(data)


def test_real_browser_print_pdf():
    from cognitrix.artifact_pages import frame
    from cognitrix.computer.sandbox import pagecheck

    browser = pagecheck.find_browser()
    if browser is None:
        pytest.skip('no Chromium-family browser installed')
    html = frame.render('# Browser PDF\n\nRendered in Chromium.', 'markdown', 'Browser PDF')
    data = pagecheck.print_pdf_html(
        html, frame.content_security_policy('markdown'), browser=browser, no_sandbox=True,
    )
    assert data.startswith(b'%PDF-')
    text = _pdf_text(data)
    assert 'Browser PDF' in text
    assert 'Rendered in Chromium.' in text
