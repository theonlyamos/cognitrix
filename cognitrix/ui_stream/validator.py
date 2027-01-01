"""Closed-allowlist static validator for Phase 2 streaming ``cognitrix-ui`` JSX.

Enforces the 16-primitive design-system allowlist plus hydration nodes and
``Fragment``, blocks raw HTML / XSS / prototype pollution / global-escape
probes, bounds source size, tag count, and nesting depth, and extracts
complete read-only hydration references.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

ALLOWED_PRIMITIVES: frozenset[str] = frozenset({
    'Stack',
    'Grid',
    'Tabs',
    'Metric',
    'Chart',
    'Table',
    'Diff',
    'Code',
    'Callout',
    'Progress',
    'Slider',
    'Toggle',
    'Select',
    'Input',
    'ActionBar',
    'Embed',
})

HYDRATION_COMPONENTS: frozenset[str] = frozenset({
    'ArtifactImage',
    'FilePreview',
})

ALLOWED_COMPONENTS: frozenset[str] = (
    ALLOWED_PRIMITIVES | HYDRATION_COMPONENTS | frozenset({'Fragment'})
)

FORBIDDEN_IDENTIFIERS: frozenset[str] = frozenset({
    'eval',
    'Function',
    'fetch',
    'XMLHttpRequest',
    'WebSocket',
    'sendBeacon',
    'importScripts',
    'window',
    'document',
    'globalThis',
    'self',
    'localStorage',
    'sessionStorage',
    'indexedDB',
    '__proto__',
    'constructor',
    'prototype',
})

FORBIDDEN_DOM_PROPS: frozenset[str] = frozenset({
    'dangerouslySetInnerHTML',
    'innerHTML',
    'outerHTML',
})

FORBIDDEN_STYLE_PROPS: frozenset[str] = frozenset({
    'style',
    'className',
    'class',
})

MAX_SOURCE_BYTES = 64 * 1024
MAX_TAGS = 300
MAX_DEPTH = 12

# Keywords that can legally precede a JSX opening tag in JS expressions.
_JSX_PRECEDING_KEYWORDS: frozenset[str] = frozenset({
    'return',
    'case',
    'yield',
    'await',
    'else',
    'do',
    'throw',
    'default',
    'export',
    'in',
    'of',
    'typeof',
    'void',
    'delete',
    'new',
})

# Strict ECMAScript reserved words (never valid variable names in any mode)
# that can legally precede a JavaScript regex literal.
_REGEX_PRECEDING_KEYWORDS: frozenset[str] = frozenset({
    'return',
    'case',
    'else',
    'do',
    'throw',
    'default',
    'export',
    'in',
    'instanceof',
    'typeof',
    'void',
    'delete',
    'new',
})

_CONTROL_PAREN_KEYWORDS: frozenset[str] = frozenset({'if', 'while', 'for', 'with'})
_BLOCK_PRECEDING_KEYWORDS: frozenset[str] = frozenset({'else', 'do', 'try', 'finally'})
_REGEX_LINE_TERMINATORS: frozenset[str] = frozenset({'\n', '\r', '\u2028', '\u2029'})

# Dangerous HTML tag names rejected as JSX elements (case-insensitive);
# lowercase/non-PascalCase <embed> is also rejected while PascalCase <Embed> is allowed.
_DANGEROUS_HTML_TAGS: frozenset[str] = frozenset({
    'script',
    'iframe',
    'style',
    'link',
    'object',
})
_DANGEROUS_DOM_PROP_RE = re.compile(
    r'\b(dangerouslySetInnerHTML|innerHTML|outerHTML)\b',
)
_DANGEROUS_URI_RE = re.compile(
    r'(?:'
    r'j\s*a\s*v\s*a\s*s\s*c\s*r\s*i\s*p\s*t\s*:'
    r'|v\s*b\s*s\s*c\s*r\s*i\s*p\s*t\s*:'
    r'|d\s*a\s*t\s*a\s*:\s*text\s*/\s*html'
    r'|d\s*a\s*t\s*a\s*:\s*application\s*/\s*xhtml'
    r')',
    re.IGNORECASE,
)
_EVENT_HANDLER_ATTR_RE = re.compile(r'^on[A-Za-z0-9_]+$')
_URL_PROP_NAMES: frozenset[str] = frozenset({'href', 'src', 'url', 'to', 'action'})
_IDENT_ESCAPE_RE = re.compile(r'\\u\{([0-9a-fA-F]+)\}|\\u([0-9a-fA-F]{4})')
_DYNAMIC_IMPORT_RE = re.compile(r'(?<![\w$.])import\s*\(')
_HEX_DIGITS: frozenset[str] = frozenset('0123456789abcdefABCDEF')

HydrationKind = Literal['artifact_image', 'file_preview', 'tool_data']


@dataclass(frozen=True)
class HydrationRef:
    """A complete read-only hydration target extracted from a JSX tag."""

    node_id: str
    kind: HydrationKind
    ref_id: str
    props: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        return {
            'node_id': self.node_id,
            'kind': self.kind,
            'ref_id': self.ref_id,
            'props': dict(self.props),
        }


@dataclass
class ValidationResult:
    """Result of validating a ``cognitrix-ui`` JSX block."""

    ok: bool
    errors: list[str] = field(default_factory=list)
    hydration_refs: list[HydrationRef] = field(default_factory=list)
    summary: str = ''
    security_violation: bool = False
    cap_violation: bool = False
    tag_count: int = 0
    max_depth: int = 0
    components_used: list[str] = field(default_factory=list)


def _decode_js_identifier(raw: str) -> str:
    if '\\u' not in raw:
        return raw

    def _sub(match: re.Match[str]) -> str:
        hex_code = match.group(1) or match.group(2)
        try:
            return chr(int(hex_code, 16))
        except (ValueError, OverflowError):
            return match.group(0)

    return _IDENT_ESCAPE_RE.sub(_sub, raw)


def _decode_js_string(raw: str) -> str:
    """Decode basic JS string escapes (including \\uXXXX and \\xXX) for inspection."""
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == '\\' and i + 1 < n:
            nxt = raw[i + 1]
            if nxt == 'u':
                if i + 2 < n and raw[i + 2] == '{':
                    end = raw.find('}', i + 3)
                    if end != -1:
                        try:
                            out.append(chr(int(raw[i + 3:end], 16)))
                            i = end + 1
                            continue
                        except (ValueError, OverflowError):
                            pass
                elif i + 6 <= n:
                    try:
                        out.append(chr(int(raw[i + 2:i + 6], 16)))
                        i += 6
                        continue
                    except (ValueError, OverflowError):
                        pass
            elif nxt == 'x' and i + 4 <= n:
                try:
                    out.append(chr(int(raw[i + 2:i + 4], 16)))
                    i += 4
                    continue
                except (ValueError, OverflowError):
                    pass
            elif nxt == 'n':
                out.append('\n')
                i += 2
                continue
            elif nxt == 'r':
                out.append('\r')
                i += 2
                continue
            elif nxt == 't':
                out.append('\t')
                i += 2
                continue
            out.append(nxt)
            i += 2
            continue
        out.append(ch)
        i += 1
    return ''.join(out)


def _strip_control_chars(value: str) -> str:
    return ''.join(ch for ch in value if ord(ch) >= 0x20 and ord(ch) != 0x7F)


def _check_dangerous_uri(text: str) -> str | None:
    cleaned = _strip_control_chars(text)
    m = _DANGEROUS_URI_RE.search(cleaned)
    if m is not None:
        return m.group(0).strip()
    return None


def _is_ident_start(ch: str) -> bool:
    return ch.isalpha() or ch in ('_', '$', '\\')


def _is_ident_part(ch: str) -> bool:
    return ch.isalnum() or ch in ('_', '$', '\\')


def _reaches_eof_or_incomplete_unicode_escape(source: str, pos: int) -> bool:
    """Return True when ``pos`` is at EOF or only followed by an incomplete unicode escape."""
    if pos >= len(source):
        return True
    tail = source[pos:]
    if tail == '\\':
        return True
    if tail.startswith('\\u{'):
        rest = tail[3:]
        return '}' not in rest and all(ch in _HEX_DIGITS for ch in rest)
    if tail.startswith('\\u'):
        rest = tail[2:]
        return len(rest) < 4 and all(ch in _HEX_DIGITS for ch in rest)
    return False


def _prev_allows_jsx(prev_kind: str, prev_val: str) -> bool:
    """Whether ``<`` after ``(prev_kind, prev_val)`` starts a JSX tag vs ``<`` op."""
    if prev_kind in (
        'start',
        'jsx_child',
        'close_jsx',
        'open_paren',
        'open_bracket',
        'open_brace',
        'punct',
    ):
        return True
    if prev_kind == 'ident' and prev_val in _JSX_PRECEDING_KEYWORDS:
        return True
    return False


def _prev_allows_regex(prev_kind: str, prev_val: str) -> bool:
    """Whether ``/`` after ``(prev_kind, prev_val)`` starts a JS regex literal vs division."""
    if prev_kind in (
        'start',
        'open_paren',
        'open_bracket',
        'open_brace',
        'punct',
        'control_close_paren',
        'block_close_brace',
    ):
        return True
    if prev_kind == 'ident' and prev_val in _REGEX_PRECEDING_KEYWORDS:
        return True
    return False


def _scan_regex_literal(source: str, start: int) -> tuple[int, bool, bool]:
    """Scan a JS regex literal ``/pattern/flags`` starting at ``start``.

    Returns ``(next_index, closed, in_class)``. Unescaped line terminators
    abort the scan immediately at the line terminator with ``closed=False`` so
    subsequent lines are never swallowed.
    """
    i = start + 1
    n = len(source)
    in_class = False
    while i < n:
        ch = source[i]
        if ch in _REGEX_LINE_TERMINATORS:
            return i, False, in_class
        if ch == '\\':
            if i + 1 >= n:
                return n, False, in_class
            if source[i + 1] in _REGEX_LINE_TERMINATORS:
                return i + 1, False, in_class
            i += 2
            continue
        if in_class:
            if ch == ']':
                in_class = False
            i += 1
            continue
        if ch == '[':
            in_class = True
            i += 1
            continue
        if ch == '/':
            i += 1
            while i < n and source[i].isascii() and source[i].isalpha():
                i += 1
            return i, True, False
        i += 1
    return n, False, in_class


def _scan_string(source: str, start: int, quote: str) -> tuple[int, str, bool]:
    """Scan a single/double quoted string starting at ``start``.

    Returns ``(next_index, raw_inner, closed)``.
    """
    i = start + 1
    n = len(source)
    while i < n:
        ch = source[i]
        if ch == '\\':
            i += 2
            continue
        if ch == quote:
            return i + 1, source[start + 1:i], True
        i += 1
    return n, source[start + 1:], False


def _check_bracket_subscript_strings(
    expr: str,
    errors: list[str],
    mark_security: list[bool],
) -> None:
    """Reject computed bracket accesses referencing forbidden keys (e.g. ``x['__proto__']``)."""
    # Evaluate simple string/template literals and '+' concatenations inside [...].
    parts: list[str] = []
    i = 0
    n = len(expr)
    only_strings = True
    while i < n:
        ch = expr[i]
        if ch.isspace() or ch == '+':
            i += 1
            continue
        if ch in ('"', "'", '`'):
            end, inner, closed = _scan_string(expr, i, ch)
            if not closed or (ch == '`' and '${' in inner):
                only_strings = False
                break
            decoded = _decode_js_string(inner)
            if decoded in FORBIDDEN_IDENTIFIERS or decoded in FORBIDDEN_DOM_PROPS:
                errors.append(f'Forbidden property access: {decoded!r}')
                mark_security[0] = True
                return
            parts.append(decoded)
            i = end
            continue
        only_strings = False
        break
    if only_strings and parts:
        joined = ''.join(parts)
        if joined in FORBIDDEN_IDENTIFIERS or joined in FORBIDDEN_DOM_PROPS:
            errors.append(f'Forbidden computed property access: {joined!r}')
            mark_security[0] = True


def _add_unique(errors: list[str], message: str) -> None:
    if message not in errors:
        errors.append(message)


def _record_hydration_ref(
    tag_name: str,
    attrs: dict[str, str],
    refs: list[HydrationRef],
    seen: set[tuple[str, str]],
) -> None:
    if tag_name == 'ArtifactImage':
        ref_id = (
            (attrs.get('artifactId') or '').strip()
            or (attrs.get('nodeId') or '').strip()
            or (attrs.get('id') or '').strip()
        )
        if ref_id and ('artifact_image', ref_id) not in seen:
            seen.add(('artifact_image', ref_id))
            refs.append(HydrationRef(
                node_id=ref_id,
                kind='artifact_image',
                ref_id=ref_id,
                props=dict(attrs),
            ))
    elif tag_name == 'FilePreview':
        ref_id = (
            (attrs.get('fileId') or '').strip()
            or (attrs.get('artifactId') or '').strip()
            or (attrs.get('nodeId') or '').strip()
            or (attrs.get('id') or '').strip()
        )
        if ref_id and ('file_preview', ref_id) not in seen:
            seen.add(('file_preview', ref_id))
            refs.append(HydrationRef(
                node_id=ref_id,
                kind='file_preview',
                ref_id=ref_id,
                props=dict(attrs),
            ))
    elif tag_name == 'Chart':
        source_id = (attrs.get('source') or '').strip()
        if source_id and ('tool_data', source_id) not in seen:
            seen.add(('tool_data', source_id))
            refs.append(HydrationRef(
                node_id=source_id,
                kind='tool_data',
                ref_id=source_id,
                props=dict(attrs),
            ))


def _build_summary(
    components_used: list[str],
    hydration_refs: list[HydrationRef],
    titles: list[str],
) -> str:
    parts: list[str] = []
    if titles:
        parts.append(f'title={titles[0]!r}')
    if components_used:
        parts.append('components=' + ','.join(components_used[:8]))
    if hydration_refs:
        parts.append(f'hydrations={len(hydration_refs)}')
    return '; '.join(parts) if parts else 'empty ui block'


def validate_ui_source(source: str, *, strict: bool = True) -> ValidationResult:
    """Validate a ``cognitrix-ui`` JSX/JS source block.

    Parameters
    ----------
    source:
        Raw or auto-closed JSX/JS source inside a ``cognitrix-ui`` fence.
    strict:
        When ``True`` (finalized block validation), require balanced JSX tags
        and at least one JSX element. When ``False`` (incremental scanning),
        allow unclosed tags while still enforcing all security and cap rules.
    """
    if not isinstance(source, str):
        return ValidationResult(ok=False, errors=['UI source must be a string'])

    raw_bytes = len(source.encode('utf-8'))
    if raw_bytes > MAX_SOURCE_BYTES:
        return ValidationResult(
            ok=False,
            errors=[f'UI source exceeds maximum size ({raw_bytes} > {MAX_SOURCE_BYTES} bytes)'],
            cap_violation=True,
        )

    errors: list[str] = []
    security_flag = [False]
    cap_flag = [False]
    hydration_refs: list[HydrationRef] = []
    seen_refs: set[tuple[str, str]] = set()
    components_seen: list[str] = []
    titles_seen: list[str] = []

    # Layer 1: raw-source security checks for DOM injection props and dangerous URIs.
    # Dangerous HTML tags (<script>, <iframe>, <style>, <link>, <object>, <embed>)
    # are enforced in Layer 2's JSX/JS lexical scanner so string/template literal props
    # on <Embed html="...">, <Code>, and <Diff> remain allowed while raw JSX tags fail.
    for match in _DANGEROUS_DOM_PROP_RE.finditer(source):
        if not strict and _reaches_eof_or_incomplete_unicode_escape(source, match.end()):
            continue
        _add_unique(errors, f'Forbidden DOM property: {match.group(1)}')
        security_flag[0] = True
    bad_uri = _check_dangerous_uri(source)
    if bad_uri is not None:
        _add_unique(errors, f'Forbidden URI scheme: {bad_uri}')
        security_flag[0] = True

    # Layer 2: full JS + JSX lexical & structural scan.
    n = len(source)
    i = 0
    tag_count = 0
    max_depth = 0
    tag_stack: list[str] = []
    # Context stack entries:
    # - ('js', brace_depth, bracket_stack)
    # - ('jsx_children', tag_name)
    # - ('jsx_expr', brace_depth)
    # - ('tpl_expr', brace_depth)
    mode_stack: list[tuple[str, int]] = [('js', 0)]
    prev_kind = 'start'
    prev_val = ''
    bracket_starts: list[int] = []
    paren_is_control: list[bool] = []
    brace_is_block: list[bool] = []

    def _scan_js_identifier(pos: int) -> tuple[int, str]:
        end = pos
        while end < n:
            ch = source[end]
            if ch == '\\' and end + 1 < n and source[end + 1] == 'u':
                if end + 2 < n and source[end + 2] == '{':
                    close = source.find('}', end + 3)
                    if close != -1:
                        end = close + 1
                        continue
                elif end + 6 <= n:
                    end += 6
                    continue
                break
            if end == pos:
                if _is_ident_start(ch) and ch != '\\':
                    end += 1
                    continue
                break
            if _is_ident_part(ch) and ch != '\\':
                end += 1
                continue
            break
        return end, _decode_js_identifier(source[pos:end])

    def _check_ident(name: str, *, after_dot: bool = False) -> None:
        if name in FORBIDDEN_IDENTIFIERS or name in FORBIDDEN_DOM_PROPS:
            _add_unique(errors, f'Forbidden identifier: {name}')
            security_flag[0] = True
            return
        if not after_dot and name == 'import':
            # Check for dynamic import(...)
            rest = source[i:]
            if _DYNAMIC_IMPORT_RE.match(rest):
                _add_unique(errors, 'Forbidden dynamic import()')
                security_flag[0] = True

    def _scan_jsx_tag(start: int) -> int:
        nonlocal tag_count, max_depth, prev_kind, prev_val
        pos = start + 1
        while pos < n and source[pos].isspace():
            pos += 1
        if pos >= n:
            if strict:
                _add_unique(errors, 'Unclosed JSX tag')
            return n

        # Closing tag </Tag> or </>
        if source[pos] == '/':
            pos += 1
            while pos < n and source[pos].isspace():
                pos += 1
            if pos < n and source[pos] == '>':
                # Fragment close </>
                if tag_stack and tag_stack[-1] == 'Fragment':
                    tag_stack.pop()
                    if mode_stack and mode_stack[-1][0] == 'jsx_children':
                        mode_stack.pop()
                elif strict:
                    _add_unique(errors, 'Unexpected closing Fragment tag </>')
                prev_kind, prev_val = 'close_jsx', '</>'
                return pos + 1
            name_start = pos
            while pos < n and (source[pos].isalnum() or source[pos] in ('_', '-', '.', ':')):
                pos += 1
            close_name = source[name_start:pos]
            if not strict and pos >= n and close_name and any(c.startswith(close_name) for c in ALLOWED_COMPONENTS):
                prev_kind, prev_val = 'close_jsx', close_name
                return pos
            while pos < n and source[pos].isspace():
                pos += 1
            if pos < n and source[pos] == '>':
                pos += 1
            elif strict:
                _add_unique(errors, f'Malformed closing tag </{close_name}>')
            if close_name and close_name not in ALLOWED_COMPONENTS:
                lower_close = close_name.lower()
                if lower_close in _DANGEROUS_HTML_TAGS or (
                    lower_close == 'embed' and close_name != 'Embed'
                ):
                    _add_unique(errors, f'Forbidden HTML tag: </{close_name}>')
                elif close_name[0].islower():
                    _add_unique(errors, f'Forbidden raw HTML tag: </{close_name}>')
                else:
                    _add_unique(errors, f'Disallowed component: </{close_name}>')
                security_flag[0] = True
            if tag_stack and tag_stack[-1] == close_name:
                tag_stack.pop()
                if mode_stack and mode_stack[-1][0] == 'jsx_children':
                    mode_stack.pop()
            elif strict:
                expected = tag_stack[-1] if tag_stack else 'none'
                _add_unique(errors, f'Mismatched closing tag </{close_name}> (expected </{expected}>)')
            prev_kind, prev_val = 'close_jsx', close_name
            return pos

        # Fragment open <>
        if source[pos] == '>':
            tag_count += 1
            if tag_count > MAX_TAGS:
                _add_unique(errors, f'Tag count exceeds maximum ({MAX_TAGS})')
                cap_flag[0] = True
            tag_stack.append('Fragment')
            if len(tag_stack) > max_depth:
                max_depth = len(tag_stack)
            if len(tag_stack) > MAX_DEPTH:
                _add_unique(errors, f'JSX nesting depth exceeds maximum ({MAX_DEPTH})')
                cap_flag[0] = True
            if 'Fragment' not in components_seen:
                components_seen.append('Fragment')
            mode_stack.append(('jsx_children', 0))
            prev_kind, prev_val = 'jsx_child', '<>'
            return pos + 1

        # Opening tag <TagName ...> or <TagName ... />
        name_start = pos
        while pos < n and (source[pos].isalnum() or source[pos] in ('_', '-', '.', ':')):
            pos += 1
        tag_name = source[name_start:pos]
        if not tag_name:
            if strict:
                _add_unique(errors, 'Empty JSX tag name')
            return pos
        # When streaming incrementally (strict=False), a tag name still being typed at EOF
        # (e.g. "<S" or "<Met") is not a disallowed component if it prefixes an allowed one.
        if not strict and pos >= n and any(c.startswith(tag_name) for c in ALLOWED_COMPONENTS):
            return pos

        tag_count += 1
        if tag_count > MAX_TAGS:
            _add_unique(errors, f'Tag count exceeds maximum ({MAX_TAGS})')
            cap_flag[0] = True

        if tag_name not in ALLOWED_COMPONENTS:
            lower_tag = tag_name.lower()
            if lower_tag in _DANGEROUS_HTML_TAGS or (
                lower_tag == 'embed' and tag_name != 'Embed'
            ):
                _add_unique(errors, f'Forbidden HTML tag: <{tag_name}>')
            elif tag_name[0].islower():
                _add_unique(errors, f'Forbidden raw HTML tag: <{tag_name}>')
            else:
                _add_unique(errors, f'Disallowed component: <{tag_name}>')
            security_flag[0] = True
        else:
            if tag_name not in components_seen:
                components_seen.append(tag_name)

        # Scan attributes until '>' or '/>'
        attrs: dict[str, str] = {}
        self_closing = False
        tag_closed = False
        while pos < n:
            while pos < n and source[pos].isspace():
                pos += 1
            if pos >= n:
                break
            if source[pos] == '>':
                tag_closed = True
                pos += 1
                break
            if source[pos] == '/' and pos + 1 < n and source[pos + 1] == '>':
                self_closing = True
                tag_closed = True
                pos += 2
                break
            # Spread attribute {...expr}
            if source[pos] == '{':
                expr_end = _scan_brace_expression(pos)
                pos = expr_end
                continue
            # Attribute name
            attr_start = pos
            while pos < n and (source[pos].isalnum() or source[pos] in ('_', '-', ':', '$')):
                pos += 1
            attr_name = source[attr_start:pos]
            if not attr_name:
                pos += 1
                continue
            if strict or pos < n:
                if attr_name in FORBIDDEN_STYLE_PROPS:
                    _add_unique(errors, f'Forbidden styling prop: {attr_name}')
                    security_flag[0] = True
                elif attr_name in FORBIDDEN_DOM_PROPS:
                    _add_unique(errors, f'Forbidden DOM prop: {attr_name}')
                    security_flag[0] = True

            while pos < n and source[pos].isspace():
                pos += 1
            if pos < n and source[pos] == '=':
                pos += 1
                while pos < n and source[pos].isspace():
                    pos += 1
                if pos >= n:
                    break
                val_ch = source[pos]
                if val_ch in ('"', "'"):
                    end, raw_inner, _closed = _scan_string(source, pos, val_ch)
                    decoded = _decode_js_string(raw_inner)
                    if _EVENT_HANDLER_ATTR_RE.match(attr_name):
                        _add_unique(errors, f'Forbidden string event handler: {attr_name}="..."')
                        security_flag[0] = True
                    bad_attr_uri = _check_dangerous_uri(decoded)
                    if bad_attr_uri is not None:
                        _add_unique(errors, f'Forbidden URI scheme in {attr_name}: {bad_attr_uri}')
                        security_flag[0] = True
                    if attr_name.lower() in _URL_PROP_NAMES:
                        stripped = decoded.strip()
                        if stripped.startswith('//'):
                            _add_unique(errors, f'Forbidden protocol-relative URL in {attr_name}')
                            security_flag[0] = True
                    attrs[attr_name] = decoded
                    if attr_name == 'title' and decoded.strip() and len(titles_seen) < 4:
                        titles_seen.append(decoded.strip())
                    pos = end
                elif val_ch == '{':
                    expr_start = pos
                    expr_end = _scan_brace_expression(pos)
                    inner_expr = source[expr_start + 1:max(expr_start + 1, expr_end - 1)].strip()
                    # Reject string/template literal directly assigned to on*={ "..." }
                    if _EVENT_HANDLER_ATTR_RE.match(attr_name) and inner_expr and inner_expr[0] in ('"', "'", '`'):
                        _add_unique(errors, f'Forbidden string event handler: {attr_name}={{...}}')
                        security_flag[0] = True
                    # Extract static string literals for hydration refs if wrapped in {"..."}
                    if len(inner_expr) >= 2 and inner_expr[0] in ('"', "'") and inner_expr[-1] == inner_expr[0]:
                        decoded_expr = _decode_js_string(inner_expr[1:-1])
                        attrs[attr_name] = decoded_expr
                        if attr_name == 'title' and decoded_expr.strip() and len(titles_seen) < 4:
                            titles_seen.append(decoded_expr.strip())
                    pos = expr_end
                else:
                    # Unquoted attribute value (invalid JSX, check for on*= injection)
                    u_start = pos
                    while pos < n and not source[pos].isspace() and source[pos] not in ('>', '/'):
                        pos += 1
                    u_val = source[u_start:pos]
                    if _EVENT_HANDLER_ATTR_RE.match(attr_name):
                        _add_unique(errors, f'Forbidden string event handler: {attr_name}=...')
                        security_flag[0] = True
                    attrs[attr_name] = u_val
            else:
                attrs[attr_name] = 'true'

        if not tag_closed:
            if strict:
                _add_unique(errors, f'Unclosed opening tag <{tag_name}>')
            return pos

        # Complete tag closed: extract hydration ref immediately if applicable.
        if tag_name in ALLOWED_COMPONENTS:
            _record_hydration_ref(tag_name, attrs, hydration_refs, seen_refs)

        if self_closing:
            depth_now = len(tag_stack) + 1
            if depth_now > max_depth:
                max_depth = depth_now
            if depth_now > MAX_DEPTH:
                _add_unique(errors, f'JSX nesting depth exceeds maximum ({MAX_DEPTH})')
                cap_flag[0] = True
            prev_kind, prev_val = 'close_jsx', tag_name
        else:
            tag_stack.append(tag_name)
            if len(tag_stack) > max_depth:
                max_depth = len(tag_stack)
            if len(tag_stack) > MAX_DEPTH:
                _add_unique(errors, f'JSX nesting depth exceeds maximum ({MAX_DEPTH})')
                cap_flag[0] = True
            mode_stack.append(('jsx_children', 0))
            prev_kind, prev_val = 'jsx_child', tag_name
        return pos

    def _scan_brace_expression(open_brace_pos: int) -> int:
        """Scan a ``{...}`` JS expression (used for JSX attributes) recursively."""
        nonlocal i, prev_kind, prev_val
        saved_i = i
        saved_prev = (prev_kind, prev_val)
        saved_paren_len = len(paren_is_control)
        saved_brace_len = len(brace_is_block)
        i = open_brace_pos + 1
        mode_stack.append(('attr_expr', 0))
        prev_kind, prev_val = 'open_brace', '{'
        target_depth = len(mode_stack)
        while i < n and len(mode_stack) >= target_depth:
            _step()
        end_pos = i
        del paren_is_control[saved_paren_len:]
        del brace_is_block[saved_brace_len:]
        i = saved_i
        prev_kind, prev_val = saved_prev
        return end_pos

    def _step() -> None:
        nonlocal i, prev_kind, prev_val
        mode, depth = mode_stack[-1]

        if mode == 'jsx_children':
            ch = source[i]
            if ch == '<':
                i = _scan_jsx_tag(i)
                return
            if ch == '{':
                mode_stack.append(('jsx_expr', 0))
                prev_kind, prev_val = 'open_brace', '{'
                i += 1
                return
            i += 1
            return

        # JS code mode ('js', 'jsx_expr', 'attr_expr', 'tpl_expr')
        ch = source[i]
        if ch.isspace():
            i += 1
            return

        # Comments
        if ch == '/' and i + 1 < n and source[i + 1] == '/':
            nl = source.find('\n', i + 2)
            i = n if nl == -1 else nl + 1
            return
        if ch == '/' and i + 1 < n and source[i + 1] == '*':
            end = source.find('*/', i + 2)
            i = n if end == -1 else end + 2
            return

        # Regex literals
        if ch == '/' and _prev_allows_regex(prev_kind, prev_val):
            end, closed, _in_class = _scan_regex_literal(source, i)
            if closed:
                i = end
                prev_kind, prev_val = 'literal', ''
                return
            if end < n:
                if strict:
                    _add_unique(errors, 'Unclosed regex literal')
                i = end
                prev_kind, prev_val = 'punct', '/'
                return
            if strict:
                _add_unique(errors, 'Unclosed regex literal')
            i = n
            prev_kind, prev_val = 'literal', ''
            return

        # Strings
        if ch in ('"', "'"):
            end, raw_inner, _closed = _scan_string(source, i, ch)
            decoded = _decode_js_string(raw_inner)
            bad_s_uri = _check_dangerous_uri(decoded)
            if bad_s_uri is not None:
                _add_unique(errors, f'Forbidden URI scheme: {bad_s_uri}')
                security_flag[0] = True
            # Reject object literal property key "__proto__": ...
            if decoded == '__proto__':
                look = end
                while look < n and source[look].isspace():
                    look += 1
                if look < n and source[look] == ':':
                    _add_unique(errors, 'Forbidden prototype pollution key: __proto__')
                    security_flag[0] = True
            i = end
            prev_kind, prev_val = 'literal', decoded
            return

        # Template literal
        if ch == '`':
            i += 1
            while i < n:
                tch = source[i]
                if tch == '\\':
                    i += 2
                    continue
                if tch == '`':
                    i += 1
                    prev_kind, prev_val = 'literal', ''
                    return
                if tch == '$' and i + 1 < n and source[i + 1] == '{':
                    i += 2
                    mode_stack.append(('tpl_expr', 0))
                    prev_kind, prev_val = 'open_brace', '{'
                    target_len = len(mode_stack)
                    while i < n and len(mode_stack) >= target_len:
                        _step()
                    continue
                i += 1
            prev_kind, prev_val = 'literal', ''
            return

        # Braces
        if ch == '{':
            mode_stack[-1] = (mode, depth + 1)
            brace_is_block.append(
                prev_kind in ('start', 'control_close_paren', 'block_close_brace')
                or (prev_kind == 'punct' and prev_val == ';')
                or (prev_kind == 'ident' and prev_val in _BLOCK_PRECEDING_KEYWORDS)
            )
            prev_kind, prev_val = 'open_brace', '{'
            i += 1
            return
        if ch == '}':
            if depth > 0:
                mode_stack[-1] = (mode, depth - 1)
                is_block = brace_is_block.pop() if brace_is_block else False
                prev_kind = 'block_close_brace' if is_block else 'close_brace'
                prev_val = '}'
                i += 1
                return
            if mode in ('jsx_expr', 'attr_expr', 'tpl_expr'):
                mode_stack.pop()
                prev_kind, prev_val = 'close_brace', '}'
                i += 1
                return
            prev_kind, prev_val = 'close_brace', '}'
            i += 1
            return

        # Brackets (track computed property subscripts like obj["__proto__"])
        if ch == '[':
            bracket_starts.append(i)
            prev_kind, prev_val = 'open_bracket', '['
            i += 1
            return
        if ch == ']':
            if bracket_starts:
                b_start = bracket_starts.pop()
                _check_bracket_subscript_strings(source[b_start + 1:i], errors, security_flag)
            prev_kind, prev_val = 'close_bracket', ']'
            i += 1
            return

        if ch == '(':
            paren_is_control.append(prev_kind == 'ident' and prev_val in _CONTROL_PAREN_KEYWORDS)
            prev_kind, prev_val = 'open_paren', '('
            i += 1
            return
        if ch == ')':
            is_ctrl = paren_is_control.pop() if paren_is_control else False
            prev_kind = 'control_close_paren' if is_ctrl else 'close_paren'
            prev_val = ')'
            i += 1
            return

        # Potential JSX tag start
        if ch == '<':
            if _prev_allows_jsx(prev_kind, prev_val):
                look = i + 1
                while look < n and source[look].isspace():
                    look += 1
                nxt = source[look] if look < n else ''
                if nxt == '>' or nxt == '/' or nxt.isalpha():
                    i = _scan_jsx_tag(i)
                    return
            prev_kind, prev_val = 'punct', '<'
            i += 1
            return

        # Arrow =>
        if ch == '=' and i + 1 < n and source[i + 1] == '>':
            prev_kind, prev_val = 'punct', '=>'
            i += 2
            return

        # Member access dot
        if ch == '.':
            prev_kind, prev_val = 'dot', '.'
            i += 1
            return

        # Identifiers (including \uXXXX escaped identifiers)
        if _is_ident_start(ch):
            end, ident = _scan_js_identifier(i)
            if end > i:
                after_dot = prev_kind == 'dot'
                if strict or not _reaches_eof_or_incomplete_unicode_escape(source, end):
                    _check_ident(ident, after_dot=after_dot)
                i = end
                prev_kind, prev_val = ('prop_ident' if after_dot else 'ident'), ident
                return

        # Numbers
        if ch.isdigit():
            while i < n and (source[i].isalnum() or source[i] in ('.', '_')):
                i += 1
            prev_kind, prev_val = 'number', ''
            return

        # Two-char operators
        if i + 1 < n and source[i:i + 2] in ('&&', '||', '??', '==', '!=', '<=', '>=', '++', '--'):
            op = source[i:i + 2]
            prev_kind = 'postfix' if op in ('++', '--') else 'punct'
            prev_val = op
            i += 2
            return

        prev_kind, prev_val = 'punct', ch
        i += 1

    while i < n:
        _step()

    if strict:
        if tag_stack:
            _add_unique(errors, f'Unclosed JSX tag(s): {", ".join(tag_stack)}')
        if tag_count == 0 and not errors:
            _add_unique(errors, 'UI block contains no valid JSX primitives')

    summary = _build_summary(components_seen, hydration_refs, titles_seen)
    return ValidationResult(
        ok=len(errors) == 0,
        errors=errors,
        hydration_refs=hydration_refs,
        summary=summary,
        security_violation=security_flag[0],
        cap_violation=cap_flag[0],
        tag_count=tag_count,
        max_depth=max_depth,
        components_used=components_seen,
    )


def extract_hydration_refs(source: str) -> list[HydrationRef]:
    """Extract all complete hydration refs currently present in ``source``."""
    return validate_ui_source(source, strict=False).hydration_refs
