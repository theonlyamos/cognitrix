"""Incremental streaming parser, JSX auto-closer, and Markdown fallback generator.

Scans streamed assistant text chunks for fenced ```` ```cognitrix-ui id="..." ````
blocks without colliding with ordinary fenced code blocks or ``<think>``
reasoning blocks, throttles ``ui_block_patch`` emissions to ``<= 15 Hz``,
triggers read-only hydration callbacks immediately on tag close, and produces
clean Markdown fallbacks (never raw broken JSX).
"""
from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from cognitrix.ui_stream.validator import (
    _BLOCK_PRECEDING_KEYWORDS,
    _CONTROL_PAREN_KEYWORDS,
    HydrationRef,
    ValidationResult,
    _prev_allows_jsx,
    _prev_allows_regex,
    _scan_regex_literal,
    extract_hydration_refs,
    validate_ui_source,
)

DEFAULT_MAX_PATCH_HZ = 15.0
DEFAULT_MIN_PATCH_INTERVAL_S = 1.0 / DEFAULT_MAX_PATCH_HZ  # ~66.7ms

_FENCE_OPEN_RE = re.compile(r'^[ ]{0,3}(`{3,}|~{3,})(.*)$')
_INFO_ATTR_RE = re.compile(
    r'([A-Za-z_][A-Za-z0-9_-]*)\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s"\']+))'
)
_THINK_TAG_RE = re.compile(r'</?think>', re.IGNORECASE)
_SAFE_BLOCK_ID_RE = re.compile(r'[^A-Za-z0-9_.:-]+')

# Regexes for clean Markdown fallback extraction from valid/partial JSX.
_FALLBACK_TAG_NAMES = frozenset({
    'Metric',
    'Callout',
    'Progress',
    'Chart',
    'Table',
    'Diff',
    'Code',
    'Slider',
    'Toggle',
    'Select',
    'Input',
    'ActionBar',
    'Embed',
    'ArtifactImage',
    'FilePreview',
})
_FALLBACK_ATTR_RE = re.compile(
    r'([A-Za-z_][A-Za-z0-9_-]*)\s*=\s*(?:"((?:\\.|[^"\\])*)"|\'((?:\\.|[^\'\\])*)\'|\{\s*([^}]*?)\s*\})'
)
_FALLBACK_CALLOUT_BODY_RE = re.compile(
    r'<Callout\b((?:"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|[^>"\'])*)>(.*?)</Callout>',
    re.DOTALL,
)
_FALLBACK_CODE_BODY_RE = re.compile(
    r'<Code\b((?:"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|[^>"\'])*)>(.*?)</Code>',
    re.DOTALL,
)


def _iter_fallback_tags(source: str):
    """Yield ``(start_idx, tag_name, raw_attrs)`` respecting quoted strings and ``{...}``."""
    n = len(source)
    i = 0
    while i < n:
        lt = source.find('<', i)
        if lt == -1:
            return
        pos = lt + 1
        if pos >= n or not source[pos].isupper():
            i = pos
            continue
        name_start = pos
        while pos < n and (source[pos].isalnum() or source[pos] in ('_', '-')):
            pos += 1
        tag_name = source[name_start:pos]
        if tag_name not in _FALLBACK_TAG_NAMES:
            i = pos
            continue
        if pos < n and not (source[pos].isspace() or source[pos] in ('>', '/')):
            i = pos
            continue
        attrs_start = pos
        while pos < n:
            ch = source[pos]
            if ch == '>':
                raw_attrs = source[attrs_start:pos]
                if raw_attrs.endswith('/'):
                    raw_attrs = raw_attrs[:-1]
                yield lt, tag_name, raw_attrs
                i = pos + 1
                break
            if ch in ('"', "'"):
                q = ch
                pos += 1
                while pos < n:
                    if source[pos] == '\\':
                        pos += 2
                        continue
                    if source[pos] == q:
                        pos += 1
                        break
                    pos += 1
                continue
            if ch == '{':
                depth = 1
                pos += 1
                while pos < n and depth > 0:
                    if source[pos] in ('"', "'", '`'):
                        q = source[pos]
                        pos += 1
                        while pos < n:
                            if source[pos] == '\\':
                                pos += 2
                                continue
                            if source[pos] == q:
                                pos += 1
                                break
                            pos += 1
                        continue
                    if source[pos] == '{':
                        depth += 1
                    elif source[pos] == '}':
                        depth -= 1
                    pos += 1
                continue
            pos += 1
        else:
            return


def _sanitize_block_id(raw: str | None, fallback_index: int) -> str:
    cleaned = _SAFE_BLOCK_ID_RE.sub('-', str(raw or '').strip()).strip('-')[:64]
    return cleaned or f'ui-block-{fallback_index}'


def _parse_fence_info(info: str) -> tuple[bool, str | None, str | None]:
    """Return ``(is_ui_block, block_id, title)`` for a backtick fence info string."""
    stripped = info.strip()
    if not stripped:
        return False, None, None
    first, _, rest = stripped.partition(' ')
    if first.lower() != 'cognitrix-ui':
        return False, None, None
    attrs: dict[str, str] = {}
    for m in _INFO_ATTR_RE.finditer(rest):
        key = m.group(1).lower()
        val = m.group(2) if m.group(2) is not None else (
            m.group(3) if m.group(3) is not None else (m.group(4) or '')
        )
        attrs[key] = val
    block_id = attrs.get('id')
    title = attrs.get('title')
    return True, block_id, title


def _is_closing_fence(line: str, marker_char: str, marker_len: int) -> bool:
    stripped = line.lstrip(' ')
    if len(line) - len(stripped) > 3:
        return False
    count = 0
    while count < len(stripped) and stripped[count] == marker_char:
        count += 1
    if count < marker_len:
        return False
    return stripped[count:].strip() == ''


