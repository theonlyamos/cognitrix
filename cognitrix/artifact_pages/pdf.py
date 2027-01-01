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
import re
import weakref
from typing import Any

from cognitrix.artifact_pages import frame
from cognitrix.artifact_pages.store import PageError
from cognitrix.computer.sandbox import pagecheck

logger = logging.getLogger('cognitrix.log')

SUPPORTED_FORMATS = ('markdown', 'html')
MAX_PDF_PAGES = 200

_PDF_MAX_CONCURRENT = 2
_PDF_ACQUIRE_TIMEOUT = 15.0
_PDF_SEMAPHORES: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, tuple[int, asyncio.Semaphore]
] = weakref.WeakKeyDictionary()

_DECOMPOSE_TAGS = frozenset(('script', 'iframe', 'object', 'embed', 'link', 'meta', 'base', 'noscript'))
_SAFE_IMG_DATA_RE = re.compile(r'^data:image/(?:png|jpeg|jpg|gif|webp);base64,', re.IGNORECASE)
_SAFE_B64_TAIL_RE = re.compile(r'^[A-Za-z0-9+/=_-]+$')
_CSS_WS = frozenset(' \t\r\n\f')
_CSS_HEX = frozenset('0123456789abcdefABCDEF')
_CSS_HEX_KEEP_ESCAPED = {
    '<': '\\3c ',
    '>': '\\3e ',
    '/': '\\2f ',
    '\n': '\\a ',
    '\r': '\\d ',
    '\f': '\\c ',
}
_CSS_FUNC_NAMES = ('-webkit-image-set', 'image-set', 'url')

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


def _pdf_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    limit = max(1, int(_PDF_MAX_CONCURRENT))
    entry = _PDF_SEMAPHORES.get(loop)
    if entry is None or entry[0] != limit:
        sem = asyncio.Semaphore(limit)
        _PDF_SEMAPHORES[loop] = (limit, sem)
        return sem
    return entry[1]


def _is_css_ident_char(ch: str) -> bool:
    return ch.isalnum() or ch in ('-', '_') or ord(ch) >= 0x80


def _strip_css_comments(css: str) -> str:
    """Remove ``/* ... */`` comments outside quoted strings in O(n) time,
    replacing each comment with a single space so adjacent tokens cannot fuse."""
    if '/*' not in css:
        return css
    out: list[str] = []
    i = 0
    n = len(css)
    quote: str | None = None
    while i < n:
        ch = css[i]
        if quote is not None:
            if ch == '\\' and i + 1 < n:
                if css[i + 1] == '\r' and i + 2 < n and css[i + 2] == '\n':
                    out.append(css[i:i + 3])
                    i += 3
                else:
                    out.append(css[i:i + 2])
                    i += 2
                continue
            out.append(ch)
            if ch == quote or ch in ('\n', '\r', '\f'):
                quote = None
            i += 1
            continue
        if ch == '\\' and i + 1 < n:
            if css[i + 1] == '\r' and i + 2 < n and css[i + 2] == '\n':
                out.append(css[i:i + 3])
                i += 3
            else:
                out.append(css[i:i + 2])
                i += 2
            continue
        if ch in ('"', "'"):
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == '/' and i + 1 < n and css[i + 1] == '*':
            out.append(' ')
            end = css.find('*/', i + 2)
            if end == -1:
                break
            i = end + 2
            continue
        out.append(ch)
        i += 1
    return ''.join(out)


def _decode_css_escapes(css: str) -> str:
    """Decode CSS backslash escapes in O(n) time so obfuscated keywords cannot bypass checks.

    Characters that could introduce a new escape, break out of a string, start a comment,
    or close a ``<style>`` element (``\\``, ``"``, ``'``, ``<``, ``>``, ``/``, newlines)
    are kept escaped so decoding is idempotent and cannot create dangerous tokens.
    """
    if '\\' not in css:
        return css
    out: list[str] = []
    i = 0
    n = len(css)
    while i < n:
        ch = css[i]
        if ch != '\\':
            out.append(ch)
            i += 1
            continue
        if i + 1 >= n:
            out.append('\ufffd')
            break
        nxt = css[i + 1]
        if nxt == '\r':
            i += 3 if (i + 2 < n and css[i + 2] == '\n') else 2
            continue
        if nxt in ('\n', '\f'):
            i += 2
            continue
        if nxt in _CSS_HEX:
            j = i + 1
            end = min(n, j + 6)
            while j < end and css[j] in _CSS_HEX:
                j += 1
            cp = int(css[i + 1:j], 16)
            if j < n:
                if css[j] == '\r' and j + 1 < n and css[j + 1] == '\n':
                    j += 2
                elif css[j] in _CSS_WS:
                    j += 1
            if cp == 0 or cp > 0x10FFFF or (0xD800 <= cp <= 0xDFFF):
                out.append('\ufffd')
            else:
                decoded = chr(cp)
                if decoded in ('"', "'", '\\'):
                    out.append('\\')
                    out.append(decoded)
                elif decoded in _CSS_HEX_KEEP_ESCAPED:
                    out.append(_CSS_HEX_KEEP_ESCAPED[decoded])
                else:
                    out.append(decoded)
            i = j
            continue
        if nxt in ('"', "'", '\\'):
            out.append('\\')
            out.append(nxt)
        elif nxt in _CSS_HEX_KEEP_ESCAPED:
            out.append(_CSS_HEX_KEEP_ESCAPED[nxt])
        else:
            out.append(nxt)
        i += 2
    return ''.join(out)


