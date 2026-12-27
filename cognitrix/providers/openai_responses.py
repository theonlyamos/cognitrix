"""OpenAI API-key Responses API over persistent WebSocket with previous_response_id.

For official OpenAI API-key routes (``provider == 'openai'``, default or
``api.openai.com`` host — never ``chatgpt`` plan, Azure, OpenRouter, Ollama, or
custom proxies), tool-heavy sessions can stream over a persistent WebSocket to
``wss://api.openai.com/v1/responses`` and chain turns via ``previous_response_id``
so only new delta items (such as ``function_call_output``) are uploaded each step.

Safety & fallback guarantees:
- Prefix matching validates model, instructions, tools, and every prior message
  hash before chaining; compaction, history edits, or changes reset cleanly to
  a full-input request.
- WebSocket handshake failures, drops, or unsupported statuses transparently
  fall back to streaming HTTP ``client.responses.create(stream=True)``.
- Expired or rejected ``previous_response_id`` errors invalidate the chain and
  retry once with full input.
- If Responses itself fails before emitting output and a Chat Completions
  fallback is supplied, execution falls back seamlessly to Chat Completions.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sys
import threading
import time
import weakref
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from cognitrix.app_settings import get as app_setting
from cognitrix.errors import ExecutionControlError
from cognitrix.utils.llm_response import LLMResponse

logger = logging.getLogger('cognitrix.log')

DEFAULT_WS_URL = 'wss://api.openai.com/v1/responses'
DEFAULT_MAX_SESSIONS = 256
DEFAULT_SESSION_TTL_SECONDS = 30 * 60.0
DEFAULT_WS_MAX_CONNECTIONS = 64
DEFAULT_WS_IDLE_TTL_SECONDS = 300.0
DEFAULT_WS_MAX_SIZE = 16 * 1024 * 1024
DEFAULT_WS_SEND_TIMEOUT_SECONDS = 30.0
DEFAULT_WS_RECV_TIMEOUT_SECONDS = 180.0

# Optional parameters rejected by a given (normalized_base_url, model_lower, param)
# combination (e.g. 'service_tier', 'verbosity'), cached so subsequent turns
# omit them without burning a round-trip or tearing down the WebSocket.
_UNSUPPORTED_PARAMS: set[tuple[str, str, str]] = set()

# Explicit per-turn session key override for Responses chaining (used by
# sessions/callers/tests; falls back to live_session / execution context).
turn_responses_session_key: ContextVar[str | None] = ContextVar(
    'turn_responses_session_key', default=None
)


def enabled() -> bool:
    """True when OpenAI API-key Responses WebSocket mode is enabled."""
    raw = str(app_setting('COGNITRIX_OPENAI_RESPONSES_WS', 'true') or '').strip().lower()
    return raw not in ('0', 'false', 'no', 'off')


def can_use_responses(llm: Any) -> bool:
    """True when ``llm`` targets the official OpenAI API with an API key.

    Strictly excludes the ChatGPT plan provider (``chatgpt``), Azure,
    OpenRouter, Ollama, Helicone-proxied routes, side jobs, and custom URLs.
    """
    if not enabled() or llm is None:
        return False
    if str(getattr(llm, 'provider', '') or '').strip().lower() != 'openai':
        return False
    if getattr(llm, 'side_for', ''):
        return False
    extra_body = getattr(llm, 'extra_body', None)
    if extra_body:
        if not isinstance(extra_body, dict):
            return False
        if any(k != 'prompt_cache_key' for k in extra_body):
            return False
    api_key = str(getattr(llm, 'api_key', '') or '').strip()
    if not api_key or api_key == 'chatgpt-plan':
        return False
    from cognitrix.providers import base

    if base.helicone_base_for(llm):
        return False
    base_url = str(getattr(llm, 'base_url', '') or '').strip()
    if not base_url:
        return True
    return base._is_official_openai_api(llm)


def ws_url_for(llm: Any) -> str:
    """WebSocket Responses endpoint for an official OpenAI API ``llm``."""
    base_url = str(getattr(llm, 'base_url', '') or '').strip()
    if not base_url:
        return DEFAULT_WS_URL
    parsed = urlsplit(base_url)
    host = (parsed.hostname or 'api.openai.com').lower()
    return f'wss://{host}/v1/responses'


def active_session_key(llm: Any = None) -> str | None:
    """Resolve the active session key for Responses chaining, or None."""
    explicit = turn_responses_session_key.get()
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    if llm is not None and getattr(llm, 'side_for', ''):
        return None
    from cognitrix import usage as usage_log

    owner = usage_log.current_owner()
    if owner is not None and not str(owner.get('agent_id') or '').strip():
        # Explicit agent-less side call must never share an outer chat's chain.
        return None

    sessions_mod = sys.modules.get('cognitrix.sessions.base')
    live_var = getattr(sessions_mod, 'live_session', None)
    live = live_var.get() if live_var is not None else None
    if live is not None:
        sid = str(getattr(live, 'id', '') or '').strip()
        if sid:
            return sid

    tools_mod = sys.modules.get('cognitrix.tools.utils')
    ctx_fn = getattr(tools_mod, 'current_execution_context', None)
    if callable(ctx_fn):
        try:
            ctx = ctx_fn()
        except Exception:
            ctx = None
        if ctx is not None:
            sid = str(getattr(ctx, 'session_id', '') or '').strip()
            if sid:
                return sid
    return None


# --- hashing & message conversion --------------------------------------------

def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8', 'replace')).hexdigest()


def hash_message(message: dict[str, Any]) -> str:
    return _sha256(json.dumps(message, sort_keys=True, separators=(',', ':'), default=str))


def hash_text(text: str) -> str:
    return _sha256(text or '')


def hash_tools(tools: list[dict[str, Any]] | None) -> str:
    return _sha256(json.dumps(tools or [], sort_keys=True, separators=(',', ':'), default=str))


def _text(content: Any) -> str:
    if content is None:
        return ''
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for part in content if isinstance(content, list) else [content]:
        if isinstance(part, str):
            parts.append(part)
        elif isinstance(part, dict) and part.get('type') == 'text':
            parts.append(str(part.get('text') or ''))
    return '\n'.join(p for p in parts if p)


def _assistant_text_hash(content: Any) -> str:
    from cognitrix.providers.base import strip_thinking

    text = strip_thinking(_text(content)).strip()
    return hash_text(text)


def _input_parts(content: Any) -> list[dict[str, Any]]:
    if content is None:
        return []
    if isinstance(content, str):
        return [{'type': 'input_text', 'text': content}] if content.strip() else []
    parts: list[dict[str, Any]] = []
    for part in content if isinstance(content, list) else [content]:
        if isinstance(part, str):
            if part.strip():
                parts.append({'type': 'input_text', 'text': part})
        elif isinstance(part, dict):
            if part.get('type') == 'text' and str(part.get('text') or '').strip():
                parts.append({'type': 'input_text', 'text': str(part['text'])})
            elif part.get('type') == 'image_url':
                image = part.get('image_url')
                url = image.get('url', '') if isinstance(image, dict) else str(image or '')
                if url:
                    parts.append({'type': 'input_image', 'image_url': url, 'detail': 'auto'})
    return parts


def convert_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Convert OpenAI Chat Completions tool specs to flat Responses function tools."""
    converted: list[dict[str, Any]] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        if tool.get('type') == 'function' and 'function' in tool:
            fn = tool.get('function') or {}
            if not fn.get('name'):
                continue
            converted.append({
                'type': 'function',
                'name': fn['name'],
                'description': fn.get('description') or '',
                'parameters': fn.get('parameters') or {'type': 'object', 'properties': {}},
            })
        elif tool.get('type') == 'function' and tool.get('name'):
            converted.append({
                'type': 'function',
                'name': tool['name'],
                'description': tool.get('description') or '',
                'parameters': tool.get('parameters') or {'type': 'object', 'properties': {}},
            })
    return converted


