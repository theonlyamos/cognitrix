"""Export Markdown and HTML artifact pages as PDF.

Uses a three-tier rendering cascade:
1. Local Chromium/Edge/Chrome via ``pagecheck.print_pdf_html``.
2. Sandboxed computer Chromium via ``POST /pagepdf``.
3. In-memory PyMuPDF ``fitz.Story`` fallback with strict HTML/CSS sanitization.
"""
from __future__ import annotations

import asyncio
import base64
import io
import logging
import os
import re
from typing import Any

from cognitrix.artifact_pages import frame
from cognitrix.artifact_pages.store import PageError
from cognitrix.computer.sandbox import pagecheck

logger = logging.getLogger('cognitrix.log')

SUPPORTED_FORMATS = ('markdown', 'html')
MAX_PDF_PAGES = 200

_DECOMPOSE_TAGS = ('script', 'iframe', 'object', 'embed', 'link', 'meta', 'base', 'noscript')
_SAFE_IMG_DATA_RE = re.compile(r'^data:image/(?:png|jpeg|jpg|gif|webp);base64,', re.IGNORECASE)
_CSS_COMMENT_RE = re.compile(r'/\*.*?\*/', re.DOTALL)
_CSS_IMPORT_RE = re.compile(r'@import\b[^;]*(?:;|$)', re.IGNORECASE)
_CSS_URL_RE = re.compile(r'url\s*\(\s*(?:"([^"]*)"|\'([^\']*)\'|([^)]*))\s*\)', re.IGNORECASE)

_MARKDOWN_PRINT_CSS = """
body { font-family: sans-serif; font-size: 11pt; line-height: 1.5; color: #16181a; }
h1 { font-size: 20pt; line-height: 1.25; margin: 0 0 10pt; }
h2 { font-size: 15pt; line-height: 1.3; margin: 16pt 0 6pt; }
h3 { font-size: 12.5pt; line-height: 1.35; margin: 12pt 0 4pt; }
p { margin: 0 0 8pt; }
ul, ol { margin: 0 0 8pt; padding-left: 18pt; }
li { margin: 2pt 0; }
a { color: #16181a; text-decoration: underline; }
code { font-family: monospace; font-size: 9.5pt; background-color: #f0f2f4; padding: 1pt 3pt; }
pre { font-family: monospace; font-size: 9pt; background-color: #f0f2f4; padding: 8pt 10pt; white-space: pre-wrap; margin: 8pt 0; }
pre code { background-color: transparent; padding: 0; }
table { border-collapse: collapse; width: 100%; margin: 10pt 0; font-size: 10pt; }
th, td { border-bottom: 0.75pt solid #d0d4d9; padding: 5pt 6pt; text-align: left; }
blockquote { margin: 10pt 0; padding: 2pt 10pt; border-left: 2.5pt solid #9dc238; color: #3d4145; }
img { max-width: 100%; }
"""

_HTML_PRINT_CSS = """
body { font-family: sans-serif; font-size: 11pt; line-height: 1.5; color: #16181a; }
img { max-width: 100%; }
"""


def _running_as_root() -> bool:
    return hasattr(os, 'geteuid') and os.geteuid() == 0


def _replace_css_url(match: re.Match[str]) -> str:
    raw = next((g for g in match.groups() if g is not None), '')
    clean = re.sub(r'[\x00-\x1f\x7f\s]+', '', raw)
    if clean.lower().startswith('data:'):
        return match.group(0)
    return 'none'


def _sanitize_css(css: str) -> str:
    cleaned = _CSS_COMMENT_RE.sub('', css or '')
    cleaned = _CSS_IMPORT_RE.sub('', cleaned)
    return _CSS_URL_RE.sub(_replace_css_url, cleaned)


def _is_safe_img_src(value: Any) -> bool:
    clean = re.sub(r'[\x00-\x1f\x7f]+', '', str(value or '')).strip()
    return bool(_SAFE_IMG_DATA_RE.match(clean))


def _sanitize_html(raw_html: str) -> str:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(raw_html or '', 'html.parser')
    for tag in soup.find_all(list(_DECOMPOSE_TAGS)):
        tag.decompose()
    for style_tag in soup.find_all('style'):
        css_text = style_tag.get_text()
        style_tag.clear()
        style_tag.append(_sanitize_css(css_text))
    for el in soup.find_all(True):
        if el.has_attr('style'):
            el['style'] = _sanitize_css(str(el.get('style') or ''))
        if el.name == 'img':
            if el.has_attr('srcset'):
                del el['srcset']
            if el.has_attr('src') and not _is_safe_img_src(el.get('src')):
                del el['src']
        elif el.name in ('source', 'video', 'audio', 'image', 'use'):
            for attr in ('src', 'srcset', 'poster', 'href', 'xlink:href'):
                if el.has_attr(attr) and not _is_safe_img_src(el.get(attr)):
                    del el[attr]
    return str(soup)