def _strip_css_imports(css: str) -> str:
    """Strip ``@import`` at-rules in O(n) time (case-insensitive), replacing each
    stripped rule with a single space so adjacent tokens cannot fuse."""
    lower = css.lower()
    if '@import' not in lower:
        return css
    out: list[str] = []
    i = 0
    n = len(css)
    while i < n:
        pos = lower.find('@import', i)
        if pos == -1:
            out.append(css[i:])
            break
        after = pos + 7
        if after < n and _is_css_ident_char(css[after]):
            out.append(css[i:after])
            i = after
            continue
        if pos > i:
            out.append(css[i:pos])
        j = after
        quote: str | None = None
        depth = 0
        while j < n:
            ch = css[j]
            if quote is not None:
                if ch == '\\' and j + 1 < n:
                    j += 2
                    continue
                if ch == quote or ch in ('\n', '\r', '\f'):
                    quote = None
                j += 1
                continue
            if ch in ('"', "'"):
                quote = ch
                j += 1
                continue
            if ch == '(':
                depth += 1
                j += 1
                continue
            if ch == ')':
                if depth > 0:
                    depth -= 1
                j += 1
                continue
            if depth == 0:
                if ch == ';':
                    j += 1
                    break
                if ch in ('}', '\n', '\r'):
                    break
            j += 1
        out.append(' ')
        i = j
    return ''.join(out)


def _sanitize_css_url_arg(raw_arg: str) -> str:
    inner = raw_arg.strip()
    if len(inner) >= 2 and inner[0] in ('"', "'") and inner[-1] == inner[0]:
        inner = inner[1:-1]
    clean = re.sub(r'[\x00-\x1f\x7f\s]+', '', inner)
    match = _SAFE_IMG_DATA_RE.match(clean)
    if match and _SAFE_B64_TAIL_RE.match(clean[match.end():]):
        return f'url("{clean}")'
    return 'none'


def _sanitize_css_functions(css: str) -> str:
    """Linearly sanitize ``url(...)``, ``image-set(...)``, and ``-webkit-image-set(...)``."""
    lower = css.lower()
    if 'url' not in lower and 'image-set' not in lower:
        return css
    out: list[str] = []
    i = 0
    n = len(css)
    while i < n:
        ch = lower[i]
        matched_name: str | None = None
        if ch in ('u', 'i', '-') and (i == 0 or not _is_css_ident_char(css[i - 1])):
            for name in _CSS_FUNC_NAMES:
                if lower.startswith(name, i):
                    matched_name = name
                    break
        if matched_name is not None:
            k = i + len(matched_name)
            while k < n and css[k] in _CSS_WS:
                k += 1
            if k < n and css[k] == '(':
                j = k + 1
                depth = 1
                quote: str | None = None
                while j < n and depth > 0:
                    c = css[j]
                    if quote is not None:
                        if c == '\\' and j + 1 < n:
                            j += 2
                            continue
                        if c == quote:
                            quote = None
                        j += 1
                        continue
                    if c in ('"', "'"):
                        quote = c
                    elif c == '(':
                        depth += 1
                    elif c == ')':
                        depth -= 1
                        if depth == 0:
                            break
                    j += 1
                if depth > 0:
                    out.append('none')
                    break
                if matched_name == 'url':
                    out.append(_sanitize_css_url_arg(css[k + 1:j]))
                else:
                    out.append('none')
                i = j + 1
                continue
            out.append(css[i:k])
            i = k
            continue
        out.append(css[i])
        i += 1
    return ''.join(out)


