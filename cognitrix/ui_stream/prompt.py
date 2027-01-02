"""Phase 2 ``cognitrix-ui`` prompt grammar, per-session circuit breaker, and
non-web channel Markdown lowering.
"""
from __future__ import annotations

import os
import re
from collections import OrderedDict
from typing import Any

from cognitrix.app_settings import get as app_setting
from cognitrix.ui_stream.parser import (
    _FENCE_OPEN_RE,
    _THINK_TAG_RE,
    _is_closing_fence,
    _parse_fence_info,
    _sanitize_block_id,
    generate_markdown_fallback,
)

PHASE2_UI_PROMPT = (
    '## Streaming Interactive UI (`cognitrix-ui`)\n'
    'When an interactive calculator, comparison, filterable table, chart, diff, or slider view '
    'answers better than plain prose, you may stream a fenced JSX block inline:\n'
    '```cognitrix-ui id="short-id" title="Optional Title"\n'
    'const [rate, setRate] = useState(5);\n'
    'return (\n'
    '  <Stack gap="md">\n'
    '    <Slider label="Rate" min={0} max={20} value={rate} onChange={setRate} />\n'
    '    <Metric label="Projected" value={`${rate * 10}%`} />\n'
    '  </Stack>\n'
    ');\n'
    '```\n'
    'Rules:\n'
    '- Primitives ONLY: Stack, Grid, Tabs, Metric, Chart, Table, Diff, Code, Callout, Progress, '
    'Slider, Toggle, Select, Input, ActionBar, Embed, Fragment, ArtifactImage, FilePreview.\n'
    '- Hooks in scope: useState, useMemo, useReducer, dispatch, useHydration.\n'
    '- Hydration props: `<ArtifactImage artifactId="..." />`, `<FilePreview fileId="..." />`, '
    '`<Chart source="tool_call_id" />`.\n'
    '- Never use raw HTML tags (div, span, script, iframe, style, etc.), style/className props, '
    'string on*= handlers, javascript: URLs, or browser/network globals (fetch, window, document, eval).\n'
    '- Keep prose in normal Markdown outside the block and keep each UI block compact.'
)


def ui_stream_prompt_note() -> str:
    """Return the compact Phase 2 streaming UI prompt grammar."""
    return PHASE2_UI_PROMPT


def phase2_ui_enabled() -> bool:
    """Whether Phase 2 streaming UI is enabled (enabled by default; opt-out via env/app setting)."""
    configured = app_setting('COGNITRIX_INTELLIGENT_UI_PHASE2', '').strip()
    if not configured:
        configured = os.environ.get('COGNITRIX_INTELLIGENT_UI_PHASE2', '').strip()
    if not configured:
        return True
    return configured.lower() not in ('0', 'false', 'no', 'off')


class UiCircuitBreaker:
    """Bounded per-session LRU circuit breaker for Phase 2 streaming JSX.

    Trips after ``failure_threshold`` (default 2) unrecoverable JSX blocks in a
    session, disabling the Phase 2 prompt hint for the rest of that session.
    """

    def __init__(self, *, max_sessions: int = 1024, failure_threshold: int = 2) -> None:
        self.max_sessions = max(1, int(max_sessions))
        self.failure_threshold = max(1, int(failure_threshold))
        self._failures: OrderedDict[str, int] = OrderedDict()

    def _key(self, session_id: str | None) -> str:
        return str(session_id or '').strip()

    def record_failure(self, session_id: str | None) -> bool:
        """Record one unrecoverable JSX block failure. Returns True if tripped."""
        key = self._key(session_id)
        if not key:
            return False
        count = self._failures.get(key, 0) + 1
        self._failures[key] = count
        self._failures.move_to_end(key)
        while len(self._failures) > self.max_sessions:
            self._failures.popitem(last=False)
        return count >= self.failure_threshold

    def is_tripped(self, session_id: str | None) -> bool:
        key = self._key(session_id)
        if not key or key not in self._failures:
            return False
        self._failures.move_to_end(key)
        return self._failures[key] >= self.failure_threshold

    def failures(self, session_id: str | None) -> int:
        key = self._key(session_id)
        return self._failures.get(key, 0) if key else 0

    def reset(self, session_id: str | None) -> None:
        key = self._key(session_id)
        if key:
            self._failures.pop(key, None)

    def clear(self) -> None:
        self._failures.clear()

    def __len__(self) -> int:
        return len(self._failures)


default_circuit_breaker = UiCircuitBreaker()