def _pdf_in_sandbox(owner: str, html: str, csp: str) -> bytes:
    from cognitrix.computer import DriverError, Unsupported
    from cognitrix.computer.sandbox.client import get_manager

    try:
        box = get_manager().sandbox(owner)
        out = box.request('POST', '/pagepdf', {'html': html, 'csp': csp}, timeout=120)
    except (DriverError, Unsupported) as exc:
        raise PageError('sandbox_pdf_failed', str(exc), 502) from None
    if not isinstance(out, dict) or not out.get('ok'):
        msg = str(out.get('message') or 'Sandbox PDF export failed.') if isinstance(out, dict) else 'Invalid sandbox response.'
        raise PageError('sandbox_pdf_failed', msg, 502)
    raw_b64 = out.get('pdf')
    if not isinstance(raw_b64, str) or not raw_b64:
        raise PageError('sandbox_pdf_failed', 'Sandbox returned empty PDF data.', 502)
    try:
        data = base64.b64decode(raw_b64, validate=True)
    except (ValueError, TypeError) as exc:
        raise PageError('sandbox_pdf_failed', f'Sandbox returned invalid PDF data: {exc}', 502) from None
    if not data.startswith(b'%PDF-'):
        raise PageError('sandbox_pdf_failed', 'Sandbox returned an invalid PDF document.', 502)
    return data


def _render_pymupdf(source: str, fmt: str) -> bytes:
    import fitz
    from markdown_it import MarkdownIt

    if fmt == 'markdown':
        rendered = MarkdownIt('commonmark', {'html': False}).enable(['table', 'strikethrough']).render(source or '')
        body_html = _sanitize_html(rendered)
        user_css = _MARKDOWN_PRINT_CSS
    else:
        body_html = _sanitize_html(source or '')
        user_css = _HTML_PRINT_CSS

    buf = io.BytesIO()
    try:
        writer = fitz.DocumentWriter(buf)
        try:
            # Never pass a filesystem archive so MuPDF cannot resolve local paths.
            story = fitz.Story(body_html or '<p></p>', user_css=user_css)
            mediabox = fitz.paper_rect('a4')
            where = mediabox + (36, 36, -36, -36)
            pages = 0
            more = True
            while more and pages < MAX_PDF_PAGES:
                dev = writer.begin_page(mediabox)
                more, filled = story.place(where)
                story.draw(dev, None)
                writer.end_page()
                pages += 1
                rect = fitz.Rect(filled)
                if more and (rect.is_empty or rect.height <= 0):
                    break
        finally:
            writer.close()
    except PageError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise PageError('pdf_failed', f'Could not generate PDF: {exc}', 500) from None

    data = buf.getvalue()
    if not data.startswith(b'%PDF-'):
        raise PageError('pdf_failed', 'Could not generate a valid PDF document.', 500)
    return data


async def render_pdf(page: Any, source: str, owner: str) -> tuple[bytes, str]:
    """Render a Markdown or HTML artifact page to ``(pdf_bytes, engine)``."""
    fmt = str(getattr(page, 'format', '') or '').strip().lower()
    if fmt not in SUPPORTED_FORMATS:
        raise PageError('unsupported_format', 'Only Markdown and HTML pages can be downloaded as PDF.', 400)

    title = str(getattr(page, 'title', '') or 'Artifact')
    html_doc: str | None = None
    csp: str | None = None

    browser = pagecheck.find_browser()
    if browser is not None:
        html_doc = frame.render(source, fmt, title)
        csp = frame.content_security_policy(fmt)
        try:
            pdf_bytes = await asyncio.to_thread(
                pagecheck.print_pdf_html,
                html_doc,
                csp,
                browser=browser,
                no_sandbox=_running_as_root(),
            )
            return pdf_bytes, 'chromium'
        except pagecheck.PageCheckError as exc:
            logger.info('PDF export with local browser failed, falling back: %s', exc)

    from cognitrix.computer.sandbox.client import sandbox_mode

    if sandbox_mode():
        if html_doc is None:
            html_doc = frame.render(source, fmt, title)
            csp = frame.content_security_policy(fmt)
        try:
            pdf_bytes = await asyncio.to_thread(_pdf_in_sandbox, owner, html_doc, csp or '')
            return pdf_bytes, 'sandbox'
        except PageError as exc:
            logger.info('PDF export in sandbox failed, falling back: %s', exc)

    pdf_bytes = await asyncio.to_thread(_render_pymupdf, source, fmt)
    return pdf_bytes, 'pymupdf'