def split_instructions_and_messages(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """Separate leading system messages into ``instructions`` and return the rest."""
    instructions: list[str] = []
    conv: list[dict[str, Any]] = []
    started = False
    for msg in messages:
        role = msg.get('role', 'user')
        if role == 'system' and not started:
            text = _text(msg.get('content'))
            if text:
                instructions.append(text)
            continue
        started = True
        conv.append(msg)
    return '\n\n'.join(instructions), conv


def convert_messages_to_items(
    messages: list[dict[str, Any]],
    *,
    with_tools: bool,
    initial_waiting: Sequence[str] = (),
    ensure_trailing_input: bool = True,
) -> list[dict[str, Any]]:
    """Convert non-leading-system OpenAI messages into Responses API input items.

    When building delta input for ``previous_response_id``, ``initial_waiting``
    seeds the call IDs emitted by the previous response so incoming ``role='tool'``
    messages serialize cleanly as ``function_call_output`` items.
    """
    items: list[dict[str, Any]] = []
    waiting: list[str] = list(initial_waiting)

    def close_waiting() -> None:
        for call_id in waiting:
            items.append({
                'type': 'function_call_output',
                'call_id': call_id,
                'output': '(no result was recorded)',
            })
        waiting.clear()

    for msg in messages:
        role = msg.get('role', 'user')
        content = msg.get('content')
        if role == 'system':
            text = _text(content)
            if not text:
                continue
            close_waiting()
            items.append({
                'type': 'message',
                'role': 'developer',
                'content': [{'type': 'input_text', 'text': text}],
            })
            continue
        if role == 'tool':
            call_id = str(msg.get('tool_call_id') or '')
            output = _text(content) or '(no output)'
            if with_tools and call_id and call_id in waiting:
                waiting.remove(call_id)
                items.append({
                    'type': 'function_call_output',
                    'call_id': call_id,
                    'output': output,
                })
            else:
                close_waiting()
                items.append({
                    'type': 'message',
                    'role': 'user',
                    'content': [{'type': 'input_text', 'text': f'[Tool result]\n{output}'}],
                })
            continue
        if role == 'assistant':
            close_waiting()
            text = _text(content)
            calls = msg.get('tool_calls') or []
            if text.strip():
                items.append({
                    'type': 'message',
                    'role': 'assistant',
                    'content': [{'type': 'output_text', 'text': text}],
                })
            for i, call in enumerate(calls):
                fn = call.get('function') or {}
                name = str(fn.get('name') or 'tool')
                arguments = fn.get('arguments') or '{}'
                if not isinstance(arguments, str):
                    arguments = json.dumps(arguments)
                call_id = str(call.get('id') or f'call_{i}')
                if with_tools:
                    items.append({
                        'type': 'function_call',
                        'call_id': call_id,
                        'name': name,
                        'arguments': arguments,
                    })
                    waiting.append(call_id)
                else:
                    items.append({
                        'type': 'message',
                        'role': 'assistant',
                        'content': [{'type': 'output_text', 'text': f'[Called {name} with {arguments}]'}],
                    })
            continue
        close_waiting()
        parts = _input_parts(content)
        if parts:
            items.append({'type': 'message', 'role': 'user', 'content': parts})

    close_waiting()
    if ensure_trailing_input and (not items or items[-1].get('role') == 'assistant'):
        items.append({
            'type': 'message',
            'role': 'user',
            'content': [{'type': 'input_text', 'text': 'Continue.'}],
        })
    return items


# --- session chain store ------------------------------------------------------

@dataclass
class SessionChainState:
    last_response_id: str
    sent_message_count: int
    sent_prefix_hashes: tuple[str, ...]
    model: str
    instructions_hash: str
    tools_hash: str
    updated_at: float
    last_assistant_text_hash: str = ''
    pending_call_ids: tuple[str, ...] = ()


class ResponsesSessionStore:
    """Bounded LRU + TTL store tracking ``previous_response_id`` chains per session."""

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_MAX_SESSIONS,
        ttl_seconds: float = DEFAULT_SESSION_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_entries = max(1, int(max_entries))
        self.ttl_seconds = float(ttl_seconds)
        self._clock = clock
        self._lock = threading.RLock()
        self._entries: OrderedDict[str, SessionChainState] = OrderedDict()

    def _prune_locked(self, now: float) -> None:
        expired = [
            key for key, entry in self._entries.items()
            if (now - entry.updated_at) > self.ttl_seconds
        ]
        for key in expired:
            self._entries.pop(key, None)

    def get(self, session_key: str) -> SessionChainState | None:
        if not session_key:
            return None
        with self._lock:
            now = self._clock()
            entry = self._entries.get(session_key)
            if entry is None:
                return None
            if (now - entry.updated_at) > self.ttl_seconds:
                self._entries.pop(session_key, None)
                return None
            self._entries.move_to_end(session_key)
            return entry

    def record(
        self,
        session_key: str,
        *,
        response_id: str,
        conv_messages: list[dict[str, Any]],
        model: str,
        instructions_hash: str,
        tools_hash: str,
        assistant_text: str = '',
        pending_call_ids: Sequence[str] = (),
    ) -> SessionChainState | None:
        if not session_key or not response_id:
            return None
        now = self._clock()
        state = SessionChainState(
            last_response_id=response_id,
            sent_message_count=len(conv_messages),
            sent_prefix_hashes=tuple(hash_message(m) for m in conv_messages),
            model=model,
            instructions_hash=instructions_hash,
            tools_hash=tools_hash,
            updated_at=now,
            last_assistant_text_hash=_assistant_text_hash(assistant_text),
            pending_call_ids=tuple(str(cid) for cid in pending_call_ids if cid),
        )
        with self._lock:
            self._prune_locked(now)
            self._entries[session_key] = state
            self._entries.move_to_end(session_key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)
        return state

    def invalidate(self, session_key: str) -> None:
        if not session_key:
            return
        with self._lock:
            self._entries.pop(session_key, None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            self._prune_locked(self._clock())
            return len(self._entries)

    def plan_request(
        self,
        session_key: str,
        messages: list[dict[str, Any]],
        *,
        model: str,
        tools: list[dict[str, Any]] | None,
    ) -> tuple[str | None, str, list[dict[str, Any]], list[dict[str, Any]], str, str]:
        """Compute ``(previous_response_id, instructions, input_items, conv_messages, instructions_hash, tools_hash)``.

        Sends only delta items with ``previous_response_id`` when the prefix,
        model, instructions, and tools match the stored chain; otherwise resets
        the chain and returns the full input items.
        """
        instructions, conv_messages = split_instructions_and_messages(messages)
        converted_tools = convert_tools(tools)
        instructions_hash = hash_text(instructions)
        tools_hash = hash_tools(converted_tools)
        with_tools = bool(converted_tools)

        state = self.get(session_key)
        if state is not None and self._matches_chain(
            state, conv_messages, model=model, instructions_hash=instructions_hash, tools_hash=tools_hash,
        ):
            delta_messages = conv_messages[state.sent_message_count:]
            to_send = self._strip_previous_assistant_echo(state, delta_messages)
            if to_send is not None:
                delta_items = convert_messages_to_items(
                    to_send,
                    with_tools=with_tools,
                    initial_waiting=state.pending_call_ids,
                    ensure_trailing_input=False,
                )
                if delta_items:
                    return (
                        state.last_response_id,
                        instructions,
                        delta_items,
                        conv_messages,
                        instructions_hash,
                        tools_hash,
                    )
            # History diverged, assistant reply was edited, or no delta remained.
            self.invalidate(session_key)
        elif state is not None:
            self.invalidate(session_key)

        full_items = convert_messages_to_items(conv_messages, with_tools=with_tools)
        return None, instructions, full_items, conv_messages, instructions_hash, tools_hash

    @staticmethod
    def _matches_chain(
        state: SessionChainState,
        conv_messages: list[dict[str, Any]],
        *,
        model: str,
        instructions_hash: str,
        tools_hash: str,
    ) -> bool:
        if not state.last_response_id:
            return False
        if state.model != model:
            return False
        if state.instructions_hash != instructions_hash:
            return False
        if state.tools_hash != tools_hash:
            return False
        if len(conv_messages) <= state.sent_message_count:
            return False
        prefix_hashes = tuple(hash_message(m) for m in conv_messages[:state.sent_message_count])
        return prefix_hashes == state.sent_prefix_hashes

    @staticmethod
    def _strip_previous_assistant_echo(
        state: SessionChainState,
        delta_messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]] | None:
        """Drop the leading assistant turn already stored in ``last_response_id``.

        Returns None if the assistant message does not match what the previous
        response produced (e.g., history was edited), signaling a chain reset.
        """
        if not delta_messages:
            return None
        first = delta_messages[0]
        if first.get('role') != 'assistant':
            # Caller passed only new delta messages (e.g. tool outputs or user
            # turn without echoing the prior assistant turn).
            return delta_messages
        calls = first.get('tool_calls') or []
        call_ids = tuple(str(c.get('id') or f'call_{i}') for i, c in enumerate(calls))
        if state.pending_call_ids:
            if call_ids != state.pending_call_ids:
                return None
        else:
            if call_ids:
                return None
            if state.last_assistant_text_hash and _assistant_text_hash(first.get('content')) != state.last_assistant_text_hash:
                return None
        return delta_messages[1:]


# --- persistent WebSocket pool ------------------------------------------------

def _ws_is_open(ws: Any) -> bool:
    if ws is None:
        return False
    state = getattr(ws, 'state', None)
    if state is not None:
        name = getattr(state, 'name', None)
        if isinstance(name, str):
            return name == 'OPEN'
    closed = getattr(ws, 'closed', None)
    if isinstance(closed, bool):
        return not closed
    is_open = getattr(ws, 'open', None)
    if isinstance(is_open, bool):
        return is_open
    return True


async def _close_ws(ws: Any) -> None:
    if ws is None:
        return
    closer = getattr(ws, 'close', None)
    if callable(closer):
        try:
            res = closer()
            if asyncio.iscoroutine(res) or hasattr(res, '__await__'):
                await res
        except Exception:
            pass


async def _default_ws_connect(url: str, *, additional_headers: dict[str, str], **kwargs: Any) -> Any:
    import websockets

    return await websockets.connect(url, additional_headers=additional_headers, **kwargs)


class ResponsesWebSocketPool:
    """Pool of persistent OpenAI Responses WebSocket connections with per-session locks."""

    def __init__(
        self,
        *,
        max_connections: int = DEFAULT_WS_MAX_CONNECTIONS,
        idle_ttl_seconds: float = DEFAULT_WS_IDLE_TTL_SECONDS,
        connect_fn: Callable[..., Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_connections = max(1, int(max_connections))
        self.idle_ttl_seconds = float(idle_ttl_seconds)
        self._connect_fn = connect_fn
        self._clock = clock
        # (session_key, ws_url, auth_digest) -> (loop, ws, last_used)
        self._connections: OrderedDict[tuple[str, str, str], tuple[Any, Any, float]] = OrderedDict()
        # id(ws) -> active checkout count (in-use sockets are never evicted)
        self._in_use: dict[int, int] = {}
        # (loop, session_key) -> asyncio.Lock (weakly held so unused sessions do not leak)
        self._locks: weakref.WeakValueDictionary[tuple[Any, str], asyncio.Lock] = weakref.WeakValueDictionary()

    @staticmethod
    def _auth_digest(api_key: str, extra_headers: dict[str, str] | None) -> str:
        header_items = tuple(
            sorted(
                (str(k).lower(), str(v))
                for k, v in (extra_headers or {}).items()
                if str(k).lower() != 'authorization'
            )
        )
        payload = json.dumps([api_key, header_items], separators=(',', ':'))
        return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:16]

    def session_lock(self, session_key: str) -> asyncio.Lock:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        for old in [k for k in list(self._locks.keys()) if k[0] is not None and k[0].is_closed()]:
            self._locks.pop(old, None)
        key = (loop, session_key)
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def is_in_use(self, ws: Any) -> bool:
        return self._in_use.get(id(ws), 0) > 0

    async def acquire(
        self,
        session_key: str,
        ws_url: str,
        api_key: str,
        extra_headers: dict[str, str] | None = None,
    ) -> Any:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        now = self._clock()
        auth_digest = self._auth_digest(api_key, extra_headers)
        pool_key = (session_key, ws_url, auth_digest)

        # Drop idle sockets bound to closed loops, expired by TTL, closed, or
        # superseded auth/URL for this session. Active in-use sockets are never evicted.
        for key in list(self._connections):
            conn_loop, conn_ws, last_used = self._connections[key]
            stale_loop = conn_loop is not None and conn_loop.is_closed()
            if not stale_loop and self._in_use.get(id(conn_ws), 0) > 0:
                continue
            expired = (now - last_used) > self.idle_ttl_seconds
            wrong_session_target = key[0] == session_key and key != pool_key
            if stale_loop or expired or wrong_session_target or not _ws_is_open(conn_ws):
                self._connections.pop(key, None)
                self._in_use.pop(id(conn_ws), None)
                if conn_loop is loop:
                    await _close_ws(conn_ws)

        cached = self._connections.get(pool_key)
        if cached is not None:
            conn_loop, conn_ws, _last_used = cached
            if conn_loop is loop and _ws_is_open(conn_ws):
                self._connections[pool_key] = (loop, conn_ws, now)
                self._connections.move_to_end(pool_key)
                self._in_use[id(conn_ws)] = self._in_use.get(id(conn_ws), 0) + 1
                return conn_ws
            self._connections.pop(pool_key, None)
            self._in_use.pop(id(conn_ws), None)
            if conn_loop is loop:
                await _close_ws(conn_ws)

        headers = {
            str(k): str(v)
            for k, v in (extra_headers or {}).items()
            if str(k).lower() != 'authorization'
        }
        headers['Authorization'] = f'Bearer {api_key}'
        connect = self._connect_fn or _default_ws_connect
        ws = await connect(
            ws_url,
            additional_headers=headers,
            open_timeout=15,
            ping_interval=20,
            ping_timeout=20,
            max_size=DEFAULT_WS_MAX_SIZE,
        )
        self._connections[pool_key] = (loop, ws, now)
        self._connections.move_to_end(pool_key)
        self._in_use[id(ws)] = self._in_use.get(id(ws), 0) + 1
        if len(self._connections) > self.max_connections:
            for ev_key in list(self._connections):
                if len(self._connections) <= self.max_connections:
                    break
                if ev_key == pool_key:
                    continue
                ev_loop, ev_ws, _ev_used = self._connections[ev_key]
                if self._in_use.get(id(ev_ws), 0) > 0:
                    continue
                self._connections.pop(ev_key, None)
                self._in_use.pop(id(ev_ws), None)
                if ev_loop is loop:
                    await _close_ws(ev_ws)
        return ws

    def release(self, session_key: str, ws: Any) -> None:
        if ws is None:
            return
        ws_id = id(ws)
        count = self._in_use.get(ws_id, 0)
        if count <= 1:
            self._in_use.pop(ws_id, None)
        else:
            self._in_use[ws_id] = count - 1
        self.touch(session_key, ws)

    def touch(self, session_key: str, ws: Any) -> None:
        now = self._clock()
        for key, (conn_loop, conn_ws, _last_used) in list(self._connections.items()):
            if key[0] == session_key and conn_ws is ws:
                self._connections[key] = (conn_loop, conn_ws, now)
                self._connections.move_to_end(key)
                return

    async def discard(self, session_key: str, ws: Any = None) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        to_close = []
        matched_explicit = False
        for key in list(self._connections):
            if key[0] != session_key:
                continue
            conn_loop, conn_ws, _last = self._connections[key]
            if ws is None or conn_ws is ws:
                if conn_ws is ws:
                    matched_explicit = True
                self._connections.pop(key, None)
                self._in_use.pop(id(conn_ws), None)
                if conn_loop is loop or conn_loop is None:
                    to_close.append(conn_ws)
        if ws is not None:
            self._in_use.pop(id(ws), None)
            if not matched_explicit and ws not in to_close:
                to_close.append(ws)
        for sock in to_close:
            await _close_ws(sock)

    async def close_session(self, session_key: str) -> None:
        await self.discard(session_key, ws=None)
        for key in list(self._locks.keys()):
            if key[1] == session_key:
                lock = self._locks.get(key)
                if lock is None or not lock.locked():
                    self._locks.pop(key, None)

    async def close_all(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        sockets = [
            ws
            for conn_loop, ws, _last in self._connections.values()
            if conn_loop is loop or conn_loop is None
        ]
        self._connections.clear()
        self._in_use.clear()
        self._locks.clear()
        for sock in sockets:
            await _close_ws(sock)


_default_store = ResponsesSessionStore()
_default_pool = ResponsesWebSocketPool()


def get_session_store() -> ResponsesSessionStore:
    return _default_store


def get_ws_pool() -> ResponsesWebSocketPool:
    return _default_pool


async def close_default_pool() -> None:
    await _default_pool.close_all()


# --- request building & response parsing --------------------------------------

_EFFORTS = {
    'none': 'none', 'minimal': 'minimal', 'low': 'low', 'medium': 'medium',
    'high': 'high', 'xhigh': 'xhigh', 'max': 'xhigh',
}


def _text_format(response_format: Any) -> dict[str, Any] | None:
    if not isinstance(response_format, dict):
        return None
    kind = response_format.get('type')
    if kind == 'json_object':
        return {'type': 'json_object'}
    if kind == 'json_schema':
        schema = response_format.get('json_schema') or {}
        fmt: dict[str, Any] = {
            'type': 'json_schema',
            'name': schema.get('name') or 'response',
            'schema': schema.get('schema') or {},
        }
        if 'strict' in schema:
            fmt['strict'] = bool(schema['strict'])
        return fmt
    return None


def _param_cache_key(llm: Any, model: str, param: str) -> tuple[str, str, str]:
    base_url = str(getattr(llm, 'base_url', '') or '').strip().rstrip('/').lower() or 'https://api.openai.com/v1'
    return (base_url, str(model or '').strip().lower(), param)


def build_request_params(
    llm: Any,
    input_items: list[dict[str, Any]],
    *,
    instructions: str = '',
    tools: list[dict[str, Any]] | None = None,
    effort: str = '',
    response_format: Any = None,
    previous_response_id: str | None = None,
    stream: bool = False,
) -> dict[str, Any]:
    """Build an OpenAI API-key Responses request payload."""
    from cognitrix.providers import base

    model = base._current_model(llm.provider, llm.model)
    params: dict[str, Any] = {
        'model': model,
        'input': input_items,
        'store': True,
    }
    if stream:
        params['stream'] = True
    if instructions:
        params['instructions'] = instructions
    converted_tools = convert_tools(tools)
    if converted_tools:
        params['tools'] = converted_tools
    if previous_response_id:
        params['previous_response_id'] = previous_response_id
    if getattr(llm, 'max_tokens', 0):
        params['max_output_tokens'] = max(base.output_token_limit(llm), 16)

    is_reasoning = base._is_openai_reasoning_model(model)
    mapped_effort = _EFFORTS.get(effort)
    if is_reasoning:
        reasoning: dict[str, Any] = {'summary': 'auto'}
        if mapped_effort:
            reasoning['effort'] = mapped_effort
        params['reasoning'] = reasoning
    elif getattr(llm, 'temperature', None) is not None:
        params['temperature'] = llm.temperature

    text_cfg: dict[str, Any] = {}
    fmt = _text_format(response_format)
    if fmt:
        text_cfg['format'] = fmt
    verbosity = base.resolve_text_verbosity(llm)
    if (
        verbosity
        and base._supports_openai_verbosity(model)
        and _param_cache_key(llm, model, 'verbosity') not in _UNSUPPORTED_PARAMS
    ):
        text_cfg['verbosity'] = verbosity
    if text_cfg:
        params['text'] = text_cfg

    tier = base.openai_api_service_tier(llm)
    if tier and _param_cache_key(llm, model, 'service_tier') not in _UNSUPPORTED_PARAMS:
        params['service_tier'] = tier

    extra = llm.extra_body if isinstance(getattr(llm, 'extra_body', None), dict) else {}
    if 'prompt_cache_key' in extra:
        explicit = extra['prompt_cache_key']
        if isinstance(explicit, str) and explicit.strip():
            cleaned = explicit.strip()
            if len(cleaned) <= base._PROMPT_CACHE_KEY_MAX:
                params['prompt_cache_key'] = cleaned
    else:
        cache_key = base.prompt_cache_key_for(llm)
        if cache_key:
            params['prompt_cache_key'] = cache_key

    return params


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _usage_counts(raw: Any) -> dict[str, int]:
    details = _field(raw, 'input_tokens_details')
    cached = _field(details, 'cached_tokens', 0) if details is not None else 0
    counts = {
        'prompt_tokens': int(_field(raw, 'input_tokens', 0) or 0),
        'completion_tokens': int(_field(raw, 'output_tokens', 0) or 0),
    }
    if cached:
        counts['cached_tokens'] = int(cached)
    return counts


def _is_previous_response_error(code: str, message: str, status: int | None = None) -> bool:
    code_l = (code or '').strip().lower()
    msg_l = (message or '').strip().lower()
    if code_l in ('previous_response_not_found', 'item_not_found'):
        return True
    if 'previous_response_id' in msg_l or 'previous response' in msg_l:
        return True
    return bool(status in (400, 404) and 'not found' in msg_l and 'response' in msg_l)


def _error_parts_from_exc(exc: BaseException) -> tuple[int | None, str, str]:
    status = getattr(exc, 'status_code', None)
    if status is None:
        status = getattr(getattr(exc, 'response', None), 'status_code', None)
    body = getattr(exc, 'body', None)
    code = ''
    detail = ''
    if isinstance(body, dict):
        err = body.get('error') if isinstance(body.get('error'), dict) else body
        code = str(err.get('code') or '')
        detail = str(err.get('message') or err.get('detail') or err.get('param') or '')
    elif isinstance(body, str) and body.strip():
        detail = body.strip()
    if not detail:
        detail = str(exc or '').strip()
    return status, code, detail


def _finalize_calls(calls: list[dict[str, Any]], truncated: bool) -> list[dict[str, Any]]:
    from cognitrix.providers.base import _malformed_arguments_error

    parsed: list[dict[str, Any]] = []
    for call in calls:
        if not call['name']:
            continue
        raw = call['arguments']
        item: dict[str, Any] = {
            'name': call['name'],
            'arguments': {},
            'tool_call_id': call['tool_call_id'],
        }
        try:
            args = json.loads(raw) if isinstance(raw, str) else raw
            if not isinstance(args, dict):
                raise ValueError('arguments are not an object')
            item['arguments'] = args
        except ValueError:
            item['arguments_error'] = _malformed_arguments_error(call['name'], raw, truncated)
        parsed.append(item)
    return parsed


class _ResponsesEventError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        status: int | None = None,
        param: str = '',
    ) -> None:
        super().__init__(message or code or 'OpenAI Responses error')
        self.code = code
        self.message = message
        self.status_code = status
        self.param = param


def _event_error_mentions(exc: _ResponsesEventError, needle: str) -> bool:
    needle_l = needle.lower()
    return (
        needle_l in (exc.message or '').lower()
        or needle_l in (exc.code or '').lower()
        or needle_l in (exc.param or '').lower()
    )


class _EventAccumulator:
    """Shared streaming event processor for both WebSocket and HTTP SSE events."""

    def __init__(self, timer: Any) -> None:
        self.timer = timer
        self.response = LLMResponse()
        self.calls: list[dict[str, Any]] = []
        self._pending_calls: dict[str, dict[str, str]] = {}
        self._pending_calls_by_index: dict[int, dict[str, str]] = {}
        self.in_reasoning = False
        self.finish_reason: str | None = None
        self.completed = False
        self.response_id: str = ''
        self.emitted_any = False

    def handle(self, event: Any) -> tuple[bool, bool]:
        """Process one Responses event.

        Returns ``(should_yield, is_terminal)``. Raises ``_ResponsesEventError``
        on ``response.failed`` or ``error`` events.
        """
        self.timer.event()
        kind = str(_field(event, 'type', '') or '')

        if kind == 'response.created':
            resp = _field(event, 'response')
            rid = _field(resp, 'id')
            if isinstance(rid, str) and rid:
                self.response_id = rid
            self.timer.tier(_field(resp, 'service_tier'))
            return False, False

        if kind in ('response.reasoning_summary_text.delta', 'response.reasoning_text.delta'):
            delta = _field(event, 'delta', '') or ''
            if delta:
                self.response.add_reasoning_chunk(delta)
                self.response.current_chunk = delta if self.in_reasoning else '<think>' + delta
                self.in_reasoning = True
                self.emitted_any = True
                return True, False
            return False, False

        if kind == 'response.output_text.delta':
            delta = _field(event, 'delta', '') or ''
            if delta:
                self.timer.text()
                self.response.add_chunk(delta)
                self.response.current_chunk = ('\n</think>\n' + delta) if self.in_reasoning else delta
                self.in_reasoning = False
                self.emitted_any = True
                return True, False
            return False, False

        if kind == 'response.output_item.added':
            item = _field(event, 'item')
            if _field(item, 'type') == 'function_call':
                item_id = str(_field(item, 'id') or '')
                call_id = str(_field(item, 'call_id') or item_id or '')
                name = str(_field(item, 'name') or '')
                out_idx = _field(event, 'output_index')
                meta = {'call_id': call_id, 'name': name}
                if item_id:
                    self._pending_calls[item_id] = meta
                if isinstance(out_idx, int):
                    self._pending_calls_by_index[out_idx] = meta
                self.response.end_reasoning()
                if self.in_reasoning:
                    self.response.current_chunk = '\n</think>\n'
                    self.in_reasoning = False
                    self.emitted_any = True
                    return True, False
            return False, False

        if kind == 'response.function_call_arguments.delta':
            delta = _field(event, 'delta', '') or ''
            if delta:
                try:
                    from cognitrix.cards.stream import is_streamable_ui_tool, tool_arg_delta_sink

                    sink = tool_arg_delta_sink.get()
                    if sink is not None:
                        item_id = str(_field(event, 'item_id') or '')
                        out_idx = _field(event, 'output_index')
                        meta = self._pending_calls.get(item_id) if item_id else None
                        if meta is None and isinstance(out_idx, int):
                            meta = self._pending_calls_by_index.get(out_idx)
                        if meta and is_streamable_ui_tool(meta.get('name')):
                            tid = meta.get('call_id') or item_id or (
                                f'call_{out_idx}' if isinstance(out_idx, int) else 'call_0'
                            )
                            sink(str(tid), str(meta['name']), str(delta))
                except Exception:
                    logger.debug('Card delta sink error ignored', exc_info=True)
            return False, False

        if kind == 'response.output_item.done':
            item = _field(event, 'item')
            if _field(item, 'type') == 'function_call':
                item_id = str(_field(item, 'id') or '')
                if item_id:
                    self._pending_calls.pop(item_id, None)
                self.calls.append({
                    'name': str(_field(item, 'name', '') or ''),
                    'arguments': _field(item, 'arguments', '') or '{}',
                    'tool_call_id': _field(item, 'call_id') or _field(item, 'id'),
                })
            return False, False

        if kind in ('response.completed', 'response.incomplete'):
            self.completed = kind == 'response.completed'
            resp = _field(event, 'response')
            rid = _field(resp, 'id')
            if isinstance(rid, str) and rid:
                self.response_id = rid
            self.timer.tier(_field(resp, 'service_tier'))
            raw_usage = _field(resp, 'usage')
            if raw_usage is not None:
                self.response.usage = _usage_counts(raw_usage)
            if kind == 'response.incomplete':
                reason = _field(_field(resp, 'incomplete_details'), 'reason', '')
                self.finish_reason = 'length' if reason == 'max_output_tokens' else 'content_filter'
            return False, True

        if kind == 'response.failed':
            resp = _field(event, 'response')
            err = _field(resp, 'error')
            raise _ResponsesEventError(
                str(_field(err, 'code', '') or ''),
                str(_field(err, 'message', '') or 'The OpenAI response failed.'),
                _field(err, 'status'),
                str(_field(err, 'param', '') or ''),
            )

        if kind == 'error':
            err = _field(event, 'error') or event
            raise _ResponsesEventError(
                str(_field(err, 'code', '') or _field(event, 'code', '') or ''),
                str(_field(err, 'message', '') or _field(event, 'message', '') or 'OpenAI WebSocket error.'),
                _field(event, 'status') or _field(err, 'status'),
                str(_field(err, 'param', '') or _field(event, 'param', '') or ''),
            )

        return False, False

    def finalize(self) -> LLMResponse:
        truncated = self.finish_reason == 'length'
        parsed = _finalize_calls(self.calls, truncated)
        if parsed:
            self.response.tool_calls = parsed
        self.response.finish_reason = self.finish_reason or ('tool_calls' if parsed else 'stop')
        self.timer.record(self.response, self.response.usage)
        self.response.current_chunk = '\n</think>\n' if self.in_reasoning else ''
        return self.response


# --- streaming & non-streaming entrypoints ------------------------------------

async def stream(
    llm: Any,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    client: Any,
    *,
    session_key: str,
    effort: str = '',
    response_format: Any = None,
    fallback: Callable[[], AsyncIterator[LLMResponse]] | None = None,
    store: ResponsesSessionStore | None = None,
    pool: ResponsesWebSocketPool | None = None,
) -> AsyncIterator[LLMResponse]:
    """Stream an OpenAI API-key turn via Responses WS -> HTTP Responses -> optional fallback."""
    from cognitrix.providers import backup, base
    from cognitrix.tasks.accounting import current_task_accounting

    store = store if store is not None else _default_store
    pool = pool if pool is not None else _default_pool
    model = base._current_model(llm.provider, llm.model)
    timer = base.StreamTimer(provider=str(getattr(llm, 'provider', '') or 'openai'), model=model)
    accounting = current_task_accounting()

    async with pool.session_lock(session_key):
        (
            prev_id,
            instructions,
            input_items,
            conv_messages,
            instructions_hash,
            tools_hash,
        ) = store.plan_request(session_key, messages, model=model, tools=tools)
        converted_tools = convert_tools(tools)

        use_ws = True
        retried_full = False
        stripped_tier = False
        stripped_verbosity = False
        needs_retry_reservation = False
        retry_max_output_tokens: int | None = None
        http_transient_attempt = 0
        active_ws: Any = None
        ws_acquired = False
        ws_in_flight = False
        ws_sent = False
        acc = _EventAccumulator(timer)

        def _make_params(*, for_http: bool) -> dict[str, Any]:
            p = build_request_params(
                llm,
                input_items,
                instructions=instructions,
                tools=tools,
                effort=effort,
                response_format=response_format,
                previous_response_id=prev_id,
                stream=for_http,
            )
            if retry_max_output_tokens is not None and 'max_output_tokens' in p:
                p['max_output_tokens'] = retry_max_output_tokens
            if stripped_tier:
                p.pop('service_tier', None)
            if stripped_verbosity and isinstance(p.get('text'), dict):
                text_copy = dict(p['text'])
                text_copy.pop('verbosity', None)
                if text_copy:
                    p['text'] = text_copy
                else:
                    p.pop('text', None)
            return p

        def _switch_to_full_input() -> None:
            nonlocal prev_id, input_items, retried_full
            retried_full = True
            prev_id = None
            store.invalidate(session_key)
            input_items = convert_messages_to_items(conv_messages, with_tools=bool(converted_tools))

        async def _mark_failed_for_retry() -> None:
            nonlocal needs_retry_reservation
            if accounting is not None:
                await accounting.finish_failed_provider_attempt()
                needs_retry_reservation = True

        try:
            while True:
                if needs_retry_reservation and accounting is not None:
                    retry_tokens = await accounting.begin_provider_retry()
                    if retry_tokens is not None:
                        retry_max_output_tokens = retry_tokens
                    needs_retry_reservation = False

                acc = _EventAccumulator(timer)
                if use_ws:
                    ws_params = _make_params(for_http=False)
                    ws_url = ws_url_for(llm)
                    ws_sent = False
                    try:
                        active_ws = await pool.acquire(
                            session_key,
                            ws_url,
                            llm.api_key,
                            getattr(llm, 'extra_headers', None),
                        )
                        ws_acquired = True
                        ws_payload = {'type': 'response.create', **ws_params}
                        payload_str = json.dumps(ws_payload)
                        ws_in_flight = True
                        ws_sent = True
                        await asyncio.wait_for(
                            active_ws.send(payload_str),
                            timeout=DEFAULT_WS_SEND_TIMEOUT_SECONDS,
                        )
                        timer.open()

                        terminal = False
                        while not terminal:
                            raw_msg = await asyncio.wait_for(
                                active_ws.recv(),
                                timeout=DEFAULT_WS_RECV_TIMEOUT_SECONDS,
                            )
                            if isinstance(raw_msg, bytes):
                                raw_msg = raw_msg.decode('utf-8', 'replace')
                            event = json.loads(raw_msg)
                            should_yield, terminal = acc.handle(event)
                            if should_yield:
                                yield acc.response
                        ws_in_flight = False
                        pool.release(session_key, active_ws)
                        ws_acquired = False
                    except ExecutionControlError:
                        ws_in_flight = False
                        await pool.discard(session_key, active_ws)
                        ws_acquired = False
                        active_ws = None
                        store.invalidate(session_key)
                        raise
                    except _ResponsesEventError as exc:
                        ws_in_flight = False
                        if acc.emitted_any:
                            await pool.discard(session_key, active_ws)
                            ws_acquired = False
                            active_ws = None
                            store.invalidate(session_key)
                            msg = f'Streaming error: {exc.message}'
                            err = LLMResponse(llm_response=msg, error=msg, timing=timer.finish(error=True))
                            err.current_chunk = ('\n</think>\n' if acc.in_reasoning else '') + msg
                            yield err
                            return
                        if backup.is_billing_or_quota_error(exc):
                            if ws_acquired and active_ws is not None:
                                pool.release(session_key, active_ws)
                                ws_acquired = False
                            store.invalidate(session_key)
                            msg = f'Streaming error: {exc.message}'
                            err = LLMResponse(llm_response=msg, error=msg, timing=timer.finish(error=True))
                            err.current_chunk = msg
                            yield err
                            return
                        if prev_id and not retried_full and _is_previous_response_error(exc.code, exc.message, exc.status_code):
                            logger.info('OpenAI WS previous_response_id rejected; invalidating chain and retrying full input')
                            if ws_acquired and active_ws is not None:
                                pool.release(session_key, active_ws)
                                ws_acquired = False
                            await _mark_failed_for_retry()
                            _switch_to_full_input()
                            continue
                        if (
                            not stripped_tier
                            and 'service_tier' in ws_params
                            and exc.status_code in (None, 400)
                            and _event_error_mentions(exc, 'service_tier')
                        ):
                            stripped_tier = True
                            _UNSUPPORTED_PARAMS.add(_param_cache_key(llm, model, 'service_tier'))
                            logger.warning(
                                'OpenAI WS rejected service_tier=%r; stripping and retrying over WS: %s',
                                ws_params.get('service_tier'), exc.message,
                            )
                            if ws_acquired and active_ws is not None:
                                pool.release(session_key, active_ws)
                                ws_acquired = False
                            await _mark_failed_for_retry()
                            continue
                        if (
                            not stripped_verbosity
                            and isinstance(ws_params.get('text'), dict)
                            and 'verbosity' in ws_params['text']
                            and exc.status_code in (None, 400)
                            and _event_error_mentions(exc, 'verbosity')
                        ):
                            stripped_verbosity = True
                            _UNSUPPORTED_PARAMS.add(_param_cache_key(llm, model, 'verbosity'))
                            logger.warning(
                                'OpenAI WS rejected text.verbosity=%r; stripping and retrying over WS: %s',
                                ws_params['text'].get('verbosity'), exc.message,
                            )
                            if ws_acquired and active_ws is not None:
                                pool.release(session_key, active_ws)
                                ws_acquired = False
                            await _mark_failed_for_retry()
                            continue
                        logger.warning('OpenAI Responses WebSocket error (%s); falling back to HTTP streaming', exc.message)
                        await pool.discard(session_key, active_ws)
                        ws_acquired = False
                        active_ws = None
                        await _mark_failed_for_retry()
                        use_ws = False
                        continue
                    except Exception as exc:
                        ws_in_flight = False
                        await pool.discard(session_key, active_ws)
                        ws_acquired = False
                        active_ws = None
                        if acc.emitted_any:
                            store.invalidate(session_key)
                            detail = (
                                'OpenAI Responses WebSocket timed out'
                                if isinstance(exc, TimeoutError)
                                else base._error_text(exc)
                            )
                            msg = f'Streaming error: {detail}'
                            err = LLMResponse(llm_response=msg, error=msg, timing=timer.finish(error=True))
                            err.current_chunk = ('\n</think>\n' if acc.in_reasoning else '') + msg
                            yield err
                            return
                        if ws_sent:
                            await _mark_failed_for_retry()
                        if isinstance(exc, TimeoutError):
                            logger.warning(
                                'OpenAI Responses WebSocket timed out; falling back to HTTP streaming'
                            )
                        else:
                            logger.warning(
                                'OpenAI Responses WebSocket unavailable (%s: %s); falling back to HTTP streaming',
                                type(exc).__name__, exc,
                            )
                        use_ws = False
                        continue
                else:
                    http_params = _make_params(for_http=True)
                    try:
                        events = await client.responses.create(**http_params)
                        timer.open()
                        terminal = False
                        async for event in events:
                            should_yield, terminal = acc.handle(event)
                            if should_yield:
                                yield acc.response
                            if terminal:
                                break
                        if not terminal:
                            raise _ResponsesEventError('', 'The OpenAI stream stopped before completing.')
                    except ExecutionControlError:
                        store.invalidate(session_key)
                        raise
                    except _ResponsesEventError as exc:
                        if acc.emitted_any:
                            store.invalidate(session_key)
                            msg = f'Streaming error: {exc.message}'
                            err = LLMResponse(llm_response=msg, error=msg, timing=timer.finish(error=True))
                            err.current_chunk = ('\n</think>\n' if acc.in_reasoning else '') + msg
                            yield err
                            return
                        if prev_id and not retried_full and _is_previous_response_error(exc.code, exc.message, exc.status_code):
                            logger.info('OpenAI HTTP previous_response_id rejected; invalidating chain and retrying full input')
                            await _mark_failed_for_retry()
                            _switch_to_full_input()
                            continue
                        if (
                            not stripped_tier
                            and 'service_tier' in http_params
                            and exc.status_code in (None, 400)
                            and _event_error_mentions(exc, 'service_tier')
                        ):
                            stripped_tier = True
                            _UNSUPPORTED_PARAMS.add(_param_cache_key(llm, model, 'service_tier'))
                            await _mark_failed_for_retry()
                            continue
                        if (
                            not stripped_verbosity
                            and isinstance(http_params.get('text'), dict)
                            and 'verbosity' in http_params['text']
                            and exc.status_code in (None, 400)
                            and _event_error_mentions(exc, 'verbosity')
                        ):
                            stripped_verbosity = True
                            _UNSUPPORTED_PARAMS.add(_param_cache_key(llm, model, 'verbosity'))
                            await _mark_failed_for_retry()
                            continue
                        if (
                            (exc.status_code == 429 or (exc.status_code is not None and exc.status_code >= 500))
                            and not backup.is_billing_or_quota_error(exc)
                        ):
                            http_transient_attempt += 1
                            limit = base._MAX_RATE_LIMIT_ATTEMPTS if exc.status_code == 429 else base._MAX_ATTEMPTS
                            if http_transient_attempt < limit:
                                await _mark_failed_for_retry()
                                delay = base._retry_delay(exc, http_transient_attempt)
                                logger.warning(
                                    'Transient OpenAI Responses HTTP event error (attempt %s, retrying in %.1fs): %s',
                                    http_transient_attempt, delay, exc.message,
                                )
                                if accounting is not None:
                                    await accounting.wait_within_wall(asyncio.sleep(delay))
                                else:
                                    await asyncio.sleep(delay)
                                continue
                        store.invalidate(session_key)
                        if fallback is not None and exc.status_code != 401 and not backup.is_billing_or_quota_error(exc):
                            logger.warning('OpenAI Responses HTTP failed (%s); falling back to Chat Completions', exc.message)
                            if accounting is not None:
                                await accounting.finish_failed_provider_attempt()
                                await accounting.begin_provider_retry()
                            async for item in fallback():
                                yield item
                            return
                        msg = f'Streaming error: {exc.message}'
                        err = LLMResponse(llm_response=msg, error=msg, timing=timer.finish(error=True))
                        err.current_chunk = msg
                        yield err
                        return
                    except Exception as exc:
                        status, code, detail = _error_parts_from_exc(exc)
                        if acc.emitted_any:
                            store.invalidate(session_key)
                            msg = f'Streaming error: {detail or base._error_text(exc)}'
                            err = LLMResponse(llm_response=msg, error=msg, timing=timer.finish(error=True))
                            err.current_chunk = ('\n</think>\n' if acc.in_reasoning else '') + msg
                            yield err
                            return
                        if prev_id and not retried_full and _is_previous_response_error(code, detail, status):
                            logger.info('OpenAI HTTP previous_response_id rejected (%s); retrying full input', detail)
                            await _mark_failed_for_retry()
                            _switch_to_full_input()
                            continue
                        if (
                            not stripped_tier
                            and 'service_tier' in http_params
                            and status == 400
                            and (base._error_mentions(exc, 'service_tier') or 'service_tier' in detail.lower())
                        ):
                            stripped_tier = True
                            _UNSUPPORTED_PARAMS.add(_param_cache_key(llm, model, 'service_tier'))
                            await _mark_failed_for_retry()
                            continue
                        if (
                            not stripped_verbosity
                            and isinstance(http_params.get('text'), dict)
                            and 'verbosity' in http_params['text']
                            and status == 400
                            and (base._error_mentions(exc, 'verbosity') or 'verbosity' in detail.lower())
                        ):
                            stripped_verbosity = True
                            _UNSUPPORTED_PARAMS.add(_param_cache_key(llm, model, 'verbosity'))
                            await _mark_failed_for_retry()
                            continue
                        is_rate_limit = status == 429 or isinstance(exc, base.openai.RateLimitError)
                        is_transient = (
                            isinstance(exc, base._transient_errors())
                            or (status is not None and (status >= 500 or status == 429))
                        )
                        if is_transient and not backup.is_billing_or_quota_error(exc):
                            http_transient_attempt += 1
                            limit = base._MAX_RATE_LIMIT_ATTEMPTS if is_rate_limit else base._MAX_ATTEMPTS
                            if http_transient_attempt < limit:
                                await _mark_failed_for_retry()
                                delay = base._retry_delay(exc, http_transient_attempt)
                                logger.warning(
                                    'Transient OpenAI Responses HTTP error (attempt %s, retrying in %.1fs): %s',
                                    http_transient_attempt, delay, detail or exc,
                                )
                                if accounting is not None:
                                    await accounting.wait_within_wall(asyncio.sleep(delay))
                                else:
                                    await asyncio.sleep(delay)
                                continue
                        store.invalidate(session_key)
                        if fallback is not None and status != 401 and not backup.is_billing_or_quota_error(exc):
                            logger.warning(
                                'OpenAI Responses HTTP error (%s); falling back to Chat Completions',
                                detail or exc,
                            )
                            if accounting is not None:
                                await accounting.finish_failed_provider_attempt()
                                await accounting.begin_provider_retry()
                            async for item in fallback():
                                yield item
                            return
                        msg = f'Streaming error: {detail or base._error_text(exc)}'
                        err = LLMResponse(llm_response=msg, error=msg, timing=timer.finish(error=True))
                        err.current_chunk = msg
                        yield err
                        return

                final = acc.finalize()
                if acc.completed and acc.response_id:
                    pending = [
                        tc['tool_call_id']
                        for tc in (final.tool_calls or [])
                        if tc.get('tool_call_id')
                    ]
                    store.record(
                        session_key,
                        response_id=acc.response_id,
                        conv_messages=conv_messages,
                        model=model,
                        instructions_hash=instructions_hash,
                        tools_hash=tools_hash,
                        assistant_text=final.llm_response or '',
                        pending_call_ids=pending,
                    )
                else:
                    store.invalidate(session_key)
                yield final
                return
        finally:
            if ws_in_flight and active_ws is not None:
                await pool.discard(session_key, active_ws)
                ws_acquired = False
                store.invalidate(session_key)
            elif ws_acquired and active_ws is not None:
                pool.release(session_key, active_ws)
                ws_acquired = False


async def respond(
    llm: Any,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    client: Any,
    *,
    session_key: str,
    effort: str = '',
    response_format: Any = None,
    fallback: Callable[[], Any] | None = None,
    store: ResponsesSessionStore | None = None,
    pool: ResponsesWebSocketPool | None = None,
) -> LLMResponse:
    """One complete reply over OpenAI Responses WS / HTTP (with optional fallback)."""
    stream_fallback: Callable[[], AsyncIterator[LLMResponse]] | None = None
    if fallback is not None:
        async def _wrap_fallback() -> AsyncIterator[LLMResponse]:
            yield await fallback()

        stream_fallback = _wrap_fallback

    last: LLMResponse | None = None
    async for item in stream(
        llm,
        messages,
        tools,
        client,
        session_key=session_key,
        effort=effort,
        response_format=response_format,
        fallback=stream_fallback,
        store=store,
        pool=pool,
    ):
        last = item
    if last is None:
        msg = 'OpenAI sent no reply.'
        return LLMResponse(llm_response=msg, error=msg)
    if (
        getattr(last, 'thinking', None)
        and not getattr(last, 'error', None)
        and not getattr(last, 'thinking_embedded', False)
    ):
        text = last.llm_response or ''
        out = LLMResponse()
        out.add_reasoning_chunk(last.thinking)
        out.thinking_started, out.thinking_ms = None, last.thinking_ms
        out.add_chunk(f'<think>{last.thinking}</think>\n\n{text}')
        out.thinking_embedded = True
        out.tool_calls = last.tool_calls
        out.usage = last.usage
        out.timing = last.timing
        out.finish_reason = last.finish_reason
        return out
    if hasattr(last, 'current_chunk'):
        last.current_chunk = ''
    return last
