"""Opt-in progressive streaming for Show Card tool-call arguments.

Providers call ``tool_arg_delta_sink.get()`` ONLY when a turn binds a sink and
the streamed tool name is in ``STREAMABLE_UI_TOOLS``. Everything else pays zero
parse or allocation cost.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from cognitrix.cards import spec as card_spec

logger = logging.getLogger('cognitrix.log')

STREAMABLE_UI_TOOLS = frozenset({'show_card'})

MAX_PARTIAL_JSON_BYTES = 128 * 1024
MAX_PARTIAL_JSON_DEPTH = 64
DEFAULT_THROTTLE_INTERVAL_S = 0.12
DEFAULT_THROTTLE_BYTES = 512

# Bound per web/ws turn in Session._run_turn; providers invoke
# ``sink(tool_call_id, tool_name, delta_json)`` for streamable UI tools.
tool_arg_delta_sink: ContextVar[Callable[[str, str, str], None] | None] = ContextVar(
    'cognitrix_tool_arg_delta_sink',
    default=None,
)

_HEX_DIGITS = frozenset('0123456789abcdefABCDEF')
_VALID_ESCAPES = frozenset('"\\/bfnrt')
_WHITESPACE = frozenset(' \t\r\n')
_CARD_ID_ALLOWED = frozenset('ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.:-')


def is_streamable_ui_tool(tool_name: str | None) -> bool:
    """True when ``tool_name`` refers to a tool in ``STREAMABLE_UI_TOOLS``."""
    if not tool_name:
        return False
    canonical = str(tool_name).strip().lower().replace(' ', '_').replace('-', '_')
    return canonical in STREAMABLE_UI_TOOLS


def _safe_card_id(tool_call_id: str) -> str:
    cleaned = ''.join(ch if ch in _CARD_ID_ALLOWED else '_' for ch in str(tool_call_id or ''))
    cleaned = cleaned.strip('_') or 'card'
    return f'card_stream_{cleaned}'[:128]


def close_partial_json(raw: str) -> dict[str, Any] | None:
    """Best-effort, bounded, linear-time auto-closer for partial JSON objects.

    Closes open strings (respecting escapes and truncated ``\\uXXXX`` sequences),
    drops incomplete trailing tokens (commas, colons, valueless object keys,
    truncated numbers/literals), and closes open ``[`` / ``{`` containers.
    Returns ``None`` if ``raw`` exceeds 128 KB or cannot be repaired into a dict.
    """
    if not isinstance(raw, str):
        return None
    if len(raw) > MAX_PARTIAL_JSON_BYTES:
        return None
    if len(raw.encode('utf-8')) > MAX_PARTIAL_JSON_BYTES:
        return None

    text = raw.lstrip()
    if not text or text[0] != '{':
        return None

    # Fast path: already complete JSON object.
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        return parsed

    n = len(text)
    i = 0
    tokens: list[tuple[str, str]] = []
    open_stack: list[str] = []

    while i < n:
        ch = text[i]
        if ch in _WHITESPACE:
            i += 1
            continue

        if ch == '{' or ch == '[':
            open_stack.append(ch)
            if len(open_stack) > MAX_PARTIAL_JSON_DEPTH:
                return None
            tokens.append((ch, ch))
            i += 1
            continue

        if ch == '}' or ch == ']':
            expected = '{' if ch == '}' else '['
            if not open_stack or open_stack[-1] != expected:
                return None
            open_stack.pop()
            tokens.append((ch, ch))
            i += 1
            continue

        if ch == ':' or ch == ',':
            tokens.append((ch, ch))
            i += 1
            continue

        if ch == '"':
            chars = ['"']
            j = i + 1
            escaped = False
            closed = False
            while j < n:
                c = text[j]
                if escaped:
                    if c == 'u':
                        if j + 4 < n and all(h in _HEX_DIGITS for h in text[j + 1 : j + 5]):
                            chars.append(text[j : j + 5])
                            j += 5
                            escaped = False
                            continue
                        if j + 4 >= n and all(h in _HEX_DIGITS for h in text[j + 1 : n]):
                            # Truncated \uXXXX escape at EOF: remove the backslash.
                            chars.pop()
                            j = n
                            escaped = False
                            break
                        return None
                    if c in _VALID_ESCAPES:
                        chars.append(c)
                        escaped = False
                        j += 1
                        continue
                    return None
                if c == '\\':
                    chars.append(c)
                    escaped = True
                    j += 1
                elif c == '"':
                    chars.append('"')
                    j += 1
                    closed = True
                    break
                elif ord(c) < 0x20:
                    if c == '\n':
                        chars.append('\\n')
                    elif c == '\r':
                        chars.append('\\r')
                    elif c == '\t':
                        chars.append('\\t')
                    else:
                        chars.append(f'\\u{ord(c):04x}')
                    j += 1
                else:
                    chars.append(c)
                    j += 1
            if not closed:
                if escaped:
                    chars.pop()
                # Drop any trailing unpaired UTF-16 high surrogate escape
                # (\uD800..\uDBFF) or literal high surrogate before closing the
                # string so json.loads never emits lone surrogates that cause
                # UnicodeEncodeError downstream.
                while chars:
                    if (
                        len(chars) >= 2
                        and chars[-2] == '\\'
                        and len(chars[-1]) == 5
                        and chars[-1][0] == 'u'
                        and 0xD800 <= int(chars[-1][1:], 16) <= 0xDBFF
                    ):
                        chars.pop()
                        chars.pop()
                        continue
                    if len(chars[-1]) == 1 and 0xD800 <= ord(chars[-1]) <= 0xDBFF:
                        chars.pop()
                        continue
                    break
                chars.append('"')
            tokens.append(('STR', ''.join(chars)))
            i = j
            continue

        if ch == '-' or ('0' <= ch <= '9'):
            j = i
            if text[j] == '-':
                j += 1
            if j >= n:
                break
            if text[j] == '0':
                j += 1
            elif '1' <= text[j] <= '9':
                while j < n and '0' <= text[j] <= '9':
                    j += 1
            else:
                return None
            if j < n and text[j] == '.':
                j += 1
                frac_start = j
                while j < n and '0' <= text[j] <= '9':
                    j += 1
                if j == frac_start:
                    if j >= n:
                        break
                    return None
            if j < n and text[j] in ('e', 'E'):
                j += 1
                if j < n and text[j] in ('+', '-'):
                    j += 1
                exp_start = j
                while j < n and '0' <= text[j] <= '9':
                    j += 1
                if j == exp_start:
                    if j >= n:
                        break
                    return None
            tokens.append(('NUM', text[i:j]))
            i = j
            continue

        if 'a' <= ch <= 'z':
            j = i
            while j < n and 'a' <= text[j] <= 'z':
                j += 1
            word = text[i:j]
            if word in ('true', 'false', 'null'):
                tokens.append(('LIT', word))
                i = j
                continue
            if j >= n and any(lit.startswith(word) for lit in ('true', 'false', 'null')):
                break
            return None

        return None

    if not tokens or tokens[0][0] != '{':
        return None

    while tokens:
        last_kind = tokens[-1][0]
        top_container = open_stack[-1] if open_stack else None
        if last_kind == ',':
            tokens.pop()
            continue
        if last_kind == ':':
            tokens.pop()
            if tokens and tokens[-1][0] == 'STR':
                tokens.pop()
            continue
        if top_container == '{' and last_kind == 'STR':
            prev_kind = tokens[-2][0] if len(tokens) >= 2 else None
            if prev_kind in ('{', ','):
                tokens.pop()
                continue
        break

    if not tokens:
        return None

    closing = ''.join('}' if c == '{' else ']' for c in reversed(open_stack))
    repaired = ''.join(val for _kind, val in tokens) + closing
    try:
        result = json.loads(repaired)
    except ValueError:
        return None
    return result if isinstance(result, dict) else None


def _normalize_supports_strict() -> bool:
    try:
        sig = inspect.signature(card_spec.normalize)
    except (TypeError, ValueError):
        return False
    return 'strict' in sig.parameters


def _partial_table(props: dict[str, Any], path: str, c: card_spec._Checker) -> dict[str, Any] | None:
    raw_cols = props.get('columns') or props.get('headers') or []
    raw_rows = props.get('rows') or props.get('data') or []
    if not isinstance(raw_cols, list) or not isinstance(raw_rows, list):
        return None
    # Filter out incomplete trailing rows whose cell count doesn't match columns yet.
    col_count = len(raw_cols)
    if col_count == 0 and raw_rows and isinstance(raw_rows[0], dict):
        col_count = len(raw_rows[0])
    if col_count == 0 or col_count > card_spec.MAX_TABLE_COLUMNS:
        return None
    filtered_rows = []
    for row in raw_rows[: card_spec.MAX_TABLE_ROWS]:
        if isinstance(row, list):
            if len(row) == col_count:
                filtered_rows.append(row)
        elif isinstance(row, dict):
            filtered_rows.append(row)
    patched = dict(props)
    patched['rows'] = filtered_rows
    patched.pop('data', None)
    return card_spec._table(patched, path, c)


def _partial_chart(props: dict[str, Any], path: str, c: card_spec._Checker) -> dict[str, Any] | None:
    patched = dict(props)
    data = patched.get('data')
    if isinstance(data, list) and data and isinstance(data[0], dict):
        first = data[0]
        label_key = next((k for k in ('label', 'name', 'x', 'category') if k in first), None)
        if label_key is None:
            return None
        value_keys = [k for k in first if k != label_key and k not in ('color',)]
        if not value_keys:
            return None
        complete_points = [
            p for p in data
            if isinstance(p, dict)
            and p.get(label_key) is not None
            and all(card_spec._number(p.get(k)) is not None for k in value_keys[: card_spec.MAX_CHART_SERIES])
        ]
        if not complete_points:
            return None
        patched['data'] = complete_points[: card_spec.MAX_CHART_POINTS]
    else:
        labels = patched.get('labels') or patched.get('categories')
        raw_series = patched.get('series')
        if isinstance(labels, list) and isinstance(raw_series, list) and raw_series:
            trimmed_series = []
            min_len = len(labels)
            for s in raw_series[: card_spec.MAX_CHART_SERIES]:
                if not isinstance(s, dict):
                    continue
                vals = s.get('values') if isinstance(s.get('values'), list) else s.get('data')
                if not isinstance(vals, list):
                    continue
                nums = [v for v in vals if card_spec._number(v) is not None]
                if not nums:
                    continue
                min_len = min(min_len, len(nums))
                trimmed_series.append({'name': s.get('name') or s.get('label') or '', 'values': nums})
            if not trimmed_series or min_len == 0:
                return None
            min_len = min(min_len, card_spec.MAX_CHART_POINTS)
            patched['labels'] = labels[:min_len]
            patched['series'] = [
                {'name': s['name'], 'values': s['values'][:min_len]}
                for s in trimmed_series
            ]
        elif isinstance(labels, list) and isinstance(patched.get('values'), list):
            nums = [v for v in patched['values'] if card_spec._number(v) is not None]
            min_len = min(len(labels), len(nums), card_spec.MAX_CHART_POINTS)
            if min_len == 0:
                return None
            patched['labels'] = labels[:min_len]
            patched['values'] = nums[:min_len]
    return card_spec._chart(patched, path, c)


def _partial_blocks(nodes: list[Any], depth: int = 0) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    checker = card_spec._Checker()
    for i, node in enumerate(nodes):
        if checker.count >= card_spec.MAX_ELEMENTS:
            break
        where = f'children[{i}]'
        if isinstance(node, str):
            if node.strip():
                blocks.append({'type': 'text', 'text': node.strip()[: card_spec.MAX_TEXT]})
            continue
        if not isinstance(node, dict):
            continue
        kind = card_spec._kind(node)
        if not kind:
            continue
        props = card_spec._props(node)
        if kind in ('card', 'section'):
            if depth >= 1:
                title = card_spec._text(props.get('title'))
                if title:
                    blocks.append({'type': 'text', 'text': f'**{title}**'})
                blocks.extend(_partial_blocks(card_spec._children(node), depth))
                continue
            inner = _partial_blocks(card_spec._children(node), depth + 1)
            title = card_spec._text(props.get('title'))
            if inner or title:
                section: dict[str, Any] = {'type': 'section', 'blocks': inner}
                if title:
                    section['title'] = title
                blocks.append(section)
            continue
        if kind == 'table':
            table = _partial_table(props, where, checker)
            if table:
                blocks.append(table)
            continue
        if kind == 'chart':
            chart = _partial_chart(props, where, checker)
            if chart:
                blocks.append(chart)
            continue
        # Delegate other valid blocks to spec._blocks with a fresh checker so
        # one incomplete sibling does not discard the rest of the card.
        local = card_spec._Checker()
        local.charts = checker.charts
        local.buttons = checker.buttons
        local.count = checker.count
        built = card_spec._blocks([node], 'children', local, depth)
        checker.charts = local.charts
        checker.buttons = local.buttons
        checker.count = local.count
        for b in built:
            if b['type'] == 'fields' and kind == 'field' and blocks and blocks[-1]['type'] == 'fields':
                blocks[-1]['items'].extend(b['items'])
            elif b['type'] == 'actions' and kind != 'actions' and blocks and blocks[-1]['type'] == 'actions':
                blocks[-1]['buttons'].extend(b['buttons'])
            else:
                blocks.append(b)
    return blocks


def _normalize_partial(spec: Any) -> dict[str, Any] | None:
    """Fallback lenient normalization when ``spec.normalize`` lacks ``strict=False``."""
    if not isinstance(spec, dict):
        return None
    try:
        return card_spec.normalize(spec)
    except card_spec.CardError:
        pass

    c = card_spec._Checker()
    root: dict[str, Any] | None = spec
    if 'elements' in spec and 'root' in spec:
        root = card_spec._unflatten(spec, c)
    if not isinstance(root, dict):
        return None
    if root.get('type') and card_spec._kind(root) and card_spec._kind(root) != 'card':
        root = {'type': 'Card', 'children': [root]}
    props = card_spec._props(root)
    title = card_spec._text(props.get('title'))
    subtitle = card_spec._text(props.get('subtitle') or props.get('description'), 300)
    kids = card_spec._children(root) or card_spec._expand_short(root, card_spec._Checker())
    blocks = _partial_blocks(kids, 0)
    if not title and not blocks:
        return None
    out: dict[str, Any] = {'id': '', 'title': title, 'subtitle': subtitle, 'blocks': blocks}
    if isinstance(spec.get('version'), int):
        out['version'] = spec['version']
    if isinstance(spec.get('state'), dict):
        out['state'] = spec['state']
    if isinstance(spec.get('derived'), dict):
        out['derived'] = spec['derived']
    return out


def lenient_normalize(card_dict: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize a partial card leniently, preferring ``normalize(..., strict=False)``."""
    if not isinstance(card_dict, dict):
        return None
    if _normalize_supports_strict():
        try:
            clean = card_spec.normalize(card_dict, strict=False)  # type: ignore[call-arg]
            if isinstance(clean, dict):
                return clean
        except card_spec.CardError:
            return None
        except Exception:
            logger.debug('Lenient normalize(strict=False) fell back to partial normalizer', exc_info=True)
    return _normalize_partial(card_dict)


@dataclass
class _CallBuffer:
    card_id: str
    buf: str = ''
    bytes_since_emit: int = 0
    last_emit_at: float | None = None
    last_snapshot: str | None = None
    overflowed: bool = False


class CardDeltaStream:
    """Accumulates partial ``show_card`` JSON deltas and emits throttled ``card_delta`` events."""

    def __init__(
        self,
        emit: Callable[[dict[str, Any]], Any],
        *,
        min_interval_s: float = DEFAULT_THROTTLE_INTERVAL_S,
        min_bytes: int = DEFAULT_THROTTLE_BYTES,
        clock: Callable[[], float] = time.monotonic,
        session_id: str | None = None,
    ) -> None:
        self._emit = emit
        self._min_interval_s = max(0.0, float(min_interval_s))
        self._min_bytes = max(1, int(min_bytes))
        self._clock = clock
        self._session_id = session_id
        self._buffers: dict[str, _CallBuffer] = {}
        self._pending_events: dict[str, dict[str, Any]] = {}
        self._worker_task: asyncio.Task[None] | None = None
        self._cancelled: bool = False

    async def _run_worker(self, first_awaitable: Any = None) -> None:
        try:
            if first_awaitable is not None:
                try:
                    await first_awaitable
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.debug('card_delta emit failed: %s', exc)
            while self._pending_events and not self._cancelled:
                tid = next(iter(self._pending_events))
                event = self._pending_events.pop(tid)
                try:
                    result = self._emit(event)
                    if inspect.isawaitable(result):
                        await result
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.debug('card_delta emit failed: %s', exc)
        finally:
            if first_awaitable is not None and inspect.iscoroutine(first_awaitable):
                try:
                    first_awaitable.close()
                except Exception:
                    pass

    def _ensure_worker(self, loop: asyncio.AbstractEventLoop, first_awaitable: Any = None) -> None:
        if self._worker_task is None or self._worker_task.done():
            task = loop.create_task(self._run_worker(first_awaitable=first_awaitable))
            self._worker_task = task

            def _done(done_task: asyncio.Task[None]) -> None:
                if self._worker_task is done_task:
                    self._worker_task = None
                if not done_task.cancelled():
                    exc = done_task.exception()
                    if exc is not None:
                        logger.debug('card_delta worker failed: %s', exc)

            task.add_done_callback(_done)

    def _dispatch(self, event: dict[str, Any]) -> None:
        if self._cancelled:
            return
        tid = str(event.get('tool_call_id') or '')
        worker_active = self._worker_task is not None and not self._worker_task.done()
        if worker_active or inspect.iscoroutinefunction(self._emit):
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            self._pending_events.pop(tid, None)
            self._pending_events[tid] = event
            self._ensure_worker(loop)
            return

        result = self._emit(event)
        if inspect.isawaitable(result):
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                if inspect.iscoroutine(result):
                    result.close()
                return
            self._ensure_worker(loop, first_awaitable=result)

    def clear_buffers(self) -> None:
        """Reset accumulated partial JSON buffers between LLM rounds."""
        self._buffers.clear()

    async def drain(self) -> None:
        """Await any scheduled async emit tasks before tool events or turn teardown."""
        while True:
            task = self._worker_task
            if task is None or task.done():
                if self._pending_events and not self._cancelled:
                    try:
                        loop = asyncio.get_running_loop()
                    except RuntimeError:
                        break
                    self._ensure_worker(loop)
                    task = self._worker_task
                else:
                    break
            if task is None:
                break
            try:
                await task
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug('card_delta drain failed', exc_info=True)
                break

    async def cancel(self) -> None:
        """Cancel pending delta emit tasks and drop unsent snapshots safely."""
        self._cancelled = True
        self._pending_events.clear()
        self._buffers.clear()
        task = self._worker_task
        self._worker_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except BaseException:
                pass

    def feed(self, tool_call_id: str, tool_name: str, delta: str) -> dict[str, Any] | None:
        """Ingest one argument delta fragment and emit ``card_delta`` when due."""
        if not is_streamable_ui_tool(tool_name):
            return None
        if not isinstance(delta, str) or not delta:
            return None

        tid = str(tool_call_id or '').strip() or 'card_call'
        state = self._buffers.get(tid)
        if state is None:
            state = _CallBuffer(card_id=_safe_card_id(tid))
            self._buffers[tid] = state
        if state.overflowed:
            return None

        delta_bytes = len(delta.encode('utf-8'))
        if len(state.buf) + len(delta) > MAX_PARTIAL_JSON_BYTES:
            state.overflowed = True
            return None
        candidate_buf = state.buf + delta
        if len(candidate_buf.encode('utf-8')) > MAX_PARTIAL_JSON_BYTES:
            state.overflowed = True
            return None

        state.buf = candidate_buf
        state.bytes_since_emit += delta_bytes

        now = self._clock()
        if state.last_emit_at is not None:
            elapsed = now - state.last_emit_at
            if elapsed < self._min_interval_s and state.bytes_since_emit < self._min_bytes:
                return None

        parsed_args = close_partial_json(state.buf)
        if not isinstance(parsed_args, dict):
            return None

        raw_card: Any = parsed_args.get('card') if 'card' in parsed_args else parsed_args
        if isinstance(raw_card, str):
            raw_card = close_partial_json(raw_card)
        if not isinstance(raw_card, dict) or not raw_card:
            return None

        clean = lenient_normalize(raw_card)
        if not isinstance(clean, dict):
            return None

        # Keep card id stable across streaming deltas so the UI updates in place
        # and snapshot deduplication works deterministically.
        explicit_id = raw_card.get('id')
        if isinstance(explicit_id, str) and explicit_id.strip():
            stable_id = explicit_id.strip()[:128]
        else:
            stable_id = state.card_id
        clean = {**clean, 'id': stable_id}

        snapshot = json.dumps(clean, sort_keys=True, separators=(',', ':'), default=str)
        if snapshot == state.last_snapshot:
            state.bytes_since_emit = 0
            return None

        state.last_snapshot = snapshot
        state.last_emit_at = now
        state.bytes_since_emit = 0

        event: dict[str, Any] = {
            'type': 'card_delta',
            'tool_call_id': tid,
            'card': clean,
            'complete': False,
        }
        if self._session_id:
            event['session_id'] = self._session_id

        self._dispatch(event)
        return event

    __call__ = feed


__all__ = [
    'CardDeltaStream',
    'DEFAULT_THROTTLE_BYTES',
    'DEFAULT_THROTTLE_INTERVAL_S',
    'MAX_PARTIAL_JSON_BYTES',
    'STREAMABLE_UI_TOOLS',
    'close_partial_json',
    'is_streamable_ui_tool',
    'lenient_normalize',
    'tool_arg_delta_sink',
]
