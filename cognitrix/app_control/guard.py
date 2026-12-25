"""Caller-origin, admin, and secret-isolation guards for app self-control tools.

The six app-control tools let the person's main assistant inspect and change
Cognitrix itself. They are strictly bound to the signed-in person's own turns:
external channels, email, shared chats, public links, API keys, guests, swarm
workers, delegated helpers, and unattended non-task runs are refused both at
tool-visibility time (``strip_disallowed_app_control_tools``) and at execution
time (``require_own_turn``).
"""
from __future__ import annotations

import re
from typing import Any

APP_CONTROL_RISK_CATEGORY = 'app_control'

APP_CONTROL_TOOL_NAMES: frozenset[str] = frozenset({
    'manage_settings',
    'manage_usage',
    'manage_connections',
    'manage_skills',
    'manage_app_ui',
    'manage_system',
})

APP_CONTROL_DISPLAY_NAMES: frozenset[str] = frozenset({
    'manage settings',
    'manage usage',
    'manage connections',
    'manage skills',
    'manage app ui',
    'manage system',
})

# Tier 0 read actions permitted on scheduled/standing task runs.
_TASK_ALLOWED_READS: dict[str, frozenset[str]] = {
    'manage_usage': frozenset({
        'get_usage',
        'get_limits_and_budgets',
        'provider_health',
        'list_held_messages',
    }),
    'manage_skills': frozenset({
        'list_skills',
        'read_skill',
        'get_standing',
    }),
    'manage_connections': frozenset({
        'list_connections',
    }),
    'manage_system': frozenset({
        'system_info',
        'health_status',
        'health_run',
    }),
}

_TASK_READ_TOOLS: frozenset[str] = frozenset(_TASK_ALLOWED_READS.keys())

_SECRET_VALUE_RE = re.compile(
    r'(?:(?<![A-Za-z0-9_])sk-[A-Za-z0-9_\-]{3,}'
    r'|(?<![A-Za-z0-9_])ghp_[A-Za-z0-9_\-]*'
    r'|(?<![A-Za-z0-9_])gho_[A-Za-z0-9_\-]*'
    r'|(?<![A-Za-z0-9_])xoxb-[A-Za-z0-9_\-]*'
    r'|(?<![A-Za-z0-9_])xoxp-[A-Za-z0-9_\-]*'
    r'|(?<![A-Za-z0-9_])AIza[A-Za-z0-9_\-]*'
    r'|-----BEGIN'
    r'|(?<![A-Za-z0-9_])AKIA[A-Za-z0-9]*)'
)

_SECRET_KEY_SUBSTRINGS: tuple[str, ...] = (
    'secret',
    'password',
    'passwd',
    'api_key',
    'apikey',
    'private_key',
    'bot_token',
    'app_token',
    'oauth_secret',
    'auth_key',
    'service_account',
    'credential',
)

_MAX_RECURSION_DEPTH = 32


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ('true', '1', 'yes', 'on')
    return bool(value)


def normalize_tool_name(name: str) -> str:
    """Normalize a tool name (spaces, hyphens, underscores, case) to snake_case."""
    return re.sub(r'[\s\-_]+', '_', str(name or '').strip()).lower()


def is_app_control_tool(name: str) -> bool:
    """True when ``name`` identifies one of the 6 app self-control tools."""
    return normalize_tool_name(name) in APP_CONTROL_TOOL_NAMES


def _is_secret_key(key: Any) -> bool:
    norm = re.sub(r'[\s\-]+', '_', str(key or '').strip()).lower()
    if not norm:
        return False
    if norm == 'token' or norm.endswith('_token') or norm.startswith('token_'):
        return True
    return any(sub in norm for sub in _SECRET_KEY_SUBSTRINGS)


def _has_secret_value(text: str) -> bool:
    return bool(text and _SECRET_VALUE_RE.search(text))


def check_no_secrets(params: Any, *, _depth: int = 0) -> str | None:
    """Recursively reject secret-shaped strings in tool parameters.

    Returns a refusal message if a secret-shaped value is found, else None.
    Never echoes the matched value.
    """
    if _depth > _MAX_RECURSION_DEPTH:
        return 'Parameters are nested too deeply to validate safely.'
    if isinstance(params, str):
        if _has_secret_value(params):
            return (
                'Parameters cannot contain secrets, API keys, tokens, or private keys. '
                'Use the direct secure card in Cognitrix instead.'
            )
        return None
    if isinstance(params, dict):
        for value in params.values():
            err = check_no_secrets(value, _depth=_depth + 1)
            if err is not None:
                return err
        return None
    if isinstance(params, (list, tuple, set, frozenset)):
        for item in params:
            err = check_no_secrets(item, _depth=_depth + 1)
            if err is not None:
                return err
        return None
    return None