def _sanitize_css(css: str) -> str:
    cleaned = css or ''
    for _ in range(4):
        nxt = _strip_css_comments(cleaned)
        nxt = _decode_css_escapes(nxt)
        nxt = _strip_css_imports(nxt)
        nxt = _sanitize_css_functions(nxt)
        if nxt == cleaned:
            break
        cleaned = nxt
    return cleaned


def _is_safe_img_src(value: Any) -> bool:
    if isinstance(value, list):
        value = ' '.join(str(v) for v in value)
    clean = re.sub(r'[\x00-\x1f\x7f]+', '', str(value or '')).strip()
    return bool(_SAFE_IMG_DATA_RE.match(clean))


def _sanitize_html(raw_html: str) -> str:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(raw_html or '', 'html.parser')
    to_remove = [
        tag for tag in soup.find_all(True)
        if (tag.name or '').rsplit(':', 1)[-1].lower() in _DECOMPOSE_TAGS
    ]
    for tag in to_remove:
        if not getattr(tag, 'decomposed', False):
            tag.decompose()
    for style_tag in soup.find_all(True):
        if (style_tag.name or '').rsplit(':', 1)[-1].lower() == 'style':
            css_text = style_tag.get_text()
            style_tag.clear()
            style_tag.append(_sanitize_css(css_text).replace('<', '\\3c '))
    for el in soup.find_all(True):
        local = (el.name or '').rsplit(':', 1)[-1].lower()
        for attr in list(el.attrs.keys()):
            attr_lower = str(attr).lower()
            if attr_lower == 'style':
                el[attr] = _sanitize_css(str(el.get(attr) or ''))
            elif attr_lower in ('background', 'srcset', 'poster'):
                del el[attr]
            elif attr_lower in ('src', 'href') or attr_lower.endswith(':href'):
                val = el.get(attr)
                val_str = ' '.join(str(v) for v in val) if isinstance(val, list) else str(val or '')
                if local == 'a' and attr_lower == 'href':
                    scheme = re.sub(r'[\x00-\x1f\x7f\s]+', '', val_str).lower()
                    if scheme.startswith(('javascript:', 'vbscript:', 'data:')):
                        del el[attr]
                elif not _is_safe_img_src(val_str):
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
            stalled = False
            while more and pages < MAX_PDF_PAGES:
                dev = writer.begin_page(mediabox)
                more, filled = story.place(where)
                story.draw(dev, None)
                writer.end_page()
                pages += 1
                rect = fitz.Rect(filled)
                if more and (rect.is_empty or rect.height <= 0):
                    stalled = True
                    break
            if more and not stalled:
                raise PageError(
                    'pdf_too_large',
                    f'This page exceeds the {MAX_PDF_PAGES}-page PDF export limit.',
                    413,
                )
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

    from cognitrix.computer.sandbox.client import sandbox_mode

    browser = pagecheck.find_browser()
    use_sandbox = bool(sandbox_mode())

    if browser is not None or use_sandbox:
        sem = _pdf_semaphore()
        try:
            await asyncio.wait_for(sem.acquire(), timeout=float(_PDF_ACQUIRE_TIMEOUT))
        except TimeoutError:
            raise PageError('pdf_busy', 'Too many PDF exports in progress. Please try again shortly.', 503) from None
        try:
            if browser is not None:
                html_doc = frame.render(source, fmt, title)
                csp = frame.content_security_policy(fmt)
                try:
                    pdf_bytes = await asyncio.to_thread(
                        pagecheck.print_pdf_html,
                        html_doc,
                        csp,
                        browser=browser,
                        no_sandbox=pagecheck.running_as_root(),
                    )
                    return pdf_bytes, 'chromium'
                except pagecheck.PageCheckError as exc:
                    logger.info('PDF export with local browser failed, falling back: %s', exc)

            if use_sandbox:
                if html_doc is None:
                    html_doc = frame.render(source, fmt, title)
                    csp = frame.content_security_policy(fmt)
                try:
                    pdf_bytes = await asyncio.to_thread(_pdf_in_sandbox, owner, html_doc, csp or '')
                    return pdf_bytes, 'sandbox'
                except PageError as exc:
                    logger.info('PDF export in sandbox failed, falling back: %s', exc)
        finally:
            sem.release()

    pdf_bytes = await asyncio.to_thread(_render_pymupdf, source, fmt)
    return pdf_bytes, 'pymupdf'
