"""PDF export for Markdown and HTML artifact pages."""
from __future__ import annotations

import base64
import json
import threading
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
        assert 'Alpha v1' in _pdf_text(r_v1.content)
        assert (await http_kofi.get(f'/artifact-pages/{pid}/pdf?v=2')).status_code == 404
        assert (await http_kofi.get(f'/artifact-pages/{pid}/pdf?version_id={v2_head_id}')).status_code == 404
        assert (await http_kofi.get(f'/artifact-pages/{pid}/pdf?v=2&version_id={sibling.id}')).status_code == 404

    async with _client_for(amos) as http_amos:
        r_head = await http_amos.get(f'/artifact-pages/{pid}/pdf')
        r_old = await http_amos.get(f'/artifact-pages/{pid}/pdf?v=1')
        r_sib = await http_amos.get(f'/artifact-pages/{pid}/pdf?v=2&version_id={sibling.id}')
        assert r_head.status_code == 200 and 'Secret v2' in _pdf_text(r_head.content)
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
    sup = supervisor.Supervisor()
    server = supervisor.make_server(sup, port=0, host='127.0.0.1')
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        def post(path: str, body: dict) -> dict:
            req = urllib.request.Request(
                f'http://127.0.0.1:{port}{path}',
                data=json.dumps(body).encode(),
                headers={
                    'Authorization': 'Bearer test-secret',
                    'Content-Type': 'application/json',
                },
                method='POST',
            )
            with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
                assert resp.status == 200
                return json.loads(resp.read())

        monkeypatch.setattr(pagecheck, 'find_browser', lambda: '/usr/bin/chromium')
        monkeypatch.setattr(pagecheck, 'print_pdf_html', lambda html, csp, **kw: b'%PDF-1.4\nfrom-sup')
        ok = post('/pagepdf', {'html': '<p>Hi</p>', 'csp': "default-src 'none'"})
        assert ok['ok'] is True
        assert base64.b64decode(ok['pdf']) == b'%PDF-1.4\nfrom-sup'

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


def test_frame_print_css_and_pin_layer_attribute():
    from cognitrix.artifact_pages import frame

    md_html = frame.render('# Title', 'markdown', 'Doc')
    assert "pinLayer.setAttribute('data-cognitrix-pin-layer', '1');" in md_html
    assert '@media print{body{background:#fff;color:#16181a}[data-cognitrix-pin-layer]{display:none !important}}' in md_html
    assert '.md{max-width:none;padding:0;font-size:11.5pt}' in md_html
    assert '.md h1,.md h2,.md h3{break-after:avoid;page-break-after:avoid}' in md_html
    assert '.md pre,.md blockquote,.md table,.md figure,.md-mermaid{break-inside:avoid;page-break-inside:avoid}' in md_html
    assert '.md pre{white-space:pre-wrap;word-break:break-word}' in md_html
    assert '.md a{color:#16181a;text-decoration:underline}' in md_html

    frag_html = frame.render('<p>Hello</p>', 'html', 'Frag')
    assert "pinLayer.setAttribute('data-cognitrix-pin-layer', '1');" in frag_html
    assert '@media print{body{background:#fff;color:#16181a}[data-cognitrix-pin-layer]{display:none !important}}' in frag_html


def test_print_pdf_html_drives_cdp_and_validates_pdf(monkeypatch):
    from cognitrix.computer.sandbox import pagecheck

    calls: list[tuple[str, dict | None]] = []
    waited: list[str] = []
    pumped: list[float] = []

    class FakeDT:
        def wait_for(self, method: str, seconds: float) -> bool:
            waited.append(method)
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
    assert waited == ['Page.loadEventFired']
    assert calls[2][0] == 'Runtime.evaluate' and calls[2][1]['awaitPromise'] is True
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
