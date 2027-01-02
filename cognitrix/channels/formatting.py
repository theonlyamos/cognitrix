"""Turn an agent's Markdown reply into what each chat app renders.

Models answer in Markdown. Telegram renders a small HTML subset and Slack its
own "mrkdwn", so the common pieces (code, bold, italics, links, headings) are
converted and everything else is left as plain text.
"""
from __future__ import annotations

import html
import re
from typing import Any

from cognitrix.ui_stream.parser import (
    _FENCE_OPEN_RE,
    _THINK_TAG_RE,
    _is_closing_fence,
    _parse_fence_info,
    _sanitize_block_id,
)
from cognitrix.ui_stream.prompt import lower_ui_blocks_to_markdown

_FENCE = re.compile(r'```[^\n`]*\n?(.*?)```', re.S)
_INLINE_CODE = re.compile(r'`([^`\n]+)`')
_LINK = re.compile(r'\[([^\]\n]+)\]\((https?://[^)\s]+)\)')
_BOLD = re.compile(r'\*\*(?=\S)(.+?)(?<=\S)\*\*|__(?=\S)(.+?)(?<=\S)__')
_ITALIC = re.compile(r'(?<![\w*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![\w*])')
_HEADING = re.compile(r'^#{1,6}\s+(.+?)\s*#*\s*$', re.M)
_PLACEHOLDER = '\x00{}\x00'
_PLACEHOLDER_RE = re.compile(r'\x00(\d+)\x00')


_THINK = re.compile(r'<think>.*?(?:</think>|$)', re.S)


def strip_reasoning(text: str) -> str:
    """Drop the model's <think> blocks (an unclosed one runs to the end)."""
    return _THINK.sub('', text or '').strip()


def split_text(text: str, limit: int) -> list[str]:
    """Split on paragraph, then line, then hard boundaries so no part exceeds limit."""
    text = (text or '').strip()
    if not text:
        return []
    parts: list[str] = []
    while len(text) > limit:
        cut = text.rfind('\n\n', 0, limit)
        if cut < limit // 2:
            cut = text.rfind('\n', 0, limit)
        if cut < limit // 2:
            cut = text.rfind(' ', 0, limit)
        if cut <= 0:
            cut = limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        parts.append(text)
    return parts


def _protect(text: str, render_block, render_inline) -> tuple[str, list[str]]:
    """Swap code spans for placeholders so other rules leave them alone."""
    saved: list[str] = []

    def keep(rendered: str) -> str:
        saved.append(rendered)
        return _PLACEHOLDER.format(len(saved) - 1)

    text = _FENCE.sub(lambda m: keep(render_block(m.group(1).rstrip('\n'))), text)
    text = _INLINE_CODE.sub(lambda m: keep(render_inline(m.group(1))), text)
    return text, saved


def _restore(text: str, saved: list[str]) -> str:
    return _PLACEHOLDER_RE.sub(lambda m: saved[int(m.group(1))], text)


def to_telegram_html(markdown: str) -> str:
    """Markdown -> Telegram's HTML parse mode (everything else escaped)."""
    text, saved = _protect(
        markdown or '',
        lambda code: f'<pre>{html.escape(code, quote=False)}</pre>',
        lambda code: f'<code>{html.escape(code, quote=False)}</code>',
    )
    text = html.escape(text, quote=False)
    text = _LINK.sub(lambda m: f'<a href="{html.escape(m.group(2))}">{m.group(1)}</a>', text)
    text = _HEADING.sub(lambda m: f'<b>{m.group(1)}</b>', text)
    text = _BOLD.sub(lambda m: f'<b>{m.group(1) or m.group(2)}</b>', text)
    text = _ITALIC.sub(lambda m: f'<i>{m.group(1)}</i>', text)
    return _restore(text, saved)


def _slack_escape(text: str) -> str:
    return text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def to_slack_mrkdwn(markdown: str) -> str:
    """Markdown -> Slack mrkdwn."""
    text, saved = _protect(
        markdown or '',
        lambda code: f'```{_slack_escape(code)}```',
        lambda code: f'`{_slack_escape(code)}`',
    )
    text = _slack_escape(text)
    links: list[str] = []

    def link(m: re.Match) -> str:
        links.append(f'<{m.group(2)}|{m.group(1)}>')
        return _PLACEHOLDER.format(f'L{len(links) - 1}')

    text = _LINK.sub(link, text)
    text = _ITALIC.sub(lambda m: f'_{m.group(1)}_', text)
    text = _HEADING.sub(lambda m: f'*{m.group(1)}*', text)
    text = _BOLD.sub(lambda m: f'*{m.group(1) or m.group(2)}*', text)
    text = re.sub(r'\x00L(\d+)\x00', lambda m: links[int(m.group(1))], text)
    return _restore(text, saved)


