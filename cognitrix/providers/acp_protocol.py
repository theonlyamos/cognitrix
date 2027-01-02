"""Dual-generation Agent Client Protocol (ACP v1/v2) layer and MCP-over-ACP bridge.

Zero-SDK protocol helpers modeled on t3code's ``effect-acp`` and
``provider-acp/mcpOverAcpBridge`` for Cognitrix's ``AcpTurn``:

- Dual-generation ``initialize`` negotiation and response-shape detection
  (checking ``"info" in init_result`` rather than trusting ``protocolVersion``
  blindly, since some v1 agents advertise ``protocolVersion: 2`` with v1
  payloads).
- Normalized capability extraction across v1 (``agentCapabilities`` /
  ``agentInfo``) and v2 (``capabilities`` / ``info``).
- Method and payload translation helpers (``session/resume`` vs ``session/load``,
  ``authenticate`` vs ``auth/login``, ``configOptions`` vs legacy ``models``).
- Unified synchronous (v1) and asynchronous (v2 ``state_update: idle``) turn
  completion tracking via ``AcpTurnStateTracker``.
- Strict NDJSON JSON-RPC 2.0 frame parsing (``parse_acp_frame``).
- In-process MCP-over-ACP bridge (``McpOverAcpBridge``) dispatching inbound
  ``mcp/connect``, ``mcp/message``, and ``mcp/disconnect`` requests directly
  against Cognitrix's ``Bridge`` or tool callbacks with no HTTP hop.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import re
import secrets
from collections import deque
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger('cognitrix.log')

ACP_V1 = 1
ACP_V2 = 2

DEFAULT_MCP_SERVER_NAME = 'cognitrix'
APPROVE_TOOL = 'approve'
MCP_PROTOCOL_VERSION = '2025-03-26'
MAX_MCP_CONNECTIONS = 16
MAX_MCP_MESSAGE_BYTES = 8 * 1024 * 1024  # 8 MiB

MCP_OVER_ACP_METHODS = frozenset({'mcp/connect', 'mcp/message', 'mcp/disconnect'})

ToolCaller = Callable[[str, dict[str, Any]], Awaitable[tuple[Any, ...]]]
Approver = Callable[[str, dict[str, Any]], Awaitable[tuple[bool, str]]]

_IDLE_STATES = frozenset({'idle', 'completed', 'done', 'stopped', 'failed', 'error', 'cancelled'})
_COMPLETION_UPDATES = frozenset({
    'turn_completed',
    'turn_complete',
    'prompt_completed',
    'prompt_complete',
})
_DATA_IMAGE_RE = re.compile(r'^data:(image/[\w.+-]+);base64,(.+)$', re.DOTALL)


class AcpRpcError(RuntimeError):
    """JSON-RPC error raised by protocol/bridge handlers (mirrors harness_rpc.RpcError)."""

    def __init__(self, message: str, code: int = -32603, data: Any = None):
        super().__init__(message)
        self.code = code
        self.data = data


# ── 1. Protocol Version & Generation Detection ──────────────────────────────


@dataclass
class AcpCapabilities:
    """Normalized ACP v1/v2 agent capabilities."""

    generation: int = ACP_V1
    mcp_http: bool = False
    mcp_over_acp: bool = False
    prompt_image: bool = False
    can_resume: bool = False
    can_load: bool = False
    additional_dirs: bool = False
    supports_async_prompt: bool = False
    auth_methods: list[dict[str, Any]] = field(default_factory=list)
    agent_name: str = ''
    agent_version: str = ''


def build_initialize_params(
    *,
    client_name: str = 'cognitrix',
    client_title: str = 'Cognitrix',
    client_version: str = '1',
    protocol_version: int = ACP_V2,
    supports_mcp_over_acp: bool = True,
    supports_elicitation: bool = True,
) -> dict[str, Any]:
    """Build ACP ``initialize`` parameters supporting dual v1/v2 negotiation.

    When ``protocol_version >= ACP_V2``, emits both v2 fields (``info``,
    ``capabilities``) and v1 fields (``clientInfo``, ``clientCapabilities``)
    so either generation can negotiate cleanly. When ``protocol_version ==
    ACP_V1``, emits a strict v1 payload without v2-only keys.
    """
    client_info = {
        'name': client_name,
        'title': client_title,
        'version': client_version,
    }
    base_caps: dict[str, Any] = {
        'fs': {'readTextFile': False, 'writeTextFile': False},
        'terminal': False,
    }

    if protocol_version < ACP_V2:
        return {
            'protocolVersion': protocol_version,
            'clientCapabilities': base_caps,
            'clientInfo': client_info,
        }

    v1_caps = dict(base_caps)
    v2_caps: dict[str, Any] = {
        'fs': {'readTextFile': False, 'writeTextFile': False},
        'terminal': False,
    }
    if supports_mcp_over_acp:
        v1_caps['mcpOverAcp'] = True
        v2_caps['mcpOverAcp'] = True
        v2_caps['mcp'] = {'acp': True}
    if supports_elicitation:
        v1_caps['elicitation'] = {'form': {}}
        v2_caps['elicitation'] = {'form': {}}

    return {
        'protocolVersion': protocol_version,
        'clientInfo': client_info,
        'clientCapabilities': v1_caps,
        'info': dict(client_info),
        'capabilities': v2_caps,
    }


def detect_acp_generation(init_result: dict[str, Any] | None) -> int:
    """Detect ACP generation from the ``initialize`` response shape.

    Follows t3code's ``effect-acp`` rule: returns ``ACP_V2`` when ``"info"`` is
    present as a dict in ``init_result``, else ``ACP_V1``. Some v1 agents
    (such as ``agy``) advertise ``protocolVersion: 2`` while still speaking v1
    payloads (``agentInfo`` / ``agentCapabilities``), so ``protocolVersion`` is
    intentionally not trusted on its own.
    """
    if isinstance(init_result, dict) and isinstance(init_result.get('info'), dict):
        return ACP_V2
    return ACP_V1


def _cap_enabled(mapping: Any, *keys: str) -> bool:
    """True when any key in ``mapping`` advertises a capability as enabled.

    Handles both booleans (``{"http": true}``) and ACP capability objects
    (``{"resume": {}}`` where presence of an object means supported unless
    ``enabled`` or ``supported`` is explicitly ``False``).
    """
    if not isinstance(mapping, dict):
        return False
    for key in keys:
        if key not in mapping:
            continue
        val = mapping[key]
        if isinstance(val, bool):
            if val:
                return True
            continue
        if isinstance(val, dict):
            if val.get('enabled') is False or val.get('supported') is False:
                continue
            return True
        if val is not None and bool(val):
            return True
    return False


def _cap_explicitly_disabled(mapping: Any, *keys: str) -> bool:
    """True when any key in ``mapping`` explicitly disables a capability."""
    if not isinstance(mapping, dict):
        return False
    for key in keys:
        if key not in mapping:
            continue
        val = mapping[key]
        if val is False:
            return True
        if isinstance(val, dict) and (val.get('enabled') is False or val.get('supported') is False):
            return True
    return False


def _merge_dicts(*values: Any) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for val in values:
        if isinstance(val, dict):
            merged.update(val)
    return merged


def _normalize_auth_methods(init: dict[str, Any], caps: dict[str, Any]) -> list[dict[str, Any]]:
    raw = init.get('authMethods')
    if not isinstance(raw, list):
        raw = caps.get('authMethods')
    if not isinstance(raw, list):
        auth_obj = caps.get('auth')
        raw = auth_obj.get('methods') if isinstance(auth_obj, dict) else None
    if not isinstance(raw, list):
        return []
    methods: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, dict):
            methods.append(dict(item))
        elif isinstance(item, str) and item.strip():
            methods.append({'id': item.strip()})
    return methods


def extract_capabilities(
    init_result: dict[str, Any] | None,
    generation: int | None = None,
) -> AcpCapabilities:
    """Normalize v1 and v2 ``initialize`` responses into one ``AcpCapabilities``."""
    init = init_result if isinstance(init_result, dict) else {}
    gen = detect_acp_generation(init) if generation is None else (ACP_V2 if generation >= ACP_V2 else ACP_V1)

    if gen >= ACP_V2:
        info = init.get('info') if isinstance(init.get('info'), dict) else (
            init.get('agentInfo') if isinstance(init.get('agentInfo'), dict) else {}
        )
        caps = _merge_dicts(init.get('agentCapabilities'), init.get('capabilities'))
    else:
        info = init.get('agentInfo') if isinstance(init.get('agentInfo'), dict) else (
            init.get('info') if isinstance(init.get('info'), dict) else {}
        )
        caps = _merge_dicts(init.get('capabilities'), init.get('agentCapabilities'))

    if gen >= ACP_V2:
        session_caps = _merge_dicts(caps.get('sessionCapabilities'), caps.get('session'))
        mcp_caps = _merge_dicts(caps.get('mcpCapabilities'), caps.get('mcp'))
        prompt_caps = _merge_dicts(caps.get('promptCapabilities'), caps.get('prompt'))
    else:
        session_caps = _merge_dicts(caps.get('session'), caps.get('sessionCapabilities'))
        mcp_caps = _merge_dicts(caps.get('mcp'), caps.get('mcpCapabilities'))
        prompt_caps = _merge_dicts(caps.get('prompt'), caps.get('promptCapabilities'))

    mcp_http = _cap_enabled(mcp_caps, 'http')
    mcp_over_acp = (
        _cap_enabled(mcp_caps, 'acp', 'mcpOverAcp', 'overAcp')
        or _cap_enabled(caps, 'mcpOverAcp')
    )
    prompt_image = _cap_enabled(prompt_caps, 'image', 'images')
    can_resume = _cap_enabled(session_caps, 'resume') or _cap_enabled(caps, 'resumeSession')
    can_load = _cap_enabled(caps, 'loadSession') or _cap_enabled(session_caps, 'load')
    additional_dirs = (
        _cap_enabled(session_caps, 'additionalDirectories')
        or _cap_enabled(caps, 'additionalDirectories')
    )

    if gen >= ACP_V2:
        supports_async_prompt = not _cap_explicitly_disabled(prompt_caps, 'async', 'asyncPrompt')
    else:
        supports_async_prompt = _cap_enabled(prompt_caps, 'async', 'asyncPrompt')

    return AcpCapabilities(
        generation=gen,
        mcp_http=mcp_http,
        mcp_over_acp=mcp_over_acp,
        prompt_image=prompt_image,
        can_resume=can_resume,
        can_load=can_load,
        additional_dirs=additional_dirs,
        supports_async_prompt=supports_async_prompt,
        auth_methods=_normalize_auth_methods(init, caps),
        agent_name=str(info.get('name') or ''),
        agent_version=str(info.get('version') or ''),
    )


# ── 2. Method & Payload Translation Helpers (v1 <-> v2) ─────────────────────


def resume_method(caps: AcpCapabilities) -> tuple[str | None, bool]:
    """Return ``(rpc_method, mute_replay)`` for reopening an existing session.

    Prefers ``session/resume`` (no replay muting needed), falling back to
    ``session/load`` (which replays history as updates and therefore requires
    muting). Returns ``(None, False)`` when neither is advertised.
    """
    if caps.can_resume:
        return 'session/resume', False
    if caps.can_load:
        return 'session/load', True
    return None, False


def auth_request(
    caps: AcpCapabilities,
    method_id: str,
    params: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build ``(rpc_method, params)`` for authentication in v1 or v2.

    Maps v1 ``authenticate`` <-> v2 ``auth/login``.
    """
    payload = dict(params) if isinstance(params, dict) else {}
    payload['methodId'] = method_id
    method = 'auth/login' if caps.generation >= ACP_V2 else 'authenticate'
    return method, payload