def _might_be_closing_fence_prefix(partial_line: str, marker_char: str) -> bool:
    """True if an unfinished line could still turn into a closing fence."""
    stripped = partial_line.lstrip(' ')
    if len(partial_line) - len(stripped) > 3:
        return False
    if not stripped:
        return False
    return all(ch == marker_char for ch in stripped)


def _strip_dangling_escape(text: str) -> str:
    """Drop an incomplete trailing backslash / \\uXX / \\xX escape in an open string."""
    # Count consecutive trailing backslashes.
    bs = 0
    idx = len(text) - 1
    while idx >= 0 and text[idx] == '\\':
        bs += 1
        idx -= 1
    if bs % 2 == 1:
        return text[:-1]
    # Truncated \uXXXX or \xXX at end of string
    m_u = re.search(r'(?<!\\)((?:\\\\)*)\\u(?:[0-9a-fA-F]{0,3}|\{[0-9a-fA-F]*)$', text)
    if m_u:
        return text[:m_u.start(1) + len(m_u.group(1))]
    m_x = re.search(r'(?<!\\)((?:\\\\)*)\\x[0-9a-fA-F]{0,1}$', text)
    if m_x:
        return text[:m_x.start(1) + len(m_x.group(1))]
    return text


def _strip_trailing_incomplete_expr_tokens(text: str) -> str:
    """Strip dangling operators/separators at the tail of an interrupted JS expression."""
    out = text.rstrip()
    # Strip trailing incomplete operators like '+', '-', '*', '/', '=', '=>', '&&', '||', '??', ',', '.', '?', ':', '!'
    while out:
        changed = False
        for op in ('===', '!==', '&&', '||', '??', '=>', '==', '!=', '<=', '>='):
            if out.endswith(op):
                out = out[:-len(op)].rstrip()
                changed = True
                break
        if changed:
            continue
        if out[-1] in ('+', '-', '*', '/', '%', '=', ',', '.', '?', ':', '!', '&', '|', '^', '~'):
            out = out[:-1].rstrip()
            continue
        break
    return out