def session_ui_blocks(session: Any, *, history_start: int = 0) -> list[dict[str, Any]]:
    """Extract persisted ``ui_blocks`` entries from ``session.chat[history_start:]``."""
    chat = getattr(session, 'chat', None)
    if not isinstance(chat, list):
        return []
    blocks: list[dict[str, Any]] = []
    for entry in chat[max(0, history_start):]:
        if not isinstance(entry, dict):
            continue
        if str(entry.get('role') or '').lower() != 'assistant':
            continue
        raw_blocks = entry.get('ui_blocks')
        if isinstance(raw_blocks, list):
            for item in raw_blocks:
                if isinstance(item, dict) and item.get('markdown_fallback'):
                    blocks.append(item)
    return blocks


class UiBlockTracker:
    """Collect ``ui_blocks`` metadata emitted during a turn for Markdown lowering."""

    def __init__(self) -> None:
        self._by_id: dict[str, dict[str, Any]] = {}
        self._order: list[str] = []
        self._ever_recorded: bool = False

    def record_event(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        kind = payload.get('type')
        if kind in ('ui_block_patch', 'ui_block_fallback'):
            self._upsert(payload)
        elif kind == 'reply_saved' and isinstance(payload.get('ui_blocks'), list):
            for entry in payload['ui_blocks']:
                if isinstance(entry, dict):
                    self._upsert(entry)

    def _upsert(self, entry: dict[str, Any]) -> None:
        bid = str(entry.get('block_id') or '').strip()
        fb = str(entry.get('markdown_fallback') or '').strip()
        if not bid or not fb:
            return
        self._ever_recorded = True
        if bid not in self._by_id:
            self._order.append(bid)
        self._by_id[bid] = {'block_id': bid, 'markdown_fallback': fb}

    def peek(self, *, session: Any = None, history_start: int = 0) -> list[dict[str, Any]]:
        if self._order:
            return [self._by_id[bid] for bid in self._order]
        if not self._ever_recorded and session is not None:
            return session_ui_blocks(session, history_start=history_start)
        return []

    def take(self, *, session: Any = None, history_start: int = 0) -> list[dict[str, Any]]:
        blocks = self.peek(session=session, history_start=history_start)
        self._by_id.clear()
        self._order.clear()
        return blocks


def _could_open_fence_or_think(rem: str) -> bool:
    """True when a partial line at line start could still open a fence or ``<think>``."""
    if not rem:
        return False
    stripped = rem.lstrip(' ')
    if len(rem) - len(stripped) > 3:
        return False
    if not stripped:
        return True
    first = stripped[0]
    if first in ('`', '~'):
        return True
    if first == '<':
        low = stripped.lower()
        return '<think>'.startswith(low) or low.startswith('<think>')
    return False


def _could_close_fence(rem: str, marker_char: str) -> bool:
    """True when a partial line at line start could still close a fence.

    A closing marker run may be followed by spaces/tabs (e.g. ``'``` '``)
    and an optional trailing ``'\\r'`` (when CRLF splits across chunks)
    before ``'\\n'``, so such partial lines stay buffered until ``'\\n'``.
    """
    stripped = rem.lstrip(' ')
    if len(rem) - len(stripped) > 3:
        return False
    if stripped.endswith('\r'):
        stripped = stripped[:-1]
    core = stripped.rstrip(' \t')
    if not core:
        return True
    return all(ch == marker_char for ch in core)


class UiStreamMarkdownFilter:
    """Incrementally lower ``cognitrix-ui`` fences in streamed text chunks.

    Normal prose and ordinary fenced code blocks stream immediately without
    buffering; only potential fence openers and open ``cognitrix-ui`` blocks
    are held until resolved, then lowered via ``lower_ui_blocks_to_markdown``.
    """

    def __init__(self) -> None:
        self._tracker = UiBlockTracker()
        self._line_buf: str = ''
        self._at_line_start: bool = True
        self._code_fence: tuple[str, int] | None = None
        self._think_depth: int = 0
        self._ui_open: tuple[str, int, str, int] | None = None
        self._ui_lines: list[str] = []
        self._block_idx: int = 0
        self._used_ids: set[str] = set()

    def record_event(self, payload: Any) -> None:
        self._tracker.record_event(payload)

    def _alloc_id(self, requested: str | None) -> tuple[str, int]:
        self._block_idx += 1
        base = _sanitize_block_id(requested, self._block_idx)
        cand = base
        suffix = 2
        while cand in self._used_ids:
            cand = f'{base[:58]}-{suffix}'
            suffix += 1
        self._used_ids.add(cand)
        return cand, self._block_idx

    def _lower_collected_ui_block(self, bid: str, ordinal: int) -> str:
        raw_block = ''.join(self._ui_lines)
        blocks = self._tracker.peek()
        matched: list[dict[str, Any]] | None = None
        for entry in blocks:
            if str(entry.get('block_id') or '').strip() == bid:
                matched = [entry]
                break
        if matched is None and 0 <= ordinal - 1 < len(blocks):
            matched = [blocks[ordinal - 1]]
        return lower_ui_blocks_to_markdown(raw_block, ui_blocks=matched)

    def feed(self, chunk: str | None) -> str:
        if not chunk:
            return ''
        out: list[str] = []
        self._line_buf += str(chunk)

        while '\n' in self._line_buf:
            idx = self._line_buf.find('\n')
            line = self._line_buf[:idx + 1]
            self._line_buf = self._line_buf[idx + 1:]
            # Only the first line may continue a partial line already flushed
            # mid-line; every following line starts at a line boundary.
            started_at_line_start = self._at_line_start
            self._at_line_start = True
            line_no_nl = line.rstrip('\r\n')

            if not started_at_line_start:
                # The rest of a line whose start was already emitted: fences
                # and <think> openers only count at the start of a line.
                if self._ui_open is not None:
                    self._ui_lines.append(line)
                    continue
                if self._code_fence is None and self._think_depth > 0:
                    for tm in _THINK_TAG_RE.finditer(line):
                        if tm.group(0).lower() == '<think>':
                            self._think_depth += 1
                        elif self._think_depth > 0:
                            self._think_depth -= 1
                out.append(line)
                continue

            if self._ui_open is not None:
                self._ui_lines.append(line)
                m_char, m_len, bid, ordinal = self._ui_open
                if _is_closing_fence(line_no_nl, m_char, m_len):
                    out.append(self._lower_collected_ui_block(bid, ordinal))
                    self._ui_open = None
                    self._ui_lines.clear()
                continue

            if self._code_fence is None:
                if '<think>' in line.lower() or '</think>' in line.lower() or self._think_depth > 0:
                    had_open = self._think_depth > 0
                    for tm in _THINK_TAG_RE.finditer(line):
                        if tm.group(0).lower() == '<think>':
                            self._think_depth += 1
                        elif self._think_depth > 0:
                            self._think_depth -= 1
                    if had_open or self._think_depth > 0:
                        out.append(line)
                        continue

            if self._code_fence is not None:
                c_char, c_len = self._code_fence
                if _is_closing_fence(line_no_nl, c_char, c_len):
                    self._code_fence = None
                out.append(line)
                continue

            m = _FENCE_OPEN_RE.match(line_no_nl)
            if m is not None:
                marker = m.group(1)
                info = m.group(2)
                if marker[0] == '`':
                    is_ui, req_id, _title = _parse_fence_info(info)
                    if is_ui:
                        bid, ordinal = self._alloc_id(req_id)
                        self._ui_open = (marker[0], len(marker), bid, ordinal)
                        self._ui_lines = [line]
                        continue
                self._code_fence = (marker[0], len(marker))

            out.append(line)

        rem = self._line_buf
        if rem:
            if self._ui_open is not None:
                pass
            elif self._code_fence is not None:
                if not (self._at_line_start and _could_close_fence(rem, self._code_fence[0])):
                    out.append(rem)
                    self._line_buf = ''
                    self._at_line_start = False
            elif self._think_depth > 0:
                if '<' not in rem:
                    out.append(rem)
                    self._line_buf = ''
                    self._at_line_start = False
            elif self._at_line_start and _could_open_fence_or_think(rem):
                pass
            else:
                out.append(rem)
                self._line_buf = ''
                self._at_line_start = False

        return ''.join(out)

    def flush(self) -> str:
        if self._ui_open is not None:
            _m_char, _m_len, bid, ordinal = self._ui_open
            if self._line_buf:
                self._ui_lines.append(self._line_buf)
                self._line_buf = ''
            self._ui_open = None
            self._at_line_start = True
            lowered = self._lower_collected_ui_block(bid, ordinal)
            self._ui_lines.clear()
            return lowered
        rem = self._line_buf
        self._line_buf = ''
        started_at_line_start = self._at_line_start
        self._at_line_start = True
        if rem:
            rem_no_nl = rem.rstrip('\r\n')
            if self._code_fence is not None:
                c_char, c_len = self._code_fence
                if started_at_line_start and _is_closing_fence(rem_no_nl, c_char, c_len):
                    self._code_fence = None
            elif '<think>' in rem.lower() or '</think>' in rem.lower() or self._think_depth > 0:
                for tm in _THINK_TAG_RE.finditer(rem):
                    if tm.group(0).lower() == '<think>':
                        self._think_depth += 1
                    elif self._think_depth > 0:
                        self._think_depth -= 1
        return rem