def redact_secrets(data: Any, *, _depth: int = 0) -> Any:
    """Recursively replace secret-named keys and secret-shaped strings with ``'[REDACTED]'``."""
    if _depth > _MAX_RECURSION_DEPTH:
        return '[REDACTED]'
    if isinstance(data, str):
        return '[REDACTED]' if _has_secret_value(data) else data
    if isinstance(data, dict):
        redacted: dict[Any, Any] = {}
        for k, v in data.items():
            if _is_secret_key(k):
                redacted[k] = '[REDACTED]'
            else:
                redacted[k] = redact_secrets(v, _depth=_depth + 1)
        return redacted
    if isinstance(data, list):
        return [redact_secrets(item, _depth=_depth + 1) for item in data]
    if isinstance(data, tuple):
        return tuple(redact_secrets(item, _depth=_depth + 1) for item in data)
    return data


def _live_session() -> Any:
    try:
        from cognitrix.sessions.base import live_session
        return live_session.get()
    except Exception:
        return None


def _task_ctx() -> dict[str, Any] | None:
    try:
        from cognitrix.tasks.approvals import task_turn_ctx
        ctx = task_turn_ctx.get(None)
        return ctx if isinstance(ctx, dict) else None
    except Exception:
        return None


def _is_task_turn(interface: str | None, web_ctx: dict[str, Any] | None) -> bool:
    if str(interface or '').strip().lower() == 'task':
        return True
    return bool(_task_ctx()) and not web_ctx


def require_own_turn(
    action: str = '',
    *,
    tool_name: str = '',
    read_only: bool = False,
    interface: str | None = None,
    params: dict[str, Any] | None = None,
) -> str | None:
    """Verify the running turn is allowed to invoke an app-control action.

    Returns None when permitted, or a human-readable refusal string when denied.
    """
    from cognitrix.safety import approval_gate, caller_limits, permissions
    from cognitrix.swarms.tool_sets import worker_scope
    from cognitrix.tools.utils import current_execution_context

    # 1. Caller-origin limits (channel:*, email:*, shared-chat:*, public:*, api_key:*, inherited).
    limit = caller_limits.of_turn()
    if limit:
        return f'App control is not available from a limited turn ({limit}).'

    # 2. Guest, public link, and swarm worker scopes.
    if permissions.guest_run.get():
        return 'App control is not available during a guest turn.'
    if permissions.public_tools.get() is not None:
        return 'App control is not available on a public link.'
    if worker_scope.get() is not None:
        return 'App control is not available to swarm workers.'

    # 3. Web turn context flags.
    raw_web_ctx = approval_gate.web_turn_ctx.get(None)
    web_ctx = raw_web_ctx if isinstance(raw_web_ctx, dict) else {}
    if web_ctx.get('unattended_turn'):
        return 'App control is not available in an unattended turn.'
    if web_ctx.get('parent_session_id'):
        return 'App control is not available to delegated helper chats.'
    if web_ctx.get('guest'):
        return 'App control is not available during a guest turn.'
    if web_ctx.get('public'):
        return 'App control is not available on a public link.'

    # Live session checks (delegated helper, public link, inherited caller_limit, incognito).
    sess = _live_session()
    if sess is not None:
        if getattr(sess, 'public_link_id', None):
            return 'App control is not available on a public link.'
        if getattr(sess, 'caller_limit', None):
            return f"App control is not available from a limited chat ({sess.caller_limit})."
        if getattr(sess, 'started_by', None):
            return 'App control is not available to delegated or swarm helper chats.'

    # 4. Execution context authority (no API keys; must have a signed-in user).
    exec_ctx = current_execution_context()
    if exec_ctx.restricted:
        return 'App control is not available with an API key.'
    if not str(exec_ctx.user_id or '').strip():
        return 'App control requires a signed-in user.'

    # Incognito chats allow Tier 0 reads only, never writes.
    incognito = bool(web_ctx.get('incognito')) or bool(sess is not None and getattr(sess, 'incognito', None))
    if incognito and not read_only:
        return 'App control writes are not available in an incognito chat.'

    # 5. Task turns: strictly limited to specific Tier 0 read actions.
    if _is_task_turn(interface, raw_web_ctx if isinstance(raw_web_ctx, dict) else None):
        norm_tool = normalize_tool_name(tool_name)
        norm_action = str(action or '').strip().lower()
        if norm_tool == 'manage_app_ui':
            return 'UI control is not available during background task runs.'
        if not read_only:
            return 'App control writes are not available during task runs. Use offer_help instead.'
        allowed_actions = _TASK_ALLOWED_READS.get(norm_tool)
        if not allowed_actions or norm_action not in allowed_actions:
            return (
                f"Action '{norm_action or tool_name}' is not permitted during background task runs."
            )
        if norm_tool == 'manage_system' and norm_action == 'health_run':
            if _truthy((params or {}).get('full')):
                return 'Full health runs are not permitted during background task runs.'
        return None

    # Non-task unattended / auto turns are denied.
    if str(interface or '').strip().lower() == 'auto' or permissions.unattended_turn.get():
        return 'App control is not available in an unattended turn.'

    return None