def auto_close_jsx(source: str) -> str:
    """Best-effort incremental auto-closer for partially streamed JSX/JS source.

    Closes unclosed strings, template literals, block comments, braces/parens/
    brackets, and JSX tags while stripping trailing incomplete leaf tag
    fragments or dangling expression tokens. Always terminates in linear time
    and never raises on arbitrary truncation.
    """
    if not isinstance(source, str) or not source:
        return ''

    n = len(source)
    i = 0
    # Track lexical state for safe truncation/closing.
    in_line_comment = False
    in_block_comment = False
    in_regex = False
    in_regex_class = False
    regex_start: int | None = None
    string_quote: str | None = None
    # Single nesting-order stack for both open JS delimiters and open JSX tags:
    # ('delim', kind, pos) or ('jsx', tag_name, pos)
    open_stack: list[tuple[str, str, int]] = []
    # Context stack matching validator's JS vs JSX children distinction.
    mode_stack: list[tuple[str, int]] = [('js', 0)]
    prev_kind = 'start'
    prev_val = ''
    paren_is_control: list[bool] = []
    brace_is_block: list[bool] = []
    incomplete_tag_start: int | None = None

    def _scan_ident(pos: int) -> tuple[int, str]:
        end = pos
        while end < n and (source[end].isalnum() or source[end] in ('_', '$')):
            end += 1
        return end, source[pos:end]

    def _scan_tag(start: int) -> int:
        nonlocal incomplete_tag_start, prev_kind, prev_val
        pos = start + 1
        while pos < n and source[pos].isspace():
            pos += 1
        if pos >= n:
            incomplete_tag_start = start
            return n

        # Closing tag </Tag> or </>
        if source[pos] == '/':
            pos += 1
            while pos < n and source[pos].isspace():
                pos += 1
            if pos >= n:
                incomplete_tag_start = start
                return n
            if source[pos] == '>':
                if open_stack and open_stack[-1][0] == 'jsx' and open_stack[-1][1] == 'Fragment':
                    open_stack.pop()
                    if mode_stack and mode_stack[-1][0] == 'jsx_children':
                        mode_stack.pop()
                prev_kind, prev_val = 'close_jsx', '</>'
                return pos + 1
            name_start = pos
            while pos < n and (source[pos].isalnum() or source[pos] in ('_', '-', '.', ':')):
                pos += 1
            close_name = source[name_start:pos]
            while pos < n and source[pos].isspace():
                pos += 1
            if pos >= n or source[pos] != '>':
                incomplete_tag_start = start
                return n
            if open_stack and open_stack[-1][0] == 'jsx' and open_stack[-1][1] == close_name:
                open_stack.pop()
                if mode_stack and mode_stack[-1][0] == 'jsx_children':
                    mode_stack.pop()
            prev_kind, prev_val = 'close_jsx', close_name
            return pos + 1

        # Fragment open <>
        if source[pos] == '>':
            open_stack.append(('jsx', 'Fragment', start))
            mode_stack.append(('jsx_children', 0))
            prev_kind, prev_val = 'jsx_child', '<>'
            return pos + 1

        # Opening tag <TagName ...>
        name_start = pos
        while pos < n and (source[pos].isalnum() or source[pos] in ('_', '-', '.', ':')):
            pos += 1
        tag_name = source[name_start:pos]
        if not tag_name:
            incomplete_tag_start = start
            return n

        # Scan attributes until '>' or '/>'
        while pos < n:
            ch = source[pos]
            if ch == '>':
                open_stack.append(('jsx', tag_name, start))
                mode_stack.append(('jsx_children', 0))
                prev_kind, prev_val = 'jsx_child', tag_name
                return pos + 1
            if ch == '/' and pos + 1 < n and source[pos + 1] == '>':
                prev_kind, prev_val = 'close_jsx', tag_name
                return pos + 2
            if ch in ('"', "'"):
                q = ch
                pos += 1
                while pos < n:
                    if source[pos] == '\\':
                        pos += 2
                        continue
                    if source[pos] == q:
                        pos += 1
                        break
                    pos += 1
                else:
                    incomplete_tag_start = start
                    return n
                continue
            if ch == '{':
                # Skip balanced attribute expression; if truncated mid-attribute, treat whole tag as incomplete.
                depth = 1
                pos += 1
                a_prev_kind, a_prev_val = 'open_brace', '{'
                a_paren_ctrl: list[bool] = []
                a_brace_block: list[bool] = []
                while pos < n and depth > 0:
                    ach = source[pos]
                    if ach.isspace():
                        pos += 1
                        continue
                    if ach in ('"', "'", '`'):
                        aq = ach
                        pos += 1
                        while pos < n:
                            if source[pos] == '\\':
                                pos += 2
                                continue
                            if source[pos] == aq:
                                pos += 1
                                break
                            pos += 1
                        a_prev_kind, a_prev_val = 'literal', ''
                        continue
                    if ach == '/' and pos + 1 < n and source[pos + 1] == '/':
                        nl = source.find('\n', pos + 2)
                        pos = n if nl == -1 else nl + 1
                        continue
                    if ach == '/' and pos + 1 < n and source[pos + 1] == '*':
                        end_c = source.find('*/', pos + 2)
                        pos = n if end_c == -1 else end_c + 2
                        continue
                    if ach == '/' and _prev_allows_regex(a_prev_kind, a_prev_val):
                        r_end, r_closed, _r_cls = _scan_regex_literal(source, pos)
                        if r_closed:
                            pos = r_end
                            a_prev_kind, a_prev_val = 'literal', ''
                        elif r_end < n:
                            pos = r_end
                            a_prev_kind, a_prev_val = 'punct', '/'
                        else:
                            pos = n
                        continue
                    if ach == '{':
                        depth += 1
                        a_brace_block.append(
                            a_prev_kind in ('start', 'control_close_paren', 'block_close_brace')
                            or (a_prev_kind == 'punct' and a_prev_val == ';')
                            or (a_prev_kind == 'ident' and a_prev_val in _BLOCK_PRECEDING_KEYWORDS)
                        )
                        a_prev_kind, a_prev_val = 'open_brace', '{'
                        pos += 1
                        continue
                    if ach == '}':
                        depth -= 1
                        if depth > 0:
                            is_blk = a_brace_block.pop() if a_brace_block else False
                            a_prev_kind = 'block_close_brace' if is_blk else 'close_brace'
                        else:
                            a_prev_kind = 'close_brace'
                        a_prev_val = '}'
                        pos += 1
                        continue
                    if ach == '(':
                        a_paren_ctrl.append(
                            a_prev_kind == 'ident' and a_prev_val in _CONTROL_PAREN_KEYWORDS
                        )
                        a_prev_kind, a_prev_val = 'open_paren', '('
                        pos += 1
                        continue
                    if ach == ')':
                        is_ctrl = a_paren_ctrl.pop() if a_paren_ctrl else False
                        a_prev_kind = 'control_close_paren' if is_ctrl else 'close_paren'
                        a_prev_val = ')'
                        pos += 1
                        continue
                    if ach == '[':
                        a_prev_kind, a_prev_val = 'open_bracket', '['
                        pos += 1
                        continue
                    if ach == ']':
                        a_prev_kind, a_prev_val = 'close_bracket', ']'
                        pos += 1
                        continue
                    if ach == '=' and pos + 1 < n and source[pos + 1] == '>':
                        a_prev_kind, a_prev_val = 'punct', '=>'
                        pos += 2
                        continue
                    if ach == '.':
                        a_prev_kind, a_prev_val = 'dot', '.'
                        pos += 1
                        continue
                    if ach.isalpha() or ach in ('_', '$'):
                        after_dot = a_prev_kind == 'dot'
                        a_end, a_ident = _scan_ident(pos)
                        pos = a_end
                        a_prev_kind, a_prev_val = ('prop_ident' if after_dot else 'ident'), a_ident
                        continue
                    if ach.isdigit():
                        while pos < n and (source[pos].isalnum() or source[pos] in ('.', '_')):
                            pos += 1
                        a_prev_kind, a_prev_val = 'number', ''
                        continue
                    if pos + 1 < n and source[pos:pos + 2] in ('&&', '||', '??', '==', '!=', '<=', '>=', '++', '--'):
                        a_op = source[pos:pos + 2]
                        a_prev_kind = 'postfix' if a_op in ('++', '--') else 'punct'
                        a_prev_val = a_op
                        pos += 2
                        continue
                    a_prev_kind, a_prev_val = 'punct', ach
                    pos += 1
                if depth > 0:
                    incomplete_tag_start = start
                    return n
                continue
            pos += 1

        incomplete_tag_start = start
        return n

    while i < n:
        mode, depth = mode_stack[-1]

        if mode == 'jsx_children':
            ch = source[i]
            if ch == '<':
                i = _scan_tag(i)
                continue
            if ch == '{':
                mode_stack.append(('jsx_expr', 0))
                open_stack.append(('delim', 'jsx_expr', i))
                prev_kind, prev_val = 'open_brace', '{'
                i += 1
                continue
            i += 1
            continue

        # JS mode
        ch = source[i]
        if ch.isspace():
            i += 1
            continue
        if ch == '/' and i + 1 < n and source[i + 1] == '/':
            nl = source.find('\n', i + 2)
            if nl == -1:
                in_line_comment = True
                i = n
            else:
                i = nl + 1
            continue
        if ch == '/' and i + 1 < n and source[i + 1] == '*':
            end = source.find('*/', i + 2)
            if end == -1:
                in_block_comment = True
                i = n
            else:
                i = end + 2
            continue
        if ch == '/' and _prev_allows_regex(prev_kind, prev_val):
            end, closed, in_class = _scan_regex_literal(source, i)
            if closed:
                i = end
                prev_kind, prev_val = 'literal', ''
                continue
            if end < n:
                i = end
                prev_kind, prev_val = 'punct', '/'
                continue
            in_regex = True
            in_regex_class = in_class
            regex_start = i
            i = n
            continue
        if ch in ('"', "'"):
            q = ch
            pos = i + 1
            while pos < n:
                if source[pos] == '\\':
                    pos += 2
                    continue
                if source[pos] == q:
                    pos += 1
                    break
                pos += 1
            else:
                string_quote = q
                i = n
                continue
            i = pos
            prev_kind, prev_val = 'literal', ''
            continue
        if ch == '`':
            pos = i + 1
            closed_tpl = False
            while pos < n:
                tch = source[pos]
                if tch == '\\':
                    pos += 2
                    continue
                if tch == '`':
                    pos += 1
                    closed_tpl = True
                    break
                if tch == '$' and pos + 1 < n and source[pos + 1] == '{':
                    # Push template interpolation; handle normally in loop
                    open_stack.append(('delim', '`', i))
                    open_stack.append(('delim', '${', pos))
                    mode_stack.append(('tpl_expr', 0))
                    prev_kind, prev_val = 'open_brace', '{'
                    pos += 2
                    closed_tpl = True  # Handled via stack
                    break
                pos += 1
            if not closed_tpl:
                string_quote = '`'
                i = n
                continue
            i = pos
            prev_kind, prev_val = 'literal', ''
            continue
        if ch == '{':
            mode_stack[-1] = (mode, depth + 1)
            open_stack.append(('delim', '{', i))
            brace_is_block.append(
                prev_kind in ('start', 'control_close_paren', 'block_close_brace')
                or (prev_kind == 'punct' and prev_val == ';')
                or (prev_kind == 'ident' and prev_val in _BLOCK_PRECEDING_KEYWORDS)
            )
            prev_kind, prev_val = 'open_brace', '{'
            i += 1
            continue
        if ch == '}':
            if depth > 0:
                mode_stack[-1] = (mode, depth - 1)
                if open_stack and open_stack[-1][0] == 'delim' and open_stack[-1][1] == '{':
                    open_stack.pop()
                is_block = brace_is_block.pop() if brace_is_block else False
                prev_kind = 'block_close_brace' if is_block else 'close_brace'
                prev_val = '}'
                i += 1
                continue
            if mode == 'jsx_expr':
                mode_stack.pop()
                if open_stack and open_stack[-1][0] == 'delim' and open_stack[-1][1] == 'jsx_expr':
                    open_stack.pop()
                prev_kind, prev_val = 'close_brace', '}'
                i += 1
                continue
            if mode == 'tpl_expr':
                mode_stack.pop()
                if open_stack and open_stack[-1][0] == 'delim' and open_stack[-1][1] == '${':
                    open_stack.pop()
                # Continue scanning the enclosing template literal until next ${ or `
                pos = i + 1
                closed_outer = False
                while pos < n:
                    tch = source[pos]
                    if tch == '\\':
                        pos += 2
                        continue
                    if tch == '`':
                        pos += 1
                        if open_stack and open_stack[-1][0] == 'delim' and open_stack[-1][1] == '`':
                            open_stack.pop()
                        closed_outer = True
                        break
                    if tch == '$' and pos + 1 < n and source[pos + 1] == '{':
                        open_stack.append(('delim', '${', pos))
                        mode_stack.append(('tpl_expr', 0))
                        prev_kind, prev_val = 'open_brace', '{'
                        pos += 2
                        closed_outer = True
                        break
                    pos += 1
                if not closed_outer:
                    string_quote = '`'
                    i = n
                    continue
                i = pos
                prev_kind, prev_val = 'literal', ''
                continue
            prev_kind, prev_val = 'close_brace', '}'
            i += 1
            continue
        if ch == '(':
            open_stack.append(('delim', '(', i))
            paren_is_control.append(prev_kind == 'ident' and prev_val in _CONTROL_PAREN_KEYWORDS)
            prev_kind, prev_val = 'open_paren', '('
            i += 1
            continue
        if ch == ')':
            if open_stack and open_stack[-1][0] == 'delim' and open_stack[-1][1] == '(':
                open_stack.pop()
            is_ctrl = paren_is_control.pop() if paren_is_control else False
            prev_kind = 'control_close_paren' if is_ctrl else 'close_paren'
            prev_val = ')'
            i += 1
            continue
        if ch == '[':
            open_stack.append(('delim', '[', i))
            prev_kind, prev_val = 'open_bracket', '['
            i += 1
            continue
        if ch == ']':
            if open_stack and open_stack[-1][0] == 'delim' and open_stack[-1][1] == '[':
                open_stack.pop()
            prev_kind, prev_val = 'close_bracket', ']'
            i += 1
            continue
        if ch == '<':
            nxt = source[i + 1] if i + 1 < n else ''
            if (nxt == '>' or nxt == '/' or nxt.isalpha() or i + 1 == n) and _prev_allows_jsx(prev_kind, prev_val):
                i = _scan_tag(i)
                continue
            prev_kind, prev_val = 'punct', '<'
            i += 1
            continue
        if ch == '=' and i + 1 < n and source[i + 1] == '>':
            prev_kind, prev_val = 'punct', '=>'
            i += 2
            continue
        if ch == '.':
            prev_kind, prev_val = 'dot', '.'
            i += 1
            continue
        if ch.isalpha() or ch in ('_', '$'):
            after_dot = prev_kind == 'dot'
            end, ident = _scan_ident(i)
            i = end
            prev_kind, prev_val = ('prop_ident' if after_dot else 'ident'), ident
            continue
        if ch.isdigit():
            while i < n and (source[i].isalnum() or source[i] in ('.', '_')):
                i += 1
            prev_kind, prev_val = 'number', ''
            continue
        if i + 1 < n and source[i:i + 2] in ('&&', '||', '??', '==', '!=', '<=', '>=', '++', '--'):
            op = source[i:i + 2]
            prev_kind = 'postfix' if op in ('++', '--') else 'punct'
            prev_val = op
            i += 2
            continue
        prev_kind, prev_val = 'punct', ch
        i += 1

    # Assemble closed output.
    out = source[:incomplete_tag_start] if incomplete_tag_start is not None else source

    if incomplete_tag_start is None:
        if in_block_comment:
            out += '*/'
        elif in_line_comment:
            out += '\n'
        elif string_quote is not None:
            out = _strip_dangling_escape(out) + string_quote
        elif in_regex and regex_start is not None:
            bs = 0
            idx = len(out) - 1
            while idx > regex_start and out[idx] == '\\':
                bs += 1
                idx -= 1
            if bs % 2 == 1:
                out = out[:-1]
            if in_regex_class:
                out += ']'
            if len(out) == regex_start + 1:
                out += '(?:)/'
            else:
                out += '/'

    # If we ended inside a JS expression (not JSX children), strip dangling leaf tokens.
    if (
        open_stack
        and open_stack[-1][0] == 'delim'
        and mode_stack[-1][0] != 'jsx_children'
        and not in_regex
        and prev_kind != 'literal'
    ):
        # Check whether the innermost delimiter is a JSX expression '{' with no real content.
        _, top_kind, top_pos = open_stack[-1]
        if top_kind == 'jsx_expr' and top_pos < len(out):
            inner = _strip_trailing_incomplete_expr_tokens(out[top_pos + 1:])
            if not inner.strip():
                # Strip empty trailing '{' expression completely.
                out = out[:top_pos]
                open_stack.pop()
            else:
                out = out[:top_pos + 1] + inner
        elif string_quote is None:
            out = _strip_trailing_incomplete_expr_tokens(out)

    # Close remaining open JS delimiters and JSX tags in true LIFO nesting order.
    close_map = {
        '(': ')',
        '[': ']',
        '{': '}',
        'jsx_expr': '}',
        '${': '}',
        '`': '`',
    }
    for entry_type, value, _pos in reversed(open_stack):
        if entry_type == 'delim':
            out += close_map[value]
        else:
            out += '</>' if value == 'Fragment' else f'</{value}>'

    return out