def lower_ui_blocks_to_markdown(
    text: str,
    ui_blocks: list[dict[str, Any]] | None = None,
    *,
    block_offset: int = 0,
    used_ids: set[str] | None = None,
) -> str:
    """Replace ``cognitrix-ui`` fenced blocks with clean Markdown for non-web channels.

    Leaves ordinary code fences and ``<think>`` blocks untouched, uses persisted
    ``ui_blocks`` fallbacks when provided, and never leaks raw JSX.
    """
    if not isinstance(text, str) or 'cognitrix-ui' not in text.lower():
        return text

    fallback_entries: list[tuple[str, str]] = []
    index_by_id: dict[str, int] = {}
    if isinstance(ui_blocks, list):
        for entry in ui_blocks:
            if not isinstance(entry, dict):
                continue
            fb = str(entry.get('markdown_fallback') or '').strip()
            bid = str(entry.get('block_id') or '').strip()
            if fb:
                idx = len(fallback_entries)
                fallback_entries.append((bid, fb))
                if bid:
                    index_by_id[bid] = idx

    out: list[str] = []
    lines = text.splitlines(keepends=True)
    code_fence: tuple[str, int] | None = None
    think_depth = 0
    ui_open: tuple[str, int, str, str | None, list[str]] | None = None
    active_used_ids = used_ids if used_ids is not None else set()
    block_idx = max(0, block_offset, len(active_used_ids))
    local_ordinal = 0
    consumed_indices: set[int] = set()

    def _alloc_id(req: str | None) -> str:
        nonlocal block_idx, local_ordinal
        block_idx += 1
        local_ordinal += 1
        base = _sanitize_block_id(req, block_idx)
        cand = base
        suffix = 2
        while cand in active_used_ids:
            cand = f'{base[:58]}-{suffix}'
            suffix += 1
        active_used_ids.add(cand)
        return cand

    def _emit_lowered(bid: str, title: str | None, body_lines: list[str], ordinal: int) -> None:
        replacement: str | None = None
        matched_idx = index_by_id.get(bid)
        if matched_idx is not None and matched_idx not in consumed_indices:
            consumed_indices.add(matched_idx)
            replacement = fallback_entries[matched_idx][1]
        elif 0 <= ordinal - 1 < len(fallback_entries) and (ordinal - 1) not in consumed_indices:
            consumed_indices.add(ordinal - 1)
            replacement = fallback_entries[ordinal - 1][1]
        if not replacement:
            replacement = generate_markdown_fallback(''.join(body_lines), title=title)
        if out and not out[-1].endswith('\n'):
            out.append('\n')
        out.append(replacement.rstrip('\n') + '\n')

    for line in lines:
        line_no_nl = line.rstrip('\r\n')
        if ui_open is not None:
            m_char, m_len, bid, title, body = ui_open
            if _is_closing_fence(line_no_nl, m_char, m_len):
                _emit_lowered(bid, title, body, local_ordinal)
                ui_open = None
            else:
                body.append(line)
            continue

        if code_fence is None:
            if '<think>' in line.lower() or '</think>' in line.lower() or think_depth > 0:
                had_open = think_depth > 0
                for tm in _THINK_TAG_RE.finditer(line):
                    if tm.group(0).lower() == '<think>':
                        think_depth += 1
                    elif think_depth > 0:
                        think_depth -= 1
                if had_open or think_depth > 0:
                    out.append(line)
                    continue

        if code_fence is not None:
            c_char, c_len = code_fence
            if _is_closing_fence(line_no_nl, c_char, c_len):
                code_fence = None
            out.append(line)
            continue

        m = _FENCE_OPEN_RE.match(line_no_nl)
        if m is not None:
            marker = m.group(1)
            info = m.group(2)
            if marker[0] == '`':
                is_ui, req_id, title = _parse_fence_info(info)
                if is_ui:
                    bid = _alloc_id(req_id)
                    ui_open = (marker[0], len(marker), bid, title, [])
                    continue
            code_fence = (marker[0], len(marker))

        out.append(line)

    # Flush unclosed trailing cognitrix-ui fence cleanly (never leak raw JSX).
    if ui_open is not None:
        _m_char, _m_len, bid, title, body = ui_open
        _emit_lowered(bid, title, body, local_ordinal)

    result = ''.join(out)
    # Normalize trailing newline to match input convention.
    if not text.endswith('\n') and result.endswith('\n'):
        result = result[:-1]
    return re.sub(r'\n{3,}', '\n\n', result)


__all__ = [
    'PHASE2_UI_PROMPT',
    'UiCircuitBreaker',
    'default_circuit_breaker',
    'lower_ui_blocks_to_markdown',
    'phase2_ui_enabled',
    'ui_stream_prompt_note',
]