async def require_admin(user_id: str | None) -> tuple[bool, str | None]:
    """Check whether ``user_id`` has admin authority, matching admin route rules."""
    key = str(user_id or '').strip()
    if not key:
        return False, 'Only an admin can perform this action.'

    from cognitrix.agents import access as agent_access
    from cognitrix.models.user import User

    try:
        user = await User.get(key)
        if user is None and '@' in key:
            user = await User.find_one({'email': key})
    except Exception:
        return False, 'Could not verify admin access.'

    if user is None:
        return False, 'Only an admin can perform this action.'
    if getattr(user, 'disabled', None):
        return False, 'This account is disabled.'

    try:
        if await agent_access.is_admin(user):
            return True, None
    except Exception:
        return False, 'Could not verify admin access.'
    return False, 'Only an admin can perform this action.'


def _is_app_control_tool_obj(tool: Any) -> bool:
    if str(getattr(tool, 'category', '') or '').strip().lower() == APP_CONTROL_RISK_CATEGORY:
        return True
    return is_app_control_tool(str(getattr(tool, 'name', '') or ''))


def strip_disallowed_app_control_tools(
    tools: list[Any],
    *,
    interface: str = 'web',
    session: Any = None,
) -> list[Any]:
    """Remove app-control tools from ``tools`` when the running turn may not use them."""
    if not tools:
        return list(tools)

    from cognitrix.safety import approval_gate, caller_limits, permissions
    from cognitrix.swarms.tool_sets import worker_scope
    from cognitrix.tools.utils import current_execution_context

    raw_web_ctx = approval_gate.web_turn_ctx.get(None)
    web_ctx = raw_web_ctx if isinstance(raw_web_ctx, dict) else {}
    exec_ctx = current_execution_context()
    sess = session if session is not None else _live_session()
    is_task = _is_task_turn(interface, raw_web_ctx if isinstance(raw_web_ctx, dict) else None)

    strip_all = False
    if caller_limits.of_turn():
        strip_all = True
    elif exec_ctx.restricted:
        strip_all = True
    elif permissions.guest_run.get() or permissions.public_tools.get() is not None:
        strip_all = True
    elif worker_scope.get() is not None:
        strip_all = True
    elif (
        web_ctx.get('unattended_turn')
        or web_ctx.get('parent_session_id')
        or web_ctx.get('guest')
        or web_ctx.get('public')
    ):
        strip_all = True
    elif sess is not None and (
        getattr(sess, 'started_by', None)
        or getattr(sess, 'public_link_id', None)
        or getattr(sess, 'caller_limit', None)
    ):
        strip_all = True
    elif not is_task and (
        permissions.unattended_turn.get()
        or str(interface or '').strip().lower() == 'auto'
    ):
        strip_all = True

    if strip_all:
        return [t for t in tools if not _is_app_control_tool_obj(t)]

    if is_task:
        return [
            t for t in tools
            if not _is_app_control_tool_obj(t)
            or normalize_tool_name(str(getattr(t, 'name', '') or '')) in _TASK_READ_TOOLS
        ]

    return list(tools)