def _clean_prop_val(raw: str) -> str:
    val = raw.strip()
    if len(val) >= 2 and val[0] in ('"', "'", '`') and val[-1] == val[0]:
        val = val[1:-1]
    # Never leak JSX/code expressions into Markdown fallback.
    if any(tok in val for tok in ('=>', 'useState', 'useMemo', 'useReducer', '<', '>', '{', '}')):
        return ''
    return val.strip()


def _parse_fallback_attrs(raw_attrs: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for m in _FALLBACK_ATTR_RE.finditer(raw_attrs or ''):
        key = m.group(1)
        val = (
            m.group(2)
            if m.group(2) is not None
            else (m.group(3) if m.group(3) is not None else _clean_prop_val(m.group(4) or ''))
        )
        if val:
            attrs[key] = val
    return attrs


def generate_markdown_fallback(
    source: str,
    *,
    title: str | None = None,
    hydrated: dict[str, dict[str, Any]] | None = None,
    rejected: bool = False,
) -> str:
    """Produce a clean, human-readable Markdown summary for a ``cognitrix-ui`` block.

    Never emits raw or broken JSX tags or JavaScript expressions.
    """
    lines: list[str] = []
    clean_title = (title or '').strip()
    if clean_title:
        lines.append(f'### {clean_title}')

    if rejected or not isinstance(source, str) or not source.strip():
        if not lines:
            return '*[Interactive view unavailable]*'
        lines.append('*[Interactive view unavailable]*')
        return '\n\n'.join(lines)

    hydrated = hydrated or {}

    # Extract Callout bodies first so we can render clean blockquotes.
    callout_bodies: dict[int, str] = {}
    for cm in _FALLBACK_CALLOUT_BODY_RE.finditer(source):
        body = re.sub(r'<[^>]+>', ' ', cm.group(2))
        body = re.sub(r'\{[^}]*\}', '', body)
        body = ' '.join(body.split()).strip()
        if body:
            callout_bodies[cm.start()] = body

    code_bodies: dict[int, str] = {}
    for km in _FALLBACK_CODE_BODY_RE.finditer(source):
        body = km.group(2).strip()
        if body and not body.startswith('{'):
            code_bodies[km.start()] = body

    items: list[str] = []
    for tag_start, tag, raw_attrs in _iter_fallback_tags(source):
        attrs = _parse_fallback_attrs(raw_attrs)
        if tag == 'Metric':
            label = attrs.get('label', 'Metric')
            value = attrs.get('value', '')
            unit = attrs.get('unit', '')
            delta = attrs.get('delta', '')
            detail = f'{value}{unit}'.strip()
            if delta:
                detail = f'{detail} ({delta})' if detail else f'({delta})'
            items.append(f'- **{label}**: {detail}' if detail else f'- **{label}**')
        elif tag == 'Callout':
            c_title = attrs.get('title', '')
            body = callout_bodies.get(tag_start, '')
            if c_title and body:
                items.append(f'> **{c_title}**: {body}')
            elif body:
                items.append(f'> {body}')
            elif c_title:
                items.append(f'> **{c_title}**')
        elif tag == 'Progress':
            label = attrs.get('label', 'Progress')
            value = attrs.get('value', '')
            items.append(f'- **{label}**: {value}%' if value else f'- **{label}**')
        elif tag == 'Chart':
            c_title = attrs.get('title') or attrs.get('label') or 'Chart'
            kind = attrs.get('kind', '')
            src_id = attrs.get('source', '')
            hyd = hydrated.get(src_id) if src_id else None
            suffix = f' ({kind})' if kind else ''
            if isinstance(hyd, dict) and hyd.get('status') == 'ready':
                h_summary = str((hyd.get('data') or {}).get('summary') or '').strip()
                if h_summary:
                    items.append(f'- **{c_title}{suffix}**: {h_summary}')
                    continue
            items.append(f'- **{c_title}{suffix}**')
        elif tag == 'Table':
            t_title = attrs.get('title') or 'Table'
            items.append(f'- **{t_title}**')
        elif tag == 'Diff':
            d_title = attrs.get('title') or attrs.get('filename') or 'Diff'
            items.append(f'- **{d_title}**')
        elif tag == 'Code':
            lang = attrs.get('language') or attrs.get('lang') or ''
            fname = attrs.get('filename', '')
            body = code_bodies.get(tag_start, '')
            if body:
                header = f'**{fname}**\n' if fname else ''
                items.append(f'{header}```{lang}\n{body}\n```')
            elif fname:
                items.append(f'- **Code**: `{fname}`')
        elif tag in ('Slider', 'Toggle', 'Select', 'Input'):
            label = attrs.get('label') or attrs.get('placeholder') or tag
            val = attrs.get('value') or attrs.get('defaultValue') or ''
            items.append(f'- {label}: {val}' if val else f'- {label}')
        elif tag == 'ActionBar':
            items.append('- *Interactive actions available in web view*')
        elif tag == 'Embed':
            # Embed MUST emit only its safe fallback text, never raw HTML.
            fb = attrs.get('fallback', '').strip()
            e_title = attrs.get('title', '').strip()
            if fb:
                items.append(fb)
            elif e_title:
                items.append(f'*[Embedded view: {e_title}]*')
            else:
                items.append('*[Embedded view]*')
        elif tag == 'ArtifactImage':
            alt = attrs.get('alt') or attrs.get('caption') or 'Image'
            ref_id = (
                (attrs.get('artifactId') or '').strip()
                or (attrs.get('nodeId') or '').strip()
                or (attrs.get('id') or '').strip()
            )
            hyd = hydrated.get(ref_id) if ref_id else None
            if isinstance(hyd, dict) and hyd.get('status') == 'ready':
                url = str((hyd.get('data') or {}).get('url') or '').strip()
                if url:
                    items.append(f'![{alt}]({url})')
                    continue
            items.append(f'- **Image**: {alt}')
        elif tag == 'FilePreview':
            ref_id = (
                (attrs.get('fileId') or '').strip()
                or (attrs.get('artifactId') or '').strip()
                or (attrs.get('nodeId') or '').strip()
                or (attrs.get('id') or '').strip()
            )
            label = attrs.get('label') or ''
            hyd = hydrated.get(ref_id) if ref_id else None
            if isinstance(hyd, dict) and hyd.get('status') == 'ready':
                fname = str((hyd.get('data') or {}).get('filename') or label or ref_id)
                items.append(f'- **File**: `{fname}`')
            else:
                items.append(f'- **File**: `{label or ref_id or "attachment"}`')

    if items:
        lines.extend(items)
    elif clean_title:
        lines.append(f'*[Interactive view: {clean_title}]*')
    else:
        lines.append('*[Interactive view]*')

    return '\n'.join(lines)


@dataclass
class _ActiveBlock:
    block_id: str
    title: str | None
    marker_char: str
    marker_len: int
    raw_lines: list[str] = field(default_factory=list)
    rev: int = 0
    last_emit_at: float | None = None
    last_emitted_source: str | None = None
    rejected: bool = False
    reject_reason: str = ''
    emitted_ref_keys: set[tuple[str, str]] = field(default_factory=set)
    hydrated: dict[str, dict[str, Any]] = field(default_factory=dict)

    def raw_source(self, trailing_partial: str = '') -> str:
        text = ''.join(self.raw_lines)
        if trailing_partial and not _might_be_closing_fence_prefix(trailing_partial, self.marker_char):
            text += trailing_partial
        return text


class UiStreamProcessor:
    """Incremental parser for fenced ``cognitrix-ui`` blocks in streamed LLM output.

    Call :meth:`feed` with each streamed text chunk (e.g. ``response.current_chunk``)
    and :meth:`finish` once the stream ends. Both return a list of SSE event dicts
    (``ui_block_patch`` / ``ui_block_fallback``) ready to emit to the client.
    """

    def __init__(
        self,
        *,
        session_id: str = '',
        min_interval_s: float = DEFAULT_MIN_PATCH_INTERVAL_S,
        clock: Callable[[], float] = time.monotonic,
        on_hydration_ref: Callable[[str, HydrationRef], Any] | None = None,
        used_block_ids: set[str] | None = None,
        turn_id: str = '',
    ) -> None:
        self.session_id = str(session_id or '')
        # Optional id of the turn the blocks belong to; block ids restart per
        # turn, so clients scope block state by ``(turn_id, block_id)``.
        self.turn_id = _SAFE_BLOCK_ID_RE.sub('-', str(turn_id or '').strip()).strip('-')[:64]
        self.min_interval_s = max(0.0, float(min_interval_s))
        self._clock = clock
        self._on_hydration_ref = on_hydration_ref

        self._line_buf: str = ''
        self._think_depth: int = 0
        self._think_tail: str = ''
        self._code_fence: tuple[str, int] | None = None  # (char, len) for non-UI code fences
        self._active: _ActiveBlock | None = None
        self._block_counter: int = 0
        self._used_block_ids: set[str] = used_block_ids if used_block_ids is not None else set()

        self.ui_blocks: list[dict[str, Any]] = []
        self._blocks_by_id: dict[str, dict[str, Any]] = {}
        self._pending_hydrated: dict[str, dict[str, dict[str, Any]]] = {}
        self.unrecoverable_blocks: list[str] = []
        self.hydration_refs: list[tuple[str, HydrationRef]] = []
        self._finished: bool = False

    def _allocate_block_id(self, requested: str | None) -> str:
        cleaned = _SAFE_BLOCK_ID_RE.sub('-', str(requested or '').strip()).strip('-')[:64]
        if not cleaned:
            while True:
                self._block_counter += 1
                candidate = f'ui-block-{self._block_counter}'
                if candidate not in self._used_block_ids:
                    self._used_block_ids.add(candidate)
                    return candidate
        self._block_counter += 1
        base = cleaned
        candidate = base
        suffix = 2
        while candidate in self._used_block_ids:
            candidate = f'{base[:58]}-{suffix}'
            suffix += 1
        self._used_block_ids.add(candidate)
        return candidate

    def record_hydrated(self, block_id: str, node_id: str, payload: dict[str, Any]) -> None:
        """Store a resolved ``ui_hydrate`` payload onto the block for persistence."""
        bid = str(block_id or '')
        nid = str(node_id or '')
        if not bid or not nid:
            return
        copied = dict(payload)
        self._pending_hydrated.setdefault(bid, {})[nid] = copied
        if self._active is not None and self._active.block_id == bid:
            self._active.hydrated[nid] = copied
        persisted = self._blocks_by_id.get(bid)
        if persisted is not None:
            persisted.setdefault('hydrated', {})[nid] = copied
            if persisted.get('status') == 'ready':
                persisted['markdown_fallback'] = generate_markdown_fallback(
                    persisted.get('source', ''),
                    title=persisted.get('title'),
                    hydrated=persisted.get('hydrated'),
                )

    def _update_think_state(self, line: str) -> bool:
        """Advance ``<think>`` nesting across ``line``; return True if inside thinking."""
        was_thinking = self._think_depth > 0
        for m in _THINK_TAG_RE.finditer(line):
            if m.group(0).lower() == '<think>':
                self._think_depth += 1
            elif self._think_depth > 0:
                self._think_depth -= 1
        return was_thinking or self._think_depth > 0

    def _dispatch_new_hydration_refs(self, block: _ActiveBlock, refs: list[HydrationRef]) -> None:
        for ref in refs:
            key = (ref.kind, ref.node_id)
            if key in block.emitted_ref_keys:
                continue
            block.emitted_ref_keys.add(key)
            self.hydration_refs.append((block.block_id, ref))
            if self._on_hydration_ref is not None:
                self._on_hydration_ref(block.block_id, ref)

    def _make_patch_event(
        self,
        block: _ActiveBlock,
        source: str,
        *,
        complete: bool,
        markdown_fallback: str,
    ) -> dict[str, Any]:
        block.rev += 1
        block.last_emit_at = self._clock()
        block.last_emitted_source = source
        return {
            'type': 'ui_block_patch',
            'block_id': block.block_id,
            'rev': block.rev,
            'source': source,
            'complete': complete,
            'markdown_fallback': markdown_fallback,
            'title': block.title,
            'session_id': self.session_id,
            **({'turn_id': self.turn_id} if self.turn_id else {}),
        }

    def _make_fallback_event(
        self,
        block: _ActiveBlock,
        reason: str,
        markdown_fallback: str,
    ) -> dict[str, Any]:
        return {
            'type': 'ui_block_fallback',
            'block_id': block.block_id,
            'reason': reason,
            'markdown_fallback': markdown_fallback,
            'session_id': self.session_id,
            **({'turn_id': self.turn_id} if self.turn_id else {}),
        }

    def _persist_block(
        self,
        block: _ActiveBlock,
        *,
        source: str,
        markdown_fallback: str,
        status: str,
        summary: str,
    ) -> None:
        hydrated = dict(self._pending_hydrated.get(block.block_id, {}))
        hydrated.update(block.hydrated)
        entry = {
            'block_id': block.block_id,
            'title': block.title,
            'source': source,
            'markdown_fallback': markdown_fallback,
            'status': status,
            'hydrated': hydrated,
            'summary': summary,
        }
        if self.turn_id:
            entry['turn_id'] = self.turn_id
        self._blocks_by_id[block.block_id] = entry
        self.ui_blocks.append(entry)

    def _process_incremental(self, block: _ActiveBlock, trailing_partial: str, events: list[dict[str, Any]]) -> None:
        if block.rejected:
            return
        raw = block.raw_source(trailing_partial)
        if not raw.strip():
            return

        # Always run non-strict validation on raw source immediately so security/cap
        # violations trip right away AND complete hydration refs fire immediately on tag close!
        quick: ValidationResult = validate_ui_source(raw, strict=False)
        if quick.security_violation or quick.cap_violation:
            reason = '; '.join(quick.errors) or 'UI block rejected by validator'
            block.rejected = True
            block.reject_reason = reason
            fb = generate_markdown_fallback('', title=block.title, rejected=True)
            events.append(self._make_fallback_event(block, reason, fb))
            return

        if quick.hydration_refs:
            self._dispatch_new_hydration_refs(block, quick.hydration_refs)

        # Enforce <= 15 Hz throttle for streaming ui_block_patch emits.
        now = self._clock()
        if block.last_emit_at is not None and (now - block.last_emit_at) < self.min_interval_s:
            return

        closed_src = auto_close_jsx(raw)
        if not closed_src.strip():
            return
        if closed_src == block.last_emitted_source:
            return

        checked = validate_ui_source(closed_src, strict=True)
        if not checked.ok:
            # Mid-stream incomplete expression/tag or a synthetic boundary added by
            # auto_close_jsx() around an EOF token (e.g. `<Stack>{window` -> `<Stack>{window}</Stack>`
            # or `m["__proto__` -> `m["__proto__"]`): do not emit and do not permanently
            # reject; wait for a real lexical boundary in `raw` or finalization.
            return

        if checked.hydration_refs:
            self._dispatch_new_hydration_refs(block, checked.hydration_refs)

        fb = generate_markdown_fallback(closed_src, title=block.title, hydrated=block.hydrated)
        events.append(self._make_patch_event(block, closed_src, complete=False, markdown_fallback=fb))

    def _finalize_active(self, events: list[dict[str, Any]], *, truncated_eof: bool = False) -> None:
        block = self._active
        if block is None:
            return
        self._active = None
        raw = block.raw_source()

        if block.rejected:
            self.unrecoverable_blocks.append(block.block_id)
            fb = generate_markdown_fallback('', title=block.title, rejected=True)
            self._persist_block(
                block,
                source='',
                markdown_fallback=fb,
                status='fallback',
                summary=f'rejected: {block.reject_reason}',
            )
            return

        candidate = auto_close_jsx(raw) if truncated_eof else raw
        # Check raw source first for security/cap violations even if auto_close_jsx trimmed trailing tags.
        raw_check = validate_ui_source(raw, strict=False)
        if raw_check.security_violation or raw_check.cap_violation:
            reason = '; '.join(raw_check.errors) or 'UI block rejected by validator'
            self.unrecoverable_blocks.append(block.block_id)
            fb = generate_markdown_fallback('', title=block.title, rejected=True)
            events.append(self._make_fallback_event(block, reason, fb))
            self._persist_block(
                block,
                source='',
                markdown_fallback=fb,
                status='fallback',
                summary=f'rejected: {reason}',
            )
            return

        if raw_check.hydration_refs:
            self._dispatch_new_hydration_refs(block, raw_check.hydration_refs)

        final_check = validate_ui_source(candidate, strict=True)
        if not final_check.ok:
            # Try auto-closing once if stream cut off right at a fence close without closing tags?
            # Only if truncated_eof; for an explicitly closed fence with broken JSX, fail cleanly!
            reason = '; '.join(final_check.errors) or 'Unrecoverable JSX syntax'
            self.unrecoverable_blocks.append(block.block_id)
            fb = generate_markdown_fallback(
                candidate if not final_check.security_violation else '',
                title=block.title,
                hydrated=block.hydrated,
                rejected=final_check.security_violation,
            )
            events.append(self._make_fallback_event(block, reason, fb))
            self._persist_block(
                block,
                source='',
                markdown_fallback=fb,
                status='fallback',
                summary=f'fallback: {reason}',
            )
            return

        if final_check.hydration_refs:
            self._dispatch_new_hydration_refs(block, final_check.hydration_refs)

        fb = generate_markdown_fallback(candidate, title=block.title, hydrated=block.hydrated)
        events.append(self._make_patch_event(block, candidate, complete=True, markdown_fallback=fb))
        self._persist_block(
            block,
            source=candidate,
            markdown_fallback=fb,
            status='ready',
            summary=final_check.summary,
        )

    def _handle_complete_line(self, line: str, events: list[dict[str, Any]]) -> None:
        # Preserve original line ending for exact source reconstruction.
        line_no_nl = line.rstrip('\r\n')

        if self._active is not None:
            if _is_closing_fence(line_no_nl, self._active.marker_char, self._active.marker_len):
                self._finalize_active(events, truncated_eof=False)
                return
            self._active.raw_lines.append(line)
            return

        # Ignore anything inside <think>...</think>
        if self._code_fence is None:
            if '<think>' in line.lower() or '</think>' in line.lower() or self._think_depth > 0:
                had_open = self._think_depth > 0
                self._update_think_state(line)
                if had_open or self._think_depth > 0:
                    return

        # Inside a normal non-UI code fence: watch only for its matching closing fence.
        if self._code_fence is not None:
            c_char, c_len = self._code_fence
            if _is_closing_fence(line_no_nl, c_char, c_len):
                self._code_fence = None
            return

        # Outside all fences & <think>: detect opening fence.
        m = _FENCE_OPEN_RE.match(line_no_nl)
        if m is None:
            return
        marker = m.group(1)
        info = m.group(2)
        marker_char = marker[0]
        marker_len = len(marker)
        if marker_char == '`':
            is_ui, req_id, title = _parse_fence_info(info)
            if is_ui:
                block_id = self._allocate_block_id(req_id)
                self._active = _ActiveBlock(
                    block_id=block_id,
                    title=title,
                    marker_char=marker_char,
                    marker_len=marker_len,
                )
                return
        # Regular code fence (```python, ```tsx, ~~~, etc.)
        self._code_fence = (marker_char, marker_len)

    def feed(self, chunk: str | None) -> list[dict[str, Any]]:
        """Feed an incremental text chunk and return any SSE events emitted."""
        if not chunk or self._finished:
            return []
        events: list[dict[str, Any]] = []
        self._line_buf += chunk

        while True:
            nl = self._line_buf.find('\n')
            if nl == -1:
                break
            line = self._line_buf[:nl + 1]
            self._line_buf = self._line_buf[nl + 1:]
            self._handle_complete_line(line, events)

        # If currently inside an open cognitrix-ui block, emit incremental update / hydration checks.
        if self._active is not None:
            self._process_incremental(self._active, self._line_buf, events)

        return events

    def finish(self) -> list[dict[str, Any]]:
        """Flush any buffered line and finalize any open ``cognitrix-ui`` block."""
        if self._finished:
            return []
        self._finished = True
        events: list[dict[str, Any]] = []
        if self._line_buf:
            rem = self._line_buf
            self._line_buf = ''
            if self._active is not None:
                if _is_closing_fence(rem.rstrip('\r\n'), self._active.marker_char, self._active.marker_len):
                    self._finalize_active(events, truncated_eof=False)
                else:
                    self._active.raw_lines.append(rem)
                    self._finalize_active(events, truncated_eof=True)
            else:
                self._handle_complete_line(rem, events)
        if self._active is not None:
            self._finalize_active(events, truncated_eof=True)
        return events


__all__ = [
    'DEFAULT_MAX_PATCH_HZ',
    'DEFAULT_MIN_PATCH_INTERVAL_S',
    'UiStreamProcessor',
    'auto_close_jsx',
    'extract_hydration_refs',
    'generate_markdown_fallback',
]