def logout_method(caps: AcpCapabilities) -> str:
    """Return the logout RPC method for ``caps.generation``."""
    return 'auth/logout' if caps.generation >= ACP_V2 else 'logout'


def normalize_session_models(
    opened: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Extract normalized model options and current model id from an opened session.

    Supports both modern ``configOptions`` (matching ``category == 'model'`` or
    ``id == 'model'``, including flat and grouped option entries) and the legacy
    ``models`` dict (``availableModels`` / ``currentModelId``).

    Returns ``(models, current_model_id)`` where each model dict contains at
    least ``{'id': ..., 'name': ...}``.
    """
    if not isinstance(opened, dict):
        return [], None

    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    current: str | None = None

    def _add_model(
        model_id: Any,
        name: Any = '',
        description: Any = None,
        group: Any = None,
    ) -> None:
        mid = str(model_id or '').strip()
        if not mid or mid in seen:
            return
        seen.add(mid)
        entry: dict[str, Any] = {
            'id': mid,
            'name': str(name or '').strip() or mid,
        }
        if description not in (None, ''):
            entry['description'] = str(description)
        if group not in (None, ''):
            entry['group'] = str(group)
        models.append(entry)

    # 1. Modern configOptions (v1.x + v2)
    config_options = opened.get('configOptions')
    if isinstance(config_options, list):
        for option in config_options:
            if not isinstance(option, dict):
                continue
            if option.get('id') != 'model' and option.get('category') != 'model':
                continue
            cur = option.get('currentValue') or option.get('value')
            if isinstance(cur, str) and cur.strip():
                current = cur.strip()
            raw_options = option.get('options')
            if isinstance(raw_options, list):
                for item in raw_options:
                    if not isinstance(item, dict):
                        continue
                    # Grouped options: {'group': '...', 'name': '...', 'options': [...]}
                    if isinstance(item.get('options'), list):
                        group_label = item.get('name') or item.get('group')
                        for sub in item['options']:
                            if isinstance(sub, dict):
                                _add_model(
                                    sub.get('value') or sub.get('id'),
                                    sub.get('name'),
                                    sub.get('description'),
                                    group=group_label,
                                )
                    else:
                        _add_model(
                            item.get('value') or item.get('id'),
                            item.get('name'),
                            item.get('description'),
                        )
            if models or current:
                break

    # 2. Legacy models dict fallback
    legacy = opened.get('models')
    if isinstance(legacy, dict):
        if current is None:
            cur = legacy.get('currentModelId') or legacy.get('currentModel') or legacy.get('modelId')
            if isinstance(cur, str) and cur.strip():
                current = cur.strip()
        if not models:
            available_models = legacy.get('availableModels')
            if isinstance(available_models, list):
                for item in available_models:
                    if isinstance(item, dict):
                        _add_model(
                            item.get('modelId') or item.get('id'),
                            item.get('name') or item.get('displayName'),
                            item.get('description'),
                        )

    return models, current


def model_select_request(
    caps: AcpCapabilities,
    opened: dict[str, Any] | None,
    session_id: str,
    model: str,
) -> tuple[str, dict[str, Any]] | None:
    """Build the RPC ``(method, params)`` to select a model on an opened session.

    Uses ``session/set_config_option`` when ``configOptions`` advertises a model
    option, or legacy ``session/set_model`` on v1 when ``models`` is present.
    Returns ``None`` if no supported mechanism is advertised.
    """
    if not isinstance(opened, dict) or not session_id or not model:
        return None
    config_options = opened.get('configOptions')
    if isinstance(config_options, list):
        for option in config_options:
            if isinstance(option, dict) and (option.get('id') == 'model' or option.get('category') == 'model'):
                config_id = option.get('id') or 'model'
                return 'session/set_config_option', {
                    'sessionId': session_id,
                    'configId': config_id,
                    'value': model,
                }
    if caps.generation < ACP_V2 and isinstance(opened.get('models'), dict):
        return 'session/set_model', {
            'sessionId': session_id,
            'modelId': model,
        }
    return None


def effort_select_request(
    opened: dict[str, Any] | None,
    session_id: str,
    effort: str,
) -> tuple[str, dict[str, Any]] | None:
    """Build the RPC ``(method, params)`` to select reasoning effort on an opened session.

    Uses ``session/set_config_option`` when ``configOptions`` advertises a
    ``thought_level`` option. Maps ``max`` -> ``xhigh`` when ``max`` is not an
    advertised option value, and returns ``None`` when no matching option is
    advertised or ``currentValue`` already matches.
    """
    normalized = str(effort or '').strip().lower()
    if not isinstance(opened, dict) or not session_id or not normalized:
        return None
    config_options = opened.get('configOptions')
    if not isinstance(config_options, list):
        return None
    for option in config_options:
        if not isinstance(option, dict):
            continue
        if option.get('id') != 'thought_level' and option.get('category') != 'thought_level':
            continue
        available: list[str] = []
        raw_options = option.get('options')
        if isinstance(raw_options, list):
            for item in raw_options:
                if not isinstance(item, dict):
                    continue
                if isinstance(item.get('options'), list):
                    for sub in item['options']:
                        if isinstance(sub, dict):
                            val = str(sub.get('value') or sub.get('id') or '').strip()
                            if val:
                                available.append(val)
                else:
                    val = str(item.get('value') or item.get('id') or '').strip()
                    if val:
                        available.append(val)
        available_lower = {v.lower(): v for v in available}
        target = normalized
        if target == 'max' and 'max' not in available_lower:
            target = 'xhigh'
        value = available_lower.get(target, target)
        current = str(option.get('currentValue') or option.get('value') or '').strip().lower()
        if current and current == value.lower():
            return None
        config_id = option.get('id') or 'thought_level'
        return 'session/set_config_option', {
            'sessionId': session_id,
            'configId': config_id,
            'value': value,
        }
    return None


def select_mcp_servers(
    mcp_servers: list[dict[str, Any]],
    caps: AcpCapabilities,
    *,
    acp_server_name: str = DEFAULT_MCP_SERVER_NAME,
    enable_mcp_over_acp: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Filter/rewrite session ``mcpServers`` according to agent capabilities.

    When ``enable_mcp_over_acp`` is True and ``caps.mcp_over_acp`` is True, any
    server matching ``acp_server_name`` is converted to an MCP-over-ACP entry
    (``{'type': 'acp', 'id': name, 'name': name}``) so no external HTTP hop is
    required. Remaining HTTP servers are kept only when ``caps.mcp_http`` is
    True; otherwise they are returned in the ``dropped`` list.
    """
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    for server in mcp_servers or []:
        if not isinstance(server, dict):
            continue
        stype = server.get('type')
        name = str(server.get('name') or '')
        if enable_mcp_over_acp and caps.mcp_over_acp and name == acp_server_name:
            kept.append({'type': 'acp', 'id': name, 'name': name})
        elif stype == 'http' and not caps.mcp_http:
            dropped.append(server)
        else:
            kept.append(server)
    return kept, dropped


def normalize_permission_params(params: Any) -> dict[str, Any]:
    """Normalize v2 ``session/request_permission`` params into v1 ``toolCall`` shape."""
    if not isinstance(params, dict):
        return {}
    if 'toolCall' in params or not isinstance(params.get('subject'), dict):
        return params
    return {**params, 'toolCall': params['subject']}


class AcpTurnStateTracker:
    """Unified turn completion tracker across ACP v1 (sync) and v2 (async).

    In ACP v1, ``session/prompt`` resolves directly with ``{stopReason, usage}``.
    In ACP v2, ``session/prompt`` may return immediately (e.g. ``{accepted: true}``
    or ``{turnId: ...}`` without ``stopReason``) while turn completion arrives
    later on ``session/update`` (``state_update`` with ``state == 'idle'``, or
    ``turn_completed`` / explicit ``stopReason``).

    Typical ``AcpTurn`` usage::

        tracker.begin_prompt()
        prompt_reply = await peer.request('session/prompt', ...)
        result = await tracker.finish_prompt(prompt_reply, timeout=600)

    While ``session/prompt`` is in flight (or afterwards), ``on_notification``
    forwards each update dict to ``tracker.feed_update(update)``.
    """

    def __init__(
        self,
        generation: int = ACP_V1,
        *,
        supports_async_prompt: bool | None = None,
    ) -> None:
        self.generation = ACP_V2 if generation >= ACP_V2 else ACP_V1
        self.supports_async_prompt = (
            self.generation >= ACP_V2 if supports_async_prompt is None else bool(supports_async_prompt)
        )
        self._idle = asyncio.Event()
        self._state: str = 'idle'
        self._turn_id: str | None = None
        self._result: dict[str, Any] | None = None
        self._error: BaseException | None = None
        self._seen_turn_ids: deque[str] = deque(maxlen=64)

    def _remember_turn_id(self, tid: Any) -> None:
        if isinstance(tid, str):
            cleaned = tid.strip()
            if cleaned:
                if cleaned in self._seen_turn_ids:
                    self._seen_turn_ids.remove(cleaned)
                self._seen_turn_ids.append(cleaned)

    @classmethod
    def from_capabilities(cls, caps: AcpCapabilities) -> AcpTurnStateTracker:
        """Create a tracker configured from normalized ``AcpCapabilities``."""
        return cls(caps.generation, supports_async_prompt=caps.supports_async_prompt)

    @property
    def is_idle(self) -> bool:
        return self._idle.is_set()

    @property
    def state(self) -> str:
        return self._state

    @property
    def turn_id(self) -> str | None:
        return self._turn_id

    @property
    def result(self) -> dict[str, Any] | None:
        return dict(self._result) if self._result is not None else None

    def begin_prompt(self) -> None:
        """Reset state before sending a new ``session/prompt`` request."""
        self._remember_turn_id(self._turn_id)
        if isinstance(self._result, dict):
            self._remember_turn_id(self._result.get('turnId'))
        self._idle.clear()
        self._state = 'running'
        self._turn_id = None
        self._result = None
        self._error = None

    reset = begin_prompt

    def fail(self, exc: BaseException) -> None:
        """Abort any pending ``wait_idle`` with ``exc`` (e.g. transport closed)."""
        self._error = exc
        self._state = 'failed'
        self._idle.set()

    def _complete(self, payload: dict[str, Any], *, default_stop_reason: str = 'end_turn') -> None:
        merged: dict[str, Any] = dict(self._result or {})
        merged.update(payload)
        if not merged.get('stopReason'):
            merged['stopReason'] = default_stop_reason
        if self._turn_id and not merged.get('turnId'):
            merged['turnId'] = self._turn_id
        self._result = merged
        self._idle.set()

    def handle_prompt_result(self, response: dict[str, Any] | None) -> bool:
        """Process the RPC reply to ``session/prompt``.

        Returns ``True`` if the prompt is already complete (either synchronous
        v1/v2 completion or an async ``state_update: idle`` already arrived),
        or ``False`` if ``wait_idle()`` must wait for a completion notification
        (or re-raise a recorded ``fail()`` error).
        """
        if self._error is not None:
            return False

        resp = response if isinstance(response, dict) else {}
        tid = resp.get('turnId') or resp.get('turn_id')
        if isinstance(tid, str) and tid.strip():
            self._turn_id = tid.strip()

        stop_reason = resp.get('stopReason') or resp.get('stop_reason')
        is_sync_reply = bool(stop_reason) or (not self.supports_async_prompt and not resp.get('accepted'))

        if is_sync_reply:
            normalized = dict(resp)
            if stop_reason:
                normalized['stopReason'] = str(stop_reason)
            self._state = 'idle'
            self._complete(normalized)
            return True

        # Asynchronous reply (e.g. {'accepted': True} or {'turnId': '...'}).
        # Merge any fields (such as turnId/usage) without clearing an idle
        # completion that may have raced ahead of the RPC response, unless
        # that idle completion belonged to a different turnId.
        if self._idle.is_set():
            result_tid = self._result.get('turnId') if isinstance(self._result, dict) else None
            if self._turn_id and result_tid and result_tid != self._turn_id:
                self._remember_turn_id(result_tid)
                self._idle.clear()
                self._result = {'usage': resp['usage']} if isinstance(resp.get('usage'), dict) else None
                self._state = 'running'
                return False
            if self._result is not None:
                if self._turn_id and not self._result.get('turnId'):
                    self._result['turnId'] = self._turn_id
                if isinstance(resp.get('usage'), dict) and 'usage' not in self._result:
                    self._result['usage'] = resp['usage']
            return True

        if isinstance(resp.get('usage'), dict):
            self._result = {**(self._result or {}), 'usage': resp['usage']}
        return False

    def feed_update(self, update: dict[str, Any]) -> bool:
        """Inspect a ``session/update`` payload and signal idle when complete.

        Accepts either the inner ``update`` dict or the full notification
        ``params`` dict containing ``{'update': {...}}``. Returns ``True`` if
        the update marks the prompt complete.
        """
        if not isinstance(update, dict):
            return False
        inner = update.get('update') if isinstance(update.get('update'), dict) and 'sessionUpdate' not in update else update
        if not isinstance(inner, dict):
            return False

        # Ignore completion signals belonging to a different or previously seen turnId.
        upd_tid = inner.get('turnId') or inner.get('turn_id') or update.get('turnId') or update.get('turn_id')
        clean_upd_tid = upd_tid.strip() if isinstance(upd_tid, str) and upd_tid.strip() else None
        if clean_upd_tid is not None:
            if self._turn_id:
                if clean_upd_tid != self._turn_id:
                    return False
            elif clean_upd_tid in self._seen_turn_ids:
                return False

        kind = str(inner.get('sessionUpdate') or inner.get('type') or '')

        if kind == 'state_update':
            state = str(inner.get('state') or '').strip().lower()
            if state:
                self._state = state
            if state in _IDLE_STATES:
                explicit_stop = inner.get('stopReason') or inner.get('stop_reason')
                if state == 'cancelled':
                    default_stop = 'cancelled'
                elif state in ('failed', 'error'):
                    default_stop = 'error'
                else:
                    default_stop = 'end_turn'
                payload = self._extract_completion_fields(
                    inner,
                    str(explicit_stop) if explicit_stop else None,
                    fallback_turn_id=clean_upd_tid,
                )
                self._complete(payload, default_stop_reason=default_stop)
                return True
            return False

        if kind in _COMPLETION_UPDATES:
            turn_obj = inner.get('turn') if isinstance(inner.get('turn'), dict) else {}
            explicit_stop = (
                inner.get('stopReason')
                or inner.get('stop_reason')
                or turn_obj.get('stopReason')
                or turn_obj.get('status')
            )
            if explicit_stop == 'completed':
                explicit_stop = 'end_turn'
            self._state = 'idle'
            payload = self._extract_completion_fields(
                inner,
                str(explicit_stop) if explicit_stop else None,
                fallback_turn_id=clean_upd_tid,
            )
            if 'error' not in payload and turn_obj.get('error') is not None:
                payload['error'] = turn_obj['error']
            self._complete(payload)
            return True

        # Direct stopReason on an update (other than tool call updates).
        stop_reason = inner.get('stopReason') or inner.get('stop_reason')
        if stop_reason and kind not in ('tool_call', 'tool_call_update'):
            self._state = 'idle'
            self._complete(
                self._extract_completion_fields(inner, str(stop_reason), fallback_turn_id=clean_upd_tid)
            )
            return True

        return False

    @staticmethod
    def _extract_completion_fields(
        inner: dict[str, Any],
        stop_reason: str | None,
        *,
        fallback_turn_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if stop_reason:
            payload['stopReason'] = stop_reason
        if isinstance(inner.get('usage'), dict):
            payload['usage'] = inner['usage']
        if inner.get('error') is not None:
            payload['error'] = inner['error']
        if inner.get('background') is not None:
            payload['background'] = inner['background']
        tid = inner.get('turnId') or inner.get('turn_id')
        if isinstance(tid, str) and tid.strip():
            payload['turnId'] = tid.strip()
        elif fallback_turn_id:
            payload['turnId'] = fallback_turn_id
        return payload

    async def wait_idle(self, timeout: float | None = None) -> dict[str, Any]:
        """Await turn completion and return the normalized result dict."""
        if timeout is not None:
            await asyncio.wait_for(self._idle.wait(), timeout)
        else:
            await self._idle.wait()
        if self._error is not None:
            raise self._error
        return dict(self._result or {'stopReason': 'end_turn'})

    async def finish_prompt(
        self,
        prompt_response: dict[str, Any] | None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Handle a ``session/prompt`` reply and await idle uniformly for v1/v2."""
        self.handle_prompt_result(prompt_response)
        return await self.wait_idle(timeout=timeout)


# ── 3. Strict NDJSON Frame Validation ───────────────────────────────────────


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f'non-standard JSON constant not allowed: {token!r}')


def parse_acp_frame(
    raw_line: str | bytes,
    *,
    strict: bool = True,
    max_bytes: int = MAX_MCP_MESSAGE_BYTES,
) -> tuple[dict[str, Any] | None, str | None]:
    """Parse one NDJSON JSON-RPC 2.0 line from an ACP agent.

    Returns ``(frame, error)``:
    - Blank/whitespace-only line -> ``(None, None)``
    - Valid JSON-RPC 2.0 frame -> ``(dict, None)``
    - Oversized, malformed JSON, non-object JSON, or invalid JSON-RPC 2.0 frame:
      - when ``strict=True`` (default) -> ``(None, error_detail)``
      - when ``strict=False`` -> ``(None, None)`` (lenient skip for stray logs)
    """
    if isinstance(raw_line, bytes):
        if max_bytes > 0 and len(raw_line) > max_bytes:
            return (
                (None, f'ACP frame exceeds maximum size ({len(raw_line)} > {max_bytes} bytes)')
                if strict
                else (None, None)
            )
        try:
            text = raw_line.decode('utf-8')
        except UnicodeDecodeError as exc:
            return (None, f'invalid UTF-8 in ACP frame: {exc}') if strict else (None, None)
    elif isinstance(raw_line, str):
        if max_bytes > 0 and (len(raw_line) > max_bytes or len(raw_line.encode('utf-8')) > max_bytes):
            return (None, f'ACP frame exceeds maximum size ({max_bytes} bytes)') if strict else (None, None)
        text = raw_line
    else:
        return (None, f'expected str or bytes frame, got {type(raw_line).__name__}') if strict else (None, None)

    stripped = text.strip()
    if not stripped:
        return None, None

    try:
        parsed = json.loads(stripped, parse_constant=_reject_json_constant)
    except ValueError as exc:
        if not strict:
            return None, None
        preview = stripped if len(stripped) <= 120 else stripped[:120] + '…'
        return None, f'malformed JSON frame ({exc}): {preview!r}'

    if not isinstance(parsed, dict):
        if not strict:
            return None, None
        return None, f'expected JSON object frame, got {type(parsed).__name__}'

    if strict:
        if parsed.get('jsonrpc') != '2.0':
            return None, f"invalid or missing jsonrpc version: {parsed.get('jsonrpc')!r}"
        has_method = 'method' in parsed
        has_id = 'id' in parsed
        raw_id = parsed.get('id')
        valid_non_null_id = has_id and isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool)
        valid_error_id = has_id and (raw_id is None or valid_non_null_id)
        has_result = 'result' in parsed
        has_error = 'error' in parsed
        if has_method:
            if not isinstance(parsed['method'], str) or not parsed['method'].strip():
                return None, "invalid JSON-RPC 'method' field"
            if has_result or has_error:
                return None, "JSON-RPC 2.0 request/notification must not contain 'result' or 'error'"
            if has_id and not valid_non_null_id:
                return None, "invalid JSON-RPC 'id' field"
            if 'params' in parsed and not isinstance(parsed['params'], (dict, list)):
                return None, "invalid JSON-RPC 'params' field"
        elif has_result and has_error:
            return None, "JSON-RPC 2.0 response must not contain both 'result' and 'error'"
        elif has_result:
            if not valid_non_null_id:
                return None, "JSON-RPC 2.0 result response requires a non-null string or integer 'id'"
        elif has_error:
            if not valid_error_id:
                return None, "JSON-RPC 2.0 error response requires a string, integer, or null 'id'"
            err_obj = parsed['error']
            if not isinstance(err_obj, dict):
                return None, "invalid JSON-RPC 'error' object"
            err_code = err_obj.get('code')
            if not isinstance(err_code, int) or isinstance(err_code, bool):
                return None, "invalid JSON-RPC 'error.code' field"
            if not isinstance(err_obj.get('message'), str):
                return None, "invalid JSON-RPC 'error.message' field"
        else:
            return None, "JSON-RPC 2.0 frame must include 'method' or 'id' with 'result'/'error'"

    return parsed, None


# ── 4. MCP-over-ACP Client Bridge ───────────────────────────────────────────


@dataclass
class _McpConnection:
    connection_id: str
    server_id: str
    session_id: str = ''
    initialized: bool = False
    protocol_version: str = MCP_PROTOCOL_VERSION
    tasks: set[asyncio.Task[Any]] = field(default_factory=set)


class McpOverAcpBridge:
    """In-process MCP-over-ACP bridge for ACP v2 agents.

    Dispatches inbound ACP JSON-RPC requests (``mcp/connect``, ``mcp/message``,
    ``mcp/disconnect``) directly against a Cognitrix ``harness_bridge.Bridge``
    or in-process ``tools`` + ``call_tool`` callbacks without starting an HTTP
    server or paying a loopback HTTP hop.
    """

    def __init__(
        self,
        bridge: Any | None = None,
        *,
        tools: list[dict[str, Any]] | None = None,
        call_tool: ToolCaller | None = None,
        approve: Approver | None = None,
        context: contextvars.Context | None = None,
        server_name: str = DEFAULT_MCP_SERVER_NAME,
        allowed_servers: Collection[str] | None = None,
        server_version: str = '1',
        max_connections: int = MAX_MCP_CONNECTIONS,
        max_message_bytes: int = MAX_MCP_MESSAGE_BYTES,
    ) -> None:
        self._bridge = bridge
        self._tools = list(tools) if tools is not None else None
        self._call_tool = call_tool
        self._approve = approve
        self._context = context
        self.server_name = server_name
        self.server_version = server_version
        self.max_connections = max(1, int(max_connections))
        self.max_message_bytes = max(1024, int(max_message_bytes))
        if allowed_servers is None:
            self._allowed_servers = frozenset({server_name})
        else:
            self._allowed_servers = frozenset(
                str(s).strip() for s in allowed_servers if str(s or '').strip()
            )
        self._connections: dict[str, _McpConnection] = {}
        self._running: set[asyncio.Task[Any]] = set()
        self._inflight: dict[tuple[str, str | int], asyncio.Task[Any]] = {}
        self._closed = False
        self.listed = False

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def active_connections(self) -> tuple[str, ...]:
        return tuple(self._connections.keys())

    @staticmethod
    def _is_stale_turn_error(exc: BaseException) -> bool:
        if type(exc).__name__ == '_StaleTurnError':
            return True
        try:
            from cognitrix.providers.harness_bridge import _StaleTurnError
        except Exception:
            return False
        return isinstance(exc, _StaleTurnError)

    def _snapshot_state(
        self,
    ) -> tuple[
        bool,
        list[dict[str, Any]],
        ToolCaller | None,
        Approver | None,
        bool,
        contextvars.Context | None,
        int | None,
    ]:
        if self._bridge is not None and callable(getattr(self._bridge, '_snapshot', None)):
            bound, b_tools, b_call_tool, b_approve, b_allow_approve, b_context, gen = self._bridge._snapshot()
            tools = self._tools if self._tools is not None else list(b_tools)
            call_tool = self._call_tool if self._call_tool is not None else b_call_tool
            approve = self._approve if self._approve is not None else b_approve
            context = self._context if self._context is not None else b_context
            return bool(bound), tools, call_tool, approve, bool(b_allow_approve), context, gen

        bound = bool(getattr(self._bridge, 'is_bound', True)) if self._bridge is not None else True
        tools = (
            self._tools
            if self._tools is not None
            else list(getattr(self._bridge, 'tools', ()) or ())
            if self._bridge is not None
            else []
        )
        call_tool = (
            self._call_tool
            if self._call_tool is not None
            else getattr(self._bridge, 'call_tool', None)
            if self._bridge is not None
            else None
        )
        approve = (
            self._approve
            if self._approve is not None
            else getattr(self._bridge, 'approve', None)
            if self._bridge is not None
            else None
        )
        allow_approve = bool(getattr(self._bridge, 'allow_approve', True)) if self._bridge is not None else True
        context = (
            self._context
            if self._context is not None
            else getattr(self._bridge, 'context', None)
            if self._bridge is not None
            else None
        )
        return bound, tools, call_tool, approve, allow_approve, context, None

    async def _run_in_turn(
        self,
        conn: _McpConnection,
        coro_factory: Callable[[], Awaitable[Any]],
        *,
        context: contextvars.Context | None = None,
        generation: int | None = None,
        msg_id: Any = None,
    ) -> Any:
        """Run ``coro_factory()`` inside the turn's context, tracked for cancellation."""
        loop = asyncio.get_running_loop()
        use_bridge_in_turn = (
            self._bridge is not None
            and callable(getattr(self._bridge, '_in_turn', None))
            and callable(getattr(self._bridge, '_snapshot', None))
        )
        if use_bridge_in_turn:
            async def _run_via_bridge() -> Any:
                return await self._bridge._in_turn(
                    coro_factory(),
                    context=context,
                    generation=generation,
                )

            task: asyncio.Task[Any] = loop.create_task(_run_via_bridge())
        else:
            coro = coro_factory()
            task = (
                loop.create_task(coro, context=context.copy())
                if context is not None
                else loop.create_task(coro)
            )

        self._running.add(task)
        conn.tasks.add(task)
        task_key: tuple[str, str | int] | None = (
            (conn.connection_id, msg_id)
            if isinstance(msg_id, (str, int)) and not isinstance(msg_id, bool)
            else None
        )
        if task_key is not None:
            self._inflight[task_key] = task
        try:
            return await task
        finally:
            self._running.discard(task)
            conn.tasks.discard(task)
            if task_key is not None and self._inflight.get(task_key) is task:
                self._inflight.pop(task_key, None)

    async def handle_request(self, method: str, params: Any) -> dict[str, Any]:
        """Dispatch an inbound ACP ``mcp/*`` request."""
        if method == 'mcp/connect':
            return await self.connect(params)
        if method == 'mcp/message':
            return await self.message(params)
        if method == 'mcp/disconnect':
            return await self.disconnect(params)
        raise AcpRpcError(f'Method not found: {method}', -32601)

    async def connect(self, params: Any) -> dict[str, Any]:
        """Handle ACP ``mcp/connect``: validate server and allocate connectionId."""
        if self._closed:
            raise AcpRpcError('MCP-over-ACP bridge is closed', -32000)
        if not isinstance(params, dict):
            raise AcpRpcError('mcp/connect requires an object params payload', -32602)

        raw_server = (
            params.get('serverId')
            or params.get('name')
            or params.get('serverName')
            or params.get('acpId')
            or params.get('id')
            or ''
        )
        server_id = str(raw_server).strip() if isinstance(raw_server, str) else ''
        if not server_id:
            raise AcpRpcError('mcp/connect missing serverId/name', -32602)
        if server_id not in self._allowed_servers:
            raise AcpRpcError(f"MCP server '{server_id}' is not allowed", -32602)

        if len(self._connections) >= self.max_connections:
            raise AcpRpcError(
                f'Too many concurrent MCP-over-ACP connections (max {self.max_connections})',
                -32000,
            )

        conn_id = f'mcp-{secrets.token_hex(8)}'
        session_id = str(params.get('sessionId') or '')
        self._connections[conn_id] = _McpConnection(
            connection_id=conn_id,
            server_id=server_id,
            session_id=session_id,
        )
        return {'connectionId': conn_id}

    async def message(self, params: Any) -> dict[str, Any]:
        """Handle ACP ``mcp/message``: dispatch an MCP JSON-RPC 2.0 payload."""
        if self._closed:
            raise AcpRpcError('MCP-over-ACP bridge is closed', -32000)
        if not isinstance(params, dict):
            raise AcpRpcError('mcp/message requires an object params payload', -32602)

        conn_id = params.get('connectionId')
        if not isinstance(conn_id, str) or not conn_id.strip():
            raise AcpRpcError('mcp/message missing connectionId', -32602)
        conn = self._connections.get(conn_id)
        if conn is None:
            raise AcpRpcError(f'Unknown MCP connectionId: {conn_id!r}', -32602)

        raw_msg = params['message'] if 'message' in params else params.get('payload')
        if isinstance(raw_msg, str):
            encoded = raw_msg.encode('utf-8')
            if len(encoded) > self.max_message_bytes:
                raise AcpRpcError('MCP message exceeds maximum allowed size', -32602)
            try:
                msg = json.loads(raw_msg)
            except ValueError as exc:
                raise AcpRpcError(f'Malformed JSON in mcp/message: {exc}', -32602) from exc
        elif isinstance(raw_msg, dict):
            encoded = json.dumps(raw_msg, ensure_ascii=False).encode('utf-8')
            if len(encoded) > self.max_message_bytes:
                raise AcpRpcError('MCP message exceeds maximum allowed size', -32602)
            msg = raw_msg
        else:
            raise AcpRpcError('mcp/message requires a JSON-RPC message object', -32602)

        if not isinstance(msg, dict):
            raise AcpRpcError('MCP payload must be a JSON object', -32602)

        mcp_method = msg.get('method')
        if not isinstance(mcp_method, str) or not mcp_method.strip():
            # Client-to-server JSON-RPC response (e.g. reply to a notification) needs no reply.
            if 'id' in msg and ('result' in msg or 'error' in msg):
                return {}
            raise AcpRpcError('MCP payload missing method', -32602)

        has_id = 'id' in msg and msg['id'] is not None
        msg_id = msg.get('id')
        mcp_params = msg.get('params') if isinstance(msg.get('params'), dict) else {}

        response = await self._dispatch_mcp(conn, mcp_method, mcp_params, msg_id if has_id else None)
        if not has_id or response is None:
            return {}
        return {'response': response}

    async def _dispatch_mcp(
        self,
        conn: _McpConnection,
        method: str,
        params: dict[str, Any],
        msg_id: Any,
    ) -> dict[str, Any] | None:
        if method == 'initialize':
            requested = params.get('protocolVersion')
            proto = requested.strip() if isinstance(requested, str) and requested.strip() else MCP_PROTOCOL_VERSION
            conn.protocol_version = proto
            return self._ok(msg_id, {
                'protocolVersion': proto,
                'capabilities': {'tools': {'listChanged': False}},
                'serverInfo': {'name': self.server_name, 'version': self.server_version},
            })

        if method in ('notifications/initialized', 'initialized'):
            conn.initialized = True
            return self._ok(msg_id, {}) if msg_id is not None else None

        if method == 'notifications/cancelled':
            req_id = params.get('requestId')
            if isinstance(req_id, (str, int)) and not isinstance(req_id, bool):
                task = self._inflight.pop((conn.connection_id, req_id), None)
                if task is not None and not task.done():
                    task.cancel()
            return None

        if method == 'ping':
            return self._ok(msg_id, {}) if msg_id is not None else None

        if method == 'tools/list':
            return self._ok(msg_id, self._list_tools())

        if method == 'tools/call':
            return await self._exec_tool(conn, params, msg_id)

        if msg_id is None:
            return None
        return self._err(msg_id, -32601, f'Method not found: {method}')

    def _list_tools(self) -> dict[str, Any]:
        bound, tools_spec, _caller, approve, allow_approve, _ctx, gen = self._snapshot_state()
        if not bound:
            return {'tools': []}
        self.listed = True
        if self._bridge is not None and hasattr(self._bridge, 'listed'):
            lock = getattr(self._bridge, '_lock', None)
            if lock is not None:
                with lock:
                    if gen is None or (
                        getattr(self._bridge, '_bound', True)
                        and getattr(self._bridge, '_generation', gen) == gen
                    ):
                        self._bridge.listed = True
            else:
                self._bridge.listed = True
        out: list[dict[str, Any]] = []
        for t in tools_spec:
            if not isinstance(t, dict) or not t.get('name'):
                continue
            schema = t.get('input_schema') or t.get('inputSchema')
            if not isinstance(schema, dict):
                schema = {'type': 'object', 'properties': {}}
            out.append({
                'name': str(t['name']),
                'description': str(t.get('description') or ''),
                'inputSchema': schema,
            })
        if allow_approve and approve is not None:
            out.append({
                'name': APPROVE_TOOL,
                'description': 'Used by the app to ask the person before a risky action. Do not call it yourself.',
                'inputSchema': {
                    'type': 'object',
                    'properties': {
                        'tool_name': {'type': 'string'},
                        'input': {'type': 'object'},
                        'tool_use_id': {'type': 'string'},
                    },
                    'required': ['tool_name', 'input'],
                },
            })
        return {'tools': out}

    async def _exec_tool(
        self,
        conn: _McpConnection,
        params: dict[str, Any],
        msg_id: Any,
    ) -> dict[str, Any] | None:
        raw_name = params.get('name')
        if not isinstance(raw_name, str) or not raw_name.strip():
            return self._err(msg_id, -32602, "tools/call requires a non-empty 'name'") if msg_id is not None else None
        name = raw_name.strip()

        raw_args = params.get('arguments')
        if raw_args is None:
            args: dict[str, Any] = {}
        elif isinstance(raw_args, dict):
            args = dict(raw_args)
        else:
            return (
                self._err(msg_id, -32602, "tools/call 'arguments' must be an object")
                if msg_id is not None
                else None
            )

        bound, tools_spec, caller, approve, allow_approve, ctx, gen = self._snapshot_state()
        if not bound:
            if msg_id is None:
                return None
            if name == APPROVE_TOOL:
                answer = {'behavior': 'deny', 'message': 'Bridge is idle (not bound to an active turn).'}
                return self._ok(msg_id, {
                    'content': [{'type': 'text', 'text': json.dumps(answer)}],
                    'isError': True,
                })
            return self._ok(msg_id, {
                'content': [{'type': 'text', 'text': 'Bridge is idle (not bound to an active turn).'}],
                'isError': True,
            })

        if name == APPROVE_TOOL:
            if not allow_approve or approve is None:
                if msg_id is None:
                    return None
                answer = {'behavior': 'deny', 'message': 'Approval prompts are not enabled for this turn.'}
                return self._ok(msg_id, {
                    'content': [{'type': 'text', 'text': json.dumps(answer)}],
                    'isError': True,
                })
            asked_name = str(args.get('tool_name') or '')
            asked_input = args.get('input') if isinstance(args.get('input'), dict) else {}
            try:
                allowed, why = await self._run_in_turn(
                    conn,
                    lambda: approve(asked_name, asked_input),
                    context=ctx,
                    generation=gen,
                    msg_id=msg_id,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - a failed ask is a denial
                if self._is_stale_turn_error(exc):
                    if msg_id is None:
                        return None
                    answer = {'behavior': 'deny', 'message': 'Bridge is idle (turn ended).'}
                    return self._ok(msg_id, {
                        'content': [{'type': 'text', 'text': json.dumps(answer)}],
                        'isError': True,
                    })
                logger.exception('Could not ask about a coding agent action via MCP-over-ACP: %s', exc)
                allowed, why = False, 'Cognitrix could not ask the person.'
            answer = (
                {'behavior': 'allow', 'updatedInput': asked_input}
                if allowed
                else {'behavior': 'deny', 'message': why or 'The person said no.'}
            )
            return self._ok(msg_id, {
                'content': [{'type': 'text', 'text': json.dumps(answer)}],
                'isError': False,
            }) if msg_id is not None else None

        known = next((t for t in tools_spec if isinstance(t, dict) and t.get('name') == name), None)
        if known is None:
            return self._ok(msg_id, {
                'content': [{'type': 'text', 'text': f"There is no tool named '{name}'."}],
                'isError': True,
            }) if msg_id is not None else None

        if caller is None:
            return self._ok(msg_id, {
                'content': [{'type': 'text', 'text': f"Tool '{name}' cannot run: no tool runner configured."}],
                'isError': True,
            }) if msg_id is not None else None

        source_name = str(known.get('source_name') or known['name'])
        images: list[str] = []
        try:
            res = await self._run_in_turn(
                conn,
                lambda: caller(source_name, args),
                context=ctx,
                generation=gen,
                msg_id=msg_id,
            )
            text, ok, *rest = res
            images = list(rest[0]) if rest and rest[0] else []
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - reported to the model
            if self._is_stale_turn_error(exc):
                if msg_id is None:
                    return None
                return self._ok(msg_id, {
                    'content': [{'type': 'text', 'text': 'Bridge is idle (turn ended).'}],
                    'isError': True,
                })
            logger.exception('Tool %s failed over MCP-over-ACP: %s', name, exc)
            text, ok = f'{name} failed: {exc}', False

        content: list[dict[str, Any]] = [
            {'type': 'text', 'text': str(text) if text not in (None, '') else '(no output)'}
        ]
        for uri in images:
            match = _DATA_IMAGE_RE.match(str(uri))
            if match:
                content.append({
                    'type': 'image',
                    'mimeType': match.group(1),
                    'data': match.group(2),
                })

        if msg_id is None:
            return None
        return self._ok(msg_id, {'content': content, 'isError': not bool(ok)})

    async def disconnect(self, params: Any) -> dict[str, Any]:
        """Handle ACP ``mcp/disconnect``: close connection and cancel its tasks."""
        if not isinstance(params, dict):
            raise AcpRpcError('mcp/disconnect requires an object params payload', -32602)
        conn_id = params.get('connectionId')
        if not isinstance(conn_id, str) or not conn_id.strip():
            raise AcpRpcError('mcp/disconnect missing connectionId', -32602)
        conn = self._connections.pop(conn_id, None)
        for key in [k for k in self._inflight if k[0] == conn_id]:
            self._inflight.pop(key, None)
        if conn is not None:
            for task in list(conn.tasks):
                task.cancel()
            conn.tasks.clear()
        return {}

    def close_all(self) -> None:
        """Tear down all active MCP-over-ACP connections and cancel in-flight tasks."""
        self._closed = True
        self._inflight.clear()
        for conn in list(self._connections.values()):
            for task in list(conn.tasks):
                task.cancel()
            conn.tasks.clear()
        self._connections.clear()
        for task in list(self._running):
            task.cancel()
        self._running.clear()

    @staticmethod
    def _ok(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {'jsonrpc': '2.0', 'id': msg_id, 'result': result}

    @staticmethod
    def _err(msg_id: Any, code: int, message: str) -> dict[str, Any]:
        return {'jsonrpc': '2.0', 'id': msg_id, 'error': {'code': code, 'message': message}}
